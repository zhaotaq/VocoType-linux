"""Optional app-aware workflow selection for voice text processing.

The workflow layer is intentionally disabled by default.  When enabled, a
small rule list maps the active-window diagnostic string collected by the IBus
engine to a prompt profile and optional glossary.  It does not inspect or log
the surrounding text, and a malformed rule simply falls back to the default
behavior.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional

from app.rule_editor import MAX_WORKFLOW_RULES


@dataclass(frozen=True)
class WorkflowDecision:
    """Resolved workflow for one recording session."""

    name: str = "default"
    prompt_profile: Optional[str] = None
    glossary: tuple[str, ...] = ()


def _as_text_list(value: Any) -> list[str]:
    if isinstance(value, str):
        values: Iterable[Any] = value.splitlines()
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = ()
    result: list[str] = []
    for item in values:
        text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def _normalize_glossary(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, (list, tuple, set, str)) else []
    if isinstance(values, str):
        values = values.splitlines()
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if isinstance(item, dict):
            item = item.get("term", item.get("surface", item.get("text", "")))
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(result)


class WorkflowManager:
    """Resolve optional per-application prompt profiles.

    Rules intentionally use substring matching against the already-redacted
    active-window summary (class/title/process).  This keeps the feature
    usable on both X11 and the current best-effort Wayland path without
    requiring accessibility permissions or reading application contents.
    """

    def __init__(self, config: Dict[str, Any] | None = None):
        cfg = dict(config or {})
        self.enabled = bool(cfg.get("enabled", False))
        self.default_profile = self._optional_text(cfg.get("default_profile"))
        self.default_glossary = _normalize_glossary(cfg.get("glossary", []))
        raw_rules = cfg.get("rules", [])
        self.rules = (
            [rule for rule in raw_rules[:MAX_WORKFLOW_RULES] if isinstance(rule, dict)]
            if isinstance(raw_rules, list)
            else []
        )

    @staticmethod
    def _optional_text(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        return text or None

    @staticmethod
    def _matches(rule: Dict[str, Any], context: str) -> bool:
        match = rule.get("match", {})
        if not isinstance(match, dict):
            return False
        haystack = str(context or "").lower()

        # `contains` is the compact form; the named fields make config files
        # self-documenting and are aliases rather than separate constraints.
        needles: list[str] = []
        for key in ("contains", "apps", "app", "classes", "class", "processes", "process", "titles", "title"):
            needles.extend(_as_text_list(match.get(key)))
        if not needles:
            return False
        return any(needle.lower() in haystack for needle in needles)

    def resolve(self, context: str) -> WorkflowDecision:
        if not self.enabled:
            return WorkflowDecision()

        for index, rule in enumerate(self.rules):
            if not self._matches(rule, context):
                continue
            profile = self._optional_text(rule.get("prompt_profile", rule.get("profile")))
            glossary = _normalize_glossary(rule.get("glossary", self.default_glossary))
            name = self._optional_text(rule.get("name")) or f"rule-{index + 1}"
            return WorkflowDecision(name=name, prompt_profile=profile, glossary=glossary)

        return WorkflowDecision(
            name="default",
            prompt_profile=self.default_profile,
            glossary=self.default_glossary,
        )
