"""Pure state model for turning trial text selections into correction drafts."""

from __future__ import annotations

from typing import Any, Iterable

from .rule_editor import (
    MAX_CORRECTION_LENGTH,
    MAX_CORRECTION_RULES,
    correction_rule_view,
)


def correction_capture_view_model(
    selected_text: Any,
    rules: Iterable[Any] | None,
    *,
    draft_present: bool = False,
) -> dict[str, Any]:
    """Describe a safe explicit next step without modifying rule state."""

    source = str(selected_text or "").strip()
    rule_list = list(rules) if isinstance(rules, (list, tuple)) else []
    existing_index: int | None = None
    for index, rule in enumerate(rule_list):
        if correction_rule_view(rule)["source"] == source and source:
            existing_index = index
            break

    if not source:
        status = "empty"
        can_continue = False
        action = "none"
        button_label = "从选区创建纠错"
        message = "请先在试用文本框中选中一个识别错词。"
    elif len(source) > MAX_CORRECTION_LENGTH:
        status = "too_long"
        can_continue = False
        action = "none"
        button_label = "选区过长"
        message = (
            f"选区有 {len(source)} 个字符；个人纠错最多支持 "
            f"{MAX_CORRECTION_LENGTH} 个字符，请只选中错词或短语。"
        )
    elif existing_index is not None:
        status = "existing"
        can_continue = True
        action = "open_existing"
        button_label = "打开已有纠错"
        message = "该识别错词已有纠错规则；可打开现有规则检查或修改。"
    elif len(rule_list) >= MAX_CORRECTION_RULES:
        status = "full"
        can_continue = False
        action = "none"
        button_label = "纠错列表已满"
        message = (
            f"个人纠错已达 {MAX_CORRECTION_RULES} 条上限；"
            "请先在工作流与纠错页整理旧规则。"
        )
    else:
        status = "ready"
        can_continue = True
        action = "stage_new"
        button_label = "从选区创建纠错"
        message = (
            "只会把选区带入纠错表单；填写正确词、添加规则并保存后才可生效。"
        )

    return {
        "status": status,
        "source": source,
        "source_length": len(source),
        "can_continue": can_continue,
        "action": action,
        "existing_index": existing_index,
        "button_label": button_label,
        "message": message,
        "requires_draft_confirmation": bool(draft_present and can_continue),
        "privacy_note": (
            "选中文字只在当前设置窗口内传递，不复制到剪贴板、"
            "不自动写入配置、不自动启用纠错。"
        ),
    }


__all__ = ["correction_capture_view_model"]
