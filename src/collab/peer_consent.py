"""Owner actions over an existing authenticated route. No approval verb on HTTP, CLI or MCP.

Both participants mirror the immutable request. The origin serializes competing decisions
and sends one final result. The mirror never grants rights based on its own vote alone.
"""

from __future__ import annotations

import json
import secrets
import time

from collab import deliveries
from collab.peer_model import (ACTORS, AGY, CLAUDE, CODEX, CURSOR, GROK, LINUX_PROJECT, MODEL, PROJECTS, TASK,
                               digest, exact, identifier, pack, receipt, require)
from collab.peer_store import _change, _enqueue, _job, _link, _one, _validate, online

LIFETIME = 30 * 60
ACTIVE = ("pending", "submitted")
KINDS = ("pair", "expand", "export")


def _fingerprint(spec):
    return "permit_" + digest(pack(spec).encode())[:32]


def _send(db, peer, rid, phase, **fields):
    _enqueue(db, peer, "permission", {"run_id": rid}, phase=phase, **fields)


def _load(db, rid, peer=None):
    row = _one(db, "SELECT * FROM permits WHERE id=?", (identifier(rid, "permit_"),))
    spec = json.loads(row["spec"])
    require(_fingerprint(spec) == rid and spec["origin"] == row["origin"] and spec["kind"] == row["kind"]
            and row["expires"] == spec["created"] + LIFETIME, "授权内容发生变化")
    require(peer is None or row["peer"] == peer, "申请不属于这台设备")
    return row, spec


def _check_export(store, db, spec):
    data = spec["data"]
    exact(data, "ref delivery sender")
    job = _job(db, data["ref"])
    plan = json.loads(job["plan"])
    require(job["origin"] == spec["origin"] and plan["target"] == spec["target"]
            and plan.get("sender") and plan["sender"] == data["sender"], "仅原发单 Agent 可以申请导出")
    require(job["state"] == "done" and job["acked"] and job["review"]
            and json.loads(job["review"])["verdict"] == "accept", "先查收并验收通过本轮交付")
    last = _one(db, "SELECT run_id FROM jobs WHERE origin=? AND call_id=? ORDER BY rowid DESC LIMIT 1",
                (job["origin"], job["call_id"]))
    require(last[0] == job["run_id"], "该交付已有更新轮次")
    result = json.loads(job["result"])
    require(receipt(result) == data["delivery"], "交付编号或摘要已变化")
    return result["manifest"], _validate(store.node, job, result)


def _validate_spec(store, db, link, spec, *, check_runtime=False):
    exact(spec, "kind origin target uid nonce created data")
    identifier(spec["nonce"], "nonce_")
    require(spec["kind"] in KINDS and spec["uid"] == store.node["uid"]
            and {identifier(spec["origin"]), identifier(spec["target"])} == {store.id, link["id"]},
            "申请设备或项目不符")
    require(type(spec["created"]) is int and 0 < spec["created"] <= time.time() + 120, "授权时间无效")
    if spec["kind"] == "export":
        _check_export(store, db, spec)
        return
    data = spec["data"]
    exact(data, "send receive")
    for actions in (data["send"], data["receive"]):
        require(isinstance(actions, list) and all(isinstance(a, str) and a in ACTORS for a in actions)
                and len(actions) == len(set(actions)), "权限项无效")
    require(data["send"] or data["receive"], "没有申请新的能力")
    paired = bool(json.loads(link["inbound"]) or json.loads(link["outbound"]))
    require(paired == (spec["kind"] == "expand"), "设备的配对状态不符")
    inbound = data["receive" if spec["origin"] == store.id else "send"]
    require(not set(inbound).intersection((CURSOR, TASK, LINUX_PROJECT)) or store.node["cursor"],
            "接单设备未配置 Cursor")
    # Test readiness while proposing a grant and again in the worker. A missing binary
    # after a vote must not interrupt replication of that decision.
    if not check_runtime:
        return
    for action in set(inbound).intersection(PROJECTS):
        from collab import peer_worker
        require(peer_worker.supports(store, action), "接单设备未启用对应 Agent 或不支持隔离测试")


