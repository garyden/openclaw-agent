from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, MessageHandler, ContextTypes, TypeHandler, filters
from telegram.error import TelegramError

import asyncio
import os
import re
import json
import tempfile
import excel_sync_telegram as excel_sync_ui
from pathlib import Path
from crm_logging import (
    configure_logging, log_event, log_telegram_error, log_draft_diagnostic,
    log_lifecycle_failure,
)
from voice_draft_diagnostics import VoiceDraftDiagnostics, analyze_synthetic_transcript
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from secrets import token_urlsafe
from xml.etree.ElementTree import ParseError
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from openai import OpenAI

from app_config import load_settings, read_app_env, ConfigurationError, set_excel_sync_startup
from authorization import (
    allowed_chat, authorized, client_delete_rejection, crm_user_only, owner_only,
    rejection_category, set_authorization_environment,
)
from natural_crm import NaturalCRM, parse_request as parse_crm_request
from ai_parser import parse_user_intent
from utils import debug, parse_city_state
from town_analyzer import analyze_town, format_town_report
from report_builder import build_property_town_report
from pipeline import run_town_pipeline
from client_manager import ClientManager
from client_identity import ClientIdentityError
from client_lookup_session import PendingClientLookup, claim_lookup
from client_reference import parse_voice_lookup_name, resolve_client_reference, voice_lookup_name_span
from chinese_name_matcher import MatchResult, contains_han, dependencies_ready, scan_names
from client_importer import (
    build_import_preview,
    format_import_preview,
    parse_client_workbook,
)
from agent_profile import load_agent_profile
from daily_brief import build_daily_brief, application_today
from tour import format_tour_menu, format_tour_topic
from email_generator import generate_birthday_email
from email_sender import send_email
from voice_transcription import (
    Outcome, TOUR_NUMBERS, TranscriptionNotAuthorized, TranscriptionRejected, VoiceAudioRejected, check_voice_metadata,
    check_audio_size, download_voice_file, transcribe_file,
)

from memory_manager import (
    load_memory,
    append_fact,
    append_preference,
    append_property,
    delete_property,
    clear_all_properties,
    summarize_properties,
)

from property_analyzer import (
    auto_extract_house_info,
    normalize_to_analysis_text,
    analyze_house,
)

from scoring import (
    final_investment_decision,
    find_best_properties,
    find_deals_by_filters,
    compare_properties,
)

DEBUG = False
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
crm = None  # Initialized explicitly after validated startup.
agent_profile = load_agent_profile()
openai_client = None
VOICE_ENABLED = True
VOICE_TRANSCRIPTION_MODEL = "gpt-transcribe"
voice_slot = asyncio.Lock()
VOICE_GUIDANCE = "没听清这条语音。请用中文或英文再说一次，也可以输入文字。 / Please try again in Chinese or English, or type your request."
VOICE_LOOKUP_GUIDANCE = "请输入一位客户的完整姓名。 / Please type the full name of one client using /get_client."
VOICE_UNAVAILABLE = "语音识别暂时不可用。请稍后重试或输入文字。 / Voice transcription is temporarily unavailable. Please try again later or type your request."


def get_openai_client():
    global openai_client
    if openai_client is None and os.getenv("OPENAI_API_KEY"):
        openai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return openai_client


def initialize_runtime():
    global TOKEN, crm, VOICE_ENABLED, VOICE_TRANSCRIPTION_MODEL
    settings = load_settings()
    crm = ClientManager(settings.crm_memory_path)
    set_authorization_environment(settings.app_env, settings.client_delete_user_ids)
    set_excel_sync_startup(settings)
    TOKEN = settings.token
    VOICE_ENABLED = settings.voice_enabled
    VOICE_TRANSCRIPTION_MODEL = settings.voice_transcription_model
    return settings

pending_email_drafts = {}
EMAIL_SEND_PREVIEW_TTL_SECONDS = 300
pending_client_imports = {}
pending_client_actions = {}


@dataclass(frozen=True, repr=False)
class PendingDeletion:
    request_id: str
    user_id: int
    chat_id: int
    client_id: str
    fingerprint: str
    display_name: str
    created_at: float
    expires_at: float
    armed: bool = False
    preview_message_id: int | None = None


pending_deletions: dict[tuple[int, int], PendingDeletion] = {}
DELETE_TTL_SECONDS = 300
DELETE_CALLBACK_PREFIX = "del1:"
DELETE_CALLBACK_DATA = re.compile(r"del1:([A-Za-z0-9_-]{22}):(confirm|cancel)", re.ASCII)


pending_client_lookups: dict[tuple[int, int], PendingClientLookup] = {}
CLIENT_LOOKUP_TTL_SECONDS = 300
LOOKUP_CALLBACK_PREFIX = "lk1:"
LOOKUP_CALLBACK_DATA = re.compile(r"lk1:([A-Za-z0-9_-]{32}):(c|s:([1-3]))", re.ASCII)

pending_tours = set()
natural_crm = NaturalCRM(profile=agent_profile)
voice_draft_diagnostics = VoiceDraftDiagnostics()
_daily_brief_last_sent = {}
CLIENT_IMPORT_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "assets",
    "client_import_template.xlsx",
)
DEFAULT_DAILY_BRIEF_TIME = "08:00"
DEFAULT_DAILY_BRIEF_TIMEZONE = "America/New_York"
VOICE_CLIENT_UPDATE_FIELDS = {
    "status",
    "notes",
    "next_followup",
    "last_contact",
    "phone",
    "email",
    "budget",
    "areas",
    "requirements",
}
VOICE_ROUTER_INTENTS = {
    "list_clients",
    "get_client",
    "update_client",
    "delete_client",
    "generate_birthday_email",
    "unknown",
}


DELETE_CLIENT_DENIAL = "您没有删除客户的权限。 / You don't have permission to delete clients."
DELETE_PRIVATE_CHAT = "请在与机器人的私聊中删除客户。 / Use the bot's private chat to delete clients."


def pending_key(update: Update) -> tuple[int, int] | None:
    user = update.effective_user
    chat = update.effective_chat
    return (user.id, chat.id) if user is not None and chat is not None else None


def store_pending_email_draft(key: tuple[int, int], client: dict, draft: dict) -> None:
    pending_email_drafts[key] = {
        "client_name": client.get("name", ""),
        "draft": draft,
    }


def get_pending_email_draft(record: dict | None) -> dict | None:
    if not isinstance(record, dict):
        return None

    draft = record.get("draft")
    if isinstance(draft, dict):
        return draft

    if "subject" in record or "body" in record:
        return record

    return None


def get_pending_email_client_name(record: dict | None) -> str:
    if not isinstance(record, dict):
        return ""

    return str(record.get("client_name") or "").strip()


def handle_analyze_town(user_text: str) -> str:
    parsed = parse_user_intent(user_text)

    city = parsed.get("city")
    state = parsed.get("state")

    if not city:
        return "请告诉我你要分析哪个 town，比如：Princeton NJ"

    if not state:
        state = "NJ"

    result = run_town_pipeline(city, state)

    if not result.get("success"):
        return result.get("message", f"{city}, {state} 的 town 分析失败")

    return result.get("report", f"{city}, {state} 分析完成，但没有生成报告")


def run_property_pipeline(info: dict, analysis_text: str, analysis_data: dict) -> tuple[str, bool]:
    city, state = parse_city_state(info.get("location", ""))

    town_result = analyze_town(city, state)
    final_result = final_investment_decision(analysis_data, town_result)

    saved = append_property(
        info["address"],
        info["price"],
        info["size"],
        info["rent"],
        info["location"],
        analysis_data["ratio_percent"],
        analysis_data["yield_percent"],
        analysis_data["health"],
        analysis_data["advice"],
        info["hoa"],
        info["tax"],
        info["insurance"],
        info["maintenance"],
        info["vacancy"],
        analysis_data["loan_amount"],
        analysis_data["monthly_mortgage"],
        analysis_data["cashflow_after_debt"],
        final_result["property_score"],
        final_result["town_score"],
        final_result["final_score"],
        final_result["grade"],
        final_result["decision"],
    )

    final_text = build_property_town_report(
        info,
        analysis_text,
        town_result,
        final_result
    )

    return final_text, saved


