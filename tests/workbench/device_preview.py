"""Disposable node for the opt-in two-device exercise. No live profiles or model processes.

All input comes from the paired test driver on stdin. The only work is the
fixed fixture below. No HTTP or environment switch enables test approval
in Collab. This module is outside the installed package.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
PREVIEW = r"collab-v2-preview-[0-9]{8}-[a-zA-Z0-9]{8}"
LABELS = {"mac":"Mac · 合成工作台","linux":"Linux · 合成工作台"}
DATA = b"Collab v1 file fixture\nSKU A: 11\nSKU B: 10\n"
INPUT = {"inventory.py":"def total(a,b):\n    return 0\n","obsolete.txt":"old\n",
         "test_count.py":"import unittest\nfrom inventory import total\n"
                          "class Counts(unittest.TestCase):\n"
                          "    def test_total(self):\n        self.assertEqual(total(11,10),21)\n",
         "count.test.js":"const test=require('node:test');const assert=require('node:assert/strict');\n"
                         "test('total',()=>assert.equal(require('./inventory.js')(11,10),21));\n"}
CHANGES = {"inventory.py":"def total(a,b):\n    return a+b\n","obsolete.txt":None,
           "inventory.js":"module.exports=(a,b)=>a+b;\n"}
MANIFEST = dict(files=[], writable=list(CHANGES), tests=["test_count.py","count.test.js"], criteria="库存合计 21。")
BODY = "核对库存合计，A 为 11，B 为 10。"
MODES = {1:"note",2:"task",3:"question",4:"task"}
# Only inside a temporary node. The pinned peer_link.dial invokes the
# actual peer_link.serve in the selected source tree.
SERVE = '''from pathlib import Path
import os,sys
root=Path(__file__).resolve().parents[1]
if root != Path.cwd() or sys.argv[1:4] != ["peer","serve","--peer"] or len(sys.argv)!=5:
    raise SystemExit(2)
home=root.parent
os.environ.clear()
os.environ.update(HOME=str(home),PATH="/usr/bin:/bin",COLLAB_ROOT=str(root),LANG="C.UTF-8",
                  COLLAB_DIRECT_V2=direct, TMPDIR=str(home))
sys.path.insert(0,src)
from collab import _test_vault, peer_link
from collab.peer_store import Store
_test_vault.install(home/"test-vault")
peer_link.serve(Store(root),sys.argv[4])
'''


def git(folder, *args):
    return subprocess.check_output(["git","-c","user.name=Fixture","-c","user.email=test@example.invalid",
                                    "-c","core.hooksPath=/dev/null", *args], cwd=folder, timeout=10,
                                   stderr=subprocess.PIPE,text=True).strip()

def prepare_home(home, source, role):
    node = shutil.which("node")
    if not node or not os.access(node, os.X_OK):
        node = str(Path.home()/".local/bin/node")
    os.environ.clear()
    os.environ.update(HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin", GIT_CONFIG_NOSYSTEM="1",
                      GIT_CONFIG_GLOBAL=os.devnull, TMPDIR=str(home), COLLAB_CODEX_PROBE="0",
                      COLLAB_AGY_LIVE_QUOTA_DISABLE="1", COLLAB_ROOT=str(home/"app"), PYTHONDONTWRITEBYTECODE="1",
                      LANG="en_US.UTF-8" if role=="mac" else "C.UTF-8")
    if Path(node).is_file():
        (home/".local/bin").mkdir(parents=True)
        (home/".local/bin/node").symlink_to(Path(node).resolve())
    tempfile.tempdir = str(home)
    sys.path.insert(0, str(source/"src"))


class Preview:
    def __init__(self, home, source, role, stack):
        from collab import __version__, _test_vault, peer_model as model, projects, registry
        from collab.peer_store import Store
        assert __version__.startswith(("1.0.","2.0."))
        self.version = __version__
        self.direct = __version__.startswith("2.")
        self.home, self.role, self.stack = home, role, stack
        self.stop = threading.Event()
        self.dialer = None
        self.root = home/"app"
        (self.root/"bin").mkdir(parents=True)
        stack.callback(_test_vault.install(home/"test-vault").stop)
        startup = "import os\ndirect=os.environ.get('COLLAB_DIRECT_V2','')\nsrc="+repr(str(source/"src"))+"\n"
        (self.root/"bin/collab").write_text(startup+SERVE)
        registry.read(self.root)
        self.repo=home/"repo"
        self.repo.mkdir()
        git(self.repo, "init", "--template=", "-b", "main", ".")
        for name, text in INPUT.items():
            (self.repo/name).write_text(text)
        git(self.repo,"add","--",*INPUT)
        git(self.repo,"commit","-m","Synthetic inventory")
        projects.update_project(self.root,"default",name="双向样例",cwd=str(self.repo))
        (self.root/"projects/default").mkdir(parents=True,exist_ok=True)
        registry.write_json(self.root/"projects/default/workbench-trees.json",dict(repo_root=str(self.repo),target_ref="main"))
        self.store=Store.init(self.root,LABELS[role],"default",cursor=True,uid="p-"+"2"*28)
        self.grant=model.CODEX if role=="mac" else model.LINUX_PROJECT
        self.target=model.LINUX_PROJECT if role=="mac" else model.CODEX
        self.actor=model.ACTORS[self.target]
        self.calls=[]
        self.auth=0
        self.peer=None
        self.file_ref=None
        self.sent={}
        self.owner=None

    def pair(self, peer, sample, host="", directory=""):
        from collab import _test_vault, peer_model as model
        assert self.peer is None
        other = "mac" if self.role=="linux" else "linux"
        if host:
            assert self.role=="mac" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}",host)
            assert re.fullmatch(PREVIEW+r"/nodes/probe-[A-Za-z0-9_-]+/app",directory)
        else:
            assert self.role=="linux" and not directory
        self.peer=peer
        _test_vault.seed_pair(self.store,peer,LABELS[other],bytes.fromhex(sample),[model.FILE,self.target],
                              [model.FILE,self.grant],host or None,directory or None)
        if self.direct:
            from collab import owner_runner
            from collab.test_peer_direct import target
            from collab.overlay import owner_api
            self.stack.enter_context(patch.object(owner_runner,"targets",return_value=[target(self.grant)]))
            self.stack.enter_context(patch.object(owner_runner,"run",side_effect=self.fake))
            self.stack.enter_context(patch.object(owner_api,"verify",side_effect=self.confirm))
            self.owner=owner_api.Owner(self.root)
            self.owner.engine.tick()
            self.owner.start()
            self.stack.callback(self.owner.close)
            self.token=self.owner.session("127.0.0.1")["session"]
        return "paired"

    def dial(self):
        from collab import peer_link
        assert self.role=="mac" and self.dialer is None
        self.stop=threading.Event()
        self.dialer=threading.Thread(target=peer_link.dial,args=(self.store,self.peer,self.stop),daemon=True)
        self.dialer.start()
        return "started"

    def disconnect(self):
        if self.dialer:
            self.stop.set()
            self.dialer.join(28)
            assert not self.dialer.is_alive()
            self.dialer=None
        return "closed"

    def fake(self,root,project,agent,action,mode,body,data,cancelled):
        from collab import peer_checks,peer_model
        assert action==self.grant and agent==peer_model.ACTORS[self.grant] and root==self.root
        assert body==BODY and mode in ("task","question")
        self.calls.append(mode)
        if data is not None:
            checks=peer_checks.run(data,CHANGES,cancelled)
            return dict(answer="合计 21，两种实现已核对。",changes=CHANGES,results=checks)
        return dict(answer="合计 21。",changes=None,results=[])

    def confirm(self,root,item,aborted):
        assert root==self.root and item["review"] and not aborted()
        self.auth+=1
        return "approved"  # synthetic fixture only

    def command(self,draft):
        call=lambda name,body:self.owner.post(name,self.token,"127.0.0.1",body)
        first=call("prepare",draft)
        if first["state"]=="recorded":
            return first["ref"]
        assert first["state"]=="review"
        if draft["op"]=="send":
            assert BODY in first["text"] and self.peer in first["text"] and self.actor in first["text"]
        time.sleep(max(0,self.owner.cooldown-time.monotonic())+.03)
        result=call("confirm",dict(ticket=first["ticket"],digest=first["digest"]))
        deadline=time.monotonic()+35
        while result["state"] in ("waiting","recording") and time.monotonic()<deadline:
            time.sleep(.08)
            result=call("progress",dict(ticket=first["ticket"]))
        assert result["state"]=="recorded",result["state"]
        return result["ref"]

    def send(self, index):
        from collab.test_owner_service import send
        draft=send(index,MODES[index],device=self.peer,agent=self.actor,body=BODY,
                   files=MANIFEST if index==2 else None)
        before=self.auth
        ref=self.command(draft)
        assert self.command(draft)==ref and self.auth==before+1
        self.sent[index]=ref
        return ref

    def approve_delivery(self,index):
        from collab import owner_store as box,owner_view
        from collab.test_owner_service import operation
        ref=self.sent[index]
        row=box.fetch(self.root,self.store.id,ref["request"])
        assert row["status"]=="complete" and not row["verdict"] and not row["picked"]
        item=owner_view.detail(self.root,"default",*box.key(row))
        assert item["passed"] and "21" in item["answer"] and item["run_id"]==ref["run_id"]
        if index==2:
            assert box.unpack(row["result"])["changes"]==CHANGES and len(item["results"])==2
        for i,op in enumerate(["pickup","verify","accept"] if index==2 else ["pickup","accept"]):
            result=self.command(operation(row,op,10*index+i))
            row=box.fetch(self.root,*box.key(row))
            assert result==ref
            if op=="verify":
                # Keep the failure actionable without exposing log data or file contents.
                states=[(a["runner"],a["state"]) for a in box.unpack(row["checks"])] if row["checks"] else []
                assert row["verification"]=="passed" and row["confirmed"], (
                    "independent checks",self.role,row["verification"],states,bool(row["confirmed"]))
            if op!="accept":
                assert row["picked"] and not row["verdict"]
        assert row["verdict"]=="accept" and not row["tree"]
        return dict(snapshot=row["snapshot_id"],run=row["run_id"],picked=bool(row["picked"]),
                    verdict=row["verdict"],verification=row["verification"],tests=item["results"])

    def read_note(self):
        from collab import owner_mail,peer_model
        actor=peer_model.ACTORS[self.grant]
        messages=owner_mail.list_for(self.root,"default",actor)
        assert len(messages)==1 and messages[0]["source"]==self.peer
        owner_mail.read(self.root,"default",actor,self.peer,messages[0]["id"])
        assert not owner_mail.list_for(self.root,"default",actor)
        return "read"

    def file_post(self):
        from collab.peer_model import FILE
        self.file_ref=self.store.post(self.peer,"核对合成库存",FILE,DATA,sender="codex",
                                     request_id="call_"+"1"*32)
        return self.file_ref

    def file_claim(self):
        from collab.peer_actions import inspect_file
        from collab.peer_model import reference,FILE
        result=self.store.claim()
        if not result:
            return False
        plan,body=result
        assert plan["action"]==FILE and body==DATA
        self.store.finish(reference(plan),files=inspect_file(body))
        return True

    def file_approve(self):
        from collab.peer_actions import inspect_file
        ref=self.file_ref
        delivery=self.store.detail(ref)["delivery"]
        assert self.store.read_delivery(ref,delivery)[1]==inspect_file(DATA)
        self.store.pickup(ref,delivery,sender="codex")
        self.store.pickup(ref,delivery,dict(verdict="accept",comment="内容相同"),sender="codex")
        return dict(run=ref["run_id"],delivery=delivery,verdict="accept")

    def status(self):
        from collab.peer_store import online
        s=self.store
        link=s.link(self.peer)
        result=dict(online=online(link),ready=False,reason=link["error"],calls=list(self.calls),simulated=self.auth,
                    file={},rows={},unchanged=not git(self.repo,"status","--porcelain"))
        with s.tx(False) as db:
            for row in db.execute("SELECT origin,state,review FROM jobs"):
                result["file"]["out" if row["origin"]==s.id else "in"]="accept" if row["review"] else row["state"]
        if self.direct:
            from collab import owner_view,peer_direct
            cap=peer_direct.capabilities(s,self.peer)
            result.update(ready=bool(cap["online"] and cap["supported"] and cap["targets"]),reason=cap["reason"])
            for row in owner_view.messages(self.root,"default")["rows"]:
                short=row["flow"]+str(int(row["id"][3:],16))
                result["rows"][short]={"status":row["status"],"seen":bool(row["seen"]),"delivered":bool(row["delivered"]),
                                      "verdict":row["verdict"],"run":row["run_id"],"snapshot":row["snapshot_id"],
                                      "agent":row["agent"],"check":row["verification"],"reason":row["reason"]}
            assert not self.owner.engine.problem,self.owner.engine.problem
        return result

    def receipt(self):
        """Produce the local half of a paired receipt from this node's own store."""
        from collab import owner_store, owner_view
        status = self.status()
        assert status["ready"] and status["unchanged"] and status["simulated"] == 8
        assert status["calls"] == ["task", "question"]
        proof = dict(platform="macos" if sys.platform == "darwin" else "linux",
                     python=sys.version.split()[0], version=self.version, id=self.store.id, peer=self.peer,
                     identity="simulated", transport="paired-mac-linux", agents="fake",
                     calls=status["calls"], simulated=status["simulated"], unchanged=status["unchanged"])
        for flow, source in (("in", self.peer), ("out", self.store.id)):
            row = owner_store.fetch(self.root, source, self.sent[2]["request"])
            item = owner_view.detail(self.root, "default", source, row["id"])
            assert item["flow"] == flow and item["mode"] == "task" and item["status"] == "complete"
            assert item["confirmed"] and item["picked"] and item["verdict"] == "accept" and not row["tree"]
            assert item["checks"] == item["results"] and len(item["checks"]) == 2
            proof[flow] = dict(request=row["id"], run=row["run_id"], snapshot=row["snapshot_id"],
                               agent=row["agent"], verdict=row["verdict"])
        return proof

    def old_endpoint(self):
        try:
            self.send(1)
        except ValueError as exc:
            assert "1.0" in str(exc) and self.auth==0
            return str(exc)
        raise AssertionError("v1 endpoint must refuse direct work")

    def reply(self,request):
        assert isinstance(request,list)
        verb,*args=request
        handlers={"pair":self.pair,"dial":self.dial,"disconnect":self.disconnect,"status":self.status,
                  "file_post":self.file_post,"file_claim":self.file_claim,"file_approve":self.file_approve}
        if self.direct:
            handlers.update(note=self.read_note,send=self.send,review=self.approve_delivery,
                            legacy=self.old_endpoint,receipt=self.receipt)
        return handlers[verb](*args)


