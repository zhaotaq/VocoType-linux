from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from app.microphone_probe import probe_microphone


class _FakeStream:
    def __init__(self, callback, frame):
        self.callback = callback
        self.frame = frame
        self.stopped = False
        self.closed = False

    def start(self):
        if self.frame is not None:
            self.callback(self.frame, len(self.frame), None, None)

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True


class _FakeSoundDevice:
    def __init__(self, frame, *, default_rate=16000, rejected_rate=None):
        self.frame = frame
        self.default_rate = default_rate
        self.rejected_rate = rejected_rate
        self.default = SimpleNamespace(device=(0, 1))
        self.streams = []

    def query_devices(self, device=None, kind=None):
        return {
            "name": "Test Microphone",
            "max_input_channels": 1,
            "default_samplerate": self.default_rate,
        }

    def query_hostapis(self):
        return []

    def check_input_settings(self, *, samplerate, **_kwargs):
        if samplerate == self.rejected_rate:
            raise RuntimeError("unsupported rate")

    def InputStream(self, *, callback, **_kwargs):
        stream = _FakeStream(callback, self.frame)
        self.streams.append(stream)
        return stream


def test_probe_reports_good_signal_without_returning_audio():
    sd = _FakeSoundDevice(np.full((320, 1), 1600, dtype=np.int16))
    result = probe_microphone(
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is True
    assert result["signal_ok"] is True
    assert result["level"] == "good"
    assert 0 < result["rms"] < 1
    assert "音频" in result["privacy"]
    assert not any(isinstance(value, np.ndarray) for value in result.values())
    assert sd.streams[0].stopped is True
    assert sd.streams[0].closed is True


def test_probe_distinguishes_silence_from_device_failure():
    sd = _FakeSoundDevice(np.zeros((320, 1), dtype=np.int16))
    result = probe_microphone(
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is True
    assert result["signal_ok"] is False
    assert result["level"] == "silent"
    assert "静音" in result["recommendation"]


def test_probe_reports_open_stream_that_never_produces_frames():
    sd = _FakeSoundDevice(None)
    result = probe_microphone(
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is False
    assert result["signal_ok"] is False
    assert "没有收到" in result["reason"]
    assert sd.streams[0].closed is True


def test_probe_falls_back_to_device_default_sample_rate():
    sd = _FakeSoundDevice(
        np.full((960, 1), 1000, dtype=np.int16),
        default_rate=48000,
        rejected_rate=44100,
    )
    result = probe_microphone(
        200,
        device=0,
        sample_rate=44100,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is True
    assert result["sample_rate"] == 48000
    assert any("44100" in warning and "48000" in warning for warning in result["warnings"])


def test_probe_transparently_falls_back_when_saved_microphone_disappears():
    class FallbackSoundDevice(_FakeSoundDevice):
        def query_devices(self, device=None, kind=None):
            if device == "Disconnected Mic":
                raise ValueError("private device details")
            if device is None:
                return [
                    {"name": "Laptop Mic", "max_input_channels": 1, "default_samplerate": 16000}
                ]
            return {
                "name": "Laptop Mic",
                "max_input_channels": 1,
                "default_samplerate": 16000,
            }

    sd = FallbackSoundDevice(np.full((320, 1), 1600, dtype=np.int16))
    result = probe_microphone(
        200,
        device="Disconnected Mic",
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is True
    assert result["fallback_used"] is True
    assert result["device_status"] == "system_default"
    assert any("保存的选择没有改变" in warning for warning in result["warnings"])
    assert "private device details" not in str(result)
