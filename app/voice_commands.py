"""Deterministic spoken formatting commands for dictation output."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class VoiceCommandResult:
    text: str
    changed: bool = False
    command_count: int = 0


class VoiceCommandProcessor:
    """Apply explicit formatting markers without asking an LLM to guess.

    To avoid corrupting natural phrases, embedded commands use the explicit
    `...符` form (for example `换行符` or `句号符`).  Common short commands such
    as `换行` are accepted only when they are the complete transcription.
    """

    _EMBEDDED_COMMANDS = {
        "新段落符": "\n\n",
        "换行符": "\n",
        "句号符": "。",
        "逗号符": "，",
        "问号符": "？",
        "感叹号符": "！",
        "冒号符": "：",
        "分号符": "；",
        "空格符": " ",
    }
    _STANDALONE_COMMANDS = {
        "换行": "\n",
        "新起一行": "\n",
        "另起一行": "\n",
        "新段落": "\n\n",
        "另起一段": "\n\n",
        "句号": "。",
        "逗号": "，",
        "问号": "？",
        "感叹号": "！",
        "冒号": "：",
        "分号": "；",
    }

    def __init__(self, config: Dict[str, Any] | None = None):
        cfg = dict(config or {})
        self.enabled = bool(cfg.get("enabled", False))
        self.apply_to_normal = bool(cfg.get("apply_to_normal", True))
        self.apply_to_long = bool(cfg.get("apply_to_long", True))
        self.apply_to_submit = bool(cfg.get("apply_to_submit", True))
        self.embedded_markers = bool(cfg.get("embedded_markers", True))
        self.standalone_commands = bool(cfg.get("standalone_commands", True))
        escaped = sorted(
            (re.escape(key) for key in self._EMBEDDED_COMMANDS),
            key=len,
            reverse=True,
        )
        self._embedded_pattern = re.compile("|".join(escaped))

    def _mode_enabled(self, mode: str) -> bool:
        return {
            "normal": self.apply_to_normal,
            "long": self.apply_to_long,
            "submit": self.apply_to_submit,
        }.get(str(mode or "").lower(), False)

    def process(self, text: str, *, mode: str) -> VoiceCommandResult:
        original = str(text or "")
        if not self.enabled or not self._mode_enabled(mode):
            return VoiceCommandResult(original)

        stripped = original.strip().rstrip("。！？!?；;").strip()
        if self.standalone_commands and stripped in self._STANDALONE_COMMANDS:
            return VoiceCommandResult(
                self._STANDALONE_COMMANDS[stripped],
                changed=True,
                command_count=1,
            )

        if not self.embedded_markers:
            return VoiceCommandResult(original)

        count = 0

        def replace(match: re.Match[str]) -> str:
            nonlocal count
            count += 1
            return self._EMBEDDED_COMMANDS[match.group(0)]

        processed = self._embedded_pattern.sub(replace, original)
        return VoiceCommandResult(
            processed,
            changed=processed != original,
            command_count=count,
        )
