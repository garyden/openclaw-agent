"""Explicit startup configuration. Importing this module does not load .env."""
from __future__ import annotations

import os
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from datetime import datetime

BASE_DIR = Path(__file__).resolve().parent
DEV_MEMORY_PATH = BASE_DIR / 'memory' / 'development.xml'


class ConfigurationError(ValueError):
    """Contains field names and safe diagnostics only, never configured values."""


def read_app_env(environ=None) -> str:
    env = os.environ if environ is None else environ
    value = env.get('APP_ENV', 'development')
    if value not in ('development', 'testing', 'production'):
        raise ConfigurationError('APP_ENV must be development, testing, or production')
    return value


@lru_cache(maxsize=1)
def _test_memory_directory():
    return tempfile.TemporaryDirectory(prefix='openclaw-crm-')


def _inside_git_checkout(path: Path) -> bool:
    return any(os.path.lexists(parent / '.git') for parent in path.parents)


def validate_production_memory(path: Path, *, validate_xml=True) -> None:
    if not path.is_absolute():
        raise ConfigurationError('Production CRM_MEMORY_PATH must be absolute')
    if '\x00' in str(path):
        raise ConfigurationError('Production CRM_MEMORY_PATH is invalid')
    try:
        resolved = path.resolve(strict=True)
        if (_inside_git_checkout(path) or _inside_git_checkout(resolved)
                or resolved.is_relative_to(BASE_DIR)):
            raise ConfigurationError('Production CRM_MEMORY_PATH must be outside Git checkouts')
        if (not resolved.is_file() or resolved.stat().st_nlink != 1
                or not os.access(resolved, os.R_OK | os.W_OK)
                or not os.access(resolved.parent, os.W_OK | os.X_OK)):
            raise ConfigurationError('Production CRM_MEMORY_PATH must be a readable and writable regular file in a writable directory')
        if validate_xml:
            with resolved.open('r+b') as source:
                if ET.parse(source).getroot().tag != 'memory':
                    raise ConfigurationError('Production CRM_MEMORY_PATH must have a <memory> XML root')
    except (OSError, RuntimeError, ET.ParseError, UnicodeError, LookupError):
        raise ConfigurationError('Production CRM_MEMORY_PATH must point to existing accessible CRM XML') from None


def _resolve_development_memory(raw_path, *, checkout_relative: bool) -> Path:
    approved = BASE_DIR / 'memory'
    try:
        path = Path(raw_path).expanduser() if raw_path else DEV_MEMORY_PATH
        if checkout_relative:
            path = BASE_DIR / path
        resolved = path.resolve()
        if not raw_path and resolved != path:
            raise ConfigurationError('Default development CRM path must not use symlinks')
        if (approved.resolve() != approved or resolved == approved
                or not resolved.is_relative_to(approved)):
            raise ConfigurationError('Development CRM_MEMORY_PATH must be inside the checkout memory directory')
        try:
            metadata = resolved.stat()
        except FileNotFoundError:
            return resolved
        if not stat.S_ISREG(metadata.st_mode):
            raise ConfigurationError('Development CRM_MEMORY_PATH must name a regular file')
        if metadata.st_nlink != 1:
            raise ConfigurationError('Development CRM_MEMORY_PATH must not use hard links')
        return resolved
    except ConfigurationError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError('Development CRM_MEMORY_PATH is invalid') from None


def resolve_memory_path(environ=None, *, explicit_path=None, validate_xml=True) -> Path:
    env = os.environ if environ is None else environ
    app_env = read_app_env(env)
    configured = env.get('CRM_MEMORY_PATH', '').strip()
    if app_env == 'production':
        if not configured:
            raise ConfigurationError('CRM_MEMORY_PATH is required in production')
        path = Path(configured)
        validate_production_memory(path, validate_xml=validate_xml)
        resolved = path.resolve()
        if explicit_path is not None and Path(explicit_path).resolve() != resolved:
            raise ConfigurationError('Production CRM must use CRM_MEMORY_PATH')
        return resolved

    raw_path = explicit_path if explicit_path is not None else configured
    if app_env == 'development':
        return _resolve_development_memory(raw_path, checkout_relative=explicit_path is None)

    if not raw_path:
        return Path(_test_memory_directory().name).resolve() / 'memory.xml'

    path = Path(raw_path).expanduser()
    if explicit_path is None:
        path = BASE_DIR / path
    resolved = path.resolve()
    if (
        not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve())
        or _inside_git_checkout(resolved) or resolved.is_relative_to(BASE_DIR)
    ):
        raise ConfigurationError('Testing CRM_MEMORY_PATH must be in a temporary directory outside Git checkouts')
    return resolved


