"""Build a privacy-bounded support summary from read-only diagnostics.

Only explicitly allow-listed booleans, counts, versions and environment
categories are copied.  Raw diagnostic messages, device names, paths, process
commands, configuration values and user text never enter the report.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .config import DEFAULT_CONFIG, _merge_dict


SUPPORT_REPORT_SCHEMA = 1
_SAFE_TOKEN = re.compile(r"[^A-Za-z0-9._:+ ()/-]")
_INSTALL_CHECKS = (
    "install_root",
    "required_sources",
    "source_syntax",
    "engine_launcher",
    "launcher_runtime",
    "settings_launcher",
    "ibus_component",
    "desktop_entry",
    "desktop_icon",
    "appstream_metadata",
    "private_state",
)
_INSTALL_LABELS = {
    "install_root": "安装目录",
    "required_sources": "核心文件",
    "source_syntax": "源码语法",
    "engine_launcher": "输入法启动器",
    "launcher_runtime": "Python 运行时",
    "settings_launcher": "设置启动器",
    "ibus_component": "IBus 组件",
    "desktop_entry": "桌面入口",
    "desktop_icon": "应用图标",
    "appstream_metadata": "AppStream 元数据",
    "private_state": "私有配置权限",
}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _count(value: Any, maximum: int = 10000) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(maximum, result))


def _safe_token(value: Any, fallback: str = "unknown", maximum: int = 80) -> str:
    text = str(value or "").strip()
    text = _SAFE_TOKEN.sub("?", text)
    text = " ".join(text.split())
    if not text:
        return fallback
    return text[:maximum]


def _boolean(value: Any) -> str:
    return "yes" if bool(value) else "no"


def _desktop_category(value: Any) -> str:
    text = str(value or "").upper()
    known = (
        "GNOME",
        "KDE",
        "XFCE",
        "LXQT",
        "CINNAMON",
        "MATE",
        "COSMIC",
        "PANTHEON",
        "DEEPIN",
        "SWAY",
        "HYPRLAND",
    )
    matches = [name for name in known if name in text]
    return "+".join(matches) if matches else ("unknown" if not text else "other")


def _session_category(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in {"wayland", "x11", "tty", "mir"} else ("unknown" if not text else "other")


def _python_category(value: Any) -> str:
    match = re.fullmatch(r"\s*(\d{1,3}(?:\.\d{1,3}){1,3})\s*", str(value or ""))
    return match.group(1) if match else "unknown"


def _check_details(readiness: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    checks = _mapping(readiness.get("checks"))
    return _mapping(_mapping(checks.get(name)).get("details"))


def support_report_view_model(
    readiness: Mapping[str, Any] | None,
    runtime: Mapping[str, Any] | None,
    saved_config: Mapping[str, Any] | None,
    *,
    application_version: str,
    dirty: bool = False,
    generated_at: str = "",
) -> dict[str, Any]:
    """Return a copy-ready report that cannot contain free-form diagnostics."""

    ready = _mapping(readiness)
    runtime_data = _mapping(runtime)
    effective = _merge_dict(DEFAULT_CONFIG, dict(saved_config or {}))
    ui = _mapping(effective.get("ui"))
    slm = _mapping(effective.get("slm"))
    assistant = _mapping(effective.get("assistant"))
    output = _mapping(effective.get("output"))

    config = _check_details(ready, "config")
    config_errors = len(_list(config.get("errors")))
    config_warnings = len(_list(config.get("warnings")))
    config_readable = not bool(config.get("error"))

    ibus = _check_details(ready, "ibus")
    active_engine = str(ibus.get("active_engine", "") or "")
    if bool(ibus.get("vocotype_active", False)):
        engine_state = "vocotype"
    elif active_engine:
        engine_state = "other"
    else:
        engine_state = "unavailable"

    microphone = _check_details(ready, "microphone")
    microphone_ok = bool(_mapping(_mapping(ready.get("checks")).get("microphone")).get("ok"))
    channels = _count(microphone.get("max_input_channels", 0), 128)
    try:
        rate = round(float(microphone.get("default_samplerate", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        rate = 0
    rate = max(0, min(768000, rate))

    installation = _check_details(ready, "installation")
    installation_checks = _mapping(installation.get("checks"))
    install_lines = [
        f"  - {_INSTALL_LABELS[key]}: {_boolean(installation_checks.get(key, False))}"
        for key in _INSTALL_CHECKS
    ]
    install_ok = bool(_mapping(_mapping(ready.get("checks")).get("installation")).get("ok"))

    versions = _check_details(ready, "version")
    installed_version = _safe_token(versions.get("installed_version"), "missing", 40)
    runtime_version = _safe_token(versions.get("runtime_version"), "unknown", 40)
    source_version_raw = str(versions.get("source_version", "") or "").strip()
    source_version = _safe_token(source_version_raw, "not-set", 40)

    restart = _check_details(ready, "restart")
    restart_pending = bool(restart.get("required", False))
    restart_reason_count = len(_list(restart.get("reasons")))

    credentials = _check_details(ready, "credentials")
    credential_source = str(credentials.get("source", "none") or "none")
    if credential_source not in {
        "environment",
        "secret_file",
        "inline",
        "inline_legacy",
        "none",
        "error",
    }:
        credential_source = "other"

    style = str(ui.get("status_style", "notification") or "notification")
    if style not in {"notification", "auto", "overlay"}:
        style = "other"
    provider = str(slm.get("provider", "remote") or "remote").lower()
    provider = provider if provider in {"remote", "local_ephemeral"} else "other"

    desktop = _desktop_category(runtime_data.get("desktop"))
    session = _session_category(runtime_data.get("session_type"))
    python_version = _python_category(runtime_data.get("python_version"))
    blocking = _list(ready.get("blocking"))

    lines = [
        f"VoCoType safe support summary v{SUPPORT_REPORT_SCHEMA}",
        f"generated_at: {_safe_token(generated_at, 'not-recorded', 40)}",
        f"application_version: {_safe_token(application_version, 'unknown', 40)}",
        f"runtime_version: {runtime_version}",
        f"installed_version: {installed_version}",
        f"source_version: {source_version}",
        f"desktop: {desktop}",
        f"session: {session}",
        f"python_version: {python_version}",
        f"readiness_ok: {_boolean(ready.get('ready', False))}",
        f"blocking_count: {len(blocking)}",
        f"active_input_engine: {engine_state}",
        f"config_readable: {_boolean(config_readable)}",
        f"config_error_count: {config_errors}",
        f"config_warning_count: {config_warnings}",
        f"settings_window_dirty: {_boolean(dirty)}",
        f"restart_pending: {_boolean(restart_pending)}",
        f"restart_reason_count: {restart_reason_count}",
        f"external_status: {_boolean(ui.get('external_status', True))}",
        f"status_style: {style}",
        f"microphone_detected: {_boolean(microphone_ok)}",
        f"microphone_input_channels: {channels}",
        f"microphone_default_rate: {rate}",
        f"slm_enabled: {_boolean(slm.get('enabled', False))}",
        f"slm_provider: {provider}",
        f"assistant_enabled: {_boolean(assistant.get('enabled', False))}",
        f"credential_configured: {_boolean(credentials.get('configured', False))}",
        f"credential_source: {credential_source}",
        f"persistent_history_enabled: {_boolean(output.get('persist_history', False))}",
        f"installation_ok: {_boolean(install_ok)}",
        "installation_checks:",
        *install_lines,
        "privacy: excludes voice text, history contents, prompts, hotwords, credentials, device names, paths, process commands, logs, endpoints and model names",
    ]
    text = "\n".join(lines)
    return {
        "text": text,
        "summary": (
            "基础状态可用，支持摘要已生成"
            if ready.get("ready") and install_ok
            else "支持摘要已生成，其中包含需检查项"
        ),
        "privacy_note": (
            "不包含语音文字、历史正文、提示词、热词、密钥、设备名、"
            "完整路径、进程命令、日志、接口地址或模型名。"
        ),
    }
