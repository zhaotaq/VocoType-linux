"""Privacy-bounded model for the application About dialog."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .desktop_identity import APPLICATION_ID, APPLICATION_NAME


_VERSION_PATTERN = re.compile(
    r"^\d{1,4}(?:\.\d{1,4}){1,3}(?:[-+][0-9A-Za-z][0-9A-Za-z.-]{0,39})?$"
)
_STATE_DETAILS = {
    "current": (
        "success",
        "版本已对齐",
        "当前设置程序代码与已安装版本一致；IBus 设置是否已生效仍以窗口顶部状态为准。",
    ),
    "runtime_mismatch": (
        "warning",
        "设置程序代码与安装版不一致",
        "可能正在从候选源码打开设置，或安装后进程尚未重载。",
    ),
    "update_available": (
        "info",
        "检测到不同的候选源码",
        "这只是版本说明；VoCoType 不会自动下载、安装或重启输入法。",
    ),
    "not_installed": (
        "error",
        "未找到完整安装版本",
        "请先在“诊断与恢复”中验证安装，不要手工复制单个程序文件。",
    ),
}


def _version(value: Any, fallback: str = "未知") -> str:
    text = str(value or "").strip()
    return text if _VERSION_PATTERN.fullmatch(text) else fallback


def about_view_model(
    version_result: Mapping[str, Any] | None,
    *,
    application_version: str,
) -> dict[str, Any]:
    source = version_result if isinstance(version_result, Mapping) else {}
    state = str(source.get("state", "unknown") or "unknown")
    level, title, detail = _STATE_DETAILS.get(
        state,
        (
            "warning",
            "版本状态尚未确认",
            "可在“诊断与恢复”中刷新安装与运行状态。",
        ),
    )
    application = _version(application_version)
    runtime = _version(source.get("runtime_version"), application)
    installed = _version(source.get("installed_version"))
    candidate_raw = str(source.get("source_version", "") or "").strip()
    candidate = _version(candidate_raw) if candidate_raw else "未指定"
    rows = [
        {"label": "设置程序", "value": application},
        {"label": "当前设置代码", "value": runtime},
        {"label": "已安装版本", "value": installed},
        {"label": "候选源码", "value": candidate},
    ]
    copy_text = "\n".join(
        (
            f"{APPLICATION_NAME} version information",
            f"application_id: {APPLICATION_ID}",
            f"application_version: {application}",
            f"settings_runtime_version: {runtime}",
            f"installed_version: {installed}",
            f"candidate_source_version: {candidate}",
            f"version_state: {state if state in _STATE_DETAILS else 'unknown'}",
            "license: GPL-3.0-only",
        )
    )
    return {
        "state": state if state in _STATE_DETAILS else "unknown",
        "level": level,
        "title": title,
        "detail": detail,
        "rows": rows,
        "copy_text": copy_text,
        "privacy_note": (
            "版本检查只读取本地版本文件；打开对话框不会联网。"
            "只有点击带“外部”标记的按钮才会交给系统浏览器。"
        ),
    }


__all__ = ["about_view_model"]
