"""Exercise three independent workspaces with no real SSH service or external agent."""
from __future__ import annotations

import contextlib
import copy
import http.client
import json
import secrets
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from collab import peer_link, peer_store, peer_worker
from collab._test_http import socketpair_http
from collab.overlay import peer_api, server
from collab.peer_actions import inspect_file
from collab.peer_model import FILE, CURSOR, MAX_INPUT, challenge, cursor_files, encode, pack
from collab.peer_store import Store
from collab.peer_worker import work_one

ACCEPT = {"verdict": "accept", "comment": "核对完成"}


def pump(a, b):
    for _ in range(256):
        out = a.outgoing(b.id)
        b.incoming(a.id, out)
        reply = b.outgoing(a.id)
        a.incoming(b.id, reply)
        if not out["seq"] and not reply["seq"]:
            return
    raise AssertionError("queues failed to drain")


def connect(a, b, cursor=False):
    key = secrets.token_bytes(32)
    allowed = [FILE, CURSOR] if cursor else [FILE]
    a.pair(b.id, b.node["label"], key, allowed, [FILE])
    b.pair(a.id, a.node["label"], key, [FILE], allowed)


class Nodes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.a = self.node("a", "sender")
        self.b = self.node("b", "remote", self.a.node["uid"])
        connect(self.a, self.b, cursor=True)

    def node(self, folder, name, uid=None):
        path = self.root / folder
        path.mkdir()
        return Store.init(path, name, "default", cursor=True, uid=uid)

    def send(self, data=b"example", action=FILE, subject="测试", **kwargs):
        return self.a.post(self.b.id, subject, action, data, **kwargs)

    def sync(self):
        pump(self.a, self.b)

    def delivered(self):
        ref = self.send()
        self.sync()
        self.assertTrue(work_one(self.b))
        self.sync()
        return ref, self.a.detail(ref)["delivery"]


