"""Lightweight local endpoint detection for toggle-style dictation.

The detector only consumes numeric audio levels in memory.  It does not keep
audio frames and it never writes spoken content to disk.  It is intentionally
independent from FunASR's offline VAD: its only job is deciding when a user has
finished speaking so the existing transcription pipeline can start sooner.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping

import numpy as np


@dataclass(frozen=True)
class EndpointSettings:
    enabled: bool = False
    start_threshold: float = 0.02
    stop_threshold: float = 0.01
    min_speech_ms: int = 300
    silence_ms: int = 900
    max_recording_ms: int = 120_000

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "EndpointSettings":
        config = value if isinstance(value, Mapping) else {}

        def number(name: str, default: float, low: float, high: float) -> float:
            try:
                parsed = float(config.get(name, default))
            except (TypeError, ValueError):
                parsed = default
            if not math.isfinite(parsed):
                parsed = default
            return max(low, min(high, parsed))

        def integer(name: str, default: int, low: int, high: int) -> int:
            try:
                parsed = int(config.get(name, default))
            except (TypeError, ValueError):
                parsed = default
            return max(low, min(high, parsed))

        start_threshold = number("start_threshold", 0.02, 0.001, 0.5)
        stop_threshold = number("stop_threshold", 0.01, 0.0005, 0.5)
        # Hysteresis is essential: an invalid user configuration must not make
        # quiet speech flap between the speaking and silent states.
        stop_threshold = min(stop_threshold, start_threshold)
        raw_enabled = config.get("auto_stop_enabled", False)
        enabled = (
            raw_enabled
            if isinstance(raw_enabled, bool)
            else str(raw_enabled).strip().lower() in {"1", "true", "yes", "on"}
        )
        return cls(
            enabled=enabled,
            start_threshold=start_threshold,
            stop_threshold=stop_threshold,
            min_speech_ms=integer("min_speech_ms", 300, 100, 3000),
            silence_ms=integer("auto_stop_silence_ms", 900, 400, 5000),
            max_recording_ms=integer(
                "auto_stop_max_recording_ms", 120_000, 10_000, 600_000
            ),
        )


@dataclass(frozen=True)
class EndpointDecision:
    should_stop: bool
    reason: str = ""
    speech_started: bool = False
    level: float = 0.0
    elapsed_ms: float = 0.0
    silence_ms: float = 0.0


class VoiceEndpointDetector:
    """Detect speech followed by sustained silence using RMS hysteresis."""

    def __init__(self, sample_rate: int, settings: EndpointSettings):
        self.sample_rate = max(1, int(sample_rate))
        self.settings = settings
        self.elapsed_ms = 0.0
        self.candidate_speech_ms = 0.0
        self.silence_ms = 0.0
        self.speech_started = False
        self.finished = False

    @staticmethod
    def normalized_rms(frame: np.ndarray) -> float:
        values = np.asarray(frame, dtype=np.float64).reshape(-1)
        if values.size == 0:
            return 0.0
        rms = float(np.sqrt(np.mean(values * values)))
        return max(0.0, min(1.0, rms / 32768.0))

    def feed(self, frame: np.ndarray) -> EndpointDecision:
        values = np.asarray(frame).reshape(-1)
        frame_ms = (values.size / self.sample_rate) * 1000.0
        self.elapsed_ms += frame_ms
        level = self.normalized_rms(values)

        if self.finished:
            return self._decision(True, "already_finished", level)

        if not self.speech_started:
            if level >= self.settings.start_threshold:
                self.candidate_speech_ms += frame_ms
                if self.candidate_speech_ms >= self.settings.min_speech_ms:
                    self.speech_started = True
                    self.silence_ms = 0.0
            else:
                self.candidate_speech_ms = 0.0
        elif level <= self.settings.stop_threshold:
            self.silence_ms += frame_ms
            if self.silence_ms >= self.settings.silence_ms:
                self.finished = True
                return self._decision(True, "speech_ended", level)
        else:
            # Be conservative in the hysteresis band: any level above the
            # stop threshold cancels the silence countdown.
            self.silence_ms = 0.0

        if self.elapsed_ms >= self.settings.max_recording_ms:
            self.finished = True
            return self._decision(True, "max_duration", level)
        return self._decision(False, "", level)

    def _decision(self, should_stop: bool, reason: str, level: float) -> EndpointDecision:
        return EndpointDecision(
            should_stop=should_stop,
            reason=reason,
            speech_started=self.speech_started,
            level=round(level, 6),
            elapsed_ms=round(self.elapsed_ms, 2),
            silence_ms=round(self.silence_ms, 2),
        )


__all__ = ["EndpointDecision", "EndpointSettings", "VoiceEndpointDetector"]
