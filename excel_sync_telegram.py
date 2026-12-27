"""Owner-only Excel export, preview, and confirmation sessions."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from io import BytesIO
import json
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from time import monotonic

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters

from app_config import excel_sync_environment
from authorization import allowed_chat, excel_user_permissions
from client_manager import ExcelSyncError, ExcelSyncOutcomeUncertain
from crm_logging import log_event
from excel_sync import (
    Conflict, ExportBaseline, FIELDS, MAX_BYTES, MergePlan, Resolution, UploadedWorkbook,
    WorkbookError, export_workbook, plan_merge, read_workbook,
)
from voice_transcription import download_telegram_file


EXPORT_TTL_SECONDS = 7 * 24 * 60 * 60
CONFIRM_TTL_SECONDS = 300
CALLBACK_PREFIX = "xls1:"
CONFLICT_CALLBACK_PREFIX = "xlc1:"
MAX_ACTIVE_EXPORTS = 4
MAX_BASELINE_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_BYTES = 16 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 20
EXPORT_HELP = (
    "Edit the Clients sheet. Keep Sync, headers, UUIDs and row handles unchanged. "
    "Sort whole rows so each client's UUID and row_handle stay with their data. "
    "To add a client, append a row, enter NEW in client_uuid, and leave row_handle and clear_fields blank. "
    "Blank existing cells leave CRM values unchanged. To clear an optional field, "
    "blank its cell and list the exact column header in clear_fields (comma-separated). "
    "Omitting rows does not delete clients. "
    "Use YYYY-MM-DD for dates. Run /sync_clients before uploading or /cancel_excel_sync to cancel. "
    "This export expires in seven days and can contain sensitive client information."
)


@dataclass(eq=False, repr=False)
class ExportSession:
    environment: str
    expires_at: float
    owner_at_export: bool
    requires_sync: bool = False
    baseline: ExportBaseline | None = None
    upload: object | None = None
    receiving: bool = False
    pending: PendingSync | None = None
    review: ConflictReview | None = None
    reviewing: object | None = None


@dataclass(frozen=True, repr=False)
class PendingSync:
    plan: MergePlan
    environment: str
    token: str
    expires_at: float
    message_id: int
    owner_at_export: bool


@dataclass(frozen=True, repr=False)
class ConflictReview:
    upload: UploadedWorkbook
    conflicts: tuple[Conflict, ...]
    decisions: tuple[Resolution, ...]
    expires_at: float
    attachment_id: int
    token: str = ""
    message_id: int | None = None


exports: dict[tuple[int, int], ExportSession] = {}
_active_exports = 0
_active_uploads = 0


def _key(update):
    user, chat = update.effective_user, update.effective_chat
    return (user.id, chat.id) if user is not None and chat is not None else None


def _enabled_environment():
    environment = excel_sync_environment()
    if environment != "production":
        for key, session in tuple(exports.items()):
            if session.environment == "production":
                del exports[key]
    return environment


def _access(update, *, callback=False):
    environment = _enabled_environment()
    user, chat = update.effective_user, update.effective_chat
    if ((not callback and getattr(update, "message", None) is None)
            or getattr(user, "is_bot", None) is not False
            or getattr(chat, "type", None) != "private" or not allowed_chat(chat.id)):
        return environment, frozenset()
    return environment, excel_user_permissions(user.id, environment)


def _session_allowed(session, permissions):
    return ("export" in permissions and (not session.requires_sync or "sync" in permissions)
            and (not session.owner_at_export or "owner" in permissions))


def can_confirm(update):
    return {"export", "sync"} <= _access(update)[1]


def _live(update, key, session, *, callback=False):
    if exports.get(key) is not session:
        return False
    environment, permissions = _access(update, callback=callback)
    if (session.expires_at <= monotonic() or environment != session.environment
            or not _session_allowed(session, permissions)):
        observe_access(update)
        exports.pop(key, None)
        return False
    return True


def observe_access(update):
    """Retire this actor's affected sessions even when a handler rejects access."""
    environment = _enabled_environment()
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if type(user_id) is not int or user_id <= 0 or getattr(user, "is_bot", None) is not False:
        return
    permissions = excel_user_permissions(user_id, environment)
    now = monotonic()
    for key, session in tuple(exports.items()):
        if key[0] != user_id:
            continue
        if not _session_allowed(session, permissions) or not allowed_chat(key[1]) or session.environment != environment:
            del exports[key]
            continue
        if session.pending is not None and session.pending.expires_at <= now:
            session.pending = None
        if session.review is not None and session.review.expires_at <= now:
            session.review = None


