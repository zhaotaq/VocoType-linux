"""IPC helpers shared by the optional Overlay v2 client and service.

The input method sends small datagrams to a user-owned Unix socket.  There is
no request/reply handshake in the hot path: a missing or unhealthy service is
detected from the non-blocking send error and the caller falls back to the
desktop notification path.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


SOCKET_BASENAME = "vocotype-overlay-v2.sock"
SOCKET_MAX_BYTES = 4096


def resolve_overlay_socket(path: str | None = None) -> Path:
    """Return the per-user Overlay v2 socket path."""

    if path:
        return Path(os.path.expanduser(path)).absolute()

    environment_path = os.environ.get("VOCOTYPE_OVERLAY_SOCKET", "").strip()
    if environment_path:
        return Path(os.path.expanduser(environment_path)).absolute()

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir).absolute() / SOCKET_BASENAME

    # systemd user services expose the same directory as %t even when a
    # stripped-down client environment forgot to export XDG_RUNTIME_DIR.
    systemd_runtime = Path(f"/run/user/{os.getuid()}")
    if systemd_runtime.is_dir():
        return systemd_runtime / SOCKET_BASENAME

    # A private UID directory is the safe fallback when a desktop runtime
    # directory is not exported (for example in a minimal test session).
    return Path("/tmp") / f"vocotype-{os.getuid()}" / SOCKET_BASENAME


def ensure_private_socket_dir(socket_path: Path) -> Path:
    """Create and verify the private parent directory used by the service."""

    parent = socket_path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        parent.chmod(0o700)
    except OSError:
        pass
    mode = stat.S_IMODE(parent.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"overlay IPC directory is not private: {parent}")
    if parent.stat().st_uid != os.getuid():
        raise PermissionError(f"overlay IPC directory has the wrong owner: {parent}")
    return parent


def remove_owned_socket(socket_path: Path) -> None:
    """Remove only an existing socket owned by this user."""

    try:
        info = socket_path.lstat()
    except FileNotFoundError:
        return
    if info.st_uid != os.getuid() or not stat.S_ISSOCK(info.st_mode):
        raise PermissionError(f"refusing to remove non-owned overlay path: {socket_path}")
    socket_path.unlink()
