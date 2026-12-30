"""Opt-in, node-local mailbox. A job transition and its outgoing event commit together."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from pathlib import Path

from collab import peer_guard, peer_inbox, peer_project, peer_vault, projects
from collab.peer_model import (ACTORS, FILE, MODEL, PROJECTS, TASK, TASKS, VIDEO, RENDER, VERIFY, TERMINAL,
                               check_plan, checked_review, decode, digest, encode, exact, identifier, make_plan, make_result, pack, receipt,
                               reference, require, text, verify_result)

FOLDER = ".collab_peers"
DATABASE = "queue.sqlite3"
FRESH = 12
MAX_BACKLOG = 64

# SQLite on macOS can reuse a read-only descriptor for a concurrent writer
# when a connection closes under a POSIX lock. Serialize handles for the same
# database inside this process, retaining SQLite transactions across processes.
_HANDLES = tuple(threading.RLock() for _ in range(32))


def connection_guard(file):
    return _HANDLES[hash(str(file.resolve())) % len(_HANDLES)]


SCHEMA = """
CREATE TABLE IF NOT EXISTS permits (
    id TEXT PRIMARY KEY, peer TEXT NOT NULL, origin TEXT NOT NULL, kind TEXT NOT NULL,
    spec TEXT NOT NULL, state TEXT NOT NULL, expires INTEGER NOT NULL, ready INTEGER DEFAULT 0,
    decided_by TEXT, decided_at REAL, exported INTEGER DEFAULT 0, snooze REAL DEFAULT 0,
    shown_at REAL, closed_at REAL, close_reason TEXT,
    FOREIGN KEY(peer) REFERENCES links(id));
