"""Pure presentation model for the in-app voice trial workspace.

The trial page deliberately has no microphone or IBus control code.  It only
describes the saved configuration and lets the existing input method type into
an ephemeral GTK text buffer.
"""

from __future__ import annotations

from typing import Any, Mapping

from .config import DEFAULT_CONFIG, _merge_dict


VOICE_TEST_MODE_IDS = ("normal", "long", "submit", "ask", "translate")

_MODE_SPECS = (
    (
        "normal",
        "普通语音",
        "ibus_normal_toggle",
        "快速识别并在光标处输入文字。",
        "按一次开始，再按一次停止并输入。",
    ),
    (
        "long",
        "长句润色",
        "ibus_long_toggle",
        "识别长句，并按当前 AI 设置整理表达。",
        "适合连续口述；AI 不可用时按已保存的降级策略处理。",
    ),
    (
        "submit",
        "输入后回车",
        "ibus_submit_toggle",
        "识别完成后自动按一次回车。",
        "适合与模型对话；在试用区中会看到换行效果。",
    ),
    (
        "ask",
        "Ask AI",
        "ibus_ask_toggle",
        "对选中文字执行口述指令，或直接插入语音问题的回答。",
        "可先用“载入选区示例”，再口述“写得更简洁”。",
    ),
    (
        "translate",
        "语音翻译",
        "ibus_translate_toggle",
        "翻译选中文字；没有选区时翻译语音识别结果。",
        "选中试用文字可验证替换；不选中可验证语音翻译。",
    ),
)


def _display_text(value: Any, fallback: str, maximum: int = 80) -> str:
    text = str(value or "").strip() or fallback
    text = " ".join(text.split())
    return text if len(text) <= maximum else text[: maximum - 1] + "…"


def voice_test_view_model(
    config: Mapping[str, Any] | None,
    runtime_status: Mapping[str, Any] | None,
    restart_state: Mapping[str, Any] | None,
    *,
    dirty: bool = False,
) -> dict[str, Any]:
    """Describe the saved modes and whether a live trial is currently honest.

    ``config`` is the last configuration read from or written to disk, never
    unsaved widget state.  ``runtime_status`` is intentionally the lightweight
    result of :func:`app.diagnostics.collect_status`; it does not open audio.
    """

    effective = _merge_dict(DEFAULT_CONFIG, dict(config or {}))
    hotkeys = effective.get("hotkeys", {})
    slm = effective.get("slm", {})
    assistant = effective.get("assistant", {})
    output = effective.get("output", {})

    slm_enabled = bool(slm.get("enabled", False))
    assistant_enabled = bool(assistant.get("enabled", False))
    assistant_ready = slm_enabled and assistant_enabled
    provider = _display_text(slm.get("provider"), "remote", 40).lower()
    remote_ai = slm_enabled and provider == "remote"
    translation_target = _display_text(
        assistant.get("translation_target"), "English", 80
    )

    modes: list[dict[str, Any]] = []
    for mode_id, title, hotkey_key, description, usage in _MODE_SPECS:
        available = mode_id not in {"ask", "translate"} or assistant_ready
        availability = "可试用"
        detail = description
        if mode_id == "long":
            if slm_enabled:
                availability = "AI 已启用"
            else:
                availability = "AI 未启用"
                detail = (
                    "当前未启用 SLM/LLM；长句会按已保存的失败降级策略处理。"
                )
        elif mode_id in {"ask", "translate"} and not assistant_ready:
            availability = "当前关闭"
            if not slm_enabled and not assistant_enabled:
                detail = "需要在“AI 与提示词”中同时启用 SLM/LLM 和 AI 助手。"
            elif not slm_enabled:
                detail = "AI 助手已选中，但 SLM/LLM 未启用，当前不能试用。"
            else:
                detail = "SLM/LLM 已启用，但 Ask AI / 翻译开关尚未启用。"
        if mode_id == "translate":
            usage = f"{usage}当前目标语言：{translation_target}。"

        modes.append(
            {
                "id": mode_id,
                "title": title,
                "hotkey": _display_text(
                    hotkeys.get(hotkey_key),
                    str(DEFAULT_CONFIG["hotkeys"][hotkey_key]),
                ),
                "available": available,
                "availability": availability,
                "description": detail,
                "usage": usage,
            }
        )

    pending = bool((restart_state or {}).get("required", False))
    if runtime_status is None:
        status = "checking"
        level = "info"
        title = "正在确认当前输入源…"
        detail = "此检查只读取 IBus 状态，不会打开麦克风。"
    elif runtime_status.get("config_error"):
        status = "error"
        level = "error"
        title = "当前配置无法确认"
        detail = "请先在“诊断与恢复”中处理配置读取问题。"
    elif not runtime_status.get("vocotype_active", False):
        status = "inactive"
        level = "warning"
        title = "VoCoType 当前不是活动输入源"
        engine = _display_text(runtime_status.get("active_engine"), "未知", 60)
        detail = f"当前引擎：{engine}。先切换到 VoCoType，再聚焦下方文本框试用。"
    elif pending:
        status = "pending"
        level = "warning"
        title = "VoCoType 已激活，但有已保存设置等待应用"
        detail = "下方卡片显示已保存的新设置；当前 IBus 进程仍可能使用上一次配置。"
    else:
        status = "ready"
        level = "success"
        title = "VoCoType 已激活，可以在下方直接试用"
        detail = "点击文本框后使用卡片上的快捷键；试用页不会自动开始录音。"

    scope_parts: list[str] = []
    if dirty:
        scope_parts.append("当前界面还有未保存修改，它们不在本次试用范围内")
    if pending:
        scope_parts.append("已保存的新设置需应用后才能与卡片完全一致")
    if not scope_parts:
        scope_parts.append("卡片显示已保存且已确认应用的设置")

    privacy_parts = [
        "试用区文字不写入设置、日志或自动保存，关闭窗口后即消失"
    ]
    if bool(output.get("persist_history", False)):
        privacy_parts.append("已启用语音历史，通过输入法产生的结果仍按该开关记录")
    else:
        privacy_parts.append("当前未启用持久语音历史")
    if remote_ai:
        privacy_parts.append(
            "当前使用远程 AI，Alt+2/4/5 可能把识别或选中文字发送到已配置的接口"
        )
    else:
        privacy_parts.append("试用页本身不进行网络请求")

    return {
        "status": status,
        "level": level,
        "title": title,
        "detail": detail,
        "scope": "；".join(scope_parts) + "。",
        "modes": modes,
        "privacy_note": "；".join(privacy_parts) + "。",
        "active": bool(runtime_status and runtime_status.get("vocotype_active", False)),
        "pending": pending,
        "dirty": bool(dirty),
    }
