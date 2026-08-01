from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from app import audio_capture
from app.audio_capture import AudioCapture, AudioCaptureError
from app.audio_utils import load_audio_config, resolve_input_device


class _OverflowStatus:
    input_overflow = True

    def __bool__(self):
        return True


def test_realtime_callback_counts_errors_without_logging_or_blocking(caplog):
    capture = AudioCapture(
        sample_rate=16000,
        block_ms=20,
        queue_size=1,
    )
    frame = np.zeros(320, dtype=np.int16).tobytes()

    capture._callback(frame, 320, None, _OverflowStatus())
    capture._callback(frame, 320, None, _OverflowStatus())

    assert capture._callback_status_count == 2
    assert capture._input_overflow_count == 2
    assert capture._queue_dropped_frames == 1
    assert caplog.records == []


def test_audio_config_loads_explicit_device_name(monkeypatch, tmp_path):
    config_dir = tmp_path / ".config/vocotype"
    config_dir.mkdir(parents=True)
    (config_dir / "audio.conf").write_text(
        "[audio]\n"
        "device_name = Working Microphone\n"
        "sample_rate = 48000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))

    assert load_audio_config() == ("Working Microphone", 48000)


def test_missing_configured_microphone_falls_back_without_rewriting_preference():
    class FakeSoundDevice:
        default = SimpleNamespace(device=(2, 9))

        @staticmethod
        def query_devices(device=None, kind=None):
            if device == "Disconnected Bluetooth Mic":
                raise ValueError("device disappeared")
            devices = {
                0: {"name": "HDMI", "max_input_channels": 0},
                2: {
                    "name": "Laptop Microphone",
                    "max_input_channels": 2,
                    "default_samplerate": 48000,
                },
            }
            if device is None:
                return list(devices.values())
            return devices[int(device)]

        @staticmethod
        def query_hostapis():
            return []

    decision = resolve_input_device(
        FakeSoundDevice,
        "Disconnected Bluetooth Mic",
    )

    assert decision.available is True
    assert decision.device == 2
    assert decision.status == "system_default"
    assert decision.fallback_used is True
    assert decision.configured_requested is True
    assert decision.configured_available is False
    assert "保存的选择没有改变" in decision.message


def test_microphone_resolution_reports_unavailable_without_using_output_device():
    class FakeSoundDevice:
        default = SimpleNamespace(device=(0, 0))

        @staticmethod
        def query_devices(device=None, kind=None):
            output = {"name": "HDMI", "max_input_channels": 0}
            return [output] if device is None else output

        @staticmethod
        def query_hostapis():
            return []

    decision = resolve_input_device(FakeSoundDevice, "Missing Mic")

    assert decision.available is False
    assert decision.status == "unavailable"
    assert decision.device is None
    assert "没有检测到" in decision.message


def test_audio_capture_resolves_missing_name_before_opening_stream(monkeypatch):
    class FakeStream:
        def __init__(self, device):
            self.device = device
            self.started = False
            self.closed = False

        def start(self):
            self.started = True

        def stop(self):
            return None

        def close(self):
            self.closed = True

    class FakeSoundDevice:
        default = SimpleNamespace(device=(2, 9))
        streams = []

        @staticmethod
        def query_devices(device=None, kind=None):
            if device == "Gone Microphone":
                raise ValueError("missing")
            devices = {
                0: {"name": "HDMI", "max_input_channels": 0},
                2: {"name": "Laptop Mic", "max_input_channels": 1},
            }
            if device is None:
                return list(devices.values())
            return devices[int(device)]

        @staticmethod
        def query_hostapis():
            return []

        @classmethod
        def RawInputStream(cls, *, device, **_kwargs):
            stream = FakeStream(device)
            cls.streams.append(stream)
            return stream

    monkeypatch.setattr(audio_capture, "sd", FakeSoundDevice)
    capture = AudioCapture(16000, 20, device="Gone Microphone")

    capture.start()
    try:
        assert capture.device_decision is not None
        assert capture.device_decision.fallback_used is True
        assert capture.device_decision.device == 2
        assert FakeSoundDevice.streams[0].device == 2
        assert FakeSoundDevice.streams[0].started is True
    finally:
        capture.stop()


def test_audio_capture_fails_clearly_when_only_output_devices_exist(monkeypatch):
    class FakeSoundDevice:
        default = SimpleNamespace(device=(0, 0))

        @staticmethod
        def query_devices(device=None, kind=None):
            output = {"name": "HDMI", "max_input_channels": 0}
            return [output] if device is None else output

        @staticmethod
        def query_hostapis():
            return []

        @staticmethod
        def RawInputStream(**_kwargs):
            raise AssertionError("output-only device must never be opened")

    monkeypatch.setattr(audio_capture, "sd", FakeSoundDevice)
    capture = AudioCapture(16000, 20, device="Missing Mic")

    with pytest.raises(AudioCaptureError, match="没有检测到"):
        capture.start()
