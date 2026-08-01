"""Explicit, single-use microphone sample for local ASR accuracy checks.

This module is never imported by the input hot path. The combined workflow
records only after a direct user action, uses a private temporary WAV, runs
cached models sequentially, and deletes the sample before returning.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

import numpy as np

from .asr_benchmark import available_cached_models, benchmark_asr_routes
from .audio_utils import (
    DEFAULT_NATIVE_SAMPLE_RATE,
    load_audio_config,
    resolve_input_device,
)
from .wave_writer import write_wav


MIN_CAPTURE_MS = 200
MAX_CAPTURE_MS = 15_000
MAX_REFERENCE_CHARS = 20_000
_UNSET = object()


def _device_info(sd: Any, device: int | str | None) -> dict[str, Any]:
    info = sd.query_devices(device if device is not None else None, kind="input")
    if not isinstance(info, dict):
        raise RuntimeError("音频后端没有返回有效的输入设备信息")
    if int(info.get("max_input_channels", 0) or 0) <= 0:
        raise RuntimeError("所选设备没有可用的输入通道")
    return info


def capture_microphone_sample(
    output_path: str | os.PathLike[str],
    duration_ms: int = 5_000,
    *,
    device: int | str | None | object = _UNSET,
    sample_rate: int | None = None,
    sounddevice_module: Any | None = None,
    first_frame_timeout_ms: int = 800,
) -> dict[str, Any]:
    """Record one explicitly requested private WAV for a caller-owned workflow."""
    target = Path(output_path).expanduser().resolve()
    if target.exists():
        return {"ok": False, "reason": "目标样本文件已存在，拒绝覆盖"}
    duration_ms = max(MIN_CAPTURE_MS, min(MAX_CAPTURE_MS, int(duration_ms)))
    first_frame_timeout_ms = max(50, min(1500, int(first_frame_timeout_ms)))
    try:
        if sounddevice_module is None:
            import sounddevice as sd
        else:
            sd = sounddevice_module
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"sounddevice unavailable: {exc}"}

    warnings: list[str] = []
    if device is _UNSET or sample_rate is None:
        configured_device, configured_rate = load_audio_config()
        if device is _UNSET:
            device = configured_device
        if sample_rate is None:
            sample_rate = configured_rate
    selected_device = device if device is not _UNSET else None

    try:
        decision = resolve_input_device(sd, selected_device)
        if not decision.available:
            raise RuntimeError(decision.message)
        selected_device = decision.device
        info = _device_info(sd, selected_device)
        if decision.fallback_used:
            warnings.append(decision.message)

        requested_rate = int(sample_rate or DEFAULT_NATIVE_SAMPLE_RATE)
        if not 8000 <= requested_rate <= 192000:
            requested_rate = int(
                info.get("default_samplerate") or DEFAULT_NATIVE_SAMPLE_RATE
            )
            warnings.append("配置采样率超出范围，已临时使用设备默认值")
        try:
            sd.check_input_settings(
                device=selected_device,
                channels=1,
                samplerate=requested_rate,
                dtype="int16",
            )
        except Exception as rate_error:
            fallback_rate = int(
                info.get("default_samplerate") or DEFAULT_NATIVE_SAMPLE_RATE
            )
            if fallback_rate == requested_rate:
                raise RuntimeError(f"麦克风采样设置不可用：{rate_error}") from rate_error
            sd.check_input_settings(
                device=selected_device,
                channels=1,
                samplerate=fallback_rate,
                dtype="int16",
            )
            warnings.append(
                f"配置采样率 {requested_rate}Hz 不可用，采样改用 {fallback_rate}Hz"
            )
            requested_rate = fallback_rate

        first_frame = threading.Event()
        frame_lock = threading.Lock()
        frames: list[np.ndarray] = []
        sample_count = 0
        callback_status_count = 0
        input_overflow_count = 0
        max_samples = max(1, math.ceil(requested_rate * duration_ms / 1000.0 * 1.1))

        def callback(indata, _frames, _time_info, status):
            nonlocal sample_count, callback_status_count, input_overflow_count
            values = np.asarray(indata, dtype=np.int16).reshape(-1)
            if not values.size:
                return
            with frame_lock:
                remaining = max_samples - sample_count
                if remaining <= 0:
                    return
                chunk = values[:remaining].copy()
                if not chunk.size:
                    return
                frames.append(chunk)
                sample_count += int(chunk.size)
                if status:
                    callback_status_count += 1
                    if bool(getattr(status, "input_overflow", False)):
                        input_overflow_count += 1
            first_frame.set()

        stream = sd.InputStream(
            samplerate=requested_rate,
            blocksize=max(1, int(requested_rate * 0.02)),
            device=selected_device,
            channels=1,
            dtype="int16",
            callback=callback,
        )
        started = time.perf_counter()
        try:
            stream.start()
            if not first_frame.wait(first_frame_timeout_ms / 1000.0):
                return {
                    "ok": False,
                    "reason": "麦克风已打开，但没有收到任何音频帧",
                    "warnings": warnings,
                    "privacy": "没有写入样本文件",
                }
            remaining_s = duration_ms / 1000.0 - (time.perf_counter() - started)
            if remaining_s > 0:
                threading.Event().wait(remaining_s)
        finally:
            try:
                stream.stop()
            finally:
                stream.close()

        with frame_lock:
            if not frames:
                return {
                    "ok": False,
                    "reason": "没有采集到可分析的麦克风样本",
                    "warnings": warnings,
                    "privacy": "没有写入样本文件",
                }
            samples = np.concatenate(frames).astype(np.int16, copy=False)
            callback_statuses = callback_status_count
            input_overflows = input_overflow_count
        normalized = samples.astype(np.float64) / 32768.0
        rms = float(math.sqrt(float(np.mean(normalized * normalized))))
        peak = float(np.max(np.abs(normalized)))
        if peak <= 0.0005 or rms <= 0.0001:
            return {
                "ok": False,
                "reason": "样本接近静音，未运行模型基准；请检查麦克风后重试",
                "rms": round(rms, 6),
                "peak": round(peak, 6),
                "warnings": warnings,
                "privacy": "没有写入样本文件",
            }
        if callback_statuses:
            warnings.append("采集回调报告缓冲异常，本条样本不适合判断模型准确率")

        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_wav(target, samples.tobytes(), requested_rate)
        os.chmod(target, 0o600)
        return {
            "ok": True,
            "path": str(target),
            "device": selected_device,
            "name": str(info.get("name", "unknown")),
            "sample_rate": requested_rate,
            "duration_ms": round(len(samples) / requested_rate * 1000.0, 1),
            "rms": round(max(0.0, min(1.0, rms)), 6),
            "peak": round(max(0.0, min(1.0, peak)), 6),
            "callback_status_count": callback_statuses,
            "input_overflow_count": input_overflows,
            "warnings": warnings,
            "device_status": decision.status,
            "fallback_used": decision.fallback_used,
            "privacy": "样本文件权限为 0600；生命周期由显式调用方管理",
        }
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        return {
            "ok": False,
            "reason": str(exc),
            "warnings": warnings,
            "privacy": "采集失败时不会保留样本文件",
        }


def capture_and_benchmark_asr(
    *,
    duration_ms: int = 5_000,
    reference: str | None = None,
    model_ids: Iterable[str] | None = None,
    include_cached: bool = True,
    repeat: int = 1,
    show_text: bool = False,
    sounddevice_module: Any | None = None,
    server_factory: Callable[[], Any] | None = None,
    cache_root: str | os.PathLike[str] = "~/.cache/modelscope/hub/models",
    temporary_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Capture, benchmark locally, and delete the temporary WAV before return."""
    if reference is not None and not isinstance(reference, str):
        return {"ok": False, "reason": "reference 必须是字符串"}
    if reference is not None and len(reference) > MAX_REFERENCE_CHARS:
        return {
            "ok": False,
            "reason": f"参考原文最多 {MAX_REFERENCE_CHARS} 个字符",
        }
    selected = [str(value or "").strip() for value in (model_ids or [])]
    if include_cached:
        selected.extend(item["model"] for item in available_cached_models(cache_root=cache_root))
    selected = [value for value in dict.fromkeys(selected) if value][:3]

    temp_parent: Path | None = None
    if temporary_root is not None:
        temp_parent = Path(temporary_root).expanduser().resolve()
        temp_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(temp_parent, 0o700)
    with tempfile.TemporaryDirectory(
        prefix="vocotype-asr-sample-",
        dir=temp_parent,
    ) as directory:
        sample_path = Path(directory) / "sample.wav"
        capture = capture_microphone_sample(
            sample_path,
            duration_ms,
            sounddevice_module=sounddevice_module,
        )
        if not capture.get("ok"):
            return {
                "ok": False,
                "capture": {key: value for key, value in capture.items() if key != "path"},
                "privacy": "未运行模型；临时目录已自动删除",
            }
        benchmark = benchmark_asr_routes(
            sample_path,
            model_ids=selected,
            reference=reference,
            repeat=repeat,
            show_text=show_text,
            server_factory=server_factory,
            cache_root=cache_root,
        )
        capture_summary = {
            key: value for key, value in capture.items() if key != "path"
        }
        return {
            "ok": bool(benchmark.get("ok")),
            "capture": capture_summary,
            "benchmark": benchmark,
            "privacy": "单次样本仅存在于权限 0700 的临时目录；模型比较结束前已自动删除，不修改生产配置",
        }


__all__ = [
    "MAX_CAPTURE_MS",
    "MAX_REFERENCE_CHARS",
    "MIN_CAPTURE_MS",
    "capture_and_benchmark_asr",
    "capture_microphone_sample",
]
