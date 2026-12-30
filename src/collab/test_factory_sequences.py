"""Deterministic state transitions over isolated stores. No SSH, service, model or native prompt.

The oracle and the seeded generator use only the transition tables below.
The implementation is driven through Store/Session after the authenticated
wire boundary (the four real wire combinations live in test_peer_direct).
"""
from __future__ import annotations

import contextlib
import copy
import json
import random
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

from collab import _test_vault, peer_consent, peer_direct, peer_model, peer_store
from collab.peer_actions import inspect_file
from collab.peer_model import CODEX, FILE, RENDER, reference
from collab.peer_store import Store

# No generated choice depends on the implementation's state. A deleted step
# with unsatisfied preconditions is invalid, not a reproduction of a failure.
LEGACY = {
    "start": {"prepare": "prepared", "post": "sending"},
    "prepared": {"dispatch": "sending", "cancel": "not-sent"},
    "sending": {"lose-ack": "lost", "sync": "queued", "cancel": "not-sent"},
    "lost": {"replay": "queued"},
    "queued": {"claim": "running", "disconnect": "offline", "cancel": "cancelled"},
    "offline": {"resume": "queued-again", "cancel": "cancelled"},
    "queued-again": {"claim": "running"},
    "running": {"cancel": "cancel-in-flight", "finish": "done", "recover": "unknown",
                "timeout": "unknown", "revoke": "revoked"},
    "cancel-in-flight": {"sync": "cancel-at-worker", "finish": "done"},
    "cancel-at-worker": {"finish": "cancelled"},
    "unknown": {"reconcile": "failed"},
    "done": {"pickup": "picked", "request-grant": "separate"},
    "separate": {"deny-grant": "still-done"},
    "still-done": {"pickup": "picked"},
    "picked": {"accept": "accepted", "revise": "revised"},
    "accepted": {"request-export": "pending"},
    "pending": {"expire": "expired", "revoke": "revoked-export"},
    "revised": {"retry": "next"},
    "failed": {"retry": "next"},
    "cancelled": {"retry": "next"},
    "next": {"late": "protected"},
}
DIRECT = {
    "start": {"enqueue": "sent"},
    "sent": {"lose-ack": "lost", "downgrade": "legacy", "expire": "expired", "early-ack": "blocked-ack"},
    "blocked-ack": {"reconnect": "delivered"},
    "lost": {"handle": "consumed", "replay": "delivered", "alter": "blocked", "revoke": "revoked"},
    "consumed": {"replay": "confirmed", "reconnect": "confirmed", "reply-first": "replied"},
    "replied": {"replay": "confirmed-reply"},
    "blocked": {"reconnect": "delivered"},
    "legacy": {"reconnect": "delivered"},
    "delivered": {"handle": "confirmed", "expire": "expired"},
}
TRIAD = {
    "start": {"send-a": "a-first", "send-c": "c-first"},
    "a-first": {"send-c": "both"},
    "c-first": {"send-a": "both"},
    "both": {"cross-target": "checked"},
    "checked": {"revoke-a": "only-c", "revoke-c": "only-a"},
    "only-a": {"finish": "finished"},
    "only-c": {"finish": "finished"},
}
GRAPHS = {"legacy": LEGACY, "direct": DIRECT, "triad": TRIAD}
CALL, MID = "call_" + "a"*32, "dm_" + "b"*32
AGENT, SUBJECT, DATA = "codex", "合成清点", b"synthetic\n"
ACCEPT = dict(verdict="accept", comment="合成验收")
SAVED = Path(__file__).resolve().parents[2] / "tests/workbench/seeds/consumed-ack-loss.json"


def edges(lane, phase):
    options = dict(GRAPHS[lane].get(phase, {}))
    if options:
        options["refresh"] = phase
        if lane == "legacy" and phase != "start":
            options.update(duplicate=phase, conflict=phase)
        if lane == "direct" and phase in ("sent", "lost", "consumed", "delivered"):
            options.update(duplicate=phase, conflict=phase)
    return options


