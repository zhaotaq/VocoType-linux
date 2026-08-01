"""Private marker for configuration changes that need an IBus restart."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any


DEFAULT_RESTART_STATE_PATH = "~/.local/state/vocotype/restart-required.json"
DEFAULT_ONBOARDING_STATE_PATH = "~/.local/state/vocotype/onboarding.json"


def _path(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.expanduser(str(path))).resolve()


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def path_for_config(config_path: str | os.PathLike[str]) -> Path | None:
    """Return the private restart marker path for the standard user config."""
    path = _path(config_path)
    if path.parent.name != "vocotype" or path.parent.parent.name != ".config":
        return None
    home = path.parent.parent.parent
    return home / ".local" / "state" / "vocotype" / "restart-required.json"


def load_restart_state(path: str = DEFAULT_RESTART_STATE_PATH) -> dict[str, Any]:
    marker = _path(path)
    state = _read_json(marker)
    if not state.get("required"):
        return {"required": False, "reasons": []}
    reasons = state.get("reasons", [])
    if not isinstance(reasons, list):
        reasons = []
    return {
        "required": True,
        "reasons": [str(item)[:160] for item in reasons if str(item).strip()],
        "requested_at": str(state.get("requested_at", "")),
        "config_path": str(state.get("config_path", "")),
    }


def load_restart_state_for_config(
    config_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Read only the marker belonging to a standard per-user config.

    Custom/test config paths deliberately do not fall back to the real user's
    marker. This keeps an isolated settings window from displaying or acting
    on production apply state.
    """
    marker = path_for_config(config_path)
    if marker is None:
        return {"required": False, "reasons": []}
    return load_restart_state(str(marker))


def apply_state_view_model(
    restart_state: dict[str, Any] | None,
    *,
    dirty: bool = False,
    operation: str = "idle",
) -> dict[str, Any]:
    """Build a bounded user-facing state for saved-vs-applied settings."""
    state = restart_state if isinstance(restart_state, dict) else {}
    required = bool(state.get("required"))
    reasons: list[str] = []
    raw_reasons = state.get("reasons", [])
    if isinstance(raw_reasons, list):
        for item in raw_reasons:
            normalized = " ".join(str(item).split())[:80]
            if normalized and normalized not in reasons:
                reasons.append(normalized)
            if len(reasons) >= 3:
                break

    if operation == "restarting":
        status = "restarting"
        level = "info"
        summary = "正在重新载入输入法…"
        detail = "正在等待新的 IBus 进程确认已加载保存的设置。"
    elif operation == "failed":
        status = "failed"
        level = "error"
        summary = "尚未确认新设置生效"
        detail = "IBus 没有在预期时间内清除待应用标记；当前设置文件仍然安全，请打开诊断页检查。"
    elif operation == "applied" and not required:
        status = "applied"
        level = "success"
        summary = "新设置已生效"
        detail = "新的 IBus 进程已连接，并确认加载了保存的设置。"
    elif required:
        status = "pending"
        level = "warning"
        if dirty:
            summary = "还有未保存修改；上次保存的设置也在等待应用"
            detail = "请先保存当前修改，再统一重新载入输入法，避免误以为所有变化都已生效。"
        else:
            summary = "设置已保存，等待应用"
            detail = "当前输入法仍在使用上一次启动时的配置；重新载入 IBus 后新设置才会生效。"
        if reasons:
            detail += " 包括：" + "、".join(reasons) + "。"
    else:
        status = "current"
        level = "success"
        summary = "当前设置已生效"
        detail = "没有等待重新载入的设置。"

    can_restart = required and not dirty and status not in {"restarting"}
    footer = {
        "current": "✓ 已保存并生效",
        "pending": "● 已保存，待应用",
        "restarting": "• 正在应用",
        "applied": "✓ 已保存并生效",
        "failed": "! 应用未确认",
    }[status]
    return {
        "status": status,
        "level": level,
        "summary": summary,
        "detail": detail,
        "required": required,
        "show_banner": status != "current",
        "can_restart": can_restart,
        "action_label": "立即应用（重启 IBus）" if can_restart else (
            "请先保存当前修改" if dirty and required else "正在等待确认…"
        ),
        "footer": footer,
    }


def mark_restart_required(
    reason: str,
    *,
    config_path: str | os.PathLike[str] | None = None,
    path: str = DEFAULT_RESTART_STATE_PATH,
) -> Path:
    marker = path_for_config(config_path) if config_path is not None else _path(path)
    if marker is None:
        return _path(path)
    current = load_restart_state(str(marker))
    reasons = list(current.get("reasons", []))
    normalized = str(reason or "配置已变更").strip()[:160]
    if normalized and normalized not in reasons:
        reasons.append(normalized)
    _write_private_json(
        marker,
        {
            "required": True,
            "reasons": reasons[-12:],
            "requested_at": datetime.now(timezone.utc).isoformat(),
            "config_path": str(config_path or ""),
        },
    )
    return marker


def clear_restart_required(path: str = DEFAULT_RESTART_STATE_PATH) -> None:
    _path(path).unlink(missing_ok=True)


def onboarding_completed(
    version: str,
    path: str = DEFAULT_ONBOARDING_STATE_PATH,
) -> bool:
    state = _read_json(_path(path))
    return bool(state.get("completed_version")) and str(state.get("completed_version")) == str(version)


def mark_onboarding_completed(
    version: str,
    path: str = DEFAULT_ONBOARDING_STATE_PATH,
) -> Path:
    marker = _path(path)
    _write_private_json(
        marker,
        {
            "completed_version": str(version),
            "completed_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return marker


__all__ = [
    "apply_state_view_model",
    "DEFAULT_ONBOARDING_STATE_PATH",
    "DEFAULT_RESTART_STATE_PATH",
    "clear_restart_required",
    "load_restart_state",
    "load_restart_state_for_config",
    "mark_onboarding_completed",
    "mark_restart_required",
    "onboarding_completed",
    "path_for_config",
]
