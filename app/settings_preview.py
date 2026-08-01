"""Human-readable, privacy-bounded settings change previews."""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
import re
from typing import Any


SECTION_LABELS = OrderedDict(
    (
        ("hotkeys", "快捷键"),
        ("ui", "状态显示"),
        ("audio", "麦克风"),
        ("vad", "自动停止"),
        ("output", "输出与历史"),
        ("slm", "AI 与提示词"),
        ("typing_assistant", "实体键盘 AI 纠错"),
        ("assistant", "Ask AI 与翻译"),
        ("workflows", "应用工作流"),
        ("voice_commands", "语音格式命令"),
        ("corrections", "个人纠错"),
    )
)

PATH_LABELS = {
    "hotkeys.ibus_normal_toggle": "Alt+1 普通语音",
    "hotkeys.ibus_long_toggle": "Alt+2 长句润色",
    "hotkeys.ibus_submit_toggle": "Alt+3 识别后发送",
    "hotkeys.ibus_ask_toggle": "Alt+4 Ask AI",
    "hotkeys.ibus_translate_toggle": "Alt+5 翻译",
    "ui.external_status": "显示外部录音状态",
    "ui.status_style": "状态样式",
    "audio.device_name": "麦克风设备",
    "audio.sample_rate": "麦克风采样率",
    "vad.auto_stop_enabled": "说完自动停止",
    "vad.auto_stop_silence_ms": "停止前静音时长",
    "output.persist_history": "持久保存语音历史",
    "output.persistent_history_limit": "历史保存条数",
    "output.history_file": "历史存储位置",
    "slm.enabled": "启用 SLM/LLM",
    "slm.provider": "AI 提供方式",
    "slm.endpoint": "AI 接口地址",
    "slm.model": "AI 模型",
    "slm.prompt_profile": "提示词模式",
    "slm.api_key_env": "API Key 环境变量",
    "slm.api_key_file": "密钥存储文件",
    "slm.fallback_to_original": "AI 失败时使用原文",
    "slm.glossary": "SLM 术语表",
    "typing_assistant.enabled": "启用实体键盘纠错建议",
    "typing_assistant.mode": "纠错应用方式",
    "assistant.enabled": "启用 Ask AI / 翻译",
    "assistant.ask_requires_selection": "Ask AI 需要选中文字",
    "assistant.translation_target": "翻译目标语言",
    "workflows.enabled": "启用应用工作流",
    "workflows.default_profile": "未匹配时的提示词",
    "workflows.glossary": "工作流默认术语",
    "workflows.rules": "应用工作流规则",
    "voice_commands.enabled": "启用语音格式命令",
    "corrections.enabled": "启用个人纠错",
    "corrections.rules": "个人纠错规则",
}

VALUE_LABELS = {
    "auto": "自动（不可用时回退通知）",
    "overlay": "常驻悬浮层",
    "notification": "桌面通知",
    "remote": "远程 OpenAI 兼容接口",
    "local": "本地模型",
    "local_ephemeral": "本地临时模型",
    "ephemeral": "本地临时模型",
    "legacy": "保持现有行为",
    "safe": "保守整理",
    "chat": "日常对话",
    "email": "邮件表达",
    "code": "技术内容",
}

_SENSITIVE_SEGMENTS = {
    "api_key",
    "access_token",
    "refresh_token",
    "token",
    "secret",
    "client_secret",
    "password",
    "credential",
    "authorization",
}
_MAX_TEXT = 180
_MAX_ITEMS = 5
_PRIVATE_PATH_FIELDS = {
    "output.history_file",
    "slm.api_key_file",
    "slm.prompt_file",
}


def _bounded(text: str, maximum: int = _MAX_TEXT) -> str:
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= maximum:
        return compact
    return compact[: maximum - 1].rstrip() + "…"


def _sensitive_path(path: str) -> bool:
    segments = {segment.lower() for segment in str(path or "").split(".")}
    return bool(segments & _SENSITIVE_SEGMENTS)


def friendly_path(path: str) -> str:
    normalized = str(path or "").strip()
    if normalized in PATH_LABELS:
        return PATH_LABELS[normalized]
    leaf = normalized.rsplit(".", 1)[-1] if normalized else "未命名设置"
    leaf = leaf.replace("_", " ").strip()
    return leaf or "未命名设置"


def _rule_summary(value: list[Any], path: str) -> str:
    summaries: list[str] = []
    for index, item in enumerate(value[:_MAX_ITEMS]):
        if not isinstance(item, dict):
            summaries.append(f"规则 {index + 1}")
            continue
        if path == "workflows.rules":
            summaries.append(str(item.get("name", "") or f"规则 {index + 1}"))
        else:
            source = str(item.get("from", item.get("source", "")) or "未设置")
            target = str(item.get("to", item.get("target", "")) or "未设置")
            summaries.append(f"{source}→{target}")
    suffix = f"，另有 {len(value) - _MAX_ITEMS} 条" if len(value) > _MAX_ITEMS else ""
    detail = "、".join(_bounded(item, 48) for item in summaries)
    return f"{len(value)} 条" + (f"：{detail}{suffix}" if detail else "")


