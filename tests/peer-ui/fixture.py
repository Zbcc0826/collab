"""Two isolated HTTP overlays plus one offline namesake. No SSH account or model required."""
from __future__ import annotations

import json
from datetime import datetime, timezone
import os
import secrets
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from collab._test_vault import seed_pair
from collab import schema
from collab.mcp_server import CollabMCPServer
from collab.overlay.server import OverlayServer
from collab.peer_model import CURSOR, FILE, TASK, RENDER, VERIFY, PROJECTS, challenge, cursor_files
from collab.peer_store import Store
from collab.peer_worker import exclusive, work_one


def pair(a, b):
    key = secrets.token_bytes(32)
    actions = [FILE, CURSOR, TASK, RENDER, VERIFY, *PROJECTS]
    seed_pair(a, b.id, b.node["label"], key, actions, actions)
    seed_pair(b, a.id, a.node["label"], key, actions, actions)


def reply(_store, plan, _cancelled):
    return cursor_files(plan, challenge(plan)[1])


def mock_task(_store, plan, content, _cancelled):
    from collab import peer_tasks
    data = peer_tasks.parse(content)
    return peer_tasks.output(plan, content, '{"A":11,"B":10,"total":21}\n' if '修改意见' in data['prompt']
                             else '{"A":11,"B":10}\n')


def mock_project(_store, _plan, data, _cancelled):
    total = "21" if json.loads(data)["prompt"] == "求和" else "20"
    return json.dumps({"changes": {"a.txt":"11", "sum.txt":total, "old.txt":None}})


def mock_checks(_data, changes, _cancelled):
    ok = changes["sum.txt"] == "21"
    return [dict(file=path, runner=name, state="passed" if ok else "failed", total=1,
                 passed=int(ok), failed=int(not ok), skipped=0)
            for path, name in [("sum.test.js","node"), ("test_sum.py","unittest")]]


def exchange(a, b, stop):
    with exclusive(a, "executor.lock"), exclusive(b, "executor.lock"):
        local = None
        while not stop.is_set():
            a.incoming(b.id, b.outgoing(a.id))
            b.incoming(a.id, a.outgoing(b.id))
            if not local and a.dashboard()["jobs"]:
                (a.root/"local.md").write_text("隔离的界面样例")
                local = schema.post_message(a.root,dict(v=1, kind="call", project="default", subject="本机对照",
                    **{"from":"gemini","to":"codex"}, call=dict(cli="codex", cwd=str(a.root),
                    input_path=str(a.root/"local.md"),output_path=str(a.root/"local-result.txt"))))
                path, job = schema.find_message(a.root,local["id"])
                job["created_at"] = datetime.now(timezone.utc).isoformat()
                schema.write_message(path,job)
            for store in (a, b):
                with patch("collab.peer_checks.run", mock_checks):
                    work_one(store, ask_fn=reply, task_fn=mock_task, project_fn=mock_project)
            stop.wait(0.1)


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return "http://127.0.0.1:" + str(server.server_address[1]) + "/?desktop=1"


def main():
    with tempfile.TemporaryDirectory() as home:
        from collab._test_vault import install
        install(str(Path(home) / "test-vault"))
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
            data = dict(a=serve(left), b=serve(right), local=a.id, remote=b.id, third=c.id)
            try:
                print(json.dumps(data), flush=True)
                clients = {side: CollabMCPServer(node.root, default_agent="codex") for side, node in (("a",a),("b",b))}
                for raw in sys.stdin:
                    packet = json.loads(raw)
                    answer = clients[packet["side"]].call_tool("collab_"+packet["op"], packet["args"])
                    print(json.dumps(answer), flush=True)
            finally:
                stop.set()
                wire.join(3)
                left.shutdown()
                right.shutdown()


if __name__ == "__main__":
    main()
