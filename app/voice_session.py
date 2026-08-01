"""Small state machine shared by voice modes and status surfaces.

The IBus engine still keeps a few compatibility flags for its existing audio
paths, but all new session identity and phase transitions go through this
object.  A new recording supersedes the previous one; callers can therefore
discard delayed ASR/SLM work without guessing which mode it belonged to.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional


VOICE_MODES = frozenset({"normal", "long", "submit", "edit", "ask", "translate"})
VOICE_PHASES = frozenset({"idle", "recording", "processing", "success", "error"})


@dataclass(frozen=True)
class VoiceSessionState:
    session_id: int
    mode: str
    phase: str
    focus_generation: int
    sequence: int = 0


class VoiceSessionController:
    """Own session identity and monotonic phase sequence for one engine."""

    def __init__(self) -> None:
        self._next_session_id = 0
        self._state: Optional[VoiceSessionState] = None

    @property
    def state(self) -> Optional[VoiceSessionState]:
        return self._state

    def start(self, mode: str, focus_generation: int) -> VoiceSessionState:
        normalized_mode = str(mode or "normal").strip().lower()
        if normalized_mode not in VOICE_MODES:
            normalized_mode = "normal"
        self._next_session_id += 1
        self._state = VoiceSessionState(
            session_id=self._next_session_id,
            mode=normalized_mode,
            phase="recording",
            focus_generation=int(focus_generation),
            sequence=0,
        )
        return self._state

    def transition(self, session_id: int, phase: str) -> Optional[VoiceSessionState]:
        current = self._state
        if current is None or current.session_id != int(session_id):
            return None
        normalized_phase = str(phase or "processing").strip().lower()
        if normalized_phase not in VOICE_PHASES:
            normalized_phase = "processing"
        self._state = replace(
            current,
            phase=normalized_phase,
            sequence=current.sequence + 1,
        )
        return self._state

    def is_current(self, session_id: int) -> bool:
        return bool(
            self._state
            and self._state.session_id == int(session_id)
            and self._state.phase != "idle"
        )

    @staticmethod
    def phase_for_summary(summary: str) -> str:
        text = str(summary or "")
        if any(word in text for word in ("失败", "错误", "未完成", "没有检测", "太短")):
            return "error"
        if any(word in text for word in ("完成", "成功", "已输入", "已发送")):
            return "success"
        if any(word in text for word in ("识别", "润色", "处理", "翻译", "编辑", "发送")):
            return "processing"
        return "recording"


__all__ = [
    "VOICE_MODES",
    "VOICE_PHASES",
    "VoiceSessionController",
    "VoiceSessionState",
]
