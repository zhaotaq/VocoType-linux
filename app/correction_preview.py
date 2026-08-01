"""Privacy-safe correction preview and deterministic rule-risk analysis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .rule_editor import MAX_CORRECTION_RULES, validate_correction_rule
from .text_corrections import CorrectionRule, TextCorrectionManager


MAX_PREVIEW_TEXT_LENGTH = 8000
MAX_PREVIEW_OUTPUT_LENGTH = 20000
MAX_REPORTED_CONFLICTS = 50


@dataclass(frozen=True)
class _IndexedRule:
    index: int
    rule: CorrectionRule


def _runtime_rule(raw: Any) -> CorrectionRule | None:
    """Normalize one rule through the production runtime parser."""
    manager = TextCorrectionManager({"enabled": True, "rules": [raw]})
    return manager.rules[0] if manager.rules else None


def _runtime_rules(raw_rules: list[Any]) -> tuple[list[_IndexedRule], tuple[int, ...]]:
    normalized: list[_IndexedRule] = []
    ignored: list[int] = []
    # The slice intentionally mirrors TextCorrectionManager: rules after the
    # production cap never enter consideration, even if an earlier item is bad.
    for index, raw in enumerate(raw_rules[:MAX_CORRECTION_RULES]):
        rule = _runtime_rule(raw)
        if rule is None:
            ignored.append(index)
        else:
            normalized.append(_IndexedRule(index, rule))
    if len(raw_rules) > MAX_CORRECTION_RULES:
        ignored.extend(range(MAX_CORRECTION_RULES, len(raw_rules)))
    return normalized, tuple(ignored)


def _short_text(value: str, maximum: int = 34) -> str:
    compact = " ".join(str(value or "").split())
    if len(compact) <= maximum:
        return compact
    return compact[: maximum - 1] + "…"


def _same_match_space(left: CorrectionRule, right: CorrectionRule) -> bool:
    if left.source == right.source:
        return True
    return (
        left.source.casefold() == right.source.casefold()
        and (not left.case_sensitive or not right.case_sensitive)
    )


def _sources_overlap(left: CorrectionRule, right: CorrectionRule) -> bool:
    if left.case_sensitive and right.case_sensitive:
        left_source = left.source
        right_source = right.source
    else:
        left_source = left.source.casefold()
        right_source = right.source.casefold()
    return left_source in right_source or right_source in left_source


def _conflict(
    code: str,
    level: str,
    left: _IndexedRule,
    right: _IndexedRule,
    title: str,
    detail: str,
) -> dict[str, Any]:
    indexes = (left.index, right.index)
    return {
        "code": code,
        "level": level,
        "rule_indexes": indexes,
        "rule_numbers": tuple(index + 1 for index in indexes),
        "title": title,
        "detail": detail,
    }


def analyze_correction_conflicts(
    rules: Iterable[Any] | None,
    *,
    focus_index: int | None = None,
) -> dict[str, Any]:
    """Find deterministic ambiguity and order sensitivity without applying text."""
    raw_rules = list(rules) if isinstance(rules, (list, tuple)) else []
    normalized, ignored = _runtime_rules(raw_rules)
    conflicts: list[dict[str, Any]] = []
    total_count = 0

    def report(item: dict[str, Any]) -> None:
        nonlocal total_count
        total_count += 1
        if len(conflicts) < MAX_REPORTED_CONFLICTS:
            conflicts.append(item)

    for position, left in enumerate(normalized):
        for right in normalized[position + 1 :]:
            left_rule = left.rule
            right_rule = right.rule
            same_space = _same_match_space(left_rule, right_rule)
            if same_space:
                identical = left_rule == right_rule
                code = "duplicate" if identical else "competing"
                level = "warning" if identical else "conflict"
                title = "重复规则" if identical else "同一输入可能命中不同规则"
                if identical:
                    detail = (
                        f"第 {left.index + 1}、{right.index + 1} 条会做相同替换；"
                        "保留一条即可。"
                    )
                else:
                    detail = (
                        f"第 {left.index + 1}、{right.index + 1} 条的源词覆盖重叠，"
                        f"但目标或匹配选项不同（“{_short_text(left_rule.source)}”）。"
                    )
                report(_conflict(code, level, left, right, title, detail))

            upstream_count = TextCorrectionManager.count_rule_matches(
                right_rule.source,
                left_rule,
            )
            upstream_rewrite = bool(not same_space and upstream_count)
            if upstream_rewrite:
                report(
                    _conflict(
                        "upstream_rewrite",
                        "warning",
                        left,
                        right,
                        "前序规则可能遮蔽后序规则",
                        (
                            f"第 {left.index + 1} 条会先改写第 {right.index + 1} 条要匹配的"
                            f"源词“{_short_text(right_rule.source)}”；当前顺序可能让后者不再命中。"
                        ),
                    )
                )

            cascade_count = TextCorrectionManager.count_rule_matches(
                left_rule.target,
                right_rule,
            )
            if not same_space and cascade_count:
                report(
                    _conflict(
                        "cascade",
                        "warning",
                        left,
                        right,
                        "前序输出会继续触发后序规则",
                        (
                            f"第 {left.index + 1} 条生成的“{_short_text(left_rule.target)}”"
                            f"会再被第 {right.index + 1} 条改写；请确认这是有意的级联。"
                        ),
                    )
                )

            if (
                not same_space
                and not upstream_rewrite
                and _sources_overlap(left_rule, right_rule)
            ):
                report(
                    _conflict(
                        "source_overlap",
                        "info",
                        left,
                        right,
                        "长短源词存在包含关系",
                        (
                            f"第 {left.index + 1}、{right.index + 1} 条的源词互相包含；"
                            "移动顺序可能改变最终结果。"
                        ),
                    )
                )

    focus_conflicts = [
        item
        for item in conflicts
        if focus_index is not None and focus_index in item["rule_indexes"]
    ]
    focus_total = sum(
        1
        for item in conflicts
        if focus_index is not None and focus_index in item["rule_indexes"]
    )
    # If the global report was truncated, the exact focus total is unavailable.
    # Expose that honestly instead of claiming completeness.
    focus_count: int | None = focus_total if total_count == len(conflicts) else None
    return {
        "conflicts": conflicts,
        "conflict_count": total_count,
        "conflicts_truncated": total_count > len(conflicts),
        "focus_conflicts": focus_conflicts,
        "focus_conflict_count": focus_count,
        "ignored_rule_indexes": ignored,
    }


def _draft_error(draft: Any) -> str:
    try:
        validate_correction_rule(draft)
    except ValueError as exc:
        return str(exc)
    return "该草稿不会被当前运行时接受"


def correction_preview_view_model(
    sample_text: Any,
    rules: Iterable[Any] | None,
    *,
    draft: Any | None = None,
    selected_index: int | None = None,
    corrections_enabled: bool = False,
) -> dict[str, Any]:
    """Preview pending rules plus a form draft without mutating either input."""
    sample = str(sample_text or "")
    raw_rules = list(rules) if isinstance(rules, (list, tuple)) else []
    candidate_rules = list(raw_rules)
    focus_index = (
        selected_index
        if isinstance(selected_index, int) and 0 <= selected_index < len(raw_rules)
        else None
    )
    draft_status = "none"
    draft_message = ""

    if draft is not None:
        normalized_draft = _runtime_rule(draft)
        if normalized_draft is None:
            draft_status = "invalid"
            draft_message = _draft_error(draft)
        elif focus_index is None and len(candidate_rules) >= MAX_CORRECTION_RULES:
            draft_status = "full"
            draft_message = f"个人纠错最多支持 {MAX_CORRECTION_RULES} 条"
        else:
            if focus_index is None:
                candidate_rules.append(draft)
                focus_index = len(candidate_rules) - 1
                draft_status = "new"
            else:
                candidate_rules[focus_index] = draft
                draft_status = "updated"

    analysis = analyze_correction_conflicts(
        candidate_rules,
        focus_index=focus_index,
    )
    normalized, ignored = _runtime_rules(candidate_rules)
    steps: list[dict[str, Any]] = []
    output = sample
    replacement_count = 0
    overflow_rule_number: int | None = None

    if len(sample) <= MAX_PREVIEW_TEXT_LENGTH:
        for indexed in normalized:
            rule = indexed.rule
            count = TextCorrectionManager.count_rule_matches(output, rule)
            projected_length = len(output) + count * (
                len(rule.target) - len(rule.source)
            )
            if count and projected_length > MAX_PREVIEW_OUTPUT_LENGTH:
                overflow_rule_number = indexed.index + 1
                output = ""
                steps = []
                replacement_count = 0
                break
            output, count = TextCorrectionManager.apply_rule(output, rule)
            if count:
                replacement_count += count
                steps.append(
                    {
                        "rule_index": indexed.index,
                        "rule_number": indexed.index + 1,
                        "source": rule.source,
                        "target": rule.target,
                        "replacement_count": count,
                    }
                )

    if not sample:
        status = "empty"
        output = ""
        summary = "输入一条测试句，即可按当前列表顺序查看最终结果。"
    elif len(sample) > MAX_PREVIEW_TEXT_LENGTH:
        status = "too_long"
        output = ""
        summary = (
            f"测试句有 {len(sample)} 个字符，超过 {MAX_PREVIEW_TEXT_LENGTH} 字符的"
            "本地预览上限；规则和配置均未改变。"
        )
    elif overflow_rule_number is not None:
        status = "output_limit"
        summary = (
            f"预计执行第 {overflow_rule_number} 条后结果会超过 "
            f"{MAX_PREVIEW_OUTPUT_LENGTH} 字符，已安全停止预览；规则和配置均未改变。"
        )
    elif draft_status in {"invalid", "full"}:
        status = "draft_invalid"
        summary = f"当前表单尚不可加入预览：{draft_message}。下方仅模拟列表中的规则。"
    elif output != sample:
        status = "changed"
        summary = (
            f"命中 {len(steps)} 条规则，共替换 {replacement_count} 处；"
            "结果严格按列表从上到下计算。"
        )
    else:
        status = "no_match"
        summary = "没有规则命中这条测试句；输入和输出保持一致。"

    conflict_count = int(analysis["conflict_count"])
    focus_conflicts = analysis["focus_conflicts"]
    if conflict_count == 0:
        conflict_summary = "冲突检查：未发现重复、级联或顺序遮蔽。"
    elif focus_index is not None and focus_conflicts:
        focus_count = analysis["focus_conflict_count"]
        focus_text = str(focus_count) if focus_count is not None else "至少 " + str(len(focus_conflicts))
        conflict_summary = (
            f"冲突检查：当前表单涉及 {focus_text} 项风险；"
            f"当前规则列表共发现 {conflict_count} 项。"
        )
    else:
        conflict_summary = f"冲突检查：当前规则列表发现 {conflict_count} 项顺序风险。"

    runtime_note = (
        "当前个人纠错开关已打开；列表或表单修改仍需保存并应用后才进入运行时。"
        if corrections_enabled
        else "当前个人纠错开关关闭；这里模拟的是显式启用后的效果，不会替你打开开关。"
    )
    if ignored:
        runtime_note += f" 另有 {len(ignored)} 条无效或超限规则会被运行时忽略。"

    return {
        "status": status,
        "sample_length": len(sample),
        "output": output,
        "changed": bool(output and output != sample),
        "replacement_count": replacement_count,
        "steps": steps,
        "summary": summary,
        "draft_status": draft_status,
        "draft_message": draft_message,
        "focus_index": focus_index,
        "conflicts": analysis["conflicts"],
        "focus_conflicts": focus_conflicts,
        "conflict_count": conflict_count,
        "conflicts_truncated": analysis["conflicts_truncated"],
        "conflict_summary": conflict_summary,
        "runtime_note": runtime_note,
        "privacy_note": (
            "测试句只保留在当前设置窗口内存中；不写入配置、历史或日志，"
            "不访问网络，也不会自动保存、启用或应用规则。"
        ),
    }


__all__ = [
    "MAX_PREVIEW_OUTPUT_LENGTH",
    "MAX_PREVIEW_TEXT_LENGTH",
    "analyze_correction_conflicts",
    "correction_preview_view_model",
]