class PeerStoreTests(Nodes):
    def test_explicit_init_private_files_and_independent_identity(self):
        self.assertFalse(peer_store.enabled(self.root))
        self.assertIsNone(peer_api.project(self.root))
        self.assertNotEqual(self.a.id, self.b.id)
        self.assertEqual(self.a.node["uid"], self.b.node["uid"])
        self.assertEqual(self.a.id, Store(self.a.root).id)
        self.assertEqual(self.a.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.a.path.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(ValueError):
            Store.init(self.a.root, "replacement", "default")
        with self.assertRaises(ValueError):
            self.node("bad", "sender", "wrong-project")
        self.a.path.chmod(0o755)
        with self.assertRaises(ValueError):
            Store(self.a.root)

    def test_worker_and_transport_are_distinct(self):
        self.sync()
        peer = self.a.dashboard()["peers"][0]
        self.assertTrue(peer["online"])
        self.assertFalse(peer["worker"])
        with peer_worker.exclusive(self.b, "executor.lock") as held:
            self.assertTrue(held)
            self.sync()
            self.assertTrue(self.a.dashboard()["peers"][0]["worker"])
            with peer_worker.exclusive(self.b, "executor.lock") as second:
                self.assertFalse(second)
        self.sync()
        self.assertFalse(self.a.dashboard()["peers"][0]["worker"])

    def test_both_directions_can_share_the_same_call_label_and_id(self):
        call = "call_" + "0"*32
        x = self.send(b"A", request_id=call)
        y = self.b.post(self.a.id, "测试", FILE, b"B", request_id=call)
        self.sync()
        for s in (self.a, self.b):
            self.assertTrue(work_one(s))
            self.assertFalse(work_one(s))
        self.sync()
        for issuer, receiver, ref in ((self.a, self.b, x), (self.b, self.a, y)):
            outcome = issuer.detail(ref)
            self.assertEqual(outcome["files"], receiver.detail(ref)["files"])
            self.assertEqual(issuer.dashboard()["attention"], 1)
            with self.assertRaises(ValueError):
                receiver.pickup(ref, outcome["delivery"])
            issuer.pickup(ref, outcome["delivery"])
            issuer.pickup(ref, outcome["delivery"], ACCEPT)
        self.sync()
        for s in (self.a, self.b):
            self.assertEqual(s.dashboard()["attention"], 0)
            for ref in (x, y):
                self.assertEqual(s.detail(ref)["review"], ACCEPT)
                self.assertEqual(len(s.detail(ref)["rounds"]), 1)

    def test_lost_ack_replay_restart_and_payload_change(self):
        ref = self.send(bytes(range(256))*2048)
        packet = self.a.outgoing(self.b.id)
        self.b.incoming(self.a.id, packet)
        self.b.outgoing(self.a.id)  # Simulate a committed receipt lost on the way back.
        self.b = Store(self.b.root)
        self.assertFalse(self.b.incoming(self.a.id, packet))
        changed = copy.deepcopy(packet)
        changed["event"]["data"] = ""
        with self.assertRaises(ValueError):
            self.b.incoming(self.a.id, changed)
        self.sync()
        self.assertTrue(work_one(self.b))
        self.sync()
        self.assertEqual([h["event"] for h in self.b.detail(ref)["history"]], ["queued", "running", "done"])
        self.assertEqual(self.a.detail(ref)["size"], MAX_INPUT)
        with self.assertRaises(ValueError):
            self.send(bytes(MAX_INPUT+1))

    def test_ack_cannot_skip_an_untransmitted_event(self):
        self.send()
        response = self.b.outgoing(self.a.id)
        response["ack"] = 1
        with self.assertRaises(ValueError):
            self.a.incoming(self.b.id, response)
        self.assertEqual(self.a.dashboard()["peers"][0]["pending"], 1)

    def test_duplicate_ui_requests_and_concurrent_workers(self):
        key = "call_"+secrets.token_hex(16)
        with ThreadPoolExecutor(max_workers=4) as pool:
            refs = list(pool.map(lambda _: self.send(request_id=key), range(8)))
        self.assertTrue(all(r == refs[0] for r in refs))
        with self.assertRaises(ValueError):
            self.send(b"different", request_id=key)
        self.sync()
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: self.b.claim(), range(4)))
        self.assertEqual(sum(bool(c) for c in claims), 1)

    def test_cancel_before_transfer_sends_no_payload(self):
        ref = self.send()
        self.a.cancel(ref)
        self.assertEqual(self.a.outgoing(self.b.id)["event"], {"kind":"skip"})
        self.sync()
        self.assertFalse(self.b.dashboard()["jobs"])
        self.assertEqual(self.a.detail(ref)["state"], "cancelled")
        self.assertNotEqual(ref, self.a.retry(ref))

    def test_cancel_offline_before_reconnect_precedes_worker(self):
        ref = self.send()
        packet = self.a.outgoing(self.b.id)
        self.b.incoming(self.a.id, packet)
        self.a.cancel(ref)
        self.b.incoming(self.a.id, packet)
        self.assertIsNone(self.b.claim())
        self.sync()
        self.assertFalse(work_one(self.b))
        self.assertEqual(self.a.detail(ref)["state"], "cancelled")
        self.assertEqual(self.b.detail(ref)["started"], 0)

    def test_cancel_running_and_late_completion(self):
        first = self.send()
        self.sync()
        self.b.claim()
        self.a.cancel(first)
        self.sync()
        self.assertTrue(self.b.cancelled(first))
        self.b.finish(first, files=inspect_file(b"example"))
        self.sync()
        self.assertEqual(self.a.detail(first)["state"], "cancelled")
        second = self.send()
        self.sync()
        work_one(self.b)
        self.a.cancel(second)
        self.sync()
        self.assertEqual(self.a.detail(second)["state"], "done")
        self.assertFalse(self.a.detail(second)["cancelling"])

    def test_worker_crash_never_reexecutes_an_ambiguous_run(self):
        ref = self.send()
        self.sync()
        self.b.claim()
        reopened = Store(self.b.root)
        reopened.recover()
        self.sync()
        self.assertIsNone(reopened.claim())
        self.assertEqual(self.a.detail(ref)["state"], "uncertain")
        with self.assertRaises(ValueError):
            self.a.retry(ref)

    def test_explicit_owner_decision_exact_round_and_retry(self):
        ref, receipt = self.delivered()
        with self.assertRaises(ValueError):
            self.a.pickup(ref, receipt, ACCEPT)
        with self.assertRaises(ValueError):
            self.a.pickup(ref, {**receipt, "manifest_digest":"0"*64})
        self.a.pickup(ref, receipt)
        self.a.status(self.b.id, "offline")
        with self.assertRaises(ValueError):
            self.a.pickup(ref, receipt, ACCEPT)
        self.sync()
        self.a.pickup(ref, receipt, {"verdict":"revise", "comment":"第二轮"})
        with self.assertRaises(ValueError):
            self.a.pickup(ref, receipt, ACCEPT)
        next_ref = self.a.retry(ref)
        self.assertEqual(ref["call_id"], next_ref["call_id"])
        self.assertNotEqual(ref["run_id"], next_ref["run_id"])
        with self.assertRaises(ValueError):
            self.a.retry(ref)
        self.sync()
        work_one(self.b)
        self.sync()
        with self.assertRaises(ValueError):
            self.a.pickup(next_ref, receipt)
        self.assertEqual(len(self.a.detail(ref)["rounds"]), 2)
        self.assertFalse(self.a.detail(next_ref)["acked"])
        self.assertEqual(self.a.detail(ref)["review"]["verdict"], "revise")

    def test_corrupted_delivery_not_visible_or_accepted(self):
        ref, receipt = self.delivered()
        self.a.pickup(ref, receipt)
        with self.a.tx() as db:
            result = json.loads(db.execute("SELECT result FROM jobs").fetchone()[0])
            result["files"]["report.txt"] = encode(b"changed")
            db.execute("UPDATE jobs SET result=?", (pack(result),))
        with self.assertRaises(ValueError):
            self.a.detail(ref)
        with self.assertRaises(ValueError):
            self.a.pickup(ref, receipt, ACCEPT)

    def test_third_node_same_name_cannot_import_or_route_another_pair(self):
        c = self.node("c", "remote", self.a.node["uid"])
        connect(self.a, c)
        self.assertEqual(len(self.a.dashboard()["peers"]), 2)
        ref = self.send()
        offer = self.a.outgoing(self.b.id)
        with self.assertRaises(ValueError):
            c.incoming(self.a.id, offer)
        self.sync()
        self.assertFalse(c.dashboard()["jobs"])
        foreign = self.b.outgoing(self.a.id)
        foreign.update(seq=1, ack=0, event=dict(kind="progress", ref=ref, state="running", reason="", result=None))
        with self.assertRaises(ValueError):
            self.a.incoming(c.id, foreign)
        self.assertEqual(self.a.detail(ref)["state"], "queued")

    def test_three_active_nodes_two_full_duplex_sessions(self):
        # Exercise real peer serve subprocesses over pipes. Only substitute the SSH launcher.
        c = self.node("third", "remote", self.a.node["uid"])
        connect(self.a, c)
        peers = (self.b, c)
        routes = {s.id: str(s.root) for s in peers}
        with self.a.tx() as db:
            for other in peers:
                db.execute("UPDATE links SET host=?,remote_dir='preview' WHERE id=?", (other.id,other.id))

        def local_pipe(host, directory, action, peer):
            self.assertEqual((directory, action, peer), ("preview", "serve", self.a.id))
            src = str(Path(__file__).resolve().parents[1])
            return [sys.executable, "-B", "-c",
                    "import sys;sys.path.insert(0,sys.argv[1]);"
                    "from collab.peer_store import Store;from collab.peer_link import serve;"
                    "serve(Store(sys.argv[2]),sys.argv[3])", src, routes[host], peer]

        def flush(other):
            peer_link.dial(self.a, other.id, threading.Event(), once=True)

        with patch.object(peer_link,"ssh_command",side_effect=local_pipe), ThreadPoolExecutor(max_workers=2) as pool:
            sent = [self.a.post(o.id,"out",FILE,str(i).encode()) for i,o in enumerate(peers)]
            back = [o.post(self.a.id,"in",FILE,str(i+2).encode()) for i,o in enumerate(peers)]
            list(pool.map(flush,peers))
            for i,o in enumerate(peers):
                self.assertEqual({j["ref"]["run_id"] for j in o.dashboard()["jobs"]},
                                 {sent[i]["run_id"],back[i]["run_id"]})
                self.assertEqual(o.detail(sent[i])["state"],"queued")
                self.assertEqual(self.a.detail(back[i])["peer"],o.id)
                self.assertEqual(o.dashboard()["peers"][0]["pending"],0)
                self.assertIsNone(o.claim())  # sync ended; no late, disconnected execution
            self.assertEqual(len(self.a.dashboard()["jobs"]),4)
            list(pool.map(flush,peers))
            self.assertEqual(len(self.a.dashboard()["jobs"]),4)

    def test_revoke_in_flight_suppresses_delivery(self):
        ref = self.send()
        self.sync()
        self.b.claim()
        self.b.deactivate(self.a.id)
        self.assertTrue(self.b.cancelled(ref))
        self.b.finish(ref, files=inspect_file(b"example"))
        self.assertNotIn("files", self.b.detail(ref))
        self.assertFalse(self.b.dashboard()["peers"][0]["enabled"])
        with self.assertRaises(ValueError):
            self.b.outgoing(self.a.id)
        with self.b.tx(False) as db:
            self.assertEqual(db.execute("SELECT length(secret) FROM links").fetchone()[0], 0)

    def test_revoked_sender_closes_tracking_but_keeps_completed_evidence(self):
        done, receipt = self.delivered()
        pending = self.send()
        self.sync()
        unsent = self.send()
        self.a.deactivate(self.b.id)
        for ref in (pending,unsent):
            self.assertEqual(self.a.detail(ref)["state"], "revoked")
            self.assertFalse(self.a.detail(ref)["cancelling"])
        self.assertEqual(self.a.detail(done)["delivery"],receipt)
        self.assertEqual(self.a.dashboard()["attention"], 0)
        self.assertEqual(self.a.attention(),0)
        self.assertFalse(self.a.dashboard(todo=True)["jobs"])
        with self.assertRaises(ValueError):
            self.a.pickup(done,receipt)

    def test_explicit_cancel_after_child_reap_differs_from_shutdown(self):
        for cancel, end in [(True,"cancelled"), (False,"uncertain")]:
            ref = self.send(b"", CURSOR)
            self.sync()
            self.b.decide_incoming(ref,True)
            def stopped(store, plan, is_stopping):
                if cancel:
                    self.a.cancel(ref)
                    self.sync()
                self.assertEqual(is_stopping(),cancel)
                raise peer_worker.Stopped()
            self.assertTrue(work_one(self.b,ask_fn=stopped))
            self.sync()
            for store in (self.a,self.b):
                self.assertEqual(store.detail(ref)["state"],end)
                self.assertNotIn("delivery",store.detail(ref))
        self.b.deactivate(self.a.id)
        self.assertEqual(self.b.detail(ref)["state"], "revoked")
        self.assertEqual(self.b.attention(),0)

    def test_project_mismatch_and_missing_binding_fail_closed(self):
        self.send()
        packet = self.a.outgoing(self.b.id)
        with self.assertRaises(ValueError):
            self.b.incoming(self.a.id, dict(packet, uid="p-"+"0"*28))
        (self.b.root/"projects.json").rename(self.b.root/"archive.json")
        with self.assertRaises(ValueError):
            self.b.incoming(self.a.id, packet)
        self.assertFalse((self.b.root/"projects.json").exists())

    def test_invalid_envelope_does_not_advance_or_commit_ack(self):
        self.send()
        self.b.post(self.a.id, "back", FILE, b"text")
        self.b.outgoing(self.a.id)
        p = self.a.outgoing(self.b.id)
        bad = copy.deepcopy(p)
        bad["ack"] = 1
        bad["event"]["plan"]["agent"] = "other"
        with self.assertRaises(ValueError):
            self.b.incoming(self.a.id, bad)
        link = self.b.link(self.a.id)
        self.assertEqual((link["received"],link["confirmed"]), (0,0))
        self.sync()

    def test_cursor_approval_scope_and_fixed_prompt(self):
        with self.assertRaises(ValueError):
            self.send(b"not allowed", CURSOR)
        with self.assertRaises(ValueError):
            self.b.post(self.a.id, "not authorized", CURSOR, b"")
        ref = self.send(b"", CURSOR, subject="do not pass this to the model")
        self.sync()
        called = []
        def ask(store, plan, cancelled):
            prompt, answer = challenge(plan)
            self.assertNotIn(plan["subject"], prompt)
            self.assertFalse(cancelled())
            called.append(prompt)
            return cursor_files(plan, answer)
        self.assertFalse(work_one(self.b, ask_fn=ask))
        self.assertEqual(self.b.dashboard()["attention"], 1)
        with self.assertRaises(ValueError):
            self.a.decide_incoming(ref, True)
        self.b.decide_incoming(ref, True)
        with self.assertRaises(ValueError):
            self.b.decide_incoming(ref, True)
        self.assertTrue(work_one(self.b, ask_fn=ask))
        self.assertFalse(work_one(self.b, ask_fn=ask))
        self.sync()
        self.assertEqual(len(called), 1)
        self.assertEqual(self.a.detail(ref)["state"], "done")
        self.assertNotIn("do not pass", self.a.detail(ref)["files"]["proof.json"])

    def test_cursor_decline_expiry_and_stale_connection(self):
        ref = self.send(b"", CURSOR)
        self.sync()
        self.b.status(self.a.id, "offline")
        with self.assertRaises(ValueError):
            self.b.decide_incoming(ref, True)
        self.b.decide_incoming(ref, False)
        self.sync()
        self.assertEqual(self.a.detail(ref)["state"], "cancelled")
        again = self.a.retry(ref)
        self.sync()
        self.b.decide_incoming(again, True)
        with self.b.tx() as db:
            db.execute("UPDATE jobs SET updated=updated-301 WHERE run_id=?", (again["run_id"],))
        self.assertFalse(work_one(self.b, ask_fn=Mock(side_effect=AssertionError)))
        self.sync()
        self.assertEqual(self.a.detail(again)["started"],0)
        self.assertEqual(self.a.detail(again)["state"],"cancelled")

    def test_interrupted_cursor_not_automatically_retried(self):
        ref = self.send(b"", CURSOR)
        self.sync()
        self.b.decide_incoming(ref, True)
        ask = Mock(side_effect=peer_worker.Interrupted())
        self.assertTrue(work_one(self.b, ask_fn=ask))
        self.assertFalse(work_one(self.b, ask_fn=ask))
        self.sync()
        self.assertEqual(self.a.detail(ref)["state"],"uncertain")
        ask.assert_called_once()

    def test_executor_can_confirm_stopped_but_not_create_a_delivery(self):
        ref = self.send(b"", CURSOR)
        self.sync()
        self.b.decide_incoming(ref, True)
        self.b.claim()
        with self.assertRaises(ValueError):
            self.b.reconcile(ref)
        self.b.finish(ref, reason="no result", uncertain=True)
        self.sync()
        self.assertEqual(self.b.dashboard()["attention"], 1)
        with self.assertRaises(ValueError):
            self.a.reconcile(ref)
        self.b.reconcile(ref)
        self.sync()
        for store in (self.a,self.b):
            detail = store.detail(ref)
            self.assertEqual(detail["state"], "failed")
            self.assertNotIn("delivery",detail)
            self.assertEqual([h["event"] for h in detail["history"]][-2:], ["uncertain","failed"])
        again = self.a.retry(ref)
        self.sync()
        self.assertEqual(self.b.detail(again)["state"],"waiting")
        self.assertFalse(work_one(self.b,ask_fn=Mock(side_effect=AssertionError)))

    def test_full_inbox_still_drains_cancellation(self):
        with patch.object(peer_store,"MAX_BACKLOG",1):
            first = self.send(b"", CURSOR)
            self.sync()
            second = self.send()
            self.sync()
            self.assertEqual(self.a.detail(second)["state"], "failed")
            self.a.cancel(first)
            self.sync()
            self.assertEqual(self.b.detail(first)["state"], "cancelled")

    def test_todo_and_paging_no_payload_on_dashboard(self):
        for i in range(51):
            self.send(b"secret content", subject=str(i))
        first = self.a.dashboard()
        self.assertEqual(len(first["jobs"]), 50)
        self.assertEqual(self.a.dashboard(first["more"])["jobs"][0]["subject"], "0")
        self.assertNotIn(encode(b"secret content"), pack(first))
        self.assertNotIn("secret", pack(first))
        self.assertFalse(self.a.dashboard(todo=True)["jobs"])

    def test_ssh_target_uses_fixed_action_and_verified_host(self):
        cmd = peer_link.ssh_command("my-device", "workspace/bin", "serve", self.a.id)
        self.assertIn("-oStrictHostKeyChecking=yes",cmd)
        self.assertIn("-oClearAllForwardings=yes",cmd)
        self.assertIn("-oForwardAgent=no",cmd)
        self.assertTrue(cmd[-1].endswith("peer serve --peer "+self.a.id))
        for host,folder in (("-option","ok"), ("not an alias","ok"), ("ok","../node"), ("ok","/absolute"),
                            ("ok","nested/../peer"), ("ok","other folder")):
            with self.assertRaises(ValueError):
                peer_link.ssh_command(host,folder,"enroll")
        with self.assertRaises(ValueError):
            peer_link.ssh_command("ok","node","other")


