"""Private-session worker used only by :mod:`app.candidate_lab`."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

import gi

gi.require_version("IBus", "1.0")
from gi.repository import GLib, IBus

from app.latency_metrics import LatencyMetrics
from vocotype_version import __version__


LAB_ENGINE_NAME = "vocotype_candidate_lab"
LAB_COMPONENT_NAME = "org.vocotype.IBus.CandidateLab"
RESULT_MARKER = "VOCOTYPE_LAB_RESULT="


def _wait_for_address(path: Path, daemon: subprocess.Popen[Any], timeout: float = 8.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if daemon.poll() is not None:
            raise RuntimeError(f"私有 ibus-daemon 提前退出：{daemon.returncode}")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        address = next(
            (line.partition("=")[2] for line in lines if line.startswith("IBUS_ADDRESS=")),
            "",
        )
        if address.startswith("unix:") and "guid=" in address:
            return address
        time.sleep(0.02)
    raise TimeoutError("私有 IBus 地址未在 8 秒内就绪")


def _bwrap_command(
    *,
    lab_root: Path,
    project_root: Path,
    python: Path,
    environment: dict[str, str],
    argv: list[str],
) -> list[str]:
    command = [
        shutil.which("bwrap") or "bwrap",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/",
        "/",
        "--dev-bind",
        "/dev",
        "/dev",
        "--proc",
        "/proc",
        "--bind",
        str(lab_root),
        str(lab_root),
        "--chdir",
        str(project_root),
        "--clearenv",
    ]
    allowed = {
        "DBUS_SESSION_BUS_ADDRESS",
        "DISPLAY",
        "GDK_BACKEND",
        "GIO_USE_VFS",
        "GSETTINGS_BACKEND",
        "GTK_IM_MODULE",
        "HOME",
        "IBUS_ADDRESS",
        "IBUS_ADDRESS_FILE",
        "IBUS_COMPONENT_PATH",
        "IBUS_USE_PORTAL",
        "LANG",
        "LC_ALL",
        "LOGNAME",
        "NO_AT_BRIDGE",
        "PATH",
        "PIPEWIRE_RUNTIME_DIR",
        "PULSE_SERVER",
        "PYTHONPATH",
        "TMPDIR",
        "USER",
        "VOCOTYPE_ALLOW_MODEL_DOWNLOAD",
        "VOCOTYPE_CANDIDATE_LAB",
        "VOCOTYPE_IBUS_COMPONENT_NAME",
        "VOCOTYPE_IBUS_CONFIG",
        "VOCOTYPE_IBUS_ENGINE_NAME",
        "VOCOTYPE_LAB_WITH_AI",
        "VOCOTYPE_LOG_FILE",
        "VOCOTYPE_OVERLAY_SOCKET",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CURRENT_DESKTOP",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_SESSION_TYPE",
        "XDG_STATE_HOME",
    }
    for name in sorted(allowed):
        value = environment.get(name)
        if value is not None:
            command.extend(("--setenv", name, value))
    command.append(str(python))
    command.extend(argv)
    return command


def _terminate(process: subprocess.Popen[Any] | None, timeout: float = 1.5) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout)


def _write_private_registry(environment: dict[str, str]) -> Path:
    """Create and validate the registry before the private daemon starts.

    Some IBus releases do not reliably refresh a custom ``IBUS_COMPONENT_PATH``
    while the daemon is starting.  The public ``ibus write-cache`` command does
    honour that variable, so build the user cache explicitly and let the daemon
    read the already-validated private copy.
    """

    cache_home = Path(environment["XDG_CACHE_HOME"]).resolve()
    cache_path = cache_home / "ibus" / "bus" / "registry"
    cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    written = subprocess.run(
        ["ibus", "write-cache", f"--file={cache_path}"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if written.returncode != 0 or not cache_path.is_file():
        detail = written.stderr.strip() or written.stdout.strip() or "unknown"
        raise RuntimeError(f"无法生成私有 IBus 注册表：{detail}")
    cache_path.chmod(0o600)
    decoded = subprocess.run(
        ["ibus", "read-cache", f"--file={cache_path}"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if (
        decoded.returncode != 0
        or LAB_COMPONENT_NAME not in decoded.stdout
        or LAB_ENGINE_NAME not in decoded.stdout
    ):
        raise RuntimeError("私有 IBus 注册表未包含候选引擎")
    return cache_path


def _smoke_input_context(
    engine_name: str,
    engine: subprocess.Popen[Any],
    timeout: float = 5.0,
) -> dict[str, Any]:
    IBus.init()
    bus = IBus.Bus()
    if not bus.is_connected():
        raise RuntimeError("smoke 客户端无法连接私有 IBus")
    names = {str(engine.get_name()) for engine in bus.list_engines()}
    context = bus.create_input_context("vocotype-candidate-lab-smoke")
    actual = ""
    committed_buffer = ""
    commits: list[str] = []
    latest_candidates: list[str] = []
    key_latencies_ms: list[float] = []

    def drain(duration: float = 0.03) -> None:
        deadline = time.monotonic() + duration
        main_context = GLib.MainContext.default()
        while time.monotonic() < deadline:
            while main_context.pending():
                main_context.iteration(False)
            time.sleep(0.002)

    def on_commit(_context, text) -> None:
        nonlocal committed_buffer
        value = text.get_text() if text else ""
        commits.append(value)
        committed_buffer += value
        _context.set_surrounding_text(
            IBus.Text.new_from_string(committed_buffer),
            len(committed_buffer),
            len(committed_buffer),
        )

    def on_lookup(_context, table, visible) -> None:
        nonlocal latest_candidates
        if not visible or table is None:
            latest_candidates = []
            return
        count = min(8, int(table.get_number_of_candidates()))
        latest_candidates = [
            table.get_candidate(index).get_text()
            for index in range(count)
        ]

    def send_code(code: str) -> list[str]:
        nonlocal latest_candidates
        latest_candidates = []
        for char in code:
            started = time.perf_counter()
            context.process_key_event(ord(char), 0, 0)
            key_latencies_ms.append((time.perf_counter() - started) * 1000.0)
            drain()
        return list(latest_candidates)

    def clear_composition() -> None:
        context.process_key_event(int(IBus.KEY_Escape), 0, 0)
        drain()
    try:
        context.set_capabilities(
            int(
                IBus.Capabilite.FOCUS
                | IBus.Capabilite.SURROUNDING_TEXT
                | IBus.Capabilite.PREEDIT_TEXT
                | IBus.Capabilite.AUXILIARY_TEXT
                | IBus.Capabilite.LOOKUP_TABLE
                | IBus.Capabilite.SYNC_PROCESS_KEY
            )
        )
        context.connect("commit-text", on_commit)
        context.connect("update-lookup-table", on_lookup)
        context.set_surrounding_text(IBus.Text.new_from_string(""), 0, 0)
        context.focus_in()
        if not bus.set_global_engine(engine_name):
            raise RuntimeError("私有 IBus 拒绝激活候选引擎")
        # IBus implements SetEngine as an asynchronous D-Bus call.  Keep this
        # context alive and service the GLib main context until activation is
        # observable; destroying and recreating it would cancel every attempt.
        context.set_engine(engine_name)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if engine.poll() is not None:
                raise RuntimeError(f"候选引擎提前退出：{engine.returncode}")
            main_context = GLib.MainContext.default()
            while main_context.pending():
                main_context.iteration(False)
            description = context.get_engine()
            actual = str(description.get_name()) if description is not None else ""
            if actual == engine_name:
                break
            time.sleep(0.02)
        if actual == engine_name:
            drain(0.2)
        direct_cuobiezi = send_code("cuobiezi") if actual == engine_name else []
        clear_composition()
        direct_jiushi = send_code("jiushi") if actual == engine_name else []
        clear_composition()
        split_cuobie = send_code("cuobie") if actual == engine_name else []
        if actual == engine_name:
            context.process_key_event(int(IBus.KEY_space), 0, 0)
            drain()
        split_commit = commits[-1] if commits else ""
        split_zi = send_code("zi") if actual == engine_name else []
        if actual == engine_name:
            context.process_key_event(int(IBus.KEY_space), 0, 0)
            drain()
        split_zi_commit = commits[-1] if commits else ""
        clear_composition()

        # Prove that the promotion is contextual rather than a global "字"
        # frequency boost.  The prior selection has taught the disposable
        # userdb that 字 was chosen; after committing 孩, local phrase lookup
        # must still restore 子 as the first candidate for hai + zi.
        context.focus_out()
        drain()
        context.focus_in()
        drain()
        hai_candidates = send_code("hai") if actual == engine_name else []
        if actual == engine_name and "孩" in hai_candidates:
            hai_index = hai_candidates.index("孩")
            context.process_key_event(int(IBus.KEY_1 + hai_index), 0, 0)
            drain()
        hai_commit = commits[-1] if commits else ""
        split_hai_zi = send_code("zi") if actual == engine_name else []
        if actual == engine_name:
            context.process_key_event(int(IBus.KEY_space), 0, 0)
            drain()
        split_hai_zi_commit = commits[-1] if commits else ""
        clear_composition()
    finally:
        context.focus_out()
        context.destroy()
    if actual != engine_name:
        related = sorted(name for name in names if "vocotype" in name.lower())
        raise RuntimeError(
            f"候选输入上下文引擎不匹配：{actual or 'none'}；"
            f"注册表包含目标：{engine_name in names}；相关引擎：{related}"
        )
    ordered_latencies = sorted(key_latencies_ms)
    p95_index = max(0, int(len(ordered_latencies) * 0.95 + 0.999999) - 1)
    latency_summary = {
        "count": len(ordered_latencies),
        "mean": round(sum(ordered_latencies) / len(ordered_latencies), 3)
        if ordered_latencies
        else 0.0,
        "p95": round(ordered_latencies[p95_index], 3) if ordered_latencies else 0.0,
        "max": round(ordered_latencies[-1], 3) if ordered_latencies else 0.0,
    }
    return {
        "input_context_created": True,
        "context_engine": actual,
        "registered_engine_count": len(names),
        "rime_key_latency_ms": latency_summary,
        "rime_probe": {
            "cuobiezi": direct_cuobiezi,
            "jiushi": direct_jiushi,
            "cuobie": split_cuobie,
            "cuobie_commit": split_commit,
            "after_cuobie_zi": split_zi,
            "after_cuobie_zi_commit": split_zi_commit,
            "hai": hai_candidates,
            "hai_commit": hai_commit,
            "after_hai_zi": split_hai_zi,
            "after_hai_zi_commit": split_hai_zi_commit,
        },
    }


def _wait_for_candidate_context(
    engine_name: str,
    engine: subprocess.Popen[Any],
    timeout: float = 5.0,
) -> dict[str, Any]:
    try:
        return _smoke_input_context(engine_name, engine, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise TimeoutError(f"无法创建候选输入上下文：{exc}") from exc


def _validate_rime_probe(smoke: dict[str, Any]) -> None:
    """Turn the representative typing probes into a real acceptance gate."""

    probe = smoke.get("rime_probe", {})
    first_expected = {
        "cuobiezi": "错别字",
        "jiushi": "就是",
        "after_cuobie_zi": "字",
        "after_hai_zi": "子",
    }
    failures: list[str] = []
    for name, expected in first_expected.items():
        candidates = probe.get(name, [])
        actual = candidates[0] if isinstance(candidates, list) and candidates else ""
        if actual != expected:
            failures.append(f"{name}.first={actual or 'empty'}")
    exact_expected = {
        "cuobie_commit": "错别",
        "after_cuobie_zi_commit": "字",
        "hai_commit": "孩",
        "after_hai_zi_commit": "子",
    }
    for name, expected in exact_expected.items():
        actual = str(probe.get(name, "") or "")
        if actual != expected:
            failures.append(f"{name}={actual or 'empty'}")
    if failures:
        raise RuntimeError("Rime 候选验收失败：" + ", ".join(failures))


def _wait_ready(process: subprocess.Popen[str], timeout: float = 5.0) -> None:
    if process.stdout is None:
        raise RuntimeError("Overlay stdout 不可读")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"实验室 Overlay 提前退出：{process.returncode}")
        readable, _, _ = select.select([process.stdout], [], [], 0.05)
        if readable and process.stdout.readline().strip() == "READY":
            return
    raise TimeoutError("实验室 Overlay 未在 5 秒内就绪")


def _request_overlay_exit(path: Path) -> None:
    if not path.exists():
        return
    sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sender.sendto(b'{"command":"exit"}', str(path))
    except OSError:
        pass
    finally:
        sender.close()


def run_session(
    *,
    mode: str,
    lab_root: Path,
    project_root: Path,
    python: Path,
) -> dict[str, Any]:
    runtime = Path(os.environ["XDG_RUNTIME_DIR"]).resolve()
    address_file = Path(os.environ["IBUS_ADDRESS_FILE"]).resolve()
    ibus_socket = runtime / "ibus.sock"
    overlay_socket = Path(os.environ["VOCOTYPE_OVERLAY_SOCKET"]).resolve()
    private_environment_paths = {
        "HOME",
        "IBUS_ADDRESS_FILE",
        "IBUS_COMPONENT_PATH",
        "TMPDIR",
        "VOCOTYPE_IBUS_CONFIG",
        "VOCOTYPE_LOG_FILE",
        "VOCOTYPE_OVERLAY_SOCKET",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_STATE_HOME",
    }
    for name in private_environment_paths:
        value = os.environ.get(name, "").strip()
        candidate = Path(value).resolve() if value else None
        if candidate is None or (
            candidate != lab_root and lab_root not in candidate.parents
        ):
            raise ValueError(f"实验室路径越过临时根目录：{name}")

    daemon_log = (lab_root / "state" / "ibus-daemon.log").open("w", encoding="utf-8")
    engine_log = (lab_root / "state" / "candidate-engine.stderr").open(
        "w", encoding="utf-8"
    )
    overlay_log = (lab_root / "state" / "candidate-overlay.stderr").open(
        "w", encoding="utf-8"
    )
    daemon: subprocess.Popen[Any] | None = None
    engine: subprocess.Popen[Any] | None = None
    overlay: subprocess.Popen[str] | None = None
    try:
        environment = os.environ.copy()
        environment.setdefault("PATH", os.environ.get("PATH", "/usr/bin:/bin"))
        environment.setdefault("LANG", os.environ.get("LANG", "C.UTF-8"))
        registry_cache = _write_private_registry(environment)
        daemon = subprocess.Popen(
            [
                "ibus-daemon",
                "--single",
                "--panel=disable",
                "--emoji-extension=disable",
                "--config=disable",
                "--cache=auto",
                f"--address=unix:path={ibus_socket}",
            ],
            stdout=daemon_log,
            stderr=subprocess.STDOUT,
            env=os.environ.copy(),
        )
        private_address = _wait_for_address(address_file, daemon)
        environment["IBUS_ADDRESS"] = private_address
        environment["GDK_BACKEND"] = "x11"
        environment["PIPEWIRE_RUNTIME_DIR"] = os.environ.get(
            "VOCOTYPE_DESKTOP_RUNTIME_DIR",
            f"/run/user/{os.getuid()}",
        )
        environment["PULSE_SERVER"] = os.environ.get(
            "PULSE_SERVER",
            f"unix:/run/user/{os.getuid()}/pulse/native",
        )

        engine = subprocess.Popen(
            _bwrap_command(
                lab_root=lab_root,
                project_root=project_root,
                python=python,
                environment=environment,
                argv=[str(project_root / "ibus" / "main.py"), "--ibus"],
            ),
            stdout=engine_log,
            stderr=engine_log,
            text=True,
        )
        os.environ["IBUS_ADDRESS"] = private_address
        smoke = _wait_for_candidate_context(LAB_ENGINE_NAME, engine)
        _validate_rime_probe(smoke)
        production_address = os.environ.get("VOCOTYPE_PRODUCTION_IBUS_ADDRESS", "")
        result: dict[str, Any] = {
            "ok": True,
            "mode": mode,
            "engine_name": LAB_ENGINE_NAME,
            "component_name": os.environ.get("VOCOTYPE_IBUS_COMPONENT_NAME", ""),
            "engine_registered": True,
            "private_registry_validated": registry_cache.is_file(),
            **smoke,
            "private_address_has_guid": "guid=" in private_address,
            "private_address_differs_from_production": bool(
                production_address and production_address != private_address
            ),
            "filesystem_sandbox": "bubblewrap_read_only_root",
            "model_download_allowed": False,
            "desktop_registration_performed": False,
            "desktop_restart_performed": False,
            "desktop_input_source_switched": False,
            "microphone_opened": False,
        }
        if mode == "launch":
            overlay = subprocess.Popen(
                _bwrap_command(
                    lab_root=lab_root,
                    project_root=project_root,
                    python=python,
                    environment=environment,
                    argv=[
                        str(project_root / "ibus" / "status_overlay_service.py"),
                        "--socket",
                        str(overlay_socket),
                    ],
                ),
                stdout=subprocess.PIPE,
                stderr=overlay_log,
                text=True,
            )
            _wait_ready(overlay)
            subprocess.run(
                ["ibus", "engine", LAB_ENGINE_NAME],
                env=environment,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=True,
            )
            editor = subprocess.run(
                _bwrap_command(
                    lab_root=lab_root,
                    project_root=project_root,
                    python=python,
                    environment=environment,
                    argv=[
                        "-m",
                        "app.candidate_lab_editor",
                        "--engine",
                        LAB_ENGINE_NAME,
                        "--assistant-enabled",
                        os.environ.get("VOCOTYPE_LAB_WITH_AI", "0"),
                    ],
                ),
                text=True,
                check=False,
            )
            if editor.returncode != 0:
                raise RuntimeError(f"候选测试输入框退出码：{editor.returncode}")
            latency_path = Path(os.environ["HOME"]) / ".local/state/vocotype/latency.json"
            summary = LatencyMetrics(latency_path, runtime_version=__version__).summary()
            result.update(
                {
                    "interactive_editor_closed": True,
                    "microphone_opened": bool(summary.get("count", 0)),
                    "numeric_session_summary": summary,
                }
            )
        return result
    finally:
        _request_overlay_exit(overlay_socket)
        _terminate(overlay)
        _terminate(engine)
        _terminate(daemon)
        daemon_log.close()
        engine_log.close()
        overlay_log.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("smoke", "launch"), required=True)
    parser.add_argument("--lab-root", required=True)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--python", required=True)
    args = parser.parse_args(argv)
    lab_root = Path(args.lab_root).resolve()
    try:
        result = run_session(
            mode=args.mode,
            lab_root=lab_root,
            project_root=Path(args.project_root).resolve(),
            # Keep the virtual-environment launcher path. Resolving its
            # symlink to /usr/bin/python would silently lose the candidate's
            # PyGObject/FunASR dependencies inside the filesystem sandbox.
            python=Path(args.python).absolute(),
        )
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "mode": args.mode, "error": str(exc)}
        log_tail: dict[str, list[str]] = {}
        for name in ("candidate-engine.stderr", "ibus-daemon.log"):
            path = lab_root / "state" / name
            try:
                log_tail[name] = path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()[-20:]
            except OSError:
                continue
        if log_tail:
            result["log_tail"] = log_tail
    print(RESULT_MARKER + json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
