from __future__ import annotations

import json
from pathlib import Path
import stat
from types import SimpleNamespace

import numpy as np

from app.asr_sample import capture_and_benchmark_asr, capture_microphone_sample
from app.funasr_config import MODELS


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
    def __init__(self, frame):
        self.frame = frame
        self.default = SimpleNamespace(device=(0, 1))
        self.streams = []

    def query_devices(self, device=None, kind=None):
        return {
            "name": "Accuracy Test Microphone",
            "max_input_channels": 1,
            "default_samplerate": 16000,
        }

    def query_hostapis(self):
        return []

    def check_input_settings(self, **_kwargs):
        return None

    def InputStream(self, *, callback, **_kwargs):
        stream = _FakeStream(callback, self.frame)
        self.streams.append(stream)
        return stream


def test_explicit_sample_is_private_and_never_overwrites(tmp_path):
    target = tmp_path / "sample.wav"
    sd = _FakeSoundDevice(np.full((320, 1), 1800, dtype=np.int16))
    result = capture_microphone_sample(
        target,
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is True
    assert target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert sd.streams[0].stopped is True
    assert sd.streams[0].closed is True

    original = target.read_bytes()
    refused = capture_microphone_sample(
        target,
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
    )
    assert refused["ok"] is False
    assert "拒绝覆盖" in refused["reason"]
    assert target.read_bytes() == original


def test_silent_sample_is_rejected_without_writing_audio(tmp_path):
    target = tmp_path / "silent.wav"
    sd = _FakeSoundDevice(np.zeros((320, 1), dtype=np.int16))
    result = capture_microphone_sample(
        target,
        200,
        device=0,
        sample_rate=16000,
        sounddevice_module=sd,
        first_frame_timeout_ms=50,
    )

    assert result["ok"] is False
    assert "静音" in result["reason"]
    assert not target.exists()
    assert "path" not in result


class _FakeServer:
    seen_audio_paths: list[Path] = []

    def __init__(self):
        self.model_names = {"asr": ""}
        self.initialized = False

    def _load_asr_model(self):
        return True

    def transcribe_audio(self, path, options=None):
        audio_path = Path(path)
        assert audio_path.is_file()
        self.seen_audio_paths.append(audio_path)
        if self.model_names["asr"] == str(MODELS["asr"]["name"]):
            text = "你好世"
        else:
            text = "你好世界"
        return {"success": True, "text": text}

    def cleanup(self):
        return None


def test_live_accuracy_workflow_deletes_sample_and_only_reports_candidate(tmp_path):
    current_model = str(MODELS["asr"]["name"])
    candidate_model = "iic/candidate-model"
    cache_root = tmp_path / "models"
    for model_id in (current_model, candidate_model):
        model_dir = cache_root / model_id
        model_dir.mkdir(parents=True)
        (model_dir / "model.onnx").write_bytes(b"model")
    temporary_root = tmp_path / "private-temp"
    sd = _FakeSoundDevice(np.full((320, 1), 1800, dtype=np.int16))
    _FakeServer.seen_audio_paths = []

    result = capture_and_benchmark_asr(
        duration_ms=200,
        reference="你好世界",
        model_ids=[current_model, candidate_model],
        include_cached=False,
        sounddevice_module=sd,
        server_factory=_FakeServer,
        cache_root=cache_root,
        temporary_root=temporary_root,
    )

    assert result["ok"] is True
    comparison = result["benchmark"]["comparison"]
    assert comparison["status"] == "candidate_only"
    assert comparison["best_observed_model"] == candidate_model
    assert comparison["minimum_recommended_samples"] == 3
    assert _FakeServer.seen_audio_paths
    assert all(not path.exists() for path in _FakeServer.seen_audio_paths)
    assert list(temporary_root.iterdir()) == []
    assert "path" not in result["capture"]
    assert "你好世界" not in json.dumps(result, ensure_ascii=False)
