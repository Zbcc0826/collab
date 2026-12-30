"""Optional v2 owner-message lane on a paired v1 Wire.

A frame acknowledgment means only that the other device durably queued the
envelope. This module has no dispatcher, approval verb, runner or watch event.
"""
from __future__ import annotations

import contextlib
import json
import secrets
import sqlite3
import time

from collab import peer_guard
from collab.peer_model import ACTORS, PROJECTS, digest, exact, identifier, require, text
from collab.peer_store import FRESH, _link, online
from collab.peer_wire import MAX_FRAME_BYTES, MAX_JSON_DEPTH, _dumps_strict

MODES = ("note", "question", "task", "append")
MAX_PAYLOAD = 480 * 1024
MAX_LIFETIME = 7 * 24 * 3600
CATALOG_TTL = 30
MAX_PENDING = 64
MAX_RECORDS = 4096
LEGACY = "对端为 1.0 或未协商直发"
INVALID = "直发协议或队列异常，请重新连接"
OFFLINE = "设备离线，无法直发"
_ERRORS = (ValueError, OSError, sqlite3.Error)

# Distinct tables in the same private database let revoke and queue cleanup
# commit together. Never use executescript here: it commits the enclosing tx.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS direct_local (
       id INTEGER PRIMARY KEY CHECK(id=1), targets TEXT NOT NULL, seen REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS direct_routes (
       peer TEXT PRIMARY KEY REFERENCES links(id), session TEXT NOT NULL,
       supported INTEGER NOT NULL, targets TEXT NOT NULL, seen REAL NOT NULL, reason TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS direct_queue (
       peer TEXT NOT NULL REFERENCES links(id), flow TEXT NOT NULL, message_id TEXT NOT NULL,
       expires INTEGER NOT NULL, fingerprint TEXT NOT NULL, body TEXT, sent INTEGER NOT NULL DEFAULT 0,
       kind TEXT NOT NULL, action TEXT NOT NULL, mode TEXT NOT NULL,
       PRIMARY KEY(peer,flow,message_id))""",
    "CREATE INDEX IF NOT EXISTS direct_expiry ON direct_queue(expires)",
    "CREATE INDEX IF NOT EXISTS direct_waiting ON direct_queue(flow,peer) WHERE body IS NOT NULL",
)
_KEY = "peer=? AND flow=? AND message_id=?"


def _installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='direct_routes'").fetchone()


def _install(db):
    if not _installed(db):
        for statement in _SCHEMA:
            db.execute(statement)


def revoke(db, peer):
    """Called only in the local device-revocation transaction."""
    if _installed(db):
        db.execute("DELETE FROM direct_queue WHERE peer=?", (peer,))
        db.execute("DELETE FROM direct_routes WHERE peer=?", (peer,))


def _pack(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _grants(link, direction):
    actions = json.loads(link[direction])
    require(isinstance(actions, list) and all(isinstance(a, str) for a in actions), "设备授权记录无效")
    return set(PROJECTS).intersection(actions)


def _targets(rows, allowed=PROJECTS):
    require(isinstance(rows, list) and len(rows) <= len(PROJECTS), "直发执行者列表无效")
    seen = set()
    for item in rows:
        exact(item, "agent action model modes busy policy")
        action, modes = item["action"], item["modes"]
        require(action in PROJECTS and ACTORS[action] == item["agent"] and action not in seen,
                "直发执行者与权限不匹配")
        require(isinstance(modes, list) and 0 < len(modes) <= len(MODES)
                and all(m in MODES for m in modes) and len(set(modes)) == len(modes)
                and type(item["busy"]) is bool, "直发模式或忙碌状态无效")
        for key in ("model", "policy"):
            peer_guard.inspect(text(item[key], 160), "执行者信息")
        seen.add(action)
    return [item for item in rows if item["action"] in allowed]


def _collect(db, now):
    # A transport lifetime limits the time to accept a packet. An already
    # accepted, unconsumed disposition must survive until its owner commits
    # it. The same applies to a disposition that has not yet been ACKed.
    # Keep only a fingerprint for requests provably never put on the wire.
    db.execute("""UPDATE direct_queue SET body=NULL WHERE expires<=? AND body IS NOT NULL
                  AND flow='out' AND kind='request' AND sent=0""", (int(now),))
    db.execute("""DELETE FROM direct_queue WHERE expires<=?
                  AND NOT (kind IN ('receipt','decision') AND body IS NOT NULL)
                  AND NOT (flow='out' AND kind='request' AND sent=0)""", (int(now),))


def unsent(store):
    """Compact evidence only. Absence is never proof of delivery or expiry."""
    with store.tx(False) as db:
        if not _installed(db):
            return []
        return [dict(row) for row in db.execute("""
            SELECT peer,message_id,expires,fingerprint FROM direct_queue
            WHERE flow='out' AND kind='request' AND sent=0 AND body IS NULL AND expires<=?
            ORDER BY expires LIMIT 64""", (int(time.time()),))]


def forget_unsent(store, rows):
    with store.tx() as db:
        db.executemany("""DELETE FROM direct_queue WHERE flow='out' AND kind='request' AND sent=0
                          AND peer=:peer AND message_id=:message_id AND expires=:expires
                          AND fingerprint=:fingerprint AND expires<=:now""",
                       [dict(row, now=int(time.time())) for row in rows])


def matches_unsent(record, payload):
    envelope = dict(message_id=record["message_id"], expires=record["expires"], payload=payload)
    return record["fingerprint"] == digest(_pack(envelope).encode())


def renew_snapshot(payload):
    """Only passive, idempotent acknowledgments may get a fresh envelope."""
    require(payload["kind"] in ("receipt", "decision"))
    return "dm_" + secrets.token_hex(16), int(time.time()) + 6*86400


def advertise(store, capabilities):
    """Refresh the local service lease. Pass [] to withdraw immediately."""
    store.active()
    targets = _pack(_targets(capabilities))
    with store.tx() as db:
        _install(db)
        now = time.time()
        prev = db.execute("SELECT targets,seen FROM direct_local WHERE id=1").fetchone()
        if prev and prev["targets"] == targets and 0 <= now - prev["seen"] < 5:
            return
        db.execute("INSERT OR REPLACE INTO direct_local VALUES(1,?,?)", (targets, now))
        _collect(db, now)
        # A downgraded installation can still revoke devices in its v1 UI.
        if db.execute("SELECT 1 FROM links WHERE enabled=0").fetchone():
            db.execute("DELETE FROM direct_queue WHERE peer IN (SELECT id FROM links WHERE enabled=0)")
            db.execute("DELETE FROM direct_routes WHERE peer IN (SELECT id FROM links WHERE enabled=0)")


def _local(db, link):
    row = db.execute("SELECT * FROM direct_local WHERE id=1").fetchone()
    if not row or not 0 <= time.time() - row["seen"] < CATALOG_TTL:
        return []
    return _targets(json.loads(row["targets"]), _grants(link, "inbound"))


def _remote(db, link):
    route = _installed(db) and db.execute("SELECT * FROM direct_routes WHERE peer=?", (link["id"],)).fetchone()
    supported = bool(route and route["supported"])
    connected = online(link) and (not route or bool(route["session"]))
    if supported:
        connected = connected and 0 <= time.time() - route["seen"] < FRESH
    targets = []
    if not connected:
        reason = OFFLINE
    elif not supported:
        reason = route["reason"] if route else LEGACY
    else:
        targets = _targets(json.loads(route["targets"]), _grants(link, "outbound"))
        reason = "" if targets else "暂无已授权且支持直发的执行者"
    return dict(supported=supported, online=connected, targets=targets, reason=reason)


def capabilities(store, peer):
    store.active()
    with store.tx(False) as db:
        return _remote(db, _link(db, peer))


def _check(store, peer, flow, message, *, remote=False, scan=True, stored=False):
    """Validate the routing header only. The owner service validates the body."""
    exact(message, "message_id expires payload")
    mid = identifier(message["message_id"], "dm_")
    expiry, payload = message["expires"], message["payload"]
    now = time.time()
    require(type(expiry) is int and 0 < expiry <= now + MAX_LIFETIME + (120 if remote else 0),
            "直发消息期限无效")
    if expiry <= now and not (stored and isinstance(payload, dict) and payload.get("kind") in ("receipt", "decision")):
        require(remote, "直发消息已过期")
        return None
    require(isinstance(payload, dict), "直发内容须为 JSON 对象")
    raw = _dumps_strict(payload, MAX_JSON_DEPTH - 3)
    require(len(raw) <= MAX_PAYLOAD, "直发内容不能超过 480 KiB")
    kind, action = payload.get("kind"), payload.get("action")
    require(kind in ("request", "receipt", "cancel", "decision") and action in PROJECTS
            and payload.get("agent") == ACTORS[action] and payload.get("mode") in MODES, "直发类型或执行者不符")
    request = identifier(payload.get("request_id"), "dm_")
    require((kind == "request") == (mid == request), "直发消息编号与请求编号不符")
    local_request = (flow == "out") != (kind == "receipt")
    endpoints = (store.id, peer) if local_request else (peer, store.id)
    require((payload.get("source"), payload.get("target")) == endpoints
            and payload.get("project") == store.node["uid"], "直发设备或项目不符")
    if scan:
        peer_guard.inspect(raw, "直发内容")
    body = _pack(message)
    return body, digest(body.encode())


def _allowed(link, flow, kind, action, mode, targets):
    local_request = (flow == "out") != (kind == "receipt")
    if action not in _grants(link, "outbound" if local_request else "inbound"):
        return False
    return kind != "request" or any(t["action"] == action and mode in t["modes"] for t in targets)


def _put(db, link, flow, message, targets, checked):
    """Return (fingerprint, inserted). None means backpressure, never ACK."""
    peer = link["id"]
    body, fp = checked
    payload = message["payload"]
    if message["expires"] <= time.time():
        require(flow == "in", "直发消息已过期")
        return None, False
    mid = message["message_id"]
    old = db.execute("SELECT fingerprint FROM direct_queue WHERE " + _KEY, (peer, flow, mid)).fetchone()
    if old:
        require(fp == old[0], "同一编号的直发消息内容已变化")
        return fp, False
    if not _allowed(link, flow, payload["kind"], payload["action"], payload["mode"], targets):
        require(flow == "in", "设备未授权该直发动作或执行者当前不可用")
        return None, False
    _collect(db, time.time())
    total, pending_count = db.execute("SELECT count(*),count(body) FROM direct_queue WHERE peer=? AND flow=?",
                                      (peer, flow)).fetchone()
    if total >= MAX_RECORDS or pending_count >= MAX_PENDING:
        require(flow == "in", "直发队列已满，请稍后重试")
        return None, False
    db.execute("INSERT INTO direct_queue(peer,flow,message_id,expires,fingerprint,body,kind,action,mode) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (peer, flow, mid, message["expires"], fp, body,
                                            payload["kind"], payload["action"], payload["mode"]))
    return fp, True


def enqueue(store, peer, message_id, payload, *, expires):
    """Queue once. The exact same envelope returns False until its expiry."""
    store.active()
    message = dict(message_id=message_id, payload=payload, expires=expires)
    checked = _check(store, identifier(peer), "out", message)
    with store.tx() as db:
        link = _link(db, peer)
        status = _remote(db, link)
        require(status["supported"] and status["online"], status["reason"])
        return _put(db, link, "out", message, status["targets"], checked)[1]


def _read(store, db, row):
    message = json.loads(db.execute("SELECT body FROM direct_queue WHERE rowid=?", (row["rowid"],)).fetchone()[0])
    # Recheck sensitive content before each send, including after an upgrade.
    # Inbound bodies were scanned on arrival. Do not run a full inbox batch
    # of regex checks while holding a shared database lock.
    checked = _check(store, row["peer"], row["flow"], message, remote=True, scan=row["flow"] == "out", stored=True)
    if checked is None:
        return None
    require(checked[1] == row["fingerprint"] and message["message_id"] == row["message_id"]
            and message["expires"] == row["expires"]
            and all(message["payload"][k] == row[k] for k in ("kind", "action", "mode")), "直发消息存储异常")
    if row["flow"] == "out" and message["expires"] <= time.time():
        if row["kind"] not in ("receipt", "decision"):
            return None
        # The original window has closed. Bind a new transport id and a
        # fresh expiry to the same business bytes. Do not alter any job,
        # snapshot, sequence number or owner approval. A lost ACK can yield
        # two deliveries, deduplicated by the business layer.
        mid, expiry = renew_snapshot(message["payload"])
        message.update(message_id=mid, expires=expiry)
        body, fp = _check(store, row["peer"], "out", message)
        db.execute("""UPDATE direct_queue SET message_id=?,expires=?,body=?,fingerprint=?,sent=0
                      WHERE rowid=?""", (mid, expiry, body, fp, row["rowid"]))
    return message


def _waiting(db, flow, peer=None, *, service=False):
    sql = ("SELECT rowid,peer,flow,message_id,expires,kind,action,mode,fingerprint,sent FROM direct_queue "
           "WHERE flow=? AND body IS NOT NULL AND (expires>? OR kind IN ('receipt','decision')) "
           "AND peer IN (SELECT id FROM links WHERE enabled=1)")
    args = (flow, time.time())
    if peer:
        sql += " AND peer=?"
        args += (peer,)
    order = "rowid"
    if service:
        # Select cancellations before applying the batch limit and give
        # each sender a turn. Preserve FIFO within a sender and priority.
        order = ("(kind='cancel') DESC, "
                 "row_number() OVER (PARTITION BY peer,kind='cancel' ORDER BY rowid), rowid")
    elif flow == "out":
        order = "(kind='cancel') DESC, rowid"
    return db.execute(sql + " ORDER BY " + order, args)


def pending(store, limit=20, *, for_owner=False):
    """Durable inbox only. Consume after the owner's own idempotent commit."""
    require(type(limit) is int and 1 <= limit <= MAX_PENDING, "直发读取数量无效")
    store.active()
    result = []
    with store.tx(False) as db:
        if not _installed(db):
            return []
        peers = {}
        for row in _waiting(db, "in", service=for_owner):
            peer = row["peer"]
            if peer not in peers:
                link = _link(db, peer)
                online_now = True
                if for_owner:
                    status = _remote(db, link)
                    online_now = status["online"] and status["supported"]
                peers[peer] = link, _local(db, link), online_now
            link, targets, online_now = peers[peer]
            # Do not discard offline work. The service will recheck the
            # target after reconnection. Receipts and stops can still land.
            if row["kind"] == "request" and not online_now:
                continue
            if _allowed(link, "in", row["kind"], row["action"], row["mode"], targets):
                message = _read(store, db, row)
                if message is None:
                    continue
                result.append(dict(peer=link["id"], **message))
                if len(result) == limit:
                    break
    return result


def cancellation(store, peer, request_id):
    """Look across transport batches before a particular job may start."""
    with store.tx(False) as db:
        link = _link(db, peer)
        if not _installed(db):
            return None
        for row in _waiting(db, "in", peer):
            if row["kind"] != "cancel" or not _allowed(link, "in", "cancel", row["action"], row["mode"], ()):
                continue
            message = _read(store, db, row)
            if message and message["payload"].get("request_id") == request_id:
                return dict(peer=peer, **message)
    return None


def handled(store, peer, message_id):
    """Drop the received body, retaining the replay fingerprint until expiry."""
    with store.tx() as db:
        _link(db, peer)
        identifier(message_id, "dm_")
        if not _installed(db):
            return False
        return bool(db.execute("UPDATE direct_queue SET body=NULL WHERE body IS NOT NULL AND " + _KEY,
                               (peer, "in", message_id)).rowcount)


def _acknowledge(db, peer, ack):
    exact(ack, "message_id fingerprint")
    key = (peer, "out", identifier(ack["message_id"], "dm_"))
    row = db.execute("SELECT fingerprint,sent,body IS NOT NULL FROM direct_queue WHERE " + _KEY, key).fetchone()
    if not row:  # A delayed ACK for an expired, already collected envelope.
        return False
    require(row[0] == ack["fingerprint"] and row[1], "直发确认与已发送内容不符")
    if row[2]:
        db.execute("UPDATE direct_queue SET body=NULL WHERE " + _KEY, key)
    return bool(row[2])


class Session:
    """One optional lane per *authenticated* stream. v1 commits independently."""

    def __init__(self, store, peer, *, initiator, direct):
        self.store = store
        self.peer = peer
        self.sid = secrets.token_hex(16)
        # A marked responder sends only the declaration in its first reply.
        # Neither side can send data until it has received a v2 declaration.
        self.phase = "probe" if initiator else ("hello" if direct else "v1")
        self.ack = None
        self.last_ack = None
        try:
            with store.tx() as db:
                _link(db, peer)
                if self.phase == "v1" and not _installed(db):
                    return
                _install(db)
                db.execute("INSERT OR REPLACE INTO direct_routes VALUES(?,?,0,'[]',0,?)", (peer, self.sid, LEGACY))
                _collect(db, time.time())
        except _ERRORS:
            self.phase = "v1"

    def _disable(self, reason):
        self.phase = "v1"
        with contextlib.suppress(*_ERRORS), self.store.tx() as db:
            db.execute("UPDATE direct_routes SET supported=0,targets='[]',reason=? WHERE peer=? AND session=?",
                       (reason, self.peer, self.sid))

    def close(self):
        with contextlib.suppress(*_ERRORS), self.store.tx() as db:
            if _installed(db):
                db.execute("UPDATE direct_routes SET session='',targets='[]',seen=0 WHERE peer=? AND session=?",
                           (self.peer, self.sid))

    def incoming(self, packet):
        packet = packet.copy()
        frame = packet.pop("direct", None)
        advanced = self.store.incoming(self.peer, packet)
        if self.phase == "v1":
            return advanced
        try:
            if self.phase == "hello":
                # The opt-in environment marker is not evidence about a device.
                # Send a declaration only after authenticating its first v1 packet.
                require(frame is None)
                self.phase = "offer"
            elif frame is None:
                self._disable(LEGACY)
            else:
                advanced |= self._accept(frame)
        except _ERRORS:
            self._disable(INVALID)
        return advanced

    def _accept(self, frame):
        exact(frame, "version origin target uid targets message ack")
        require(type(frame["version"]) is int and frame["version"] == 2
                and frame["origin"] == self.peer and frame["target"] == self.store.id
                and frame["uid"] == self.store.node["uid"])
        require(self.phase in ("probe", "confirm", "ready"))
        opening = self.phase == "probe"
        message = frame["message"]
        require(not opening or message is None)
        require(self.phase == "ready" or frame["ack"] is None)
        # Expiry in flight is a normal race. Discard without an ACK and
        # continue to replicate both the v1 queue and other v2 traffic.
        checked = _check(self.store, self.peer, "in", message, remote=True) if message is not None else None
        advanced = opening  # Even a one-shot sync needs the second, confirming round.
        receipt = None
        with self.store.tx() as db:
            link = _link(db, self.peer)
            targets = _pack(_targets(frame["targets"], _grants(link, "outbound")))
            route = db.execute("SELECT * FROM direct_routes WHERE peer=? AND session=?", (self.peer, self.sid)).fetchone()
            require(route is not None)
            if not route["supported"] or route["targets"] != targets or not 0 <= time.time() - route["seen"] < 3:
                db.execute("UPDATE direct_routes SET supported=1,targets=?,seen=?,reason='' WHERE peer=?",
                           (targets, time.time(), self.peer))
            if frame["ack"] is not None:
                advanced |= _acknowledge(db, self.peer, frame["ack"])
            if checked is not None:
                fp, inserted = _put(db, link, "in", message, _local(db, link), checked)
                if fp:
                    receipt = dict(message_id=message["message_id"], fingerprint=fp)
                    # A repeated packet may follow a lost reply. ACK it again,
                    # but do not spin a one-shot sync on repeated duplicates.
                    advanced |= inserted or self.last_ack != receipt
        self.phase = "ready"
        self.ack = receipt
        return advanced

    def outgoing(self):
        packet = self.store.outgoing(self.peer)
        if self.phase in ("offer", "ready"):
            try:
                self._attach(packet)
            except _ERRORS:
                packet.pop("direct", None)
                self._disable(INVALID)
        return packet

    def _attach(self, packet):
        with self.store.tx() as db:
            link = _link(db, self.peer)
            require(db.execute("SELECT 1 FROM direct_routes WHERE peer=? AND session=?", (self.peer, self.sid)).fetchone())
            frame = dict(version=2, origin=self.store.id, target=self.peer, uid=self.store.node["uid"],
                         targets=_local(db, link), ack=self.ack, message=None)
            packet["direct"] = frame
            if self.phase == "ready":
                status = _remote(db, link)
                require(status["supported"])
                waiting = _waiting(db, "out", self.peer) if status["online"] else ()
                for row in waiting:
                    if not _allowed(link, "out", row["kind"], row["action"], row["mode"], status["targets"]):
                        continue
                    frame["message"] = _read(self.store, db, row)
                    if frame["message"] is None:
                        continue
                    # v1 always wins a frame-size conflict. The allowance
                    # covers kind, tag and the largest sequence envelope.
                    if packet["seq"] and len(_dumps_strict(packet, MAX_JSON_DEPTH)) > MAX_FRAME_BYTES - 128:
                        frame["message"] = None
                    elif not row["sent"] or frame["message"]["message_id"] != row["message_id"]:
                        db.execute("UPDATE direct_queue SET sent=1 WHERE rowid=?", (row["rowid"],))
                    break
            if packet["seq"] and frame["message"] is None:
                require(len(_dumps_strict(packet, MAX_JSON_DEPTH)) <= MAX_FRAME_BYTES - 128)
        if self.phase == "offer":
            self.phase = "confirm"
        if self.ack is not None:
            self.last_ack = self.ack
            self.ack = None