@dataclass(frozen=True)
class Trace:
    lane: str
    seed: int
    steps: tuple

    def json(self):
        return json.dumps(dict(version=1, lane=self.lane, seed=self.seed, steps=self.steps),
                          ensure_ascii=False, indent=2) + "\n"

    @classmethod
    def parse(cls, raw):
        obj = json.loads(raw)
        if (not isinstance(obj, dict) or set(obj) != {"version", "lane", "seed", "steps"}
                or type(obj["version"]) is not int or obj["version"] != 1 or not isinstance(obj["steps"], list)):
            raise ValueError("invalid trace format")
        trace = cls(obj["lane"], obj["seed"], tuple(obj["steps"]))
        trace.validate()
        return trace

    def validate(self):
        if (not isinstance(self.lane, str) or self.lane not in GRAPHS or type(self.seed) is not int
                or not 0 <= self.seed < 2**32 or not 1 <= len(self.steps) <= 80):
            raise ValueError("invalid trace header")
        phase = "start"
        for i, step in enumerate(self.steps):
            allowed = edges(self.lane, phase)
            if not isinstance(step, str) or step not in allowed:
                raise ValueError(f"invalid transition at step {i + 1}")
            phase = allowed[step]


def generate(lane, seed):
    if lane not in GRAPHS or type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("invalid lane or seed")
    rng = random.Random(seed)
    phase = "start"
    steps = []
    while phase in GRAPHS[lane]:
        choices = GRAPHS[lane][phase]
        probes = [op for op in edges(lane, phase) if op not in choices]
        steps.extend(rng.sample(probes, rng.randrange(len(probes)+1)))
        action = rng.choice(tuple(choices))
        steps.append(action)
        phase = choices[action]
    trace = Trace(lane, seed, tuple(steps))
    trace.validate()
    return trace


class Invariant(AssertionError):
    pass


def check(ok, label):
    if not ok:
        raise Invariant(label)


