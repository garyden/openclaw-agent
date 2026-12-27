"""One fail-closed boundary for every registered Telegram handler."""
from crm_logging import log_event
from functools import wraps
import os
from time import monotonic
from app_config import ConfigurationError, effective_excel_grants, parse_ids, read_app_env, read_client_delete_grants


_startup_authorization: tuple[str, frozenset[int]] | None = None


def set_authorization_environment(app_env: str, client_delete_user_ids: frozenset[int]) -> None:
    """Capture validated startup authorization for the lifetime of the process."""
    global _startup_authorization
    if _startup_authorization is None:
        _startup_authorization = (app_env, client_delete_user_ids)


def allowed_chat(chat_id) -> bool:
    try:
        return type(chat_id) is int and chat_id in parse_ids(
            os.getenv('TELEGRAM_ALLOWED_CHAT_IDS', ''), 'TELEGRAM_ALLOWED_CHAT_IDS')
    except ConfigurationError:
        return False


def rejection_category(update, *, allow_daily_users=False):
    user = getattr(update, 'effective_user', None)
    chat = getattr(update, 'effective_chat', None)
    if (user is None or chat is None or type(getattr(user, 'id', None)) is not int
            or user.id <= 0 or type(getattr(chat, 'id', None)) is not int
            or chat.id == 0):
        return 'missing_identity'
    try:
        owners = parse_ids(os.getenv('TELEGRAM_OWNER_IDS', ''),
                           'TELEGRAM_OWNER_IDS', positive=True)
        users = owners
        if allow_daily_users:
            users = owners | parse_ids(os.getenv('TELEGRAM_ALLOWED_USER_IDS', ''),
                                       'TELEGRAM_ALLOWED_USER_IDS', positive=True)
    except ConfigurationError:
        return 'owner_not_allowed'
    if not owners or user.id not in users or getattr(user, 'is_bot', None) is not False:
        return 'owner_not_allowed'
    if not allowed_chat(chat.id):
        return 'chat_not_allowed'
    return None


def authorized(update) -> bool:
    return rejection_category(update) is None


def crm_authorized(update) -> bool:
    return rejection_category(update, allow_daily_users=True) is None


def excel_user_permissions(user_id: int, environment: str | None) -> frozenset[str]:
    """Return Excel permissions independent of chat, for checks and revocation."""
    if environment is None or type(user_id) is not int or user_id <= 0:
        return frozenset()
    try:
        owners = parse_ids(os.getenv('TELEGRAM_OWNER_IDS', ''), 'TELEGRAM_OWNER_IDS', positive=True)
    except ConfigurationError:
        return frozenset()
    if not owners:
        return frozenset()
    if user_id in owners:
        return frozenset({'owner', 'export', 'sync'})
    if environment != 'production':
        return frozenset()
    exports, syncs = effective_excel_grants()
    return frozenset(name for name, grants in (('export', exports), ('sync', syncs)) if user_id in grants)


def client_delete_rejection(update) -> str | None:
    baseline = rejection_category(update, allow_daily_users=True)
    if baseline is not None:
        return baseline
    try:
        app_env = read_app_env()
        users = parse_ids(os.getenv('TELEGRAM_ALLOWED_USER_IDS', ''),
                          'TELEGRAM_ALLOWED_USER_IDS', positive=True)
        grants = read_client_delete_grants(os.environ, users)
    except ConfigurationError:
        return 'deletion_not_allowed'
    if authorized(update):
        return None
    user_id = update.effective_user.id
    if user_id not in grants:
        return 'deletion_not_allowed'
    startup_env, startup_grants = _startup_authorization or (None, frozenset())
    if app_env == 'production' or startup_env == 'production':
        if app_env != 'production' or startup_env != 'production' or user_id not in startup_grants:
            return 'deletion_not_allowed'
        if getattr(update.effective_chat, 'type', None) != 'private':
            return 'private_chat_required'
    return None


def has_capability(update, capability: str) -> bool:
    return capability == 'client.delete' and client_delete_rejection(update) is None


# Process-wide, bounded to three categories; never retain identities or request data.
_rejection_last_logged = {}
REJECTION_LOG_INTERVAL = 60.0


def log_rejection(category):
    if category not in ('owner_not_allowed', 'chat_not_allowed', 'missing_identity'):
        return
    now = monotonic()
    last = _rejection_last_logged.get(category)
    if last is None or now - last >= REJECTION_LOG_INTERVAL:
        _rejection_last_logged[category] = now
        log_event('authorization_' + category)


def _guard(callback, *, allow_daily_users, command_name, crm_denial_reply=None, on_rejection=None, prefer_owner=False):
    @wraps(callback)
    async def guarded(update, context):
        category = (None if prefer_owner and authorized(update)
                    else rejection_category(update, allow_daily_users=allow_daily_users))
        if category is not None:
            if on_rejection is not None:
                on_rejection(update)
            log_rejection(category)
            # Feedback is opt-in and available only to an authorized CRM user.
            if crm_denial_reply and getattr(update, 'message', None) is not None and crm_authorized(update):
                await update.message.reply_text(crm_denial_reply)
            return None
        if command_name is not None:
            log_event('command_received', command_name)
        result = await callback(update, context)
        if command_name is not None:
            log_event('command_completed', command_name)
        return result
    return guarded


def owner_only(callback, *, command_name=None, crm_denial_reply=None):
    return _guard(callback, allow_daily_users=False, command_name=command_name,
                  crm_denial_reply=crm_denial_reply)


def crm_user_only(callback, *, command_name=None, on_rejection=None, prefer_owner=False):
    return _guard(callback, allow_daily_users=True, command_name=command_name,
                  on_rejection=on_rejection, prefer_owner=prefer_owner)
