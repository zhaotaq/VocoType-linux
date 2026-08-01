"""Human-readable, privacy-bounded models for the settings diagnostics page."""

from __future__ import annotations

import math
import re
from typing import Any

from .settings_preview import friendly_path


LEVELS = {"ok", "info", "warn", "error"}
CHECK_LABELS = {
    "config": "配置文件",
    "ibus_session": "IBus 会话",
    "microphone": "麦克风",
    "status_style": "状态显示方式",
    "overlay_service": "Overlay 服务",
    "install_root": "安装目录",
    "required_sources": "核心程序文件",
    "source_syntax": "Python 源码语法",
    "engine_launcher": "输入法启动器",
    "launcher_runtime": "输入法 Python 运行时",
    "settings_launcher": "设置程序启动器",
    "ibus_component": "IBus 组件注册",
    "desktop_entry": "应用菜单入口",
    "desktop_icon": "应用图标",
    "appstream_metadata": "软件中心元数据",
    "private_state": "私有配置权限",
    "source_preflight": "候选源码预检",
    "current_installation_complete": "当前安装完整性",
    "version_hygiene": "版本前进检查",
    "persistent_rollback": "持久回滚能力",
    "release_artifact_checker": "发布产物验收",
    "candidate_lab_tooling": "候选隔离实验室",
}
CHECK_ACTIONS = {
    "config": "返回设置页修正配置错误，再刷新诊断",
    "ibus_session": "先保存正在输入的内容，再使用本页的 IBus 重启入口",
    "microphone": "在常规页选择可用麦克风，或运行“测试麦克风信号”",
    "overlay_service": "先改用系统通知；Overlay 仍保持实验性未启用",
    "required_sources": "使用受控升级器恢复完整安装，不要手工复制单个文件",
    "source_syntax": "重新安装经过发布门禁验证的版本",
    "engine_launcher": "使用事务安装/升级器恢复启动器",
    "launcher_runtime": "修复候选运行时后重新运行安装验收",
    "settings_launcher": "使用事务安装/升级器恢复设置入口",
    "ibus_component": "使用安装器或升级器恢复 IBus 组件，不要手工覆盖",
    "desktop_entry": "使用事务安装/升级器恢复应用菜单入口",
    "desktop_icon": "使用事务安装/升级器恢复 VoCoType 应用图标",
    "appstream_metadata": "使用事务安装/升级器恢复 AppStream 软件元数据",
    "private_state": "检查 VoCoType 私有配置文件是否只允许当前用户读写",
}
CAPABILITY_LABELS = {
    "family": "模型系列",
    "backend": "运行时",
    "languages": "语言",
    "punctuation_enabled": "标点",
    "offline_vad_enabled": "离线 VAD",
    "preload_enabled": "后台预加载",
    "configured_hotword_count": "已配置热词",
    "hotword_supported": "当前路径支持热词",
}


