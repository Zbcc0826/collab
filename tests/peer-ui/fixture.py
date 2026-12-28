"""Two isolated HTTP overlays plus one offline namesake. No SSH account or model required."""
from __future__ import annotations

import json
import os
import secrets
import sys
import tempfile
import threading
from pathlib import Path

from collab.overlay.server import OverlayServer
from collab.peer_model import CURSOR, FILE, challenge, cursor_files
from collab.peer_store import Store
from collab.peer_worker import exclusive, work_one


def pair(a, b):
    key = secrets.token_bytes(32)
    actions = [FILE, CURSOR]
    a.pair(b.id, b.node["label"], key, actions, actions)
    b.pair(a.id, a.node["label"], key, actions, actions)


def reply(_store, plan, _cancelled):
    return cursor_files(plan, challenge(plan)[1])


def exchange(a, b, stop):
    with exclusive(a, "executor.lock"), exclusive(b, "executor.lock"):
        while not stop.is_set():
            a.incoming(b.id, b.outgoing(a.id))
            b.incoming(a.id, a.outgoing(b.id))
            for store in (a, b):
                work_one(store, ask_fn=reply)
            stop.wait(0.1)


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return "http://127.0.0.1:" + str(server.server_address[1]) + "/?desktop=1"


def main():
    with tempfile.TemporaryDirectory() as home:
        os.environ.update(HOME=home, COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1",
                          COLLAB_CODEX_SESSIONS_DIR=str(Path(home)/"none"))
        def node(label, uid=None):
            folder = Path(tempfile.mkdtemp(dir=home))
            return Store.init(folder, label, "default", cursor=True, uid=uid)

        a = node("工作电脑")
        b = node("同名节点", a.node["uid"])
        c = node("同名节点", a.node["uid"])
        pair(a, b)
        pair(a, c)
        stop = threading.Event()
        with OverlayServer(a.root, 0, quiet=True) as left, OverlayServer(b.root, 0, quiet=True) as right:
            wire = threading.Thread(target=exchange, args=(a,b,stop), daemon=True)
            wire.start()
            data = dict(a=serve(left), b=serve(right), remote=b.id, third=c.id)
            try:
                print(json.dumps(data), flush=True)
                sys.stdin.readline()
            finally:
                stop.set()
                wire.join(3)
                left.shutdown()
                right.shutdown()


if __name__ == "__main__":
    main()
