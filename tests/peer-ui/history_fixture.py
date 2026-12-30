"""Disposable local HUD history, with synthetic peer timestamps and no transport or executor."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fixture import pair, serve
from collab import projects
from collab._test_vault import install
from collab.overlay.history import WEEK
from collab.overlay.server import OverlayServer
from collab.peer_model import FILE
from collab.peer_store import Store
from collab.test_overlay_history import write


def main():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        install(str(home / "vault"))
        os.environ.update(HOME=temporary, COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1",
                          COLLAB_CODEX_SESSIONS_DIR=str(home/"none"))
        root = home / "local"
        root.mkdir()
        peer = home / "peer"
        peer.mkdir()
        local = Store.init(root, "工作电脑", "default")
        other = Store.init(peer, "合成测试机", "default", uid=local.node["uid"])
        pair(local, other)
        old = projects.create_project(root, "以前的项目")["id"]
        now = int(time.time())
        for n in range(31):
            recent = n >= 23
            stamp = (now - 1800 if recent else now - WEEK - 7200) + 30*n
            # Every card owns two messages. They must never take two pagination slots.
            call = "card-%02d" % n
            title = ("本周" if recent else "上周") + " · 本机交付 %02d" % n
            write(root, call, stamp, subject=title, body="验证分组与滚动位置")
            write(root, "report-%02d" % n, stamp+2, kind="report", subject="交付回执 %02d" % n,
                  report=dict(target_id=call, status="done", summary="核对完成"))
            with patch("collab.peer_model.time.time_ns", return_value=(stamp+15)*10**9):
                local.post(other.id, ("本周" if recent else "上周") + " · 跨设备校验 %02d" % n,
                           FILE, b"offline", sender="codex")
        for i in range(4):
            write(root, f"archive-{i}", now-2*WEEK+i, project=old, subject=f"仅历史 · 资料 {i}")
        with OverlayServer(root, 0, quiet=True) as server:
            try:
                print(json.dumps(dict(url=serve(server), old=old)), flush=True)
                for raw in sys.stdin:
                    if raw.strip() == "arrive":
                        write(root, "arrival", time.time(), subject="阅读历史时收到的新单")
                        print("arrived", flush=True)
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
