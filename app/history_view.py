"""Human-readable view models for the private dictation history center."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .dictation_history import HistoryEntry, HistoryReadResult


MODE_LABELS = {
    "normal": "Alt+1 普通输入",
    "long": "Alt+2 长句润色",
    "submit": "Alt+3 自动发送",
    "ask": "Alt+4 Ask AI",
    "translate": "Alt+5 翻译",
    "unknown": "旧版或未知模式",
}
ERROR_MESSAGES = {
    "invalid_path": ("路径无效", "历史存储位置无法安全使用"),
    "symlink": ("已拒绝读取", "历史目标是符号链接，为避免读取错误文件已停止"),
    "not_regular_file": ("无法读取", "历史目标不是普通文件"),
    "wrong_owner": ("已拒绝读取", "历史文件不属于当前用户"),
    "permissions_too_open": ("权限不安全", "历史可能包含敏感文字，文件必须仅当前用户可读写"),
    "file_too_large": ("文件过大", "历史文件超过安全读取上限"),
    "entry_too_large": ("记录过大", "历史中存在超出安全上限的单条文字"),
    "invalid_json": ("内容损坏", "历史文件不是有效数据，VoCoType 不会自动覆盖"),
    "invalid_schema": ("格式不受支持", "历史文件格式无法安全识别"),
    "unreadable": ("无法读取", "当前用户无法读取历史文件"),
    "permission_repair_failed": ("权限修复失败", "无法将历史文件收紧为仅当前用户可读写"),
    "unexpected_error": ("保存失败", "历史后台保存出现未预期错误，输入功能不受影响"),
}
MAX_HISTORY_PREVIEW_CHARS = 4000
MAX_SEARCH_CHARS = 200


def _timestamp_label(created_at: float, now: float) -> str:
    if created_at <= 0:
        return "旧版记录"
    try:
        created = datetime.fromtimestamp(created_at)
        current = datetime.fromtimestamp(now)
    except (OSError, OverflowError, ValueError):
        return "时间未知"
    if created.date() == current.date():
        return f"今天 {created:%H:%M}"
    if created.date() == (current - timedelta(days=1)).date():
        return f"昨天 {created:%H:%M}"
    if created.year == current.year:
        return created.strftime("%m月%d日 %H:%M")
    return created.strftime("%Y年%m月%d日 %H:%M")


def _entry_view(entry: HistoryEntry, now: float) -> dict[str, Any]:
    text = entry.text
    preview = text
    truncated = len(text) > MAX_HISTORY_PREVIEW_CHARS
    if truncated:
        preview = text[: MAX_HISTORY_PREVIEW_CHARS - 1].rstrip() + "…"
    return {
        "id": entry.entry_id,
        "text": preview,
        "truncated": truncated,
        "character_count": len(text),
        "mode": entry.mode,
        "mode_label": MODE_LABELS.get(entry.mode, MODE_LABELS["unknown"]),
        "time_label": _timestamp_label(entry.created_at, now),
    }


def history_center_view_model(
    result: HistoryReadResult,
    *,
    enabled: bool,
    query: str = "",
    now: float | None = None,
    visible_limit: int = 200,
) -> dict[str, Any]:
    source = (
        result
        if isinstance(result, HistoryReadResult)
        else HistoryReadResult((), False, "invalid_schema")
    )
    search = str(query or "").strip()[:MAX_SEARCH_CHARS]
    current_time = datetime.now().timestamp() if now is None else float(now)
    total = len(source.entries)

    if not enabled:
        if source.error:
            detail = "持久功能已关闭；仍检测到一个无法安全读取的旧历史文件。"
            steps = [
                "点击“修复历史权限”收紧为 0600，然后再决定是否清空"
                if source.error == "permissions_too_open"
                else "保留原文件并在诊断页记录问题，不要手工覆盖"
            ]
            status = "attention"
        elif total:
            detail = f"保存设置并重启 IBus 后不再写入新记录；磁盘上仍保留 {total} 条旧历史，可点击“清空全部”删除内容。"
            steps = ["如不再需要旧记录，点击“清空全部”"]
            status = "attention"
        else:
            detail = "当前只为“重复上一条语音”保留少量内存记录，关闭输入法后消失。"
            steps = ["如需历史中心，开启上方开关并保存，再重启 IBus"]
            status = "disabled"
        return {
            "status": status,
            "summary": "持久语音历史已关闭",
            "detail": detail,
            "entries": [],
            "total_count": total,
            "visible_count": 0,
            "next_steps": steps,
            "privacy_note": "默认不将语音文字写入磁盘。",
        }

    if source.error:
        state, detail = ERROR_MESSAGES.get(
            source.error,
            ("无法读取", "历史存储出现未知问题，VoCoType 已停止修改该文件"),
        )
        action = (
            "点击“修复历史权限”，只会将当前用户拥有的普通文件收紧为 0600"
            if source.error == "permissions_too_open"
            else "保留原文件，先在诊断页记录问题，不要手工覆盖"
        )
        return {
            "status": "error",
            "summary": state,
            "detail": detail,
            "entries": [],
            "total_count": 0,
            "visible_count": 0,
            "next_steps": [action],
            "privacy_note": "未读取、未覆盖不安全或无法识别的历史内容。",
        }

    matched = [
        entry
        for entry in source.entries
        if not search or search.casefold() in entry.text.casefold()
    ]
    try:
        bounded_visible = max(1, min(1000, int(visible_limit)))
    except (TypeError, ValueError, OverflowError):
        bounded_visible = 200
    newest_matches = list(reversed(matched))
    entries = [
        _entry_view(entry, current_time)
        for entry in newest_matches[:bounded_visible]
    ]
    if not total:
        status = "empty"
        summary = "还没有已保存的语音"
        detail = "保存设置并重启 IBus 后，新完成的语音输入会出现在这里。"
    elif search and not entries:
        status = "no_matches"
        summary = "没有找到匹配记录"
        detail = f"已在 {total} 条本地历史中搜索，可尝试更短的关键词。"
    else:
        status = "ready"
        matched_count = len(matched)
        summary = f"显示 {len(entries)} 条"
        if len(entries) != matched_count or search:
            summary += f"，匹配 {matched_count} 条"
        if search and matched_count != total:
            summary += f"，全部 {total} 条"
        detail = "最新记录在最上方；可逐条复制或删除。"

    return {
        "status": status,
        "summary": summary,
        "detail": detail,
        "entries": entries,
        "total_count": total,
        "matched_count": len(matched),
        "visible_count": len(entries),
        "has_more": len(entries) < len(matched),
        "next_steps": [],
        "privacy_note": "搜索只在当前设置窗口内完成；历史文件仅当前用户可读写。",
    }


__all__ = ["history_center_view_model"]