class PeerAPITests(Nodes):
    def setUp(self):
        super().setUp()
        self.handler = server.make_handler_class(self.a.root, quiet=True)
        self.port = 18892

    def request(self, body=None, *, path="/api/peer", expected=200, origin="local"):
        with socketpair_http(self.handler, self.port):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            with contextlib.closing(conn):
                headers = {"Content-Type": "application/json"}
                if origin is not None:
                    headers["Origin"] = ("http://127.0.0.1:%s" % self.port if origin == "local" else origin)
                # HTTP may close before an oversized body is transmitted.
                try:
                    conn.request("GET" if body is None else "POST", path, pack(body) if body is not None else None, headers)
                except BrokenPipeError:
                    if expected != 413:
                        raise
                response = conn.getresponse()
                payload = response.read()
                self.assertEqual(response.status, expected, payload[:180])
                if "application/json" in response.getheader("Content-Type"):
                    return json.loads(payload)
                return payload

    def order(self):
        return dict(op="send", project="default", peer=self.b.id, subject="任务", action=FILE, data=encode(b"sample"),
                    request_id="call_"+secrets.token_hex(16))

    def test_resource_loading_and_binding(self):
        self.assertEqual(self.request(path="/api/projects")["peer_project"], "default")
        self.assertIn(b"createPeers", self.request(path="/peers.js"))
        self.assertIn(b"#peer-feed", self.request(path="/peers.css"))
        self.assertNotIn(b".innerHTML", self.request(path="/peers.js"))
        self.request(path="/api/peer?project=other", expected=400)
        self.request(path="/api/peer?project=default&before=abc", expected=400)
        self.assertEqual(self.request(path="/api/peer?project=default")["jobs"], [])

    def test_owner_origin_and_exact_fields_required(self):
        form = self.order()
        self.request(form, origin=None, expected=403)
        self.request(form, origin="http://other.invalid", expected=403)
        self.request(dict(form, project="elsewhere"), expected=400)
        self.request(dict(form, command="forbidden"), expected=400)
        self.request(dict(form, action="unsupported"), expected=400)
        self.request(dict(form, action=CURSOR, prompt="forbidden", data=""), expected=400)
        self.request(dict(form, data="!"), expected=400)
        self.request(dict(form, data=encode(bytes(MAX_INPUT+1))), expected=400)
        self.assertFalse(self.a.dashboard()["jobs"])

    def test_byte_limit_and_browser_request_id(self):
        form = dict(self.order(), data=encode(bytes(MAX_INPUT)))
        ref = self.request(form)["ref"]
        self.assertEqual(self.request(form)["ref"], ref)
        self.request(dict(form,data=""),expected=400)
        self.request(dict(form,data="a"*(712*1024)),expected=413)
        self.assertEqual(len(self.a.dashboard()["jobs"]),1)

    def test_delivery_token_is_single_use_and_bound_to_state_and_round(self):
        ref, delivery = self.delivered()
        ref2, delivery2 = self.delivered()
        def read():
            return self.request(dict(op="detail",project="default",ref=ref))["token"]
        body = dict(op="pickup",project="default",ref=ref,delivery=delivery,token=read())
        self.request(dict(body, ref=ref2, delivery=delivery2),expected=400)
        self.request(body,expected=400)
        body["token"] = read()
        stale = read()
        self.request(body)
        review = dict(body,op="review",token=stale,review=ACCEPT)
        self.request(review,expected=400)
        self.request(dict(review, token=read(), delivery=delivery2),expected=400)
        self.request(dict(review, token=read(), review={"verdict":"reject","comment":""}),expected=400)
        self.request(dict(review,token=read()))
        self.sync()
        self.assertEqual(self.b.detail(ref)["review"], ACCEPT)
        self.assertIsNone(self.b.detail(ref2)["review"])

    def test_approvals_do_not_bypass_origin_restrictions(self):
        ref = self.b.post(self.a.id, "incoming", FILE, b"sample")
        self.sync()
        work_one(self.a)
        self.sync()
        data = self.request(dict(op="detail",project="default",ref=ref))
        self.request(dict(op="pickup",project="default",ref=ref,delivery=data["job"]["delivery"],
                          token=data["token"]), expected=400)


if __name__ == "__main__":
    unittest.main()
