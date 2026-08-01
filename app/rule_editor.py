"""Lossless, UI-facing helpers for workflow and correction rules."""

from __future__ import annotations

import copy
import re
from typing import Any


WORKFLOW_PROFILES = ("legacy", "safe", "chat", "email", "code")
WORKFLOW_MATCH_KEYS = (
    "contains",
    "apps",
    "app",
    "classes",
    "class",
    "processes",
    "process",
    "titles",
    "title",
)
MAX_WORKFLOW_RULES = 50
MAX_WORKFLOW_TERMS = 20
MAX_WORKFLOW_NAME_LENGTH = 80
MAX_WORKFLOW_TERM_LENGTH = 200
MAX_WORKFLOW_GLOSSARY = 100
MAX_GLOSSARY_TERM_LENGTH = 200
MAX_CORRECTION_RULES = 100
MAX_CORRECTION_LENGTH = 2000


def _text_values(value: Any) -> list[str]:
    if isinstance(value, str):
        values = re.split(r"[\n,，;；]+", value)
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = ()
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if isinstance(item, dict):
            item = item.get("term", item.get("surface", item.get("text", "")))
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def split_terms(
    value: Any,
    *,
    label: str,
    maximum: int,
    maximum_length: int,
    required: bool = False,
) -> list[str]:
    """Parse comma/newline separated terms with bounded, clear errors."""

    values = _text_values(value)
    if required and not values:
        raise ValueError(f"{label}不能为空")
    if len(values) > maximum:
        raise ValueError(f"{label}最多 {maximum} 项")
    if any(len(item) > maximum_length for item in values):
        raise ValueError(f"{label}每项最多 {maximum_length} 个字符")
    return values


def workflow_rule_view(rule: Any, index: int = 0) -> dict[str, Any]:
    """Normalize known workflow fields for display without mutating the rule."""

    item = rule if isinstance(rule, dict) else {}
    match = item.get("match", {})
    match = match if isinstance(match, dict) else {}
    terms: list[str] = []
    seen: set[str] = set()
    for key in WORKFLOW_MATCH_KEYS:
        for term in _text_values(match.get(key)):
            if term not in seen:
                seen.add(term)
                terms.append(term)
    profile = str(item.get("prompt_profile", item.get("profile", "")) or "").strip()
    return {
        "name": str(item.get("name", "") or "").strip() or f"规则 {index + 1}",
        "terms": terms,
        "profile": profile,
        "glossary": _text_values(item.get("glossary", [])),
    }


def validate_workflow_rule(rule: Any, index: int = 0) -> dict[str, Any]:
    """Validate one rule using the same limits as the graphical editor."""

    if not isinstance(rule, dict):
        raise ValueError("每条工作流规则必须是对象")
    view = workflow_rule_view(rule, index)
    explicit_name = str(rule.get("name", "") or "").strip()
    if len(explicit_name) > MAX_WORKFLOW_NAME_LENGTH:
        raise ValueError(f"规则名称最多 {MAX_WORKFLOW_NAME_LENGTH} 个字符")
    split_terms(
        view["terms"],
        label="匹配关键词",
        maximum=MAX_WORKFLOW_TERMS,
        maximum_length=MAX_WORKFLOW_TERM_LENGTH,
        required=True,
    )
    profile = str(view["profile"] or "").lower()
    if profile and profile not in WORKFLOW_PROFILES:
        raise ValueError("未知的提示词模式")
    split_terms(
        view["glossary"],
        label="规则术语",
        maximum=MAX_WORKFLOW_GLOSSARY,
        maximum_length=MAX_GLOSSARY_TERM_LENGTH,
    )
    return view


