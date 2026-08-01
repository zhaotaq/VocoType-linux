"""User-facing readiness model shared by the settings UI and CLI."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from .config import DEFAULT_CONFIG
from .diagnostics import check_microphone, collect_status, inspect_installation
from .restart_state import (
    DEFAULT_ONBOARDING_STATE_PATH,
    load_restart_state,
    onboarding_completed,
)
from .settings_manager import UserConfigStore, credential_status, validate_config


_VERSION_PATTERN = re.compile(r"__version__\s*=\s*[\"']([^\"']+)[\"']")
_CHECK_ORDER = (
    "config",
    "microphone",
    "ibus",
    "installation",
    "version",
    "restart",
    "credentials",
)
_CHECK_LABELS = {
    "config": "配置",
    "microphone": "麦克风",
    "ibus": "输入法状态",
    "installation": "安装文件",
    "version": "软件版本",
    "restart": "重启状态",
    "credentials": "AI 凭据",
}
_LEVEL_LABELS = {
    "ok": "正常",
    "info": "提示",
    "warn": "需留意",
    "error": "需处理",
}


def _version_from_file(path: Path) -> str:
    try:
        match = _VERSION_PATTERN.search(path.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return match.group(1) if match else ""


def version_status(home: str | Path | None = None) -> dict[str, Any]:
    home_path = Path(home).expanduser().resolve() if home is not None else Path.home()
    runtime_file = Path(__file__).resolve().parents[1] / "vocotype_version.py"
    installed_file = home_path / ".local" / "share" / "vocotype" / "vocotype_version.py"
    runtime_version = _version_from_file(runtime_file)
    installed_version = _version_from_file(installed_file)
    source_root = os.environ.get("VOCOTYPE_SOURCE_ROOT", "").strip()
    source_version = _version_from_file(Path(source_root) / "vocotype_version.py") if source_root else ""
    if source_version and installed_version and source_version != installed_version:
        state = "update_available"
    elif installed_version and runtime_version and installed_version != runtime_version:
        state = "runtime_mismatch"
    elif not installed_version:
        state = "not_installed"
    else:
        state = "current"
    return {
        "state": state,
        "runtime_version": runtime_version,
        "installed_version": installed_version,
        "source_version": source_version,
        "runtime_file": str(runtime_file),
        "installed_file": str(installed_file),
    }


def _item(ok: bool, summary: str, *, level: str | None = None, details: Any = None) -> dict[str, Any]:
    if level is None:
        level = "ok" if ok else "error"
    result: dict[str, Any] = {"ok": bool(ok), "level": level, "summary": summary}
    if details is not None:
        result["details"] = details
    return result


def collect_readiness(
    config_path: str = "~/.config/vocotype/ibus.json",
    *,
    home: str | Path | None = None,
) -> dict[str, Any]:
    """Collect bounded, secret-free setup and runtime status."""
    store = UserConfigStore(config_path)
    config_error = ""
    overrides: dict[str, Any] = {}
    effective: dict[str, Any] = dict(DEFAULT_CONFIG)
    try:
        overrides = store.load_overrides()
        effective = store.load_effective()
        issues = validate_config(overrides)
    except Exception as exc:  # noqa: BLE001
        issues = []
        config_error = str(exc)

    errors = [issue.to_dict() for issue in issues if issue.level == "error"]
    warnings = [issue.to_dict() for issue in issues if issue.level == "warning"]
    config_item = _item(
        not config_error and not errors,
        "配置可用" if not config_error and not errors else "配置需要修复",
        details={"errors": errors, "warnings": warnings, "error": config_error},
    )

    status = collect_status()
    microphone = check_microphone()
    install = inspect_installation(home=home)
    versions = version_status(home)
    restart = load_restart_state()
    completed = onboarding_completed(versions.get("runtime_version", ""))
    credentials = credential_status(overrides)
    slm = effective.get("slm", {}) if isinstance(effective, dict) else {}
    credential_ok = not bool(isinstance(slm, dict) and slm.get("enabled")) or bool(
        credentials.get("configured")
    )

    active_engine = str(status.get("active_engine", ""))
    ibus_item = _item(
        bool(active_engine),
        "VoCoType 当前已激活" if status.get("vocotype_active") else (
            f"当前输入源为 {active_engine or '未知'}，可切换到 vocotype"
        ),
        level="ok" if status.get("vocotype_active") else "info",
        details={"active_engine": active_engine, "vocotype_active": bool(status.get("vocotype_active"))},
    )
    install_item = _item(
        bool(install.get("ok")),
        "安装文件完整" if install.get("ok") else "安装副本需要验收或更新",
        level="ok" if install.get("ok") else "error",
        details=install,
    )
    version_item = _item(
        versions.get("state") == "current",
        "版本一致" if versions.get("state") == "current" else f"版本状态：{versions.get('state')}",
        level="ok" if versions.get("state") == "current" else "warn",
        details=versions,
    )
    restart_item = _item(
        not bool(restart.get("required")),
        "不需要重启 IBus" if not restart.get("required") else "配置已变更，需要重启 IBus",
        level="ok" if not restart.get("required") else "warn",
        details=restart,
    )
    microphone_item = _item(
        bool(microphone.get("ok")),
        "麦克风可用" if microphone.get("ok") else "没有检测到可用麦克风",
        details=microphone,
    )
    credential_item = _item(
        credential_ok,
        "SLM 凭据可用" if credential_ok else "已启用 SLM 但没有可用凭据",
        details={
            "configured": bool(credentials.get("configured")),
            "source": credentials.get("source", "none"),
            "environment_name": credentials.get("environment_name", ""),
        },
    )
    checks = {
        "config": config_item,
        "microphone": microphone_item,
        "ibus": ibus_item,
        "installation": install_item,
        "version": version_item,
        "restart": restart_item,
        "credentials": credential_item,
    }
    blocking = [
        key
        for key, value in checks.items()
        if value["level"] == "error"
    ]
    if versions.get("state") != "current" and "version" not in blocking:
        blocking.append("version")
    next_steps: list[str] = []
    if not microphone.get("ok"):
        next_steps.append("在“常规”页选择并测试可用麦克风")
    if not status.get("vocotype_active"):
        next_steps.append("在系统输入源中切换到 VoCoType（vocotype）")
    if not install.get("ok"):
        next_steps.append("运行安装器或升级流程，完成安装文件验收")
    if versions.get("state") != "current":
        next_steps.append("重新运行安装器，让运行版本与已安装版本一致")
    if restart.get("required"):
        next_steps.append("保存工作后重启 IBus，使新配置生效")
    if not credential_ok:
        next_steps.append("配置 SLM API Key 或关闭 SLM")
    if not completed:
        next_steps.append("确认上述项目后点击“完成首次设置”")
    return {
        "ready": not blocking,
        "blocking": blocking,
        "next_steps": next_steps,
        "onboarding": {
            "completed": completed,
            "state_path": str(Path(os.path.expanduser(DEFAULT_ONBOARDING_STATE_PATH)).resolve()),
            "runtime_version": versions.get("runtime_version", ""),
        },
        "checks": checks,
    }


def _check_detail(name: str, item: dict[str, Any]) -> str:
    """Return one bounded, credential-free detail for the welcome page."""

    raw = item.get("details", {})
    details = raw if isinstance(raw, dict) else {}
    if name == "config":
        errors = details.get("errors", [])
        warnings = details.get("warnings", [])
        error_count = len(errors) if isinstance(errors, list) else 0
        warning_count = len(warnings) if isinstance(warnings, list) else 0
        if error_count or warning_count:
            return f"{error_count} 个错误，{warning_count} 个提醒"
    elif name == "microphone":
        device = str(details.get("name", "") or "").strip()
        if device:
            return f"当前输入设备：{device[:120]}"
        reason = str(details.get("reason", "") or "").strip()
        if reason:
            return "无法确认输入设备，请使用“测试麦克风信号”获取详情"
    elif name == "ibus":
        active = str(details.get("active_engine", "") or "").strip()
        if active:
            return f"当前输入源：{active[:80]}"
    elif name == "installation":
        checks = details.get("checks", {})
        if isinstance(checks, dict):
            failed = [str(key) for key, value in checks.items() if not value]
            if failed:
                return f"未通过的安装检查：{', '.join(failed[:5])}"
    elif name == "version":
        installed = str(details.get("installed_version", "") or "").strip()
        runtime = str(details.get("runtime_version", "") or "").strip()
        source = str(details.get("source_version", "") or "").strip()
        parts = []
        if installed:
            parts.append(f"已安装 {installed}")
        if runtime and runtime != installed:
            parts.append(f"当前运行 {runtime}")
        if source and source not in {installed, runtime}:
            parts.append(f"候选源码 {source}")
        if parts:
            return " · ".join(parts)
    elif name == "restart":
        reasons = details.get("reasons", [])
        if isinstance(reasons, list) and reasons:
            return f"已累计 {len(reasons)} 项需重启后生效的变更"
    elif name == "credentials":
        source = str(details.get("source", "none") or "none")
        labels = {
            "environment": "环境变量",
            "secret_file": "私有密钥文件",
            "inline": "旧版主配置（建议迁移）",
            "none": "未配置（SLM 关闭时不需要）",
        }
        return f"来源：{labels.get(source, '已配置')}"
    return ""


def readiness_view_model(result: Any) -> dict[str, Any]:
    """Build the stable, human-facing model used by the first-run UI."""

    payload = result if isinstance(result, dict) else {}
    raw_checks = payload.get("checks", {})
    checks = raw_checks if isinstance(raw_checks, dict) else {}
    blocking = payload.get("blocking", [])
    blocking = [str(item) for item in blocking] if isinstance(blocking, list) else []
    next_steps = payload.get("next_steps", [])
    next_steps = (
        [str(item).strip() for item in next_steps if str(item).strip()]
        if isinstance(next_steps, list)
        else []
    )
    ready = bool(payload.get("ready"))
    onboarding = payload.get("onboarding", {})
    onboarding = onboarding if isinstance(onboarding, dict) else {}
    completed = bool(onboarding.get("completed"))
    if not ready:
        title = f"还有 {max(1, len(blocking))} 项需要处理"
        message = "按下面的提示完成后再开始语音输入。"
        level = "error"
    elif next_steps:
        title = "基础环境已就绪"
        message = f"还有 {len(next_steps)} 个建议步骤，不会阻止已有功能。"
        level = "info"
    else:
        title = "VoCoType 已准备好"
        message = "可以切换到 VoCoType，然后使用 Alt+1 开始语音输入。"
        level = "ok"

    rendered_checks: list[dict[str, Any]] = []
    for name in _CHECK_ORDER:
        raw_item = checks.get(name, {})
        item = raw_item if isinstance(raw_item, dict) else {}
        item_level = str(item.get("level", "warn") or "warn")
        if item_level not in _LEVEL_LABELS:
            item_level = "warn"
        rendered_checks.append(
            {
                "key": name,
                "label": _CHECK_LABELS[name],
                "level": item_level,
                "state": _LEVEL_LABELS[item_level],
                "summary": str(item.get("summary", "尚未检查") or "尚未检查")[:180],
                "detail": _check_detail(name, item),
            }
        )
    return {
        "ready": ready,
        "level": level,
        "title": title,
        "message": message,
        "checks": rendered_checks,
        "next_steps": next_steps,
        "onboarding_completed": completed,
        "privacy": "此页不显示或复制 API Key、语音文字和完整日志。",
    }


def format_readiness_report(result: Any) -> str:
    """Render readiness as concise Chinese instead of internal JSON."""

    model = readiness_view_model(result)
    icons = {"ok": "✓", "info": "•", "warn": "!", "error": "×"}
    lines = [model["title"], model["message"], ""]
    for item in model["checks"]:
        line = (
            f"{icons.get(item['level'], '!')} {item['label']}："
            f"{item['summary']}"
        )
        if item["detail"]:
            line += f"（{item['detail']}）"
        lines.append(line)
    if model["next_steps"]:
        lines.extend(("", "下一步："))
        lines.extend(
            f"{index}. {step}"
            for index, step in enumerate(model["next_steps"], 1)
        )
    lines.extend(("", model["privacy"]))
    return "\n".join(lines)


__all__ = [
    "collect_readiness",
    "format_readiness_report",
    "readiness_view_model",
    "version_status",
]
