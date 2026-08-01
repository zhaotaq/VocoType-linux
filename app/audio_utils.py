"""音频处理工具模块

提供音频配置加载和重采样等通用功能，供 IBus 运行时使用。
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# 目标采样率（ASR 模型需要）
SAMPLE_RATE = 16000
# 默认原生采样率
DEFAULT_NATIVE_SAMPLE_RATE = 44100


def load_audio_config() -> tuple[int | str | None, int]:
    """从配置文件加载音频设备配置

    Returns:
        (device, sample_rate): 设备（可能为 None、整数 ID 或字符串名称）和采样率
    """
    config_file = Path.home() / ".config" / "vocotype" / "audio.conf"
    if not config_file.exists():
        logger.warning("音频配置文件不存在: %s，使用默认设备", config_file)
        return None, DEFAULT_NATIVE_SAMPLE_RATE

    try:
        import configparser
        config = configparser.ConfigParser()
        config.read(config_file)

        # 优先使用 device_name（更稳定），回退到 device_id（向后兼容）
        device_name = config.get('audio', 'device_name', fallback=None)
        if device_name:
            sample_rate = config.getint('audio', 'sample_rate', fallback=DEFAULT_NATIVE_SAMPLE_RATE)
            logger.info("从配置加载: 设备=%s, 采样率=%d", device_name, sample_rate)
            return device_name, sample_rate

        device_id = config.getint('audio', 'device_id', fallback=None)
        sample_rate = config.getint('audio', 'sample_rate', fallback=DEFAULT_NATIVE_SAMPLE_RATE)

        logger.info("从配置加载: 设备=%s, 采样率=%d", device_id, sample_rate)
        return device_id, sample_rate
    except Exception as e:
        logger.warning("读取音频配置失败: %s，使用默认设备", e)
        return None, DEFAULT_NATIVE_SAMPLE_RATE


_GENERIC_INPUT_NAMES = {"default", "sysdefault", "pipewire", "pulse"}


@dataclass(frozen=True)
class InputDeviceDecision:
    """One bounded, user-explainable microphone selection decision."""

    device: int | str | None
    name: str
    status: str
    available: bool
    configured_requested: bool
    configured_available: bool
    fallback_used: bool
    max_input_channels: int = 0
    default_samplerate: float | int | None = None
    message: str = ""


def resolve_system_input_device(sd: Any) -> int | str | None:
    """Resolve the desktop's default input without assuming device index 0.

    PortAudio can expose a generic ALSA ``default`` endpoint while the desktop
    (PipeWire/JACK) has a more specific default source. Prefer the latter when
    the generic endpoint is all PortAudio reports as its global default.
    """

    pair_default: int | str | None = None
    try:
        pair = getattr(sd.default, "device", None)
        if isinstance(pair, (str, int)):
            pair_default = pair
        else:
            pair_default = pair[0]
    except (AttributeError, IndexError, KeyError, TypeError):
        pair_default = None

    def device_info(candidate: int | str | None) -> dict[str, Any] | None:
        if candidate is None:
            return None
        try:
            info = sd.query_devices(candidate)
        except Exception:
            return None
        if not isinstance(info, dict) or info.get("max_input_channels", 0) <= 0:
            return None
        return info

    pair_info = device_info(pair_default)
    pair_name = str(pair_info.get("name", "")).strip().lower() if pair_info else ""
    if pair_info and pair_name not in _GENERIC_INPUT_NAMES:
        return pair_default

    # A JACK/PipeWire host API's default input usually corresponds to the
    # source selected in the desktop sound settings.
    preferred_host_defaults: list[int | str] = []
    other_host_defaults: list[int | str] = []
    try:
        for hostapi in sd.query_hostapis():
            candidate = hostapi.get("default_input_device", -1)
            if candidate is None or int(candidate) < 0:
                continue
            name = str(hostapi.get("name", "")).lower()
            target = (
                preferred_host_defaults
                if any(token in name for token in ("jack", "pipewire", "pulse"))
                else other_host_defaults
            )
            target.append(int(candidate))
    except Exception:
        pass

    for candidate in preferred_host_defaults + other_host_defaults:
        info = device_info(candidate)
        if info:
            return candidate
    if pair_info:
        return pair_default
    return None


def _input_device_info(
    sd: Any,
    candidate: int | str | None,
) -> dict[str, Any] | None:
    try:
        try:
            info = sd.query_devices(candidate, kind="input")
        except TypeError:
            info = sd.query_devices(candidate)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    try:
        channels = int(info.get("max_input_channels", 0) or 0)
    except (TypeError, ValueError):
        return None
    return info if channels > 0 else None


def resolve_input_device(
    sd: Any,
    configured: int | str | None = None,
) -> InputDeviceDecision:
    """Resolve configured/default/fallback input with an explicit decision.

    The function only queries PortAudio metadata; it never opens a microphone
    stream and never rewrites the saved device preference.
    """

    requested = not (
        configured is None
        or (isinstance(configured, str) and not configured.strip())
    )
    configured_value = configured.strip() if isinstance(configured, str) else configured
    if requested:
        info = _input_device_info(sd, configured_value)
        if info is not None:
            return InputDeviceDecision(
                device=configured_value,
                name=str(info.get("name", "已配置麦克风")),
                status="configured",
                available=True,
                configured_requested=True,
                configured_available=True,
                fallback_used=False,
                max_input_channels=int(info.get("max_input_channels", 0) or 0),
                default_samplerate=info.get("default_samplerate"),
                message="正在使用已配置麦克风。",
            )

    default_device = resolve_system_input_device(sd)
    default_info = _input_device_info(sd, default_device)
    if default_info is None and default_device is not None:
        # Some backends only expose their implicit default through ``None``.
        default_device = None
        default_info = _input_device_info(sd, None)
    if default_info is not None:
        message = (
            "已配置麦克风暂不可用，正在临时使用系统默认麦克风；保存的选择没有改变。"
            if requested
            else "正在使用系统默认麦克风。"
        )
        return InputDeviceDecision(
            device=default_device,
            name=str(default_info.get("name", "系统默认麦克风")),
            status="system_default",
            available=True,
            configured_requested=requested,
            configured_available=False,
            fallback_used=requested,
            max_input_channels=int(default_info.get("max_input_channels", 0) or 0),
            default_samplerate=default_info.get("default_samplerate"),
            message=message,
        )

    try:
        devices = sd.query_devices()
    except Exception:
        devices = ()
    if not isinstance(devices, dict):
        try:
            iterator = enumerate(devices)
        except TypeError:
            iterator = iter(())
        for index, info in iterator:
            if not isinstance(info, dict):
                continue
            try:
                channels = int(info.get("max_input_channels", 0) or 0)
            except (TypeError, ValueError):
                continue
            if channels <= 0:
                continue
            message = (
                "已配置麦克风和系统默认麦克风均不可用，正在临时使用其他输入设备；"
                "保存的选择没有改变。"
                if requested
                else "系统默认麦克风不可用，正在临时使用其他输入设备。"
            )
            return InputDeviceDecision(
                device=index,
                name=str(info.get("name", f"输入设备 {index}")),
                status="first_available",
                available=True,
                configured_requested=requested,
                configured_available=False,
                fallback_used=True,
                max_input_channels=channels,
                default_samplerate=info.get("default_samplerate"),
                message=message,
            )

    return InputDeviceDecision(
        device=None,
        name="",
        status="unavailable",
        available=False,
        configured_requested=requested,
        configured_available=False,
        fallback_used=False,
        message=(
            "已配置麦克风暂不可用，且没有检测到可回退的输入设备。"
            if requested
            else "没有检测到可用麦克风。"
        ),
    )

def resample_audio(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    """重采样音频到目标采样率

    Args:
        audio: 原始音频数据
        orig_sr: 原始采样率
        target_sr: 目标采样率

    Returns:
        重采样后的音频数据
    """
    if orig_sr == target_sr:
        return audio
    duration = len(audio) / orig_sr
    target_length = int(duration * target_sr)
    indices = np.linspace(0, len(audio) - 1, target_length)
    return np.interp(indices, np.arange(len(audio)), audio.astype(np.float32)).astype(np.int16)
