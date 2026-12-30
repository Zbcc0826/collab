"""Owner lifecycle interleavings. Isolated nodes, in-process transport and synthetic responses only."""
from __future__ import annotations

import os
import random
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from collab import (owner_actions, owner_mail, owner_policy, owner_runner, owner_service as service,
                    owner_store as box, owner_view as view, peer_direct as direct)
from collab.overlay import workbench_api
from collab.overlay.workbench_api import Workbench
from collab.test_factory_sequences import Fixture, round_trip
from collab.test_owner_service import operation, send, verify
from collab.peer_model import CODEX
from collab.test_peer_direct import mid, target


class Network(Fixture):
    """Keep the real stores, business admission and sessions. Schedule only application delivery."""

    def __init__(self, stack, seed, triad=False):
        home = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, HOME=home, COLLAB_PRIVATE_DIR=home + "/private",
                                       COLLAB_ROOT=home, COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1"))
        super().__init__(stack, SimpleNamespace(lane="triad" if triad else "direct", seed=seed))
        self.rng = random.Random(seed)
        self.clock.localtime, self.clock.strftime = time.localtime, time.strftime
        for module in (owner_mail, owner_actions, owner_policy, box, view, service):
            stack.enter_context(patch.object(module, "time", self.clock))
        self.catalog = stack.enter_context(patch.object(owner_runner, "targets", return_value=[target(CODEX)]))
        self.runner = stack.enter_context(patch.object(owner_runner, "run", side_effect=self.answer))
        direct.advertise(self.b, self.catalog.return_value)
        self.links = {self.a: (self.x, self.y)}
        round_trip(self.x, self.y)
        if triad:
            self.links[self.c] = self.open(self.c)
        for store in [self.b, *self.links]:
            with box.database(store.root, write=True):
                pass

    @staticmethod
    def answer(root, project, agent, action, mode, body, data, cancelled):
        return dict(answer="回复 " + body, changes=None, results=[])

    def sync(self, src, dst, count):
        """Persist frames and their ACKs first. Deliver business receipts separately."""
        service._flush(src)
        for _ in range(count + 1):
            round_trip(*self.links[dst if src == self.b else src])
        messages = [p for p in direct.pending(dst, limit=64) if p["peer"] == src.id]
        if len(messages) != count:
            raise AssertionError((len(messages), count))
        return messages

    @staticmethod
    def consume(dst, packet):
        service.receive(dst, packet)
        direct.handled(dst, packet["peer"], packet["message_id"])

    def run(self, job):
        service._run(self.b.root, job, threading.Event())

    def reorder(self, packets):
        # Repeat after commit but before the receiver has cleared its queue.
        copies = list(packets) + self.rng.sample(packets, self.rng.randint(1, len(packets)))
        self.rng.shuffle(copies)
        return copies

    def close_link(self, src):
        for session in self.links[src]:
            session.close()


VERDICTS = {"accept": "通过", "revise": "需修改", "reject": "拒绝"}
FINISHED = ("queued", "running", "complete")
# The receiver's durable states, in causal order, and the expected fake model launches.
RACES = {
    "cancel-first": (("cancelled",), 0),
    "cancel-queued": (("queued", "cancelled"), 0),
    "cancel-claimed": (("queued", "running", "cancelled"), 0),
    "cancel-started": (("queued", "running", "cancelled"), 1),
    "cancel-late": (FINISHED, 1),
    "crash": (("queued", "running", "unknown"), 0),
    "expired": (("queued", "expired"), 0),
    "timeout": (("queued", "running", "timeout"), 1),
    "reconnect": (FINISHED, 1),
}


