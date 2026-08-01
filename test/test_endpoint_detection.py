from __future__ import annotations

import numpy as np

from app.endpoint_detection import EndpointSettings, VoiceEndpointDetector


def _frame(level: float, milliseconds: int = 20) -> np.ndarray:
    samples = int(16000 * milliseconds / 1000)
    return np.full(samples, int(32768 * level), dtype=np.int16)


def test_endpoint_requires_confirmed_speech_then_sustained_silence():
    settings = EndpointSettings(
        enabled=True,
        start_threshold=0.02,
        stop_threshold=0.01,
        min_speech_ms=100,
        silence_ms=400,
        max_recording_ms=10_000,
    )
    detector = VoiceEndpointDetector(16000, settings)

    for _ in range(4):
        assert detector.feed(_frame(0.04)).speech_started is False
    assert detector.feed(_frame(0.04)).speech_started is True
    for _ in range(19):
        assert detector.feed(_frame(0.0)).should_stop is False
    decision = detector.feed(_frame(0.0))
    assert decision.should_stop is True
    assert decision.reason == "speech_ended"
    assert decision.silence_ms == 400


def test_noise_before_speech_never_triggers_silence_endpoint():
    settings = EndpointSettings(
        enabled=True,
        min_speech_ms=100,
        silence_ms=400,
        max_recording_ms=10_000,
    )
    detector = VoiceEndpointDetector(16000, settings)

    decisions = [detector.feed(_frame(0.0)) for _ in range(100)]
    assert not any(item.should_stop for item in decisions)
    assert not any(item.speech_started for item in decisions)


def test_endpoint_settings_clamp_invalid_user_values():
    settings = EndpointSettings.from_mapping(
        {
            "auto_stop_enabled": True,
            "start_threshold": -1,
            "stop_threshold": 0.9,
            "min_speech_ms": 1,
            "auto_stop_silence_ms": 20,
            "auto_stop_max_recording_ms": 999_999,
        }
    )
    assert settings.enabled is True
    assert settings.start_threshold == 0.001
    assert settings.stop_threshold == settings.start_threshold
    assert settings.min_speech_ms == 100
    assert settings.silence_ms == 400
    assert settings.max_recording_ms == 600_000


def test_max_duration_is_a_safety_endpoint():
    settings = EndpointSettings(enabled=True, max_recording_ms=10_000)
    detector = VoiceEndpointDetector(16000, settings)
    decision = None
    for _ in range(500):
        decision = detector.feed(_frame(0.0))
    assert decision is not None
    assert decision.should_stop is True
    assert decision.reason == "max_duration"
