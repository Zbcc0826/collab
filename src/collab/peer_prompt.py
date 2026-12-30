"""A GUI-only, process-bound owner prompt. No web routes, persisted bearer token or shared callback."""
from __future__ import annotations

import contextlib
import json
import os
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from collab import peer_consent, peer_worker


def _launch(store, item):
    env = {k: os.environ[k] for k in ("HOME", "LANG", "LC_ALL", "USER", "LOGNAME", "TMPDIR",
           "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "DISPLAY", "XAUTHORITY",
           "DBUS_SESSION_BUS_ADDRESS") if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    if sys.platform == "darwin":
        build = store.root / "macos/build"
        apps = ("CollabOverlay.app", "Collab Devices.app", "Collab Preview.app")
        helper = next((build / app / "Contents/Helpers/CollabConsent" for app in apps
                       if (build / app / "Contents/Helpers/CollabConsent").is_file()), None)
        if helper is None:
            raise ValueError("本机缺少原生授权组件")
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(helper)], env=env,
                       capture_output=True, check=True, timeout=8)
        command = [str(helper)]
    elif sys.platform == "linux":
        command = ["/usr/bin/python3", "-I", "-B", str(store.root / "linux/collab_consent.py")]
    else:
        raise ValueError("本机不支持原生授权")
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                            stderr=subprocess.DEVNULL, env=env, start_new_session=True)


def _audit(store, rid, event):
    with store.tx() as db:
        if event == "shown":
            db.execute("UPDATE permits SET shown_at=?,closed_at=NULL,close_reason=NULL WHERE id=?", (time.time(), rid))
        else:
            db.execute("UPDATE permits SET closed_at=?,close_reason=? WHERE id=?", (time.time(), event, rid))


def _close(proc):
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=2)
    proc.stdin.close()
    proc.stdout.close()


def prompt(store, item, stop):
    rid = item["id"]
    reason = "unavailable"
    proc = None
    try:
        proc = _launch(store, item)
        proc.stdin.write(json.dumps(item, ensure_ascii=False).encode())
        proc.stdin.close()
        seen = False
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while not stop.is_set():
                if not sel.select(.6):
                    if peer_consent.pending(store, rid) != item:
                        reason = "withdrawn"
                        return
                    continue
                line = proc.stdout.readline(128).decode("ascii", "replace").strip()
                if line == "shown" and not seen:
                    seen = True
                    _audit(store, rid, "shown")
                    continue
                if seen and line in ("approved " + rid, "denied " + rid) and proc.wait(timeout=3) == 0:
                    if peer_consent.pending(store, rid) != item:
                        reason = "withdrawn"
                        return
                    decision = line.split()[0]
                    peer_consent._vote(store, rid, decision)
                    reason = decision
                    return
                reason = "later" if seen else "unavailable"
                return
            reason = "shutdown"
    finally:
        if proc is not None:
            _close(proc)
        _audit(store, rid, reason)
        if reason in ("later", "unavailable"):
            peer_consent.snooze(store, rid)


def supervisor(store, stop):
    with peer_worker.exclusive(store, "prompt.lock") as held:
        if not held:
            return
        while not stop.is_set():
            try:
                with store.tx(False) as db:
                    work = db.execute("SELECT 1 FROM permits WHERE "
                                      "(state='pending' AND ready=1 AND expires>? AND snooze<=?) OR "
                                      "(kind='export' AND state='approved' AND origin=? AND exported=0) LIMIT 1",
                                      (time.time(), time.time(), store.id)).fetchone()
                if work:
                    peer_consent.publish_approved(store)
                    item = peer_consent.pending(store)
                    if item:
                        prompt(store, item, stop)
            except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError):
                stop.wait(2)
            stop.wait(1)