class OwnerSequences(unittest.TestCase):
    @staticmethod
    def reconnect(n, seconds=8*86400):
        n.close_link(n.a)
        n.clock.now += seconds
        direct.advertise(n.b, n.catalog.return_value)
        n.links[n.a] = n.open(n.a)
        for _ in range(12):
            service._flush(n.a)
            service._flush(n.b)
            round_trip(*n.links[n.a])
            service._ingest(n.a)
            service._ingest(n.b)

    def test_week_offline_reconciles_consumption_result_and_review_without_execution(self):
        # Lose connectivity either before enqueue, before the first frame, or
        # after transport ACK but before the application processes the inbox.
        for pause in ("outbox", "wire", "inbox"):
            with self.subTest(pause=pause), ExitStack() as stack:
                n = Network(stack, 405)
                a, b = n.a, n.b
                task = verify(a.root, send(1, "task", device=b.id))
                note = verify(a.root, send(2, "note", device=b.id))
                for packet in n.sync(a, b, 2):
                    n.consume(b, packet)
                job = service._next(b.root)
                for packet in n.sync(b, a, 3):
                    n.consume(a, packet)
                self.assertEqual(box.fetch(a.root, *box.key(task))["status"], "running")
                n.run(job)
                owner_mail.read(b.root, "default", "codex", *box.key(note))

                def stage(src, dst):
                    if pause == "wire":
                        service._flush(src)
                    elif pause == "inbox":
                        n.sync(src, dst, 2)
                    self.reconnect(n)

                stage(b, a)
                latest = box.fetch(a.root, *box.key(task))
                self.assertEqual(latest["status"], "complete")
                self.assertEqual(latest["snapshot_id"], box.fetch(b.root, *box.key(task))["snapshot_id"])
                self.assertTrue(box.fetch(a.root, *box.key(note))["seen"])
                verify(a.root, operation(latest, "pickup", 3))
                verify(a.root, operation(latest, "accept", 4))
                stage(a, b)
                self.assertEqual(box.fetch(b.root, *box.key(task))["verdict"], "accept")
                self.assertIsNone(service._next(b.root))
                n.runner.assert_called_once()

    def test_expiry_before_first_frame_is_provable_not_execution_failure(self):
        with ExitStack() as stack:
            n = Network(stack, 409)
            task = verify(n.a.root, send(1, "task", device=n.b.id))
            service._flush(n.a)
            self.reconnect(n, task["expires"] - n.clock.now + 15)
            row, = view.messages(n.a.root, "")["rows"]
            self.assertEqual(row["label"], "已过期")
            self.assertFalse(row["can_cancel"])
            item, = Workbench(n.a.root)._load(True)["tasks"]
            self.assertEqual((item["execution"], item["review"]), ("已过期", "未验证"))
            self.assertNotIn("执行失败", item["reason"])
            with self.assertRaises(ValueError):
                verify(n.a.root, operation(task, "cancel", 2))
            with self.assertRaises(LookupError):
                box.fetch(n.b.root, *box.key(task))
            n.runner.assert_not_called()

    def test_expiry_after_frame_is_unknown_until_real_receipt(self):
        with ExitStack() as stack:
            n = Network(stack, 407)
            task = verify(n.a.root, send(1, "task", device=n.b.id))
            service._flush(n.a)
            client, server = n.links[n.a]
            frame = client.outgoing()
            self.assertEqual(frame["direct"]["message"]["message_id"], task["id"])
            # Sent is durable, but neither a transport nor a business ACK is available.
            self.reconnect(n, task["expires"] - n.clock.now + 15)
            row, = view.messages(n.a.root, "")["rows"]
            self.assertEqual(row["label"], "状态待核对")
            self.assertFalse(row["can_cancel"])
            with self.assertRaises(ValueError):
                verify(n.a.root, operation(task, "cancel", 2))
            n.runner.assert_not_called()

    def test_unanswered_stop_expires_into_unknown_then_resolves(self):
        with ExitStack() as stack:
            n = Network(stack, 413)
            task = verify(n.a.root, send(1, "task", device=n.b.id))
            packet, = n.sync(n.a, n.b, 1)
            n.consume(n.b, packet)
            job = service._next(n.b.root)
            for packet in n.sync(n.b, n.a, 2):
                n.consume(n.a, packet)
            verify(n.a.root, operation(task, "cancel", 3))
            self.reconnect(n)
            row, = view.messages(n.a.root, "")["rows"]
            self.assertEqual(row["label"], "状态待核对")
            self.assertEqual(view._task(row)[0]["execution"], "未知")
            n.run(job)
            self.reconnect(n)
            after, = view.messages(n.a.root, "")["rows"]
            self.assertEqual(after["label"], "已回复")
            self.assertFalse(after["uncertain"])
            n.runner.assert_called_once()

    def test_only_unacknowledged_dispositions_reissued_after_lost_ack(self):
        with ExitStack() as stack:
            n = Network(stack, 419)
            a, b = n.a, n.b
            note = verify(a.root, send(1, "note", device=b.id))
            packet, = n.sync(a, b, 1)
            n.consume(b, packet)
            self.reconnect(n, 1)
            owner_mail.read(b.root, "default", "codex", *box.key(note))
            service._flush(b)
            # Commit the read receipt at A. Drop A's ACK before B can see it.
            client, server = n.links[a]
            frame = server.outgoing()
            mid1 = frame["direct"]["message"]["message_id"]
            client.incoming(frame)
            service._ingest(a)
            read = box.fetch(a.root, *box.key(note))
            self.assertTrue(read["seen"])
            self.reconnect(n)
            self.assertEqual(box.fetch(a.root, *box.key(note)), read)
            with b.tx(False) as db:
                rows = db.execute("SELECT message_id,body FROM direct_queue WHERE flow='out'").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertNotEqual(rows[0]["message_id"], mid1)
                self.assertIsNone(rows[0]["body"])
            with box.database(a.root) as db:
                receipts, = db.execute("SELECT count(*) FROM events WHERE event='receipt'").fetchone()
                self.assertEqual(receipts, 2)  # Delivered, then read once.
            n.runner.assert_not_called()

    def test_week_offline_revoke_drops_pending_dispositions(self):
        with ExitStack() as stack:
            n = Network(stack, 421)
            a, b = n.a, n.b
            task = verify(a.root, send(1, "task", device=b.id))
            packet, = n.sync(a, b, 1)
            n.consume(b, packet)
            n.run(service._next(b.root))
            service._flush(b)
            n.close_link(a)
            b.deactivate(a.id)
            n.clock.now += 8*86400
            direct.advertise(b, n.catalog.return_value)
            service._flush(b)
            with b.tx(False) as db:
                self.assertFalse(db.execute("SELECT 1 FROM direct_queue WHERE peer=?", (a.id,)).fetchone())
            redacted, = view.messages(b.root, "")["rows"]
            self.assertEqual(redacted["label"], "已撤权")
            self.assertFalse(redacted["snapshot_id"])
            self.assertFalse(box.fetch(a.root, *box.key(task))["snapshot_id"])
            n.runner.assert_called_once()

    def receipts(self, net, sender, states, notes=0):
        """Model each request's highest receipt. Duplicate/late deliveries may not change its state."""
        packets = net.sync(net.b, sender, len(states) + notes)
        expected = [(mid(1), i + 1, state) for i, state in enumerate(states)]
        expected += [(mid(2), i + 1, "received") for i in range(notes)]
        self.assertCountEqual([(p["payload"]["request_id"], p["payload"]["seq"], p["payload"]["status"])
                               for p in packets], expected)
        self.assertTrue(all(p["payload"]["kind"] == "receipt" for p in packets))
        seen = {}
        for p in net.reorder(packets):
            msg = p["payload"]
            rid = msg["request_id"]
            seen[rid] = max(msg["seq"], seen.get(rid, 0))
            net.consume(sender, p)
            row = box.fetch(sender.root, sender.id, rid)
            seq = seen[rid]
            self.assertEqual(row["seq"], seq)
            if rid == mid(2):
                self.assertEqual(row["status"], "received")
                self.assertEqual(bool(row["seen"]), seq == 2)
                continue
            self.assertEqual(row["status"], states[seq - 1])
            self.assertEqual(bool(row["snapshot_id"]), row["status"] == "complete")
            self.assertFalse(row["picked"] or row["verdict"])
        return box.fetch(sender.root, sender.id, mid(1))

    def two_senders(self, seed):
        with ExitStack() as stack:
            n = Network(stack, seed, triad=True)
            b = n.b
            senders = n.rng.sample([n.a, n.c], 2)
            modes = n.rng.sample(["question", "task"], 2)
            actors = {src: str(i) for i, src in enumerate(senders)}
            originals = {}
            pending = []
            for src, mode in zip(senders, modes):
                for i, kind in [(1, mode), (2, "note")]:
                    draft = send(i, kind, body=kind + " " + actors[src], device=b.id)
                    row = verify(src.root, draft)
                    if i == 1:
                        originals[src] = row
                    self.assertEqual(verify(src.root, draft)["run_id"], row["run_id"])
                    with self.assertRaises(ValueError):
                        verify(src.root, dict(draft, body="冲突"))
                pending.extend(n.sync(src, b, 2))
                self.assertFalse(box.fetch(src.root, src.id, mid(1))["delivered"])
            n.close_link(n.a)
            n.links[n.a] = n.open(n.a)
            for packet in n.reorder(pending):
                n.consume(b, packet)
            self.assertEqual(len(view.messages(b.root, "default")["rows"]), 4)
            self.assertEqual(len({row["call_id"] for row in originals.values()}), 2)
            self.assertEqual(len({row["run_id"] for row in originals.values()}), 2)
            self.assertEqual(len(owner_mail.list_for(b.root, "default", "codex")), 2)
            reader = n.rng.choice(senders)
            for _ in range(2):
                result = owner_mail.read(b.root, "default", "codex", reader.id, mid(2))
                self.assertEqual(result["body"], "note " + actors[reader])
            unread, = owner_mail.list_for(b.root, "default", "codex")
            self.assertNotEqual(unread["source"], reader.id)
            for _ in range(2):
                n.run(service._next(b.root))
            self.assertIsNone(service._next(b.root))
            self.assertEqual(n.runner.call_count, 2)
            verdicts = dict(zip(senders, n.rng.sample(list(VERDICTS), 2)))
            for src, mode in zip(senders, modes):
                row = self.receipts(n, src, FINISHED, notes=2 if src == reader else 1)
                self.assertEqual(row["run_id"], originals[src]["run_id"])
                self.assertEqual(box.unpack(row["result"])["answer"], "回复 " + mode + " " + actors[src])
                self.assertEqual(row["snapshot_id"], box.fetch(b.root, src.id, mid(1))["snapshot_id"])
                board = Workbench(src.root)
                for i, action in enumerate(("pickup", verdicts[src]), 3):
                    self.assertEqual(board._load(False)["tasks"][0]["review"], "未验证")
                    verify(src.root, operation(row, action, i))
                    task, = board._load(False)["tasks"]
                    self.assertEqual(task["delivery"], "已查收")
                    self.assertEqual(task["review"], VERDICTS.get(action, "未验证"))
            packets = [p for src in senders for p in n.sync(src, b, 2)]
            reviewed = set()
            for packet in n.reorder(packets):
                src = next(s for s in senders if s.id == packet["peer"])
                other = next(s for s in senders if s != src)
                with self.assertRaises(ValueError):
                    service.receive(b, dict(packet, peer=other.id))
                n.consume(b, packet)
                if packet["payload"]["verdict"]:
                    reviewed.add(src)
                copied = box.fetch(b.root, src.id, mid(1))
                self.assertTrue(copied["picked"])
                self.assertEqual(copied["verdict"], verdicts[src] if src in reviewed else None)
            tasks = Workbench(b.root)._load(False)["tasks"]
            self.assertEqual(len(tasks), 2)
            for src, original in originals.items():
                row, = [item for item in tasks if item["run_id"] == original["run_id"]]
                self.assertEqual((row["peer"], row["review"]), (src.id, VERDICTS[verdicts[src]]))
                self.assertEqual(row["stage"] == "done", verdicts[src] == "accept")
            self.assertNotEqual(tasks[0]["snapshot_id"], tasks[1]["snapshot_id"])
            self.assertIsNone(service._next(b.root))
            self.assertEqual(n.runner.call_count, 2)

    def test_same_ids_on_two_senders_shuffled_receipts_and_reviews(self):
        for seed in (31, 59, 79):
            with self.subTest(seed=seed):
                self.two_senders(seed)

    def race(self, seed):
        with ExitStack() as stack:
            n = Network(stack, seed)
            a, b = n.a, n.b
            phase = n.rng.choice(tuple(RACES))
            states, launches = RACES[phase]
            draft = send(1, n.rng.choice(["task", "question"]), device=b.id)
            original = verify(a.root, draft)
            packet, = n.sync(a, b, 1)
            if phase != "cancel-first":
                n.consume(b, packet)
            if phase.startswith("cancel"):
                cancel = operation(original, "cancel", 3)
                request = verify(a.root, cancel)
                self.assertNotEqual(request["status"], "cancelled")
                self.assertEqual(view.messages(a.root, "")["rows"][0]["label"], "已请求中止")
            def deliver_stop():
                packets = n.sync(a, b, 2 if phase == "cancel-first" else 1)
                stop, = [p for p in packets if p["payload"]["kind"] == "cancel"]
                return stop
            if phase in ("cancel-first", "cancel-queued"):
                stop = deliver_stop()
                if phase == "cancel-first":
                    n.consume(b, stop)
                    n.consume(b, packet)
                # cancel-queued deliberately leaves the durable stop between
                # the last _ingest and _next. The claim must observe it.
            if phase in ("reconnect", "expired"):
                n.close_link(a)
                self.assertIsNone(service._next(b.root))
                self.assertEqual(Workbench(a.root)._load(True)["tasks"][0]["execution"], "未知")
                if phase == "expired":
                    n.clock.now = original["expires"] + 1
                    direct.advertise(b, n.catalog.return_value)
                n.links[a] = n.open(a)
            job = service._next(b.root)
            self.assertEqual(bool(job), "running" in states)
            if job:
                if phase == "cancel-claimed":
                    stop = deliver_stop()  # queued between the claim and actual execution
                elif phase == "cancel-started":
                    def after_start(*args):
                        nonlocal stop
                        stop = deliver_stop()
                        n.consume(b, stop)
                        return n.answer(*args)
                    n.runner.side_effect = after_start
                elif phase == "timeout":
                    n.runner.side_effect = owner_runner.Uncertain("合成超时", kind="timeout")
                elif phase == "crash":
                    with box.database(b.root, write=True) as db:
                        service._recover(db)
                n.run(job)
                if phase == "cancel-late":
                    stop = deliver_stop()
                    n.consume(b, stop)
            if phase != "expired":
                service.receive(b, packet)
            if phase.startswith("cancel"):
                service.receive(b, stop)
            self.assertIsNone(service._next(b.root))
            self.assertEqual(n.runner.call_count, launches)
            final = self.receipts(n, a, states)
            self.assertEqual(final["status"], states[-1])
            self.assertEqual(verify(a.root, draft)["run_id"], original["run_id"])
            task, = Workbench(a.root)._load(False)["tasks"]
            self.assertEqual(task["run_id"], original["run_id"])
            self.assertEqual(task["delivery"], "待查收" if states[-1] == "complete" else "未交付")
            self.assertEqual(task["review"], "未验证")
            self.assertIsNone(service._next(b.root))
            self.assertEqual(n.runner.call_count, launches)
            return phase

    def test_cancel_expiry_disconnect_and_late_receipts(self):
        covered = set()
        for seed in (0, 1, 2, 3, 5, 6, 7, 9, 17):
            with self.subTest(seed=seed, phase=random.Random(seed).choice(tuple(RACES))):
                covered.add(self.race(seed))
        self.assertEqual(covered, set(RACES))

    def test_revocation_overrides_immediate_workbench_refresh(self):
        with ExitStack() as stack:
            n = Network(stack, 193)
            a, b = n.a, n.b
            row = verify(a.root, send(1, "task", device=b.id))
            packet, = n.sync(a, b, 1)
            n.consume(b, packet)
            n.run(service._next(b.root))
            self.receipts(n, a, FINISHED)
            board = Workbench(a.root)
            # Invalidate authorization immediately even inside the manual refresh cooldown.
            with patch.object(workbench_api, "time", SimpleNamespace(time=n.clock.time, monotonic=n.clock.time)):
                before, = board._load(True)["tasks"]
                self.assertEqual(before["subject"], row["subject"])
                a.deactivate(b.id)
                with self.assertRaises(ValueError):
                    view.detail(a.root, "default", a.id, row["id"])
                for force in (False, True):
                    after, = board._load(force)["tasks"]
                    self.assertEqual(after["device_status"], "已撤权")
                    self.assertNotEqual(after["subject"], row["subject"])
                    self.assertFalse(after["snapshot_id"])

    def busy_inbox(self, stack, count):
        """Queue valid requests on two links before the next business tick."""
        n = Network(stack, 193, triad=True)
        for i in range(count):
            verify(n.a.root, send(i + 10, "note", device=n.b.id))
        service._flush(n.a)
        for _ in range(count + 1):
            round_trip(n.x, n.y)
        self.assertEqual(len(direct.pending(n.b, limit=64)), count)
        request = verify(n.c.root, send(1, "task", device=n.b.id))
        service._flush(n.c)
        round_trip(*n.links[n.c])
        return n, request

    def test_offline_full_inbox_does_not_starve_another_sender(self):
        with ExitStack() as stack:
            n, request = self.busy_inbox(stack, 64)
            n.close_link(n.a)
            for _ in range(2):
                service._ingest(n.b)
            job = service._next(n.b.root)
            self.assertIsNotNone(job, "the other device's pending work is stranded")
            self.assertEqual(box.key(job), box.key(request))
            n.run(job)
            self.assertEqual(n.runner.call_count, 1)
            self.assertIsNone(service._next(n.b.root))
            n.links[n.a] = n.open(n.a)
            for _ in range(2):
                service._ingest(n.b)
            self.assertEqual(len(view.messages(n.b.root, "default", limit=100)["rows"]), 65)
            self.assertIsNone(service._next(n.b.root))

    def test_cancel_at_batch_boundary_is_observed_before_claim(self):
        with ExitStack() as stack:
            n, request = self.busy_inbox(stack, 63)
            verify(n.c.root, operation(request, "cancel", 2))
            service._flush(n.c)
            round_trip(*n.links[n.c])
            with n.b.tx(False) as db:
                queued = [row["kind"] for row in direct._waiting(db, "in", n.c.id)]
            self.assertCountEqual(queued, ["request", "cancel"])
            for _ in range(2):
                # Same order as the active worker. A complete batch must not hide
                # a cancellation which the transport has already acknowledged.
                service._ingest(n.b)
                job = service._next(n.b.root)
                self.assertIsNone(job and job["status"], "claim despite persisted cancellation")
            self.assertEqual(box.fetch(n.b.root, *box.key(request))["status"], "cancelled")
            n.runner.assert_not_called()

    def test_offline_outbox_does_not_block_an_online_destination(self):
        with ExitStack() as stack:
            n = Network(stack, 193, triad=True)
            for dst in (n.a, n.c):
                direct.advertise(dst, n.catalog.return_value)
                round_trip(*n.links[dst])
            # Fill a whole sender batch. Only A disconnects, C is still live.
            for i in range(256):
                verify(n.b.root, send(i + 10, "note", device=n.a.id))
            task = verify(n.b.root, send(1, "task", device=n.c.id))
            n.close_link(n.a)
            for _ in range(2):
                service._flush(n.b)
                round_trip(*n.links[n.c])
                service._ingest(n.c)
            job = service._next(n.c.root)
            self.assertIsNotNone(job, "a disconnected destination blocked another device")
            self.assertEqual(box.key(job), box.key(task))
            service._run(n.c.root, job, threading.Event())
            n.runner.assert_called_once()
            self.assertIsNone(service._next(n.a.root))

    def test_late_append_and_reply_cannot_change_a_new_request(self):
        with ExitStack() as stack:
            n = Network(stack, 987)
            a, b = n.a, n.b
            first = verify(a.root, send(1, "task", device=b.id, body="第一份样例"))
            n.consume(b, n.sync(a, b, 1)[0])
            job = service._next(b.root)
            for p in n.sync(b, a, 2):
                n.consume(a, p)
            link = dict(origin=box.origin(first), call_id=first["call_id"], run_id=first["run_id"])
            verify(a.root, send(3, "append", device=b.id, link=link))
            n.run(job)  # The old job completes while the append is still in flight.
            second = verify(a.root, send(4, "task", device=b.id, body="第二份样例"))
            for p in n.reorder(n.sync(a, b, 2)):
                n.consume(b, p)
            new_job = service._next(b.root)
            self.assertEqual(new_job["run_id"], second["run_id"])
            held = []
            for p in n.sync(b, a, 4):
                if p["payload"]["request_id"] == mid(4):
                    n.consume(a, p)
                else:
                    held.append(p)
            self.assertEqual(len(held), 2)
            self.assertEqual(owner_mail.list_for(b.root, "default", "codex"), [])
            link = dict(origin=box.origin(second), call_id=second["call_id"], run_id=second["run_id"])
            verify(a.root, send(5, "append", device=b.id, link=link))
            n.consume(b, n.sync(a, b, 1)[0])
            unread, = owner_mail.list_for(b.root, "default", "codex")
            self.assertEqual((unread["id"], unread["link"]), (mid(5), link))
            n.run(new_job)
            latest = [p for p in n.sync(b, a, 4) if p not in held]
            self.assertEqual(len(latest), 2)
            for p in n.reorder(latest):
                n.consume(a, p)
            done = box.fetch(a.root, *box.key(second))
            verify(a.root, operation(done, "pickup", 6))
            verify(a.root, operation(done, "accept", 7))
            board = Workbench(a.root)
            approved = next(t for t in board._load(False)["tasks"] if t["run_id"] == done["run_id"])
            self.assertEqual(approved["review"], "通过")
            for p in n.reorder(held):
                n.consume(a, p)
                tasks = board._load(False)["tasks"]
                self.assertEqual(len(tasks), 2)
                self.assertIn(approved, tasks)
            self.assertEqual(box.fetch(a.root, a.id, mid(3))["status"], "blocked")
            self.assertEqual(box.fetch(a.root, a.id, mid(5))["status"], "received")
            for row, reply, decision in ((first, "第一份样例", "未验证"), (second, "第二份样例", "通过")):
                detail = view.task_detail(a.root, "default", box.origin(row), row["call_id"], row["run_id"])
                self.assertEqual((detail["output"], detail["review"]), ("回复 " + reply, decision))
            self.assertEqual(n.runner.call_count, 2)
