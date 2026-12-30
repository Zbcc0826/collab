#!/usr/bin/env python3
"""Offline v1 → v2 → v1 → v2 recovery exercise. No application root argument."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


PROJECT = "default"
CURRENT_VERSION = "2.0.1"
CRASH = 72
V1_FIELDS = {"uid", "worker", "seq", "event", "ack"}
RUNS = ("history", "live", "fallback")
QUESTIONS = ("answered", "interrupted", "queued", "remote")
PHASES = {"seed": "v1", "live": "v1", "probe": "v2", "interrupt": "v2",
          "rollback": "v1", "resume": "v2", "restart": "v2"}


def check(value, what):
    if not value:
        raise AssertionError(what)


def rejected(expected, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except expected:
        return
    raise AssertionError("Unexpectedly allowed " + fn.__name__)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest(folder):
    files = {}
    for path in sorted(folder.rglob("*")):
        check(not path.is_symlink(), "Symlink in rehearsal copy")
        if path.is_file():
            files[str(path.relative_to(folder))] = digest(path.read_bytes())
    return files


def table_proof(file, *, direct=False):
    """Read existing data only, including bytes and row order, without running migrations."""
    with ExitStack() as stack:
        db = sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)
        stack.callback(db.close)
        check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "SQLite check failed")
        rows = {}
        for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"):
            if name.startswith("direct_") == direct:
                check(name.isidentifier(), "Unexpected table")
                content = db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                rows[name] = digest(repr((sql, content)).encode())
        return rows


def note(label):
    # Independent counters survive a killed interpreter. Never edit application logs.
    with Path("attempts").open("a", encoding="utf8") as stream:
        print(label, file=stream, flush=True)
        os.fsync(stream.fileno())


def persist():
    Path("new.json").write_text(json.dumps(state), encoding="utf8")
    os.replace("new.json", "scenario.json")


def post_local(name):
    msg = schema.post_message(alpha, {
        "v": 1, "kind": "call", "from": "agy", "to": "codex", "subject": name,
        "body": "", "project": PROJECT,
        "call": {"cli": "codex", "prompt": "Synthetic stock count", "dispatch_mode": "manual"},
    })
    state["local"][name] = {"call_id": msg["id"]}


def execute_local(name):
    def model(*args, **kwargs):
        note(name)
        if name == "live":
            msg = schema.find_message(alpha, cid)[1]
            check(msg["status"] == "running", "Old worker did not claim the local call")
            Path("ready.tmp").write_text(msg["active_run_id"], encoding="utf8")
            os.replace("ready.tmp", "ready")
            check(sys.stdin.readline() == "finish\n", "Lost parent during live call")
        return 0, f"synthetic 21 {name}\n", ""

    cid = state["local"][name]["call_id"]
    with patch.object(runners, "execute_call", model):
        runners.run_saved(alpha, cid, managed=True, idempotency_key="recovery-" + name)


def local_delivery(name, *, pickup=False, first=False):
    saved = state["local"][name]
    cid = saved["call_id"]
    msg = schema.find_message(alpha, cid)[1]
    check(len(schema.get_call_runs(msg)) == 1, "Local run count")
    run = schema.get_run_record(msg)
    binding = {key: run[key] for key in ("run_id", "snapshot_id", "report_id")}
    check(all(binding.values()), "Missing local delivery identifiers")
    check(msg["status"] == "done" and run["status"] == "done", "Unexpected false completion")
    if first:
        saved.update(binding)
    check(all(saved[k] == v for k, v in binding.items()), "Local run or delivery changed")
    reports = [m for m in schema.list_messages(alpha, kind="report")
               if m["report"].get("run_id") == run["run_id"]]
    check([m["id"] for m in reports] == [run["report_id"]], "Duplicate or unbound report")
    key = dict(run_id=run["run_id"], snapshot_id=run["snapshot_id"])
    output = runners.read_run_snapshot_slice(alpha, msg, **key)
    check(f"synthetic 21 {name}" in output["text"], "Local content lost")
    if pickup:
        check(schema.project_delivery_state(msg) == "awaiting_pickup", "Premature pickup")
        if name != "history":
            rejected(runners.ExpectedRunMismatchError, runners.ack_delivery, alpha, cid,
                     run_id=key["run_id"], snapshot_id=state["local"]["history"]["snapshot_id"],
                     acked_by="agy")
        check(not runners.ack_delivery(alpha, cid, **key, acked_by="agy")["already_acked"], "First ACK")
    check(runners.ack_delivery(alpha, cid, **key, acked_by="agy")["already_acked"], "ACK replay")
    check(schema.project_delivery_state(schema.find_message(alpha, cid)[1]) == "picked_up", "Lost ACK")
    if v2:
        task = workbench_tasks.detail(alpha, PROJECT, "local", cid, run["run_id"])
        check(task["snapshot_id"] == run["snapshot_id"] and task["delivery"] == "已查收"
              and task["review"] != "通过", "Lost local snapshot or confused pickup with acceptance")


def probe():
    cid = state["local"]["live"]["call_id"]
    rid = Path("ready").read_text(encoding="utf8")
    msg = schema.find_message(alpha, cid)[1]
    check(msg["status"] == "running" and msg["active_run_id"] == rid, "Live call lost")
    rejected(runners.AlreadyRunningError, runners.preclaim_run, alpha, cid)
    task = workbench_tasks.detail(alpha, PROJECT, "local", cid, rid)
    check(task["execution"] == "运行中" and task["run_id"] == rid, "Live task projection")


@contextmanager
def link(a, b):
    """Real frame authentication and durable queues. Replace SSH with anonymous pipes."""
    with ExitStack() as stack:
        for store in (a, b):
            check(stack.enter_context(peer_worker.exclusive(store, "executor.lock")), "Busy worker")
            store.recover()
        ar, bw = os.pipe()
        br, aw = os.pipe()
        for fd in (ar, aw, br, bw):
            stack.callback(os.close, fd)
        left = peer_wire.Wire(ar, aw, timeout=6)
        right = peer_wire.Wire(br, bw, timeout=6)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        hello = pool.submit(right.handshake, b.id, a.id, b.pair_key(a.id), initiator=False)
        left.handshake(a.id, b.id, a.pair_key(b.id), initiator=True)
        hello.result(timeout=10)
        if v2:
            client = peer_direct.Session(a, b.id, initiator=True, direct=False)
            server = peer_direct.Session(b, a.id, initiator=False, direct=True)
            stack.callback(client.close)
            stack.callback(server.close)

        def transfer(forward):
            src, dst, tx, rx = (a, b, left, right) if forward else (b, a, right, left)
            if v2:
                sender, receiver = (client, server) if forward else (server, client)
                packet = sender.outgoing()
            else:
                packet = src.outgoing(dst.id)
                check(set(packet) == V1_FIELDS, "Extension leaked to legacy wire")
            writer = pool.submit(tx.send, packet)
            received = rx.recv()
            writer.result(timeout=10)
            if v2:
                receiver.incoming(received)
            else:
                dst.incoming(src.id, received)
            return received

        def pump(rounds=5, *, lose_reply=False):
            for _ in range(rounds):
                transfer(True)
                transfer(False)
            if lose_reply:
                return transfer(True)

        yield pump


def pair(a, b):
    def enroll(cmd, *, input, **kwargs):
        with patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(input))):
            response = peer_link.enroll(b)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(response).encode(), b"")

    with patch.object(peer_link.subprocess, "run", enroll):
        ticket = peer_link.pair(a, "synthetic", "offline", b.id)
    with link(a, b) as pump:
        for kind in ("pair", "expand"):
            if kind == "expand":
                ticket = a.enable(b.id, [peer_model.CODEX], [])
            pump()
            peer_consent._vote(b, ticket["id"], "approved")
            pump()
            for store in (a, b):
                votes = [p["state"] for p in peer_consent.statuses(store) if p["id"] == ticket["id"]]
                check(votes == ["approved"], "Synthetic permission not replicated")
    check(set(json.loads(a.link(b.id)["outbound"])) == {peer_model.FILE, peer_model.CODEX}, "Grant")


def offer(a, b, name):
    state["peer"][name] = a.post(b.id, name, peer_model.FILE, b"SKU A 11 B 10\n")


def lost(a, b, name, packet):
    ref = state["peer"][name]
    check(packet["event"]["kind"] == "offer" and packet["seq"], "Missing legacy offer")
    check(a.detail(ref)["state"] == "sending" and b.detail(ref)["state"] == "queued",
          "Missing lost-ACK precondition")


def finish_file(a, b, name, pump):
    ref = state["peer"][name]
    check(b.detail(ref)["state"] == "queued", "Wrong file job")
    check(peer_worker.work_one(b), "Queued FILE did not execute")
    check(not peer_worker.work_one(b), "Another peer execution was possible")
    pump()
    result = a.detail(ref)
    check(result["state"] == "done" and not result["acked"], "FILE delivery missing")
    state["deliveries"][name] = result["delivery"]


def review_file(a, b, name, pump):
    ref, delivery = state["peer"][name], state["deliveries"][name]
    if name != "history":
        rejected(ValueError, a.pickup, ref, state["deliveries"]["history"])
    a.pickup(ref, delivery)
    a.pickup(ref, delivery, {"verdict": "accept", "comment": "核对通过"})
    pump()
    verify_file(a, b, name)


def verify_file(a, b, name):
    ref, delivery = state["peer"][name], state["deliveries"][name]
    for store in (a, b):
        item = store.detail(ref)
        check(item["state"] == "done" and item["acked"] and item["review"]["verdict"] == "accept",
              "Lost peer result, pickup or verdict")
        check(len(item["rounds"]) == 1 and item["delivery"] == delivery, "Duplicate peer round")
        events = Counter(x["event"] for x in item["history"])
        check(all(events[k] == 1 for k in ("running", "done", "pickup", "review")),
              "Missing or duplicate FILE transition")
        manifest_item, files = store.read_delivery(ref, delivery)
        check(manifest_item["run_id"] == ref["run_id"] and files, "Manifest mismatch")
        if v2:
            task = workbench_tasks.detail(store.root, PROJECT, ref["origin"], ref["call_id"], ref["run_id"])
            check(task["run_count"] == 1 and task["delivery_id"] == delivery["delivery_id"]
                  and task["review"] == "通过", "Lost peer task or verdict in board")


def uncertain(a, b):
    ref = state["peer"]["ambiguous"]
    for store in (a, b):
        item = store.detail(ref)
        check(item["state"] == "uncertain" and len(item["rounds"]) == 1 and not item["acked"]
              and not item["review"] and "delivery" not in item, "Inferred a result after interruption")
        events = Counter(x["event"] for x in item["history"])
        check(events["running"] == events["uncertain"] == 1, "Repeated interrupted FILE job")
        if v2:
            task = workbench_tasks.detail(store.root, PROJECT, ref["origin"], ref["call_id"], ref["run_id"])
            check(task["execution"] == "未知" and task["review"] != "通过", "Ambiguity hidden on board")
    rejected(ValueError, a.retry, ref)


def history_proof(a, b):
    # These records have no legitimate reason to change during the exercise.
    saved = state["local"]["history"]
    files = [s.root / name for s in (a, b) for name in ("agents.json", "projects.json")]
    files.extend(schema.find_message(alpha, saved[key])[0] for key in ("call_id", "report_id"))
    records = [digest(path.read_bytes()) for path in files]
    for store in (a, b):
        records.extend([store.identity(), store.detail(state["peer"]["history"]), peer_consent.statuses(store)])
    return digest(json.dumps(records, sort_keys=True).encode())


def seed():
    for root in (alpha, bravo):
        root.mkdir(mode=0o700)
        registry.read(root)
        projects.ensure_default(root)
    post_local("history")
    execute_local("history")
    local_delivery("history", first=True, pickup=True)
    post_local("live")
    a = peer_store.Store.init(alpha, "Alpha", PROJECT)
    b = peer_store.Store.init(bravo, "Bravo", PROJECT, uid=a.node["uid"])
    pair(a, b)
    with link(a, b) as pump:
        offer(a, b, "history")
        pump()
        finish_file(a, b, "history", pump)
        review_file(a, b, "history", pump)
        offer(a, b, "ambiguous")
        pump()
        claim = b.claim()
        check(claim and peer_model.reference(claim[0]) == state["peer"]["ambiguous"], "Lost claim")
        pump()
        check(a.detail(state["peer"]["ambiguous"])["state"] == "running", "Legacy claim not visible")
        offer(a, b, "flight")
        lost(a, b, "flight", pump(0, lose_reply=True))
    state["old_history"] = history_proof(a, b)
    state["v1_tables"] = [table_proof(s.file) for s in (a, b)]
    check(not any(table_proof(s.file, direct=True) for s in (a, b)), "Baseline contains v2 data")
    persist()


def mid(label):
    return "dm_" + digest(label.encode())[:32]


def question(label, destination="local"):
    return dict(id=mid(label), op="send", mode="question", project=PROJECT, device=destination,
                agent="codex", subject="核对库存", body=label, link=None, files=None)


def targets(root, project):
    return [dict(agent="codex", model="synthetic", action=peer_model.CODEX,
                 modes=list(peer_direct.MODES), busy=False, policy="offline")]


def fake_answer(root, project, agent, action, mode, body, bundle, cancelled):
    note(body)
    check(body in QUESTIONS and root == (bravo if body == "remote" else alpha), "Wrong destination")
    if body == "interrupted":
        check(phase == "interrupt", "Repeated an interrupted run")
        # Abrupt process exit after the durable claim. No graceful shutdown or log edits.
        os._exit(CRASH)
    return dict(answer="总计 21", changes=None, results=[])


class Desk:
    """Drive the real confirmation and scheduling paths without starting a service."""
    host = "synthetic"

    def __init__(self, root):
        self.api = owner_api.Owner(root)
        self.api.engine.activate()
        self.token = self.api.post("session", None, self.host, {})["session"]

    def post(self, endpoint, data):
        return self.api.post(endpoint, self.token, self.host, data)

    def review(self, draft):
        proposal = self.post("prepare", draft)
        check(proposal["state"] == "review", "Skipped review")
        return {k: proposal[k] for k in ("ticket", "digest")}

    def approve(self, draft):
        ticket = self.review(draft)
        time.sleep(max(0., self.api.cooldown - time.monotonic()))
        self.post("confirm", ticket)
        self.api.thread.join(5)
        progress = self.post("progress", {"ticket": ticket["ticket"]})
        check(progress["state"] == "recorded", "Synthetic approval failed: " + progress["state"])
        return progress["ref"]

    def hold_confirmation(self):
        # The mock supervisor has displayed the prompt, but nobody has answered it.
        opened = threading.Event()

        def waiting(*args):
            opened.set()
            threading.Event().wait(30)
            return "denied"

        ticket = self.review(question("waiting"))
        time.sleep(max(0., self.api.cooldown - time.monotonic()))
        with patch.object(owner_api, "verify", waiting):
            result = self.post("confirm", ticket)
            check(result["state"] == "waiting" and opened.wait(4), "Prompt not waiting")
        return ticket

    def decision(self, row, op):
        draft = dict(id=mid(row["id"] + op), op=op, source=row["source"], request=row["id"],
                     project=PROJECT, run_id=row["run_id"], snapshot_id=row["snapshot_id"],
                     feedback="合成样例通过" if op == "accept" else "")
        rejected(ValueError, self.post, "prepare", dict(draft, snapshot_id="snap_" + "0" * 32))
        self.approve(draft)

    def tick(self):
        engine = self.api.engine
        engine.tick()
        if engine.worker:
            engine.worker.join(5)
            check(not engine.worker.is_alive(), "Worker still busy")
        check(not engine.problem, engine.problem)


def owner_row(label, root=None):
    ref = state["owner"][label]
    row = box.fetch(root or alpha, ref["source"], ref["request"])
    check(row["id"] == mid(label) and row["run_id"] == ref["run_id"], "Owner request changed")
    return row


def owner_proof(label, root=None):
    row = owner_row(label, root)
    task = owner_view.task_detail(root or alpha, PROJECT, box.origin(row), row["call_id"], row["run_id"])
    check(task["run_count"] == 1 and task["run_id"] == row["run_id"], "Lost task binding")
    if label == "interrupted":
        check(row["status"] == "unknown" and task["execution"] == "未知" and not row["snapshot_id"]
              and not row["picked"] and not row["verdict"] and "未自动重试" in row["reason"],
              "Interrupted work was silently retried or accepted")
    else:
        check(row["status"] == "complete" and task["output"] == "总计 21" and row["snapshot_id"],
              "Lost synthetic answer")
        if label in ("answered", "remote"):
            check(row["picked"] and row["verdict"] == "accept" and task["review"] == "通过",
                  "Review not propagated")
        else:
            check(not row["picked"] and not row["verdict"] and task["delivery"] == "待查收",
                  "Execution must not imply acceptance")
    return {k: row[k] for k in ("call_id", "run_id", "snapshot_id", "status", "verdict")}


def interrupt():
    a, b = peer_store.Store(alpha), peer_store.Store(bravo)
    for old, store in zip(state["v1_tables"], (a, b)):
        peer_direct.advertise(store, targets(store.root, PROJECT))
        check(table_proof(store.file) == old, "Extension changed v1 data")
        check(set(table_proof(store.file, direct=True)) == {"direct_queue", "direct_local", "direct_routes"},
              "Expected additive direct tables")
    local_delivery("history")
    local_delivery("live", first=True, pickup=True)
    check(state["local"]["live"]["run_id"] == Path("ready").read_text(encoding="utf8"), "Live run changed")
    post_local("fallback")
    with link(a, b) as pump:
        pump()
        verify_file(a, b, "history")
        uncertain(a, b)
        finish_file(a, b, "flight", pump)
        desk = Desk(alpha)
        for label in QUESTIONS:
            destination = b.id if label == "remote" else "local"
            state["owner"][label] = desk.approve(question(label, destination))
            if label == "answered":
                desk.tick()
                answered = owner_row(label)
                desk.decision(answered, "pickup")
                state["snapshot"] = answered["snapshot_id"]
        state["stale"] = [desk.token, desk.review(question("unconfirmed")), desk.hold_confirmation()]
        for label in ("unconfirmed", "waiting"):
            rejected(LookupError, box.fetch, alpha, "local", mid(label))
        check(owner_row("queued")["status"] == "queued", "Expected durable confirmed queue")
        service._flush(a)
        offer(a, b, "fallback")
        packet = pump(0, lose_reply=True)
        lost(a, b, "fallback", packet)
        waiting = [r["message_id"] for r in peer_direct.pending(b, for_owner=True)]
        check(waiting == [mid("remote")] and packet["direct"]["message"], "Direct frame not in flight")
        check(history_proof(a, b) == state["old_history"], "Upgrade changed old history")
        persist()
        desk.tick()
        raise AssertionError("Did not reach the synthetic crash")


def extension_files(a, b):
    return [manifest(s.root / ".collab_owner") for s in (a, b)] + [
        table_proof(s.file, direct=True) for s in (a, b)]


def rollback():
    a, b = peer_store.Store(alpha), peer_store.Store(bravo)
    before = extension_files(a, b)
    check(before[0] and before[2] and before[3], "v2 extension missing before downgrade")
    for root in (alpha, bravo):
        scan = watch.watch_once(root, dispatch=True, notify=False)
        check(scan["ok"] and not scan["dispatched"], "Legacy watcher executed a v2 or manual job")
    local_delivery("history")
    local_delivery("live")
    execute_local("fallback")
    with link(a, b) as pump:
        pump()
        verify_file(a, b, "history")
        uncertain(a, b)
        review_file(a, b, "flight", pump)
        finish_file(a, b, "fallback", pump)
    check(before == extension_files(a, b), "Legacy run changed v2 data")
    check(history_proof(a, b) == state["old_history"], "Rollback changed old history")
    state["extensions"] = before
    persist()


def event_counts(store):
    result = {}
    for label, ref in state["peer"].items():
        result[label] = Counter(row["event"] for row in store.detail(ref)["history"])
    return result


def recover(repeat):
    a, b = peer_store.Store(alpha), peer_store.Store(bravo)
    if not repeat:
        check(extension_files(a, b) == state["extensions"], "v2 data changed between launches")
        check(owner_row("interrupted")["status"] == "running", "Crash did not interrupt durable claim")
        check(owner_row("queued")["status"] == "queued", "Lost approved queue over rollback")
    for name in RUNS:
        execute_local(name)  # repeated idempotency key must not launch a new execution
        local_delivery(name, first=name == "fallback" and not repeat, pickup=name == "fallback" and not repeat)
    left, right = Desk(alpha), Desk(bravo)
    owner_proof("interrupted")
    token, *proposals = state["stale"]
    for proposal in proposals:
        rejected(PermissionError, left.api.post, "confirm", token, left.host, proposal)
        rejected(PermissionError, left.post, "confirm", proposal)
    for label in ("unconfirmed", "waiting"):
        rejected(LookupError, box.fetch, alpha, "local", mid(label))
    replay = left.post("prepare", question("answered"))
    check(replay == dict(state="recorded", ref=state["owner"]["answered"]), "Lost confirmation")
    rejected(ValueError, left.post, "prepare", dict(question("answered"), body="changed"))
    answered = owner_row("answered")
    check(answered["picked"] and answered["snapshot_id"] == state["snapshot"], "Lost picked snapshot")
    if not repeat:
        left.decision(answered, "accept")
    for store in (a, b):
        peer_direct.advertise(store, targets(store.root, PROJECT))
    with link(a, b) as pump:
        pump()
        uncertain(a, b)
        verify_file(a, b, "history")
        verify_file(a, b, "flight")
        if not repeat:
            review_file(a, b, "fallback", pump)
        verify_file(a, b, "fallback")
        check(not any(peer_worker.work_one(s) for s in (a, b)), "Legacy job restarted")

        def drain():
            for _ in range(7):
                left.tick()
                right.tick()
                pump(2)

        drain()
        if not repeat:
            remote = owner_row("remote")
            check(remote["status"] == "complete" and remote["snapshot_id"] == owner_row("remote", bravo)["snapshot_id"],
                  "Peer receipt lost")
            left.decision(remote, "pickup")
            left.decision(remote, "accept")
            drain()
        proofs = {name: owner_proof(name) for name in QUESTIONS}
        check(owner_proof("remote", bravo) == proofs["remote"], "Cross-device delivery changed")
        for store in (a, b):
            check(not peer_direct.pending(store, for_owner=True), "Unconsumed owner transport item")
            with store.tx(False) as db:
                check(not db.execute("SELECT count(*) FROM direct_queue WHERE body IS NOT NULL").fetchone()[0],
                      "Direct replay still pending")
                check(not db.execute("SELECT count(*) FROM outbox").fetchone()[0], "Legacy event still pending")
            with box.database(store.root) as db:
                check(not db.execute("SELECT count(*) FROM outbound").fetchone()[0], "Owner reply still pending")
        check(history_proof(a, b) == state["old_history"], "Restart changed old history")
        events = {"alpha": event_counts(a), "bravo": event_counts(b)}
        if repeat:
            check(proofs == state["proofs"] and events == state["events"], "Changed on second cold start")
        state.update(proofs=proofs, events=events)
    left.api.close()
    right.api.close()
    for label in ("unconfirmed", "waiting"):
        rejected(LookupError, box.fetch, alpha, "local", mid(label))
    check(Counter(Path("attempts").read_text(encoding="utf8").splitlines()) == Counter(RUNS + QUESTIONS),
          "Missing or duplicate executor attempt")
    persist()


def guard(event, args):
    if event.startswith("socket.") or event in {
            "subprocess.Popen", "os.system", "os.posix_spawn", "os.fork", "os.exec", "os.forkpty"}:
        Path("forbidden").write_text(event, encoding="ascii")
        raise AssertionError("Network or external process attempted: " + event)


def child(name):
    global phase, state, alpha, bravo, v2
    global peer_store, peer_worker, peer_model, peer_wire, schema, runners, peer_link, peer_consent
    global projects, registry, watch, peer_direct, box, owner_view, owner_api, service, workbench_tasks
    phase = name
    os.umask(0o077)
    home = Path.cwd() / "home"
    alpha, bravo = home / "alpha", home / "bravo"
    check(Path.home() == home and Path(os.environ["COLLAB_ROOT"]) == alpha, "Missing isolated HOME")
    sys.addaudithook(guard)
    release = Path("active").read_text(encoding="ascii")
    check(release == PHASES[phase], "Wrong release")
    sys.path.insert(0, str(Path.cwd() / release))
    import collab
    from collab import (_test_vault, peer_consent, peer_link, peer_model, peer_store, peer_wire,
                        peer_worker, projects, registry, runners, schema, watch)

    v2 = release == "v2"
    check(collab.__version__ == (CURRENT_VERSION if v2 else "1.0.0"), "Wrong source version")
    _test_vault.install(home / "synthetic-vault")
    peer_worker.supports = lambda store, action: action == peer_model.CODEX
    if v2:
        from collab import (owner_runner, owner_service as service, owner_store as box, owner_view,
                            peer_direct, workbench_tasks)
        from collab.overlay import owner_api
        owner_runner.targets = targets
        owner_runner.run = fake_answer
        owner_api.verify = lambda *args: "approved"

    if phase == "seed":
        state = dict(local={}, peer={}, deliveries={}, owner={})
        seed()
        return
    state = json.loads(Path("scenario.json").read_text(encoding="utf8"))
    if phase == "live":
        execute_local("live")
    elif phase == "probe":
        probe()
    elif phase == "interrupt":
        interrupt()
    elif phase == "rollback":
        rollback()
    else:
        recover(repeat=phase == "restart")


def release(source, dest):
    package = source / "src" / "collab"
    check(package.is_dir() and not package.is_symlink(), "Expected a source root with src/collab")
    check(not (source / "src").is_symlink() and not (package / "overlay").is_symlink(), "Source symlink")
    for path in sorted([*package.glob("*.py"), *package.glob("overlay/*.py")]):
        if path.name.startswith("test_"):
            continue
        check(path.is_file() and not path.is_symlink(), "Unexpected source file")
        target = dest / "collab" / path.relative_to(package)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    return digest(json.dumps(manifest(dest), sort_keys=True).encode())


def checkpoint(folder, name):
    # All writers are now closed. Never replace current data with a stale backup.
    home = folder / "home"
    snapshot = folder / ("backup-" + name)
    before = manifest(home)
    shutil.copytree(home, snapshot)
    check(manifest(snapshot) == before == manifest(home), "Inconsistent cold backup")
    databases = list(snapshot.rglob("*.sqlite3"))
    for path in databases:
        table_proof(path)
    return dict(name=name, files=len(before), databases_checked=len(databases),
                digest=digest(json.dumps(before, sort_keys=True).encode()))


def exercise(folder, baseline):
    script = Path(__file__).resolve()
    versions = {"1.0.0": release(baseline, folder / "v1"),
                CURRENT_VERSION: release(script.parents[2], folder / "v2")}
    for subdir in ("home", "tmp", "empty"):
        (folder / subdir).mkdir(mode=0o700)
    env = dict(HOME=str(folder / "home"), TMPDIR=str(folder / "tmp"), PATH=str(folder / "empty"),
               COLLAB_ROOT=str(folder / "home" / "alpha"), COLLAB_CODEX_PROBE="0",
               COLLAB_CODEX_SESSIONS_DIR=str(folder / "empty"), COLLAB_AGY_LIVE_QUOTA_DISABLE="1")
    launcher = "import runpy,sys; runpy.run_path(sys.argv[1])['child'](sys.argv[2])"
    stages = []

    def start(name):
        (folder / "next").write_text(PHASES[name], encoding="ascii")
        os.replace(folder / "next", folder / "active")
        return subprocess.Popen([sys.executable, "-I", "-B", "-c", launcher, str(script), name],
                                cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def done(name, process, signal=None):
        try:
            process.communicate(signal, timeout=45)
        except BaseException:
            process.kill()
            process.wait()
            raise
        check(not (folder / "forbidden").exists(), "Guard violation in " + name)
        check(process.returncode == (CRASH if name == "interrupt" else 0), "Failed phase: " + name)
        stages.append(dict(phase=name, release=PHASES[name], exit=process.returncode))

    done("seed", start("seed"))
    backups = [checkpoint(folder, "before-upgrade")]
    worker = start("live")
    try:
        deadline = time.monotonic() + 15
        while not (folder / "ready").exists():
            check(worker.poll() is None and time.monotonic() < deadline, "Old worker did not enter running")
            time.sleep(0.025)
        done("probe", start("probe"))
        done("live", worker, "finish\n")
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
    done("interrupt", start("interrupt"))
    backups.append(checkpoint(folder, "before-rollback"))
    done("rollback", start("rollback"))
    backups.append(checkpoint(folder, "before-resume"))
    done("resume", start("resume"))
    done("restart", start("restart"))
    data = json.loads((folder / "scenario.json").read_text(encoding="utf8"))
    return dict(result="pass", python=sys.version.split()[0], source_sha256=versions, stages=stages,
                backups=backups, attempts=Counter((folder / "attempts").read_text(encoding="utf8").splitlines()),
                local=data["local"], peer=data["peer"], deliveries=data["deliveries"], owner=data["proofs"],
                peer_events=data["events"], historical_sha256=data["old_history"],
                v1_tables_checked=sorted(data["v1_tables"][0]),
                rejected_tickets=["unconfirmed", "waiting"], unconfirmed_executions=0,
                ambiguous_peer="uncertain", real_models=0, network=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path, help="1.0.0 source root with src/collab")
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="collab-upgrade-") as tmp:
        result = exercise(Path(tmp).resolve(), args.baseline.resolve(strict=True))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