def _insert(db, peer, spec, ready):
    rid = _fingerprint(spec)
    db.execute("INSERT INTO permits(id,peer,origin,kind,spec,state,expires,ready) VALUES(?,?,?,?,?,'pending',?,?)",
               (rid, peer, spec["origin"], spec["kind"], pack(spec), spec["created"] + LIFETIME, int(ready)))
    if spec["kind"] == "export":
        _change(db, spec["data"]["ref"], "export_requested")
    return rid


def _status(row):
    result = {k: row[k] for k in ("id", "peer", "kind", "origin", "expires", "state", "decided_by",
                                       "shown_at", "closed_at", "close_reason")}
    if result["state"] in ACTIVE and result["expires"] <= time.time():
        result["state"] = "expired"
    result["exported"] = bool(row["exported"])
    return result


def request(store, peer, kind, data):
    store.active()
    with store.tx() as db:
        link = _link(db, peer)
        if kind == "expand":
            data = {"send": [a for a in data["send"] if a not in json.loads(link["outbound"])],
                    "receive": [a for a in data["receive"] if a not in json.loads(link["inbound"])]}
        spec = dict(kind=kind, origin=store.id, target=peer, uid=store.node["uid"],
                    nonce="nonce_" + secrets.token_hex(16), created=int(time.time()), data=data)
        _validate_spec(store, db, link, spec, check_runtime=True)
        old = db.execute("SELECT * FROM permits WHERE peer=? AND kind=? AND origin=? "
                         "AND (state IN ('pending','submitted') AND expires>? OR (kind='export' AND state='approved'))",
                         (peer, kind, store.id, time.time())).fetchall()
        for row in old:
            _, before = _load(db, row["id"], peer)
            if before["data"] == data:
                return _status(row)
            require(kind == "export" or row["state"] not in ACTIVE, "此设备还有一张待处理的授权申请")
        rid = _insert(db, peer, spec, False)
        _send(db, peer, rid, "request", spec=spec)
        return _status(_load(db, rid)[0])


def _apply(store, db, row, spec, outcome, actor):
    if row["state"] not in ACTIVE:
        return
    link = _link(db, row["peer"])
    if outcome == "approved":
        _validate_spec(store, db, link, spec)
        if spec["kind"] != "export":
            data = spec["data"]
            out, inc = data["send"], data["receive"]
            if store.id != spec["origin"]:
                out, inc = inc, out
            out = list(dict.fromkeys(json.loads(link["outbound"]) + out))
            inc = list(dict.fromkeys(json.loads(link["inbound"]) + inc))
            db.execute("UPDATE links SET outbound=?,inbound=? WHERE id=?", (pack(out), pack(inc), row["peer"]))
    if row["kind"] == "export":
        _change(db, spec["data"]["ref"], "export_" + outcome)
    db.execute("UPDATE permits SET state=?,decided_by=?,decided_at=? WHERE id=?",
               (outcome, actor, time.time(), row["id"]))


def _finalize(store, db, row, spec, outcome, actor):
    require(store.id == row["origin"])
    if row["state"] not in ACTIVE:
        return
    if row["expires"] <= time.time():
        outcome = "expired"
    if outcome == "approved":
        try:
            _validate_spec(store, db, _link(db, row["peer"]), spec)
        except ValueError:
            outcome = "invalid"
    _apply(store, db, row, spec, outcome, actor)
    _send(db, row["peer"], row["id"], "final", outcome=outcome, actor=actor, at=int(time.time()))


