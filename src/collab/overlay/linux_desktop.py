"""Optional Linux desktop launcher. Only signal a GUI belonging to this workspace."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import signal
import subprocess
import time


def desktop_pid(root: Path) -> int:
    try:
        pid = int((root / ".collab_overlay_app.pid").read_text().strip())
        if pid <= 1:
            return 0
        proc = Path("/proc") / str(pid)
        args = (proc / "cmdline").read_bytes().split(b"\0")
        if (proc.stat().st_uid == os.geteuid() and len(args) > 1
                and args[1] == os.fsencode(root / "linux/collab_overlay.py")
                and Path(os.fsdecode(args[0])).name.startswith("python")):
            return pid
    except (ValueError, OSError):
        pass
    return 0


def stop(root: Path) -> None:
    pid = desktop_pid(root)
    if pid:
        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
            # A collected user service exits with this GUI. Never stop a global unit by name.
            deadline = time.monotonic() + 3
            while desktop_pid(root) == pid and time.monotonic() < deadline:
                time.sleep(.05)


def start(root: Path, port: int) -> str:
    launcher = root / "linux/collab-overlay"
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        return ""
    pid = desktop_pid(root)
    if pid:
        with suppress(OSError):
            os.kill(pid, signal.SIGUSR1)
            return str(launcher)
    env = os.environ.copy()
    if not env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY"):
        if not Path("/tmp/.X11-unix/X0").is_socket():
            return ""
        env["DISPLAY"] = ":0"
    env.update(COLLAB_ROOT=str(root), COLLAB_OVERLAY_PORT=str(port))
    env.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
    if port == 18892:
        env["COLLAB_PEER_PREVIEW"] = "1"
    run = "/usr/bin/systemd-run"
    if os.access(run, os.X_OK) and env.get("XDG_RUNTIME_DIR"):
        unit = "collab-overlay" if port == 18790 else "collab-overlay-" + str(port)
        names = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "HOME", "COLLAB_ROOT", "COLLAB_OVERLAY_PORT",
                 "WEBKIT_DISABLE_DMABUF_RENDERER", "COLLAB_PEER_PREVIEW")
        args = [run, "--user", "--unit=" + unit, "--collect"]
        args.extend("--setenv=" + k + "=" + env[k] for k in names if env.get(k))
        with suppress(OSError, subprocess.TimeoutExpired):
            if subprocess.run([*args, str(launcher)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
                return str(launcher)
    with suppress(OSError), (root / ".collab_overlay_app.log").open("a", encoding="utf-8") as log:
        subprocess.Popen([str(launcher)], cwd=root, env=env, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True)
        return str(launcher)
    return ""