CREATE INDEX IF NOT EXISTS permits_pending ON permits(state, expires);
CREATE TABLE IF NOT EXISTS node (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, project TEXT NOT NULL, uid TEXT NOT NULL,
    cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS links (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, secret BLOB NOT NULL,
    host TEXT, remote_dir TEXT, outbound TEXT NOT NULL, inbound TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, last_seen REAL DEFAULT 0, error TEXT DEFAULT '',
    sent INTEGER DEFAULT 0, received INTEGER DEFAULT 0, received_digest TEXT DEFAULT '',
    confirmed INTEGER DEFAULT 0, worker INTEGER DEFAULT 0, drained INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs (
    origin TEXT NOT NULL, call_id TEXT NOT NULL, run_id TEXT NOT NULL, peer TEXT NOT NULL,
    plan TEXT NOT NULL, content BLOB NOT NULL, state TEXT NOT NULL, result TEXT,
    started INTEGER DEFAULT 0, cancelling INTEGER DEFAULT 0, acked REAL, review TEXT,
    created REAL NOT NULL, updated REAL NOT NULL, reason TEXT DEFAULT '',
    PRIMARY KEY (origin, call_id, run_id), FOREIGN KEY(peer) REFERENCES links(id));
CREATE INDEX IF NOT EXISTS jobs_by_time ON jobs(updated DESC);
CREATE INDEX IF NOT EXISTS jobs_by_state ON jobs(state, created);
CREATE TABLE IF NOT EXISTS outbox (
    peer TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL, sent INTEGER DEFAULT 0,
    run_id TEXT, PRIMARY KEY(peer,seq), FOREIGN KEY(peer) REFERENCES links(id));
CREATE TABLE IF NOT EXISTS history (
    origin TEXT, call_id TEXT, run_id TEXT, event TEXT, stamp REAL NOT NULL);
CREATE INDEX IF NOT EXISTS history_job ON history(origin,call_id,run_id);
"""
KEY = "origin=? AND call_id=? AND run_id=?"
REF = ("origin", "call_id", "run_id", "plan_id")
CURSOR_GRANT_SECONDS = 300
TODO = ("peer IN (SELECT id FROM links WHERE enabled=1) AND "
        "((origin=? AND state='done' AND review IS NULL) OR (origin!=? AND state IN ('waiting','uncertain')))")


def _safe(path, directory):
    st = path.lstat()
    require(st.st_uid == os.getuid() and not st.st_mode & 0o077 and
            (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1),
            "跨设备目录或队列必须由本机账号独占")


def enabled(root):
    return (Path(root) / FOLDER / DATABASE).is_file()


def jobkey(item):
    return tuple(item[k] for k in REF[:3])


def online(link):
    return bool(link["enabled"] and not link["error"] and 0 <= time.time()-link["last_seen"] < FRESH)


def _one(db, sql, params=()):
    row = db.execute(sql, params).fetchone()
    require(row is not None, "找不到指定设备或轮次")
    return row


def _link(db, peer):
    row = _one(db, "SELECT * FROM links WHERE id=?", (identifier(peer),))
    require(row["enabled"], "设备已撤权")
    return row


def _job(db, ref):
    exact(ref, " ".join(REF))
    identifier(ref["origin"])
    identifier(ref["call_id"], "call_")
    identifier(ref["run_id"], "run_")
    row = _one(db, "SELECT * FROM jobs WHERE "+KEY, jobkey(ref))
    require(reference(json.loads(row["plan"])) == ref, "计划已变化，请重新核对")
    return row


def _history(db, ref, event):
    db.execute("INSERT INTO history VALUES (?,?,?,?,?)", (*jobkey(ref), event, time.time()))


def _change(db, ref, event, **values):
    values["updated"] = time.time()
    db.execute("UPDATE jobs SET "+",".join(k+"=?" for k in values)+" WHERE "+KEY,
               (*values.values(), *jobkey(ref)))
    _history(db, ref, event)


def _enqueue(db, peer, kind, ref, **fields):
    seq = _link(db, peer)["sent"]+1
    db.execute("UPDATE links SET sent=? WHERE id=?", (seq, peer))
    body = pack(dict(kind=kind, ref=ref, **fields))
    db.execute("INSERT INTO outbox(peer,seq,payload,run_id) VALUES(?,?,?,?)", (peer, seq, body, ref["run_id"]))


def _insert(db, peer, plan, data, state):
    now = time.time()
    sent = plan["sent_us"] / 1_000_000 if "sent_us" in plan else now
    db.execute("INSERT INTO jobs(origin,call_id,run_id,peer,plan,content,state,created,updated) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (*jobkey(plan), peer, pack(plan), data, state, sent, now))
    _history(db, plan, state)


def _progress(db, row, state, reason="", result=None):
    ref = reference(json.loads(row["plan"]))
    _change(db, ref, state, state=state, reason=reason, result=pack(result) if result else None, cancelling=0)
    _enqueue(db, row["peer"], "progress", ref, state=state, reason=reason, result=result)


def _validate(node, row, result=None):
    plan = json.loads(row["plan"])
    outgoing = node["id"] == row["origin"]
    check_plan(plan, node["uid"], node["id"] if outgoing else row["peer"],
               row["peer"] if outgoing else node["id"], ACTORS, row["content"])
    require(jobkey(plan) == jobkey(row), "工单归属不符")
    return verify_result(plan, row["content"], result or json.loads(row["result"]))


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / FOLDER
        self.file = self.path / DATABASE
        _safe(self.path, True)
        _safe(self.file, False)
        with self.tx(False) as db:
            self.node = dict(_one(db, "SELECT * FROM node"))
            migrate = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='permits'").fetchone() is None
        if migrate:
            with self.tx() as db:
                db.executescript(SCHEMA)
        self.id = self.node["id"]

    @classmethod
    def init(cls, root, label, project, cursor=False, uid=None):
        root = Path(root).resolve()
        require(not projects.get_project(root, project)["archived"], "项目已归档")
        text(label, 48)
        peer_guard.inspect(label, "设备名称")
        uid = uid or "p-"+secrets.token_hex(14)
        require(isinstance(uid, str) and re.fullmatch(r"p-[0-9a-f]{28}", uid), "项目 UID 无效")
        folder = root / FOLDER
        folder.mkdir(mode=0o700, exist_ok=True)
        _safe(folder, True)
        path = folder / DATABASE
        require(not path.exists(), "节点已初始化，禁止覆盖")
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO node VALUES(?,?,?,?,?)", ("node_"+secrets.token_hex(16),
                        label, project, uid, int(cursor)))
            db.commit()
        return cls(root)

    @contextlib.contextmanager
    def tx(self, write=True):
        _safe(self.path, True)
        _safe(self.file, False)
        with connection_guard(self.file), contextlib.closing(
                sqlite3.connect(self.file.as_uri()+"?mode=rw", timeout=5, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def active(self):
        # Read only. Recreating a missing project on a connection heartbeat could restore access.
        rows = [row for row in projects._load(self.root)["projects"]
                if isinstance(row, dict) and row.get("id") == self.node["project"]]
        require(len(rows) == 1 and not rows[0].get("archived"), "绑定项目不可用或已归档")

    def worker_active(self):
        """The SSH endpoint and the executor can run in different processes."""
        try:
            fd = os.open(self.path / "executor.lock", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
        finally:
            os.close(fd)

    def identity(self):
        return {k: self.node[k] for k in ("id", "label", "project", "uid")}

    def _account(self, peer):
        return peer_vault.name("pair", self.id, identifier(peer))

    def pair_key(self, peer):
        with self.tx(False) as db:
            require(_link(db, peer)["secret"] == b"vault-v1", "旧配对需先运行 peer secure")
        key = peer_vault.get(self._account(peer))
        require(len(key) == 32, "设备密钥不可用")
        return key

    def secure(self):
        """Idempotent upgrade. A failed write/read-back leaves the old DB transaction intact."""
        count = 0
        with self.tx() as db:
            for link in db.execute("SELECT * FROM links WHERE enabled=1").fetchall():
                account = self._account(link["id"])
                key = link["secret"]
                if key == b"vault-v1":
                    require(len(peer_vault.get(account)) == 32, "无法校验系统凭据")
                    continue
                require(isinstance(key, bytes) and len(key) == 32, "设备密钥无效")
                peer_vault.put(account, key)
                db.execute("UPDATE links SET secret=? WHERE id=?", (b"vault-v1", link["id"]))
                count += 1
        return count

    def _register(self, peer, label, key, host=None, remote_dir=None):
        """Create a transport with *no* authority to send or execute work."""
        identifier(peer)
        require(peer != self.id and isinstance(key, bytes) and len(key) == 32, "配对参数无效")
        text(label, 48)
        peer_guard.inspect(label, "设备名称")
        self.active()
        with self.tx() as db:
            require(not db.execute("SELECT 1 FROM links WHERE id=?", (peer,)).fetchone(), "该设备已登记")
            peer_vault.put(self._account(peer), key)
            db.execute("INSERT INTO links(id,label,secret,host,remote_dir,outbound,inbound) VALUES(?,?,?,?,?,?,?)",
                       (peer, label, b"vault-v1", host, remote_dir, "[]", "[]"))

    def enable(self, peer, send, receive):
        from collab import peer_consent
        return peer_consent.request(self, peer, "expand", dict(send=send, receive=receive))

    def link(self, peer):
        with self.tx(False) as db:
            return {k: v for k, v in dict(_link(db, peer)).items() if k != "secret"}

    def deactivate(self, peer):
        with self.tx() as db:
            _link(db, peer)
            db.execute("UPDATE links SET enabled=0, secret=X'', last_seen=0 WHERE id=?", (peer,))
            for row in db.execute("SELECT * FROM jobs WHERE peer=? AND origin=? "
                                  "AND state IN ('queued','waiting','running')", (peer, peer)).fetchall():
                ref = reference(json.loads(row["plan"]))
                if row["state"] == "running":
                    _change(db, ref, "revoked", cancelling=1)
                else:
                    _change(db, ref, "revoked", state="cancelled", reason="已撤权")
            # Stop tracking locally. A revoked stream cannot prove that the remote job stopped.
            for row in db.execute("SELECT origin,call_id,run_id FROM jobs WHERE peer=? AND "
                                  "((origin=? AND state IN ('prepared','sending','queued','waiting','running')) "
                                  "OR state='uncertain')", (peer, self.id)).fetchall():
                _change(db, row, "revoked", state="revoked", cancelling=0,
                        reason="已撤权，停止跟踪。此前启动的任务需在执行设备核实。")
            db.execute("DELETE FROM outbox WHERE peer=?", (peer,))
            from collab import peer_direct
            peer_direct.revoke(db, peer)
            db.execute("UPDATE permits SET state='revoked' WHERE peer=? AND state IN ('pending','submitted')", (peer,))
        peer_vault.forget(self._account(peer))

    def status(self, peer, error=""):
        with self.tx() as db:
            db.execute("UPDATE links SET last_seen=coalesce(?,last_seen),error=?,drained=0 WHERE id=? AND enabled=1",
                       (None if error else time.time(), error, peer))

    def _video_source(self, db, peer, ref, delivery):
        row = _job(db, ref)
        plan = json.loads(row["plan"])
        require(row["peer"] == peer and row["state"] == "done" and plan["action"] == RENDER,
                "复验必须引用本机和这台设备之间已交付的样片")
        result = json.loads(row["result"])
        require(receipt(result) == delivery, "复验所指的成片已变化")
        return _validate(self.node, row, result)

    def video_source(self, peer, data):
        from collab import peer_video
        item = peer_video.parse(VERIFY, data)
        with self.tx(False) as db:
            _link(db, peer)
            files = self._video_source(db, peer, item["ref"], item["delivery"])
        require(peer_video.source(item["ref"], item["delivery"], files) == data,
                "原片摘要、时间轴或工具记录不匹配")
        return files

    def request_verification(self, ref, delivery, request_id):
        from collab import peer_video
        with self.tx(False) as db:
            row = _job(db, ref)
            require(row["origin"] == row["peer"], "只能由出片设备向原发单设备申请跨机复验")
            files = self._video_source(db, row["peer"], ref, delivery)
            subject = "复验 · " + json.loads(row["plan"])["subject"][:72]
        return self.post(row["peer"], subject, VERIFY, peer_video.source(ref, delivery, files),
                         request_id=identifier(request_id, "call_"))

    def post(self, peer, subject, action, data, *, previous=None, request_id=None, sender=None, prepare=False):
        self.active()
        subject = text(subject).strip()
        peer_guard.proposal(subject, action, data)
        if action == VERIFY:
            from collab.peer_video import parse
            require(parse(VERIFY, data)["ref"]["origin"] == peer, "复验需要发回原机")
            self.video_source(peer, data)
        with self.tx() as db:
            link = _link(db, peer)
            require(isinstance(action, str) and action in json.loads(link["outbound"]), "对端没有开放此动作")
            call = None
            if previous is not None:
                old = _job(db, previous)
                require(old["origin"] == self.id and old["peer"] == peer and old["state"] in
                        ("done", "cancelled", "failed"), "上一轮未确认停止，不能重跑")
                require(json.loads(old["plan"])["action"] == action, "重发不能更换动作")
                if action in PROJECTS:
                    require(peer_project.parse(old["content"])["tests"] == peer_project.parse(data)["tests"],
                            "同一工单不能替换测试文件")
                require(json.loads(old["plan"]).get("sender") == sender, "仅原发单 Agent 可以重发")
                if sender and old["review"]:
                    require(json.loads(old["review"])["verdict"] == "revise", "已通过或拒绝的交付不能重发")
                require(old["state"] != "done" or old["review"], "请先裁决上一轮交付")
                call = old["call_id"]
                require(_one(db, "SELECT run_id FROM jobs WHERE origin=? AND call_id=? ORDER BY rowid DESC",
                             (self.id, call))[0] == old["run_id"], "已有更新轮次")
            elif request_id is not None:
                call = identifier(request_id, "call_")
                first = db.execute("SELECT * FROM jobs WHERE origin=? AND call_id=? ORDER BY rowid",
                                   (self.id, call)).fetchone()
                if first:
                    p = json.loads(first["plan"])
                    require(p.get("sender") == sender, "工单编号已在使用")
                    require((first["peer"], p["subject"], p["action"], first["content"]) ==
                            (peer, subject, action, data), "同一派单号对应不同内容")
                    return reference(p)
            require(link["sent"] - link["confirmed"] < MAX_BACKLOG, "离线积压，请先同步")
            plan = make_plan(self.node["uid"], self.id, peer, subject, action, data, call, sender=sender)
            _insert(db, peer, plan, data, "prepared" if prepare else "sending")
            ref = reference(plan)
            if not prepare:
                _enqueue(db, peer, "offer", ref, plan=plan, data=encode(data))
            return ref

    def dispatch(self, ref, sender):
        """Commit a prepared plan and its offer once, even if run is retried after an IO error."""
        self.active()
        with self.tx() as db:
            row = _job(db, ref)
            plan = json.loads(row["plan"])
            require(row["origin"] == self.id and sender and plan.get("sender") == sender, "仅原发单 Agent 可以启动")
            if row["state"] != "prepared":
                return
            link = _link(db, row["peer"])
            require(link["sent"] - link["confirmed"] < MAX_BACKLOG, "离线积压，请先同步")
            check_plan(plan, self.node["uid"], self.id, link["id"], json.loads(link["outbound"]), row["content"])
            peer_guard.proposal(plan["subject"], plan["action"], row["content"])
            _change(db, ref, "sending", state="sending")
            _enqueue(db, link["id"], "offer", ref, plan=plan, data=encode(row["content"]))

    def retry(self, ref, *, sender=None):
        with self.tx(False) as db:
            row = _job(db, ref)
            plan = json.loads(row["plan"])
        return self.post(row["peer"], plan["subject"], plan["action"], row["content"], previous=ref, sender=sender)

    def revise(self, ref, data, *, sender=None):
        with self.tx(False) as db:
            row = _job(db, ref)
            plan = json.loads(row["plan"])
            require(plan["action"] in TASKS and row["review"]
                    and json.loads(row["review"])["verdict"] == "revise", "请先打回本轮 Agent 交付")
        return self.post(row["peer"], plan["subject"], plan["action"], data, previous=ref, sender=sender)

    def cancel(self, ref, *, sender=None):
        with self.tx() as db:
            row = _job(db, ref)
            require(row["origin"] == self.id and row["state"] not in TERMINAL, "只能取消本机派出的未结束工单")
            require(json.loads(row["plan"]).get("sender") == sender, "仅原发单 Agent 可以取消")
            if row["state"] == "prepared":
                _change(db, ref, "cancelled", state="cancelled", reason="未启动即取消")
                return
            if row["cancelling"]:
                return
            _link(db, row["peer"])
            # If no byte has left this node, replace the offer with an empty sequence slot.
            if row["state"] == "sending" and db.execute(
                    "UPDATE outbox SET payload=? WHERE peer=? AND run_id=? AND sent=0",
                    (pack({"kind":"skip"}), row["peer"], ref["run_id"])).rowcount:
                _change(db, ref, "cancelled", state="cancelled", reason="发出前取消")
            else:
                _change(db, ref, "cancel_requested", cancelling=1)
                _enqueue(db, row["peer"], "cancel", ref)

    def decide_incoming(self, ref, allow):
        self.active()
        with self.tx() as db:
            row = _job(db, ref)
            require(row["origin"] == row["peer"] and row["state"] == "waiting", "此轮不在等待接单")
            link = _link(db, row["peer"])
            if allow:
                require(online(link), "连接待核对，请重连后再同意")
                _progress(db, row, "queued")
            else:
                _progress(db, row, "cancelled", "接单端拒绝")

    def reconcile(self, ref):
        """The executor's owner attests the old process has stopped, without claiming any delivery."""
        self.active()
        with self.tx() as db:
            row = _job(db, ref)
            require(row["origin"] == row["peer"] and row["state"] == "uncertain",
                    "仅执行端可以核对状态不明的轮次")
            require(online(_link(db, row["peer"])), "请重连后核对")
            _progress(db, row, "failed", "执行端已核实进程退出，无可验收的交付。额度请另行核对。")

    def pickup(self, ref, delivery, review=None, *, sender=None):
        self.active()
        with self.tx() as db:
            row = _job(db, ref)
            link = _link(db, row["peer"])
            require(row["origin"] == self.id and row["state"] == "done", "仅发单设备可以查收和验收")
            require(json.loads(row["plan"]).get("sender") == sender, "仅原发单 Agent 可以查收或验收")
            require(receipt(json.loads(row["result"])) == delivery, "交付编号或摘要不匹配")
            files = _validate(self.node, row)
            if review is not None:
                action = json.loads(row["plan"])["action"]
                checked_review(review, action, measured=bool(sender))
                if action in PROJECTS:
                    peer_project.require_pass(files, review)
                peer_guard.inspect(review["comment"], "验收意见")
                require(online(link) and row["acked"] and not row["review"], "需在线、已查收且未裁决")
                _change(db, ref, "review", review=pack(review))
                _enqueue(db, row["peer"], "review", ref, delivery=delivery, review=review)
            elif not row["acked"]:
                _change(db, ref, "pickup", acked=time.time())
                _enqueue(db, row["peer"], "pickup", ref, delivery=delivery)


    def outgoing(self, peer):
        self.active()
        with self.tx() as db:
            link = _link(db, peer)
            row = db.execute("SELECT * FROM outbox WHERE peer=? ORDER BY seq LIMIT 1", (peer,)).fetchone()
            event = json.loads(row["payload"]) if row else None
            if event:
                peer_guard.outgoing(event)
                if event["kind"] == "progress" and event.get("result"):
                    record = _job(db, event["ref"])
                    if json.loads(record["plan"])["action"] in PROJECTS:
                        _validate(self.node, record, event["result"])
            if row and not row["sent"]:
                db.execute("UPDATE outbox SET sent=1 WHERE peer=? AND seq=?", (peer, row["seq"]))
            return dict(uid=self.node["uid"], worker=self.worker_active(), ack=link["received"],
                        seq=row["seq"] if row else 0,
                        event=event)

    def incoming(self, peer, packet):
        """Stop and wait per direction. Lost acknowledgements repeat only the last durable event."""
        exact(packet, "uid seq event ack worker")
        require(type(packet["worker"]) is bool, "执行器状态无效")
        require(packet["uid"] == self.node["uid"], "未授权的项目")
        seq, ack, event = (packet[k] for k in ("seq", "ack", "event"))
        require(all(type(i) is int and 0 <= i < 2**63 for i in (seq, ack))
                and (isinstance(event, dict) if seq else event is None), "错误的事件序号")
        self.active()
        with self.tx() as db:
            link = _link(db, peer)
            advanced = False
            if ack != link["confirmed"]:
                require(ack == link["confirmed"]+1 and
                        db.execute("DELETE FROM outbox WHERE peer=? AND seq=? AND sent=1", (peer,ack)).rowcount,
                        "对端确认序号不符")
                db.execute("UPDATE links SET confirmed=? WHERE id=?", (ack,peer))
                advanced = True
            if seq:
                fingerprint = digest(pack(event).encode())
                if seq == link["received"]:
                    require(fingerprint == link["received_digest"], "重投内容已变化")
                else:
                    require(seq == link["received"]+1, "事件序号不连续")
                    self._apply(db, link, event)
                    db.execute("UPDATE links SET received=?,received_digest=? WHERE id=?", (seq,fingerprint,peer))
                    advanced = True
            # Drain previously queued cancellations before the worker takes an offline job.
            if (advanced or not online(link) or time.time()-link["last_seen"] >= 3
                    or packet["worker"] != link["worker"] or (not seq) != link["drained"]):
                db.execute("UPDATE links SET last_seen=?,error='',worker=?,drained=? WHERE id=?",
                           (time.time(), packet["worker"], not seq, peer))
            return advanced

    def _apply(self, db, link, event):
        peer = link["id"]
        kind = event.get("kind")
        if kind == "permission":
            from collab import peer_consent
            peer_consent.receive(self, db, link, event)
            return
        if kind == "skip":
            exact(event, "kind")
            return
        if kind == "offer":
            exact(event, "kind ref plan data")
            plan = event["plan"]
            data = decode(event["data"])
            check_plan(plan, self.node["uid"], peer, self.id, json.loads(link["inbound"]), data)
            peer_guard.proposal(plan["subject"], plan["action"], data)
            ref = reference(plan)
            require(event["ref"] == ref, "计划摘要不符")
            old = db.execute("SELECT plan FROM jobs WHERE "+KEY, jobkey(ref)).fetchone()
            if old:
                require(old["plan"] == pack(plan), "同一轮次对应不同计划")
                return
            require(not db.execute("SELECT 1 FROM jobs WHERE origin=? AND call_id=? AND state NOT IN "
                                   "('cancelled','failed','done')", (peer,plan["call_id"])).fetchone(),
                    "上一轮仍在执行或待核对")
            # A peer retry may change task data, never the issuing Agent or the executor.
            first = db.execute("SELECT plan,content FROM jobs WHERE origin=? AND call_id=? ORDER BY rowid LIMIT 1",
                               (peer, plan["call_id"])).fetchone()
            if first:
                initial = json.loads(first["plan"])
                if initial["action"] in PROJECTS or plan["action"] in PROJECTS:
                    require(plan["action"] == initial["action"] and plan.get("sender") == initial.get("sender"),
                            "同一工单不能更换发单 Agent 或执行器")
                    require(peer_project.parse(first["content"])["tests"] == peer_project.parse(data)["tests"],
                            "同一工单不能替换测试文件")
            full = db.execute("SELECT count(*) FROM jobs WHERE origin=? AND state IN "
                              "('queued','waiting','running')", (peer,)).fetchone()[0] >= MAX_BACKLOG
            state = "queued" if plan["action"] == FILE or plan.get("sender") else "waiting"
            error = "接单队列已满" if full else None
            if not error and plan["action"] == VERIFY:
                from collab import peer_video
                source = peer_video.parse(VERIFY, data)
                try:
                    require(source["ref"]["origin"] == self.id)
                    files = self._video_source(db, peer, source["ref"], source["delivery"])
                    require(peer_video.source(source["ref"], source["delivery"], files) == data)
                except (ValueError, TypeError, KeyError):
                    error = "复验找不到两端一致的原片、时间轴或工具记录"
            if error:
                # Refuse this call explicitly so subsequent cancellations can still arrive.
                _insert(db, peer, plan, data, "failed")
                _progress(db, _job(db, ref), "failed", error)
            else:
                _insert(db, peer, plan, data, state)
                _enqueue(db, peer, "progress", ref, state=state, reason="", result=None)
            return

        ref = event.get("ref")
        row = _job(db, ref)
        require(row["peer"] == peer, "该设备无权处理这轮任务")
        if kind == "progress":
            exact(event, "kind ref state reason result")
            require(row["origin"] == self.id, "执行方无权指定本地裁决")
            state, reason, result = event["state"], text(event["reason"], 160, empty=True), event["result"]
            steps = {"sending": ("waiting", "queued", "failed"), "waiting": ("queued", "cancelled"),
                     "queued": ("running", "cancelled", "failed"), "running": tuple(TERMINAL),
                     "uncertain": ("failed",)}
            require(state in steps.get(row["state"], ()), "执行状态倒退或已结束")
            if state == "done":
                require(isinstance(result, dict), "缺少交付")
                _validate(self.node, row, result)
            else:
                require(result is None, "非交付状态不能附带文件")
            _change(db, ref, state, state=state, reason=reason, started=int(state=="running" or row["started"]),
                    result=pack(result) if result else None, cancelling=0 if state in TERMINAL else row["cancelling"])
            return

        require(row["origin"] == peer, "只接受派单设备的指令")
        if kind == "cancel":
            exact(event, "kind ref")
            if row["state"] in ("waiting","queued"):
                _progress(db, row, "cancelled", "发起人已取消")
            elif row["state"] == "running":
                _change(db, ref, "cancel_requested", cancelling=1)
            # If completion won the race its durable progress event is already in the queue.
            return
        require(kind in ("review", "pickup") and row["state"] == "done", "无效操作或尚未交付")
        exact(event, "kind ref delivery review" if kind=="review" else "kind ref delivery")
        require(receipt(json.loads(row["result"])) == event["delivery"], "对端指定的交付不符")
        files = _validate(self.node, row)
        if kind == "pickup" and not row["acked"]:
            _change(db, ref, "pickup", acked=time.time())
        elif kind == "review":
            require(row["acked"] and not row["review"], "重复裁决或未查收")
            plan = json.loads(row["plan"])
            checked_review(event["review"], plan["action"], measured=bool(plan.get("sender")))
            if plan["action"] in PROJECTS:
                peer_project.require_pass(files, event["review"])
            peer_guard.inspect(event["review"]["comment"], "验收意见")
            _change(db, ref, "review", review=pack(event["review"]))

    def recover(self):
        """Called only under the executor file lock. Never launch an ambiguous job again."""
        with self.tx() as db:
            for row in db.execute("SELECT * FROM jobs WHERE state='running' AND origin!=?", (self.id,)).fetchall():
                if _one(db, "SELECT enabled FROM links WHERE id=?", (row["peer"],))[0]:
                    _progress(db, row, "uncertain", "执行器异常退出，需人工核对，禁止自动重跑")
                else:
                    _change(db, row, "revoked", state="revoked", cancelling=0, reason="执行器退出且设备已撤权")

    def claim(self):
        self.active()
        with self.tx() as db:
            row = db.execute("SELECT j.* FROM jobs j JOIN links l ON j.peer=l.id WHERE j.state='queued' "
                             "AND j.origin!=? AND j.started=0 AND l.enabled=1 AND l.drained=1 AND l.error='' AND l.last_seen>? "
                             "ORDER BY j.created LIMIT 1", (self.id, time.time()-FRESH)).fetchone()
            if row is None:
                return
            link = _link(db, row["peer"])
            plan = json.loads(row["plan"])
            check_plan(plan, self.node["uid"], row["peer"], self.id, json.loads(link["inbound"]), row["content"])
            require(jobkey(row) == jobkey(plan) and online(link), "接单记录或连接异常")
            try:
                peer_guard.proposal(plan["subject"], plan["action"], row["content"])
            except peer_guard.SensitiveContent:
                _progress(db, row, "failed", "内容安全检查未通过，未执行")
                return
            if (not plan.get("sender") and plan["action"] != FILE
                    and not 0 <= time.time() - row["updated"] <= CURSOR_GRANT_SECONDS):
                _progress(db, row, "cancelled", "本次许可超时，未执行")
                return
            _progress(db, row, "running")
            db.execute("UPDATE jobs SET started=1 WHERE "+KEY, jobkey(row))
            return plan, row["content"]

    def cancelled(self, ref):
        with self.tx(False) as db:
            row = _job(db, ref)
            return bool(row["cancelling"] or row["state"] != "running" or
                        not _one(db, "SELECT enabled FROM links WHERE id=?", (row["peer"],))[0])

    def finish(self, ref, *, files=None, reason="", uncertain=False, stopped=False):
        with self.tx() as db:
            row = _job(db, ref)
            require(row["state"] == "running" and row["origin"] == row["peer"], "执行权已失效")
            try:
                peer_guard.inspect(reason, "执行说明")
            except peer_guard.SensitiveContent:
                reason = "执行说明含敏感内容，已拦截"
            if not _one(db, "SELECT enabled FROM links WHERE id=?", (row["peer"],))[0]:
                _change(db, ref, "revoked", state="revoked", cancelling=0, reason="已撤权，未交付")
            elif row["cancelling"] and stopped:
                _progress(db, row, "cancelled", "执行端已确认本地进程停止，可能已消耗模型额度")
            elif uncertain:
                _progress(db, row, "uncertain", reason)
            elif row["cancelling"]:
                is_model = json.loads(row["plan"])["action"] in MODEL
                _progress(db, row, "cancelled", "执行端确认停止"+("，可能已消耗模型额度" if is_model else ""))
            elif files is not None:
                result = make_result(json.loads(row["plan"]), files)
                _validate(self.node, row, result)
                _progress(db, row, "done", result=result)
            else:
                _progress(db, row, "failed", text(reason, 160))

    def _summary(self, row):
        plan = json.loads(row["plan"])
        return dict(ref=reference(plan), peer=row["peer"], direction="out" if row["origin"] == self.id else "in",
                    action=plan["action"], agent=plan["agent"], sender=plan.get("sender"),
                    subject=plan["subject"], size=plan["size"],
                    state=row["state"], reason=row["reason"], started=row["started"], cancelling=bool(row["cancelling"]),
                    created=row["created"], updated=row["updated"], acked=row["acked"],
                    review=json.loads(row["review"]) if row["review"] else None)

    def attention(self):
        # Collapsed HUD: never select plans, bytes, comments or manifests.
        with self.tx(False) as db:
            return db.execute("SELECT count(*) FROM jobs WHERE "+TODO, (self.id, self.id)).fetchone()[0]

    def dashboard(self, before=None, *, todo=False, grouped=False, device=None, direction=None, query=None, window=None):
        with self.tx(False) as db:
            peers = [dict(id=r["id"], label=r["label"], online=online(r), last_seen=r["last_seen"],
                          enabled=bool(r["enabled"]), worker=bool(r["worker"] and online(r)),
                          error=r["error"], pending=r["sent"]-r["confirmed"],
                          actions=json.loads(r["outbound"]) if r["enabled"] else [],
                          inbound=json.loads(r["inbound"]) if r["enabled"] else [])
                     for r in db.execute("SELECT * FROM links ORDER BY label,id")]
            args = (self.id, self.id)
            attention = db.execute("SELECT count(*) FROM jobs WHERE "+TODO, args).fetchone()[0]
            rows = peer_inbox.rows(db, self.id, TODO, before, todo=todo, grouped=grouped,
                                   device=device, direction=direction, query=query, window=window)
            size = peer_inbox.PAGE_SIZE if window is None else len(rows)
            jobs = []
            for row in rows[:size]:
                item = self._summary(row)
                if grouped:
                    item["round_count"] = row["round_count"]
                jobs.append(item)
            approvals = [dict(r) for r in db.execute(
                "SELECT peer,kind,state FROM permits WHERE state IN ('pending','submitted') "
                "AND expires>? ORDER BY rowid DESC LIMIT 40", (time.time(),))]
            return dict(node=self.identity(), worker=self.worker_active(), peers=peers, jobs=jobs, approvals=approvals,
                        attention=attention, more=rows[size-1]["rowid"] if len(rows)>size else None,
                        **({"history": window.page} if window is not None else {}))

    def read_delivery(self, ref, delivery):
        """Export verified files from a specific delivery without acknowledging it."""
        self.active()
        with self.tx(False) as db:
            row = _job(db, ref)
            require(row["state"] == "done" and row["result"], "本轮没有可下载的交付")
            result = json.loads(row["result"])
            require(receipt(result) == delivery, "交付编号或摘要不匹配")
            return result["manifest"], _validate(self.node, row, result)

    def detail(self, ref):
        with self.tx(False) as db:
            row = _job(db, ref)
            detail = self._summary(row)
            plan = json.loads(row["plan"])
            detail["plan"] = plan
            from collab.peer_consent import _status
            permit = db.execute("SELECT * FROM permits WHERE kind=\x27export\x27 AND peer=? AND instr(spec,?) "
                                "ORDER BY rowid DESC LIMIT 1", (row["peer"], ref["run_id"])).fetchone()
            if permit:
                detail["export"] = _status(permit)
            check_plan(plan, self.node["uid"], self.id if row["origin"] == self.id else row["peer"],
                       row["peer"] if row["origin"] == self.id else self.id, ACTORS, row["content"])
            if plan["action"] in PROJECTS:
                detail["task"] = peer_project.parse(row["content"])
            if plan["action"] == TASK:
                from collab import peer_tasks
                detail["task"] = peer_tasks.parse(row["content"])
            if plan["action"] in VIDEO:
                from collab import peer_video
                detail["video"] = peer_video.parse(plan["action"], row["content"])
            detail["rounds"] = [dict(ref=reference(json.loads(r["plan"])), state=r["state"], created=r["created"],
                                     verdict=json.loads(r["review"])["verdict"] if r["review"] else None)
                                for r in db.execute("SELECT plan,state,created,review FROM jobs WHERE origin=? AND call_id=? "
                                                    "ORDER BY rowid DESC LIMIT 100", jobkey(ref)[:2])]
            detail["history"] = [dict(r) for r in db.execute(
                "SELECT event,stamp FROM history WHERE "+KEY+" ORDER BY rowid", jobkey(ref))]
            if row["result"]:
                result = json.loads(row["result"])
                files = _validate(self.node, row)
                detail.update(manifest=result["manifest"], delivery=receipt(result))
                if plan["action"] in VIDEO:
                    detail.update(peer_video.present(plan["action"], files))
                    if plan["action"] == RENDER:
                        # Always point to the matching original round, never to the newest movie.
                        detail["checks"] = [self._summary(r) for r in db.execute(
                            "SELECT * FROM jobs WHERE peer=? AND origin!=? AND instr(content,?) "
                            "ORDER BY rowid DESC LIMIT 10", (row["peer"], row["origin"], row["run_id"].encode()))
                            if json.loads(r["plan"])["action"] == VERIFY
                            and peer_video.parse(VERIFY, r["content"])["ref"] == ref]
                elif plan["action"] in PROJECTS:
                    detail["files"] = {k: v.decode("utf8") for k, v in files.items() if k != peer_project.ARCHIVE}
                    detail["test_report"] = json.loads(files[peer_project.REPORT])
                else:
                    detail["files"] = {k:v.decode("utf8") for k,v in files.items()}
                if plan["action"] == TASK:
                    from collab.peer_copy import diff_text
                    detail["diff"] = diff_text(*peer_tasks.copies(row["content"], files))
            return detail
