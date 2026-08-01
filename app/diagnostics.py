"""Read-only VoCoType diagnostics and IPC benchmark.

This module deliberately does not install, enable, restart, or switch an input
method. It is safe to run while the production notification path is active.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any
import xml.etree.ElementTree as ET

from app.asr_capabilities import collect_asr_capabilities
from app.asr_benchmark import available_cached_models, benchmark_asr_routes
from app.asr_sample import capture_and_benchmark_asr
from app.audio_utils import load_audio_config, resolve_input_device
from app.config import load_config
from app.latency_metrics import load_latency_summary
from app.microphone_probe import probe_microphone
from app.overlay_ipc import resolve_overlay_socket
from app.deployment import DeploymentPaths, build_upgrade_plan
from app.desktop_identity import (
    APPLICATION_ICON,
    APPLICATION_ID,
    DESKTOP_FILENAME,
    METAINFO_FILENAME,
)


_PERFORMANCE_MODE_LABELS = {
    "normal": "Alt+1 普通输入",
    "long": "Alt+2 长句输入",
    "submit": "Alt+3 自动发送",
    "ask": "Alt+4 Ask AI",
    "translate": "Alt+5 翻译",
}
_PERFORMANCE_SAMPLE_TARGET = 5
_PERFORMANCE_SUCCESS_TARGET = 0.90
_PERFORMANCE_STAGE_BUDGET_MS = {
    "capture": 100.0,
    "prepare": 100.0,
    "asr_wait": 250.0,
    "asr": 750.0,
    "slm": 3_000.0,
    "delivery": 100.0,
}
_PERFORMANCE_TOTAL_BUDGET_MS = {
    "normal": 1_000.0,
    "submit": 1_000.0,
    "long": 2_000.0,
    "ask": 5_000.0,
    "translate": 5_000.0,
}
_PERFORMANCE_STAGE_LABELS = {
    "capture": "停止采集",
    "prepare": "准备音频",
    "asr_wait": "等待识别",
    "asr": "语音识别",
    "slm": "AI 处理",
    "delivery": "输入到应用",
    "total": "总耗时",
    "unknown": "暂无",
}


def _run_command(argv: list[str], timeout: float = 0.5) -> str:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _config_path() -> Path:
    return Path(
        os.path.expanduser(
            os.environ.get("VOCOTYPE_IBUS_CONFIG", "~/.config/vocotype/ibus.json")
        )
    )


def collect_status() -> dict[str, Any]:
    """Collect local runtime facts without changing external state."""
    path = _config_path()
    config: dict[str, Any] = {}
    config_error = ""
    if path.exists():
        try:
            config = load_config(str(path))
        except Exception as exc:  # noqa: BLE001
            config_error = str(exc)

    ui = config.get("ui", {}) if isinstance(config, dict) else {}
    socket_path = resolve_overlay_socket()
    unit_state = (
        _run_command(["systemctl", "--user", "is-active", "vocotype-overlay-v2.service"])
        if shutil.which("systemctl")
        else ""
    )
    active_engine = _run_command(["ibus", "engine"]) if shutil.which("ibus") else ""
    return {
        "python": sys.version.split()[0],
        "config_path": str(path),
        "config_exists": path.exists(),
        "config_error": config_error,
        "active_engine": active_engine,
        "vocotype_active": active_engine == "vocotype",
        "status_style": ui.get("status_style", "notification") if isinstance(ui, dict) else "notification",
        "external_status": bool(ui.get("external_status", True)) if isinstance(ui, dict) else True,
        "overlay_socket": str(socket_path),
        "overlay_socket_exists": socket_path.exists(),
        "overlay_service_active": unit_state == "active",
        "overlay_service_state": unit_state or "unavailable",
    }


def check_microphone() -> dict[str, Any]:
    """Inspect the selected/default input device without opening a stream."""
    try:
        import sounddevice as sd
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"sounddevice unavailable: {exc}"}

    try:
        configured_device, _configured_rate = load_audio_config()
        decision = resolve_input_device(sd, configured_device)
        if not decision.available:
            return {
                "ok": False,
                "reason": decision.message,
                "selection_status": decision.status,
                "configured_requested": decision.configured_requested,
                "configured_available": decision.configured_available,
                "fallback_used": decision.fallback_used,
            }
        return {
            "ok": True,
            "device": decision.device,
            "name": decision.name or "unknown",
            "max_input_channels": decision.max_input_channels,
            "default_samplerate": decision.default_samplerate,
            "selection_status": decision.status,
            "configured_requested": decision.configured_requested,
            "configured_available": decision.configured_available,
            "fallback_used": decision.fallback_used,
            "message": decision.message,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": str(exc)}


def collect_asr_status() -> dict[str, Any]:
    """Describe configured ASR capabilities without loading the model."""
    path = _config_path()
    try:
        config = load_config(str(path)) if path.exists() else load_config()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "config_error": str(exc)}
    return {
        "ok": True,
        "config_path": str(path),
        "capabilities": collect_asr_capabilities(config),
        "cached_benchmark_models": available_cached_models(),
    }


def run_asr_benchmark(
    audio_path: str,
    *,
    model_ids: list[str] | None = None,
    reference: str | None = None,
    include_cached: bool = False,
    repeat: int = 1,
    show_text: bool = False,
) -> dict[str, Any]:
    """Run an explicitly requested, one-shot ASR route comparison."""
    selected = list(model_ids or [])
    if include_cached:
        selected.extend(item["model"] for item in available_cached_models())
    return benchmark_asr_routes(
        audio_path,
        model_ids=selected,
        reference=reference,
        repeat=repeat,
        show_text=show_text,
    )


def run_live_asr_benchmark(
    *,
    duration_ms: int = 5_000,
    reference: str | None = None,
    model_ids: list[str] | None = None,
    include_cached: bool = True,
    repeat: int = 1,
    show_text: bool = False,
) -> dict[str, Any]:
    """Record one explicit private sample, compare, then delete the audio."""
    return capture_and_benchmark_asr(
        duration_ms=duration_ms,
        reference=reference,
        model_ids=model_ids,
        include_cached=include_cached,
        repeat=repeat,
        show_text=show_text,
    )


def doctor() -> dict[str, Any]:
    status = collect_status()
    microphone = check_microphone()
    checks = {
        "config": not status["config_error"],
        # Any non-empty active engine proves the IBus session is responding.
        # Users are allowed to switch away from VoCoType while running doctor.
        "ibus_session": bool(status["active_engine"]),
        "microphone": bool(microphone.get("ok")),
        "status_style": status["status_style"] in {"notification", "auto", "overlay"},
    }
    if status["status_style"] == "overlay":
        checks["overlay_service"] = bool(status["overlay_service_active"])
    return {"status": status, "microphone": microphone, "checks": checks}


def _is_owner_private(path: Path) -> bool:
    """A missing optional state file is safe; an existing one must be private."""
    if not path.exists():
        return True
    try:
        return path.is_file() and (path.stat().st_mode & 0o077) == 0
    except OSError:
        return False


def _python_sources_parse(paths: list[Path]) -> tuple[bool, list[str]]:
    errors: list[str] = []
    for path in paths:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path}: {exc}")
    return not errors, errors


def _launcher_python_path(launcher_text: str) -> Path | None:
    """Extract the interpreter assigned by our shell launcher, if present."""
    match = re.search(r"^PYTHON=(.+)$", launcher_text, flags=re.MULTILINE)
    if not match:
        return None
    try:
        values = shlex.split(match.group(1), posix=True)
    except ValueError:
        return None
    if len(values) != 1 or not values[0].strip():
        return None
    return Path(values[0]).expanduser()


def _check_launcher_runtime(launcher: Path) -> tuple[bool, str]:
    """Verify the launcher's interpreter can import the IBus GI bindings."""
    try:
        text = launcher.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"无法读取引擎启动器：{exc}"
    python_path = _launcher_python_path(text)
    # Third-party/legacy launchers may not use our PYTHON= convention; keep
    # structural verification for those instead of guessing their runtime.
    if python_path is None:
        return True, ""
    if not python_path.is_file() or not os.access(python_path, os.X_OK):
        return False, f"启动器 Python 不存在或不可执行：{python_path}"
    try:
        probe = subprocess.run(
            [
                str(python_path),
                "-c",
                (
                    "import gi; gi.require_version('IBus', '1.0'); "
                    "from gi.repository import IBus, GLib"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"启动器 Python 运行时探测失败：{exc}"
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "import failed").strip().splitlines()[-1]
        return False, f"启动器 Python 无法加载 IBus/PyGObject：{detail[:200]}"
    return True, ""


def inspect_installation(
    home: str | Path | None = None,
    system_component: str | Path | None = None,
) -> dict[str, Any]:
    """Verify installed artifacts without importing or starting the engine."""
    home_path = Path(home).expanduser().resolve() if home is not None else Path.home()
    install_root = home_path / ".local" / "share" / "vocotype"
    libexec = home_path / ".local" / "libexec"
    applications = home_path / ".local" / "share" / "applications"
    engine_launcher = libexec / "ibus-engine-vocotype"
    settings_launcher = libexec / "vocotype-settings"
    desktop_entry = applications / DESKTOP_FILENAME
    desktop_icon = (
        applications.parent
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / f"{APPLICATION_ICON}.svg"
    )
    appstream_metadata = applications.parent / "metainfo" / METAINFO_FILENAME
    user_component = home_path / ".local" / "share" / "ibus" / "component" / "vocotype.xml"
    system_component_path = Path(
        system_component
        or os.environ.get("VOCOTYPE_SYSTEM_COMPONENT", "/usr/share/ibus/component/vocotype.xml")
    ).expanduser().resolve()
    component_candidates = (
        (system_component_path,)
        if system_component is not None
        else (user_component, system_component_path)
    )
    component = next((path for path in component_candidates if path.is_file()), None)

    required_sources = [
        install_root / "app" / "about_view.py",
        install_root / "app" / "config.py",
        install_root / "app" / "audio_capture.py",
        install_root / "app" / "asr_benchmark.py",
        install_root / "app" / "asr_capabilities.py",
        install_root / "app" / "asr_sample.py",
        install_root / "app" / "correction_capture.py",
        install_root / "app" / "correction_preview.py",
        install_root / "app" / "diagnostics.py",
        install_root / "app" / "diagnostics_view.py",
        install_root / "app" / "desktop_identity.py",
        install_root / "app" / "dictation_history.py",
        install_root / "app" / "history_view.py",
        install_root / "app" / "deployment.py",
        install_root / "app" / "endpoint_detection.py",
        install_root / "app" / "latency_metrics.py",
        install_root / "app" / "microphone_probe.py",
        install_root / "app" / "readiness.py",
        install_root / "app" / "restart_state.py",
        install_root / "app" / "settings_app.py",
        install_root / "app" / "support_report.py",
        install_root / "app" / "voice_test.py",
        install_root / "ibus" / "main.py",
        install_root / "ibus" / "engine.py",
        install_root / "vocotype_version.py",
    ]
    sources_exist = all(path.is_file() for path in required_sources)
    sources_parse, parse_errors = (
        _python_sources_parse(required_sources) if sources_exist else (False, [])
    )

    component_valid = False
    component_exec = ""
    component_error = ""
    if component is not None:
        try:
            root = ET.parse(component).getroot()
            component_exec = str(root.findtext("exec", "")).strip()
            engine_names = {
                str(node.text or "").strip()
                for node in root.findall("./engines/engine/name")
            }
            component_valid = (
                "vocotype" in engine_names
                and component_exec.split(" ", 1)[0] == str(engine_launcher)
            )
        except (OSError, ET.ParseError) as exc:
            component_error = str(exc)

    desktop_valid = False
    if desktop_entry.is_file() and not desktop_entry.is_symlink():
        try:
            desktop_text = desktop_entry.read_text(encoding="utf-8")
            exec_line = next(
                (
                    line.split("=", 1)[1]
                    for line in desktop_text.splitlines()
                    if line.startswith("Exec=")
                ),
                "",
            )
            exec_tokens = shlex.split(exec_line) if exec_line else []
            desktop_valid = (
                bool(exec_tokens)
                and exec_tokens[0] == str(settings_launcher)
                and f"Icon={APPLICATION_ICON}" in desktop_text
                and f"StartupWMClass={APPLICATION_ID}" in desktop_text
            )
        except (OSError, ValueError):
            pass

    icon_valid = False
    if desktop_icon.is_file() and not desktop_icon.is_symlink():
        try:
            icon_root = ET.parse(desktop_icon).getroot()
            icon_valid = (
                icon_root.tag.rsplit("}", 1)[-1] == "svg"
                and bool(icon_root.attrib.get("viewBox"))
            )
        except (OSError, ET.ParseError):
            pass

    appstream_valid = False
    if appstream_metadata.is_file() and not appstream_metadata.is_symlink():
        try:
            metadata_root = ET.parse(appstream_metadata).getroot()
            launchable = metadata_root.find("./launchable[@type='desktop-id']")
            stock_icon = metadata_root.find("./icon[@type='stock']")
            appstream_valid = (
                str(metadata_root.findtext("id", "")).strip() == APPLICATION_ID
                and launchable is not None
                and str(launchable.text or "").strip() == DESKTOP_FILENAME
                and stock_icon is not None
                and str(stock_icon.text or "").strip() == APPLICATION_ICON
                and str(metadata_root.findtext("project_license", "")).strip()
                == "GPL-3.0-only"
            )
        except (OSError, ET.ParseError):
            pass

    private_files = [
        home_path / ".config" / "vocotype" / "ibus.json",
        home_path / ".config" / "vocotype" / "audio.conf",
        home_path / ".config" / "vocotype" / "secrets.json",
    ]
    private_state = all(_is_owner_private(path) for path in private_files)

    warnings: list[str] = []
    launcher_runtime = True
    if engine_launcher.is_file():
        try:
            launcher_text = engine_launcher.read_text(encoding="utf-8")
            if 'exec "$PYTHON"' not in launcher_text:
                warnings.append("引擎启动器中的 Python 路径未加双引号；含空格路径可能启动失败")
            launcher_runtime, runtime_warning = _check_launcher_runtime(engine_launcher)
            if runtime_warning:
                warnings.append(runtime_warning)
        except OSError as exc:
            warnings.append(f"无法读取引擎启动器：{exc}")
    if parse_errors:
        warnings.extend(parse_errors)
    if component_error:
        warnings.append(f"IBus 组件 XML 无法解析：{component_error}")

    checks = {
        "install_root": install_root.is_dir(),
        "required_sources": sources_exist,
        "source_syntax": sources_parse,
        "engine_launcher": engine_launcher.is_file() and os.access(engine_launcher, os.X_OK),
        "launcher_runtime": launcher_runtime,
        "settings_launcher": settings_launcher.is_file() and os.access(settings_launcher, os.X_OK),
        "ibus_component": component_valid,
        "desktop_entry": desktop_valid,
        "desktop_icon": icon_valid,
        "appstream_metadata": appstream_valid,
        "private_state": private_state,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "paths": {
            "install_root": str(install_root),
            "engine_launcher": str(engine_launcher),
            "settings_launcher": str(settings_launcher),
            "component": str(component) if component is not None else "",
            "component_exec": component_exec,
            "desktop_entry": str(desktop_entry),
            "desktop_icon": str(desktop_icon),
            "appstream_metadata": str(appstream_metadata),
        },
        "warnings": warnings,
    }


def benchmark_ipc(count: int = 200) -> dict[str, float | int]:
    """Measure non-blocking local datagram send cost using a temporary socket."""
    count = max(1, min(int(count), 5000))
    with tempfile.TemporaryDirectory(prefix="vocotype-diagnostics-") as temp_dir:
        path = Path(temp_dir) / "overlay.sock"
        receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        receiver.bind(str(path))
        receiver.setblocking(False)
        sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sender.setblocking(False)
        payload = json.dumps(
            {"command": "show", "summary": "benchmark", "sequence": 1},
            separators=(",", ":"),
        ).encode("utf-8")
        timings: list[float] = []
        sent_count = 0
        would_block_count = 0
        try:
            for _ in range(count):
                started = time.perf_counter_ns()
                try:
                    sender.sendto(payload, str(path))
                    sent_count += 1
                except BlockingIOError:
                    # The production client also treats congestion as an
                    # immediate fallback signal. Diagnostics must report it,
                    # never turn a non-blocking condition into a crash.
                    would_block_count += 1
                finally:
                    timings.append((time.perf_counter_ns() - started) / 1_000_000)
                # Model an active resident service. Draining is deliberately
                # outside the measured send call and keeps long stress runs
                # from benchmarking an abandoned kernel queue instead.
                while True:
                    try:
                        receiver.recv(4096)
                    except BlockingIOError:
                        break
        finally:
            sender.close()
            receiver.close()

    values = sorted(timings)
    percentile = lambda ratio: values[
        min(len(values) - 1, max(0, int(len(values) * ratio) - 1))
    ]
    return {
        "count": len(values),
        "sent_count": sent_count,
        "would_block_count": would_block_count,
        "would_block_rate": would_block_count / len(values),
        "median_ms": statistics.median(values),
        "p95_ms": percentile(0.95),
        "p99_ms": percentile(0.99),
        "max_ms": max(values),
        "avg_ms": statistics.mean(values),
    }


def _configured_performance_modes() -> tuple[list[str], str]:
    """Return the modes that the current configuration makes user-visible."""
    modes = ["normal", "long", "submit"]
    path = _config_path()
    try:
        config = load_config(str(path)) if path.exists() else load_config()
    except Exception as exc:  # noqa: BLE001
        return modes, str(exc)
    assistant = config.get("assistant", {}) if isinstance(config, dict) else {}
    if isinstance(assistant, dict) and assistant.get("enabled"):
        modes.extend(("ask", "translate"))
    return modes, ""


def _performance_number(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, result)


def _assess_performance_mode(mode: str, values: Any) -> dict[str, Any]:
    payload = values if isinstance(values, dict) else {}
    count = max(0, int(payload.get("count", 0) or 0))
    success_rate = min(1.0, _performance_number(payload.get("success_rate", 0.0)))
    latency = payload.get("latency_ms", {})
    latency = latency if isinstance(latency, dict) else {}
    stages = {
        stage: _performance_number(latency.get(stage, {}).get("p95", 0.0))
        for stage in _PERFORMANCE_STAGE_BUDGET_MS
        if isinstance(latency.get(stage), dict)
    }
    bottleneck = max(stages, key=stages.get) if stages else "unknown"
    total_p95 = (
        _performance_number(latency.get("total", {}).get("p95", 0.0))
        if isinstance(latency.get("total"), dict)
        else 0.0
    )
    breaches = [
        {
            "stage": stage,
            "p95_ms": round(p95, 2),
            "budget_ms": budget,
        }
        for stage, budget in _PERFORMANCE_STAGE_BUDGET_MS.items()
        if (p95 := stages.get(stage, 0.0)) > budget
    ]
    total_budget = _PERFORMANCE_TOTAL_BUDGET_MS.get(mode, 5_000.0)
    if total_p95 > total_budget:
        breaches.append(
            {
                "stage": "total",
                "p95_ms": round(total_p95, 2),
                "budget_ms": total_budget,
            }
        )

    if count == 0:
        status = "untested"
    elif count < _PERFORMANCE_SAMPLE_TARGET:
        status = "collecting"
    elif success_rate < _PERFORMANCE_SUCCESS_TARGET or breaches:
        status = "needs_attention"
    else:
        status = "ready"
    return {
        "label": _PERFORMANCE_MODE_LABELS.get(mode, mode),
        "status": status,
        "count": count,
        "sample_target": _PERFORMANCE_SAMPLE_TARGET,
        "remaining": max(0, _PERFORMANCE_SAMPLE_TARGET - count),
        "success_rate": round(success_rate, 4),
        "success_target": _PERFORMANCE_SUCCESS_TARGET,
        "bottleneck": bottleneck,
        "bottleneck_p95_ms": round(stages.get(bottleneck, 0.0), 2),
        "total_p95_ms": round(total_p95, 2),
        "total_budget_ms": total_budget,
        "budget_breaches": breaches,
    }


def collect_performance(
    *,
    required_modes: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Assess persisted numeric timings per enabled mode without starting IBus."""
    summary = load_latency_summary()
    config_error = ""
    if required_modes is None:
        modes, config_error = _configured_performance_modes()
    else:
        modes = []
        for mode in required_modes:
            normalized = str(mode or "").strip().lower()
            if normalized in _PERFORMANCE_MODE_LABELS and normalized not in modes:
                modes.append(normalized)
        if not modes:
            modes = ["normal", "long", "submit"]

    by_mode = summary.get("by_mode", {}) if isinstance(summary, dict) else {}
    by_mode = by_mode if isinstance(by_mode, dict) else {}
    sample_scope = str(summary.get("sample_scope", "unknown"))
    ignored_sample_count = max(0, int(summary.get("ignored_sample_count", 0) or 0))
    mode_assessments = {
        mode: _assess_performance_mode(mode, by_mode.get(mode))
        for mode in modes
    }
    collecting = [
        mode
        for mode, values in mode_assessments.items()
        if values["status"] in {"untested", "collecting"}
    ]
    needs_attention = [
        mode
        for mode, values in mode_assessments.items()
        if values["status"] == "needs_attention"
    ]
    actions: list[str] = []
    if ignored_sample_count:
        actions.append(
            f"已排除 {ignored_sample_count} 条旧版本或无版本统计；请用当前版本重新采样"
        )
    for mode in collecting:
        values = mode_assessments[mode]
        actions.append(f"再完成 {values['remaining']} 次 {values['label']} 的真实会话")
    for mode in needs_attention:
        values = mode_assessments[mode]
        if values["success_rate"] < _PERFORMANCE_SUCCESS_TARGET:
            actions.append(
                f"检查{values['label']}失败结果（成功率 {values['success_rate']:.0%}）"
            )
        if values["budget_breaches"]:
            stages = "、".join(item["stage"] for item in values["budget_breaches"])
            actions.append(f"优化{values['label']}的 {stages} 阶段")

    measured = [
        (mode, values)
        for mode, values in mode_assessments.items()
        if values["bottleneck"] != "unknown"
    ]
    if measured:
        bottleneck_mode, bottleneck_values = max(
            measured,
            key=lambda item: item[1]["bottleneck_p95_ms"],
        )
        bottleneck = bottleneck_values["bottleneck"]
        bottleneck_p95 = bottleneck_values["bottleneck_p95_ms"]
    else:
        bottleneck_mode, bottleneck, bottleneck_p95 = "unknown", "unknown", 0.0

    if collecting:
        status = "collecting"
        message = (
            "旧版本统计已隔离，启用模式的当前版本样本尚未覆盖完整"
            if ignored_sample_count
            else "启用模式的真实样本尚未覆盖完整；不能用总样本数代替分模式验收"
        )
    elif needs_attention:
        status = "needs_attention"
        message = "模式覆盖已完成，但成功率或 p95 延迟超过当前交互预算"
    else:
        status = "ready"
        message = "所有启用模式都达到基础样本量、成功率和 p95 延迟预算"
    assessment = {
        "status": status,
        "message": message,
        "sample_target_per_mode": _PERFORMANCE_SAMPLE_TARGET,
        "sample_scope": sample_scope,
        "runtime_version": str(summary.get("runtime_version", "") or ""),
        "stored_runtime_version": str(summary.get("stored_runtime_version", "") or ""),
        "ignored_sample_count": ignored_sample_count,
        "required_modes": modes,
        "coverage_complete": not collecting,
        "collecting_modes": collecting,
        "needs_attention_modes": needs_attention,
        "mode_assessments": mode_assessments,
        "bottleneck_mode": bottleneck_mode,
        "bottleneck": bottleneck,
        "bottleneck_p95_ms": round(bottleneck_p95, 2),
        "actions": actions,
    }
    if config_error:
        assessment["config_warning"] = config_error
    return {
        "path": str(Path("~/.local/state/vocotype/latency.json").expanduser()),
        "privacy": "仅保存数字耗时、模式和结果标签，不保存语音或识别文字",
        "summary": summary,
        "assessment": assessment,
    }


def format_performance_report(result: Any) -> str:
    """Render the numeric mode assessment as a concise user-facing report."""
    payload = result if isinstance(result, dict) else {}
    assessment = payload.get("assessment", {})
    assessment = assessment if isinstance(assessment, dict) else {}
    status = str(assessment.get("status", "collecting"))
    title = {
        "ready": "语音体验验收：基础指标已达标",
        "needs_attention": "语音体验验收：发现需要优化的模式",
        "collecting": "语音体验验收：正在收集真实样本",
    }.get(status, "语音体验验收：状态未知")
    lines = [title, str(assessment.get("message", "")), ""]
    mode_assessments = assessment.get("mode_assessments", {})
    mode_assessments = mode_assessments if isinstance(mode_assessments, dict) else {}
    required_modes = assessment.get("required_modes", [])
    required_modes = required_modes if isinstance(required_modes, list) else []
    icons = {
        "ready": "✓",
        "needs_attention": "!",
        "collecting": "○",
        "untested": "○",
    }
    for mode in required_modes:
        values = mode_assessments.get(mode, {})
        values = values if isinstance(values, dict) else {}
        mode_status = str(values.get("status", "untested"))
        icon = icons.get(mode_status, "○")
        label = str(values.get("label", _PERFORMANCE_MODE_LABELS.get(mode, mode)))
        count = max(0, int(values.get("count", 0) or 0))
        target = max(1, int(values.get("sample_target", _PERFORMANCE_SAMPLE_TARGET) or 1))
        if count:
            success_rate = _performance_number(values.get("success_rate", 0.0))
            total_p95 = _performance_number(values.get("total_p95_ms", 0.0))
            bottleneck = str(values.get("bottleneck", "unknown"))
            bottleneck_p95 = _performance_number(values.get("bottleneck_p95_ms", 0.0))
            detail = (
                f"{count}/{target} 次 · 成功 {success_rate:.0%} · "
                f"总耗时 p95 {total_p95:.0f}ms · "
                f"主要阶段 {_PERFORMANCE_STAGE_LABELS.get(bottleneck, bottleneck)} "
                f"{bottleneck_p95:.0f}ms"
            )
        else:
            detail = f"0/{target} 次 · 尚无真实会话样本"
        lines.append(f"{icon} {label}：{detail}")

    actions = assessment.get("actions", [])
    actions = actions if isinstance(actions, list) else []
    if actions:
        lines.extend(("", "下一步："))
        lines.extend(f"• {action}" for action in actions)
    warning = str(assessment.get("config_warning", "") or "")
    if warning:
        lines.extend(("", f"配置提醒：{warning}"))
    privacy = str(payload.get("privacy", "") or "")
    if privacy:
        lines.extend(("", f"隐私：{privacy}"))
    return "\n".join(lines).strip()


def upgrade_plan(
    project_dir: str | Path | None = None,
    home: str | Path | None = None,
    python: str | None = None,
    system_component: str | Path | None = None,
) -> dict[str, Any]:
    """Build a no-write preview of a future VoCoType upgrade."""
    home_path = Path(home).expanduser().resolve() if home is not None else Path.home()
    project = (
        Path(project_dir).expanduser().resolve()
        if project_dir is not None
        else Path(__file__).resolve().parents[1]
    )
    return build_upgrade_plan(
        DeploymentPaths(
            project_dir=project,
            install_dir=home_path / ".local" / "share" / "vocotype",
            libexec_dir=home_path / ".local" / "libexec",
            applications_dir=home_path / ".local" / "share" / "applications",
            python=python or sys.executable,
        ),
        system_component=system_component,
    )


def _print_value(value: Any, indent: int = 0) -> None:
    prefix = " " * indent
    if isinstance(value, dict):
        for key, nested in value.items():
            if isinstance(nested, dict):
                print(f"{prefix}{key}:")
                _print_value(nested, indent + 2)
            else:
                print(f"{prefix}{key}: {nested}")
    else:
        print(f"{prefix}{value}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "status",
            "doctor",
            "microphone",
            "asr",
            "asr-benchmark",
            "asr-live-benchmark",
            "benchmark",
            "performance",
            "verify-install",
            "upgrade-plan",
        ),
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument(
        "--duration-ms",
        type=int,
        default=800,
        help="live microphone probe duration (200-3000ms)",
    )
    parser.add_argument(
        "--sample-duration-ms",
        type=int,
        default=5000,
        help="explicit live ASR sample duration (200-15000ms)",
    )
    parser.add_argument("--audio", help="audio file for the explicit ASR benchmark")
    parser.add_argument(
        "--reference",
        help="optional reference text for in-memory CER; never written to disk",
    )
    parser.add_argument(
        "--model-id",
        action="append",
        default=[],
        help="explicit ModelScope ASR model id; may be repeated up to three times",
    )
    parser.add_argument(
        "--include-cached",
        action="store_true",
        help="also compare known models already present in the local cache",
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="explicitly print recognized text (otherwise only length/hash are shown)",
    )
    parser.add_argument("--home", help="override home directory for installation verification")
    parser.add_argument(
        "--system-component",
        help="override the system IBus component path for installation verification",
    )
    parser.add_argument("--project-dir", help="source project directory for upgrade planning")
    parser.add_argument("--python", help="Python path to place in a future launcher")
    args = parser.parse_args(argv)

    if args.command == "status":
        result: Any = collect_status()
    elif args.command == "doctor":
        result = doctor()
    elif args.command == "microphone":
        result = probe_microphone(args.duration_ms)
    elif args.command == "asr":
        result = collect_asr_status()
    elif args.command == "asr-benchmark":
        if not args.audio:
            parser.error("asr-benchmark requires --audio")
        result = run_asr_benchmark(
            args.audio,
            model_ids=args.model_id,
            reference=args.reference,
            include_cached=args.include_cached,
            repeat=args.repeat,
            show_text=args.show_text,
        )
    elif args.command == "asr-live-benchmark":
        result = run_live_asr_benchmark(
            duration_ms=args.sample_duration_ms,
            reference=args.reference,
            model_ids=args.model_id,
            include_cached=args.include_cached or not args.model_id,
            repeat=args.repeat,
            show_text=args.show_text,
        )
    elif args.command == "benchmark":
        result = benchmark_ipc(args.count)
    elif args.command == "performance":
        result = collect_performance()
    elif args.command == "upgrade-plan":
        result = upgrade_plan(
            args.project_dir,
            args.home,
            args.python,
            args.system_component,
        )
    else:
        result = inspect_installation(args.home, args.system_component)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "performance":
        print(format_performance_report(result))
    else:
        _print_value(result)
    if args.command == "doctor":
        return 0 if all(result["checks"].values()) else 1
    if args.command == "verify-install":
        return 0 if result["ok"] else 1
    if args.command in {
        "microphone",
        "asr",
        "asr-benchmark",
        "asr-live-benchmark",
    }:
        return 0 if result.get("ok") else 1
    if args.command == "upgrade-plan":
        return 0 if result["ok"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