def _scrub(value: Any, maximum: int = 600) -> str:
    text = str(value or "")
    text = re.sub(
        r"(?i)((?:api[-_ ]?key|token|password|authorization|secret)\s*[=:]\s*)\S+",
        r"\1<hidden>",
        text,
    )
    text = re.sub(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<hidden>@", text)
    text = re.sub(r"(?<![:\w/])/(?!/)[^\s,;:)\]}]+", "<path>", text)
    text = re.sub(r"\b[A-Za-z]:\\[^\s,;:)\]}]+", "<path>", text)
    text = text.strip()
    if len(text) <= maximum:
        return text
    return text[: maximum - 1].rstrip() + "…"


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _multiline(value: Any, maximum: int = 4000) -> str:
    lines = [_scrub(line, 500) for line in str(value or "").splitlines()]
    text = "\n".join(line for line in lines if line).strip()
    if len(text) <= maximum:
        return text
    return text[: maximum - 1].rstrip() + "…"


def _card(
    card_id: str,
    level: str,
    title: str,
    state: str,
    summary: str,
    detail: str = "",
) -> dict[str, str]:
    normalized = level if level in LEVELS else "info"
    return {
        "id": str(card_id or "unknown"),
        "level": normalized,
        "title": _scrub(title, 100),
        "state": _scrub(state, 60),
        "summary": _scrub(summary, 360),
        "detail": _multiline(detail, 1600),
    }


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _scrub(value, 300)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _overall(cards: list[dict[str, str]]) -> tuple[str, str]:
    errors = sum(card["level"] == "error" for card in cards)
    warnings = sum(card["level"] == "warn" for card in cards)
    if errors:
        return "error", f"发现 {errors} 个需要处理的问题"
    if warnings:
        return "attention", f"基础功能可用，有 {warnings} 个提醒"
    return "healthy", "VoCoType 基础运行状态正常"


def diagnostics_overview_view_model(payload: Any) -> dict[str, Any]:
    source = payload if isinstance(payload, dict) else {}
    runtime = source.get("runtime", {})
    runtime = runtime if isinstance(runtime, dict) else {}
    status = source.get("status", {})
    status = status if isinstance(status, dict) else {}
    microphone = source.get("microphone", {})
    microphone = microphone if isinstance(microphone, dict) else {}
    validation = source.get("validation", [])
    validation = validation if isinstance(validation, list) else []
    cards: list[dict[str, str]] = []
    next_steps: list[str] = []

    read_error = _scrub(
        runtime.get("config_read_error", status.get("config_error", "")),
        260,
    )
    errors = [item for item in validation if isinstance(item, dict) and item.get("level") == "error"]
    warnings = [
        item for item in validation if isinstance(item, dict) and item.get("level") == "warning"
    ]
    issue_lines = [
        f"{friendly_path(str(item.get('path', '')))}：{_scrub(item.get('message', ''), 220)}"
        for item in (errors + warnings)[:5]
    ]
    if read_error:
        cards.append(_card("config", "error", "配置", "无法读取", "VoCoType 无法安全读取当前配置", read_error))
        next_steps.append(CHECK_ACTIONS["config"])
    elif errors:
        cards.append(_card("config", "error", "配置", f"{len(errors)} 个错误", "保存前必须修正配置错误", "\n".join(issue_lines)))
        next_steps.append(CHECK_ACTIONS["config"])
    elif warnings:
        cards.append(_card("config", "warn", "配置", f"{len(warnings)} 个提醒", "配置可用，但建议查看提醒", "\n".join(issue_lines)))
    elif runtime.get("config_exists"):
        cards.append(_card("config", "ok", "配置", "有效", "用户配置已加载，未发现校验问题"))
    else:
        cards.append(_card("config", "info", "配置", "默认值", "尚未创建用户配置，当前使用安全默认值"))

    active_engine = _scrub(status.get("active_engine", ""), 80)
    process_count = len(runtime.get("ibus_processes", [])) if isinstance(runtime.get("ibus_processes"), list) else 0
    if active_engine == "vocotype":
        cards.append(_card("ibus", "ok", "输入法会话", "VoCoType 已激活", "IBus 正在使用 VoCoType", f"检测到 {process_count} 个 VoCoType 引擎进程"))
    elif active_engine:
        cards.append(_card("ibus", "info", "输入法会话", "IBus 正常", f"当前选中的输入引擎是 {active_engine}", "切换回 VoCoType 后即可使用语音快捷键"))
    else:
        cards.append(_card("ibus", "warn", "输入法会话", "未检测到", "未能从当前桌面会话取得 IBus 引擎状态"))
        next_steps.append(CHECK_ACTIONS["ibus_session"])

    if microphone.get("ok"):
        name = _scrub(microphone.get("name", "系统默认麦克风"), 120)
        channels = _integer(microphone.get("max_input_channels", 0) or 0)
        rate = microphone.get("default_samplerate")
        detail = f"{channels} 个输入通道" + (f"，设备默认 {float(rate):.0f} Hz" if isinstance(rate, (int, float)) else "")
        if microphone.get("fallback_used"):
            fallback_message = _scrub(
                microphone.get(
                    "message",
                    "首选麦克风不可用，录音会临时使用其他输入设备",
                ),
                260,
            )
            cards.append(
                _card(
                    "microphone",
                    "warn",
                    "麦克风",
                    "已临时回退",
                    name,
                    f"{detail}。{fallback_message}",
                )
            )
            next_steps.append(CHECK_ACTIONS["microphone"])
        else:
            cards.append(_card("microphone", "ok", "麦克风", "已找到", name, detail))
    else:
        reason = _scrub(microphone.get("reason", "没有可用输入设备"), 260)
        cards.append(_card("microphone", "warn", "麦克风", "不可用", "未找到可用的麦克风输入", reason))
        next_steps.append(CHECK_ACTIONS["microphone"])

    style = str(status.get("status_style", runtime.get("status_style", "notification")) or "notification")
    overlay_active = bool(status.get("overlay_service_active", False))
    external = bool(status.get("external_status", runtime.get("external_status", True)))
    if not external:
        cards.append(_card("status", "info", "录音状态", "已关闭", "录音和识别过程不显示外部状态"))
    elif style == "overlay" and not overlay_active:
        cards.append(_card("status", "error", "录音状态", "Overlay 不可用", "配置要求常驻悬浮层，但服务当前未运行"))
        next_steps.append(CHECK_ACTIONS["overlay_service"])
    elif style == "overlay":
        cards.append(_card("status", "ok", "录音状态", "Overlay 正常", "常驻悬浮层服务正在运行"))
    elif style == "auto":
        cards.append(_card("status", "ok", "录音状态", "自动回退", "悬浮层不可用时会自动使用系统通知"))
    else:
        cards.append(_card("status", "ok", "录音状态", "系统通知", "当前使用低延迟桌面通知路径"))

    credential = runtime.get("credential", {})
    credential = credential if isinstance(credential, dict) else {}
    slm_enabled = bool(runtime.get("slm_enabled", False))
    source_name = str(credential.get("source", "none") or "none")
    security = str(credential.get("secret_file_security", "ok") or "ok")
    if not slm_enabled:
        cards.append(_card("credential", "info", "AI 凭据", "当前不需要", "SLM/LLM 未启用，Alt+1 普通语音不依赖 API Key"))
    elif source_name == "inline_legacy":
        cards.append(_card("credential", "warn", "AI 凭据", "需要迁移", "主配置中仍存在旧版明文密钥"))
        next_steps.append("使用设置页的“迁移明文密钥”功能")
    elif credential.get("configured"):
        label = "环境变量" if source_name == "environment" else "私有密钥文件"
        cards.append(_card("credential", "ok", "AI 凭据", "已配置", f"远程 AI 凭据来源：{label}"))
    elif security not in {"ok", "missing"}:
        cards.append(_card("credential", "error", "AI 凭据", "安全检查失败", "密钥文件的类型、所有者或权限不符合要求", security))
        next_steps.append("在 AI 与提示词页检查凭据，不要在诊断中粘贴密钥")
    else:
        cards.append(_card("credential", "warn", "AI 凭据", "未配置", "SLM/LLM 已启用，但没有检测到可用凭据"))
        next_steps.append("在 AI 与提示词页配置私有密钥存储或环境变量")

    desktop = _scrub(runtime.get("desktop", "未知桌面"), 100) or "未知桌面"
    session = _scrub(runtime.get("session_type", "未知会话"), 60) or "未知会话"
    cards.append(_card("desktop", "info", "桌面环境", session, desktop, "诊断只保留桌面类型，不读取当前输入文字"))

    overall, summary = _overall(cards)
    return {
        "title": "VoCoType 健康概览",
        "status": overall,
        "summary": summary,
        "cards": cards,
        "next_steps": _dedupe(next_steps),
        "privacy_note": "此页不显示 API Key、语音文字、完整进程命令或私有配置路径。",
    }


def _check_result_cards(checks: Any, next_steps: list[str]) -> list[dict[str, str]]:
    cards: list[dict[str, str]] = []
    if not isinstance(checks, dict):
        return cards
    for key, value in checks.items():
        passed = bool(value)
        title = CHECK_LABELS.get(str(key), str(key).replace("_", " "))
        cards.append(
            _card(
                f"check-{key}",
                "ok" if passed else "error",
                title,
                "通过" if passed else "未通过",
                "检查结果正常" if passed else "该项可能影响 VoCoType 启动或使用",
            )
        )
        if not passed and str(key) in CHECK_ACTIONS:
            next_steps.append(CHECK_ACTIONS[str(key)])
    return cards


def _details(values: list[tuple[str, Any]]) -> str:
    return "\n".join(f"{label}：{_scrub(value, 220)}" for label, value in values if value not in (None, ""))


def diagnostic_result_view_model(
    label: str,
    result: Any,
    *,
    ok: bool | None = None,
    error: str = "",
    display_text: str = "",
) -> dict[str, Any]:
    payload = result if isinstance(result, dict) else {}
    explicit_ok = bool(payload.get("ok", True)) if ok is None else bool(ok)
    cards: list[dict[str, str]] = []
    next_steps: list[str] = []

    if error:
        cards.append(_card("result", "error", label, "执行失败", "诊断没有完成", error))
    elif display_text:
        lines = [line for line in _multiline(display_text).splitlines() if line.strip()]
        summary = lines[0] if lines else f"{label}已完成"
        detail = "\n".join(lines[1:])
        cards.append(_card("report", "ok" if explicit_ok else "warn", label, "已完成", summary, detail))
    else:
        message = payload.get("message", payload.get("recommendation", payload.get("reason", payload.get("config_error", ""))))
        summary = _scrub(message, 320) or (f"{label}检查通过" if explicit_ok else f"{label}发现问题")
        cards.append(_card("result", "ok" if explicit_ok else "error", label, "已完成" if explicit_ok else "需要处理", summary))

    cards.extend(_check_result_cards(payload.get("checks"), next_steps))

    if any(key in payload for key in ("name", "level", "rms", "peak", "sample_rate")):
        signal_ok = bool(payload.get("signal_ok", payload.get("ok", False)))
        signal_message = payload.get("recommendation", payload.get("reason", "麦克风信号检查完成"))
        cards.append(
            _card(
                "microphone-signal",
                "ok" if signal_ok else "warn",
                "麦克风信号",
                "正常" if signal_ok else "需要调整",
                str(signal_message),
                _details(
                    [
                        ("设备", payload.get("name")),
                        ("采样率", f"{payload.get('sample_rate')} Hz" if payload.get("sample_rate") else ""),
                        ("电平", payload.get("level")),
                        ("RMS", payload.get("rms")),
                        ("峰值", payload.get("peak")),
                        ("缓冲溢出", payload.get("input_overflow_count")),
                    ]
                ),
            )
        )
        if not signal_ok:
            next_steps.append(CHECK_ACTIONS["microphone"])

    capabilities = payload.get("capabilities")
    if isinstance(capabilities, dict):
        details = []
        for key, title in CAPABILITY_LABELS.items():
            value = capabilities.get(key)
            if isinstance(value, bool):
                value = "是" if value else "否"
            elif isinstance(value, list):
                value = "、".join(str(item) for item in value[:8])
            details.append((title, value))
        family = _scrub(capabilities.get("family", "未知"), 80)
        cards.append(_card("asr-capabilities", "ok", "语音识别能力", family, "已读取当前模型与运行时能力，未加载模型", _details(details)))
        for warning in capabilities.get("warnings", []) if isinstance(capabilities.get("warnings"), list) else []:
            cards.append(_card("asr-warning", "warn", "ASR 提醒", "需要注意", str(warning)))

    if "p95_ms" in payload and "sent_count" in payload:
        would_block = _integer(payload.get("would_block_count", 0) or 0)
        cards.append(
            _card(
                "overlay-ipc",
                "ok" if would_block == 0 else "warn",
                "Overlay 本地通信",
                "非阻塞" if would_block == 0 else "出现拥塞",
                f"成功发送 {_integer(payload.get('sent_count', 0) or 0)} 次",
                _details(
                    [
                        ("中位数", f"{_number(payload.get('median_ms', 0)):.4f} ms"),
                        ("p95", f"{_number(payload.get('p95_ms', 0)):.4f} ms"),
                        ("p99", f"{_number(payload.get('p99_ms', 0)):.4f} ms"),
                        ("最大值", f"{_number(payload.get('max_ms', 0)):.4f} ms"),
                        ("拥塞次数", would_block),
                    ]
                ),
            )
        )

    release_gate = payload.get("release_gate")
    if isinstance(release_gate, dict):
        ready = bool(release_gate.get("ready", False))
        cards.append(_card("release-gate", "ok" if ready else "error", "升级发布门禁", "已通过" if ready else "已阻断", str(release_gate.get("message", ""))))
        cards.extend(_check_result_cards(release_gate.get("checks"), next_steps))
        if not ready:
            next_steps.append("修复全部阻断项后再考虑升级；本次预览不会写入")
        version_change = payload.get("version_change", {})
        if isinstance(version_change, dict):
            cards.append(_card("version", "info", "版本计划", "只读预览", f"{version_change.get('from', '未知')} → {version_change.get('to', '未知')}", "尚未部署、重启或切换输入法"))

    benchmark = payload.get("benchmark") if isinstance(payload.get("benchmark"), dict) else payload
    routes = benchmark.get("routes") if isinstance(benchmark, dict) else None
    if isinstance(routes, list):
        for index, route in enumerate(routes[:6]):
            if not isinstance(route, dict):
                continue
            route_ok = bool(route.get("ok", False))
            timing = route.get("inference_ms", {})
            timing = timing if isinstance(timing, dict) else {}
            detail_values = [
                ("加载时间", f"{route.get('load_ms')} ms" if route.get("load_ms") is not None else ""),
                ("推理平均", f"{timing.get('avg')} ms" if timing.get("avg") is not None else ""),
                ("推理 p95", f"{timing.get('p95')} ms" if timing.get("p95") is not None else ""),
                ("CER", f"{float(route.get('cer')):.1%}" if isinstance(route.get("cer"), (int, float)) else ""),
                ("参考字符", route.get("reference_chars")),
                ("编辑错误", route.get("edit_distance")),
            ]
            cards.append(_card(f"asr-route-{index}", "ok" if route_ok else "error", "ASR 模型路线", "成功" if route_ok else "失败", _scrub(route.get("model", f"路线 {index + 1}"), 180), _details(detail_values) or _scrub(route.get("reason", ""), 300)))
        comparison = benchmark.get("comparison")
        if isinstance(comparison, dict) and comparison.get("message"):
            cards.append(_card("asr-comparison", "info", "ASR 比较结论", str(comparison.get("status", "候选")), str(comparison.get("message", ""))))

    study = payload.get("study")
    if isinstance(study, dict):
        cards.append(_card("asr-study", "info", "ASR 准确率研究", str(study.get("status", "收集中")), str(study.get("message", payload.get("message", "会话内数字样本已更新")))))

    for warning in payload.get("warnings", []) if isinstance(payload.get("warnings"), list) else []:
        cards.append(_card("warning", "warn", f"{label}提醒", "需要注意", str(warning)))

    for action_source in (payload.get("actions"), payload.get("next_steps")):
        if isinstance(action_source, list):
            next_steps.extend(str(item) for item in action_source)
    assessment = payload.get("assessment")
    if isinstance(assessment, dict) and isinstance(assessment.get("actions"), list):
        next_steps.extend(str(item) for item in assessment["actions"])
    if isinstance(study, dict) and isinstance(study.get("actions"), list):
        next_steps.extend(str(item) for item in study["actions"])

    overall, summary = _overall(cards)
    privacy = _scrub(payload.get("privacy", ""), 320)
    return {
        "title": f"{label}结果",
        "status": overall,
        "summary": summary,
        "cards": cards,
        "next_steps": _dedupe(next_steps),
        "privacy_note": privacy or "结果页不显示密钥、语音全文或完整进程命令。",
    }


def diagnostics_loading_view_model(label: str = "诊断") -> dict[str, Any]:
    return {
        "title": f"{label}进行中",
        "status": "loading",
        "summary": "正在后台收集只读状态，设置窗口仍可操作",
        "cards": [],
        "next_steps": [],
        "privacy_note": "诊断不会修改输入法、打开麦克风或输出凭据。",
    }


__all__ = [
    "diagnostic_result_view_model",
    "diagnostics_loading_view_model",
    "diagnostics_overview_view_model",
]