def main():
    os.umask(0o077)
    role,edition=sys.argv[1:]
    assert role in LABELS
    original=Path.home().resolve()
    parent=None
    if role=="linux":
        preview=ROOT.parent.parent
        assert re.fullmatch(PREVIEW,preview.name) and preview.parent==original and ROOT.parent.name=="imports"
        parent=preview/"nodes"
        assert parent.resolve()==parent and not (parent.stat().st_mode & 0o077)
    if edition=="new":
        source=ROOT
    elif role=="linux":
        assert edition=="baseline"
        source=ROOT.parent/"baseline"
    else:
        source=Path(edition).resolve()
        assert source.name=="baseline" and source!=ROOT
    assert (source/"src/collab/peer_link.py").is_file()
    with tempfile.TemporaryDirectory(dir=parent,prefix="probe-") as tmp, contextlib.ExitStack() as stack:
        home=Path(tmp).resolve()
        prepare_home(home,source,role)
        node=Preview(home,source,role,stack)
        stack.callback(node.disconnect)
        path=str(node.root.relative_to(original)) if role=="linux" else ""
        print(json.dumps(dict(id=node.store.id,version=node.version,folder=path,platform=sys.platform,
                              python=sys.version.split()[0])),flush=True)
        for line in sys.stdin:
            if len(line)>1024:
                raise ValueError("Invalid fixture input")
            msg=json.loads(line)
            if msg==["close"]:
                break
            answer=node.reply(msg)
            print(json.dumps(answer,ensure_ascii=True),flush=True)


if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    main()