def has_upload_session(update):
    session = exports.get(_key(update))
    return session is not None and session.upload is not None


async def export_clients(update, crm):
    global _active_exports
    environment, permissions = _access(update)
    if "export" not in permissions:
        return
    key = _key(update)
    now = monotonic()
    for expired in [key for key, session in exports.items() if session.expires_at <= now]:
        del exports[expired]
    if _active_exports >= MAX_ACTIVE_EXPORTS or (key not in exports and len(exports) >= MAX_ACTIVE_EXPORTS):
        await update.message.reply_text("Excel export capacity is full. Try again later.")
        return
    session = ExportSession(environment, now + EXPORT_TTL_SECONDS, "owner" in permissions)
    exports[key] = session
    _active_exports += 1
    try:
        rows = crm.read_excel_sync_snapshot()
        if sum(len(value.encode("utf-8")) for row in rows for value in row.values) > MAX_BASELINE_BYTES:
            raise WorkbookError("Export exceeds the baseline size limit.")
        data, baseline = export_workbook(rows)
        if not _live(update, key, session):
            return
        await update.message.reply_document(document=BytesIO(data), filename="crm_clients.xlsx", caption=EXPORT_HELP)
        if _live(update, key, session):
            session.baseline = baseline
    except Exception:
        log_event("request_failed")
        if _live(update, key, session):
            await update.message.reply_text("Excel export could not be delivered. Start a new export.")
    finally:
        _active_exports -= 1
        if exports.get(key) is session and session.baseline is None:
            del exports[key]


async def start_upload(update):
    _, permissions = _access(update)
    if "sync" not in permissions:
        return
    key = _key(update)
    session = exports.get(key)
    if session is None or not _live(update, key, session) or session.baseline is None:
        await update.message.reply_text("Use /export_clients to obtain an active Excel workbook first.")
        return
    ticket = object()
    session.requires_sync = True
    session.pending = None
    session.review = None
    session.reviewing = None
    session.upload = ticket
    session.receiving = True
    delivered = False
    try:
        await update.message.reply_text(
            "Upload your edited CRM workbook here. The preview does not write or delete CRM records."
        )
        delivered = _live(update, key, session)
    finally:
        if session.upload is ticket:
            session.receiving = False
            if not delivered:
                session.upload = None


async def cancel(update):
    if not _access(update)[1]:
        return
    session = exports.pop(_key(update), None)
    await update.message.reply_text("Excel sync canceled. No CRM records were changed.")
    return (session.pending or session.review) if session is not None else None


def claim(update, token: str, *, message_id: int | None = None) -> PendingSync | None:
    """Consume the one approval and retire its export synchronously."""
    key = _key(update)
    session = exports.get(key)
    if session is None or session.pending is None or session.baseline is None:
        return None
    pending = session.pending
    if (pending.token != token or pending.plan.export_id != session.baseline.export_id
            or (message_id is not None and pending.message_id != message_id)):
        return None
    if not _live(update, key, session, callback=message_id is not None):
        return None
    if monotonic() >= pending.expires_at:
        session.pending = None
        return None
    del exports[key]
    return pending


def apply_claimed(update, crm, pending: PendingSync, *, callback=False) -> str:
    def may_apply():
        environment, permissions = _access(update, callback=callback)
        if (environment != pending.environment or not {"export", "sync"} <= permissions
                or (pending.owner_at_export and "owner" not in permissions)):
            observe_access(update)
            return False
        return monotonic() < pending.expires_at

    try:
        updated, added = crm.apply_excel_merge_plan(pending.plan, may_apply=may_apply)
    except ExcelSyncOutcomeUncertain:
        log_event("request_failed")
        return "Excel sync may have been written. Verify the CRM before starting a new export."
    except ExcelSyncError:
        log_event("request_failed")
        return "Excel sync was not applied. Check the CRM and start a new export."
    return f"Excel sync applied. Updated: {updated}. Added: {added}."


