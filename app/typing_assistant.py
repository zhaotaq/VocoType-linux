"""Pure helpers for non-blocking physical-keyboard correction.

The IBus engine owns timers, focus checks and text replacement.  This module
only defines bounded settings, sentence extraction and conservative output
validation so it can be tested without a desktop session.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
from typing import Any, Mapping


_SENTENCE_BOUNDARIES = frozenset("。！？!?；;\n\r")
_WRAPPER_RE = re.compile(
    r"^\s*(?:修改后|修正后|纠错后|建议|输出|答案|final\s+answer)\s*[:：]",
    flags=re.IGNORECASE,
)
_PROMPT_LEAK_RE = re.compile(
    r"</?(?:source|context_before|context_after)>|system\s+prompt|系统提示词",
    flags=re.IGNORECASE,
)
_PROTECTED_TOKEN_RE = re.compile(
    r"`[^`\n]+`|https?://[^\s，。！？；：、]+|"
    r"(?:\.{0,2}/|~/)[^\s，。！？；：、]+|"
    r"[A-Za-z_][A-Za-z0-9_./:@+-]{2,}|\d+(?:\.\d+){1,3}"
)


def _bounded_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


@dataclass(frozen=True)
class TypingAssistantSettings:
    enabled: bool = False
    mode: str = "suggest"
    idle_ms: int = 900
    punctuation_idle_ms: int = 280
    min_chars: int = 3
    max_chars: int = 240
    max_context_chars: int = 80
    max_tokens: int = 192
    skip_terminal: bool = True

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "TypingAssistantSettings":
        cfg = value if isinstance(value, Mapping) else {}
        # Replacement is deliberately user-confirmed.  An automatic delete +
        # insert cannot be made atomic across every IBus client, so accepting
        # an old "automatic" value safely degrades to the Tab-confirmed mode.
        mode = "suggest"
        return cls(
            enabled=bool(cfg.get("enabled", False)),
            mode=mode,
            idle_ms=_bounded_int(cfg.get("idle_ms"), 900, 150, 5000),
            punctuation_idle_ms=_bounded_int(
                cfg.get("punctuation_idle_ms"), 280, 80, 3000
            ),
            min_chars=_bounded_int(cfg.get("min_chars"), 3, 2, 80),
            max_chars=_bounded_int(cfg.get("max_chars"), 240, 16, 2000),
            max_context_chars=_bounded_int(
                cfg.get("max_context_chars"), 80, 0, 500
            ),
            max_tokens=_bounded_int(cfg.get("max_tokens"), 192, 32, 1024),
            skip_terminal=bool(cfg.get("skip_terminal", True)),
        )


@dataclass(frozen=True)
class SentenceWindow:
    full_text: str
    start: int
    end: int
    cursor: int
    text: str
    context_before: str
    context_after: str


@dataclass(frozen=True)
class PendingTypingSuggestion:
    generation: int
    focus_generation: int
    full_text: str
    cursor: int
    start: int
    end: int
    original: str
    replacement: str


def sentence_window_before_cursor(
    text: str,
    cursor: int,
    *,
    max_chars: int,
    max_context_chars: int,
) -> SentenceWindow | None:
    """Return the current sentence ending at or immediately before cursor."""

    full = str(text or "")
    safe_cursor = max(0, min(int(cursor), len(full)))
    end = safe_cursor
    while end > 0 and full[end - 1].isspace() and full[end - 1] not in "\n\r":
        end -= 1
    if end <= 0:
        return None

    # When the last character closes the sentence, look for the previous
    # boundary so the closing punctuation remains part of this request.
    scan_from = end - 2 if full[end - 1] in _SENTENCE_BOUNDARIES else end - 1
    boundary = -1
    for index in range(scan_from, -1, -1):
        if full[index] in _SENTENCE_BOUNDARIES:
            boundary = index
            break
    start = boundary + 1
    while start < end and full[start].isspace():
        start += 1
    start = max(start, end - max(1, int(max_chars)))
    while start < end and full[start].isspace():
        start += 1
    fragment = full[start:end]
    if not fragment.strip():
        return None

    context_limit = max(0, int(max_context_chars))
    before = full[max(0, start - context_limit) : start] if context_limit else ""
    after = full[end : min(len(full), end + context_limit)] if context_limit else ""
    return SentenceWindow(
        full_text=full,
        start=start,
        end=end,
        cursor=safe_cursor,
        text=fragment,
        context_before=before,
        context_after=after,
    )


def is_sentence_closing_commit(text: str) -> bool:
    stripped = str(text or "").rstrip()
    return bool(stripped and stripped[-1] in _SENTENCE_BOUNDARIES)


def _protected_tokens(text: str) -> Counter[str]:
    value = str(text or "")
    tokens = [match.group(0) for match in _PROTECTED_TOKEN_RE.finditer(value)]
    # Protect ordinary dates, amounts and counts as well as version strings.
    # Keep multiplicity: changing one of two identical numbers is still a
    # factual change and must not pass a spelling-only correction gate.
    tokens.extend(match.group(0) for match in re.finditer(r"\d+(?:[.,]\d+)*", value))
    return Counter(tokens)


def normalize_correction_candidate(text: str) -> str:
    value = str(text or "").strip()
    if _WRAPPER_RE.match(value):
        return ""
    if value.startswith("```") or value.endswith("```"):
        return ""
    if _PROMPT_LEAK_RE.search(value):
        return ""
    return value


def is_acceptable_correction(
    original: str,
    candidate: str,
    *,
    max_chars: int,
) -> bool:
    """Reject blank, expansive or structurally unrelated model output."""

    source = str(original or "").strip()
    replacement = normalize_correction_candidate(candidate)
    if not source or not replacement or replacement == source:
        return False
    allowed_growth = max(3, len(source) // 4)
    if len(replacement) > min(int(max_chars), len(source) + allowed_growth):
        return False
    if "\n" not in source and ("\n" in replacement or "\r" in replacement):
        return False
    if _protected_tokens(source) != _protected_tokens(replacement):
        return False
    source_boundaries = sum(char in _SENTENCE_BOUNDARIES for char in source)
    replacement_boundaries = sum(char in _SENTENCE_BOUNDARIES for char in replacement)
    if source_boundaries and replacement_boundaries > source_boundaries:
        return False
    # Homophone corrections can alter every character in a very short word,
    # so use a permissive floor while still rejecting unrelated generations.
    similarity = SequenceMatcher(None, source, replacement).ratio()
    if similarity < (0.25 if len(source) <= 4 else 0.58):
        return False
    return True


__all__ = [
    "PendingTypingSuggestion",
    "SentenceWindow",
    "TypingAssistantSettings",
    "is_acceptable_correction",
    "is_sentence_closing_commit",
    "normalize_correction_candidate",
    "sentence_window_before_cursor",
]
