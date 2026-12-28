"""End-to-end consent, immutable copies, receipt bounds and two independent video calls."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import media_tools, peer_tasks as tasks, peer_worker as worker, peer_video as video
from collab.overlay import peer_api
from collab.overlay.scene_api import Approvals
from collab.peer_model import (TASK, RENDER, VERIFY, FILE, encode, make_result,
                               verify_result, checked_review, pack)
from collab.peer_store import Store
from collab.test_peer_tasks_flow import pump

SPEC = {"prompt":"核对以下文本", "criteria":"保留第一行", "filename":"note.md",
        "files":{"note.md":"第一行\n第二行\n", "source.txt":"仅供参考\n"}}
EXPECTED = "第一行\n"
ACCEPT = {"verdict":"accept","comment":""}


def answer(store, plan, data, cancelled):
    return tasks.output(plan, data, EXPECTED)


class GuardTests(unittest.TestCase):
    def test_invalid_requests(self):
        for item in ({"prompt":""}, {"criteria":True}, {"criteria":"\t"}, {"prompt":"\x00"},
                     {"filename":"../output.md"}, {"filename":"a/1.csv"}, {"filename":"task-receipt.json"},
                     {"filename":"manifest.json"}, {"filename":".env"}, {"filename":"credential.txt"},
                     {"filename":"NOTE.md"}, {"files":{"a.txt":"a","A.txt":"A"}},
                     {"files":{"token.json":"x"}}, {"files":{"a.txt":"\u202ex"}},
                     {"files":{"a.csv":"x"*49152}}, {"files":{"raw.bin":"fake"}},
                     {"files":{"file.txt":None}}, {"files":{str(i)+".txt":str(i) for i in range(9)}}):
            with self.subTest(keys=list(item)), self.assertRaises(ValueError):
                tasks.build(**dict(SPEC, **item))

    def test_canonical_task(self):
        data = tasks.build(**SPEC)
        self.assertEqual(tasks.parse(data), SPEC)
        for bad in (data+b"\n", b'{"prompt":"a","prompt":"b"}', b"\xff", b'[]', b"{}"):
            with self.assertRaises(ValueError):
                tasks.parse(bad)
        self.assertEqual(tasks.normalized(data, "test"), "test\n")
        code = tasks.build("修正", "合法 JSON", "d.json", {})
        self.assertEqual(tasks.normalized(code, "\x60\x60\x60json\n{}\n\x60\x60\x60"), "{}\n")

    def test_stream_result_excludes_tool_calls_and_extra_results(self):
        line = pack({"type":"result", "result":"Done", "is_error":False}).encode()
        self.assertEqual(worker._task_answer(b'{"type":"assistant"}\n'+line), "Done")
        with self.assertRaises(worker.Interrupted):
            worker._task_answer(b'{"type":"tool_call"}\n'+line)
        for broken in (line+b"\n"+line, b'{"type":"assistant"}\n', b'{"type":"result","is_error":true}'):
            with self.assertRaises(ValueError):
                worker._task_answer(broken)

    def test_lock_render_approval(self):
        with self.assertRaises(ValueError):
            checked_review(ACCEPT, RENDER)
        with self.assertRaises(ValueError):
            checked_review(dict(ACCEPT, played=1), RENDER)
        with self.assertRaises(ValueError):
            checked_review(dict(ACCEPT, played=True), TASK)
        checked_review(dict(ACCEPT, played=True), RENDER)
        checked_review({"verdict":"revise", "comment":"改动"}, RENDER)

    def test_no_custom_commands_or_movies(self):
        for item in ({"start_x":255}, {"end_x":1025}, {"end_x":256}, {"shot":"../other"}):
            with self.assertRaises(ValueError):
                video.render(**item)
        with self.assertRaises(ValueError):
            video.parse(RENDER, b'{"command":"x"}')
        with self.assertRaises(ValueError):
            video.parse(VERIFY, video.render("camera"))
        with self.assertRaises(ValueError):
            video.transport(RENDER, {"preview.mp4":b"xxx"})

    def test_debian_link_scope(self):
        with patch.object(media_tools.sysconfig, "get_config_var", return_value="../outside"):
            self.assertEqual(media_tools._linux_alternatives(), [])
        with patch.object(media_tools.sysconfig, "get_config_var", return_value="test-arch"), \
                patch.object(Path, "is_symlink", return_value=True), \
                patch.object(media_tools.os,"readlink", return_value="/etc/alternatives/example"), \
                patch.object(Path,"resolve", return_value=Path("/etc/passwd")):
            self.assertEqual(media_tools._linux_alternatives(), [])


class Handoff(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name).resolve()
        self.nodes = []
        for name in ("a","b"):
            folder = path/name
            folder.mkdir()
            self.nodes.append(Store.init(folder,name,"default",cursor=True,uid=self.nodes[0].node["uid"]
                                         if self.nodes else None))
        self.a,self.b = self.nodes
        key = secrets.token_bytes(32)
        for own,other in (self.nodes,self.nodes[::-1]):
            own.pair(other.id,"设备",key,[FILE],[FILE])
            own.enable(other.id,[TASK,RENDER,VERIFY],[TASK,RENDER,VERIFY])
        self.approvals = Approvals()

    def sync(self):
        pump(self.a,self.b)

    def call(self, owner, op, **args):
        payload = dict(op=op, project="default", **args)
        return peer_api.post(owner.root, payload, self.approvals)

    def post(self):
        payload = self.call(self.a, "compile", action=TASK, spec=SPEC)
        ref = self.call(self.a, "send", action=TASK, subject="改写", peer=self.b.id, data=payload["data"],
                        request_id="call_"+secrets.token_hex(16))["ref"]
        self.sync()
        return ref

    def test_copy_and_explicit_revision(self):
        ref = self.post()
        allowed = self.call(self.b, "detail", ref=ref)
        self.assertEqual(allowed["job"]["task"], SPEC)
        self.assertFalse(worker.work_one(self.b, task_fn=answer))
        self.call(self.b, "allow", ref=ref, token=allowed["token"])
        with self.assertRaises(ValueError):
            self.call(self.b, "allow", ref=ref, token=allowed["token"])
        self.assertTrue(worker.work_one(self.b, task_fn=answer))
        self.sync()
        detail = self.a.detail(ref)
        self.assertIn("-第二行", detail["diff"])
        folder = self.b.path/"copies"/ref["run_id"]
        self.assertEqual((folder/"before"/"note.md").read_text(), SPEC["files"]["note.md"])
        self.assertEqual((folder/"after"/"note.md").read_text(), EXPECTED)
        self.assertEqual((folder/"after"/"source.txt").read_text(), "仅供参考\n")
        self.assertFalse((self.a.root/"note.md").exists())
        with self.assertRaises(ValueError):
            self.a.retry(ref)
        self.a.pickup(ref, detail["delivery"])
        self.a.pickup(ref, detail["delivery"], dict(verdict="revise",comment="换行"))
        self.sync()
        revised = tasks.build(**dict(SPEC,prompt="新要求"))
        token = self.call(self.a, "detail", ref=ref)["token"]
        again = self.call(self.a,"revise",ref=ref,data=encode(revised),token=token)["ref"]
        self.assertEqual(ref["call_id"], again["call_id"])
        self.assertNotEqual(again["plan_id"], ref["plan_id"])
        self.sync()
        self.assertEqual(self.b.detail(again)["state"],"waiting")
        self.assertEqual(self.b.detail(again)["task"]["prompt"],"新要求")
        self.assertEqual(self.a.detail(ref)["task"], SPEC)
        self.assertIsNone(self.b.claim())
        with self.assertRaises(ValueError):
            self.a.revise(ref,revised)

    def test_answer_rebound_to_another_plan_or_file(self):
        ref = self.post()
        first = self.b.detail(ref)["plan"]
        other = self.b.detail(self.post())["plan"]
        data = tasks.build(**SPEC)
        files = tasks.output(first, data, "ok")
        for plan,body in ((other,files), (first,dict(files,**{"note.md":b"changed"})),
                          (first,{"x.md":b"text",tasks.RECEIPT:files[tasks.RECEIPT]})):
            with self.assertRaises(ValueError):
                verify_result(plan, data, make_result(plan, body))

    def test_cancel_while_waiting_for_reply(self):
        ref=self.post()
        self.b.decide_incoming(ref, True)
        def stop(store, plan, content, cancelled):
            self.a.cancel(ref)
            self.sync()
            self.assertTrue(cancelled())
            return answer(store, plan, content, cancelled)
        worker.work_one(self.b, task_fn=stop)
        self.sync()
        self.assertFalse((self.b.path/"copies"/ref["run_id"]).exists())
        self.assertEqual(self.a.detail(ref)["state"], "cancelled")

    @unittest.skipUnless(os.environ.get("COLLAB_TEST_VIDEO") == "1", "启用真实 CPU 样片与独立复验")
    def test_two_round_trip_calls(self):
        movie = self.a.post(self.b.id,"镜头",RENDER,video.render("camera"))
        self.sync()
        self.assertFalse(worker.work_one(self.b))
        self.b.decide_incoming(movie, True)
        worker.work_one(self.b)
        self.sync()
        info=self.call(self.b,"detail",ref=movie)
        result=info["job"]
        self.assertEqual(result["state"], "done",result["reason"])
        self.assertNotIn("preview.mp4",result["files"])
        self.assertLess(len(pack(result)),16384)
        delivery=result["delivery"]
        self.a.pickup(movie,delivery)
        self.sync()  # Receipt may arrive after opening the verification dialog.
        check=self.call(self.b,"verify",ref=movie,delivery=delivery,token=info["token"],
                        request_id="call_"+secrets.token_hex(16))["ref"]
        self.sync()
        self.assertEqual(self.a.detail(check)["state"],"waiting")
        self.assertEqual(self.a.detail(movie)["checks"][0]["ref"],check)
        with self.assertRaises(ValueError):
            self.a.request_verification(movie,delivery,"call_"+secrets.token_hex(16))
        self.a.decide_incoming(check,True)
        worker.work_one(self.a)
        self.sync()
        checked=self.b.detail(check)
        self.assertEqual(checked["state"],"done",checked["reason"])
        self.assertEqual(len(checked["proof"]["pictures"]),7)
        self.assertEqual(checked["proof"]["original_sha256"],result["proof"]["sha256"])
        self.b.pickup(check,checked["delivery"])
        self.b.pickup(check,checked["delivery"],ACCEPT)
        self.sync()
        self.assertIsNone(self.a.detail(movie)["review"])
        with self.assertRaises(ValueError):
            self.a.pickup(movie,delivery,ACCEPT)
        self.a.pickup(movie,delivery,dict(ACCEPT,played=True))
        self.sync()
        self.assertTrue(self.b.detail(movie)["review"]["played"])
        self.assertEqual(self.a.attention()+self.b.attention(),0)