def parse_delete_address(user_text: str) -> str:
    parts = re.split(r"[:：]", user_text, maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Hi, I am your real estate copilot.\n\n"
        "I can help you manage clients, update follow-ups by voice, draft birthday emails, "
        "revise drafts, and help owners send reviewed emails.\n\n"
        "Type /tour for a guided introduction or /help to see examples."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    deletion_help = (
        "/delete_client Mary Lee or say ‘remove Mary Lee’ by voice.\n"
        "Use the request-specific confirmation or cancellation command in the preview within five minutes.\n\n"
        if client_delete_allowed(update) else ""
    )
    await update.message.reply_text(
        "Here are the main things you can do:\n"
        "Use /tour for a short guided introduction.\n\n"
        "Add client:\n"
        "/add_client name=Mary Lee | phone=732-555-0100 | email=mary@example.com\n\n"
        "List clients:\n"
        "/list_clients\n"
        "Voice: list clients\n\n"
        "Import clients from Excel (Owner only):\n"
        "/client_import_template\n"
        "/import_clients\n\n"
        "Daily brief:\n"
        "/daily_brief\n\n"
        "Get client:\n"
        "/get_client Mary Lee\n"
        "Voice: get client Mary Lee\n\n"
        "Update client:\n"
        "Voice: update client Mary Lee, status touring, next follow up 2026 July 10\n\n"
        f"{deletion_help}"
        "Generate birthday email:\n"
        "/generate_birthday_email Mary Lee\n"
        "Voice: generate birthday email for Mary Lee\n\n"
        "Revise email draft:\n"
        "Voice after a draft: make it warmer\n"
        "Voice after a draft: add a more personal closing\n\n"
        "Send reviewed draft (Owner only):\n"
        "/send_last_email to review before sending\n"
        "/confirm_send_email to send\n"
        "/cancel_email to discard your draft (both roles)"
    )


async def tour_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    if key is None:
        await update.message.reply_text("Could not identify the current Telegram user.")
        return

    pending_tours.add(key)
    profile_name = str(agent_profile.get("agent_name") or "").strip()
    await update.message.reply_text(format_tour_menu(profile_name))


async def cancel_tour_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    if key is None or key not in pending_tours:
        await update.message.reply_text("No guided tour is currently active.")
        return

    pending_tours.remove(key)
    await update.message.reply_text(
        "Tour finished. You can use /tour anytime, or /help for command examples."
    )


async def handle_tour_reply(update: Update, user_text: str) -> bool:
    key = pending_key(update)
    if key is None or key not in pending_tours:
        return False

    # Read-only follow-up queries/drafts may interrupt guidance; numeric tour replies still work.
    request = parse_crm_request(user_text)
    if (request is not None and request['intent'] in {'followup_query', 'followup_email'}
            or user_text.strip() not in {'1', '2', '3', '4', '5'} and natural_crm.has_pending_draft(update)):
        return False

    topic = format_tour_topic(user_text, can_delete=client_delete_allowed(update))
    if topic is None:
        await update.message.reply_text(
            "Please reply with a number from 1 to 5, or use /cancel_tour."
        )
        return True

    await update.message.reply_text(topic)
    return True


async def add_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    text = update.message.text or ""
    parts = text.split(maxsplit=1)

    if len(parts) < 2:
        await update.message.reply_text(
            "Usage:\n/add_client name=John Smith | phone=123 | email=john@example.com"
        )
        return

    try:
        client = crm.add_client_from_text(parts[1])
        await update.message.reply_text(f"Client added: {client['name']}")
    except Exception as exc:
        log_event("request_failed")
        await update.message.reply_text(f"Could not add client: {exc}")


async def list_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clients = crm.list_clients()
    await update.message.reply_text(format_clients_list(clients))


async def client_import_template_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not os.path.exists(CLIENT_IMPORT_TEMPLATE_PATH):
        await update.message.reply_text("Client import template is unavailable.")
        return

    with open(CLIENT_IMPORT_TEMPLATE_PATH, "rb") as template_file:
        await update.message.reply_document(
            document=template_file,
            filename="client_import_template.xlsx",
            caption="Fill the Clients sheet, then use /import_clients and upload this file.",
        )


async def export_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await excel_sync_ui.export_clients(update, crm)


async def sync_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await excel_sync_ui.start_upload(update)


async def cancel_excel_sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending = await excel_sync_ui.cancel(update)
    if pending is not None:
        await clear_preview_keyboard(context.bot, update.effective_chat.id, pending.message_id)


async def confirm_excel_sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    parts = (update.message.text or "").split()
    pending = excel_sync_ui.claim(update, parts[1]) if len(parts) == 2 else None
    if pending is None:
        if excel_sync_ui.can_confirm(update):
            await update.message.reply_text("No active Excel sync matches this request. Use the confirmation command from your preview.")
        return
    feedback = excel_sync_ui.apply_claimed(update, crm, pending)
    try:
        await update.message.reply_text(feedback)
    finally:
        await clear_preview_keyboard(context.bot, update.effective_chat.id, pending.message_id)


async def handle_client_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (update.message is not None and authorized(update) and excel_sync_ui.has_upload_session(update)
            and pending_client_imports.get(pending_key(update), {}).get("status") == "awaiting_upload"):
        await update.message.reply_text(
            "Both Excel sync and legacy import are waiting for a workbook. "
            "Use /cancel_excel_sync to keep legacy import, or /cancel_import_clients to keep Excel sync. "
            "Then upload the workbook again."
        )
        return
    if not await excel_sync_ui.handle_document(update, context, crm) and authorized(update):
        await handle_client_import_document(update, context)


async def import_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    if key is None:
        await update.message.reply_text("Could not identify the current Telegram user.")
        return

    pending_client_imports[key] = {"status": "awaiting_upload"}
    await update.message.reply_text(
        "Please upload the completed client_import_template.xlsx file.\n"
        "No clients will be imported until you use /confirm_import_clients."
    )


async def handle_client_import_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = pending_key(update)
    document = update.message.document if update.message is not None else None
    if key is None or document is None:
        return
    if pending_client_imports.get(key, {}).get("status") != "awaiting_upload":
        await update.message.reply_text("Use /import_clients before uploading an Excel file.")
        return

    file_name = str(getattr(document, "file_name", "") or "")
    if not file_name.casefold().endswith(".xlsx"):
        await update.message.reply_text("Please upload an .xlsx file.")
        return

    temp_path = ""
    try:
        telegram_file = await context.bot.get_file(document.file_id)
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as temp_file:
            temp_path = temp_file.name
        await telegram_file.download_to_drive(temp_path)

        rows = parse_client_workbook(temp_path)
        preview = build_import_preview(rows, crm.list_clients())
        pending_client_imports[key] = {
            "status": "ready_for_confirmation",
            "preview": preview,
        }
        await update.message.reply_text(format_import_preview(preview))
    except Exception as exc:
        pending_client_imports[key] = {"status": "awaiting_upload"}
        await update.message.reply_text(f"Could not read client workbook: {exc}")
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


async def confirm_import_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    record = pending_client_imports.get(key) if key is not None else None
    if not record or record.get("status") != "ready_for_confirmation":
        await update.message.reply_text("There is no client import waiting for confirmation.")
        return

    ready = record["preview"]["ready"]
    if not ready:
        await update.message.reply_text(
            "There are no valid new clients to import. Use /cancel_import_clients."
        )
        return

    try:
        imported = crm.add_clients_batch(ready)
    except Exception as exc:
        log_event("request_failed")
        await update.message.reply_text(
            f"Client import was not applied: {exc}\n"
            "No partial batch was written. Upload a new workbook to try again."
        )
        return

    del pending_client_imports[key]
    await update.message.reply_text(
        f"Client import complete: {len(imported)} clients added."
    )


async def cancel_import_clients_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    if key is None or key not in pending_client_imports:
        await update.message.reply_text("There is no pending client import.")
        return

    del pending_client_imports[key]
    await update.message.reply_text("Client import canceled. No clients were added.")


async def daily_brief_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = pending_key(update)
    await update.message.reply_text(build_daily_brief_message(key))


def build_daily_brief_message(key: tuple[int, int] | None, today: date | None = None) -> str:
    clients = crm.list_clients()
    pending_drafts = get_pending_draft_summaries(key)
    if today is None:
        brief = build_daily_brief(clients, pending_drafts)
    else:
        brief = build_daily_brief(clients, pending_drafts, today=today)
    return format_daily_brief(brief, agent_profile.get("agent_name", ""))


def load_daily_brief_schedule() -> dict | None:
    enabled = str(os.getenv("DAILY_BRIEF_ENABLED", "")).strip().casefold()
    if enabled not in {"1", "true", "yes", "on"}:
        return None

    raw_chat_id = str(os.getenv("DAILY_BRIEF_CHAT_ID", "")).strip()
    try:
        chat_id = int(raw_chat_id)
    except ValueError:
        debug("DAILY_BRIEF_CHAT_ID is missing or invalid; automatic Daily Brief disabled")
        return None

    raw_time = str(
        os.getenv("DAILY_BRIEF_TIME", DEFAULT_DAILY_BRIEF_TIME)
    ).strip()
    try:
        send_time = datetime.strptime(raw_time, "%H:%M").time()
    except ValueError:
        debug("DAILY_BRIEF_TIME must use HH:MM; automatic Daily Brief disabled")
        return None

    timezone_name = str(
        os.getenv("DAILY_BRIEF_TIMEZONE", DEFAULT_DAILY_BRIEF_TIMEZONE)
    ).strip()
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        debug("DAILY_BRIEF_TIMEZONE is invalid; automatic Daily Brief disabled")
        return None

    return {
        "chat_id": chat_id,
        "timezone_name": timezone_name,
        "send_time": time(
            send_time.hour,
            send_time.minute,
            tzinfo=timezone,
        ),
    }


async def automatic_daily_brief_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data if context.job is not None else {}
    chat_id = data.get("chat_id")
    timezone_name = data.get("timezone_name", DEFAULT_DAILY_BRIEF_TIMEZONE)
    if not isinstance(chat_id, int):
        debug("Automatic Daily Brief skipped because chat ID is invalid")
        return

    try:
        today = application_today(timezone_name=timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        debug("Automatic Daily Brief skipped because timezone is invalid")
        return

    if not allowed_chat(chat_id):
        return

    if _daily_brief_last_sent.get(chat_id) == today:
        debug("Automatic Daily Brief already sent today; skipping duplicate")
        return

    text = build_daily_brief_message((chat_id, chat_id), today=today)
    await context.bot.send_message(chat_id=chat_id, text=text)
    _daily_brief_last_sent[chat_id] = today


def register_automatic_daily_brief(app) -> bool:
    schedule = load_daily_brief_schedule()
    if schedule is None or not allowed_chat(schedule["chat_id"]):
        return False

    job_queue = getattr(app, "job_queue", None)
    if job_queue is None:
        debug(
            "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue] "
            "to enable automatic Daily Brief"
        )
        return False

    job_queue.run_daily(
        automatic_daily_brief_job,
        time=schedule["send_time"],
        data={
            "chat_id": schedule["chat_id"],
            "timezone_name": schedule["timezone_name"],
        },
        name=f"daily_brief_{schedule['chat_id']}",
    )
    return True


def get_pending_draft_summaries(key: tuple[int, int] | None) -> list[dict]:
    if key is None:
        return []

    record = pending_email_drafts.get(key)
    draft = get_pending_email_draft(record)
    if draft is None:
        return []

    return [
        {
            "purpose": "birthday",
            "client_name": get_pending_email_client_name(record),
            "subject": str(draft.get("subject") or "").strip(),
        }
    ]


def format_daily_brief(brief: dict, agent_name: str = "") -> str:
    name = str(agent_name or "").strip()
    lines = [f"Good morning, {name}." if name else "Good morning."]

    if not any(
        brief.get(field)
        for field in (
            "overdue_followups",
            "followups_due_today",
            "birthdays_today",
            "pending_drafts",
        )
    ):
        return "\n\n".join(lines + ["You have no urgent CRM tasks today."])

    lines.extend(["", "Today's priorities"])

    overdue = brief.get("overdue_followups") or []
    if overdue:
        lines.extend(["", "Overdue follow-ups"])
        for item in overdue:
            days = item.get("days_overdue", 0)
            unit = "day" if days == 1 else "days"
            lines.append(f"- {item.get('client_name', '')} — overdue by {days} {unit}")

    due_today = brief.get("followups_due_today") or []
    if due_today:
        lines.extend(["", "Follow-ups due today"])
        lines.extend(f"- {item.get('client_name', '')}" for item in due_today)

    birthdays = brief.get("birthdays_today") or []
    if birthdays:
        lines.extend(["", "Birthdays"])
        lines.extend(f"- {item.get('client_name', '')}" for item in birthdays)

    drafts = brief.get("pending_drafts") or []
    if drafts:
        lines.extend(["", "Drafts waiting for review"])
        for item in drafts:
            purpose = str(item.get("purpose") or "email").strip().capitalize()
            client_name = str(item.get("client_name") or "").strip()
            label = f"{purpose} email"
            lines.append(f"- {label} for {client_name}" if client_name else f"- {label}")

    action = brief.get("suggested_action")
    if action:
        lines.extend(["", "Suggested first action", f"- {_format_suggested_action(action)}"])

    return "\n".join(lines)


def _format_suggested_action(action: dict) -> str:
    kind = action.get("kind")
    client_name = str(action.get("client_name") or "").strip()
    if kind in {"overdue_followup", "followup_due_today"}:
        return f"Follow up with {client_name}"
    if kind == "birthday":
        return f"Wish {client_name} a happy birthday"
    if kind == "pending_draft":
        purpose = str(action.get("purpose") or "email").strip()
        return f"Review the {purpose} email for {client_name}" if client_name else "Review the email draft"
    return "Review today's priorities"


async def get_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    parts = text.split(maxsplit=1)

    if len(parts) < 2:
        await update.message.reply_text("Usage:\n/get_client John Smith")
        return

    client_name = parts[1].strip()
    client = crm.get_client(client_name)
    if not client:
        await update.message.reply_text(format_client_not_found_reply(client_name))
        return

    await update.message.reply_text(crm.format_client_report(client))


def invalidate_client_lookups(update: Update, rejection: str | None, *, callback=False) -> None:
    user = getattr(update, "effective_user", None)
    if (not callback and getattr(update, "message", None) is None) or getattr(user, "is_bot", None) is not False:
        return
    user_id = getattr(user, "id", None)
    if type(user_id) is not int or user_id <= 0:
        return
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    now = monotonic()
    for key, request in tuple(pending_client_lookups.items()):
        if request.expires_at <= now or (
            key[0] == user_id and (
                rejection == "owner_not_allowed"
                or (rejection == "chat_not_allowed" and key[1] == chat_id)
                or not allowed_chat(key[1])
            )
        ):
            del pending_client_lookups[key]


def client_lookup_authorized(update: Update, *, callback=False) -> bool:
    rejection = rejection_category(update, allow_daily_users=True)
    invalidate_client_lookups(update, rejection, callback=callback)
    return rejection is None


def observe_pending_crm_access(update: Update):
    client_lookup_authorized(update)
    excel_sync_ui.observe_access(update)


async def observe_crm_access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    observe_pending_crm_access(update)


def lookup_name_key(name: str) -> str:
    return " ".join(name.casefold().split())


def chinese_lookup_matches(name: str, records: list[dict]) -> list[dict] | None:
    """Rank every primary match. None means the collision check was incomplete."""
    results, complete = scan_names(name, (record["name"] for record in records))
    if not complete:
        return None
    ranks = {MatchResult.EXACT: 0, MatchResult.SCRIPT_EQUIVALENT: 1, MatchResult.HOMOPHONE: 2}
    ranked = sorted(
        ((ranks[result], record) for record, result in zip(records, results) if result in ranks),
        key=lambda item: (item[0], lookup_name_key(item[1]["name"]), item[1]["name"]),
    )
    return [record for _, record in ranked]


def fallback_lookup_matches(name: str, records: list[dict], *, chinese_lookup: bool) -> list[dict]:
    target = lookup_name_key(name)
    matches = [record for record in records if lookup_name_key(record["name"]) == target]
    if not matches:
        matches = [record for record in records if lookup_name_key(record["name"]).startswith(target + " ")]
    return matches or resolve_client_reference(
        name, records, candidate_limit=None if chinese_lookup else 3,
    )["candidates"]


def valid_lookup_choices(choices: list[dict], records: list[dict]) -> bool:
    return all(
        record["client_id"] and record["name"].isprintable()
        and sum(lookup_name_key(item["name"]) == lookup_name_key(record["name"]) for item in records) == 1
        for record in choices
    )


async def show_voice_client_lookup(update: Update, name: str) -> None:
    if update.message is None or not client_lookup_authorized(update):
        return
    key = pending_key(update)
    private = getattr(update.effective_chat, "type", None) == "private"
    if private:
        pending_client_lookups.pop(key, None)

    chinese_lookup = contains_han(name)
    if chinese_lookup:
        ready = dependencies_ready()
        if not client_lookup_authorized(update):
            return
        if not ready:
            await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
            return
        report, records = crm.read_voice_lookup(name, include_candidates=True)
    else:
        report, records = crm.read_voice_lookup(name)
    if not client_lookup_authorized(update):
        return

    matches = []
    if chinese_lookup:
        matches = chinese_lookup_matches(name, records)
        if not client_lookup_authorized(update):
            return
        if matches is None or len(matches) > 3 or not valid_lookup_choices(matches, records):
            await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
            return
        if len(matches) != 1 or matches[0]["name"] != name:
            report = None
    if report is not None:
        message = crm.format_client_report(report)
        if client_lookup_authorized(update):
            await update.message.reply_text(message)
        return
    if not matches:
        matches = fallback_lookup_matches(name, records, chinese_lookup=chinese_lookup)
        if chinese_lookup and (len(matches) > 3 or not valid_lookup_choices(matches, records)):
            await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
            return
    choices = matches[:3]
    if not choices:
        await update.message.reply_text(f"Client not found: {name}")
        return
    if not private:
        await update.message.reply_text("请在私聊中选择客户。 / Use the bot's private chat to select a client.")
        return

    if not chinese_lookup and not valid_lookup_choices(choices, records):
        await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
        return

    request = PendingClientLookup(
        token_urlsafe(24), tuple((item["client_id"], item["name"]) for item in choices),
        monotonic() + CLIENT_LOOKUP_TTL_SECONDS,
    )
    if not client_lookup_authorized(update):
        return
    pending_client_lookups[key] = request
    names = "\n".join(f"{number}. {display}" for number, (_, display) in enumerate(request.choices, 1))
    keyboard = [[InlineKeyboardButton(display, callback_data=f"{LOOKUP_CALLBACK_PREFIX}{request.token}:s:{number}")]
                for number, (_, display) in enumerate(request.choices, 1)]
    keyboard.append([InlineKeyboardButton("取消 / Cancel", callback_data=f"{LOOKUP_CALLBACK_PREFIX}{request.token}:c")])
    preview = None
    delivered = False
    try:
        preview = await update.message.reply_text(
            f"请选择客户。 / Select a client.\n{names}\n\n"
            f"/select_client {request.token} <choice>\n/cancel_client_lookup {request.token}",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        delivered = True
    except Exception:
        if pending_client_lookups.get(key) is request:
            raise
    finally:
        still_authorized = client_lookup_authorized(update)
        if pending_client_lookups.get(key) is request:
            if delivered and still_authorized:
                message_id = preview.message_id if isinstance(preview, Message) else None
                pending_client_lookups[key] = replace(request, armed=True, preview_message_id=message_id)
            else:
                del pending_client_lookups[key]


async def complete_client_lookup(update: Update, message: Message, request: PendingClientLookup,
                                 choice: int | None, *, callback=False):
    if not client_lookup_authorized(update, callback=callback):
        return
    if choice is None:
        await message.reply_text("已取消客户查询。 / Client lookup canceled.")
        return
    if request.expires_at <= monotonic():
        await message.reply_text("客户查询已过期。 / Client lookup expired. Start a new lookup.")
        return
    try:
        report = crm.read_selected_client(*request.choices[choice - 1])
    except (ClientIdentityError, ParseError, OSError):
        report = None
    if not client_lookup_authorized(update, callback=callback):
        return
    if report is None:
        await message.reply_text("客户记录已变化，请重新查询。 / The client record is unavailable or changed. Start a new lookup.")
        return
    report_text = crm.format_client_report(report)
    if not client_lookup_authorized(update, callback=callback):
        return
    if request.expires_at <= monotonic():
        await message.reply_text("客户查询已过期。 / Client lookup expired. Start a new lookup.")
        return
    await message.reply_text(report_text)


async def apply_client_lookup_command(update: Update, context: ContextTypes.DEFAULT_TYPE, *, selecting: bool):
    message = update.message
    if message is None or not client_lookup_authorized(update) or update.effective_chat.type != "private":
        return
    key = pending_key(update)
    args = (message.text or "").split()[1:]
    token = args[0] if len(args) == (2 if selecting else 1) else ""
    choice = None
    if selecting:
        choice = int(args[1]) if token and args[1] in {"1", "2", "3"} else 0
    result, request = claim_lookup(pending_client_lookups, key, token, choice, now=monotonic())
    if result == "invalid_choice":
        await message.reply_text("请选择列表中的编号。 / Choose a number from the preview.")
    elif request is None:
        await message.reply_text("没有可用的客户查询。 / No active client lookup for that request.")
    else:
        try:
            await complete_client_lookup(update, message, request, choice)
        finally:
            if request.preview_message_id is not None:
                await clear_preview_keyboard(context.bot, key[1], request.preview_message_id)


async def select_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await apply_client_lookup_command(update, context, selecting=True)


async def cancel_client_lookup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await apply_client_lookup_command(update, context, selecting=False)


def private_preview_callback(update: Update):
    """Accept callbacks only from accessible previews authored by this bot."""
    query = getattr(update, "callback_query", None)
    if query is None or not isinstance(query.data, str) or query.inline_message_id is not None:
        return None
    message = query.message
    if (not isinstance(message, Message) or message.chat.type != "private"
            or message.forward_origin is not None or message.sender_chat is not None
            or message.from_user is None or not message.from_user.is_bot):
        return None
    try:
        if message.from_user.id != query.get_bot().id:
            return None
    except RuntimeError:
        return None
    return query


def lookup_callback_action(update: Update):
    """Bind the lookup payload to the delivered preview."""
    query = private_preview_callback(update)
    action = LOOKUP_CALLBACK_DATA.fullmatch(query.data) if query is not None else None
    if action is None:
        return None
    token, _, number = action.groups()
    choice = int(number) if number is not None else None
    key = pending_key(update)
    request = pending_client_lookups.get(key)
    if (request is None or not request.armed or request.token != token
            or request.preview_message_id != query.message.message_id
            or (choice is not None and choice > len(request.choices))):
        return None
    return key, token, choice


def observe_lookup_callback_rejection(update: Update):
    if lookup_callback_action(update) is not None:
        client_lookup_authorized(update, callback=True)


async def clear_preview_keyboard(bot, chat_id: int, message_id: int):
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except TelegramError:
        log_event("request_failed")


async def finish_preview_callback(query, bot, chat_id: int | None, message_id: int | None, unavailable: str):
    try:
        await query.answer(None if message_id is not None else unavailable)
    except TelegramError:
        log_event("request_failed")
    finally:
        if message_id is not None:
            await clear_preview_keyboard(bot, chat_id, message_id)


async def handle_excel_sync_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    origin = private_preview_callback(update)
    action = (re.fullmatch(r"xls1:([A-Za-z0-9_-]{32}):(confirm|cancel)", origin.data, flags=re.ASCII)
              if origin is not None else None)
    pending = excel_sync_ui.claim(update, action[1], message_id=query.message.message_id) if action else None
    try:
        if pending is not None:
            feedback = (excel_sync_ui.apply_claimed(update, crm, pending, callback=True) if action[2] == "confirm"
                        else "Excel sync canceled. No CRM records were changed.")
            await query.message.reply_text(feedback)
    finally:
        await finish_preview_callback(
            query, context.bot, query.message.chat.id if pending is not None else None,
            pending.message_id if pending is not None else None,
            "Excel sync request unavailable.",
        )


async def handle_excel_conflict_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    origin = private_preview_callback(update)
    action = (re.fullmatch(r"xlc1:([A-Za-z0-9_-]{32}):(keep|use|cancel)", origin.data, flags=re.ASCII)
              if origin is not None else None)
    handled = False
    try:
        if action is not None:
            handled = await excel_sync_ui.resolve_conflict(update, origin.message, crm, action[1], action[2])
    finally:
        await finish_preview_callback(
            query, context.bot, origin.message.chat.id if handled else None,
            origin.message.message_id if handled else None, "Excel conflict review unavailable.",
        )


async def handle_client_lookup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    action = lookup_callback_action(update)
    request = None
    if action is not None and client_lookup_authorized(update, callback=True):
        key, token, choice = action
        _, request = claim_lookup(pending_client_lookups, key, token, choice, now=monotonic(),
                                  preview_message_id=query.message.message_id)
    try:
        if request is not None:
            # Keep the claim and final authorization check ahead of any UI await.
            await complete_client_lookup(update, query.message, request, choice, callback=True)
    finally:
        await finish_preview_callback(
            query, context.bot, key[1] if request is not None else None,
            request.preview_message_id if request is not None else None,
            "客户查询不可用。 / Client lookup unavailable.",
        )


async def generate_birthday_email_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    text = update.message.text or ""
    parts = text.split(maxsplit=1)

    if len(parts) < 2:
        await update.message.reply_text("Usage:\n/generate_birthday_email John Smith")
        return

    client_name = parts[1].strip()
    client = crm.get_client(client_name)
    if not client:
        await update.message.reply_text(format_client_not_found_reply(client_name))
        return

    draft = generate_birthday_email(client, agent_profile)
    if (key := pending_key(update)) is not None:
        store_pending_email_draft(key, client, draft)

    await update.message.reply_text(format_email_draft_reply(draft))


def email_send_content(record: dict, draft: dict) -> tuple[str, str, str]:
    client_name = get_pending_email_client_name(record)
    client = crm.get_client(client_name) if client_name else None
    return ((client or {}).get("email", "").strip(), draft.get("subject", ""), draft.get("body", ""))


async def send_last_email_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None or not authorized(update):
        return
    key = pending_key(update)
    pending_record = pending_email_drafts.get(key) if key is not None else None
    draft = get_pending_email_draft(pending_record)

    if draft is None:
        await update.message.reply_text("No pending email draft.")
        return

    pending_record.pop("send_preview", None)
    content = email_send_content(pending_record, draft)
    if not content[0]:
        await update.message.reply_text("Client does not have an email address.")
        return

    preview = format_email_send_preview(*content)
    if len(preview.encode("utf-16-le")) // 2 <= 4096:
        await update.message.reply_text(preview)
    else:
        for offset in range(0, len(preview), 2000):
            await update.message.reply_text(preview[offset:offset + 2000])
    if pending_email_drafts.get(key) is pending_record and get_pending_email_draft(pending_record) is draft:
        pending_record["send_preview"] = (content, monotonic() + EMAIL_SEND_PREVIEW_TTL_SECONDS)


async def confirm_send_email_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None or not authorized(update):
        return
    key = pending_key(update)
    pending_record = pending_email_drafts.get(key) if key is not None else None
    draft = get_pending_email_draft(pending_record)

    if draft is None:
        await update.message.reply_text("No pending email draft.")
        return

    if read_app_env() != "production":
        await update.message.reply_text("Email sending is disabled outside production.")
        return

    preview = pending_record.pop("send_preview", None)
    if preview is None or monotonic() >= preview[1]:
        await update.message.reply_text("Run /send_last_email for a fresh send preview first.")
        return

    content, _ = preview
    if email_send_content(pending_record, draft) != content:
        await update.message.reply_text("The email changed. Run /send_last_email to review it again.")
        return

    try:
        send_email(*content)
    except Exception:
        log_event("request_failed")
        await update.message.reply_text(
            "Could not confirm email delivery. Check delivery before requesting a new send preview."
        )
        return

    del pending_email_drafts[key]
    await update.message.reply_text("Email sent successfully.")


async def cancel_email_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    key = pending_key(update)
    if key is None or key not in pending_email_drafts:
        await update.message.reply_text("No pending email draft.")
        return

    del pending_email_drafts[key]
    await update.message.reply_text("Email draft canceled.")


def format_clients_list(clients: list[dict]) -> str:
    if not clients:
        return "No clients found."

    lines = [
        f"- {client.get('name', '')} | {client.get('status', '')} | {client.get('phone', '') or '-'}"
        for client in clients
    ]
    return "Clients:\n" + "\n".join(lines)


def format_email_draft_reply(draft: dict, title: str = "Birthday email draft") -> str:
    return (
        f"{title}. Please review before sending.\n\n"
        f"Subject: {draft.get('subject', '')}\n\n"
        f"{draft.get('body', '')}"
    )


def format_email_send_preview(email_address: str, subject: str, body: str) -> str:
    return (
        "Ready to send this email?\n\n"
        f"To: {email_address}\n"
        f"Subject: {subject}\n\n"
        f"{body}\n\n"
        "/confirm_send_email to send within 5 minutes\n"
        "/cancel_email to cancel"
    )


def format_client_not_found_reply(client_name: str) -> str:
    reply = f"Client not found: {client_name}"
    suggestion = crm.suggest_client_name(client_name) if client_name.strip() else None
    if isinstance(suggestion, str) and suggestion.strip():
        reply += f"\nDid you mean: {suggestion}?"
    return reply


def resolve_spoken_client(
    client_name: str, *, assume_exact_if_clients_unavailable: bool = False
) -> dict:
    exact_client = crm.get_client(client_name)
    if isinstance(exact_client, dict) and exact_client:
        return {
            "status": "exact",
            "client": exact_client,
            "candidates": [exact_client],
            "score": 1.0,
        }
    clients = crm.list_clients()
    if not isinstance(clients, list) and assume_exact_if_clients_unavailable:
        # Production CRM always returns a list; this supports lightweight test doubles.
        client = {"name": client_name}
        return {
            "status": "exact",
            "client": client,
            "candidates": [client],
            "score": 1.0,
        }
    return resolve_client_reference(
        client_name,
        clients if isinstance(clients, list) else [],
    )


def format_ambiguous_client_reply(client_name: str, resolution: dict) -> str:
    names = [
        str(client.get("name") or "").strip()
        for client in resolution.get("candidates", [])
        if str(client.get("name") or "").strip()
    ]
    return (
        f"I found multiple possible matches for: {client_name}\n"
        + "\n".join(f"- {name}" for name in names)
        + "\nPlease say or type the full client name."
    )


def observe_client_delete_rejection(update: Update, *, callback=False) -> str | None:
    rejection = client_delete_rejection(update)
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    if ((callback or getattr(update, "message", None) is not None) and getattr(user, "is_bot", None) is False
            and type(getattr(user, "id", None)) is int and type(getattr(chat, "id", None)) is int):
        if rejection in {"owner_not_allowed", "deletion_not_allowed"} and allowed_chat(chat.id):
            for key in [key for key in pending_deletions if key[0] == user.id]:
                del pending_deletions[key]
        elif rejection == "chat_not_allowed":
            pending_deletions.pop((user.id, chat.id), None)
    return rejection


async def require_client_delete(update: Update) -> bool:
    if update.message is None:
        return False
    rejection = observe_client_delete_rejection(update)
    if rejection is None:
        return True
    if rejection == "private_chat_required" and update.effective_chat.type in {"group", "supergroup"}:
        await update.message.reply_text(DELETE_PRIVATE_CHAT)
    elif rejection in {"deletion_not_allowed", "private_chat_required"}:
        await update.message.reply_text(DELETE_CLIENT_DENIAL)
    return False


def client_delete_allowed(update: Update, *, callback=False) -> bool:
    return observe_client_delete_rejection(update, callback=callback) is None


async def delete_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    parts = (update.message.text or "").split(maxsplit=1)
    await prepare_delete_client(update, parts[1].strip() if len(parts) == 2 else "")


async def prepare_delete_client(update: Update, client_name: str) -> bool:
    if not await require_client_delete(update):
        return True
    key = pending_key(update)
    pending_deletions.pop(key, None)
    now = monotonic()
    # Requests are inserted in deadline order. Limit cleanup work per request.
    for _ in range(16):
        oldest = next(iter(pending_deletions), None)
        if oldest is None or pending_deletions[oldest].expires_at > now:
            break
        del pending_deletions[oldest]

    if not client_name:
        await update.message.reply_text("请提供客户全名。 / Use /delete_client <full client name>.")
        return True
    try:
        identity = crm.resolve_client_identity(client_name)
    except ClientIdentityError:
        await update.message.reply_text(
            "无法确认唯一客户身份。 / Cannot identify a unique client with a valid ID."
        )
        return True
    except (OSError, RuntimeError, ConfigurationError, ParseError):
        log_event("request_failed")
        await update.message.reply_text("无法读取客户记录。 / Could not read the client record.")
        return True
    if identity is None:
        await update.message.reply_text("未找到完全匹配的客户。 / No exact client match. Use the full name.")
        return True

    created_at = monotonic()
    request = PendingDeletion(token_urlsafe(16), *key, identity.client_id, identity.fingerprint,
                              identity.display_name, created_at, created_at + DELETE_TTL_SECONDS)
    pending_deletions[key] = request
    preview_options = {}
    if getattr(update.effective_chat, "type", None) == "private":
        prefix = f"{DELETE_CALLBACK_PREFIX}{request.request_id}:"
        preview_options["reply_markup"] = InlineKeyboardMarkup([[
            InlineKeyboardButton("确认删除 / Confirm Delete", callback_data=prefix + "confirm"),
            InlineKeyboardButton("取消 / Cancel", callback_data=prefix + "cancel"),
        ]])
    preview = None
    delivered = False
    report_failure = False
    try:
        preview = await update.message.reply_text(
            f"永久删除此客户？ / Permanently delete this client?\n{request.display_name}\n\n"
            "五分钟内有效。 / Expires in five minutes.\n"
            f"/confirm_delete_client {request.request_id}\n"
            f"/cancel_delete_client {request.request_id}",
            **preview_options,
        )
        delivered = True
    except Exception:
        log_event("request_failed")
    finally:
        if pending_deletions.get(key) is request:
            allowed = client_delete_allowed(update)
            if delivered and allowed and monotonic() < request.expires_at:
                message_id = preview.message_id if preview_options and isinstance(preview, Message) else None
                pending_deletions[key] = replace(request, armed=True, preview_message_id=message_id)
            else:
                pending_deletions.pop(key, None)
                report_failure = not delivered and allowed
    if report_failure:
        await update.message.reply_text("删除预览发送失败，请重新请求。 / Preview delivery failed. Start a new request.")
    return True


def claim_deletion_request(key, token: str, *, confirming: bool, preview_message_id: int | None = None):
    """Consume one matching request before either entry point awaits or mutates."""
    request = pending_deletions.get(key)
    if request is not None and monotonic() >= request.expires_at:
        del pending_deletions[key]
        request = None
    if (request is None or key != (request.user_id, request.chat_id)
            or request.request_id != token
            or (preview_message_id is not None and request.preview_message_id != preview_message_id)):
        return "unavailable", None
    if (confirming or preview_message_id is not None) and not request.armed:
        return "unarmed", None
    del pending_deletions[key]
    return "claimed", request


async def complete_deletion_request(update: Update, message: Message, request: PendingDeletion,
                                    *, confirming: bool, callback=False):
    if not confirming:
        await message.reply_text("已取消删除。 / Client deletion canceled.")
        return

    def may_delete():
        return client_delete_allowed(update, callback=callback) and monotonic() < request.expires_at

    try:
        deleted = crm.delete_client_if_unchanged(request.client_id, request.fingerprint,
                                                 may_delete=may_delete)
    except ClientIdentityError:
        deleted = False
    except Exception:
        log_event("request_failed")
        await message.reply_text(
            "请先核对客户列表，再发起新的删除请求。 / Verify the client list before starting a new deletion."
        )
        return

    if deleted:
        try:
            await message.reply_text("客户已删除。 / Client deleted.")
        except Exception:
            log_event("request_failed")
            await message.reply_text("请核对客户列表。 / Verify the current client list.")
    else:
        await message.reply_text(
            "请求已失效或记录已变化，请重新预览。 / Request invalid or record changed. Start a new preview."
        )


async def apply_deletion_command(update: Update, context: ContextTypes.DEFAULT_TYPE, *, confirming: bool):
    if not await require_client_delete(update):
        return
    parts = (update.message.text or "").split()
    if len(parts) != 2:
        command = "confirm_delete_client" if confirming else "cancel_delete_client"
        await update.message.reply_text(f"请使用预览中的请求编号。 / Use /{command} <request_id>.")
        return
    key = pending_key(update)
    status, request = claim_deletion_request(key, parts[1], confirming=confirming)
    if status == "unarmed":
        await update.message.reply_text("请等待删除预览送达。 / Wait for the deletion preview.")
    elif request is None:
        await update.message.reply_text("没有匹配的删除请求。 / No client deletion matches this request.")
    else:
        try:
            await complete_deletion_request(update, update.message, request, confirming=confirming)
        finally:
            if request.preview_message_id is not None:
                await clear_preview_keyboard(context.bot, key[1], request.preview_message_id)


async def confirm_delete_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await apply_deletion_command(update, context, confirming=True)


async def cancel_delete_client_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await apply_deletion_command(update, context, confirming=False)


def deletion_callback_action(update: Update):
    query = private_preview_callback(update)
    action = DELETE_CALLBACK_DATA.fullmatch(query.data) if query is not None else None
    if action is None:
        return None
    token, operation = action.groups()
    key = pending_key(update)
    request = pending_deletions.get(key)
    if (request is None or not request.armed or request.request_id != token
            or request.preview_message_id != query.message.message_id):
        return None
    return key, token, operation == "confirm"


def observe_deletion_callback_rejection(update: Update):
    if deletion_callback_action(update) is not None:
        observe_client_delete_rejection(update, callback=True)


async def handle_deletion_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    action = deletion_callback_action(update)
    request = None
    if action is not None and client_delete_allowed(update, callback=True):
        key, token, confirming = action
        _, request = claim_deletion_request(key, token, confirming=confirming,
                                            preview_message_id=query.message.message_id)
    try:
        if request is not None:
            # The locked authorization and mutation run before callback acknowledgment.
            await complete_deletion_request(update, query.message, request, confirming=confirming, callback=True)
    finally:
        await finish_preview_callback(
            query, context.bot, request.chat_id if request is not None else None,
            request.preview_message_id if request is not None else None,
            "删除请求不可用。 / Deletion request unavailable.",
        )


async def transcribe_voice_file(file_path, *, allow_tour_number=False, may_submit=None) -> str:
    return await transcribe_file(file_path, api_key=os.getenv("OPENAI_API_KEY", ""),
                                 model=VOICE_TRANSCRIPTION_MODEL, allow_tour_number=allow_tour_number,
                                 may_submit=may_submit)


def extract_voice_client_update_with_openai(text: str) -> tuple[str, str] | None:
    if get_openai_client() is None:
        return None

    response = openai_client.responses.create(
        model="gpt-5.4",
        instructions=(
            "You extract structured CRM update data from voice transcripts. "
            "Return only JSON, no markdown. Only support intent update_client. "
            "If the transcript is not a client update, return "
            '{"intent":"unknown","client_name":"","fields":{}}. '
            "Allowed fields: status, notes, next_followup, last_contact, phone, "
            "email, budget, areas, requirements. Normalize obvious dates to YYYY-MM-DD."
        ),
        input=(
            "Return JSON with this shape: "
            '{"intent":"update_client","client_name":"John Smith","fields":{}}.\n'
            f"Transcript: {text}"
        ),
    )

    try:
        data = json.loads(response.output_text.strip())
    except (AttributeError, json.JSONDecodeError):
        return None

    return voice_client_update_from_data(data)


def extract_voice_intent_with_openai(text: str) -> dict | None:
    if get_openai_client() is None:
        return None

    response = openai_client.responses.create(
        model="gpt-5.4",
        instructions=(
            "You extract intent from real estate assistant voice transcripts. "
            "Return only JSON, no markdown. Supported intents: list_clients, "
            "get_client, update_client, delete_client, generate_birthday_email, unknown. "
            "Map remove/delete client requests to delete_client. "
            "For get_client, copy the complete client name from the transcript verbatim, "
            "including every prefix and suffix that is part of the name. "
            "Use fields only for update_client. Allowed update fields: status, "
            "notes, next_followup, last_contact, phone, email, budget, areas, "
            "requirements. Normalize obvious dates to YYYY-MM-DD."
        ),
        input=(
            "Return JSON with this shape: "
            '{"intent":"get_client","client_name":"John Smith","fields":{}}.\n'
            f"Transcript: {text}"
        ),
    )

    try:
        data = json.loads(response.output_text.strip())
    except (AttributeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None

    intent = str(data.get("intent") or "unknown").strip()
    if intent not in VOICE_ROUTER_INTENTS:
        intent = "unknown"

    client_name = str(data.get("client_name") or "").strip()
    fields = data.get("fields")
    if not isinstance(fields, dict):
        fields = {}

    return {
        "intent": intent,
        "client_name": client_name,
        "fields": fields,
    }


def revise_email_draft_with_openai(
    draft: dict,
    instruction: str,
    profile: dict | None = None,
) -> dict | None:
    if get_openai_client() is None:
        return None

    response = openai_client.responses.create(
        model="gpt-5.4",
        instructions=(
            "You revise email drafts for a real estate agent. Return only JSON, "
            "no markdown. The JSON must contain subject and body. Preserve the "
            "original intent unless the instruction explicitly changes it. Do not "
            "claim the email was sent. Agent DNA is the default style, but the "
            "user's explicit revision instruction takes priority for this draft. "
            "Agent DNA is not a source of client facts."
        ),
        input=(
            "Revise this email draft according to the spoken instruction.\n"
            f"Agent DNA JSON: {json.dumps(profile or agent_profile, ensure_ascii=False)}\n"
            f"Current draft JSON: {json.dumps(draft, ensure_ascii=False)}\n"
            f"Authoritative user revision instruction: {instruction}"
        ),
    )

    try:
        data = json.loads(response.output_text.strip())
    except (AttributeError, json.JSONDecodeError):
        return None

    subject = str(data.get("subject") or "").strip() if isinstance(data, dict) else ""
    body = str(data.get("body") or "").strip() if isinstance(data, dict) else ""
    if not subject or not body:
        return None

    return {"subject": subject, "body": body}


def format_voice_intent_debug_reply(
    heard_text: str,
    intent_data: dict,
    client_name: str = "",
) -> str:
    return (
        f"{format_client_not_found_reply(client_name)}\n"
        f"Heard: {heard_text}\n"
        f"Intent: {intent_data.get('intent', '')}\n"
        "Extracted data: "
        f"{json.dumps(intent_data, ensure_ascii=False, sort_keys=True)}"
    )


async def route_voice_intent(
    update: Update,
    intent_data: dict | None,
    heard_text: str = "",
) -> bool:
    if not isinstance(intent_data, dict):
        return False

    intent = intent_data.get("intent")

    if intent == "list_clients":
        await update.message.reply_text(format_clients_list(crm.list_clients()))
        return True

    if intent == "get_client":
        # The transcript grammar, not the model's proposed name, owns the boundaries.
        client_name = parse_voice_lookup_name(heard_text)
        if not client_name:
            await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
            return True

        await show_voice_client_lookup(update, client_name)
        return True

    if intent == "update_client":
        client_update = voice_client_update_from_data(intent_data)
        if client_update is None:
            return False

        client_name, fields_text = client_update
        resolution = resolve_spoken_client(
            client_name,
            assume_exact_if_clients_unavailable=True,
        )
        if resolution["status"] == "ambiguous":
            await update.message.reply_text(
                format_ambiguous_client_reply(client_name, resolution)
            )
            return True
        if resolution["status"] == "not_found":
            await update.message.reply_text(format_client_not_found_reply(client_name))
            return True

        resolved_name = str(resolution["client"].get("name") or "")
        if resolution["status"] == "likely":
            key = pending_key(update)
            if key is None:
                await update.message.reply_text(
                    "Could not identify the current Telegram user."
                )
                return True
            pending_client_actions[key] = {
                "kind": "update_client",
                "client_name": resolved_name,
                "fields_text": fields_text,
            }
            await update.message.reply_text(
                f'Closest match for "{client_name}": {resolved_name}\n\n'
                f"Proposed update: {fields_text}\n\n"
                "No client information has been changed yet.\n"
                "/confirm_client_action to update\n"
                "/cancel_client_action to cancel"
            )
            return True
        try:
            updated = crm.update_client_from_text(resolved_name, fields_text)
            await update.message.reply_text(
                "Client updated from voice:\n" + crm.format_client_report(updated)
            )
        except Exception as exc:
            log_event("request_failed")
            await update.message.reply_text(f"Could not update client from voice: {exc}")
        return True

    if intent == "delete_client":
        if not await require_client_delete(update):
            return True
        return await prepare_delete_client(update, str(intent_data.get("client_name") or "").strip())

    if intent == "generate_birthday_email":
        client_name = str(intent_data.get("client_name") or "").strip()
        if not client_name:
            if DEBUG and heard_text and authorized(update):
                await update.message.reply_text(
                    format_voice_intent_debug_reply(heard_text, intent_data, client_name)
                )
                return True
            return False

        resolution = resolve_spoken_client(client_name)
        if resolution["status"] == "ambiguous":
            await update.message.reply_text(
                format_ambiguous_client_reply(client_name, resolution)
            )
            return True
        client = resolution.get("client")
        if not client:
            if DEBUG and heard_text and authorized(update):
                await update.message.reply_text(
                    format_voice_intent_debug_reply(heard_text, intent_data, client_name)
                )
                return True

            await update.message.reply_text(format_client_not_found_reply(client_name))
            return True

        draft = generate_birthday_email(client, agent_profile)
        if (key := pending_key(update)) is not None:
            store_pending_email_draft(key, client, draft)

        await update.message.reply_text(format_email_draft_reply(draft))
        return True

    return False


async def confirm_client_action_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if update.message is None:
        return
    key = pending_key(update)
    action = pending_client_actions.get(key) if key is not None else None
    if not action or action.get("kind") != "update_client":
        await update.message.reply_text("No client update is waiting for confirmation.")
        return
    try:
        updated = crm.update_client_from_text(
            str(action.get("client_name") or ""),
            str(action.get("fields_text") or ""),
        )
    except Exception as exc:
        log_event("request_failed")
        await update.message.reply_text(f"Could not update client: {exc}")
        return
    del pending_client_actions[key]
    await update.message.reply_text(
        "Client updated from voice:\n" + crm.format_client_report(updated)
    )


async def cancel_client_action_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if update.message is None:
        return
    key = pending_key(update)
    action = pending_client_actions.get(key) if key is not None else None
    if not action or action.get("kind") != "update_client":
        await update.message.reply_text("No client update is waiting for confirmation.")
        return
    del pending_client_actions[key]
    await update.message.reply_text("Client update canceled. No information was changed.")


def voice_client_update_from_data(data: dict) -> tuple[str, str] | None:
    if not isinstance(data, dict):
        return None

    if data.get("intent") != "update_client":
        return None

    client_name = str(data.get("client_name") or "").strip()
    fields = data.get("fields")
    if not client_name or not isinstance(fields, dict):
        return None

    updates = []
    for key, value in fields.items():
        field_name = str(key).strip()
        if field_name not in VOICE_CLIENT_UPDATE_FIELDS:
            continue

        if value is None:
            continue

        field_value = str(value).strip()
        if not field_value:
            continue

        updates.append(f"{field_name}={field_value}")

    if not updates:
        return None

    return client_name, " | ".join(updates)


def parse_voice_client_update(text: str) -> tuple[str, str] | None:
    prefix = "update client"
    if not text.lower().startswith(prefix):
        return None

    body = text[len(prefix):].strip()
    field_aliases = [
        ("next_followup", ["next follow up", "next follow-up", "next_followup"]),
        ("last_contact", ["last contact", "last_contact"]),
        ("requirements", ["requirements", "requirement"]),
        ("status", ["status"]),
        ("notes", ["notes", "note"]),
        ("phone", ["phone"]),
        ("email", ["email"]),
        ("budget", ["budget"]),
        ("areas", ["areas", "area"]),
    ]

    parts = [part.strip() for part in body.split(",") if part.strip()]
    if len(parts) < 2:
        parts = split_voice_update_body(body, field_aliases)
    else:
        parts = merge_standalone_voice_fields(parts, field_aliases)

    if len(parts) < 2:
        raise ValueError(
            "Usage: Update client John Smith, status touring, next follow up 2026-05-28"
        )

    client_name = parts[0]
    if not client_name:
        raise ValueError("Client name is required.")

    updates = []
    for part in parts[1:]:
        field_name = ""
        value = ""

        for candidate_field, aliases in field_aliases:
            alias_pattern = "|".join(re.escape(alias) for alias in aliases)
            match = re.match(rf"^({alias_pattern})\s+(.+)$", part, flags=re.IGNORECASE)
            if match:
                field_name = candidate_field
                value = match.group(2).strip().rstrip(".")
                break

        if not field_name:
            raise ValueError(f"Unsupported update field: '{part}'")

        if not value:
            raise ValueError(f"Missing value for field '{field_name}'")

        if field_name in {"next_followup", "last_contact"}:
            value = normalize_voice_date(value)

        updates.append(f"{field_name}={value}")

    if not updates:
        raise ValueError("No update fields provided.")

    return client_name, " | ".join(updates)


def parse_voice_delete_intent(text: str) -> dict | None:
    cleaned = text.strip().rstrip(".。")
    # The colloquial alternatives require an explicit client marker and a name.
    # Limit the new fallback to Latin-script names of two or more words.
    name = r"([A-Za-z]+(?:[-'’][A-Za-z]+)*(?:\s+(?!and\b|or\b)[A-Za-z]+(?:[-'’][A-Za-z]+)*)+)"
    patterns = [
        r"^(?:please\s+)?(?:remove|delete)(?:\s+client)?\s+(.+)$",
        r"^(?:删除|刪除)\s*(?!\s|房产|房產|房子|物业|物業)(?:客户|客戶)?\s*(.+)$",
        rf"^(?:请|請)?\s*(?:去掉|移除)\s*(?:客户|客戶)\s*{name}$",
        rf"^(?:请|請)?\s*(?:去掉|移除)\s*{name}\s*(?:这个客户|這個客戶)$",
    ]
    for pattern in patterns:
        match = re.match(pattern, cleaned, flags=re.IGNORECASE)
        if match and match.group(1).strip():
            return {
                "intent": "delete_client",
                "client_name": match.group(1).strip(),
                "fields": {},
            }
    return None


def split_voice_update_body(body: str, field_aliases: list[tuple[str, list[str]]]) -> list[str]:
    alias_to_field = {
        alias: field_name
        for field_name, aliases in field_aliases
        for alias in aliases
    }
    alias_pattern = "|".join(
        re.escape(alias) for alias in sorted(alias_to_field, key=len, reverse=True)
    )
    matches = list(
        re.finditer(rf"(?<!\w)({alias_pattern})(?!\w)\s+", body, flags=re.IGNORECASE)
    )
    if not matches:
        return [body.strip()] if body.strip() else []

    client_name = body[:matches[0].start()].strip(" ,")
    parts = [client_name]

    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        field_text = body[match.start():end].strip(" ,")
        if field_text:
            parts.append(field_text)

    return parts


def merge_standalone_voice_fields(
    parts: list[str], field_aliases: list[tuple[str, list[str]]]
) -> list[str]:
    aliases = {
        alias.lower()
        for _, field_alias_list in field_aliases
        for alias in field_alias_list
    }
    merged = [parts[0]]
    index = 1

    while index < len(parts):
        current = parts[index].strip()
        if current.lower() in aliases and index + 1 < len(parts):
            merged.append(f"{current} {parts[index + 1].strip()}")
            index += 2
            continue

        if merged and not voice_part_starts_with_field(current, field_aliases):
            merged[-1] = f"{merged[-1]} {current}".strip()
            index += 1
            continue

        merged.append(current)
        index += 1

    return merged


def voice_part_starts_with_field(part: str, field_aliases: list[tuple[str, list[str]]]) -> bool:
    for _, aliases in field_aliases:
        alias_pattern = "|".join(re.escape(alias) for alias in aliases)
        if re.match(rf"^({alias_pattern})(\s+|$)", part, flags=re.IGNORECASE):
            return True

    return False


def normalize_voice_date(value: str) -> str:
    months = {
        "january": "01",
        "jan": "01",
        "february": "02",
        "feb": "02",
        "march": "03",
        "mar": "03",
        "april": "04",
        "apr": "04",
        "may": "05",
        "june": "06",
        "jun": "06",
        "july": "07",
        "jul": "07",
        "august": "08",
        "aug": "08",
        "september": "09",
        "sep": "09",
        "sept": "09",
        "october": "10",
        "oct": "10",
        "november": "11",
        "nov": "11",
        "december": "12",
        "dec": "12",
    }

    match = re.match(
        r"^(\d{4})\s+([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?$",
        value.strip(),
        flags=re.IGNORECASE,
    )
    if not match:
        return value

    year, month_name, day = match.groups()
    month = months.get(month_name.lower())
    if not month:
        return value

    return f"{year}-{month}-{int(day):02d}"


async def diagnose_voice_draft_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None:
        return
    if voice_draft_diagnostics.arm(update):
        await update.message.reply_text(
            'Synthetic voice diagnostic armed for 2 minutes and one voice message. '
            'The next voice uses an isolated test fixture: no CRM read, draft generation, or email delivery.')


async def handle_voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is None or update.message.voice is None:
        return
    if not client_lookup_authorized(update):
        observe_client_delete_rejection(update)
        return
    if not VOICE_ENABLED:
        await update.message.reply_text("语音已停用，请输入文字。 / Voice is disabled. Please type your request.")
        return
    if voice_slot.locked():
        await update.message.reply_text("正在处理另一条语音。 / Another voice message is being processed. Please try again.")
        return

    diagnostic = voice_draft_diagnostics.consume(update)
    if diagnostic == 'expired':
        await update.message.reply_text('Synthetic voice diagnostic expired. Re-arm it before retrying.')
        return

    def voice_crm_authorized():
        if not client_lookup_authorized(update):
            observe_client_delete_rejection(update)
            return False
        return True

    def voice_authorized():
        return voice_crm_authorized() and (diagnostic != 'active' or voice_draft_diagnostics.permitted(update))

    log_event("voice_received")
    stage = "download"
    try:
        voice = update.message.voice
        check_voice_metadata(voice)
        async with voice_slot:
            with tempfile.TemporaryDirectory() as temp_dir:
                file_path = Path(temp_dir) / "voice.ogg"
                async with asyncio.timeout(12):
                    telegram_file = await context.bot.get_file(voice.file_id)
                    if not voice_crm_authorized():
                        return
                    await download_voice_file(context.bot, telegram_file, file_path)
                if not voice_authorized():
                    return
                check_audio_size(file_path.stat().st_size)
                log_event("voice_downloaded")
                stage = "transcription"
                text = await transcribe_voice_file(
                    file_path, allow_tour_number=pending_key(update) in pending_tours,
                    may_submit=voice_authorized,
                )

        if not voice_authorized():
            return
        text = text.strip()
        stage = "routing"
        if text:
            log_event("voice_transcribed")
            if diagnostic == 'active':
                log_draft_diagnostic(analyze_synthetic_transcript(text))
                await update.message.reply_text(
                    'Synthetic diagnostic complete. Only safe metadata was logged; '
                    'no CRM read, draft generation, or email delivery.')
                return
            request = parse_crm_request(text)
            if (request is not None and request['intent'] in {'followup_query', 'followup_email'}
                    or request is None and natural_crm.has_pending_draft(update)
                    and text not in {"1", "2", "3", "4", "5"}):
                log_event("voice_draft_routed" if request is None or request["intent"] == "followup_email"
                          else "voice_followup_routed")
                await natural_crm.handle(update, crm, text)
                log_event("voice_reply_sent")
                return
            if text in TOUR_NUMBERS:
                if await handle_tour_reply(update, text):
                    log_event("voice_tour_reply_sent")
                else:
                    await update.message.reply_text(VOICE_GUIDANCE)
                return

            lookup_name = parse_voice_lookup_name(text)
            if lookup_name is None and voice_lookup_name_span(text) is not None:
                await update.message.reply_text(VOICE_LOOKUP_GUIDANCE)
                return

            log_event("voice_legacy_routed")
            intent_data = extract_voice_intent_with_openai(text)
            if not intent_data or intent_data.get("intent") == "unknown":
                intent_data = parse_voice_delete_intent(text) or intent_data
                if (not intent_data or intent_data.get("intent") == "unknown") and lookup_name:
                    intent_data = {"intent": "get_client"}
            if await route_voice_intent(update, intent_data, text):
                return

            key = pending_key(update)
            pending_draft = pending_email_drafts.get(key) if key is not None else None
            if pending_draft is not None:
                draft = get_pending_email_draft(pending_draft)
                revised_draft = revise_email_draft_with_openai(draft, text, agent_profile)
                if revised_draft is None:
                    await update.message.reply_text(
                        "Could not revise the email draft from voice. Please try again later."
                    )
                    return

                if isinstance(pending_draft, dict) and "draft" in pending_draft:
                    pending_draft.pop("send_preview", None)
                    pending_draft["draft"] = revised_draft
                else:
                    pending_email_drafts[key] = revised_draft
                await update.message.reply_text(
                    "Updated birthday email draft. Please review before sending.\n\n"
                    f"Subject: {revised_draft.get('subject', '')}\n\n"
                    f"{revised_draft.get('body', '')}"
                )
                return

            try:
                client_update = extract_voice_client_update_with_openai(text)
                if client_update is None:
                    client_update = parse_voice_client_update(text)
            except ValueError:
                await update.message.reply_text(VOICE_GUIDANCE)
                return

            if client_update is not None:
                client_name, fields_text = client_update
                try:
                    updated = crm.update_client_from_text(client_name, fields_text)
                    await update.message.reply_text(
                        "Client updated from voice:\n" + crm.format_client_report(updated)
                    )
                except Exception:
                    log_event("request_failed")
                    await update.message.reply_text(
                        "请核对客户记录。 / Check the client record before trying again."
                    )
                return

            await update.message.reply_text(VOICE_GUIDANCE)
        else:
            log_event("voice_empty_transcript")
            await update.message.reply_text(VOICE_GUIDANCE)

    except TranscriptionNotAuthorized:
        return
    except (VoiceAudioRejected, TranscriptionRejected) as error:
        if not voice_authorized():
            return
        if isinstance(error, VoiceAudioRejected):
            log_event("voice_audio_rejected")
            reply = "请发送不超过 120 秒、10 MiB 的语音。 / Please send a voice message of at most 120 seconds and 10 MiB."
        elif error.outcome is Outcome.UNSUPPORTED:
            log_event("voice_unsupported_transcript")
            reply = "目前支持中文和英文语音。 / Voice supports Chinese and English. You can also type your request."
        elif error.outcome is Outcome.UNAVAILABLE:
            log_event("voice_transcription_failed")
            reply = VOICE_UNAVAILABLE
        else:
            log_event("voice_empty_transcript" if error.outcome is Outcome.EMPTY else "voice_unusable_transcript")
            reply = VOICE_GUIDANCE
        try:
            await update.message.reply_text(reply)
        except Exception:
            log_event("voice_reply_failed")
            raise
    except Exception:
        if not voice_authorized():
            return
        events = {"download": "voice_download_failed", "transcription": "voice_transcription_failed",
                  "routing": "voice_routing_failed"}
        replies = {"download": "无法下载语音，请重试或输入文字。 / Could not download the voice message. Please try again or type your request.",
                   "transcription": VOICE_UNAVAILABLE,
                   "routing": "无法处理语音请求。 / Could not process the voice message. Please try again."}
        log_event(events[stage])
        try:
            await update.message.reply_text(replies[stage])
        except Exception:
            log_event("voice_reply_failed")
            raise


async def handle_ai_debug(update: Update, user_text: str):
    parsed = parse_user_intent(user_text[3:].strip())
    debug("AI intent parsed")

    intent = parsed.get("intent", "unknown")

    await update.message.reply_text(
        "AI 解析结果：\n" + json.dumps(parsed, ensure_ascii=False, indent=2)
    )

    if intent == "compare_properties":
        await update.message.reply_text(compare_properties())
        return

    if intent == "find_best_properties":
        await update.message.reply_text(find_best_properties())
        return

    if intent == "show_memory":
        memory = load_memory()
        await update.message.reply_text(f"这是我目前的记忆：\n{memory}")
        return

    if intent == "delete_property":
        address = parsed.get("address", "").strip()
        success, msg = delete_property(address)
        await update.message.reply_text(msg)
        return

    if intent == "analyze_town":
        report = handle_analyze_town(user_text[3:].strip())
        await update.message.reply_text(report)
        return

    await update.message.reply_text("这个意图暂时还没接业务逻辑。")


async def handle_memory_commands(update: Update, user_text: str) -> bool:
    if user_text.startswith("记住") or user_text.startswith("記住"):
        fact = user_text[2:].strip()
        if fact:
            if "喜欢" in fact or "喜歡" in fact:
                append_preference(fact)
                await update.message.reply_text(f"好，我把这个记到 preferences 里了：{fact}")
            else:
                append_fact(fact)
                await update.message.reply_text(f"好，我把这个记到 facts 里了：{fact}")
        else:
            await update.message.reply_text("你可以这样说：记住我喜欢投资房产")
        return True

    if "你记得什么" in user_text or "你記得什麼" in user_text:
        memory = load_memory()
        await update.message.reply_text(f"这是我目前的记忆：\n{memory}")
        return True

    return False


async def handle_property_analysis(update: Update, user_text: str) -> bool:
    if user_text.startswith("幫我分析這段房屋信息：") or user_text.startswith("帮我分析这段房屋信息："):
        if "：" in user_text:
            raw_text = user_text.split("：", 1)[1].strip()
        elif ":" in user_text:
            raw_text = user_text.split(":", 1)[1].strip()
        else:
            raw_text = user_text

        info = auto_extract_house_info(raw_text)
        normalized_text = normalize_to_analysis_text(info)
        analysis_text, info, analysis_data = analyze_house(normalized_text)

        final_text, saved = run_property_pipeline(info, analysis_text, analysis_data)

        if saved:
            await update.message.reply_text(
                "我已自动提取房屋资料并完成综合分析。\n\n"
                + final_text
                + "\n这套房子已经记进 memory。"
            )
        else:
            await update.message.reply_text(
                "我已自动提取房屋资料并完成综合分析。\n\n"
                + final_text
                + "\n这套房子之前已经在 memory 里了，我这次没有重复记录。"
            )
        return True

    if (
        "分析这个房子" in user_text
        or "分析這個房子" in user_text
        or user_text.startswith("分析房子")
    ):
        analysis_text, info, analysis_data = analyze_house(user_text)
        final_text, saved = run_property_pipeline(info, analysis_text, analysis_data)

        if saved:
            await update.message.reply_text(
                final_text + "\n这套房子已经连同分析结果一起记进 memory 了。"
            )
        else:
            await update.message.reply_text(
                final_text + "\n这套房子之前已经在 memory 里了，我这次没有重复记录。"
            )
        return True

    return False


async def handle_property_queries(update: Update, user_text: str) -> bool:
    if "看过" in user_text and "房子" in user_text:
        summary = summarize_properties()
        await update.message.reply_text(summary)
        return True

    if "比较" in user_text and "房子" in user_text:
        result = compare_properties()
        await update.message.reply_text(result)
        return True

    if ("现金流最好" in user_text or "現金流最好" in user_text or "最值得研究" in user_text) and "房子" in user_text:
        result = find_best_properties()
        await update.message.reply_text(result)
        return True

    if (
        "帮我筛选最优房产" in user_text
        or "幫我篩選最優房產" in user_text
        or "哪套房子最值得投资" in user_text
        or "哪套房子最值得投資" in user_text
        or "最优房产" in user_text
    ):
        result = find_best_properties()
        await update.message.reply_text(result)
        return True

    if (
        "帮我找" in user_text
        or "幫我找" in user_text
        or "筛选" in user_text
        or "篩選" in user_text
    ):
        if "房子" in user_text or "房产" in user_text or "房產" in user_text:
            result = find_deals_by_filters(user_text)
            await update.message.reply_text(result)
            return True

    return False


async def handle_property_management(update: Update, user_text: str) -> bool:
    if user_text.startswith(("删除房产：", "刪除房產：", "删除房产:", "刪除房產:")):
        address = parse_delete_address(user_text)
        success, msg = delete_property(address)
        await update.message.reply_text(msg)
        return True

    if user_text in ["清空房产", "清空房產"]:
        msg = clear_all_properties()
        await update.message.reply_text(msg)
        return True

    return False


async def handle_town_commands(update: Update, user_text: str) -> bool:
    if user_text.startswith("分析town: ") or user_text.startswith("分析 town: "):
        raw = user_text.split(":", 1)[1].strip() if ":" in user_text else ""
        city, state = parse_city_state(raw)

        if not city:
            await update.message.reply_text("请输入正确格式，例如：分析town: Princeton, NJ")
            return True

        if not state:
            state = "NJ"

        result = run_town_pipeline(city, state)
        reply = result["report"] if result["success"] else result["message"]
        await update.message.reply_text(reply)
        return True

    if user_text.startswith("分析 town ") or user_text.startswith("分析town "):
        raw = user_text.replace("分析 town", "").replace("分析town", "").strip()
        city, state = parse_city_state(raw)

        if not city:
            await update.message.reply_text("请输入正确格式，例如：分析town Princeton, NJ")
            return True

        if not state:
            state = "NJ"

        # 👉 调用 pipeline
        result = run_town_pipeline(city, state)

        # 👉 安全处理返回结果（重点）
        if result.get("success"):
            reply = result.get("report", f"{city}, {state} 分析完成，但没有生成报告")
        else:
            reply = result.get("message", f"{city}, {state} 的 town 分析失败")

        await update.message.reply_text(reply)
        return True

    return False


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        debug("收到消息了")
        debug("Update received")

        if update.message is None:
            debug("update.message is None")
            return

        user_text = (update.message.text or "").strip()



        if not user_text:
            await update.message.reply_text("我收到的是空消息。")
            return

        if await handle_tour_reply(update, user_text):
            return

        # Text CRM stays behind authorization and tour handling, ahead of legacy rules.
        if await natural_crm.handle(update, crm, user_text):
            return

        is_owner = authorized(update)
        if user_text.startswith("AI:"):
            if is_owner:
                await handle_ai_debug(update, user_text)
            return

        if is_owner:
            if await handle_memory_commands(update, user_text):
                return
            if await handle_property_analysis(update, user_text):
                return
            if await handle_property_queries(update, user_text):
                return
            if await handle_property_management(update, user_text):
                return
            if await handle_town_commands(update, user_text):
                return

        debug("进入兜底分支")
        msg = await update.message.reply_text(f"我收到了：{user_text}")
        debug("reply_text 成功, message_id =", msg.message_id)

    except Exception as e:
        log_event("request_failed")
        await update.message.reply_text("Could not process this request. Please try again.")


async def handle_application_error(update, context):
    # Provider exceptions and Update reprs may contain tokens or customer data.
    log_telegram_error(context.error)


async def telegram_initialized(application):
    # PTB calls post_init only after successful Application.initialize().
    log_event("telegram_initialized")


def main():
    stage = "runtime_setup"

    async def after_initialize(application):
        nonlocal stage
        stage = "polling_after_init"
        await telegram_initialized(application)

    configure_logging()
    log_event("startup")
    try:
        initialize_runtime()

        if not TOKEN:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set")

        builder = ApplicationBuilder().token(TOKEN)
        builder.post_init(after_initialize)
        app = builder.build()
        app.add_error_handler(handle_application_error)
        app.add_handler(TypeHandler(
            Update, crm_user_only(observe_crm_access, on_rejection=observe_pending_crm_access),
        ), group=-1)

        app.add_handler(CommandHandler(
            "diagnose_voice_draft",
            owner_only(diagnose_voice_draft_command, command_name="diagnose_voice_draft"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler("start", crm_user_only(start, command_name="start")))
        app.add_handler(CommandHandler(
            "help", crm_user_only(help_command, command_name="help", on_rejection=observe_client_delete_rejection),
        ))
        app.add_handler(CommandHandler(
            "tour",
            crm_user_only(tour_command, command_name="tour"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_tour",
            crm_user_only(cancel_tour_command, command_name="cancel_tour"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "add_client",
            crm_user_only(add_client_command, command_name="add_client"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler("list_clients", crm_user_only(list_clients_command, command_name="list_clients")))
        app.add_handler(CommandHandler("client_import_template", owner_only(client_import_template_command, command_name="client_import_template")))
        for command, callback in (
            ("export_clients", export_clients_command),
            ("sync_clients", sync_clients_command),
            ("cancel_excel_sync", cancel_excel_sync_command),
            ("confirm_excel_sync", confirm_excel_sync_command),
        ):
            app.add_handler(CommandHandler(
                command, crm_user_only(callback, command_name=command, prefer_owner=True),
                filters=filters.UpdateType.MESSAGE,
            ))
        app.add_handler(CallbackQueryHandler(
            crm_user_only(handle_excel_sync_callback, prefer_owner=True),
            pattern="^" + re.escape(excel_sync_ui.CALLBACK_PREFIX),
        ))
        app.add_handler(CallbackQueryHandler(
            crm_user_only(handle_excel_conflict_callback, prefer_owner=True),
            pattern="^" + re.escape(excel_sync_ui.CONFLICT_CALLBACK_PREFIX),
        ))
        app.add_handler(CommandHandler(
            "import_clients",
            owner_only(import_clients_command, command_name="import_clients"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "confirm_import_clients",
            owner_only(confirm_import_clients_command, command_name="confirm_import_clients"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_import_clients",
            owner_only(cancel_import_clients_command, command_name="cancel_import_clients"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler("daily_brief", crm_user_only(daily_brief_command, command_name="daily_brief")))
        app.add_handler(CommandHandler("get_client", crm_user_only(get_client_command, command_name="get_client")))
        app.add_handler(CallbackQueryHandler(
            crm_user_only(handle_client_lookup_callback, on_rejection=observe_lookup_callback_rejection),
            pattern="^" + re.escape(LOOKUP_CALLBACK_PREFIX),
        ))
        app.add_handler(CommandHandler(
            "select_client", crm_user_only(select_client_command, command_name="select_client"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_client_lookup", crm_user_only(cancel_client_lookup_command, command_name="cancel_client_lookup"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CallbackQueryHandler(
            crm_user_only(handle_deletion_callback, on_rejection=observe_deletion_callback_rejection),
            pattern="^" + re.escape(DELETE_CALLBACK_PREFIX),
        ))
        app.add_handler(CommandHandler(
            "delete_client",
            crm_user_only(delete_client_command, command_name="delete_client",
                          on_rejection=observe_client_delete_rejection),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "confirm_delete_client",
            crm_user_only(confirm_delete_client_command, command_name="confirm_delete_client",
                          on_rejection=observe_client_delete_rejection),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_delete_client",
            crm_user_only(cancel_delete_client_command, command_name="cancel_delete_client",
                          on_rejection=observe_client_delete_rejection),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "confirm_client_action",
            crm_user_only(confirm_client_action_command, command_name="confirm_client_action"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_client_action",
            crm_user_only(cancel_client_action_command, command_name="cancel_client_action"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "generate_birthday_email",
            crm_user_only(generate_birthday_email_command, command_name="generate_birthday_email"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "send_last_email",
            owner_only(send_last_email_command, command_name="send_last_email"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "confirm_send_email",
            owner_only(confirm_send_email_command, command_name="confirm_send_email"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(CommandHandler(
            "cancel_email",
            crm_user_only(cancel_email_command, command_name="cancel_email"),
            filters=filters.UpdateType.MESSAGE,
        ))
        app.add_handler(MessageHandler(
            filters.VOICE, crm_user_only(handle_voice_message, on_rejection=observe_client_delete_rejection),
        ))
        app.add_handler(MessageHandler(filters.Document.ALL, crm_user_only(handle_client_document, prefer_owner=True)))
        app.add_handler(MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            crm_user_only(handle_message, on_rejection=observe_client_delete_rejection),
        ))

        register_automatic_daily_brief(app)
        stage = "polling_before_init"
        log_event("polling_started")
        app.run_polling()
    except Exception as exc:
        log_telegram_error(exc, fallback="runtime_failed")
        log_lifecycle_failure(stage, exc)
        raise
    finally:
        log_event("shutdown")


if __name__ == "__main__":
    try:
        main()
    except ConfigurationError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    except Exception:
        raise SystemExit("Startup failed. Check configuration and connectivity; details suppressed.") from None
