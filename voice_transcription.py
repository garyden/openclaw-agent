"""Bounded, asynchronous transcription for bilingual CRM voice messages."""
import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
import math
from pathlib import Path
import string
import sys
import unicodedata

import httpx
from openai import APIConnectionError, APIResponseValidationError, APIStatusError, AsyncOpenAI


MAX_VOICE_SECONDS = 120
MAX_AUDIO_BYTES = 10 * 1024 * 1024
ATTEMPT_TIMEOUT = 6.0
TOTAL_TIMEOUT = 12.0
TOUR_NUMBERS = frozenset('12345')
STT_PROMPT = (
    "Real estate CRM voice notes in English, 简体中文, or 繁體中文 can mix languages. "
    "Transcribe in the original language and preserve names and numbers as spoken. "
    "请保留原话、姓名和数字。請保留原話、姓名和數字。 "
    "Do not translate, infer a name, or add words."
)


class Outcome(Enum):
    ACCEPTED = 'accepted'
    EMPTY = 'empty'
    INDETERMINATE = 'indeterminate'
    UNSUPPORTED = 'unsupported'
    MALFORMED = 'malformed'
    UNAVAILABLE = 'unavailable'


class TranscriptionRejected(Exception):
    def __init__(self, outcome: Outcome):
        self.outcome = outcome
        super().__init__(outcome.value)


class VoiceAudioRejected(ValueError):
    """Audio metadata or content exceeded the supported bounds."""


class TelegramFileRejected(ValueError):
    """A Telegram file had an invalid destination, encoding, or size."""


class TranscriptionNotAuthorized(Exception):
    """The caller lost permission to submit audio."""


def check_audio_size(size: int | None) -> None:
    if size is not None and (type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES):
        raise VoiceAudioRejected()


def check_voice_metadata(voice) -> None:
    duration = voice.duration
    if isinstance(duration, timedelta):
        duration = duration.total_seconds()
    if type(duration) not in (int, float) or not 0 < duration <= MAX_VOICE_SECONDS:
        raise VoiceAudioRejected()
    check_audio_size(voice.file_size)


async def download_voice_file(bot, telegram_file, path: Path) -> None:
    """Stream a Telegram-hosted file into a private temporary file with a hard cap."""
    try:
        await download_telegram_file(bot, telegram_file, path, max_bytes=MAX_AUDIO_BYTES)
    except TelegramFileRejected:
        raise VoiceAudioRejected() from None


async def download_telegram_file(bot, telegram_file, path: Path, *, max_bytes: int) -> None:
    def check_size(size):
        if size is not None and (type(size) is not int or not 0 < size <= max_bytes):
            raise TelegramFileRejected()

    check_size(telegram_file.file_size)
    if not telegram_file.file_path:
        raise TelegramFileRejected()
    url = httpx.URL(telegram_file.file_path)
    base = httpx.URL(bot.base_file_url)
    if (url.scheme != 'https' or url.host != base.host or url.port != base.port
            or url.userinfo or url.query or url.fragment or not url.path.startswith(base.path.rstrip('/') + '/')):
        raise TelegramFileRejected()

    written = 0
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        async with client.stream('GET', url, headers={'Accept-Encoding': 'identity'}) as response:
            response.raise_for_status()
            if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                raise TelegramFileRejected()
            length = response.headers.get('content-length')
            if length is not None:
                if not length.isascii() or not length.isdecimal() or len(length) > 8:
                    raise TelegramFileRejected()
                check_size(int(length))
            with path.open('wb') as output:
                async for chunk in response.aiter_raw(chunk_size=64 * 1024):
                    written += len(chunk)
                    check_size(written)
                    output.write(chunk)
    check_size(written)


