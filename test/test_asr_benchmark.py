from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.asr_benchmark import (
    benchmark_asr_routes,
    character_error_stats,
    character_error_rate,
    extract_accuracy_study_sample,
    model_cache_dir,
    normalize_eval_text,
    summarize_accuracy_comparison,
    summarize_accuracy_study,
)
from app.download_models import get_model_cache_path


def test_eval_normalization_and_cer_are_deterministic():
    assert normalize_eval_text(" 你好，VoCoType! ") == "你好vocotype"
    assert character_error_rate("你好世界", "你好世") == 0.25
    assert character_error_stats("你好世界", "你好世") == {
        "reference_chars": 4,
        "edit_distance": 1,
        "cer": 0.25,
    }
    assert character_error_rate("", "anything") is None


def test_model_cache_lookup_never_downloads(tmp_path):
    model_dir = tmp_path / "iic" / "model"
    model_dir.mkdir(parents=True)
    (model_dir / "model_quant.onnx").write_bytes(b"model")

    assert model_cache_dir("iic/model", cache_root=tmp_path) == model_dir
    assert model_cache_dir("iic/missing", cache_root=tmp_path) is None
    assert model_cache_dir("../escape", cache_root=tmp_path) is None
    assert model_cache_dir("/tmp/escape", cache_root=tmp_path) is None


class _FakeServer:
    def __init__(self):
        self.model_names = {"asr": "old"}
        self.initialized = False
        self.cleaned = False

    def _load_asr_model(self):
        assert self.allow_model_download is False
        return True

    def transcribe_audio(self, _path, options=None):
        assert options == {"use_vad": False, "use_punc": False, "log_text": False}
        return {"success": True, "text": "你好世界"}

    def cleanup(self):
        self.cleaned = True


def test_benchmark_is_explicit_bounded_and_does_not_print_text_by_default(tmp_path):
    audio = tmp_path / "speech.wav"
    audio.write_bytes(b"RIFF" + b"0" * 64)
    model_dir = tmp_path / "iic" / "test-model"
    model_dir.mkdir(parents=True)
    (model_dir / "model.onnx").write_bytes(b"model")
    servers: list[_FakeServer] = []

    def factory():
        server = _FakeServer()
        servers.append(server)
        return server

    result = benchmark_asr_routes(
        audio,
        model_ids=["iic/test-model", "iic/test-model", "iic/missing"],
        reference="你好世界",
        repeat=99,
        server_factory=factory,
        cache_root=tmp_path,
    )

    assert result["ok"] is True
    assert result["repeat"] == 3
    assert len(result["routes"]) == 2
    assert result["routes"][0]["cer"] == 0.0
    assert "text" not in result["routes"][0]
    assert result["routes"][1]["ok"] is False
    assert servers[0].cleaned is True
    assert "你好世界" not in json.dumps(result, ensure_ascii=False)


def test_accuracy_summary_never_promotes_a_single_sample_to_production_winner():
    result = summarize_accuracy_comparison(
        [
            {
                "model": "current",
                "ok": True,
                "cer": 0.25,
                "inference_ms": {"avg": 80.0},
            },
            {
                "model": "candidate",
                "ok": True,
                "cer": 0.0,
                "inference_ms": {"avg": 120.0},
            },
        ],
        current_model="current",
        reference_provided=True,
    )

    assert result["status"] == "candidate_only"
    assert result["best_observed_model"] == "candidate"
    assert result["current_cer"] == 0.25
    assert result["observed_cer_improvement"] == 0.25
    assert result["minimum_recommended_samples"] == 3


def test_accuracy_summary_refuses_to_infer_accuracy_without_reference():
    result = summarize_accuracy_comparison(
        [{"model": "fast", "ok": True, "inference_ms": {"avg": 1.0}}],
        current_model="fast",
        reference_provided=False,
    )
    assert result["status"] == "reference_required"
    assert "不能判断" in result["message"]


def test_cache_only_model_lookup_never_falls_through_to_network(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cached = tmp_path / ".cache/modelscope/hub/models/iic/cached-model"
    cached.mkdir(parents=True)
    (cached / "model.onnx").write_bytes(b"model")

    assert (
        get_model_cache_path("iic/cached-model", "v1", allow_download=False)
        == str(cached)
    )
    with pytest.raises(FileNotFoundError, match="本地缓存"):
        get_model_cache_path("iic/missing-model", "v1", allow_download=False)


def _study_sample(current_errors: int, candidate_errors: int):
    return {
        "benchmark": {
            "routes": [
                {
                    "model": "current",
                    "ok": True,
                    "reference_chars": 4,
                    "edit_distance": current_errors,
                    "inference_ms": {"avg": 50.0},
                },
                {
                    "model": "candidate",
                    "ok": True,
                    "reference_chars": 4,
                    "edit_distance": candidate_errors,
                    "inference_ms": {"avg": 80.0},
                },
            ]
        }
    }


def test_accuracy_study_collects_three_samples_before_candidate_evidence():
    first_two = [_study_sample(1, 0), _study_sample(1, 1)]
    collecting = summarize_accuracy_study(first_two, current_model="current")
    assert collecting["status"] == "collecting"
    assert collecting["sample_count"] == 2
    assert collecting["remaining_samples"] == 1
    assert collecting["auto_switch"] is False

    ready = summarize_accuracy_study(
        first_two + [_study_sample(1, 0)],
        current_model="current",
    )
    assert ready["status"] == "ready"
    assert ready["decision"] == "candidate_observed"
    assert ready["best_observed_model"] == "candidate"
    assert ready["current_weighted_cer"] == 0.25
    assert ready["best_observed_weighted_cer"] == 0.083333
    assert ready["observed_cer_improvement"] == 0.166667
    assert ready["auto_switch"] is False
    assert "音频" in ready["privacy"]


def test_accuracy_study_keeps_current_when_it_wins_complete_coverage():
    study = summarize_accuracy_study(
        [
            _study_sample(0, 1),
            _study_sample(0, 2),
            _study_sample(1, 1),
        ],
        current_model="current",
    )
    assert study["status"] == "ready"
    assert study["decision"] == "keep_current_observed"
    assert study["best_observed_model"] == "current"


def test_accuracy_study_sample_drops_text_hash_paths_and_unneeded_metadata():
    sample = extract_accuracy_study_sample(
        {
            "routes": [
                {
                    "model": "iic/test",
                    "ok": True,
                    "reference_chars": 8,
                    "edit_distance": 1,
                    "cer": 0.125,
                    "text_hash": "secret-fingerprint",
                    "cache_dir": "/private/model/path",
                    "text": "不应保留的识别全文",
                    "inference_ms": {"avg": 23.456, "max": 99.0},
                }
            ]
        }
    )
    serialized = json.dumps(sample, ensure_ascii=False)
    assert sample["routes"] == [
        {
            "model": "iic/test",
            "ok": True,
            "reference_chars": 8,
            "edit_distance": 1,
            "inference_ms": {"avg": 23.46},
        }
    ]
    assert "secret-fingerprint" not in serialized
    assert "/private/model/path" not in serialized
    assert "不应保留" not in serialized
