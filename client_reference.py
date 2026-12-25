from __future__ import annotations

import re
from difflib import SequenceMatcher
import unicodedata


_VOICE_LOOKUP = (
    re.compile(
        r"(?:please\s+)?(?:get|show(?:\s+me)?|find|look\s+up|lookup|search(?:\s+for)?)"
        r"\s+(?:the\s+)?(?:client|customer)\s+(.+)", re.IGNORECASE,
    ),
    re.compile(
        r"(?:please\s+)?show\s+me\s+the\s+information\s+for\s+(.+)", re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:请|請)\s*)?(?:(?:帮我|幫我)\s*)?(?:查一下|查找|查询|查詢|查看|查)\s*"
        r"(?:(?:客户|客戶)\s*(?:(?:[，,]\s*)?完整姓名是\s*)?(.+?)"
        r"|(.+?)\s*的\s*(?:资料|資料|档案|檔案))",
    ),
)
_VOICE_LOOKUP_QUALIFIERS = re.compile(
    r"\b(?:and|or|with|then|both|all|plus|as well as|details?|info(?:rmation)?|profile|records?|whose|who)\b"
    r"|然后|然後|再\s*(?:删除|刪除|更新|修改|移除)|以及|或者|还有|還有|跟进|跟進|和|与|與|及|或|的",
    re.IGNORECASE,
)


def voice_lookup_name_span(transcript: str) -> str | None:
    """Capture the text between the recognized lookup phrase boundaries."""
    text = transcript.strip().rstrip(".?!。？！").rstrip()
    for pattern in _VOICE_LOOKUP:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        name = next(part for part in match.groups() if part is not None).strip()
        # The client marker and optional record suffix are grammar, never name edits.
        return re.sub(r"\s*的\s*(?:资料|資料|档案|檔案)$", "", name)
    return None


def _is_han(char: str) -> bool:
    return char == "〇" or unicodedata.name(char, "").startswith(
        ("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
    )


def parse_voice_lookup_name(transcript: str) -> str | None:
    """Return a full name span from a supported single-client lookup form."""
    name = voice_lookup_name_span(transcript)
    if not name:
        return None
    placeholders = {"client", "customer", "the client", "the customer", "客户", "客戶", "这个客户", "這個客戶"}
    tokens = name.split()
    if (not any(char.isalpha() for char in name)
            or name.casefold() in placeholders
            or _VOICE_LOOKUP_QUALIFIERS.search(name)
            or any(_is_han(left[-1]) and _is_han(right[0]) for left, right in zip(tokens, tokens[1:]))
            or any(not (char.isalnum() or unicodedata.category(char).startswith("M")
                        or char in " -'’.·") for char in name)):
        return None
    return name


def _normalize_name(value: object) -> str:
    text = str(value or "").casefold().strip()
    return " ".join(re.findall(r"\w+", text, flags=re.UNICODE))


def resolve_client_reference(
    spoken_name: str,
    clients: list[dict],
    *,
    likely_threshold: float = 0.78,
    ambiguity_margin: float = 0.08,
    candidate_limit: int | None = 3,
) -> dict:
    """Resolve a spoken name without silently guessing between close candidates."""
    target = _normalize_name(spoken_name)
    named_clients = [
        client for client in clients if _normalize_name(client.get("name", ""))
    ]
    if not target:
        return {"status": "not_found", "client": None, "candidates": [], "score": 0.0}

    exact = [
        client
        for client in named_clients
        if _normalize_name(client.get("name", "")) == target
    ]
    if len(exact) == 1:
        return {"status": "exact", "client": exact[0], "candidates": exact, "score": 1.0}
    if len(exact) > 1:
        return {"status": "ambiguous", "client": None, "candidates": exact, "score": 1.0}

    scored = sorted(
        (
            (
                SequenceMatcher(
                    None,
                    target,
                    _normalize_name(client.get("name", "")),
                ).ratio(),
                client,
            )
            for client in named_clients
        ),
        key=lambda item: (-item[0], str(item[1].get("name", "")).casefold()),
    )
    if not scored or scored[0][0] < likely_threshold:
        return {"status": "not_found", "client": None, "candidates": [], "score": 0.0}

    top_score = scored[0][0]
    close = [
        client
        for score, client in scored
        if score >= likely_threshold and top_score - score < ambiguity_margin
    ]
    if len(close) > 1:
        return {
            "status": "ambiguous",
            "client": None,
            "candidates": close[:candidate_limit],
            "score": top_score,
        }

    return {
        "status": "likely",
        "client": scored[0][1],
        "candidates": [scored[0][1]],
        "score": top_score,
    }
