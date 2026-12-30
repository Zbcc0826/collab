"""Two loopback previews, disposable Git and fake model + system responses only.

There is no HTTP control over the synthetic decisions. Test actions are selected
by a driver on an inherited pipe and apply exclusively inside this process.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import fixture
from collab import (owner_actions, owner_mail, owner_policy, owner_runner, owner_store, owner_view,
                    peer_checks, peer_direct, peer_model, peer_project, workbench_trees)
from collab import peer_store, owner_service
from collab._test_vault import install
from collab.overlay import owner_api
from collab.overlay.server import OverlayServer
from collab.test_owner_service import fake_tests
from collab.test_peer_direct import target, round_trip


class Fixture:
    def __init__(self,home,when):
        self.home,self.when=home,when
        self.gate=threading.Lock()
        self.stopped=threading.Event()
        self.release=threading.Event()
        self.auth=threading.Event()
        self.auth.set()
        self.release.set()
        self.next='approved'
        self.calls=[]
        self.decisions=0
        self.busy=False
        self.broken=False
        self.errors=[]

    def verify(self,root,item,aborted):
        self.decisions+=1
        for _ in range(600):
            if aborted():
                return 'withdrawn'
            if self.auth.wait(.1):
                result,self.next=self.next,'approved'
                return result
        return 'expired'

    def targets(self,root,project):
        if root==self.b.root:
            return [target(peer_model.LINUX_PROJECT,model="Cursor · 合成执行器")]
        entries=[target(a,model="合成执行器",busy=self.busy) for a in peer_model.MAC_TASKS]
        for entry in entries:
            if entry["agent"]=="cursor-grok":
                entry["modes"]=["question","task"]
        entries.append(dict(agent="gemini",model="仅留言",busy=False,modes=["note","append"],policy="test",action=""))
        return entries

    def run(self,root,project,agent,action,mode,body,bundle,cancelled):
        self.calls.append(dict(origin=root==self.a.root,agent=agent,mode=mode))
        for _ in range(600):
            if self.stopped.is_set() or cancelled():
                raise owner_runner.Cancelled()
            if self.release.wait(.1):
                break
        if self.broken:
            raise owner_runner.Uncertain("执行超时，请核对本轮用量和结果。未自动重试。",kind="timeout")
        if bundle:
            changes={"search.py":"def position(text, term):\n    return text.lower().find(term.lower())\n"}
            return dict(answer="已改为忽略大小写查找，保留原始字符位置。",changes=changes,
                        results=fake_tests(bundle,changes,cancelled))
        return dict(answer="在 ABC 中查找小写 a，忽略大小写时会命中第一个字符，索引为 0。",changes=None,results=[])

    def start(self,stack,*,freeze=True,server_type=OverlayServer,port=0,checks=fake_tests):
        fixture.standard_env(self.home)
        stack.callback(install(str(self.home/"vault")).stop)
        (self.a,self.b,self.c),self.docs=fixture.dataset(self.home,self.when)
        modules=(owner_store,owner_policy,owner_actions,owner_view,owner_mail,workbench_trees,peer_store,peer_direct,owner_service)
        for module in modules if freeze else ():
            clock=Mock(wraps=time)
            clock.time.return_value=self.when
            stack.enter_context(patch.object(module,"time",clock))
        # Simulate a pinned command clock for screenshots without changing transport freshness.
        for mod,name,func in ((owner_runner,"run",self.run),(owner_runner,"targets",self.targets),
                              (owner_api,"verify",self.verify),(peer_checks,"run",checks)):
            stack.enter_context(patch.object(mod,name,side_effect=func))
        self.nodes=[]
        self.ports=[]
        for machine in (self.a,self.b):
            server=stack.enter_context(server_type(machine.root,port if machine is self.a else 0,quiet=True))
            self.ports.append("http://127.0.0.1:%d"%server.server_address[1])
            server.owner=owner_api.Owner(machine.root)
            self.nodes.append(server.owner)
            stack.callback(server.owner.close)
            server.owner.engine.tick()
            threading.Thread(target=server.serve_forever,daemon=True).start()
            stack.callback(server.shutdown)
        self.stack=stack
        self.session(True)
        thread=threading.Thread(target=self.loop,daemon=True)
        thread.start()
        stack.callback(thread.join,5)
        stack.callback(self.stopped.set)

    def session(self,direct):
        with self.gate:
            for s in getattr(self,"lanes",()):
                s.close()
            self.lanes=[peer_direct.Session(self.a,self.b.id,initiator=True,direct=False),
                        peer_direct.Session(self.b,self.a.id,initiator=False,direct=direct)]
            for s in self.lanes:
                self.stack.callback(s.close)
            for _ in range(2):
                round_trip(*self.lanes)

    def loop(self):
        while not self.stopped.wait(.15):
            with self.gate:
                try:
                    if self.lanes:
                        round_trip(*self.lanes)
                    for owner in self.nodes:
                        owner.engine.tick()
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    self.errors.append(type(exc).__name__)

    def describe(self):
        stamp=hashlib.sha256(json.dumps([self.when,fixture.CASES,fixture.DOCS,fixture.REMOTE,fixture.LONG_BRANCH,
                                        fixture.git(self.home/"editor","rev-parse","HEAD")]).encode()).hexdigest()
        return dict(url=self.ports[0],other=self.ports[1],docs=self.docs,now=self.when,dataset=stamp,
                    count=len(fixture.CASES)+len(fixture.REMOTE),local=self.a.id,remote=self.b.id,offline=self.c.id)

    def command(self,op):
        if op=="hold-auth":
            self.auth.clear()
        elif op=="release-auth":
            self.auth.set()
        elif op=="deny":
            self.next="denied"
        elif op=="hold":
            self.release.clear()
        elif op=="release":
            self.release.set()
        elif op=="busy":
            self.busy=True
        elif op=="idle":
            self.busy=self.broken=False
        elif op=="timeout":
            self.broken=True
        elif op=="legacy":
            self.session(False)
        elif op=="direct":
            self.session(True)
        elif op=="revoke":
            with self.gate:
                for s in self.lanes:
                    s.close()
                self.lanes=[]
                self.a.deactivate(self.b.id)
        elif op in ("page-start","page-update","page-burst"):
            from collab.test_owner_service import send, operation, verify
            root=self.a.root
            if op=="page-update":
                owner_mail.read(root,"default","codex",*owner_store.key(self.unread))
                verify(root,operation(self.running,"cancel",500))
                for _ in range(100):
                    if owner_store.fetch(root,*owner_store.key(self.running))["status"]=="cancelled":
                        break
                    time.sleep(.02)
            else:
                if op=="page-start":
                    self.release.clear()
                    self.running=verify(root,send(1,"task",subject="待中止的旧任务"))
                    self.unread=verify(root,send(2,subject="待读的旧留言"))
                for i in (range(3,53) if op=="page-start" else range(53,106)):
                    verify(root,send(i,subject="分页留言 %03d"%i))
        elif op=="read":
            for store,agent in ((self.a,"codex"),(self.b,"cursor-cli")):
                for m in owner_mail.list_for(store.root,"default",agent):
                    owner_mail.read(store.root,"default",agent,m["source"],m["id"])
        elif op!="report":
            raise ValueError(op)
        return dict(calls=self.calls,decisions=self.decisions,errors=self.errors,
                    states=[[(m["mode"],m["label"],m["flow"]) for m in
                             owner_view.messages(store.root,"default")["rows"]] for store in (self.a,self.b)])


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as folder,contextlib.ExitStack() as stack:
        test=Fixture(Path(folder).resolve(),int(sys.argv[1]) if len(sys.argv)>1 else int(time.time()))
        test.start(stack)
        print(json.dumps(test.describe()),flush=True)
        for line in sys.stdin:
            print(json.dumps(test.command(line.strip())),flush=True)


if __name__=="__main__":
    main()
