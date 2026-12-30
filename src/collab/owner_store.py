"""Owner-side inbox. The v1 watcher never interprets these records as ordinary calls.

A single durable transition precedes each irreversible action. Idempotency is scoped to
the issuing node and the exact canonical bytes. A receipt acknowledges an inbox state,
not a network transmission. A restart never reclaims an interrupted running job.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import threading
from pathlib import Path

from collab import deliveries, peer_guard, peer_project, peer_store
from collab.peer_model import digest, exact, identifier, require

FOLDER = ".collab_owner"
NAME = "messages.sqlite3"
EXECUTE = ("question", "task")
PASSIVE = ("note", "append")
TERMINAL = ("complete", "failed", "cancelled", "unknown", "timeout", "blocked", "revoked", "expired")
STATES = (*TERMINAL, "queued", "running", "received", "sending")
MAX_WAITING = 64
MAX_TEXT = 3000
MAX_QUEUE = 8000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  source TEXT NOT NULL, id TEXT NOT NULL, project TEXT NOT NULL, target TEXT NOT NULL,
  peer TEXT NOT NULL, flow TEXT NOT NULL, agent TEXT NOT NULL, mode TEXT NOT NULL,
  payload TEXT NOT NULL, fingerprint TEXT NOT NULL, created REAL NOT NULL, expires INTEGER NOT NULL,
  status TEXT NOT NULL, delivered REAL, seen REAL, started REAL, ended REAL, updated REAL NOT NULL,
  reason TEXT DEFAULT '', seq INTEGER DEFAULT 0, cancelled REAL, result TEXT, receipt TEXT,
  subject TEXT NOT NULL, call_id TEXT NOT NULL, run_id TEXT NOT NULL, snapshot_id TEXT,
  picked REAL, verdict TEXT, feedback TEXT, decided REAL, tree TEXT, material TEXT, material_error TEXT,
  checks TEXT, verification TEXT, verified REAL, confirmed TEXT,
  PRIMARY KEY(source,id)
);
CREATE INDEX IF NOT EXISTS owner_project ON messages(project,created);
CREATE INDEX IF NOT EXISTS owner_claim ON messages(status,created);
CREATE INDEX IF NOT EXISTS owner_ref ON messages(project,source,call_id);
CREATE INDEX IF NOT EXISTS owner_mail ON messages(project,agent,mode,seen);
CREATE TABLE IF NOT EXISTS commands (
  id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, source TEXT NOT NULL, request TEXT NOT NULL,
  operation TEXT NOT NULL, stamp REAL NOT NULL, proof TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  source TEXT NOT NULL, id TEXT NOT NULL, event TEXT NOT NULL, stamp REAL NOT NULL, seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outbound (
  id TEXT PRIMARY KEY, peer TEXT NOT NULL, expires INTEGER NOT NULL, payload TEXT NOT NULL,
  attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tombstones (
  source TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT NOT NULL, expires INTEGER NOT NULL,
  PRIMARY KEY(source,id)
);
PRAGMA user_version=1;
"""