def _preview(plan, baseline, decisions=()):
    labels = {row.client_id: dict(zip(FIELDS, row.values))["name"] for _, row in baseline.rows}
    updates = plan.updates if plan.ready else plan.preview_updates
    additions = plan.new_clients if plan.ready else plan.preview_new_clients
    output = BytesIO()

    def line(text):
        data = (text + "\n").encode("utf-8")
        if output.tell() + len(data) > MAX_PREVIEW_BYTES:
            raise WorkbookError("Excel preview exceeds the size limit.")
        output.write(data)

    def value(text):
        return json.dumps(text, ensure_ascii=False)

    line("Excel sync preview only. No CRM changes have been applied.")
    if not plan.ready:
        line("Blocked: review conflicts and invalid rows. Proposed edits below are for review only.")
    line(f"Additions: {len(additions)} | Updates: {len(updates)} | Conflicts: {len(plan.conflicts)} | Errors: {len(plan.errors)}")
    for number, fields in enumerate(additions, 1):
        line(f"\nAddition {number}")
        for field, text in zip(FIELDS, fields, strict=True):
            line(f"  {field}: {value(text)}")
    for update in updates:
        line(f"\nUpdate {value(labels[update.client_id])} ({update.client_id})")
        for change in update.fields:
            line(f"  {change.field}: {value(change.expected)} -> {value(change.value)}")
    for conflict in plan.conflicts:
        line(f"\nConflict {value(labels[conflict.client_id])} ({conflict.client_id}), {conflict.field}")
        line(f"  Export: {value(conflict.original)}")
        line(f"  CRM: {value(conflict.current)}")
        line(f"  Workbook: {value(conflict.proposed)}")
    for decision in decisions:
        conflict = decision.conflict
        choice = "Keep CRM" if decision.choice == "keep_crm" else "Use Excel"
        line(f"\nDecision: {choice} — {value(labels[conflict.client_id])} ({conflict.client_id}), {conflict.field}")
        line(f"  Export: {value(conflict.original)}")
        line(f"  CRM: {value(conflict.current)}")
        line(f"  Workbook: {value(conflict.proposed)}")
    for error in plan.errors:
        line(f"\nError: {error}")
    output.seek(0)
    return output


async def _offer_confirmation(message, session, plan, attachment, current):
    if not plan.ready or not (plan.updates or plan.new_clients):
        return
    if not isinstance(attachment, Message):
        raise WorkbookError("Could not bind the Excel preview.")
    token = token_urlsafe(24)
    expires_at = min(session.expires_at, monotonic() + CONFIRM_TTL_SECONDS)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Confirm Sync", callback_data=f"{CALLBACK_PREFIX}{token}:confirm"),
        InlineKeyboardButton("Cancel", callback_data=f"{CALLBACK_PREFIX}{token}:cancel"),
    ]])
    confirmation = await message.reply_text(
        "Review the complete preview before confirming. This request expires in five minutes.\n"
        f"/confirm_excel_sync {token}\n/cancel_excel_sync",
        reply_markup=keyboard,
        reply_parameters=ReplyParameters(message_id=attachment.message_id),
    )
    if current() and isinstance(confirmation, Message) and monotonic() < expires_at:
        session.pending = PendingSync(
            plan, session.environment, token, expires_at, confirmation.message_id, session.owner_at_export,
        )


async def _offer_conflict(message, session, review, current):
    conflict = review.conflicts[len(review.decisions)]
    row = next(row for _, row in session.baseline.rows if row.client_id == conflict.client_id)

    def display(text):
        full = json.dumps(text, ensure_ascii=False)
        return full if len(full) <= 350 else full[:350] + "… (full value in attachment)"

    token = token_urlsafe(24)
    prefix = f"{CONFLICT_CALLBACK_PREFIX}{token}:"
    prompt = await message.reply_text(
        f"Conflict {len(review.decisions) + 1} of {len(review.conflicts)}\n"
        f"Client: {display(row.values[FIELDS.index('name')])}\nField: {conflict.field}\n"
        f"Original: {display(conflict.original)}\nCRM: {display(conflict.current)}\n"
        f"Excel: {display(conflict.proposed)}",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Keep CRM", callback_data=prefix + "keep"),
            InlineKeyboardButton("Use Excel", callback_data=prefix + "use"),
            InlineKeyboardButton("Cancel", callback_data=prefix + "cancel"),
        ]]),
        reply_parameters=ReplyParameters(message_id=review.attachment_id),
    )
    if current() and isinstance(prompt, Message) and monotonic() < review.expires_at:
        session.review = replace(review, token=token, message_id=prompt.message_id)


