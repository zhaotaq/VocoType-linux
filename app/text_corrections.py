"""User-confirmed deterministic corrections for recurring ASR mistakes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class CorrectionResult:
    text: str
    changed: bool = False
    replacement_count: int = 0


@dataclass(frozen=True)
class CorrectionRule:
    source: str
    target: str
    case_sensitive: bool = True
    whole_word: bool = False


class TextCorrectionManager:
    """Apply only corrections explicitly confirmed in user configuration."""

    MAX_RULES = 100
    MAX_RULE_LENGTH = 2000

    def __init__(self, config: Dict[str, Any] | None = None):
        cfg = dict(config or {})
        self.enabled = bool(cfg.get("enabled", False))
        raw_rules = cfg.get("rules", [])
        self.rules: list[CorrectionRule] = []
        if not isinstance(raw_rules, list):
            return
        for item in raw_rules[: self.MAX_RULES]:
            if not isinstance(item, dict):
                continue
            source = str(item.get("from", item.get("source", "")) or "").strip()
            target = str(item.get("to", item.get("target", "")) or "").strip()
            if (
                not source
                or not target
                or source == target
                or len(source) > self.MAX_RULE_LENGTH
                or len(target) > self.MAX_RULE_LENGTH
            ):
                continue
            self.rules.append(
                CorrectionRule(
                    source=source,
                    target=target,
                    case_sensitive=bool(item.get("case_sensitive", True)),
                    whole_word=bool(item.get("whole_word", False)),
                )
            )

    @staticmethod
    def count_rule_matches(text: str, rule: CorrectionRule) -> int:
        """Count non-overlapping matches exactly as :meth:`apply_rule` does."""
        if rule.case_sensitive and not rule.whole_word:
            return text.count(rule.source)

        pattern_text = re.escape(rule.source)
        if rule.whole_word:
            pattern_text = rf"(?<!\w){pattern_text}(?!\w)"
        flags = 0 if rule.case_sensitive else re.IGNORECASE
        return sum(1 for _match in re.finditer(pattern_text, text, flags=flags))

    @staticmethod
    def apply_rule(text: str, rule: CorrectionRule) -> tuple[str, int]:
        """Apply one normalized rule using the production replacement semantics.

        The settings-side preview calls this same function so its result cannot
        silently drift from the IBus production runtime.
        """
        if rule.case_sensitive and not rule.whole_word:
            count = TextCorrectionManager.count_rule_matches(text, rule)
            return text.replace(rule.source, rule.target), count

        pattern_text = re.escape(rule.source)
        if rule.whole_word:
            pattern_text = rf"(?<!\w){pattern_text}(?!\w)"
        flags = 0 if rule.case_sensitive else re.IGNORECASE
        return re.subn(pattern_text, lambda _match: rule.target, text, flags=flags)

    # Keep the private spelling for source compatibility with older callers.
    _apply_rule = apply_rule

    def apply(self, text: str) -> CorrectionResult:
        original = str(text or "")
        if not self.enabled or not self.rules:
            return CorrectionResult(original)

        processed = original
        count = 0
        for rule in self.rules:
            processed, replaced = self.apply_rule(processed, rule)
            count += replaced
        return CorrectionResult(
            processed,
            changed=processed != original,
            replacement_count=count,
        )
