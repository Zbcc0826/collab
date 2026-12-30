"""Synthetic paired roots only. Never run SSH, a watcher or a model."""
from __future__ import annotations

import copy
import os
import random
import secrets
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from collab import peer_direct as direct, peer_link
from collab._test_vault import mock_vault, seed_grants, seed_pair
from collab.peer_model import ACTORS, AGY, CODEX, CURSOR, FILE, LINUX_PROJECT, MAX_INPUT, PROJECTS, TASK
from collab.peer_store import Store
from collab.peer_wire import Wire


def target(action, **fields):
    row = dict(action=action, agent=ACTORS[action], model="synthetic", modes=list(direct.MODES),
               busy=False, policy="test-v2")
    row.update(fields)
    return row


def mid(i):
    return f"dm_{i:032x}"


def request(a, b, i=1, action=CODEX, **fields):
    obj = dict(kind="request", action=action, agent=ACTORS[action], mode="note", request_id=mid(i),
               source=a.id, target=b.id, project=a.node["uid"], body="合成留言")
    obj.update(fields)
    return obj


def pair(a, b):
    key = secrets.token_bytes(32)
    outbound = [FILE, CURSOR, TASK, CODEX]
    inbound = [FILE, LINUX_PROJECT]
    seed_pair(a, b.id, b.node["label"], key, outbound, inbound)
    seed_pair(b, a.id, a.node["label"], key, inbound, outbound)


def round_trip(client, server):
    server.incoming(client.outgoing())
    return client.incoming(server.outgoing())


def queued(store, peer, flow="out"):
    with store.tx(False) as db:
        return [row["message_id"] for row in direct._waiting(db, flow, peer.id)]


