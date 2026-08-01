"""Pure helpers for Rime-backed cross-commit candidate ranking."""

from __future__ import annotations

import re
from typing import Sequence


_CODE_RE = re.compile(r"[A-Za-z']+")


def normalize_rime_preedit(value: str) -> str:
    """Reduce a full-pinyin preedit such as ``cuo bie`` to ``cuobie``."""

    return "".join(_CODE_RE.findall(str(value or ""))).lower()


def contextual_candidate_order(
    previous_commit: str,
    combined_candidates: Sequence[str],
    current_candidates: Sequence[str],
) -> tuple[int, ...]:
    """Promote the suffix predicted by Rime's combined-code candidates.

    Returned indices map display positions to the original current menu.  No
    candidate text is invented and the order is unchanged when Rime cannot
    prove a prefix/suffix relationship.
    """

    current = [str(item or "") for item in current_candidates]
    identity = tuple(range(len(current)))
    prefix = str(previous_commit or "")
    if not prefix or len(current) < 2:
        return identity

    for full_candidate in combined_candidates:
        text = str(full_candidate or "")
        if not text.startswith(prefix) or len(text) <= len(prefix):
            continue
        suffix = text[len(prefix) :]
        try:
            original_index = current.index(suffix)
        except ValueError:
            continue
        if original_index <= 0:
            return identity
        return (original_index,) + tuple(
            index for index in range(len(current)) if index != original_index
        )
    return identity


__all__ = ["contextual_candidate_order", "normalize_rime_preedit"]
