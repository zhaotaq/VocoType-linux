"""Explicit, one-shot ASR route benchmark helpers.

The benchmark is never part of the input hot path.  It loads only models the
user explicitly requests, runs them sequentially, releases each model, and
returns no audio.  Recognized text is kept in memory only; output contains a
short hash/length unless the caller explicitly asks to display text.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import math
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any, Callable, Iterable, Mapping
import unicodedata

from .funasr_config import MODELS


MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_REPEAT = 3
DEFAULT_PARAFORMER_MODEL = (
    "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-onnx"
)


def normalize_eval_text(text: str) -> str:
    """Normalize reference/hypothesis text for a privacy-local CER check."""
    value = str(text or "").strip().lower()
    result: list[str] = []
    for char in value:
        category = unicodedata.category(char)
        if char.isspace() or category.startswith("P") or category.startswith("S"):
            continue
        result.append(char)
    return "".join(result)


def character_error_stats(
    reference: str,
    hypothesis: str,
) -> dict[str, int | float] | None:
    """Return numeric edit evidence without retaining either text."""
    expected = normalize_eval_text(reference)
    actual = normalize_eval_text(hypothesis)
    if not expected:
        return None
    previous = list(range(len(actual) + 1))
    for row, left in enumerate(expected, 1):
        current = [row]
        for column, right in enumerate(actual, 1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left != right),
                )
            )
        previous = current
    distance = int(previous[-1])
    return {
        "reference_chars": len(expected),
        "edit_distance": distance,
        "cer": round(distance / len(expected), 6),
    }


def character_error_rate(reference: str, hypothesis: str) -> float | None:
    """Return normalized Levenshtein CER, or None for an empty reference."""
    stats = character_error_stats(reference, hypothesis)
    return None if stats is None else float(stats["cer"])


def model_cache_dir(
    model_id: str,
    *,
    cache_root: str | os.PathLike[str] = "~/.cache/modelscope/hub/models",
) -> Path | None:
    """Find an existing ModelScope model directory without downloading."""
    root = Path(os.path.expanduser(str(cache_root))).resolve()
    normalized = str(model_id or "").strip().strip("/")
    if (
        not normalized
        or Path(normalized).is_absolute()
        or ".." in Path(normalized).parts
        or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", normalized)
    ):
        return None
    candidates = [root / normalized]
    if normalized.lower().endswith("sensevoicesmall"):
        candidates.insert(0, root / f"{normalized}-onnx")
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if any((candidate / filename).is_file() for filename in ("model.onnx", "model_quant.onnx")):
            return candidate
    return None


def available_cached_models(
    *,
    cache_root: str | os.PathLike[str] = "~/.cache/modelscope/hub/models",
) -> list[dict[str, str]]:
    """List only known, local, non-downloading benchmark candidates."""
    ids = [
        str(MODELS.get("asr", {}).get("name", "") or "").strip(),
        DEFAULT_PARAFORMER_MODEL,
    ]
    values: list[dict[str, str]] = []
    seen: set[str] = set()
    for model_id in ids:
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        path = model_cache_dir(model_id, cache_root=cache_root)
        if path is not None:
            values.append({"model": model_id, "cache_dir": str(path)})
    return values


def _extract_text(result: Any) -> str:
    if isinstance(result, Mapping):
        value = result.get("text", result.get("raw_text", ""))
        return str(value or "").strip()
    if isinstance(result, (list, tuple)) and result:
        first = result[0]
        if isinstance(first, Mapping):
            if "text" in first:
                return str(first.get("text") or "").strip()
            if "preds" in first:
                preds = first["preds"]
                if isinstance(preds, tuple) and preds:
                    return str(preds[0] or "").strip()
                return str(preds or "").strip()
        return str(first or "").strip()
    return str(result or "").strip()


def _text_fingerprint(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]


def summarize_accuracy_comparison(
    routes: Iterable[Mapping[str, Any]],
    *,
    current_model: str | None = None,
    reference_provided: bool,
) -> dict[str, Any]:
    """Summarize one-sample evidence without claiming a production winner."""
    successful = [dict(route) for route in routes if bool(route.get("ok"))]
    if not successful:
        return {
            "status": "no_successful_route",
            "message": "没有可用于比较的成功识别结果",
        }
    if not reference_provided:
        return {
            "status": "reference_required",
            "successful_models": [str(route.get("model", "")) for route in successful],
            "message": "没有参考原文，只能比较速度，不能判断识别准确率",
        }

    measured = [
        route
        for route in successful
        if isinstance(route.get("cer"), (int, float))
        and not isinstance(route.get("cer"), bool)
    ]
    if not measured:
        return {
            "status": "reference_unusable",
            "message": "参考原文为空或无法计算 CER",
        }

    def _sort_key(route: Mapping[str, Any]) -> tuple[float, float, str]:
        timing = route.get("inference_ms")
        average = (
            float(timing.get("avg", math.inf))
            if isinstance(timing, Mapping)
            else math.inf
        )
        return (
            float(route.get("cer", math.inf)),
            average,
            str(route.get("model", "")),
        )

    ranked = sorted(measured, key=_sort_key)
    best = ranked[0]
    normalized_current = str(
        current_model
        or MODELS.get("asr", {}).get("name", "")
        or ""
    ).strip()
    current = next(
        (route for route in measured if str(route.get("model", "")) == normalized_current),
        None,
    )
    comparison: dict[str, Any] = {
        "status": "candidate_only",
        "best_observed_model": str(best.get("model", "")),
        "best_observed_cer": round(float(best["cer"]), 6),
        "current_model": normalized_current,
        "ranking": [
            {
                "model": str(route.get("model", "")),
                "cer": round(float(route["cer"]), 6),
            }
            for route in ranked
        ],
        "minimum_recommended_samples": 3,
        "message": "这是单条样本候选结果；至少用 3 条代表性语音复测后再考虑切换模型",
    }
    if current is not None:
        comparison["current_cer"] = round(float(current["cer"]), 6)
        comparison["observed_cer_improvement"] = round(
            max(0.0, float(current["cer"]) - float(best["cer"])),
            6,
        )
    return comparison


def summarize_accuracy_study(
    samples: Iterable[Mapping[str, Any]],
    *,
    current_model: str | None = None,
    minimum_samples: int = 3,
) -> dict[str, Any]:
    """Aggregate private numeric evidence across several explicit samples."""
    required = max(3, min(20, int(minimum_samples)))
    normalized_current = str(
        current_model
        or MODELS.get("asr", {}).get("name", "")
        or ""
    ).strip()
    aggregates: dict[str, dict[str, Any]] = {}
    usable_samples = 0

    for raw_sample in samples:
        if not isinstance(raw_sample, Mapping):
            continue
        nested = raw_sample.get("benchmark")
        benchmark = nested if isinstance(nested, Mapping) else raw_sample
        routes = benchmark.get("routes")
        if not isinstance(routes, list):
            continue
        sample_models: set[str] = set()
        for route in routes:
            if not isinstance(route, Mapping) or not bool(route.get("ok")):
                continue
            model = str(route.get("model", "") or "").strip()
            reference_chars = route.get("reference_chars")
            edit_distance = route.get("edit_distance")
            if (
                not model
                or not isinstance(reference_chars, int)
                or isinstance(reference_chars, bool)
                or reference_chars <= 0
                or not isinstance(edit_distance, int)
                or isinstance(edit_distance, bool)
                or edit_distance < 0
                or model in sample_models
            ):
                continue
            sample_models.add(model)
            values = aggregates.setdefault(
                model,
                {
                    "sample_count": 0,
                    "reference_chars": 0,
                    "edit_distance": 0,
                    "inference_ms": [],
                },
            )
            values["sample_count"] += 1
            values["reference_chars"] += reference_chars
            values["edit_distance"] += edit_distance
            timing = route.get("inference_ms")
            if isinstance(timing, Mapping) and isinstance(
                timing.get("avg"), (int, float)
            ):
                values["inference_ms"].append(float(timing["avg"]))
        if sample_models:
            usable_samples += 1

    model_rows: list[dict[str, Any]] = []
    for model, values in aggregates.items():
        chars = int(values["reference_chars"])
        timings = list(values["inference_ms"])
        model_rows.append(
            {
                "model": model,
                "sample_count": int(values["sample_count"]),
                "reference_chars": chars,
                "edit_distance": int(values["edit_distance"]),
                "weighted_cer": round(int(values["edit_distance"]) / chars, 6),
                "average_inference_ms": (
                    round(statistics.mean(timings), 2) if timings else None
                ),
            }
        )
    model_rows.sort(key=lambda row: (row["weighted_cer"], row["model"]))
    base: dict[str, Any] = {
        "sample_count": usable_samples,
        "minimum_samples": required,
        "remaining_samples": max(0, required - usable_samples),
        "current_model": normalized_current,
        "models": model_rows,
        "privacy": "仅汇总错误数、参考字符数和耗时；不含音频、原文或识别全文",
        "auto_switch": False,
    }
    if usable_samples < required:
        base.update(
            {
                "status": "collecting",
                "message": f"还需要 {required - usable_samples} 条代表性语音才能形成候选结论",
            }
        )
        return base

    comparable = [
        row for row in model_rows if row["sample_count"] == usable_samples
    ]
    if not comparable:
        base.update(
            {
                "status": "incomplete_coverage",
                "message": "没有模型完整覆盖全部样本，暂不形成候选结论",
            }
        )
        return base
    best = comparable[0]
    current = next(
        (row for row in comparable if row["model"] == normalized_current),
        None,
    )
    base.update(
        {
            "status": "ready",
            "best_observed_model": best["model"],
            "best_observed_weighted_cer": best["weighted_cer"],
        }
    )
    if current is None:
        base.update(
            {
                "decision": "current_model_unmeasured",
                "message": "当前生产模型未完整覆盖这些样本，不能建议切换",
            }
        )
    elif best["model"] == normalized_current:
        base.update(
            {
                "decision": "keep_current_observed",
                "current_weighted_cer": current["weighted_cer"],
                "message": "当前模型在本轮样本中最好；保持当前配置",
            }
        )
    else:
        improvement = round(
            float(current["weighted_cer"]) - float(best["weighted_cer"]),
            6,
        )
        base.update(
            {
                "decision": "candidate_observed",
                "current_weighted_cer": current["weighted_cer"],
                "observed_cer_improvement": max(0.0, improvement),
                "message": "候选模型在本轮样本中更好；先报告证据，由用户决定是否做受控试用",
            }
        )
    return base


def extract_accuracy_study_sample(
    benchmark: Mapping[str, Any],
) -> dict[str, Any]:
    """Strip a benchmark down to the numeric fields needed by a study."""
    nested = benchmark.get("benchmark") if isinstance(benchmark, Mapping) else None
    source = nested if isinstance(nested, Mapping) else benchmark
    routes = source.get("routes") if isinstance(source, Mapping) else None
    sanitized: list[dict[str, Any]] = []
    if isinstance(routes, list):
        for route in routes:
            if not isinstance(route, Mapping) or not bool(route.get("ok")):
                continue
            model = str(route.get("model", "") or "").strip()
            reference_chars = route.get("reference_chars")
            edit_distance = route.get("edit_distance")
            if (
                not model
                or not isinstance(reference_chars, int)
                or isinstance(reference_chars, bool)
                or reference_chars <= 0
                or not isinstance(edit_distance, int)
                or isinstance(edit_distance, bool)
                or edit_distance < 0
            ):
                continue
            item: dict[str, Any] = {
                "model": model,
                "ok": True,
                "reference_chars": reference_chars,
                "edit_distance": edit_distance,
            }
            timing = route.get("inference_ms")
            if isinstance(timing, Mapping) and isinstance(
                timing.get("avg"), (int, float)
            ):
                item["inference_ms"] = {"avg": round(float(timing["avg"]), 2)}
            sanitized.append(item)
    return {
        "routes": sanitized,
        "privacy": "只保留模型名、错误数、参考字符数和平均耗时",
    }


@contextmanager
def _server_factory_context():
    # Lazy import keeps diagnostics/status commands independent of FunASR's
    # heavyweight runtime until the user explicitly starts a benchmark.
    from .funasr_server import FunASRServer

    yield FunASRServer


def benchmark_asr_routes(
    audio_path: str | os.PathLike[str],
    *,
    model_ids: Iterable[str] | None = None,
    reference: str | None = None,
    repeat: int = 1,
    show_text: bool = False,
    server_factory: Callable[[], Any] | None = None,
    cache_root: str | os.PathLike[str] = "~/.cache/modelscope/hub/models",
) -> dict[str, Any]:
    """Run explicitly selected model routes sequentially on one audio file."""
    path = Path(audio_path).expanduser().resolve()
    if not path.is_file():
        return {"ok": False, "reason": f"音频文件不存在：{path}"}
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "reason": f"无法读取音频文件：{exc}"}
    if size <= 0 or size > MAX_AUDIO_BYTES:
        return {
            "ok": False,
            "reason": f"音频文件大小必须在 1 字节到 {MAX_AUDIO_BYTES // (1024 * 1024)}MB 之间",
        }

    ids = [str(value or "").strip() for value in (model_ids or []) if str(value or "").strip()]
    if not ids:
        ids = [str(MODELS.get("asr", {}).get("name", "") or "").strip()]
    ids = list(dict.fromkeys(ids))[:3]
    repeat = max(1, min(int(repeat), MAX_REPEAT))
    if reference is not None and not isinstance(reference, str):
        return {"ok": False, "reason": "reference 必须是字符串"}

    runner = server_factory
    if runner is None:
        with _server_factory_context() as factory:
            return benchmark_asr_routes(
                path,
                model_ids=ids,
                reference=reference,
                repeat=repeat,
                show_text=show_text,
                server_factory=factory,
                cache_root=cache_root,
            )

    routes: list[dict[str, Any]] = []
    for model_id in ids:
        cached = model_cache_dir(model_id, cache_root=cache_root)
        if cached is None:
            routes.append(
                {
                    "model": model_id,
                    "ok": False,
                    "reason": "本地缓存中没有模型文件；基准不会自动下载模型",
                }
            )
            continue

        server = runner()
        started_load = time.perf_counter()
        try:
            # The benchmark is deliberately cache-only even though the normal
            # production loader may download a missing model on first use.
            server.allow_model_download = False
            server.model_names["asr"] = model_id
            loaded = bool(server._load_asr_model())
            load_ms = (time.perf_counter() - started_load) * 1000.0
            if not loaded:
                routes.append(
                    {
                        "model": model_id,
                        "cache_dir": str(cached),
                        "ok": False,
                        "load_ms": round(load_ms, 2),
                        "reason": "ASR 模型加载失败，详见当前进程日志",
                    }
                )
                continue
            server.initialized = True
            timings: list[float] = []
            texts: list[str] = []
            errors: list[str] = []
            for _ in range(repeat):
                started = time.perf_counter()
                result = server.transcribe_audio(
                    str(path),
                    options={
                        "use_vad": False,
                        "use_punc": False,
                        "log_text": False,
                    },
                )
                timings.append((time.perf_counter() - started) * 1000.0)
                if isinstance(result, Mapping) and not result.get("success", False):
                    errors.append(str(result.get("error", "识别失败"))[:200])
                else:
                    texts.append(_extract_text(result))
            if not texts:
                routes.append(
                    {
                        "model": model_id,
                        "cache_dir": str(cached),
                        "ok": False,
                        "load_ms": round(load_ms, 2),
                        "inference_ms": _timing_summary(timings),
                        "errors": errors,
                    }
                )
                continue
            selected_text = texts[-1]
            route: dict[str, Any] = {
                "model": model_id,
                "cache_dir": str(cached),
                "ok": True,
                "load_ms": round(load_ms, 2),
                "inference_ms": _timing_summary(timings),
                "text_length": len(selected_text),
                "text_hash": _text_fingerprint(selected_text),
                "privacy": "默认不输出识别全文；文本只在当前进程内用于可选 CER 计算",
            }
            if reference is not None:
                stats = character_error_stats(reference, selected_text)
                if stats is not None:
                    route.update(stats)
            if show_text:
                route["text"] = selected_text
            routes.append(route)
        except Exception as exc:  # noqa: BLE001
            routes.append(
                {
                    "model": model_id,
                    "cache_dir": str(cached),
                    "ok": False,
                    "reason": str(exc)[:300],
                }
            )
        finally:
            try:
                server.cleanup()
            except Exception:
                pass

    successful = [route for route in routes if route.get("ok")]
    current_model = str(MODELS.get("asr", {}).get("name", "") or "").strip()
    return {
        "ok": bool(successful),
        "audio": {
            "name": path.name,
            "bytes": size,
        },
        "reference_provided": reference is not None,
        "repeat": repeat,
        "routes": routes,
        "comparison": summarize_accuracy_comparison(
            routes,
            current_model=current_model,
            reference_provided=reference is not None,
        ),
        "privacy": "未保存音频或基准结果；默认仅输出长度、哈希和数字耗时",
    }


def _timing_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "avg": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(values)
    percentile = lambda ratio: ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * ratio) - 1))]
    return {
        "count": len(values),
        "avg": round(statistics.mean(values), 2),
        "p50": round(percentile(0.5), 2),
        "p95": round(percentile(0.95), 2),
        "max": round(max(values), 2),
    }


__all__ = [
    "DEFAULT_PARAFORMER_MODEL",
    "MAX_AUDIO_BYTES",
    "available_cached_models",
    "benchmark_asr_routes",
    "character_error_stats",
    "character_error_rate",
    "extract_accuracy_study_sample",
    "model_cache_dir",
    "normalize_eval_text",
    "summarize_accuracy_comparison",
    "summarize_accuracy_study",
]