class Direct(unittest.TestCase):
    def setUp(self):
        mock_vault(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.a = self.node("first")
        self.b = self.node("second", self.a.node["uid"])
        pair(self.a, self.b)
        self.expires = int(time.time()) + 3600
        direct.advertise(self.a, [target(LINUX_PROJECT), target(CODEX)])
        direct.advertise(self.b, [target(CODEX), target(AGY)])

    def node(self, name, uid=None):
        root = self.path / name
        root.mkdir()
        return Store.init(root, name, "default", cursor=True, uid=uid)

    def sessions(self, a=None, b=None, enabled=True):
        a, b = a or self.a, b or self.b
        client = direct.Session(a, b.id, initiator=True, direct=False)
        server = direct.Session(b, a.id, initiator=False, direct=enabled)
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        opening = client.outgoing()
        self.assertNotIn("direct", opening)
        server.incoming(opening)
        offer = server.outgoing()
        if enabled:
            self.assertIsNone(offer["direct"]["message"])
            self.assertIsNone(offer["direct"]["ack"])
            self.assertFalse(direct.capabilities(b, a.id)["supported"])
        else:
            self.assertNotIn("direct", offer)
        client.incoming(offer)
        round_trip(client, server)
        return client, server

    def send(self, i=1, **fields):
        return direct.enqueue(self.a, self.b.id, mid(i), request(self.a, self.b, i, **fields), expires=self.expires)

    def test_marker_only_on_fixed_serve_command(self):
        args = ("device", "preview/route")
        command = peer_link.ssh_command(*args, "serve", self.a.id)
        self.assertIn('export COLLAB_ROOT="$PWD" COLLAB_DIRECT_V2=1 && exec ', command[-1])
        self.assertTrue(command[-1].endswith("peer serve --peer " + self.a.id))
        self.assertNotIn("COLLAB_DIRECT", peer_link.ssh_command(*args, "enroll")[-1])
        for unsafe in ('./route', 'root;exit', 'bad"dir', 'a/../b'):
            with self.assertRaises(ValueError):
                peer_link.ssh_command("device", unsafe, "serve", self.a.id)

    def test_two_directions_same_id_no_legacy_delivery_or_execution(self):
        client, server = self.sessions()
        a, b = self.a, self.b
        self.assertEqual(direct.capabilities(a, b.id)["targets"], [target(CODEX)])
        self.assertEqual(direct.capabilities(b, a.id)["targets"], [target(LINUX_PROJECT)])
        self.assertTrue(self.send())
        self.assertFalse(self.send())
        reverse = request(b, a, action=LINUX_PROJECT, mode="task")
        self.assertTrue(direct.enqueue(b, a.id, mid(1), reverse, expires=self.expires))
        round_trip(client, server)
        round_trip(client, server)
        for src, dst, body in ((a, b, request(a, b)), (b, a, reverse)):
            self.assertEqual(queued(src, dst), [])
            row = dict(peer=src.id, message_id=mid(1), expires=self.expires, payload=body)
            self.assertEqual(direct.pending(Store(dst.root)), [row])
            self.assertEqual(dst.dashboard()["jobs"], [])
            self.assertEqual(dst.dashboard()["peers"][0]["pending"], 0)
            self.assertEqual(dst.outgoing(src.id)["seq"], 0)
            self.assertIsNone(dst.claim())
            self.assertTrue(direct.handled(dst, src.id, mid(1)))
            self.assertFalse(direct.handled(dst, src.id, mid(1)))
            self.assertEqual(direct.pending(dst), [])
        self.assertFalse(self.send())
        with self.assertRaisesRegex(ValueError, "内容已变化"):
            self.send(body="另一条")
        with self.assertRaisesRegex(ValueError, "内容已变化"):
            direct.enqueue(a, b.id, mid(1), request(a, b), expires=self.expires + 1)

    def test_grants_modes_catalog_lease_and_directional_control_messages(self):
        client, server = self.sessions()
        a, b = self.a, self.b
        direct.advertise(b, [target(CODEX, modes=["note"], busy=True)])
        round_trip(client, server)
        self.assertTrue(direct.capabilities(a, b.id)["targets"][0]["busy"])
        self.assertTrue(self.send())
        round_trip(client, server)
        for action in (AGY, LINUX_PROJECT, FILE, TASK, CURSOR):
            with self.assertRaises(ValueError):
                self.send(2, action=action)
        with self.assertRaises(ValueError):
            self.send(2, mode="append")
        with b.tx() as db:
            db.execute("UPDATE direct_local SET seen=?", (time.time() - direct.CATALOG_TTL,))
        round_trip(client, server)
        self.assertEqual(direct.capabilities(a, b.id)["targets"], [])
        with self.assertRaises(ValueError):
            self.send(2)
        direct.advertise(a, [])
        round_trip(client, server)
        receipt = request(a, b, kind="receipt")
        cancel = request(a, b, kind="cancel")
        self.assertTrue(direct.enqueue(b, a.id, mid(3), receipt, expires=self.expires))
        self.assertTrue(direct.enqueue(a, b.id, mid(4), cancel, expires=self.expires))
        with self.assertRaises(ValueError):
            direct.enqueue(a, b.id, mid(5), receipt, expires=self.expires)
        with self.assertRaises(ValueError):
            direct.enqueue(b, a.id, mid(6), cancel, expires=self.expires)
        round_trip(client, server)
        round_trip(client, server)
        self.assertEqual([m["payload"] for m in direct.pending(a)], [receipt])
        self.assertEqual([m["payload"] for m in direct.pending(b)], [cancel])
        direct.advertise(b, [target(CODEX)])
        self.assertEqual([m["payload"]["kind"] for m in direct.pending(b)], ["request", "cancel"])

    def test_lost_ack_after_handled_and_reopen_is_not_redelivered(self):
        client, server = self.sessions()
        self.send()
        server.incoming(client.outgoing())
        ack = server.outgoing()["direct"]["ack"]
        self.assertEqual(ack["message_id"], mid(1))
        direct.handled(self.b, self.a.id, mid(1))
        client.close()
        server.close()
        self.assertFalse(direct.capabilities(self.a, self.b.id)["online"])
        with self.assertRaises(ValueError):
            self.send(2)
        self.assertEqual(queued(self.a, self.b), [mid(1)])
        self.sessions(Store(self.a.root), Store(self.b.root))
        self.assertEqual(direct.pending(self.b), [])
        self.assertEqual(queued(self.a, self.b), [])
        self.assertFalse(self.send())

    def test_downgrade_holds_direct_queue_but_legacy_in_both_directions_works(self):
        a, b = self.a, self.b
        with self.assertRaises(ValueError):
            self.send()
        old_client, old_server = self.sessions()
        self.send()
        client, server = self.sessions(enabled=False)
        old_client.close()
        old_server.close()
        for src, dst in ((a, b), (b, a)):
            status = direct.capabilities(src, dst.id)
            self.assertTrue(status["online"])
            self.assertFalse(status["supported"])
            self.assertEqual(status["targets"], [])
            self.assertIn("1.0", status["reason"])
        with self.assertRaises(ValueError):
            self.send(2)
        one = a.post(b.id, "甲", FILE, b"a")
        two = b.post(a.id, "乙", FILE, b"b")
        round_trip(client, server)
        round_trip(client, server)
        self.assertEqual(b.detail(one)["state"], "queued")
        self.assertEqual(a.detail(two)["state"], "queued")
        self.assertEqual(direct.pending(b), [])
        self.assertEqual(queued(a, b), [mid(1)])
        self.sessions()
        self.assertEqual(len(direct.pending(b)), 1)
        self.assertEqual(queued(a, b), [])

    def test_unpaired_unnegotiated_and_revoked_nodes_deny(self):
        a, b = self.a, self.b
        third = self.node("third", a.node["uid"])
        with self.assertRaises(ValueError):
            direct.capabilities(a, third.id)
        pair(a, third)
        with self.assertRaises(ValueError):
            direct.enqueue(a, third.id, mid(1), request(a, third), expires=self.expires)
        client, server = self.sessions()
        self.send()
        reverse = request(b, a, action=LINUX_PROJECT)
        direct.enqueue(b, a.id, mid(1), reverse, expires=self.expires)
        round_trip(client, server)
        self.send(2)
        self.assertEqual(len(direct.pending(a)), 1)
        a.deactivate(b.id)
        self.assertEqual(direct.pending(a), [])
        with a.tx(False) as db:
            for table in ("direct_queue", "direct_routes"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table} WHERE peer=?", (b.id,)).fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.send(3)
        with self.assertRaises(ValueError):
            client.outgoing()
        with self.assertRaises(ValueError):
            direct.handled(a, b.id, mid(1))

    def test_third_node_cannot_read_or_ack_same_id(self):
        a, b = self.a, self.b
        c = self.node("third", a.node["uid"])
        pair(c, b)
        x, y = self.sessions()
        z, w = self.sessions(c, b)
        self.send()
        direct.enqueue(c, b.id, mid(1), request(c, b, body="丙"), expires=self.expires)
        round_trip(x, y)
        round_trip(z, w)
        self.assertEqual([m["peer"] for m in direct.pending(b, 1)], [a.id])
        direct.handled(b, c.id, mid(1))
        self.assertEqual([m["peer"] for m in direct.pending(b)], [a.id])
        x_packet = x.outgoing()
        x_packet["direct"]["message"] = dict(message_id=mid(2), payload=request(c, b, 2), expires=self.expires)
        y.incoming(x_packet)
        self.assertIsNone(y.outgoing().get("direct"))
        self.assertEqual([m["peer"] for m in direct.pending(b)], [a.id])
        self.assertTrue(direct.capabilities(b, c.id)["supported"])

    def test_bad_direct_frame_isolated_from_v1(self):
        a, b = self.a, self.b
        for key, value in (("version", 1), ("version", True), ("uid", "other"),
                           ("origin", b.id), ("target", a.id), ("ack", []),
                           ("targets", [target(CODEX, agent="agy")]), ("unsupported", True),
                           ("message", {"payload": {}})):
            with self.subTest(field=key):
                client, server = self.sessions()
                ref = a.post(b.id, "普通文件检查", FILE, b"clean")
                packet = client.outgoing()
                packet["direct"][key] = value
                server.incoming(packet)
                reply = server.outgoing()
                self.assertNotIn("direct", reply)
                client.incoming(reply)
                self.assertEqual(b.detail(ref)["state"], "queued")
                self.assertFalse(direct.capabilities(b, a.id)["supported"])
                self.assertEqual(direct.pending(b), [])
                self.assertEqual(a.dashboard()["peers"][0]["pending"], 0)

    def test_same_id_changed_content_or_ack_rejected_after_delivery(self):
        client, server = self.sessions()
        self.send()
        packet = client.outgoing()
        replay = copy.deepcopy(packet)
        server.incoming(packet)
        reply = server.outgoing()
        reply["direct"]["ack"]["fingerprint"] = "0" * 64
        client.incoming(reply)
        self.assertFalse(direct.capabilities(self.a, self.b.id)["supported"])
        self.assertEqual(queued(self.a, self.b), [mid(1)])
        direct.handled(self.b, self.a.id, mid(1))
        replay["direct"]["message"]["payload"]["body"] = "发生变化"
        server.incoming(replay)
        self.assertFalse(direct.capabilities(self.b, self.a.id)["supported"])
        self.assertNotIn("direct", server.outgoing())
        self.assertEqual(direct.pending(self.b), [])
        self.sessions()
        self.assertEqual(queued(self.a, self.b), [])
        self.assertEqual(direct.pending(self.b), [])

    def test_invalid_headers_secret_guard_sizes_and_ttl(self):
        a, b = self.a, self.b
        self.sessions()
        for fields in (dict(project="other"), dict(target=a.id), dict(source=b.id), dict(agent="anon"),
                       dict(kind="outside"), dict(kind="receipt"), dict(kind="cancel"), dict(mode="shell"),
                       dict(request_id=mid(33)), dict(body="字" * (direct.MAX_PAYLOAD // 3)), dict(body=2**64),
                       dict(body="password=synthetic-test-only"), dict(body=float("nan"))):
            with self.subTest(fields=list(fields)), self.assertRaises(ValueError):
                self.send(**fields)
        for expiry in (0, True, -1, int(time.time()) + direct.MAX_LIFETIME + 10):
            with self.assertRaises(ValueError):
                direct.enqueue(a, b.id, mid(1), request(a, b), expires=expiry)
        with self.assertRaises(ValueError):
            direct.enqueue(a, b.id, "dm_" + "F" * 32, request(a, b), expires=self.expires)
        for rows in ([target(TASK)], [target(CODEX), target(CODEX)], [target(CODEX, busy=1)],
                     [target(CODEX, model="password=synthetic-test")], [target(CODEX, modes=["note", "note"])],
                     [target(CODEX, modes=["instant"])], [target(CODEX, agent="cursor-cli")]):
            with self.assertRaises(ValueError):
                direct.advertise(b, rows)
        self.assertEqual(queued(a, b), [])
        with self.assertRaises(ValueError):
            direct.pending(a, True)
        self.assertEqual(direct.pending(a), [])

    def test_expiry_full_queue_and_unavailable_target_do_not_wake_old_worker(self):
        client, server = self.sessions()
        a, b = self.a, self.b
        with patch.object(direct, "MAX_PENDING", 1):
            self.send()
            with self.assertRaisesRegex(ValueError, "已满"):
                self.send(2)
            round_trip(client, server)
            self.send(2)
            round_trip(client, server)
            self.assertEqual(queued(a, b), [mid(2)])
            self.assertEqual([m["message_id"] for m in direct.pending(b, limit=1)], [mid(1)])
            self.assertTrue(direct.capabilities(a, b.id)["supported"])
            direct.handled(b, a.id, mid(1))
            round_trip(client, server)
            self.assertEqual(queued(a, b), [])
            self.assertEqual([m["message_id"] for m in direct.pending(b, limit=1)], [mid(2)])
        with patch.object(direct, "MAX_RECORDS", 2), self.assertRaisesRegex(ValueError, "已满"):
            self.send(3)
        self.send(3)
        direct.advertise(b, [])
        round_trip(client, server)
        self.assertEqual(queued(a, b), [mid(3)])
        self.assertEqual(direct.pending(b), [])
        with patch("time.time", return_value=self.expires + 1):
            self.assertFalse(direct.capabilities(a, b.id)["online"])
            self.assertEqual(direct.pending(b), [])
            self.assertEqual(queued(a, b), [])
            direct.advertise(b, [target(CODEX)])
            self.assertEqual(direct.pending(b), [])
        self.assertIsNone(b.claim())

    def test_concurrent_idempotence_and_denied_after_grant_withdrawal(self):
        client, server = self.sessions()
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(lambda _: self.send(), range(12))), 1)
        with self.b.tx() as db:
            db.execute("UPDATE links SET inbound='[]' WHERE id=?", (self.a.id,))
        round_trip(client, server)
        self.assertEqual(direct.pending(self.b), [])
        self.assertEqual(queued(self.a, self.b), [mid(1)])
        self.assertEqual(direct.capabilities(self.a, self.b.id)["targets"], [])
        with self.assertRaises(ValueError):
            self.send(2)

    def test_random_disconnect_retry_downgrade_and_handled_replay(self):
        seed = 20261230
        rng = random.Random(seed)
        a, b = self.a, self.b
        client, server = self.sessions()
        accepted, processed = set(), set()
        enabled = True
        trace = []
        try:
            for _ in range(96):
                action = rng.choice(("send", "send", "retry", "round", "round", "consume", "downgrade", "reopen"))
                trace.append(action)
                if action == "send":
                    i = rng.randrange(1, 10)
                    trace[-1] += str(i)
                    if enabled:
                        self.assertEqual(self.send(i), mid(i) not in accepted)
                        accepted.add(mid(i))
                    else:
                        with self.assertRaises(ValueError):
                            self.send(i)
                elif action == "round":
                    round_trip(client, server)
                elif action == "consume":
                    for message in direct.pending(b):
                        key = message["message_id"]
                        self.assertIn(key, accepted)
                        self.assertNotIn(key, processed)
                        self.assertTrue(direct.handled(b, a.id, key))
                        processed.add(key)
                else:
                    if action == "retry":
                        server.incoming(client.outgoing())
                        server.outgoing()  # simulate loss in transit
                    client.close()
                    server.close()
                    enabled = action != "downgrade"
                    client, server = self.sessions(enabled=enabled)
                self.assertEqual(b.dashboard()["jobs"], [])
            client, server = self.sessions()
            for _ in range(len(accepted) + 1):
                round_trip(client, server)
            self.assertEqual(queued(a, b), [])
            self.assertEqual({m["message_id"] for m in direct.pending(b)}, accepted - processed)
        except AssertionError as exc:
            self.fail(f"seed={seed} trace={trace!r} {exc}")

    def test_serve_marker_requires_exact_static_value(self):
        for value in ("", "0", "true", "1 ", "1"):
            with self.subTest(marker=value), patch.dict(os.environ, {"COLLAB_DIRECT_V2": value}), \
                    patch.object(peer_link, "Wire"), patch.object(peer_link, "exchange") as exchange:
                peer_link.serve(self.b, self.a.id)
                self.assertEqual(exchange.call_args.kwargs, {"initiator": False, "direct": value == "1"})

    def test_no_implicit_activation_or_unsolicited_first_delivery(self):
        a, b = self.a, self.b
        first = direct.Session(a, b.id, initiator=True, direct=False)
        self.addCleanup(first.close)
        responder = direct.Session(b, a.id, initiator=False, direct=True)
        self.addCleanup(responder.close)
        responder.incoming(first.outgoing())
        offer = responder.outgoing()
        offer["direct"]["message"] = dict(message_id=mid(1), expires=self.expires,
                                           payload=request(b, a, action=LINUX_PROJECT))
        first.incoming(offer)
        self.assertEqual(direct.pending(a), [])
        self.assertFalse(direct.capabilities(a, b.id)["supported"])
        self.assertNotIn("direct", first.outgoing())
        responder.incoming(first.outgoing())
        self.assertFalse(direct.capabilities(b, a.id)["supported"])
        self.assertNotIn("direct", responder.outgoing())

    def test_expiry_in_flight_and_suspended_clock_recover_without_new_grants(self):
        a, b = self.a, self.b
        client, server = self.sessions()
        soon = int(time.time()) + 2
        direct.enqueue(a, b.id, mid(1), request(a, b), expires=soon)
        delayed = client.outgoing()
        with patch("time.time", return_value=soon + 15):
            self.assertFalse(direct.capabilities(a, b.id)["online"])
            with self.assertRaises(ValueError):
                self.send(2)
            server.incoming(delayed)
            response = server.outgoing()
            self.assertIsNone(response["direct"]["ack"])
            client.incoming(response)
            self.assertTrue(direct.capabilities(a, b.id)["online"])
            self.assertEqual(direct.pending(b), [])
            self.assertTrue(self.send(2))
            round_trip(client, server)
            self.assertEqual([m["message_id"] for m in direct.pending(b)], [mid(2)])

    def test_old_revoke_multiple_nodes_and_non_list_grants_fail_closed(self):
        a, b = self.a, self.b
        c = self.node("third", a.node["uid"])
        pair(c, b)
        x, y = self.sessions()
        z, w = self.sessions(c, b)
        self.send()
        direct.enqueue(c, b.id, mid(1), request(c, b), expires=self.expires)
        round_trip(x, y)
        round_trip(z, w)
        with b.tx() as db:
            # Simulate the v1 rollback path, which has no direct-lane code.
            db.execute("UPDATE links SET enabled=0 WHERE id=?", (a.id,))
        self.assertEqual([m["peer"] for m in direct.pending(b)], [c.id])
        direct.advertise(b, [target(CODEX)])
        self.assertEqual(queued(b, a, "in"), [])
        with c.tx() as db:
            db.execute("UPDATE links SET outbound=? WHERE id=?", ('"not-codex.project"', b.id))
        with self.assertRaises(ValueError):
            direct.capabilities(c, b.id)

    def test_five_executor_ids_and_all_modes_have_exact_routes(self):
        a, b = self.a, self.b
        for source, remote in ((a, b), (b, a)):
            seed_grants(source, remote.id, list(PROJECTS), list(PROJECTS))
            direct.advertise(source, [target(action) for action in PROJECTS])
        client, server = self.sessions()
        expected = [(action, ACTORS[action], mode) for action in PROJECTS for mode in direct.MODES]
        for i, (action, _, mode) in enumerate(expected):
            self.send(i, action=action, mode=mode)
            direct.enqueue(b, a.id, mid(i), request(b, a, i, action, mode=mode), expires=self.expires)
        for _ in range(len(expected) + 1):
            round_trip(client, server)
        for local in (a, b):
            messages = [m["payload"] for m in direct.pending(local)]
            self.assertEqual([(m["action"], m["agent"], m["mode"]) for m in messages], expected)
            self.assertIsNone(local.claim())
            self.assertEqual(local.dashboard()["jobs"], [])

    def test_transport_only_pair_cannot_inherit_execution_privileges(self):
        a = self.a
        c = self.node("empty", a.node["uid"])
        key = secrets.token_bytes(32)
        seed_pair(a, c.id, "empty", key, [], [])
        seed_pair(c, a.id, "first", key, [], [])
        direct.advertise(c, [target(CODEX)])
        x, y = self.sessions(a, c)
        for sender, receiver in ((a, c), (c, a)):
            self.assertTrue(direct.capabilities(sender, receiver.id)["supported"])
            self.assertEqual(direct.capabilities(sender, receiver.id)["targets"], [])
        with self.assertRaises(ValueError):
            direct.enqueue(a, c.id, mid(1), request(a, c), expires=self.expires)
        packet = x.outgoing()
        packet["direct"]["message"] = dict(message_id=mid(1), expires=self.expires, payload=request(a, c))
        y.incoming(packet)
        self.assertIsNone(y.outgoing()["direct"]["ack"])
        self.assertEqual(direct.pending(c), [])
        self.assertIsNone(c.claim())

    def wire_pair(self, new_client, new_server):
        """Run exchange or the original v1 loop on each end of two local pipes."""
        a, b = self.a, self.b
        client_read, server_write = os.pipe()
        server_read, client_write = os.pipe()
        packets = {"client": [], "server": []}

        class TraceWire(Wire):
            def send(self, obj, **kw):
                transcript = packets["client" if self.initiator else "server"]
                if len(transcript) > 64:
                    raise AssertionError("one-shot sync did not terminate")
                transcript.append(copy.deepcopy(obj))
                super().send(obj, **kw)

        def responder():
            with os.fdopen(server_read, "rb", 0) as reader, os.fdopen(server_write, "wb", 0) as writer:
                wire = TraceWire(reader, writer, timeout=8)
                try:
                    if new_server:
                        peer_link.exchange(b, a.id, wire, initiator=False, direct=new_client)
                    else:
                        wire.handshake(b.id, a.id, b.pair_key(a.id), initiator=False)
                        while True:
                            b.incoming(a.id, wire.recv())
                            wire.send(b.outgoing(a.id))
                except peer_link.WireError as exc:
                    if exc.code != "eof":
                        raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(responder)
            with os.fdopen(client_read, "rb", 0) as reader, os.fdopen(client_write, "wb", 0) as writer:
                wire = TraceWire(reader, writer, timeout=8)
                if new_client:
                    peer_link.exchange(a, b.id, wire, initiator=True, stop=threading.Event(), once=True)
                else:
                    wire.handshake(a.id, b.id, a.pair_key(b.id), initiator=True)
                    for _ in range(4):
                        wire.send(a.outgoing(b.id))
                        a.incoming(b.id, wire.recv())
            worker.result(timeout=10)
        return packets

    def test_wire_v1_v2_matrix_no_new_field_visible_to_old_endpoint(self):
        a, b = self.a, self.b
        client, server = self.sessions()
        self.send()
        direct.enqueue(b, a.id, mid(2), request(b, a, 2, LINUX_PROJECT), expires=self.expires)
        client.close()
        server.close()
        for new_a, new_b in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(client=new_a, server=new_b):
                forward = a.post(b.id, "文件检查", FILE, b"forward")
                back = b.post(a.id, "反向检查", FILE, b"back")
                packets = self.wire_pair(new_a, new_b)
                self.assertNotIn("direct", packets["client"][0])
                self.assertEqual(b.detail(forward)["state"], "queued")
                self.assertEqual(a.detail(back)["state"], "queued")
                if new_a and new_b:
                    hello = packets["server"][0]["direct"]
                    self.assertEqual(hello["version"], 2)
                    self.assertIsNone(hello["message"])
                    self.assertEqual(packets["client"][1]["direct"]["message"]["message_id"], mid(1))
                    self.assertEqual(packets["server"][1]["direct"]["message"]["message_id"], mid(2))
                    self.assertEqual(queued(a, b) + queued(b, a), [])
                    self.assertEqual(len(direct.pending(a)), 1)
                    self.assertEqual(len(direct.pending(b)), 1)
                else:
                    for packet in packets["client"] + packets["server"]:
                        self.assertEqual(set(packet), {"uid", "seq", "ack", "event", "worker"})
                    self.assertEqual(direct.pending(a) + direct.pending(b), [])
                    self.assertEqual(queued(a, b) + queued(b, a), [mid(1), mid(2)])

    def test_wire_large_v1_packet_precedes_near_limit_direct_payload(self):
        a, b = self.a, self.b
        client, server = self.sessions()
        body = "字" * ((direct.MAX_PAYLOAD - 512) // 3)
        self.send(body=body)
        client.close()
        server.close()
        # Two offers force the second, v2-capable packet to be near the
        # legacy limit. The direct message must wait for the next frame.
        a.post(b.id, "先发", FILE, b"first")
        ref = a.post(b.id, "大文件", FILE, b"x" * MAX_INPUT)
        packets = self.wire_pair(True, True)
        self.assertIsNone(packets["client"][1]["direct"]["message"])
        self.assertEqual(b.detail(ref)["size"], MAX_INPUT)
        self.assertEqual(direct.pending(b)[0]["payload"]["body"], body)
        self.assertEqual(queued(a, b), [])


if __name__ == "__main__":
    unittest.main()
