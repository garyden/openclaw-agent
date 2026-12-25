"""Local comparison signals only. A match never authorizes report disclosure.

Limits are per operation: 80 code points per name, 500 candidates per scan,
4,096 distinct Han reading lookups, and eight alternate readings per character.
An incomplete scan must not be interpreted as evidence of a unique match.
"""
from collections.abc import Iterable
from enum import Enum
from functools import lru_cache
from itertools import groupby, islice
import re
import unicodedata


MAX_NAME_LENGTH = 80
MAX_CANDIDATES = 500
MAX_PRONUNCIATION_LOOKUPS = 4096
MAX_ALTERNATE_READINGS = 8
_UNKNOWN_READING = "<unknown>"
_TONED_SYLLABLE = re.compile(
    r"(?:(?:zh|ch|sh|[bpmfdtnlgkhjqxrzcswy])?"
    r"(?:a|ai|an|ang|ao|e|ei|en|eng|er|o|ong|ou|"
    r"i|ia|ian|iang|iao|ie|in|ing|iong|iu|"
    r"u|ua|uai|uan|uang|ue|ui|un|ueng|uo|[vü](?:an|e|n)?|ê)"
    r"|m|n|ng|hm|hng)[1-5]"
)


class MatchResult(Enum):
    EXACT = "exact"
    SCRIPT_EQUIVALENT = "script_equivalent"
    HOMOPHONE = "homophone"
    NO_MATCH = "no_match"
    INCOMPLETE = "incomplete"


def _is_han(character: str) -> bool:
    return character == "〇" or unicodedata.name(character, "").startswith(
        ("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")
    )


def contains_han(name: str) -> bool:
    return any(map(_is_han, name))


def _segments(name: str) -> tuple[tuple[bool, str], ...]:
    return tuple(
        (han, text if han else " ".join(text.casefold().split()))
        for han, characters in groupby(name.strip(), key=_is_han)
        if (text := "".join(characters))
    )


@lru_cache(maxsize=1)
def _load_dependencies():
    from opencc import OpenCC
    from pypinyin import Style, pinyin

    def read(character):
        return pinyin(character, style=Style.TONE3, heteronym=True,
                      neutral_tone_with_five=True, errors=lambda _: [_UNKNOWN_READING])

    return OpenCC("t2s").convert, read


def dependencies_ready() -> bool:
    """Probe both bundled dictionaries even when the only comparison is exact."""
    try:
        convert, read = _load_dependencies()
        return convert("測試") == "测试" and "he2" in read("禾")[0]
    except Exception:
        return False


class _Comparison:
    def __init__(self):
        # Name-derived data stays local to one pair or scan.
        self._reading_cache: dict[str, frozenset[str] | None] = {}

    def _readings(self, character, read):
        if character not in self._reading_cache:
            if len(self._reading_cache) >= MAX_PRONUNCIATION_LOOKUPS:
                return None
            try:
                readings, = read(character)
                valid = (isinstance(readings, list) and 0 < len(readings) <= MAX_ALTERNATE_READINGS
                         and all(isinstance(token, str) and _TONED_SYLLABLE.fullmatch(token)
                                 for token in readings))
                self._reading_cache[character] = frozenset(readings) if valid else None
            except Exception:
                self._reading_cache[character] = None
        return self._reading_cache[character]

    def compare(self, first: str, second: str) -> MatchResult:
        if len(first) > MAX_NAME_LENGTH or len(second) > MAX_NAME_LENGTH:
            return MatchResult.INCOMPLETE
        if not first.strip() or not second.strip():
            return MatchResult.NO_MATCH
        if first == second:
            return MatchResult.EXACT

        left, right = _segments(first), _segments(second)
        if len(left) != len(right):
            return MatchResult.NO_MATCH
        han_pairs = []
        for (left_han, left_text), (right_han, right_text) in zip(left, right):
            if left_han != right_han or (not left_han and left_text != right_text):
                return MatchResult.NO_MATCH
            if left_han:
                han_pairs.append((left_text, right_text))
        if not han_pairs:
            return MatchResult.NO_MATCH

        try:
            convert, read = _load_dependencies()
            converted = [(convert(left_run), convert(right_run)) for left_run, right_run in han_pairs]
            if any(not 0 < len(run) <= MAX_NAME_LENGTH or not all(map(_is_han, run))
                   for pair in converted for run in pair):
                return MatchResult.INCOMPLETE
        except Exception:
            return MatchResult.INCOMPLETE
        if all(left_run == right_run for left_run, right_run in converted):
            return MatchResult.SCRIPT_EQUIVALENT
        if any(len(left_run) != len(right_run) for left_run, right_run in han_pairs):
            return MatchResult.NO_MATCH

        for left_run, right_run in han_pairs:
            for left_char, right_char in zip(left_run, right_run):
                left_readings = self._readings(left_char, read)
                right_readings = self._readings(right_char, read)
                if left_readings is None or right_readings is None:
                    return MatchResult.INCOMPLETE
                if left_readings.isdisjoint(right_readings):
                    return MatchResult.NO_MATCH
        return MatchResult.HOMOPHONE


def compare_names(first: str, second: str) -> MatchResult:
    """Compare names without rewriting either input or using external services."""
    return _Comparison().compare(first, second)


def scan_names(query: str, candidates: Iterable[str]) -> tuple[tuple[MatchResult, ...], bool]:
    """Return results in input order and whether the entire scan is determinate.

    Overflow returns no partial shortlist. The caller retains the original names
    and any stable identities, including duplicate records.
    """
    names = tuple(islice(candidates, MAX_CANDIDATES + 1))
    if len(names) > MAX_CANDIDATES or len(query) > MAX_NAME_LENGTH:
        return (), False
    comparison = _Comparison()
    results = tuple(comparison.compare(query, name) for name in names)
    return results, MatchResult.INCOMPLETE not in results
