"""Owner-only Excel export and preview sessions. No CRM mutation entry point."""
import asyncio
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from app_config import ConfigurationError, read_app_env
from authorization import allowed_chat, authorized, rejection_category
from crm_logging import log_event
from excel_sync import ExportBaseline, FIELDS, MAX_BYTES, WorkbookError, export_workbook, plan_merge, read_workbook
from voice_transcription import download_telegram_file


EXPORT_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_ACTIVE_EXPORTS = 4
MAX_BASELINE_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_BYTES = 16 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 20
EXPORT_HELP = (
    "Edit the Clients sheet. Keep Sync, headers, UUIDs and row handles unchanged. "
    "For a new client, enter NEW in client_uuid and leave row_handle blank. "
    "Blank existing cells leave CRM values unchanged. To clear an optional field, "
    "blank its cell and list the column name in clear_fields (comma-separated). "
    "Use YYYY-MM-DD for dates. Run /sync_clients before uploading or /cancel_excel_sync to cancel. "
    "This export expires in seven days and can contain sensitive client information."
)


@dataclass(eq=False, repr=False)
class ExportSession:
    environment: str
    expires_at: float
    baseline: ExportBaseline | None = None
    upload: object | None = None
    receiving: bool = False


exports: dict[tuple[int, int], ExportSession] = {}
_active_exports = 0
_active_uploads = 0


def _key(update):
    user, chat = update.effective_user, update.effective_chat
    return (user.id, chat.id) if user is not None and chat is not None else None


def _environment(update):
    if (update.message is None or not authorized(update)
            or getattr(update.effective_chat, "type", None) != "private"):
        return None
    try:
        environment = read_app_env()
    except ConfigurationError:
        return None
    return environment if environment in {"development", "testing"} else None


def _live(update, key, session):
    if exports.get(key) is not session:
        return False
    if session.expires_at <= monotonic() or _environment(update) != session.environment:
        del exports[key]
        return False
    return True


def observe_access(update):
    """Retire this actor's affected sessions even when a handler rejects access."""
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    if type(user_id) is not int or user_id <= 0 or getattr(user, "is_bot", None) is not False:
        return
    owner_revoked = rejection_category(update) == "owner_not_allowed"
    try:
        environment = read_app_env()
    except ConfigurationError:
        environment = None
    for key, session in tuple(exports.items()):
        if key[0] == user_id and (owner_revoked or not allowed_chat(key[1]) or session.environment != environment):
            del exports[key]


def has_upload_session(update):
    session = exports.get(_key(update))
    return session is not None and session.upload is not None


async def export_clients(update, crm):
    global _active_exports
    environment = _environment(update)
    if environment is None:
        return
    key = _key(update)
    now = monotonic()
    for expired in [key for key, session in exports.items() if session.expires_at <= now]:
        del exports[expired]
    if _active_exports >= MAX_ACTIVE_EXPORTS or (key not in exports and len(exports) >= MAX_ACTIVE_EXPORTS):
        await update.message.reply_text("Excel export capacity is full. Try again later.")
        return
    session = ExportSession(environment, now + EXPORT_TTL_SECONDS)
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
    if _environment(update) is None:
        return
    key = _key(update)
    session = exports.get(key)
    if session is None or not _live(update, key, session) or session.baseline is None:
        await update.message.reply_text("Use /export_clients to obtain an active Excel workbook first.")
        return
    ticket = object()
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
    if _environment(update) is None:
        return
    exports.pop(_key(update), None)
    await update.message.reply_text("Excel sync canceled. No CRM records were changed.")


def _preview(plan, baseline):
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
    for error in plan.errors:
        line(f"\nError: {error}")
    output.seek(0)
    return output


async def handle_document(update, context, crm) -> bool:
    global _active_uploads
    key = _key(update)
    session = exports.get(key)
    if update.message is None or session is None or session.upload is None:
        return False
    if not _live(update, key, session):
        if _environment(update) is not None:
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
        await update.message.reply_document(
            document=preview, filename="crm_sync_preview.txt",
            caption="Complete Excel sync preview. No CRM records were changed. No apply action is available.",
        )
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