def build_workflow_rule(
    existing: Any,
    *,
    name: str,
    terms: Any,
    profile: str,
    glossary: Any,
) -> dict[str, Any]:
    """Update known fields while retaining all unknown extension fields."""

    result = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValueError("请填写规则名称")
    if len(normalized_name) > MAX_WORKFLOW_NAME_LENGTH:
        raise ValueError(f"规则名称最多 {MAX_WORKFLOW_NAME_LENGTH} 个字符")
    normalized_terms = split_terms(
        terms,
        label="匹配关键词",
        maximum=MAX_WORKFLOW_TERMS,
        maximum_length=MAX_WORKFLOW_TERM_LENGTH,
        required=True,
    )
    normalized_profile = str(profile or "").strip().lower()
    if normalized_profile not in WORKFLOW_PROFILES:
        raise ValueError("请选择有效的提示词模式")
    normalized_glossary = split_terms(
        glossary,
        label="规则术语",
        maximum=MAX_WORKFLOW_GLOSSARY,
        maximum_length=MAX_GLOSSARY_TERM_LENGTH,
    )

    result["name"] = normalized_name
    raw_match = result.get("match", {})
    match = copy.deepcopy(raw_match) if isinstance(raw_match, dict) else {}
    present_keys = [key for key in WORKFLOW_MATCH_KEYS if key in match]
    target_key = present_keys[0] if len(present_keys) == 1 else "contains"
    for key in WORKFLOW_MATCH_KEYS:
        match.pop(key, None)
    match[target_key] = normalized_terms
    result["match"] = match

    profile_keys = [key for key in ("prompt_profile", "profile") if key in result]
    if not profile_keys:
        profile_keys = ["profile"]
    for key in profile_keys:
        result[key] = normalized_profile
    if normalized_glossary:
        result["glossary"] = normalized_glossary
    else:
        result.pop("glossary", None)
    validate_workflow_rule(result)
    return result


def correction_rule_view(rule: Any) -> dict[str, Any]:
    """Normalize legacy correction aliases for display."""

    item = rule if isinstance(rule, dict) else {}
    return {
        "source": str(item.get("from", item.get("source", "")) or "").strip(),
        "target": str(item.get("to", item.get("target", "")) or "").strip(),
        "case_sensitive": bool(item.get("case_sensitive", True)),
        "whole_word": bool(item.get("whole_word", False)),
    }


def validate_correction_rule(rule: Any) -> dict[str, Any]:
    if not isinstance(rule, dict):
        raise ValueError("每条纠错规则必须是对象")
    view = correction_rule_view(rule)
    if not view["source"] or not view["target"]:
        raise ValueError("识别错词和正确词都不能为空")
    if view["source"] == view["target"]:
        raise ValueError("识别错词和正确词不能相同")
    if len(view["source"]) > MAX_CORRECTION_LENGTH or len(view["target"]) > MAX_CORRECTION_LENGTH:
        raise ValueError(f"纠错字段最多 {MAX_CORRECTION_LENGTH} 个字符")
    return view


def build_correction_rule(
    existing: Any,
    *,
    source: str,
    target: str,
    case_sensitive: bool,
    whole_word: bool,
) -> dict[str, Any]:
    """Update a correction rule without dropping future extension fields."""

    result = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    source_keys = [key for key in ("from", "source") if key in result] or ["from"]
    target_keys = [key for key in ("to", "target") if key in result] or ["to"]
    for key in source_keys:
        result[key] = str(source or "").strip()
    for key in target_keys:
        result[key] = str(target or "").strip()
    result["case_sensitive"] = bool(case_sensitive)
    result["whole_word"] = bool(whole_word)
    validate_correction_rule(result)
    return result


__all__ = [
    "MAX_CORRECTION_LENGTH",
    "MAX_CORRECTION_RULES",
    "MAX_GLOSSARY_TERM_LENGTH",
    "MAX_WORKFLOW_GLOSSARY",
    "MAX_WORKFLOW_RULES",
    "MAX_WORKFLOW_TERM_LENGTH",
    "MAX_WORKFLOW_TERMS",
    "WORKFLOW_PROFILES",
    "build_correction_rule",
    "build_workflow_rule",
    "correction_rule_view",
    "split_terms",
    "validate_correction_rule",
    "validate_workflow_rule",
    "workflow_rule_view",
]