def receive(store, db, link, event):
    """Only called after authenticated stream, link, project and sequence checks."""
    peer = link["id"]
    exact(event.get("ref"), "run_id")
    rid = identifier(event["ref"]["run_id"], "permit_")
    phase = event.get("phase")
    keys = "kind ref phase "
    if phase == "request":
        exact(event, keys + "spec")
        spec = event["spec"]
        require(_fingerprint(spec) == rid and spec.get("origin") == peer, "授权申请编号无效")
        require(not db.execute("SELECT 1 FROM permits WHERE id=?", (rid,)).fetchone(), "重复的授权申请")
        try:
            _validate_spec(store, db, link, spec, check_runtime=True)
            require(spec["created"] + LIFETIME > time.time())
            require(_one(db, "SELECT count(*) FROM permits WHERE peer=? AND state IN ('pending','submitted') "
                         "AND expires>?", (peer, time.time()))[0] < 12)
        except (KeyError, ValueError, TypeError):
            _send(db, peer, rid, "unavailable")
            return
        _insert(db, peer, spec, True)
        _send(db, peer, rid, "ready")
        return
    row, spec = _load(db, rid, peer)
    if phase in ("ready", "unavailable"):
        exact(event, keys)
        require(row["origin"] == store.id)
        if phase == "ready":
            db.execute("UPDATE permits SET ready=1 WHERE id=? AND state='pending'", (rid,))
        else:
            _apply(store, db, row, spec, "invalid", peer)
    elif phase == "vote":
        exact(event, keys + "outcome")
        require(row["origin"] == store.id and row["ready"] and event["outcome"] in ("approved", "denied"))
        _finalize(store, db, row, spec, event["outcome"], peer)
    else:
        require(phase == "final" and row["origin"] == peer)
        exact(event, keys + "outcome actor at")
        require(event["actor"] in (store.id, peer) and event["outcome"] in ("approved", "denied", "expired", "invalid"))
        require(type(event["at"]) is int and (event["outcome"] != "approved"
                or spec["created"] <= event["at"] <= row["expires"]), "确认时间无效")
        if event["actor"] == store.id and event["outcome"] == "approved":
            require(row["state"] == "submitted" and row["decided_by"] == store.id, "未收到本机授权")
        _apply(store, db, row, spec, event["outcome"], event["actor"])


def _vote(store, rid, outcome):
    """Called by the native prompt supervisor, never by a wire or client endpoint."""
    require(outcome in ("approved", "denied"))
    store.active()
    with store.tx() as db:
        row, spec = _load(db, rid)
        require(_status(row)["state"] == "pending" and row["ready"], "申请已失效或处理完毕")
        link = _link(db, row["peer"])
        require(online(link), "请等待设备重新连接")
        if outcome == "approved":
            _validate_spec(store, db, link, spec)
        if store.id == row["origin"]:
            _finalize(store, db, row, spec, outcome, store.id)
        else:
            db.execute("UPDATE permits SET state='submitted',decided_by=?,decided_at=? WHERE id=?",
                       (store.id, time.time(), rid))
            _send(db, row["peer"], rid, "vote", outcome=outcome)


def statuses(store, *, pending_only=False):
    now = time.time()
    where = "WHERE state IN ('pending','submitted') AND expires>?" if pending_only else ""
    with store.tx(False) as db:
        return [_status(row) for row in db.execute(
            "SELECT * FROM permits " + where + " ORDER BY rowid DESC LIMIT 40", (now,) if where else ())]


