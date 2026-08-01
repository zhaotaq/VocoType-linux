"""User-level microphone selection helpers for the settings UI."""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path
import shutil
import tempfile
from typing import Any

from .audio_utils import DEFAULT_NATIVE_SAMPLE_RATE, resolve_system_input_device
from .restart_state import mark_restart_required


DEFAULT_AUDIO_CONFIG_PATH = "~/.config/vocotype/audio.conf"


@dataclass(frozen=True)
class AudioSettings:
    device_name: str = ""
    sample_rate: int = DEFAULT_NATIVE_SAMPLE_RATE


def _path(path: str = DEFAULT_AUDIO_CONFIG_PATH) -> Path:
    return Path(os.path.expanduser(path)).resolve()


def load_audio_settings(path: str = DEFAULT_AUDIO_CONFIG_PATH) -> AudioSettings:
    target = _path(path)
    if not target.exists():
        return AudioSettings()
    parser = configparser.ConfigParser()
    parser.read(target, encoding="utf-8")
    section = parser["audio"] if parser.has_section("audio") else {}
    device_name = str(section.get("device_name", "") or "").strip()
    try:
        sample_rate = int(section.get("sample_rate", DEFAULT_NATIVE_SAMPLE_RATE))
    except (TypeError, ValueError):
        sample_rate = DEFAULT_NATIVE_SAMPLE_RATE
    return AudioSettings(device_name=device_name, sample_rate=max(8000, sample_rate))


def save_audio_settings(
    device_name: str,
    sample_rate: int,
    path: str = DEFAULT_AUDIO_CONFIG_PATH,
    *,
    create_backup: bool = True,
) -> AudioSettings:
    target = _path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = AudioSettings(
        device_name=str(device_name or "").strip(),
        sample_rate=max(8000, int(sample_rate)),
    )
    parser = configparser.ConfigParser()
    parser["audio"] = {
        "device_name": normalized.device_name,
        "sample_rate": str(normalized.sample_rate),
    }
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            parser.write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        if create_backup and target.exists():
            backup = target.with_suffix(target.suffix + ".bak")
            shutil.copy2(target, backup)
            os.chmod(backup, 0o600)
        os.replace(temporary, target)
        temporary = None
        try:
            mark_restart_required(
                "麦克风或采样率配置已保存",
                config_path=target.with_name("ibus.json"),
            )
        except OSError:
            # The audio file is already durable; a marker failure should not
            # make the settings operation look unsuccessful.
            pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    return normalized


def backup_audio_settings(path: str = DEFAULT_AUDIO_CONFIG_PATH) -> Path:
    target = _path(path)
    if not target.exists():
        raise FileNotFoundError(target)
    backup = target.with_suffix(target.suffix + ".bak")
    shutil.copy2(target, backup)
    os.chmod(backup, 0o600)
    return backup


def rollback_audio_settings(path: str = DEFAULT_AUDIO_CONFIG_PATH) -> Path:
    target = _path(path)
    backup = target.with_suffix(target.suffix + ".bak")
    if not backup.exists():
        raise FileNotFoundError(backup)
    restored = load_audio_settings(str(backup))
    preserved = target.with_suffix(target.suffix + ".pre-rollback.bak")
    if target.exists():
        shutil.copy2(target, preserved)
        os.chmod(preserved, 0o600)
    save_audio_settings(
        restored.device_name,
        restored.sample_rate,
        str(target),
        create_backup=False,
    )
    return preserved


def list_input_devices() -> list[dict[str, Any]]:
    """Return input-capable devices without opening an audio stream."""
    try:
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)}]

    try:
        selected = resolve_system_input_device(sd)
        devices: list[dict[str, Any]] = []
        for index, info in enumerate(sd.query_devices()):
            if not isinstance(info, dict) or info.get("max_input_channels", 0) <= 0:
                continue
            devices.append(
                {
                    "id": index,
                    "name": str(info.get("name", f"Device {index}")),
                    "max_input_channels": int(info.get("max_input_channels", 0)),
                    "default_samplerate": info.get("default_samplerate"),
                    "is_default": selected == index or selected == info.get("name"),
                }
            )
        return devices
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)}]


def audio_device_availability_view_model(
    configured_device: Any,
    devices: Any,
) -> dict[str, Any]:
    """Explain hot-plug fallback without opening a stream or changing config."""
    configured = str(configured_device or "").strip()
    valid: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(devices, (list, tuple)):
        for item in devices:
            if not isinstance(item, dict) or "error" in item:
                continue
            name = str(item.get("name", "") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            valid.append(item)

    def short_name(value: Any) -> str:
        text = " ".join(str(value or "").split())
        return text if len(text) <= 120 else text[:119] + "…"

    if not valid:
        return {
            "status": "unavailable",
            "level": "error",
            "available": False,
            "fallback_used": False,
            "message": (
                "没有检测到可用麦克风；语音快捷键会明确拒绝开始录音，"
                "不会把输出设备误当成麦克风。"
            ),
        }

    names = {str(item.get("name", "")): item for item in valid}
    if configured and configured in names:
        return {
            "status": "configured",
            "level": "ok",
            "available": True,
            "fallback_used": False,
            "message": f"已配置麦克风可用：{short_name(configured)}。",
        }

    default_item = next((item for item in valid if item.get("is_default")), None)
    selected_item = default_item or valid[0]
    selected_name = short_name(selected_item.get("name", "可用输入设备"))
    if configured:
        target = "系统默认麦克风" if default_item is not None else "其他可用麦克风"
        return {
            "status": "fallback",
            "level": "warning",
            "available": True,
            "fallback_used": True,
            "message": (
                f"当前配置的麦克风暂不可用；录音会临时使用{target}“{selected_name}”，"
                "不会自动改写保存的设备选择。"
            ),
        }

    if default_item is not None:
        return {
            "status": "system_default",
            "level": "ok",
            "available": True,
            "fallback_used": False,
            "message": f"将跟随系统默认麦克风：{selected_name}。",
        }
    return {
        "status": "first_available",
        "level": "warning",
        "available": True,
        "fallback_used": True,
        "message": (
            f"系统没有标记默认麦克风；录音会临时使用“{selected_name}”。"
            "建议在系统声音设置中确认默认输入设备。"
        ),
    }

__all__ = [
    "AudioSettings",
    "DEFAULT_AUDIO_CONFIG_PATH",
    "audio_device_availability_view_model",
    "list_input_devices",
    "load_audio_settings",
    "backup_audio_settings",
    "rollback_audio_settings",
    "save_audio_settings",
]
