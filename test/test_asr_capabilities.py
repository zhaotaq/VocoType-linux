from __future__ import annotations

import json

from app import asr_capabilities


def test_sensevoice_reports_hotword_as_configured_but_ineffective(monkeypatch):
    monkeypatch.setitem(
        asr_capabilities.MODELS,
        "asr",
        {"name": "iic/SenseVoiceSmall", "type": "asr"},
    )
    result = asr_capabilities.collect_asr_capabilities(
        {"asr": {"hotword": "PrivateName\nVoCoType", "use_punc": True}}
    )

    assert result["family"] == "SenseVoice"
    assert result["backend"] == "sensevoice_onnx"
    assert result["configured_hotword_count"] == 2
    assert result["hotword_supported"] is False
    assert result["hotword_effective"] is False
    assert result["warnings"]
    assert "PrivateName" not in json.dumps(result, ensure_ascii=False)


def test_contextual_paraformer_is_not_claimed_until_runtime_is_connected(monkeypatch):
    monkeypatch.setitem(
        asr_capabilities.MODELS,
        "asr",
        {
            "name": "damo/speech_paraformer-large-contextual_asr_nat-zh-cn-16k-common-vocab8404-onnx",
            "type": "asr",
        },
    )
    result = asr_capabilities.collect_asr_capabilities({"asr": {"hotword": "术语"}})

    assert result["family"] == "Paraformer"
    assert result["backend"] == "paraformer_onnx"
    assert result["hotword_supported"] is False
    assert "未连接" in result["hotword_reason"]