def parse_ids(value: str, field: str, *, positive: bool = False) -> frozenset[int]:
    if not value.strip():
        return frozenset()
    parts = value.split(',')
    if any(not re.fullmatch(r'-?[0-9]+', part.strip()) for part in parts):
        raise ConfigurationError(f'{field} must contain comma-separated numeric IDs')
    try:
        ids = frozenset(int(part.strip()) for part in parts)
    except ValueError:
        raise ConfigurationError(f'{field} contains an invalid ID') from None
    if 0 in ids or (positive and any(number < 0 for number in ids)):
        raise ConfigurationError(f'{field} contains an invalid ID')
    return ids


def read_client_delete_grants(env, crm_users) -> frozenset[int]:
    field_name = 'TELEGRAM_CLIENT_DELETE_USER_IDS'
    grants = parse_ids(env.get(field_name, ''), field_name, positive=True)
    if not grants.issubset(crm_users):
        raise ConfigurationError(f'{field_name} must be a subset of TELEGRAM_ALLOWED_USER_IDS')
    return grants


def read_excel_grants(env, crm_users) -> tuple[frozenset[int], frozenset[int]]:
    def read(field_name):
        grants = parse_ids(env.get(field_name, ''), field_name, positive=True)
        if not grants.issubset(crm_users):
            raise ConfigurationError(f'{field_name} must be a subset of TELEGRAM_ALLOWED_USER_IDS')
        return grants

    return read('TELEGRAM_EXCEL_EXPORT_USER_IDS'), read('TELEGRAM_EXCEL_SYNC_USER_IDS')


@dataclass(frozen=True)
class Settings:
    # repr=False prevents accidental token disclosure in logs or exceptions.
    token: str = field(repr=False)
    owner_ids: frozenset[int] = field(repr=False)
    chat_ids: frozenset[int] = field(repr=False)
    app_env: str
    crm_memory_path: Path = field(repr=False)
    allowed_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)
    client_delete_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)
    voice_transcription_model: str = 'gpt-transcribe'
    voice_enabled: bool = True
    production_excel_sync_enabled: bool = False
    excel_export_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)
    excel_sync_user_ids: frozenset[int] = field(default_factory=frozenset, repr=False)


_excel_sync_startup: tuple[str, bool] | None = None
_excel_grants_startup: tuple[frozenset[int], frozenset[int]] = (frozenset(), frozenset())


def read_production_excel_sync_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    value = env.get('PRODUCTION_EXCEL_SYNC_ENABLED', 'false').strip().casefold()
    if value not in {'true', 'false'}:
        raise ConfigurationError('PRODUCTION_EXCEL_SYNC_ENABLED must be true or false')
    return value == 'true'


def set_excel_sync_startup(settings: Settings) -> None:
    global _excel_sync_startup, _excel_grants_startup
    if _excel_sync_startup is None:
        _excel_sync_startup = (settings.app_env, settings.production_excel_sync_enabled)
        _excel_grants_startup = (settings.excel_export_user_ids, settings.excel_sync_user_ids)


def effective_excel_grants() -> tuple[frozenset[int], frozenset[int]]:
    """Intersect the validated startup and current Production delegation lists."""
    if excel_sync_environment() != 'production':
        return frozenset(), frozenset()
    try:
        users = parse_ids(os.getenv('TELEGRAM_ALLOWED_USER_IDS', ''), 'TELEGRAM_ALLOWED_USER_IDS', positive=True)
        exports, syncs = read_excel_grants(os.environ, users)
    except ConfigurationError:
        return frozenset(), frozenset()
    startup_exports, startup_syncs = _excel_grants_startup
    return startup_exports & exports, startup_syncs & syncs


def excel_sync_environment() -> str | None:
    """Return an eligible runtime environment, using the startup and live Production gates."""
    try:
        environment = read_app_env()
        startup_env, startup_enabled = _excel_sync_startup or (None, False)
        if environment == 'production' or startup_env == 'production':
            if (environment != 'production' or startup_env != 'production'
                    or not startup_enabled or not read_production_excel_sync_enabled()):
                return None
        return environment
    except ConfigurationError:
        return None


