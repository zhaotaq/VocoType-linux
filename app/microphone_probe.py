"""Short, privacy-preserving microphone signal probe.

The probe opens the configured input briefly and aggregates only numeric level
statistics inside the PortAudio callback.  Audio frames are never accumulated,
returned, or written to disk.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any

import numpy as np

from .audio_utils import (
    DEFAULT_NATIVE_SAMPLE_RATE,
    load_audio_config,
    resolve_input_device,
)


_UNSET = object()


def _device_info(sd: Any, device: int | str | None) -> dict[str, Any]:
    info = sd.query_devices(device if device is not None else None, kind="input")
    if not isinstance(info, dict):
        raise RuntimeError("音频后端没有返回有效的输入设备信息")
    if int(info.get("max_input_channels", 0) or 0) <= 0:
        raise RuntimeError("所选设备没有可用的输入通道")
    return info


def _classify_level(rms: float, peak: float) -> tuple[str, bool, str]:
    if peak <= 0.0005 or rms <= 0.0001:
        return "silent", False, "没有检测到有效声音，请检查麦克风静音、权限和系统输入源"
    if rms < 0.003 or peak < 0.015:
        return "low", False, "信号偏低，建议靠近麦克风或提高系统输入音量"
    if peak >= 0.98:
        return "clipping", False, "信号接近削波，建议降低麦克风增益以减少识别失真"
    return "good", True, "信号强度正常，可以进行语音识别"


def probe_microphone(
    duration_ms: int = 800,
    *,
    device: int | str | None | object = _UNSET,
    sample_rate: int | None = None,
    sounddevice_module: Any | None = None,
    first_frame_timeout_ms: int = 500,
) -> dict[str, Any]:
    """Open the selected microphone briefly and return numeric signal health."""
    duration_ms = max(200, min(3000, int(duration_ms)))
    first_frame_timeout_ms = max(50, min(1000, int(first_frame_timeout_ms)))
    try:
        if sounddevice_module is None:
            import sounddevice as sd
        else:
            sd = sounddevice_module
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "signal_ok": False, "reason": f"sounddevice unavailable: {exc}"}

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
            requested_rate = int(info.get("default_samplerate") or DEFAULT_NATIVE_SAMPLE_RATE)
            warnings.append("配置采样率超出范围，已临时使用设备默认值")
        try:
            sd.check_input_settings(
                device=selected_device,
                channels=1,
                samplerate=requested_rate,
                dtype="int16",
            )
        except Exception as rate_error:
            fallback_rate = int(info.get("default_samplerate") or DEFAULT_NATIVE_SAMPLE_RATE)
            if fallback_rate == requested_rate:
                raise RuntimeError(f"麦克风采样设置不可用：{rate_error}") from rate_error
            sd.check_input_settings(
                device=selected_device,
                channels=1,
                samplerate=fallback_rate,
                dtype="int16",
            )
            warnings.append(
                f"配置采样率 {requested_rate}Hz 不可用，测试改用 {fallback_rate}Hz"
            )
            requested_rate = fallback_rate

        first_frame = threading.Event()
        accumulator_lock = threading.Lock()
        accumulator = {
            "sample_count": 0,
            "sum_squares": 0.0,
            "peak": 0.0,
            "callback_status_count": 0,
            "input_overflow_count": 0,
        }

        def callback(indata, _frames, _time_info, status):
            values = np.asarray(indata, dtype=np.float64).reshape(-1)
            if values.size:
                squares = float(np.dot(values, values))
                peak = float(np.max(np.abs(values)))
                with accumulator_lock:
                    accumulator["sample_count"] += int(values.size)
                    accumulator["sum_squares"] += squares
                    accumulator["peak"] = max(accumulator["peak"], peak)
                    if status:
                        accumulator["callback_status_count"] += 1
                        if bool(getattr(status, "input_overflow", False)):
                            accumulator["input_overflow_count"] += 1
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
                    "signal_ok": False,
                    "reason": "麦克风已打开，但没有收到任何音频帧",
                    "device": selected_device,
                    "name": str(info.get("name", "unknown")),
                    "sample_rate": requested_rate,
                    "privacy": "未保存音频，只计算瞬时数字电平",
                    "warnings": warnings,
                }
            remaining = (duration_ms / 1000.0) - (time.perf_counter() - started)
            if remaining > 0:
                threading.Event().wait(remaining)
        finally:
            try:
                stream.stop()
            finally:
                stream.close()

        with accumulator_lock:
            sample_count = int(accumulator["sample_count"])
            sum_squares = float(accumulator["sum_squares"])
            peak_value = float(accumulator["peak"])
            callback_status_count = int(accumulator["callback_status_count"])
            input_overflow_count = int(accumulator["input_overflow_count"])
        if sample_count <= 0:
            return {
                "ok": False,
                "signal_ok": False,
                "reason": "没有采集到可分析的麦克风样本",
                "privacy": "未保存音频，只计算瞬时数字电平",
                "warnings": warnings,
            }

        rms = math.sqrt(sum_squares / sample_count) / 32768.0
        peak = peak_value / 32768.0
        level, signal_ok, recommendation = _classify_level(rms, peak)
        if callback_status_count:
            warnings.append("采集回调报告缓冲异常，识别时可能出现丢帧")
        return {
            "ok": True,
            "signal_ok": signal_ok and input_overflow_count == 0,
            "device": selected_device,
            "name": str(info.get("name", "unknown")),
            "sample_rate": requested_rate,
            "duration_ms": round((sample_count / requested_rate) * 1000.0, 1),
            "level": level,
            "rms": round(max(0.0, min(1.0, rms)), 6),
            "peak": round(max(0.0, min(1.0, peak)), 6),
            "callback_status_count": callback_status_count,
            "input_overflow_count": input_overflow_count,
            "recommendation": recommendation,
            "privacy": "未保存音频，只计算聚合后的 RMS、峰值和缓冲状态",
            "warnings": warnings,
            "device_status": decision.status,
            "fallback_used": decision.fallback_used,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "signal_ok": False,
            "reason": str(exc),
            "privacy": "未保存音频，只计算瞬时数字电平",
            "warnings": warnings,
        }


__all__ = ["probe_microphone"]
