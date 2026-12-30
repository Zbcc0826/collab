"""Locked Collab agents and temporary peer nodes; no service calls or real credentials."""
import json
import os
import secrets
import threading
from pathlib import Path
from unittest.mock import patch

from collab import mcp_server, peer_consent, peer_tasks, peer_worker, test_peers
from collab._test_vault import seed_grants, seed_pair
from collab.peer_model import FILE, TASK, RENDER, VERIFY
from collab.test_peer_tasks_flow import pump


class Agents(test_peers.Nodes):
    def setUp(self):
        super().setUp()
        self.mcp = self.server(self.a, "codex")
        self.other = self.server(self.a, "cursor-cli")
        self.shared = self.server(self.a, None)
        self.payload = dict(to="file-check", project="default", device="auto", subject="核对",
                            remote=dict(action=FILE, text="SKU,A,11\n"))
        self.task = dict(prompt="计算",criteria="合计正确",filename="report.md",files={"report.md":"旧值"})
        self.sync()

    def server(self, owner, name):
        return mcp_server.CollabMCPServer(owner.root, default_agent=name, default_wait_sec=0)

    def call(self, name, server=None, reject=False, **args):
        out = (server or self.mcp).call_tool("collab_"+name,args)
        self.assertEqual(bool(out.get("isError")), reject, out["content"][0]["text"][:350])
        return out.get("structuredContent", {})

    def prepare(self, **options):
        return self.call("post_call", **dict(self.payload, device=self.b.id, **options))

    def deliver(self, job, content="done"):
        self.call("run", id=job["id"], wait_sec=0)
        self.sync()
        def worker(store, plan, data, stopped):
            return peer_tasks.output(plan, data, content)
        self.assertTrue(peer_worker.work_one(self.b, task_fn=worker))
        self.sync()
        done = self.call("wait", id=job["id"], run_id=job["run_id"], wait_sec=0)
        self.assertEqual(done["state"],"done")
        return dict(id=job["id"], run_id=job["run_id"], snapshot_id=done["snapshot_id"])

    def review(self, key, verdict, to="file-check", **opts):
        return self.call("post_review",target_id=key["id"], to=to, run_id=key["run_id"],
                         snapshot_id=key["snapshot_id"], verdict=verdict, subject="结果",comment="核对", **opts)

    def test_agent_lifecycle_and_snapshot_boundaries(self):
        self.assertEqual(self.call("guide")["remote"]["devices"][0]["id"],self.b.id)
        self.assertNotIn("remote", self.call("guide", server=self.shared))
        request = "call_"+secrets.token_hex(16)
        job = self.prepare(request_id=request)
        self.assertEqual(job["state"],"prepared")
        self.assertEqual(self.prepare(request_id=request)["ref"],job["ref"])
        self.sync()
        self.assertEqual(self.b.dashboard()["jobs"], [])
        self.assertEqual(self.call("show_message", id=job["id"])["sender"],"codex")
        self.call("show_message", id=job["id"],server=self.other,reject=True)
        self.call("run", id=job["id"], agent="codex",server=self.shared,reject=True)
        self.call("run", id=job["id"], server=self.other,reject=True)
        self.call("run", id=job["id"], wait_sec=0)
        key = self.deliver(job)
        self.assertEqual(len(self.b.dashboard()["jobs"]), 1)
        self.assertEqual(self.call("context",project="default")["remote"]["calls"][0]["id"],job["id"])
        self.assertFalse(self.call("context",server=self.other,project="default")["remote"]["calls"])
        page = self.call("pickup", id=job["id"], max_output_chars=200)
        self.assertTrue(page["truncated"])
        self.assertFalse(page["acked"])
        page2 = self.call("pickup", **key, offset_chars=page["next_offset_chars"])
        self.assertIn("report.json",json.loads(page["output"]+page2["output"])["files"])
        self.review(key, "accept",reject=True)
        self.call("pickup", ack=True, **dict(key, snapshot_id="0"*64),reject=True)
        self.call("pickup", ack=True, **key,server=self.other,reject=True)
        self.call("pickup", ack=True, **key)
        self.review(key,"accept",server=self.other,reject=True)
        self.review(dict(key,snapshot_id="wrong"),"accept",reject=True)
        self.review(key,"accept")
        self.review(key,"reject",reject=True)
        self.sync()
        self.assertEqual(self.b.detail(job["ref"])["review"]["verdict"],"accept")
        self.assertFalse(peer_consent.statuses(self.a))
        self.call("run",id=key["id"],force=True,expected_run_id=key["run_id"],reject=True)

    def test_remote_unsupported_no_local_or_paid_fallback(self):
        self.call("post_call", **self.payload, reject=True)
        for options in (dict(cwd="/tmp"),dict(cli="codex"),dict(project="other"),dict(to="cursor-cli"),
                        dict(device="none"),dict(remote=dict(action=FILE, text="sample", path="/tmp")),
                        dict(remote=dict(action=FILE, text="api_key="+"x"*20))):
            self.call("post_call", **dict(dict(self.payload,device=self.b.id),**options), reject=True)
        self.call("post_call",server=self.shared,sender="codex",**dict(self.payload,device=self.b.id),reject=True)
        self.assertEqual(self.a.dashboard()["jobs"], [])
        self.assertFalse(peer_consent.statuses(self.a))

    def test_select_online_granted_device_and_no_ambiguous_label(self):
        c=self.node("third",self.b.node["label"],self.a.node["uid"])
        key=secrets.token_bytes(32)
        seed_pair(self.a,c.id,c.node["label"],key,[FILE],[])
        seed_pair(c,self.a.id,"a",key,[],[FILE])
        with peer_worker.exclusive(c,"executor.lock"):
            pump(self.a,c)
            self.call("post_call",**dict(self.payload,device=c.node["label"]),reject=True)
            job=self.call("post_call",**self.payload)
            self.assertEqual(job["device"],c.id)
            self.call("cancel",id=job["id"],run_id=job["run_id"],server=self.other,reject=True)
            self.call("cancel",id=job["id"],reject=True)
            self.call("cancel",id=job["id"],run_id=job["run_id"])
            pump(self.a,c)
            self.assertFalse(c.dashboard()["jobs"])

    def test_expand_and_revise_same_call_mock_agent(self):
        params=dict(self.payload,device=self.b.id,to="cursor-cli",remote=dict(self.task,action=TASK))
        self.call("post_call",**params,reject=True)
        proposed=self.call("post_call",**params,request_access=True)
        self.assertFalse(proposed["dispatched"])
        self.sync()
        self.assertEqual(self.b.dashboard()["jobs"],[])
        peer_consent._vote(self.b,proposed["request"]["id"],"approved")
        self.sync()
        first=self.call("post_call",**params)
        key=self.deliver(first,"A 11, B 10\n")
        self.call("pickup",**key,ack=True)
        self.review(key,"revise","cursor-cli")
        self.sync()
        again=self.call("run", id=first["id"],force=True,expected_run_id=first["run_id"],
                        revision=dict(self.task,prompt="补上总计"),wait_sec=0)
        self.assertEqual(again["id"],first["id"])
        self.assertNotEqual(again["run_id"],first["run_id"])
        self.call("run", id=first["id"],force=True,expected_run_id=first["run_id"],wait_sec=0,reject=True)
        new=self.deliver(again, "A 11, B 10, total 21\n")
        self.assertIn("total 21",self.call("pickup",**new)["output"])
        self.call("pickup",**new,ack=True)
        self.review(new,"accept","cursor-cli")
        self.sync()
        self.assertEqual(self.b.dashboard(grouped=True)["jobs"][0]["round_count"],2)
        self.assertEqual(len(peer_consent.statuses(self.a)),1)
        self.assertNotIn("waiting", [h["event"] for h in self.b.detail(again["ref"])["history"]])

    def test_export_mirrored_and_immutable(self):
        job=self.prepare()
        key=self.deliver(job)
        self.call("pickup",**key,ack=True)
        approved=self.review(key,"accept",request_export=True)
        rid=approved["export"]["id"]
        self.sync()
        self.assertTrue(peer_consent.pending(self.b))
        with self.assertRaises(ValueError):
            peer_consent.export(self.a,rid)
        self.assertFalse((self.a.path/"projects").exists())
        peer_consent._vote(self.b,rid,"approved")
        self.sync()
        peer_consent.publish_approved(self.a)
        folder=Path(peer_consent.export(self.a,rid))
        self.assertEqual(folder.name,"delivery")
        self.assertTrue(folder.is_relative_to(self.a.path))
        self.assertFalse((self.b.path/"projects").exists())
        self.assertEqual(self.call("show_message",id=key["id"])["delivery_dir"],str(folder))
        self.assertEqual(json.loads((folder/"manifest.json").read_text())["manifest_digest"],key["snapshot_id"])
        with self.assertRaises(ValueError):
            peer_consent.export(self.b,rid)
        (folder/"report.txt").write_text("changed")
        with self.assertRaises(ValueError):
            peer_consent.export(self.a,rid)
        self.assertEqual((folder/"report.txt").read_text(),"changed")

    def test_cancel_before_or_during_wait(self):
        job=self.prepare()
        handle=mcp_server._WaitHandle("rpc",0)
        handle.cancel()
        answer=self.mcp.call_tool("collab_run",dict(id=job["id"],wait_sec=0),wait_handle=handle)
        self.assertTrue(answer["isError"])
        self.assertEqual(self.a.detail(job["ref"])["state"],"prepared")
        self.call("run",id=job["id"],wait_sec=0)
        self.sync()
        self.call("cancel",id=job["id"],run_id=job["run_id"])
        self.sync()
        self.assertEqual(self.b.detail(job["ref"])["state"],"cancelled")


    def test_timeout_confirmed_stopped_can_retry_same_thread(self):
        seed_grants(self.a,self.b.id,[TASK],[])
        seed_grants(self.b,self.a.id,[],[TASK])
        first=self.prepare(to="cursor-cli",remote=dict(self.task,action=TASK))
        self.call("run",id=first["id"],wait_sec=0)
        self.sync()
        def timed_out(*args):
            raise peer_worker.DeadlineReached("已回收超时进程")
        self.assertTrue(peer_worker.work_one(self.b,task_fn=timed_out))
        self.sync()
        self.assertEqual(self.a.detail(first["ref"])["state"], "failed")
        second=self.call("run",id=first["id"],force=True,expected_run_id=first["run_id"],wait_sec=0)
        self.assertEqual(second["id"],first["id"])
        self.assertNotEqual(second["run_id"],first["run_id"])
        self.sync()
        self.assertEqual(self.b.dashboard(grouped=True)["jobs"][0]["round_count"], 2)
        self.assertEqual(peer_consent.statuses(self.b), [])

    def test_export_denied_never_writes(self):
        job=self.prepare()
        key=self.deliver(job)
        self.call("pickup",**key,ack=True)
        self.review(key,"accept")
        self.sync()
        exported=self.call("pickup",**key,request_export=True)
        self.assertEqual(exported["next_action"],"await_owner")
        self.sync()
        peer_consent._vote(self.a,exported["export"]["id"],"denied")
        self.sync()
        peer_consent.publish_approved(self.a)
        self.assertFalse((self.a.path/"projects").exists())
        self.assertEqual(self.call("show_message",id=job["id"])["export"]["state"],"denied")

    def test_export_symlink_cannot_escape_private_delivery(self):
        job=self.prepare()
        key=self.deliver(job)
        self.call("pickup",**key,ack=True)
        rid=self.review(key,"accept",request_export=True)["export"]["id"]
        self.sync()
        peer_consent._vote(self.a,rid,"approved")
        self.sync()
        outside=self.root/"other"
        outside.mkdir()
        (self.a.path/"projects").symlink_to(outside,target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            peer_consent.export(self.a,rid)
        self.assertEqual(list(outside.iterdir()),[])
        self.assertFalse(peer_consent.statuses(self.a)[0]["exported"])

    def test_auto_order_does_not_move_when_load_changes(self):
        c=self.node("third","second",self.a.node["uid"])
        key=secrets.token_bytes(32)
        seed_pair(self.a,c.id,c.node["label"],key,[FILE],[])
        seed_pair(c,self.a.id,"a",key,[],[FILE])
        with peer_worker.exclusive(c,"executor.lock"),peer_worker.exclusive(self.b,"executor.lock"):
            pump(self.a,c)
            self.sync()
            data=dict(self.payload,request_id="call_"+secrets.token_hex(16))
            job=self.call("post_call",**data)
            self.assertEqual(self.call("post_call",**data)["ref"],job["ref"])
            other=self.call("post_call",**self.payload)
            self.assertNotEqual(other["device"], job["device"])

    def test_expired_or_missing_permission_never_executes(self):
        data=dict(self.payload,device=self.b.id,to="cursor-cli",remote=dict(self.task,action=TASK))
        proposed=self.call("post_call",**data,request_access=True)
        self.sync()
        self.assertEqual(proposed["request"]["state"], "pending")
        self.assertEqual(peer_consent.pending(self.a)["id"],proposed["request"]["id"])
        peer_consent._vote(self.a,proposed["request"]["id"],"denied")
        self.sync()
        self.call("post_call",**data,reject=True)
        self.assertEqual(self.a.dashboard()["jobs"],[])
        self.assertEqual(self.b.dashboard()["jobs"],[])