def validate_transcript(response, *, allow_tour_number: bool = False) -> Outcome:
    text = getattr(response, 'text', None)
    if not isinstance(text, str):
        return Outcome.MALFORMED

    scripts = set()
    previous_letter = False
    has_number = False
    for char in text:
        category = unicodedata.category(char)
        if category.startswith('C'):
            return Outcome.MALFORMED
        name = unicodedata.name(char, '')
        if name.startswith('THAI '):
            return Outcome.UNSUPPORTED
        if name.startswith(('CJK UNIFIED IDEOGRAPH', 'CJK COMPATIBILITY IDEOGRAPH', 'IDEOGRAPHIC NUMBER ZERO')):
            scripts.add('zh')
            previous_letter = True
            continue
        if category.startswith('L') and name.startswith('LATIN '):
            scripts.add('en')
            previous_letter = True
            continue
        if category.startswith('M') and previous_letter and name.startswith('COMBINING '):
            continue
        previous_letter = False
        if char in '0123456789０１２３４５６７８９':
            has_number = True
        elif not (category == 'Zs' or category.startswith('P') or char in string.punctuation + '￥¥€£＋'):
            return Outcome.UNSUPPORTED

    # SDK 2.8.1 exposes the newer API field as a Pydantic extra.
    extra = getattr(response, 'model_extra', None)
    if extra is not None and not isinstance(extra, dict):
        return Outcome.MALFORMED
    languages = (extra or {}).get('languages', [])
    if not isinstance(languages, list) or any(
        not isinstance(item, dict) or not isinstance(item.get('code'), str) or not item['code']
        for item in languages
    ):
        return Outcome.MALFORMED
    codes = {item['code'] for item in languages}
    if codes - {'zh', 'en'}:
        return Outcome.UNSUPPORTED
    if not scripts and not has_number:
        return Outcome.EMPTY
    if not codes and allow_tour_number and text.strip() in TOUR_NUMBERS:
        return Outcome.ACCEPTED
    if not codes or ('zh' in scripts and 'zh' not in codes) or (scripts == {'en'} and 'en' not in codes):
        return Outcome.INDETERMINATE
    return Outcome.ACCEPTED


def _retry_delay(error: APIStatusError) -> float | None:
    if error.status_code != 429:
        return 0.0 if error.status_code in (408, 409) or 500 <= error.status_code <= 599 else None
    headers = error.response.headers
    milliseconds = headers.get('retry-after-ms')
    retry_after = headers.get('retry-after')
    try:
        if milliseconds is not None:
            delay = float(milliseconds) / 1000
        elif retry_after is None:
            delay = 0.25
        else:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0.0, delay) if math.isfinite(delay) else None


async def transcribe_file(
    path: Path, *, api_key: str, model: str, allow_tour_number: bool = False,
    may_submit: Callable[[], bool] | None = None,
) -> str:
    check_audio_size(path.stat().st_size)
    if not api_key:
        raise TranscriptionRejected(Outcome.UNAVAILABLE)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TOTAL_TIMEOUT
    outcome = Outcome.UNAVAILABLE
    try:
        async with asyncio.timeout_at(deadline):
            sdk = AsyncOpenAI(api_key=api_key, max_retries=0)
            try:
                client = await sdk.__aenter__()
                for attempt in range(2):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    if may_submit is not None and not may_submit():
                        raise TranscriptionNotAuthorized()
                    timeout = min(ATTEMPT_TIMEOUT, remaining)
                    delay = 0.0
                    try:
                        async with asyncio.timeout(timeout):
                            with path.open('rb') as audio:
                                response = await client.audio.transcriptions.create(
                                    file=audio, model=model, prompt=STT_PROMPT, response_format='json',
                                    extra_body={'languages': ['zh', 'en']}, timeout=timeout,
                                )
                    except (TimeoutError, APIConnectionError):
                        outcome = Outcome.UNAVAILABLE
                    except APIResponseValidationError:
                        outcome = Outcome.MALFORMED
                        break
                    except APIStatusError as error:
                        outcome = Outcome.UNAVAILABLE
                        delay = _retry_delay(error)
                        if delay is None:
                            break
                    else:
                        outcome = validate_transcript(response, allow_tour_number=allow_tour_number)
                        if outcome is Outcome.ACCEPTED and loop.time() < deadline:
                            text = response.text
                            break
                        if outcome not in {Outcome.EMPTY, Outcome.INDETERMINATE}:
                            break
                    if attempt == 0 and delay:
                        if delay >= deadline - loop.time():
                            break
                        await asyncio.sleep(delay)
            finally:
                # The outer timer may already have delivered cancellation.
                # Bound the explicit SDK close by the same absolute deadline.
                interrupted = isinstance(sys.exception(), asyncio.CancelledError)
                try:
                    async with asyncio.timeout_at(deadline):
                        await sdk.close()
                except TimeoutError:
                    outcome = Outcome.UNAVAILABLE
                except Exception:
                    if not interrupted:
                        raise
    except TimeoutError:
        raise TranscriptionRejected(Outcome.UNAVAILABLE) from None
    # Never return a result after the deadline, including during client shutdown.
    if outcome is Outcome.ACCEPTED and loop.time() < deadline:
        return text
    if outcome is Outcome.ACCEPTED:
        outcome = Outcome.UNAVAILABLE
    raise TranscriptionRejected(outcome)