def friendly_value(value: Any, path: str = "") -> str:
    """Format a value for users without exposing credential-shaped fields."""

    if _sensitive_path(path):
        return "已隐藏" if value not in (None, "", [], {}) else "未设置"
    if path in _PRIVATE_PATH_FIELDS:
        return "已设置（路径已隐藏）" if value else "未设置"
    if value is None or value == "":
        return "未设置"
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if isinstance(value, str):
        if value.strip().lower() in {"***", "<redacted>"}:
            return "已隐藏"
        return _bounded(VALUE_LABELS.get(value.strip().lower(), value)) or "未设置"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if path.endswith("_ms"):
            return f"{value} 毫秒"
        if path == "audio.sample_rate":
            return f"{value} Hz"
        return str(value)
    if isinstance(value, (list, tuple)):
        values = list(value)
        if path in {"workflows.rules", "corrections.rules"}:
            return _rule_summary(values, path)
        if not values:
            return "0 项"
        shown = [friendly_value(item, f"{path}.item") for item in values[:_MAX_ITEMS]]
        suffix = f"，另有 {len(values) - _MAX_ITEMS} 项" if len(values) > _MAX_ITEMS else ""
        return _bounded(f"{len(values)} 项：" + "、".join(shown) + suffix)
    if isinstance(value, dict):
        if not value:
            return "空设置"
        parts = []
        for key, item in list(value.items())[:_MAX_ITEMS]:
            item_path = f"{path}.{key}" if path else str(key)
            parts.append(f"{key}={friendly_value(item, item_path)}")
        suffix = f"，另有 {len(value) - _MAX_ITEMS} 项" if len(value) > _MAX_ITEMS else ""
        return _bounded(f"{len(value)} 项：" + "；".join(parts) + suffix)
    return _bounded(str(value))


def _category(path: str) -> tuple[str, str]:
    section = str(path or "").split(".", 1)[0]
    return section, SECTION_LABELS.get(section, "其他设置")


def change_preview_view_model(preview: Any) -> dict[str, Any]:
    """Convert a redacted store preview into grouped display-only data."""

    payload = preview if isinstance(preview, dict) else {}
    raw_changes = payload.get("changes", [])
    raw_audio = payload.get("audio_changes", [])
    combined = []
    if isinstance(raw_changes, list):
        combined.extend(raw_changes)
    if isinstance(raw_audio, list):
        combined.extend(raw_audio)

    groups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for raw in combined:
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("path", "") or "").strip()
        section, section_label = _category(path)
        group_key = section if section in SECTION_LABELS else "other"
        group = groups.setdefault(
            group_key,
            {"id": group_key, "label": section_label, "items": []},
        )
        group["items"].append(
            {
                "path": path or "unknown",
                "label": friendly_path(path),
                "before": friendly_value(raw.get("before"), path),
                "after": friendly_value(raw.get("after"), path),
            }
        )

    issues: list[dict[str, str]] = []
    raw_issues = payload.get("issues", [])
    if isinstance(raw_issues, list):
        for raw in raw_issues:
            if not isinstance(raw, dict):
                continue
            level = str(raw.get("level", "warning") or "warning").lower()
            if level not in {"error", "warning", "info"}:
                level = "warning"
            path = str(raw.get("path", "") or "").strip()
            issues.append(
                {
                    "level": level,
                    "path": path,
                    "label": friendly_path(path),
                    "message": _bounded(str(raw.get("message", "") or "需要检查"), 240),
                }
            )

    change_count = sum(len(group["items"]) for group in groups.values())
    error_count = sum(item["level"] == "error" for item in issues)
    warning_count = sum(item["level"] == "warning" for item in issues)
    if error_count:
        summary = f"{change_count} 项修改，{error_count} 个错误需先处理"
        status = "error"
    elif warning_count:
        summary = f"{change_count} 项修改，{warning_count} 个提醒"
        status = "warning"
    elif change_count:
        summary = f"共 {change_count} 项修改；尚未写入配置"
        status = "ready"
    else:
        summary = "没有可应用的修改"
        status = "empty"

    source = str(payload.get("source", "") or "").strip()
    section_order = {key: index for index, key in enumerate(SECTION_LABELS)}
    ordered_groups = sorted(
        groups.values(),
        key=lambda group: section_order.get(str(group.get("id", "")), len(section_order)),
    )
    return {
        "status": status,
        "summary": summary,
        "change_count": change_count,
        "error_count": error_count,
        "warning_count": warning_count,
        "can_apply": error_count == 0,
        "groups": ordered_groups,
        "issues": issues,
        "source_name": Path(source).name if source else "",
        "privacy_note": "密钥、token 和密码值不会出现在此预览中。",
    }


__all__ = [
    "PATH_LABELS",
    "SECTION_LABELS",
    "change_preview_view_model",
    "friendly_path",
    "friendly_value",
]
