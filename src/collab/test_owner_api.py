"""Loopback, process-bound decision, invalidation, late responses and delivery routes."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from collab import owner_runner, owner_store as box, owner_view
from collab._test_http import socketpair_http
from collab.overlay import owner_api as api, server
from collab.peer_model import CODEX
from collab.test_owner_service import fake_result, send, target
from collab.test_workbench_tasks import Workspace


class BrowserOwner(Workspace):
    def setUp(self):
        super().setUp()
        self.port=18275
        self.host=f"127.0.0.1:{self.port}"
        self.owner=api.Owner(self.root)
        self.handler=server.make_handler_class(self.root,quiet=True)
        self.actors=[target(CODEX)]
        stack=contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.verifier=stack.enter_context(patch.object(api,"verify",return_value="approved"))
        stack.enter_context(patch.object(owner_runner,"targets",return_value=self.actors))
        self.runner=stack.enter_context(patch.object(owner_runner,"run",side_effect=fake_result))
        self.addCleanup(self.owner.close)
        self.token=None

    def post_api(self,path,body=None,status=200,**overrides):
        headers={"Content-Type":"application/json","X-Collab-View":"workbench","Origin":"http://"+self.host}
        if path!="session" and self.token:
            headers["X-Collab-Session"]=self.token
        # Queue the small fixture body before an early header rejection can close
        # the socketpair between HTTPConnection's two writes.
        request_sent=threading.Event()
        def owner_handler(conn,address,backend):
            request_sent.wait(timeout=5)
            backend.owner=self.owner
            self.handler(conn,address,backend)
        headers.update(overrides)
        data=body if type(body) is bytes else json.dumps(body if body is not None else {}).encode()
        with socketpair_http(owner_handler,self.port),contextlib.closing(
                http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)) as client:
            try:
                client.request("POST","/api/workbench/"+path,data,headers)
            finally:
                request_sent.set()
            response=client.getresponse()
            result=json.loads(response.read())
            self.assertEqual(response.status,status,result)
            self.assertEqual(response.getheader("Cache-Control"),"no-store")
            return result

    def begin(self,draft=None):
        if not self.token:
            self.token=self.post_api("session")["session"]
        return self.post_api("prepare",draft or send())

    def confirm(self,prompt):
        return self.post_api("confirm",dict(ticket=prompt["ticket"],digest=prompt["digest"]))

    def finish(self,prompt):
        self.owner.thread.join(4)
        self.assertFalse(self.owner.thread.is_alive())
        return self.post_api("progress",dict(ticket=prompt["ticket"]))

    def test_host_origin_session_and_frozen_payload(self):
        for head in (dict(Host="elsewhere.invalid"),dict(Origin="https://elsewhere.invalid"),
                     {"X-Collab-View":"unknown"},{"Sec-Fetch-Site":"cross-site"}):
            self.post_api("session",status=403,**head)
        self.post_api("prepare",send(),403)
        self.post_api("approve",{"approved":True},404)
        self.token="absent"
        self.post_api("prepare",send(),401)
        self.token=self.post_api("session")["session"]
        self.post_api("prepare",b'{"id":1,"id":1}',400)
        self.post_api("prepare",b"",400,**{"Content-Length":"26000"})
        self.post_api("prepare",dict(send(),owner=True),400)
        prompt=self.begin()
        self.assertIn("本机",prompt["text"])
        self.assertIn(send()["body"],prompt["text"])
        self.assertFalse(box.exists(self.root))
        self.assertEqual(prompt,self.begin())
        self.post_api("prepare",dict(send(),agent="agy"),400)
        self.post_api("confirm",dict(ticket=prompt["ticket"],digest="modified"),400)
        self.post_api("confirm",dict(ticket=prompt["ticket"],digest=prompt["digest"],approved=True),400)
        self.token=self.post_api("session")["session"]
        self.post_api("progress",dict(ticket=prompt["ticket"]),403)
        self.verifier.assert_not_called()
        self.runner.assert_not_called()

    def test_repeat_confirm_only_one_request_and_no_execution_for_note(self):
        prompt=self.begin()
        first=self.confirm(prompt)
        self.assertEqual(first["state"],"waiting")
        latest=self.finish(prompt)
        self.assertEqual(latest["state"],"recorded")
        self.assertEqual(self.confirm(prompt),latest)
        self.assertEqual(self.begin()["ref"],latest["ref"])
        self.verifier.assert_called_once()
        self.owner.engine.tick()
        self.runner.assert_not_called()
        result=self.post_api("messages",dict(project="default",before=None))
        row,=result["rows"]
        self.assertNotIn("body",row)
        item=self.post_api("message",dict(project="default",source="local",request=row["id"]))["message"]
        self.assertEqual(item["body"],send()["body"])
        self.assertFalse(item["seen"])
        self.assertEqual(self.verifier.call_args.args[1]["body"],prompt["text"])
        self.post_api("prepare",dict(send(),subject="改动"),400)

    def test_expiry_and_late_success_after_withdrawal_do_not_send(self):
        prompt=self.begin()
        with patch.object(time,"time",return_value=prompt["expires"]+1):
            self.assertEqual(self.confirm(prompt)["state"],"expired")
        self.verifier.assert_not_called()
        prompt=self.begin(send(2,"task"))
        started,release=threading.Event(),threading.Event()
        def late(*_):
            started.set()
            release.wait(4)
            return "approved"
        self.verifier.side_effect=late
        self.confirm(prompt)
        try:
            self.assertTrue(started.wait(3))
            self.assertEqual(self.confirm(prompt)["state"],"waiting")
            self.post_api("withdraw",dict(ticket=prompt["ticket"]))
        finally:
            release.set()
        self.assertEqual(self.finish(prompt)["state"],"withdrawn")
        self.verifier.assert_called_once()
        self.assertEqual(owner_view.messages(self.root,"default")["rows"],[])
        self.runner.assert_not_called()

    def test_native_denial_and_target_change(self):
        self.verifier.return_value="denied"
        prompt=self.begin()
        self.confirm(prompt)
        self.assertEqual(self.finish(prompt)["state"],"denied")
        self.assertEqual(self.confirm(prompt)["state"],"denied")
        self.owner.cooldown=0
        self.verifier.return_value="approved"
        changed=self.begin(send(2,"task"))
        self.actors[0]["policy"]="new"
        self.confirm(changed)
        self.assertEqual(self.finish(changed)["state"],"changed")
        self.assertEqual(owner_view.messages(self.root,"default")["rows"],[])
        self.assertEqual(self.verifier.call_count,2)

    def test_no_authority_without_verifier_or_new_session(self):
        self.verifier.side_effect=RuntimeError("internal-error-must-not-escape")
        prompt=self.begin()
        self.confirm(prompt)
        done=self.finish(prompt)
        self.assertEqual(done["state"],"unavailable")
        self.assertNotIn("internal",done["reason"])
        self.assertEqual(owner_view.messages(self.root,"default")["rows"],[])
        with patch.object(time,"time",return_value=time.time()+api.SESSION_TTL+1):
            self.post_api("progress",dict(ticket=prompt["ticket"]),401)

    def test_text_request_has_individual_auth_and_fresh_identifiers(self):
        for i in (1,2):
            prompt=self.begin(send(i,"question"))
            self.confirm(prompt)
            receipt=self.finish(prompt)
            self.assertEqual(receipt["state"],"recorded")
            self.owner.engine.tick()
            self.owner.engine.worker.join(3)
            self.owner.cooldown=0
        self.assertEqual(self.runner.call_count,2)
        ids={call.args[1]["id"] for call in self.verifier.call_args_list}
        self.assertEqual(len(ids),2)
        rows=owner_view.messages(self.root,"default")["rows"]
        self.assertEqual(len({r["snapshot_id"] for r in rows}),2)
        self.assertEqual(len({r["run_id"] for r in rows}),2)
        self.post_api("package",dict(project="default",source="local",request=rows[0]["id"],
                                     run_id=rows[0]["run_id"],snapshot_id=rows[1]["snapshot_id"]),400)


class ProcessBoundary(Workspace):
    def test_native_helper_protocol_with_synthetic_pipes(self):
        rid="permit_"+"1"*32
        item=dict(id=rid,title="验证",body="仅用于合成通信测试",review=True,expires=int(time.time()+60))
        for output,code,state in (("approved "+rid,0,"unavailable"),("shown\napproved other",0,"later"),
                                  ("shown\napproved "+rid,1,"later"),("shown\ndenied "+rid,0,"denied"),
                                  ("shown\napproved "+rid,0,"approved")):
            # Known test literals. A mock helper only proves parsing, never human authentication.
            def process(*_):
                return subprocess.Popen([sys.executable,"-I","-c",
                    "import sys; sys.stdin.read();print(sys.argv[1]);sys.exit(int(sys.argv[2]))",output,str(code)],
                    stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                    bufsize=0,start_new_session=True)
            with patch.object(api.peer_prompt,"_launch",side_effect=process):
                self.assertEqual(api.verify(self.root,item,lambda:False),state)
