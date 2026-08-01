"""Pure state tracking for the graphical settings editor."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any


def editor_state_fingerprint(state: Any) -> str:
    """Return a deterministic, content-only fingerprint for editor values."""

    encoded = json.dumps(
        state,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def content_revision(content: bytes | None) -> str:
    """Fingerprint a file snapshot while distinguishing missing from empty."""

    if content is None:
        return "missing"
    return "sha256:" + hashlib.sha256(content).hexdigest()


@dataclass
class SettingsChangeTracker:
    """Compare live settings with the last loaded/saved state.

    Workflow and correction forms are staged editors: their values do not
    enter the actual rule list until the user applies the form.  Track those
    drafts separately so closing or reloading cannot silently discard them.
    """

    baseline_fingerprint: str | None = None
    workflow_draft: bool = False
    correction_draft: bool = False

    def reset(self, state: Any) -> None:
        self.baseline_fingerprint = editor_state_fingerprint(state)
        self.workflow_draft = False
        self.correction_draft = False

    def mark_workflow_draft(self) -> None:
        self.workflow_draft = True

    def mark_correction_draft(self) -> None:
        self.correction_draft = True

    def clear_workflow_draft(self) -> None:
        self.workflow_draft = False

    def clear_correction_draft(self) -> None:
        self.correction_draft = False

    def pending_drafts(self) -> tuple[str, ...]:
        result: list[str] = []
        if self.workflow_draft:
            result.append("workflow")
        if self.correction_draft:
            result.append("correction")
        return tuple(result)

    def dirty_reasons(self, state: Any, *, state_valid: bool = True) -> tuple[str, ...]:
        reasons: list[str] = []
        if (
            not state_valid
            or self.baseline_fingerprint is None
            or editor_state_fingerprint(state) != self.baseline_fingerprint
        ):
            reasons.append("settings")
        if self.workflow_draft:
            reasons.append("workflow_draft")
        if self.correction_draft:
            reasons.append("correction_draft")
        return tuple(reasons)

    def is_dirty(self, state: Any, *, state_valid: bool = True) -> bool:
        return bool(self.dirty_reasons(state, state_valid=state_valid))


__all__ = [
    "SettingsChangeTracker",
    "content_revision",
    "editor_state_fingerprint",
]
