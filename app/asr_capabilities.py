"""Describe the effective capabilities of VoCoType's configured ASR path."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .funasr_config import MODELS


def _hotword_count(value: Any) -> int:
    if isinstance(value, (list, tuple)):
        return sum(bool(str(item or "").strip()) for item in value[:500])
    text = str(value or "").strip()
    if not text:
        return 0
    return len([item for item in re.split(r"[\n,，;；]+", text) if item.strip()][:500])


def collect_asr_capabilities(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return capability facts without loading a model or exposing hotword text."""
    effective = config if isinstance(config, Mapping) else {}
    asr = effective.get("asr", {})
    if not isinstance(asr, Mapping):
        asr = {}
    model = str(MODELS.get("asr", {}).get("name", "") or "").strip()
    normalized = model.lower()
    configured_hotwords = _hotword_count(asr.get("hotword", ""))

    if "sensevoice" in normalized:
        family = "SenseVoice"
        backend = "sensevoice_onnx"
        languages = ["zh", "yue", "en", "ja", "ko"]
        reason = "当前 SenseVoice ONNX 调用接口不接收热词参数"
    elif "paraformer" in normalized and "onnx" in normalized:
        family = "Paraformer"
        backend = "paraformer_onnx"
        languages = ["zh", "en"]
        reason = "当前内嵌 Paraformer ONNX 包装器未连接 contextual hotword 输入"
    elif "paraformer" in normalized:
        family = "Paraformer"
        backend = "unsupported_model_path"
        languages = ["zh", "en"]
        reason = "当前 VoCoType 加载器只启用 ONNX，本配置不会进入 AutoModel hotword 路径"
    else:
        family = "unknown"
        backend = "unknown"
        languages = []
        reason = "无法证明当前模型与运行时支持热词"

    hotword_supported = False
    warnings: list[str] = []
    if configured_hotwords and not hotword_supported:
        warnings.append(
            "检测到已配置热词，但当前运行路径不会应用它们；请使用个人纠错表，或等待 contextual Paraformer 通过基准验收"
        )
    return {
        "model": model,
        "family": family,
        "backend": backend,
        "languages": languages,
        "punctuation_enabled": bool(asr.get("use_punc", True)),
        "offline_vad_enabled": bool(asr.get("use_vad", False)),
        "preload_enabled": bool(asr.get("preload", True)),
        "configured_hotword_count": configured_hotwords,
        "hotword_supported": hotword_supported,
        "hotword_effective": hotword_supported and configured_hotwords > 0,
        "hotword_reason": reason,
        "recommended_hotword_path": "contextual Paraformer / FunASR AutoModel（需先通过准确率、内存和延迟基准）",
        "warnings": warnings,
    }


__all__ = ["collect_asr_capabilities"]