async def resolve_conflict(update, message, crm, token, action):
    """Claim a single choice, then replan without writing CRM."""
    key = _key(update)
    session = exports.get(key)
    review = session.review if session is not None else None
    if (review is None or review.token != token or review.message_id != message.message_id
            or review.upload.export_id != session.baseline.export_id
            or not _live(update, key, session, callback=True)):
        return False
    session.review = None
    if monotonic() >= review.expires_at:
        return False
    if action == "cancel":
        del exports[key]
        await message.reply_text("Excel sync canceled. No CRM records were changed.")
        return True
    ticket = object()
    session.reviewing = ticket

    def current():
        return (_live(update, key, session, callback=True) and session.reviewing is ticket
                and monotonic() < review.expires_at)

    try:
        snapshot = crm.read_excel_sync_snapshot()
        fresh = plan_merge(review.upload, session.baseline, snapshot)
        if not current():
            return True
        if fresh.errors or fresh.conflicts != review.conflicts:
            await message.reply_text("CRM conflict values changed. Run /sync_clients and upload again for a new review.")
            return True
        conflict = review.conflicts[len(review.decisions)]
        decision = Resolution(conflict, "keep_crm" if action == "keep" else "use_excel")
        decisions = (*review.decisions, decision)
        if len(decisions) < len(review.conflicts):
            await _offer_conflict(message, session, replace(review, decisions=decisions), current)
            return True
        plan = plan_merge(review.upload, session.baseline, snapshot, decisions)
        preview = _preview(plan, session.baseline, decisions)
        if not current():
            return True
        attachment = await message.reply_document(
            document=preview, filename="crm_sync_final_preview.txt",
            caption="Complete final Excel sync preview and conflict decisions. No CRM records have been changed.",
        )
        if current():
            await _offer_confirmation(message, session, plan, attachment, current)
    except Exception:
        log_event("request_failed")
        if current():
            await message.reply_text("Could not complete the Excel review. Run /sync_clients and upload again.")
    finally:
        if session.reviewing is ticket:
            session.reviewing = None
    return True


async def handle_document(update, context, crm) -> bool:
    global _active_uploads
    key = _key(update)
    session = exports.get(key)
    if update.message is None or session is None or session.upload is None:
        return False
    if not _live(update, key, session):
        if "sync" in _access(update)[1]:
            await update.message.reply_text("Excel upload session expired. Start a new export.")
        return True
    if session.receiving:
        return True
    if _active_uploads >= MAX_ACTIVE_EXPORTS:
        await update.message.reply_text("Excel upload capacity is full. Try again later.")
        return True
    ticket = session.upload

    def current():
        return _live(update, key, session) and session.upload is ticket

    session.receiving = True
    _active_uploads += 1
    try:
        document = update.message.document
        if not (document.file_name or "").casefold().endswith(".xlsx"):
            raise WorkbookError("Expected an XLSX workbook.")
        size = document.file_size
        if size is not None and (type(size) is not int or not 0 < size <= MAX_BYTES):
            raise WorkbookError("Workbook exceeds the upload size limit.")
        async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
            telegram_file = await context.bot.get_file(document.file_id)
            if not current():
                return True
            with TemporaryDirectory() as directory:
                path = Path(directory) / "sync.xlsx"
                await download_telegram_file(context.bot, telegram_file, path, max_bytes=MAX_BYTES)
                if not current():
                    return True
                with path.open("rb") as source:
                    data = source.read(MAX_BYTES + 1)
        upload = read_workbook(data)
        if upload.export_id != session.baseline.export_id:
            raise WorkbookError("Workbook export ID does not match.")
        plan = plan_merge(upload, session.baseline, crm.read_excel_sync_snapshot())
        preview = _preview(plan, session.baseline)
        if not current():
            return True
        sent_preview = await update.message.reply_document(
            document=preview, filename="crm_sync_preview.txt",
            caption="Complete Excel sync preview. No CRM records have been changed.",
        )
        if not current():
            return True
        if plan.conflicts and not plan.errors:
            if isinstance(sent_preview, Message):
                review = ConflictReview(
                    upload, plan.conflicts, (), min(session.expires_at, monotonic() + CONFIRM_TTL_SECONDS),
                    sent_preview.message_id,
                )
                await _offer_conflict(update.message, session, review, current)
        else:
            await _offer_confirmation(update.message, session, plan, sent_preview, current)
        if current():
            session.upload = None
    except Exception:
        log_event("request_failed")
        if current():
            await update.message.reply_text(
                "Could not preview this workbook. Verify its format, size, and active export, then retry."
            )
    finally:
        _active_uploads -= 1
        if session.upload is ticket or session.upload is None:
            session.receiving = False
    return True
