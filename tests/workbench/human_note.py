"""Single-use Mac owner confirmation exercise. Requires a human at the Mac.

Never provides approval. Launches the candidate's unchanged, signed helper
via the normal Owner API. Only two attempts at this one local fixture note
are eligible. No display capture, live workspaces, actual models or peers.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from unittest.mock import patch

from collab import owner_mail, owner_runner, owner_store, owner_view, projects, registry
from collab.overlay import owner_api
from collab.overlay.server import OverlayServer
from collab.peer_model import CODEX
from collab.test_peer_direct import target

TEXT = "这是一条临时验收留言。库存 A 为 11，B 为 10。无需回复或执行。"
NAME = "Collab 2.0 临时验收"
TITLE = "本机留言核对"
HELPER = "macos/build/Collab Preview.app/Contents/Helpers/CollabConsent"


def main():
    if sys.platform!="darwin" or not __debug__:
        raise SystemExit("Needs macOS and enabled assertions")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="collab-owner-note-") as folder, contextlib.ExitStack() as stack:
        root=Path(folder).resolve()
        os.environ.update(HOME=str(root),TMPDIR=str(root),COLLAB_ROOT=str(root),COLLAB_CODEX_PROBE="0",
                          COLLAB_AGY_LIVE_QUOTA_DISABLE="1")
        source=Path(__file__).resolve().parents[2]/HELPER
        dest=root/HELPER
        dest.parent.mkdir(parents=True)
        shutil.copy2(source,dest)
        assert source.read_bytes()==dest.read_bytes()
        registry.read(root)
        projects.update_project(root,"default",name=NAME)
        stack.enter_context(patch.object(owner_runner,"targets",return_value=[target(CODEX,model="合成执行者")]))
        runner=stack.enter_context(patch.object(owner_runner,"run",side_effect=AssertionError("note must not execute")))
        server=stack.enter_context(OverlayServer(root,0,quiet=True))
        owner=server.owner=owner_api.Owner(root)
        owner.start()
        stack.callback(owner.close)
        real_verify=owner_api.verify
        decisions=[]
        prompts=set()
        # The test step is part of the reviewed heading before the ticket is
        # created. It never changes the actual message, audience, or decision.
        prepare=owner_api.owner_actions.prepare
        steps=("第 1 步 / 2 · 本次请点「拒绝」","第 2 步 / 2 · 核对无误后请点「验证并允许」")
        def staged(*args,**kwargs):
            ready=prepare(*args,**kwargs)
            assert ready["title"]=="发送留言"
            heading=steps[int(decisions[:1]==["denied"])]
            return dict(ready,title=heading+" · "+ready["title"])
        stack.enter_context(patch.object(owner_api.owner_actions,"prepare",staged))
        def bounded(path,item,aborted):
            body=item["body"]
            if (path!=root or len(prompts)>=2 or item["title"]!=steps[len(prompts)]+" · 发送留言" or item["id"] in prompts
                    or not all(x in body for x in ("目标设备　本机","执行者　codex",NAME, "不消耗模型额度",
                                                  "标题　"+TITLE, "\n正文\n"+TEXT+"\n\n核对编号　"))):
                return "unavailable"
            prompts.add(item["id"])
            print("NATIVE requested",len(prompts),"new permit",file=sys.stderr,flush=True)
            verdict=real_verify(root,item,aborted)
            print("NATIVE returned",verdict,file=sys.stderr,flush=True)
            decisions.append(verdict)
            return verdict
        stack.enter_context(patch.object(owner_api,"verify",bounded))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        stack.callback(server.shutdown)
        port=server.server_address[1]
        print(json.dumps(dict(url="http://127.0.0.1:%d"%port,body=TEXT,title=TITLE,project=NAME,
                              helper=hashlib.sha256(source.read_bytes()).hexdigest())),flush=True)
        request=None
        for line in sys.stdin:
            command=line.strip()
            rows=owner_view.messages(root,"default")["rows"]
            if command=="read":
                assert decisions==["denied","approved"] and len(prompts)==2 and len(rows)==1
                msg=rows[0]
                request=msg["id"]
                assert msg["status"]=="received" and msg["agent"]=="codex" and not msg["seen"]
                try:
                    owner_mail.read(root,"default","agy","local",request)
                except PermissionError:
                    pass
                else:
                    raise AssertionError("read by other participant")
                assert not owner_store.fetch(root,"local",request)["seen"]
                assert owner_mail.read(root,"default","codex","local",request)["body"]==TEXT
            else:
                assert command=="report"
            runner.assert_not_called()
            print(json.dumps(dict(decisions=decisions,receipts=len(rows),request=request,
                                  launches=runner.call_count)),flush=True)


if __name__=="__main__":
    main()