def pack(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def unpack(value):
    return json.loads(value, object_pairs_hook=deliveries._unique_fields)


def fingerprint(value):
    return digest(pack(value).encode("utf-8"))


def request_id(value):
    return identifier(value, "dm_")


def key(row):
    return row["source"], row["id"]


def origin(row):
    return "owner_" + row["source"]


def routing(row):
    return {k: row[k] for k in ("request_id", "source", "target", "project", "agent", "action", "mode")}


def refs(msg):
    # Stable across nodes and unique even when two origins chose the same request id.
    mid = fingerprint([msg["source"], msg["request_id"]])[:32]
    return dict(call_id="call_" + mid, run_id="run_" + fingerprint(["run", mid])[:32])


def snapshot(row, result):
    return "snap_" + fingerprint([row["run_id"], row["fingerprint"], result])[:32] if result else None


def package(msg, result):
    """Rebuild the complete isolated delivery from the frozen manifest, never trust a returned archive."""
    exact(result, "answer changes results")
    require(isinstance(result["answer"], str) and result["answer"].strip()
            and len(pack(result).encode()) <= 320 * 1024, "答复缺失或过大。")
    peer_guard.inspect(pack(result), "交付")
    if msg["bundle"] is None:
        require(result["changes"] is None and result["results"] == [], "纯文字任务不接受文件交付。")
        return None
    data = peer_project.build(**msg["bundle"])
    plan = dict(**refs(msg), origin=msg["source"], action=msg["action"], agent=msg["agent"],
                sha256=digest(data), target=msg["target"], request_id=msg["request_id"])
    files = peer_project.output(plan, data, result["changes"], result["results"])
    report = peer_project.verify(plan, data, files)
    return files, report


def location(root):
    return Path(root).resolve() / FOLDER


def exists(root):
    return (location(root) / NAME).is_file()


def _secure(root, create):
    path = location(root)
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    peer_store._safe(path, True)
    file = path / NAME
    if create and not file.exists():
        try:
            os.close(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        except FileExistsError:
            pass
    peer_store._safe(file, False)
    for suffix in ("-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            peer_store._safe(path / (NAME + suffix), False)
    return file


# Keep read-only and write handles to this private database from racing
# in one process (notably SQLite on macOS). Cross-process decisions still
# use BEGIN IMMEDIATE. Never run a model, Git or a system prompt in this lock.
_CONNECTION = threading.RLock()
_generation = 0


def generation():
    """In-process freshness hint for the overlay. External writes still use the TTL."""
    return _generation


@contextlib.contextmanager
def database(root, *, write=False):
    with _CONNECTION, _transaction(root,write) as db:
        yield db


@contextlib.contextmanager
def _transaction(root,write):
    file = _secure(root, write)
    mode = "rw" if write else "ro"
    with contextlib.closing(sqlite3.connect(file.as_uri() + "?mode=" + mode, timeout=3, uri=True,
                                           isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if write and version == 0:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
        else:
            require(version == 1, "暂不支持该版本的所有者消息库。")
        if not write:
            db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield db
        except BaseException:
            db.rollback()
            raise
        else:
            db.commit()
            if write and db.total_changes:
                global _generation
                _generation += 1


def find(db, source, rid):
    row = db.execute("SELECT * FROM messages WHERE source=? AND id=?", (source, rid)).fetchone()
    if row is None:
        raise LookupError("未找到这条消息。")
    return dict(row)


def fetch(root, source, rid):
    with database(root) as db:
        return find(db, source, request_id(rid))


def payload(row):
    msg = unpack(row["payload"])
    require(fingerprint(msg) == row["fingerprint"] and msg["request_id"] == row["id"]
            and all(msg[k] == row[k] for k in ("source", "target", "agent", "mode"))
            and msg["expires"] == row["expires"] and msg["subject"] == row["subject"]
            and all(row[k] == v for k, v in refs(msg).items()), "消息记录不一致。")
    return msg


def _event(db, row, event):
    db.execute("INSERT INTO events VALUES(?,?,?,?,?)", (*key(row), event, row["updated"], row["seq"]))


def _queue(db, mid, peer, msg, expires):
    peer_guard.inspect(pack(msg), "直发内容")
    db.execute("INSERT INTO outbound(id,peer,expires,payload) VALUES(?,?,?,?)", (mid, peer, expires, pack(msg)))


def _receipt(db, row):
    message = dict(kind="receipt", **routing(payload(row)), fingerprint=row["fingerprint"], seq=row["seq"],
                   **{k: row[k] for k in ("status", "delivered", "seen", "started", "ended", "reason")},
                   result=unpack(row["result"]) if row["result"] else None)
    mid = "dm_" + fingerprint(["receipt", key(row), row["seq"]])[:32]
    _queue(db, mid, row["peer"], message, int(time.time())+6*86400)


def change(db, row, event, *, notify=True, **fields):
    allowed = {"status", "delivered", "seen", "started", "ended", "reason", "cancelled", "result",
               "receipt", "seq", "picked", "feedback", "verdict", "tree", "material", "material_error",
               "snapshot_id", "checks", "verification", "verified", "confirmed", "decided"}
    require(set(fields) <= allowed)
    if notify:
        fields.setdefault("seq", row["seq"] + 1)
    if fields.get("result"):
        fields["snapshot_id"] = snapshot(row, unpack(fields["result"]))
    fields["updated"] = time.time()
    db.execute("UPDATE messages SET " + ",".join(k+"=?" for k in fields) + " WHERE source=? AND id=?",
               (*fields.values(), *key(row)))
    row.update(fields)
    _event(db, row, event)
    if notify and row["flow"] == "in":
        _receipt(db, row)
    return row


def _id(db, operation, cid, token, data, proof):
    """Consume an authenticated command in the same transaction as its effect."""
    previous = db.execute("SELECT * FROM commands WHERE id=?", (cid,)).fetchone()
    if previous:
        require(previous["operation"] == operation and previous["fingerprint"] == token
                and (previous["source"],previous["request"]) == data, "请求编号已对应不同内容。")
        return False
    db.execute("INSERT INTO commands VALUES(?,?,?,?,?,?,?)",
               (request_id(cid), token, *data, operation, time.time(), proof))
    return True


def replay(root, cid, token):
    if not exists(root):
        return None
    with database(root) as db:
        cmd = db.execute("SELECT * FROM commands WHERE id=?", (request_id(cid),)).fetchone()
        if cmd:
            require(cmd["fingerprint"] == token, "同一请求编号对应不同内容。")
            return find(db, cmd["source"], cmd["request"])
    return None


def receive(root, msg, project, *, incoming=None, token=None, proof=None, error=""):
    source, rid = msg["source"], msg["request_id"]
    flow = "in" if incoming else "local" if msg["target"] == "local" else "out"
    peer = incoming or (msg["target"] if flow == "out" else "")
    now, fp = time.time(), fingerprint(msg)
    remote = flow == "out"
    with database(root, write=True) as db:
        if not incoming:
            if not _id(db, "send", rid, token, (source, rid), proof):
                return find(db, source, rid)
        prev = db.execute("SELECT fingerprint FROM messages WHERE source=? AND id=?", (source,rid)).fetchone()
        if prev:
            require(prev["fingerprint"] == fp, "同一编号对应不同工单。")
            return find(db, source, rid)
        require(db.execute("SELECT count(*) FROM messages").fetchone()[0]<MAX_QUEUE, "消息已达本机容量限制。")
        status = "sending" if remote else "queued" if msg["mode"] in EXECUTE else "received"
        if status=="queued" and db.execute("SELECT count(*) FROM messages WHERE status='queued'").fetchone()[0]>=MAX_WAITING:
            error = "执行队列已满，本次未启动。"
        deleted = db.execute("SELECT * FROM tombstones WHERE source=? AND id=?", (source,rid)).fetchone()
        if deleted:
            require(deleted["fingerprint"] == fp)
            status = "cancelled"
        elif error:
            status = "blocked"
        elif now>=msg["expires"]:
            status,error = "expired","任务已过期，未启动。"
        ref = refs(msg)
        db.execute("""INSERT INTO messages
            (source,id,project,target,peer,flow,agent,mode,payload,fingerprint,created,expires,
             status,delivered,ended,updated,reason,seq,subject,call_id,run_id)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (source, rid, project, msg["target"], peer, flow, msg["agent"], msg["mode"], pack(msg), fp,
             msg["issued"], msg["expires"], status, None if remote else now,
             now if status in TERMINAL else None, now, error, 0 if remote else 1, msg["subject"], ref["call_id"], ref["run_id"]))
        row = find(db,source,rid)
        _event(db,row,"verified" if not incoming else "received")
        if remote and status=="sending":
            _queue(db,rid,peer,msg,msg["expires"])
        elif incoming:
            _receipt(db,row)
        return row


def unconfirmed(row):
    if row["flow"]!="out" or row["status"] in TERMINAL:
        return False
    now=time.time()
    return ((row["status"]=="sending" and row["expires"]<=now)
            or bool(row["cancelled"] and row["cancelled"]+6*86400<=now))


def cancel(root, source, rid, *, incoming=None, cid=None, token=None, proof=None):
    now = time.time()
    with database(root, write=True) as db:
        db.execute("DELETE FROM tombstones WHERE expires<=?", (now,))
        try:
            row = find(db,source,rid)
        except LookupError:
            if not incoming:
                raise
            # A delayed request cannot run if its authenticated cancellation arrived first.
            db.execute("INSERT OR IGNORE INTO tombstones VALUES(?,?,?,?)",
                       (source, rid, incoming["fingerprint"], int(now)+7*86400))
            return
        msg = payload(row)
        if incoming:
            require(row["flow"]=="in" and routing(incoming)==routing(msg)
                    and incoming["fingerprint"]==row["fingerprint"])
        else:
            require(row["flow"]!="in", "只能中止从本机发起的运行。")
            if not _id(db, "cancel", cid, token, key(row), proof):
                return row
            require(not unconfirmed(row),"接单时限已过，尚未收到执行端回执。")
        require(row["mode"] in EXECUTE, "该消息没有启动执行。")
        if row["status"] in TERMINAL or row["cancelled"]:
            return row
        if row["flow"]=="out":
            # If never submitted to transport, suppress both messages. Otherwise
            # wait for the target's disposition, even if the link is down.
            unsent=db.execute("SELECT 1 FROM outbound WHERE id=? AND attempted=0", (rid,)).fetchone()
            if unsent:
                db.execute("DELETE FROM outbound WHERE id=?", (rid,))
                return change(db,row,"cancelled",notify=False,status="cancelled",cancelled=now,ended=now)
            db.execute("DELETE FROM outbound WHERE id=?", (rid,))
            _queue(db,cid,row["peer"],dict(kind="cancel", **routing(msg), fingerprint=row["fingerprint"]),
                   int(now)+6*86400)
            return change(db,row,"cancel-requested",notify=False,cancelled=now)
        if row["status"]=="queued":
            return change(db,row,"cancelled",status="cancelled",cancelled=now,ended=now)
        return change(db,row,"cancel-requested",notify=False,cancelled=now)


def receipt(root, peer, message):
    exact(message,"kind source target project action mode agent request_id fingerprint seq status "
          "delivered seen started ended reason result")
    with database(root, write=True) as db:
        row = find(db,message["source"],message["request_id"])
        msg = payload(row)
        require(row["flow"]=="out" and row["peer"]==peer and routing(msg)==routing(message)
                and message["fingerprint"]==row["fingerprint"] and message["kind"]=="receipt")
        seq, status = message["seq"], message["status"]
        require(type(seq) is int and 0<seq<2**31)
        receipt_hash=fingerprint(message)
        if seq<=row["seq"]:
            require(seq<row["seq"] or receipt_hash==row["receipt"], "相同回执序号内容冲突。")
            return
        require(row["status"] not in TERMINAL and status in STATES and status!="sending")
        if row["mode"] in PASSIVE:
            require(status in ("received","revoked","expired","blocked")
                    and message["started"] is None and message["result"] is None)
        else:
            require(status!="received" and (row["status"]!="running" or status!="queued"))
        for field in ("delivered","seen","started","ended"):
            value=message[field]
            if value is not None:
                require(type(value) in (float,int) and 0<value<=time.time()+120)
            require(row[field] is None or value==row[field], "回执状态不可倒退。")
        require(message["delivered"] is not None and (message["ended"] is not None)==(status in TERMINAL))
        require(isinstance(message["reason"],str) and len(message["reason"])<=500)
        require((status=="complete")==bool(message["result"] is not None))
        if status in ("complete","running"):
            require(message["started"] is not None)
        if status=="complete":
            package(msg,message["result"])
        values={k:message[k] for k in ("status","delivered","started","ended","seen","reason","seq")}
        change(db,row,"receipt",notify=False,receipt=receipt_hash,**values,
               result=pack(message["result"]) if message["result"] is not None else None)