def read_settings(environ=None) -> Settings:
    env = os.environ if environ is None else environ
    app_env = read_app_env(env)
    token = env.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        raise ConfigurationError('TELEGRAM_BOT_TOKEN is required')
    owners = parse_ids(env.get('TELEGRAM_OWNER_IDS', ''), 'TELEGRAM_OWNER_IDS', positive=True)
    chats = parse_ids(env.get('TELEGRAM_ALLOWED_CHAT_IDS', ''), 'TELEGRAM_ALLOWED_CHAT_IDS')
    if not owners or not chats:
        raise ConfigurationError('TELEGRAM_OWNER_IDS and TELEGRAM_ALLOWED_CHAT_IDS are required')

    users = parse_ids(env.get('TELEGRAM_ALLOWED_USER_IDS', ''),
                      'TELEGRAM_ALLOWED_USER_IDS', positive=True)
    delete_users = read_client_delete_grants(env, users)
    excel_exports, excel_syncs = read_excel_grants(env, users)
    voice_model = env.get('VOICE_TRANSCRIPTION_MODEL', 'gpt-transcribe').strip()
    if voice_model != 'gpt-transcribe':
        raise ConfigurationError('VOICE_TRANSCRIPTION_MODEL must be gpt-transcribe')
    voice_enabled = env.get('VOICE_ENABLED', 'true').strip().casefold()
    if voice_enabled not in {'true', 'false'}:
        raise ConfigurationError('VOICE_ENABLED must be true or false')
    production_excel_sync_enabled = read_production_excel_sync_enabled(env)

    smtp_fields = ('EMAIL_HOST', 'EMAIL_PORT', 'EMAIL_USER', 'EMAIL_PASSWORD')
    if any(env.get(key, '').strip() for key in smtp_fields):
        if not all(env.get(key, '').strip() for key in smtp_fields):
            raise ConfigurationError('SMTP requires EMAIL_HOST, EMAIL_PORT, EMAIL_USER, EMAIL_PASSWORD')
        try:
            port = int(env['EMAIL_PORT'])
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ConfigurationError('EMAIL_PORT must be an integer from 1 to 65535') from None

    enabled = env.get('DAILY_BRIEF_ENABLED', '').strip().lower()
    if enabled not in ('', '0', 'false', 'no', 'off', '1', 'true', 'yes', 'on'):
        raise ConfigurationError('DAILY_BRIEF_ENABLED must be a boolean')
    if enabled in ('1', 'true', 'yes', 'on'):
        target = parse_ids(env.get('DAILY_BRIEF_CHAT_ID', ''), 'DAILY_BRIEF_CHAT_ID')
        if len(target) != 1 or not target.issubset(chats):
            raise ConfigurationError('DAILY_BRIEF_CHAT_ID must be one allowed chat ID')
        try:
            clock = env.get('DAILY_BRIEF_TIME', '08:00')
            if not re.fullmatch(r'[0-9]{2}:[0-9]{2}', clock):
                raise ValueError
            datetime.strptime(clock, '%H:%M')
        except ValueError:
            raise ConfigurationError('DAILY_BRIEF_TIME must use valid HH:MM') from None
        try:
            ZoneInfo(env.get('DAILY_BRIEF_TIMEZONE', 'America/New_York'))
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigurationError('DAILY_BRIEF_TIMEZONE must be a valid timezone') from None
    return Settings(token, owners, chats, app_env, resolve_memory_path(env), users, delete_users,
                    voice_model, voice_enabled == 'true', production_excel_sync_enabled,
                    excel_exports, excel_syncs)


def load_settings(env_path: Path | str | None = None) -> Settings:
    app_env = read_app_env()
    if app_env == 'development' or (app_env == 'testing' and env_path is not None):
        from dotenv import dotenv_values

        path = BASE_DIR / '.env.development' if env_path is None else env_path
        values = dotenv_values(path, interpolate=False)
        # Select the environment before loading credentials from a file.
        if 'APP_ENV' in values and values['APP_ENV'] != app_env:
            raise ConfigurationError('Select APP_ENV in the process environment before loading settings')
        for key, value in values.items():
            if value is not None:
                os.environ.setdefault(key, value)
    return read_settings()