def denied(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except ValueError:
        return
    raise Invariant(f"rejection-missing-{fn.__name__}")


class FixtureClock:
    """Deterministic timestamps and synthetic identifiers only inside test modules."""
    def __init__(self, seed):
        self.ids = random.Random(seed ^ 0x315)
        self.now = 1_800_000_000

    def time(self):
        return self.now

    def time_ns(self):
        return self.now * 10**9

    def token_hex(self, size):
        return self.ids.getrandbits(8*size).to_bytes(size, "big").hex()


def pump(a, b):
    for _ in range(20):
        one = a.outgoing(b.id)
        b.incoming(a.id, one)
        two = b.outgoing(a.id)
        a.incoming(b.id, two)
        if not one["seq"] and not two["seq"]:
            return
    raise Invariant("v1-did-not-drain")


def round_trip(x, y):
    y.incoming(x.outgoing())
    x.incoming(y.outgoing())


class Fixture:
    def __init__(self, stack, trace):
        self.stack = stack
        self.clock = FixtureClock(trace.seed)
        for module in (peer_store, peer_model, peer_direct, peer_consent):
            stack.enter_context(patch.object(module, "time", self.clock))
            stack.enter_context(patch.object(module, "secrets", self.clock))
        base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.callback(_test_vault.install(base/"fake-vault").stop)

        def node(name):
            directory = base/name
            directory.mkdir(mode=0o700)
            return Store.init(directory, "同名节点", "default", uid="p-"+"1"*28)

        self.a, self.b = node("a"), node("b")
        self.pair(self.a)
        if trace.lane == "triad":
            self.c = node("c")
            self.pair(self.c)
        if trace.lane != "legacy":
            peer_direct.advertise(self.b, [dict(action=CODEX, agent=AGENT, modes=["note"],
                                                busy=False, model="fixture", policy="synthetic-v2")])
            self.x, self.y = self.open(self.a)

    def pair(self, src):
        for a, b in ((src, self.b), (self.b, src)):
            _test_vault.seed_pair(a, b.id, "同名节点", b"fixture-"*4, [FILE,CODEX], [FILE,CODEX])
        pump(src, self.b)

    def open(self, src, *, marked=True):
        x = peer_direct.Session(src, self.b.id, initiator=True, direct=False)
        y = peer_direct.Session(self.b, src.id, initiator=False, direct=marked)
        self.stack.callback(x.close)
        self.stack.callback(y.close)
        round_trip(x, y)
        round_trip(x, y)
        return x, y

    def dm(self, src, *, body="note", key=MID):
        payload = dict(kind="request", action=CODEX, agent=AGENT, mode="note", request_id=key,
                       source=src.id, target=self.b.id, project=src.node["uid"], body=body)
        return peer_direct.enqueue(src, self.b.id, key, payload, expires=1_800_000_008)

    def post(self, src, *, data=DATA, prepare=False):
        return src.post(self.b.id, SUBJECT, FILE, data, sender=AGENT, request_id=CALL, prepare=prepare)


class Legacy(Fixture):
    # The sender and worker can be in different states between acknowledgements.
    PAIRS = {
        "start": (None, None), "prepared": ("prepared", None), "sending": ("sending", None),
        "not-sent": ("cancelled", None), "lost": ("sending", "queued"),
    }
    BOTH = {
        "queued": "queued", "offline": "queued", "queued-again": "queued",
        "next": "queued", "protected": "queued", "running": "running",
        "cancel-in-flight": "running", "cancel-at-worker": "running",
        "unknown": "uncertain", "failed": "failed", "cancelled": "cancelled", "revoked": "revoked",
    }
    ACCEPTED = {"accepted", "pending", "expired", "revoked-export"}
    started = False

    def _export_spec(self):
        return dict(ref=self.ref, delivery=self.delivery, sender=AGENT)

    def _drain_result(self):
        self.late = self.b.outgoing(self.a.id)["event"]
        pump(self.a, self.b)

    def _cancel(self, phase):
        self.a.cancel(self.ref, sender=AGENT)
        if phase == "running":
            sent = self.a.link(self.b.id)["sent"]
            self.a.cancel(self.ref, sender=AGENT)
            check(self.a.link(self.b.id)["sent"] == sent, "duplicate-cancel")
        elif phase in ("queued", "offline"):
            self.b.incoming(self.a.id, self.a.outgoing(self.b.id))
            self._drain_result()
        else:
            pump(self.a, self.b)

    def _review(self, step):
        a, b = self.a, self.b
        if step == "request-grant":
            self.grant = a.enable(b.id, [RENDER], [])["id"]
        elif step == "deny-grant":
            peer_consent._vote(b, self.grant, "denied")
        elif step == "pickup":
            denied(a.pickup, self.ref, self.delivery, sender="someone-else")
            a.pickup(self.ref, self.delivery, sender=AGENT)
            sent = a.link(b.id)["sent"]
            a.pickup(self.ref, self.delivery, sender=AGENT)
            check(a.link(b.id)["sent"] == sent, "duplicate-pickup")
            denied(peer_consent.request, a, b.id, "export", self._export_spec())
        elif step in ("accept", "revise"):
            a.pickup(self.ref, self.delivery, dict(ACCEPT, verdict=step), sender=AGENT)
            denied(a.pickup, self.ref, self.delivery, ACCEPT, sender=AGENT)
        elif step == "request-export":
            self.export = peer_consent.request(a, b.id, "export", self._export_spec())["id"]
            check(peer_consent.request(a, b.id, "export", self._export_spec())["id"] == self.export,
                  "duplicate-export")
        else:
            raise Invariant("unexpected-review-step")
        pump(a, b)
        if step == "deny-grant":
            denied(peer_consent._vote, b, self.grant, "denied")
            check(RENDER not in json.loads(a.link(b.id)["outbound"]), "denial-expanded-rights")

    def apply(self, step, phase, after):
        a, b = self.a, self.b
        if step == "refresh":
            self.a, self.b = Store(a.root), Store(b.root)
        elif step in ("post", "prepare"):
            self.ref = self.first = self.post(a, prepare=step == "prepare")
        elif step in ("duplicate", "conflict"):
            sent = a.link(b.id)["sent"]
            if step == "duplicate":
                check(self.post(a) == self.first, "duplicate-call-ref")
            else:
                denied(self.post, a, data=b"changed")
                denied(a.post, b.id, SUBJECT, FILE, DATA, sender="someone-else", request_id=CALL)
            check(a.link(b.id)["sent"] == sent, "duplicate-offer")
        elif step == "dispatch":
            a.dispatch(self.ref, AGENT)
            a.dispatch(self.ref, AGENT)
            check(a.link(b.id)["sent"] == 1, "double-dispatch")
        elif step == "cancel":
            self._cancel(phase)
        elif step in ("sync", "resume"):
            pump(a, b)
        elif step == "lose-ack":
            packet = a.outgoing(b.id)
            denied(b.incoming, a.id, dict(packet, seq=packet["seq"] + 1))
            denied(b.incoming, a.id, dict(packet, uid="p-" + "2"*28))
            check(not b.dashboard()["jobs"], "invalid-packet-committed")
            b.incoming(a.id, packet)
            check(b.outgoing(a.id)["ack"] == packet["seq"], "missing-v1-ack")
            check(b.claim() is None, "claimed-before-drain")
        elif step == "replay":
            packet = a.outgoing(b.id)
            check(not b.incoming(a.id, packet), "repeat-advanced-v1")
            denied(b.incoming, a.id, dict(packet, event=dict(packet["event"], data="")))
            pump(a, b)
        elif step == "disconnect":
            self.clock.now += peer_store.FRESH + 1
            check(b.claim() is None, "offline-claim")
        elif step == "claim":
            claimed = b.claim()
            check(claimed and reference(claimed[0]) == self.ref and claimed[1] == DATA, "wrong-claim")
            self.started = True
            check(b.claim() is None, "double-claim")
            pump(a, b)
        elif step == "finish":
            b.finish(self.ref, files=inspect_file(DATA))
            self._drain_result()
            if after == "done":
                self.delivery = a.detail(self.ref)["delivery"]
                a.read_delivery(self.ref, self.delivery)
                denied(a.pickup, self.ref, self.delivery, ACCEPT, sender=AGENT)
                denied(peer_consent.request, a, b.id, "export", self._export_spec())
                denied(a.retry, self.ref, sender=AGENT)
        elif step in ("recover", "timeout"):
            if step == "recover":
                self.b = b = Store(b.root)
                b.recover()
            else:
                b.finish(self.ref, reason="合成超时", uncertain=True)
            pump(a, b)
            check(b.claim() is None, "ambiguous-restarted")
            denied(a.retry, self.ref, sender=AGENT)
        elif step == "reconcile":
            b.reconcile(self.ref)
            self._drain_result()
        elif step == "retry":
            self.ref = a.retry(self.first, sender=AGENT)
            self.started = False
            check(self.ref["call_id"] == CALL and self.ref["run_id"] != self.first["run_id"], "retry-identity")
            pump(a, b)
        elif step == "late":
            stale = dict(b.outgoing(a.id), seq=a.link(b.id)["received"] + 1, event=self.late)
            check(self.late["ref"] == self.first, "wrong-late-fixture")
            denied(a.incoming, b.id, stale)
            check(a.link(b.id)["received"] == stale["seq"] - 1, "late-ack-advanced")
            denied(b.finish, self.first, files=inspect_file(DATA))
            denied(a.retry, self.first, sender=AGENT)
            for node in (a, b):
                old = node.detail(self.first)
                check(old["state"] == self.late["state"] and "delivery" not in node.detail(self.ref),
                      "late-overwrote-run")
                check(sum(item["event"] == "running" for item in old["history"]) == old["started"] <= 1,
                      "stale-run-executed-twice")
        elif step == "revoke":
            a.deactivate(b.id)
            b.deactivate(a.id)
            if phase == "running":
                b.finish(self.ref, files=inspect_file(DATA))
            denied(self.post, a)
            check(b.claim() is None, "claim-after-revoke")
        elif step == "expire":
            self.clock.now += peer_consent.LIFETIME + 1
            denied(peer_consent._vote, b, self.export, "denied")
        else:
            self._review(step)

    def verify(self, phase):
        states = self.PAIRS.get(phase, (self.BOTH.get(phase, "done"),)*2)
        review = "accept" if phase in self.ACCEPTED else "revise" if phase == "revised" else None
        for side, (node, state) in enumerate(zip((self.a, self.b), states)):
            view = node.dashboard(grouped=True)
            expected = int(phase in ("done", "separate", "still-done", "picked") if side == 0
                           else phase == "unknown")
            check(view["attention"] == expected == node.attention(), "attention-mismatch")
            permits = [item["kind"] for item in view["approvals"]]
            wanted = {"separate": ["expand"], "pending": ["export"]}.get(phase, [])
            check(permits == wanted, "consent-mixed-with-review")
            check(len(view["jobs"]) == int(state is not None), "unexpected-job-count")
            if state is None:
                continue
            row = view["jobs"][0]
            check(row["state"] == state, "v1-job-state")
            check(row["started"] == int(self.started), "execution-count")
            check(row["ref"] == self.ref and row["peer"] == (self.b if not side else self.a).id, "wrong-job")
            check(row["round_count"] == (2 if phase in ("next", "protected") else 1), "duplicate-round")
            cancelling = phase == "cancel-at-worker" or (phase == "cancel-in-flight" and not side)
            check(row["cancelling"] == cancelling, "cancel-race")
            check(bool(row["acked"]) == bool(review or phase == "picked"), "pickup-mismatch")
            check((row["review"] or {}).get("verdict") == review, "review-mismatch")
            if phase in ("pending", "expired", "revoked-export"):
                permit = peer_consent.statuses(node)[0]
                check(permit["id"] == self.export and not permit["exported"]
                      and permit["state"] == ("revoked" if phase == "revoked-export" else phase),
                      "wrong-export-state")
        if phase in ("pending", "expired", "revoked-export"):
            denied(peer_consent.export, self.a, self.export, read_only=True)


class Direct(Fixture):
    consumed = False
    REPLY = "dm_" + "d"*32

    def _reconnect(self, marked):
        a, b = self.a, self.b
        self.x.close()
        self.y.close()
        a.status(b.id, "断开")
        b.status(a.id, "断开")
        denied(self.dm, a, key="dm_" + "c"*32)
        self.a, self.b = Store(a.root), Store(b.root)
        self.x, self.y = self.open(self.a, marked=marked)
        if not marked:
            check("direct" not in self.x.outgoing(), "v2-sent-to-legacy")
            denied(self.dm, self.a, key="dm_" + "c"*32)

    def apply(self, step, phase, after):
        a, b = self.a, self.b
        if step == "refresh":
            self.a, self.b = Store(a.root), Store(b.root)
        elif step == "enqueue":
            check(self.dm(a), "missing-enqueue")
        elif step == "duplicate":
            check(not self.dm(a), "duplicate-dm")
        elif step == "conflict":
            denied(self.dm, a, body="changed")
        elif step == "early-ack":
            with a.tx(False) as db:
                fp = db.execute("SELECT fingerprint FROM direct_queue WHERE message_id=?", (MID,)).fetchone()[0]
            premature = self.y.outgoing()
            premature["direct"]["ack"] = dict(message_id=MID, fingerprint=fp)
            self.x.incoming(premature)
        elif step == "lose-ack":
            self.packet = self.x.outgoing()
            self.y.incoming(self.packet)
            ack = self.y.outgoing()["direct"]["ack"]  # discard instead of feeding back to x
            check(ack and ack["message_id"] == MID, "missing-direct-ack")
        elif step == "alter":
            changed = copy.deepcopy(self.packet)
            changed["direct"]["message"]["payload"]["body"] = "changed"
            self.y.incoming(changed)
            self.x.incoming(self.y.outgoing())
        elif step == "handle":
            check(peer_direct.handled(b, a.id, MID), "missing-inbox")
            check(not peer_direct.handled(b, a.id, MID), "consumed-twice")
            self.consumed = True
        elif step == "reply-first":
            reply = dict(kind="receipt", action=CODEX, agent=AGENT, mode="note", request_id=MID,
                         source=a.id, target=b.id, project=b.node["uid"], body="received")
            check(peer_direct.enqueue(b, a.id, self.REPLY, reply, expires=self.clock.now+8), "missing-receipt")
            self.x.incoming(self.y.outgoing())  # application receipt arrives before the request's ACK
        elif step == "replay":
            round_trip(self.x, self.y)
        elif step in ("downgrade", "reconnect"):
            self._reconnect(step == "reconnect")
        elif step == "expire":
            self.clock.now += 9
            denied(self.dm, a)
            round_trip(self.x, self.y)
        elif step == "revoke":
            a.deactivate(b.id)
            b.deactivate(a.id)
            denied(self.dm, a, key="dm_" + "c"*32)
            denied(peer_direct.handled, b, a.id, MID)
        else:
            raise Invariant("unexpected-direct-step")

    def verify(self, phase):
        inbox = peer_direct.pending(self.b)
        if self.consumed:
            check(not inbox, "consumed-redelivered")
        check(len(inbox) == int(phase in ("lost", "blocked", "delivered")), "direct-inbox-count")
        if inbox:
            entry = inbox[0]
            check(entry["message_id"] == MID and entry["peer"] == self.a.id
                  and entry["payload"]["body"] == "note", "direct-overwritten")
        replies = peer_direct.pending(self.a)
        expected = [(self.b.id, self.REPLY, MID)] if phase in ("replied", "confirmed-reply") else []
        check([(r["peer"], r["message_id"], r["payload"]["request_id"]) for r in replies] == expected,
              "receipt-misrouted")
        check(self.b.claim() is None, "note-started-execution")
        unacked = phase in ("sent", "lost", "consumed", "blocked", "blocked-ack", "legacy", "replied")
        for node, waiting in ((self.a, unacked), (self.b, phase == "replied")):
            view = node.dashboard()
            check(not view["jobs"] and not view["attention"] and not view["approvals"]
                  and not view["peers"][0]["pending"], "v2-polluted-v1")
            with node.tx(False) as db:
                count = db.execute("SELECT count(body) FROM direct_queue WHERE flow='out' AND expires>?",
                                   (self.clock.now,)).fetchone()[0]
                check(count == int(waiting), "transport-ack-mismatch")
                if phase == "revoked":
                    check(not db.execute("SELECT 1 FROM direct_queue").fetchone(), "retained-revoked-dm")
        if phase != "revoked":
            status = peer_direct.capabilities(self.a, self.b.id)
            check(status["supported"] == (phase not in ("blocked", "blocked-ack", "legacy")), "bad-negotiation")


class Triad(Fixture):
    """Two senders deliberately collide on label, call, run and direct IDs."""
    revoked = None

    def __init__(self, stack, trace):
        super().__init__(stack, trace)
        self.refs = {}
        self.sessions = {self.a.id: (self.x, self.y), self.c.id: self.open(self.c)}

    def apply(self, step, phase, after):
        a, b, c = self.a, self.b, self.c
        if step == "refresh":
            self.b = Store(b.root)
        elif step in ("send-a", "send-c"):
            src = a if step == "send-a" else c
            with patch.object(peer_model, "secrets", FixtureClock(0)):
                self.refs[src.id] = self.post(src)
            check(self.dm(src, body=step[-1]), "peer-id-collision")
            x, y = self.sessions[src.id]
            round_trip(x, y)
            round_trip(x, y)
        elif step == "cross-target":
            check(self.refs[a.id]["run_id"] == self.refs[c.id]["run_id"], "run-ids-not-colliding")
            event = dict(kind="cancel", ref=self.refs[c.id])
            denied(b.incoming, a.id, dict(a.outgoing(b.id), seq=b.link(a.id)["received"]+1, event=event))
            denied(b.detail, dict(self.refs[a.id], plan_id=self.refs[c.id]["plan_id"]))
            # A claims that C authored a fresh direct request over A's authenticated stream.
            x, y = self.sessions[a.id]
            forged = x.outgoing()
            mid = "dm_" + "e"*32
            payload = dict(kind="request", action=CODEX, agent=AGENT, mode="note", request_id=mid,
                           source=c.id, target=b.id, project=b.node["uid"], body="forged")
            forged["direct"]["message"] = dict(message_id=mid, expires=self.clock.now+8, payload=payload)
            y.incoming(forged)
            x.incoming(y.outgoing())
            check(not peer_direct.capabilities(a, b.id)["supported"]
                  and peer_direct.capabilities(c, b.id)["supported"], "bad-frame-crossed-streams")
        elif step in ("revoke-a", "revoke-c"):
            src = a if step == "revoke-a" else c
            self.revoked = src.id
            src.deactivate(b.id)
            b.deactivate(src.id)
        elif step == "finish":
            src = c if self.revoked == a.id else a
            claimed = b.claim()
            check(claimed and reference(claimed[0]) == self.refs[src.id], "wrong-remaining-peer")
            check(b.claim() is None, "revoked-peer-ran")
            b.finish(self.refs[src.id], files=inspect_file(claimed[1]))
            pump(src, b)
        else:
            raise Invariant("unexpected-triad-step")

    def verify(self, phase):
        view = self.b.dashboard(grouped=True)
        check(len(view["peers"]) == 2 and len({p["label"] for p in view["peers"]}) == 1, "same-label-merged")
        check(len(view["jobs"]) == len(self.refs), "same-call-merged")
        notes = []
        for src, body in ((self.a, "a"), (self.c, "c")):
            filtered = self.b.dashboard(device=src.id, grouped=True)["jobs"]
            check(len(filtered) == int(src.id in self.refs), "wrong-device-filter")
            if not filtered:
                continue
            row = filtered[0]
            check(row["ref"] == self.refs[src.id] and row["round_count"] == 1, "same-run-merged")
            if src.id == self.revoked:
                check(row["state"] == "cancelled" and src.detail(row["ref"])["state"] == "revoked",
                      "inconsistent-revocation")
            else:
                expected = "done" if phase == "finished" else "queued"
                check(row["state"] == expected == src.detail(row["ref"])["state"], "other-peer-affected")
                notes.append((src.id, MID, body))
        got = [(r["peer"], r["message_id"], r["payload"]["body"]) for r in peer_direct.pending(self.b)]
        check(sorted(got) == sorted(notes), "same-direct-id-merged")


MACHINES = {"legacy": Legacy, "direct": Direct, "triad": Triad}
MUTANT_SEED = 925
SEEDS = {
    "legacy": (499, 4979, 2453, 2545, 1911, 2, 4, 4354, 2925, 1316, 2700),
    "direct": (MUTANT_SEED, 218, 4, 856, 3923, 2, 342, 2001, 4638),
    "triad": (45, 114),
}


def corpus():
    for lane, seeds in SEEDS.items():
        for seed in seeds:
            yield generate(lane, seed)


@dataclass(frozen=True)
class Failure:
    code: str
    phase: str
    step: str
    position: int

    def same(self, other):
        return other is not None and (self.code, self.phase, self.step) == (other.code, other.phase, other.step)


def _forget_consumed(receiver):
    """Mutate only this replay's synthetic inbox, emulating a lost deduplication record."""
    original = peer_direct.handled

    def broken(store, peer, mid):
        changed = original(store, peer, mid)
        if changed and store.root == receiver.root:
            with store.tx() as db:
                db.execute("DELETE FROM direct_queue WHERE flow='in' AND peer=? AND message_id=? "
                           "AND body IS NULL", (peer, mid))
        return changed

    return patch.object(peer_direct, "handled", broken)


def replay(trace, *, inject=False):
    trace.validate()
    if inject and trace.lane != "direct":
        raise ValueError("the consumed-record mutation applies only to direct traces")
    with contextlib.ExitStack() as stack:
        machine = MACHINES[trace.lane](stack, trace)
        if inject:
            stack.enter_context(_forget_consumed(machine.b))
        phase = "start"
        for position, step in enumerate(trace.steps, 1):
            after = edges(trace.lane, phase)[step]
            try:
                machine.apply(step, phase, after)
                machine.verify(after)
            except Invariant as exc:
                return Failure(str(exc), phase, step, position)
            except Exception as exc:
                # Keep the failing site without saving exception text or local paths in the trace.
                tb = exc.__traceback__
                while tb.tb_next is not None:
                    tb = tb.tb_next
                site = tb.tb_frame.f_code.co_name
                return Failure(f"{type(exc).__name__} in {site}:{tb.tb_lineno}", phase, step, position)
            phase = after
    return None


def minimize(trace, failure, *, inject=False):
    """Trim after failure, then delete chunks down to single operations (1-minimal)."""
    current = replace(trace, steps=trace.steps[:failure.position])
    parts = 2
    while len(current.steps) > 1:
        n = len(current.steps)
        size = (n + parts - 1) // parts
        for start in range(0, n, size):
            candidate = replace(current, steps=current.steps[:start] + current.steps[start+size:])
            try:
                candidate.validate()
            except ValueError:
                continue
            if failure.same(replay(candidate, inject=inject)):
                current = candidate
                parts = max(2, parts-1)
                break
        else:
            if parts >= n:
                break
            parts = min(n, parts*2)
    return current


class TestFactorySequences(unittest.TestCase):
    def test_seeded_transitions(self):
        covered = set()
        for trace in corpus():
            with self.subTest(lane=trace.lane, seed=trace.seed):
                failure = replay(trace)
                if failure:
                    small = minimize(trace, failure)
                    self.fail(f"{failure}\n{small.json()}")
                phase = "start"
                for step in trace.steps:
                    covered.add((trace.lane, phase, step))
                    phase = edges(trace.lane, phase)[step]
        required = {(lane, phase, step) for lane, graph in GRAPHS.items()
                    for phase in graph for step in edges(lane, phase)}
        self.assertFalse(required - covered, required - covered)

    def test_lost_consumed_record_is_caught_and_reduced(self):
        original = peer_direct.handled
        trace = generate("direct", MUTANT_SEED)
        failure = replay(trace, inject=True)
        self.assertIs(peer_direct.handled, original)
        self.assertEqual(failure, Failure("consumed-redelivered", "consumed", "replay", len(trace.steps)))
        small = minimize(trace, failure, inject=True)
        self.assertLess(len(small.steps), len(trace.steps))
        self.assertEqual(small.steps, ("enqueue", "lose-ack", "handle", "replay"))
        self.assertEqual(small, Trace.parse(SAVED.read_text(encoding="utf-8")))
        self.assertTrue(failure.same(replay(small, inject=True)))
        # For this saved example also exhaust every proper subsequence.
        for mask in range(1, 2**len(small.steps) - 1):
            candidate = replace(small, steps=tuple(s for i, s in enumerate(small.steps) if mask & (1 << i)))
            try:
                candidate.validate()
            except ValueError:
                continue
            self.assertFalse(failure.same(replay(candidate, inject=True)))
        self.assertIs(peer_direct.handled, original)
        self.assertIsNone(replay(small))

    def test_replay_is_data_only_and_rejects_invalid_sequences(self):
        raw = json.loads(generate("legacy", 2).json())
        for extra in (dict(version=2), dict(lane="other"), dict(inject=True), dict(seed=True),
                      dict(steps=[]), dict(steps=["claim"]), dict(steps=["refresh"]*81),
                      dict(steps=["__init__"]), dict(steps=["prepare", "cancel", "dispatch"])):
            with self.subTest(fields=list(extra)), self.assertRaises(ValueError):
                Trace.parse(json.dumps(dict(raw, **extra)))
        with self.assertRaises(ValueError):
            replay(generate("legacy", 2), inject=True)


if __name__ == "__main__":
    unittest.main()