def pending(store, rid=None):
    store.active()
    with store.tx(False) as db:
        now = time.time()
        rows = db.execute("SELECT id FROM permits WHERE state='pending' AND ready=1 AND expires>? "
                          "AND snooze<=? AND (? IS NULL OR id=?) ORDER BY rowid", (now, now, rid, rid))
        for item in rows:
            row, spec = _load(db, item["id"])
            link = _link(db, row["peer"])
            if not online(link):
                continue
            _validate_spec(store, db, link, spec)
            local = store.id == row["origin"]
            src, dest = (store.node, link) if local else (link, store.node)
            lines = [f"项目  {store.node['project']}    申请  {row['id'][7:15]}",
                     f"发起  {src['label']}  ·  {src['id'][-10:]}",
                     f"对端  {dest['label']}  ·  {dest['id'][-10:]}"]
            data = spec["data"]
            if row["kind"] == "export":
                title = "允许导出这份交付？"
                manifest, _ = _check_export(store, db, spec)
                job = _job(db, data["ref"])
                lines += [f"{data['sender']}  ·  {json.loads(job['plan'])['subject']}",
                          "文件  " + "、".join(f["name"] for f in manifest["files"]),
                          "摘要  " + data["delivery"]["manifest_digest"][:24],
                          "仅写入发单设备本轮交付目录。由发单 Agent 判断是否替换项目文件。"]
            else:
                title = "允许添加协作设备？" if row["kind"] == "pair" else "允许扩大设备权限？"
                labels = {"file.inspect":"文件检查", "cursor.ask":"Cursor 样题", "cursor.task":"Cursor 自定义任务",
                          "video.render":"视频合成", "video.verify":"跨机复验"}
                labels.update({CODEX: "Codex", AGY: "agy", GROK: "Cursor Grok", CLAUDE: "Cursor Claude",
                               LINUX_PROJECT: "Linux Cursor"})
                for key, direction in (("send", f"{src['label']} → {dest['label']}"),
                                       ("receive", f"{dest['label']} → {src['label']}")):
                    if data[key]:
                        lines.append(direction + "  " + "、".join(labels[a] for a in data[key]))
                requested = set(data["send"] + data["receive"])
                if requested.intersection(PROJECTS):
                    lines.extend(["多文件任务可在独立副本增删改文件，在离线环境隔离运行 Python unittest 和 Node 测试。",
                                  "测试文件只读，模型会收到随单内容。导出交付仍须另行授权。"])
                lines.append("此后这些能力可自动执行。" + ("会消耗模型额度。" if requested.intersection(MODEL) else ""))
            lines.append("任一端确认一次即生效。请核对设备和范围。")
            return dict(id=row["id"], title=title, body="\n".join(lines), expires=row["expires"])


def snooze(store, rid):
    with store.tx() as db:
        db.execute("UPDATE permits SET snooze=? WHERE id=? AND state='pending'", (time.time()+300, rid))


def export(store, rid, *, read_only=False):
    """Idempotent publish, only into the private, generated delivery directory on the origin."""
    store.active()
    with store.tx(not read_only) as db:
        row, spec = _load(db, rid)
        require(row["kind"] == "export" and row["origin"] == store.id and row["state"] == "approved",
                "尚未获准导出本轮交付")
        _link(db, row["peer"])
        manifest, files = _check_export(store, db, spec)
        parts = tuple(manifest[k] for k in ("project_id", "call_id", "run_id"))
        if not row["exported"]:
            require(not read_only, "等待发单端导出")
            try:
                deliveries.publish(store.path, *parts, manifest["plan_id"], files, verified_manifest=manifest)
            except ValueError:
                # A crash after atomic rename but before commit is safe only if every byte still matches.
                deliveries.read_files(store.path, *parts, manifest)
            db.execute("UPDATE permits SET exported=1 WHERE id=?", (rid,))
            _change(db, spec["data"]["ref"], "exported")
        require(deliveries.read_files(store.path, *parts, manifest) == files, "导出文件与交付不符")
        return str(store.path.joinpath(*deliveries._delivery_rel_parts(*parts)))


def publish_approved(store):
    with store.tx(False) as db:
        pending_ids = [row[0] for row in db.execute(
            "SELECT id FROM permits WHERE origin=? AND kind='export' AND state='approved' AND exported=0 LIMIT 8",
            (store.id,))]
    for rid in pending_ids:
        try:
            export(store, rid)
        except (OSError, ValueError):
            # Leave it pending for recovery. The initiator can get the precise validation error on read.
            continue
