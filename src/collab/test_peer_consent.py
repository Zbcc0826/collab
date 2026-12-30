"""No GUI interaction. Fake processes are used only in this module, with isolated fixture nodes."""
import io
import json
import secrets
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from collab import peer_consent as consent, peer_prompt, peer_vault, test_peers
from collab.peer_model import FILE, TASK, pack
from collab.test_peer_tasks_flow import pump


class Consent(test_peers.Nodes):
    def invite(self):
        c = self.node("c", "new", self.a.node["uid"])
        key = secrets.token_bytes(32)
        self.a._register(c.id, "new", key)
        c._register(self.a.id, "sender", key)
        rid = consent.request(self.a, c.id, "pair", dict(send=[FILE], receive=[FILE]))["id"]
        return c, rid

    def test_pair_is_unprivileged_until_either_device_confirms(self):
        c, rid = self.invite()
        self.assertIsNone(consent.pending(self.a))
        with self.assertRaises(ValueError):
            self.a.post(c.id, "task", FILE, b"x", sender="codex")
        pump(self.a, c)
        self.assertEqual(consent.pending(c)["id"], rid)
        self.assertEqual(consent.pending(self.a)["id"], rid)
        self.assertIsNone(consent.pending(self.b))
        consent._vote(c, rid, "approved")
        self.assertEqual(c.link(self.a.id)["inbound"], "[]")
        self.assertIsNone(consent.pending(c))
        pump(self.a, c)
        for own, peer in ((self.a, c), (c, self.a)):
            self.assertIsNone(consent.pending(own))
            self.assertEqual(consent.statuses(own)[0]["decided_by"], c.id)
            with self.assertRaises(ValueError):
                consent._vote(own, rid, "approved")
            self.assertEqual(json.loads(own.link(peer.id)["inbound"]), [FILE])
            with self.assertRaises(ValueError):
                own.post(peer.id, "task", TASK, b"x", sender="codex")
        self.assertEqual(self.a.dashboard()["attention"], 0)

    def test_only_requested_additions_in_correct_direction(self):
        request = self.a.enable(self.b.id, [TASK, FILE], [])
        self.assertEqual(request, self.a.enable(self.b.id, [TASK], []))
        self.sync()
        self.assertNotIn(TASK, self.b.link(self.a.id)["inbound"])
        consent._vote(self.b, request["id"], "approved")
        self.sync()
        self.assertIn(TASK, self.a.link(self.b.id)["outbound"])
        self.assertIn(TASK, self.b.link(self.a.id)["inbound"])
        self.assertNotIn(TASK, self.a.link(self.b.id)["inbound"])
        self.assertNotIn(TASK, self.b.link(self.a.id)["outbound"])
        with self.assertRaises(ValueError):
            self.a.enable(self.b.id, [TASK], [])

    def test_concurrent_votes_resolve_once(self):
        c, rid = self.invite()
        pump(self.a, c)
        consent._vote(c, rid, "approved")
        consent._vote(self.a, rid, "denied")
        pump(self.a, c)
        for node in (c, self.a):
            self.assertEqual(consent.statuses(node)[0]["state"], "denied")
            self.assertIsNone(consent.pending(node))
        self.assertEqual(c.link(self.a.id)["outbound"], "[]")
        again = consent.request(self.a, c.id, "pair", dict(send=[FILE], receive=[]))
        self.assertNotEqual(again["id"], rid)
        pump(self.a, c)
        self.assertEqual(consent.pending(c)["id"], again["id"])

    def test_tamper_and_stale_never_grant(self):
        c, rid = self.invite()
        pump(self.a, c)
        with patch("time.time", return_value=time.time()+consent.LIFETIME+1):
            self.assertIsNone(consent.pending(self.a))
            with self.assertRaises(ValueError):
                consent._vote(self.a, rid, "approved")
        with self.a.tx() as db:
            db.execute("UPDATE permits SET spec=replace(spec,?,?)", (FILE,TASK))
        with self.assertRaisesRegex(ValueError, "变化"):
            consent._vote(self.a, rid, "approved")
        with self.b.tx() as db, self.assertRaises(ValueError):
            consent.receive(self.b, db, self.b.link(self.a.id), dict(kind="permission",
                            ref=dict(run_id=rid), phase="vote", outcome="approved"))
        self.assertEqual(c.link(self.a.id)["inbound"], "[]")

    def test_device_removed_during_approval(self):
        c, rid = self.invite()
        pump(self.a,c)
        self.a.deactivate(c.id)
        self.assertIsNone(consent.pending(self.a))
        with self.assertRaises(ValueError):
            consent._vote(self.a, rid, "approved")
        self.assertEqual(consent.statuses(self.a)[0]["state"], "revoked")

    def test_visible_prompt_closes_and_replay_fails(self):
        c, rid = self.invite()
        pump(self.a, c)
        launched = []
        def fixture(*args):
            child = subprocess.Popen([sys.executable, "-B", "-c",
                'import sys,time;sys.stdin.read();print("shown",flush=True);time.sleep(15)'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
            launched.append(child)
            return child
        with patch.object(peer_prompt, "_launch", fixture):
            stop = threading.Event()
            t = threading.Thread(target=peer_prompt.prompt,args=(c,consent.pending(c),stop),daemon=True)
            t.start()
            try:
                for _ in range(150):
                    if consent.statuses(c)[0]["shown_at"]:
                        break
                    time.sleep(.02)
                self.assertTrue(consent.statuses(c)[0]["shown_at"])
                consent._vote(self.a, rid, "approved")
                pump(self.a, c)
                t.join(4)
                self.assertFalse(t.is_alive())
                self.assertEqual(consent.statuses(c)[0]["close_reason"], "withdrawn")
                self.assertIsNotNone(launched[0].poll())
                with self.assertRaises(ValueError):
                    consent._vote(c, rid, "approved")
            finally:
                stop.set()
                t.join(2)

    def test_existing_key_moves_only_after_verified_readback(self):
        key = secrets.token_bytes(32)
        with self.a.tx() as db:
            db.execute("UPDATE links SET secret=?", (key,))
        account = self.a._account(self.b.id)
        peer_vault.forget(account)
        with patch.object(peer_vault, "_backend", side_effect=OSError("backend failed")):
            with self.assertRaises(peer_vault.VaultError):
                self.a.secure()
            self.assertIn(key, self.a.file.read_bytes())
        with self.assertRaises(ValueError):
            self.a.pair_key(self.b.id)
        self.assertEqual(self.a.secure(), 1)
        self.assertEqual(self.a.secure(), 0)
        self.assertEqual(self.a.pair_key(self.b.id), key)
        self.assertNotIn("secret", self.a.link(self.b.id))
        self.assertNotIn(key, self.a.file.read_bytes())
        self.a.deactivate(self.b.id)
        with self.assertRaises(peer_vault.VaultError):
            peer_vault.get(account)
