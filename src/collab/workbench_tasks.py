"""Read-only task projection for the local owner's workbench.

Never open an Agent mailbox transaction or instantiate Store here. Both can
initialize or migrate state. The caller is responsible for local UI access.
"""
from __future__ import annotations

import contextlib
import graphlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from collab import (availability, decisions, deliveries, peer_guard, peer_model,
                    peer_store, plans, projects, registry, runners, schema)

_MAX_RECORDS = 16384
_MAX_BYTES = 2 * 1024 * 1024
_MAX_GROUP_BYTES = 256 * 1024
_INVALID = (ValueError, KeyError, TypeError, RecursionError, OverflowError)
_READ_ERRORS = (OSError, *_INVALID)
_VERDICT = {"accept": "通过", "reject": "拒绝", "revise": "需修改"}
_EXEC = {"pending": "待派", "prepared": "待派", "open": "待派", "sending": "待接单",
         "waiting": "待接单", "queued": "排队中", "starting": "启动中", "running": "运行中",
         "cancelling": "中止请求", "cancelled": "已中止", "done": "已结束", "error": "错误",
         "failed": "错误", "timeout": "超时", "revoked": "已撤权", "expired": "已过期", "blocked": "已阻断"}
_PRIVATE = re.compile(r"""(?i)(?:[a-z]:[\\/]|(?:^|[\s~'"=:：，、(（<])/(?!\s)|\\\\|"""
                      r"\$(?:HOME|USERPROFILE)\b|(?:/|\\)(?:Users|home|private|Volumes|var|tmp|root)[/\\])")
_RESOURCE = re.compile(r"(?i)out of memory|no space left|disk full|资源不足|额度不足|配额不足|队列已满|显存不足")


def _text(value, limit=200):
    """Suppress a sensitive field as a unit, including an encoded path or multiline key."""
    if not isinstance(value, str) or not value:
        return ""
    sample = value[:limit + 1024]
    if "\x00" in sample:
        return ""
    sample = peer_guard._INVISIBLE.sub("", sample).encode("utf-8", "replace").decode()
    try:
        peer_guard.inspect(sample)
    except peer_guard.SensitiveContent:
        return "〔敏感内容已隐藏〕"
    clean = runners._redact_text(sample)
    safe = []
    for line in clean.splitlines():
        decoded = peer_guard._ESCAPE.sub(lambda m: chr(int(m[1], 16)), unquote(line))
        safe.append("〔路径已隐藏〕" if _PRIVATE.search(decoded) else line)
    clean = "\n".join(safe).strip()
    return clean[:limit - 1] + "…" if len(clean) > limit or len(value) > len(sample) else clean


def _epoch(value):
    if type(value) in (float, int) and 0 < value < 253402300800:
        return float(value)
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return _epoch(dt.timestamp())
    except (ValueError, OSError, OverflowError):
        return None


def _read_at(directory, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid()
                or st.st_size > limit):
            raise ValueError("文件不可读取")
        raw = stream.read(st.st_size + 1)
    if len(raw) != st.st_size:
        raise ValueError("文件正在变化")
    return raw


def _public(path):
    private = Path(os.environ.get("COLLAB_PRIVATE_DIR") or "~/.local/share/collab").expanduser().resolve()
    if path.is_relative_to(private):
        raise ValueError("不能读取私有目录")


def _read(root, parts, limit=_MAX_BYTES):
    _public(root.joinpath(*parts))
    with runners._walk_dir_fd(root, parts[:-1]) as directory:
        return _read_at(directory, parts[-1], limit)


def _json(raw):
    return json.loads(raw, object_pairs_hook=deliveries._unique_fields)


def _scope(root):
    try:
        rows = _json(_read(root, (projects.FILENAME,)))["projects"]
    except FileNotFoundError:
        rows = []
    if not isinstance(rows, list):
        raise ValueError("项目表格式无效")
    known = {}
    for row in rows:
        pid = projects._validate_project_id(row["id"])
        peer_guard.inspect(pid)
        if pid in known:
            raise ValueError("项目编号重复")
        known[pid] = not row.get("archived")
    return known


def _fields(source, names):
    return {key: source[key] for key in names.split() if key in source}


def _header(message, selected):
    kind = message["kind"]
    item = _fields(message, "id project kind from to visibility created_at")
    if kind != "call":
        item[kind] = _fields(message[kind], "target_id run_id delivery_id manifest_digest "
                                            "status verdict stance confirmed_at evidence")
        if "accepted_run_ids" in message:
            item["accepted_run_ids"] = message["accepted_run_ids"]
        if selected and selected[0] == "local":
            for field in ("comment", "summary"):
                value = message[kind].get(field)
                if isinstance(value, str):
                    item[kind][field] = value[:2048]
        return item
    item.update(_fields(message, "subject status started_at finished_at exit_code starting_expires_at "
                                 "active_run_id followup_acked_at cancel_reason"))
    if isinstance(message.get("stderr_tail"), str):
        item["stderr_tail"] = message["stderr_tail"][-4096:]
    requested = selected and selected[:2] == ("local", item["id"])
    item["call"] = _fields(message["call"], "cli plan")
    if requested:
        item["body"] = message.get("body")
        item["call"].update(_fields(message["call"], "input_path output_path"))
    if "runs" in message:
        raw = message["runs"]
        if not isinstance(raw, list) or len(raw) != len(schema.get_call_runs(message)):
            raise ValueError("运行列表无效")
        item["runs"] = []
        for run in raw:
            record = _fields(run, "run_id managed status created_at started_at finished_at exit_code "
                                 "acked_at plan delivery report_delivery_state artifact_available snapshot_id "
                                 "snapshot_path runner_log_path snapshot_truncated")
            if isinstance(run.get("summary"), str):
                record["summary"] = run["summary"][:512]
            item["runs"].append(record)
    return item


def _mail(root, scope, issues, selected):
    """Read both envelope generations without retaining private or unused envelope fields."""
    records = {}
    ambiguous = set()
    try:
        agents = _json(_read(root, ("agents.json",)))
        names = [peer_model._sender(a["id"]) for a in agents]
        for name in names:
            peer_guard.inspect(name)
        if len(names) != len(set(names)):
            raise ValueError("重复的执行者")
    except FileNotFoundError:
        return []
    except _READ_ERRORS:
        issues.add("执行者注册表不可读，已跳过本机工单")
        return []
    registered = set(names)
    budget = 128 * 1024 * 1024
    count = 0
    for name in sorted(names):
        try:
            _public(root / "inbox" / name)
            with runners._walk_dir_fd(root, ("inbox", name)) as folder:
                for filename in sorted(os.listdir(folder)):
                    if not registry.inbox_filename(filename):
                        continue
                    count += 1
                    if count > _MAX_RECORDS or budget <= 0:
                        issues.add("本机收件箱超过读取上限，列表可能不完整")
                        return list(records.values())
                    try:
                        raw = _read_at(folder, filename, min(_MAX_BYTES, budget))
                        budget -= len(raw)
                        msg = _json(raw)
                        if not isinstance(msg, dict):
                            raise ValueError("信封无效")
                        pid = projects._validate_project_id(msg.get("project", projects.DEFAULT_ID))
                        if pid not in scope:
                            continue
                        mid = deliveries._validate_call_id(msg["id"])
                        peer_guard.inspect(mid)
                        kind = msg["kind"]
                        if (msg.get("v", 1) not in (1, "1", 2) or msg["to"] != name
                                or msg["from"] not in registered or kind not in schema.KINDS
                                or not isinstance(msg[kind], dict) or mid != Path(filename).stem
                                or (msg.get("v") == 2) != filename.endswith(".collab2")):
                            raise ValueError("留言归属无效")
                        if kind != "call":
                            deliveries._validate_call_id(msg[kind]["target_id"])
                        key = pid, mid
                        if key in records or key in ambiguous:
                            records.pop(key, None)
                            ambiguous.add(key)
                            issues.add("本机留言编号重复，已忽略冲突记录")
                            continue
                        msg["project"] = pid
                        records[key] = _header(msg, selected)
                    except _READ_ERRORS:
                        issues.add("有本机留言损坏或不可安全读取，已跳过")
        except FileNotFoundError:
            pass
        except _READ_ERRORS:
            issues.add("有本机收件箱不可安全读取，已跳过")
    return list(records.values())


def _item(label, value):
    return {"label": label, "value": value}


def _status(state, delivery, verdict, *, approval="", note="", offline=False, invalid=False):
    """Project independent axes first. A finished or acknowledged job alone never passes."""
    execution = _EXEC.get(state, "未知")
    review = _VERDICT.get(verdict, "未验证")
    if invalid:
        stage, risk, reason = "verify", "unknown", "交付或验收记录不一致，请核对本轮"
        review = "未验证"
    elif state in ("error", "failed", "timeout"):
        resource = availability.detect_quota_error(note) or _RESOURCE.search(note)
        reason = "额度或资源不足" if resource else ("执行超时" if state == "timeout" else "执行失败")
        stage, risk = "develop", "resource" if resource else "error"
        if note:
            text = _text(note, 120)
            reason = text if text.startswith(reason) else reason + " · " + text
    elif state in ("expired", "blocked"):
        stage, risk = "develop", "blocked"
        reason = _text(note, 120) or ("超过接单时限，未启动" if state == "expired" else "执行条件不符，本轮已阻断")
    elif state in ("revoked", "cancelled"):
        stage, risk = "develop", "blocked"
        reason = _text(note, 120) or ("设备授权已撤销" if state == "revoked" else "本轮已中止")
    elif state == "cancelling":
        stage, risk = "develop", "unknown" if offline else "waiting"
        reason = "设备离线，尚未确认停止" if offline else "等待执行端确认停止"
    elif execution == "未知":
        stage, risk = "develop", "unknown"
        reason = "设备离线，运行状态待核对" if offline else (_text(note, 120) or "运行状态待核对")
    elif state == "done":
        if verdict in ("revise", "reject"):
            stage, risk, reason = "develop", "blocked", "验收要求修改" if verdict == "revise" else "验收已拒绝"
        elif verdict == "accept":
            stage, risk, reason = "done", "ok", ""
        else:
            stage, risk = "verify", "waiting"
            reason = {"已查收": "等待验收", "待查收": "等待查收", "传输中": "等待交付同步"}.get(delivery, "等待核对交付")
            if offline:
                reason += "，另一端离线"
    elif offline:
        stage, risk, reason = "develop", "blocked", "另一端离线，等待同步"
    elif approval:
        stage, risk, reason = "approve", "waiting", approval
        review = "待审批"
    elif state in ("starting", "running"):
        stage, risk, reason = "develop", "active", ""
    elif state in ("sending", "queued"):
        stage, risk, reason = "develop", "waiting", "等待接单" if state == "sending" else "等待执行"
    else:
        stage, risk, reason = "plan", "idle", ""
    return dict(execution=execution, delivery=delivery, review=review, stage=stage, risk=risk, reason=reason)


def _timing(created, started, finished, *events):
    start, end = _epoch(started), _epoch(finished)
    elapsed = None
    if start is not None and end is not None and end >= start:
        elapsed = round(end - start, 3)
    stamp = _epoch(created) or 0
    updated = max(filter(None, (stamp, start, end, *map(_epoch, events))), default=None)
    return dict(created=stamp, started=start, finished=end, duration=elapsed, updated=updated)


def _task(base, rounds, selected):
    current = rounds[-1]
    if selected and selected[:2] == (base["origin"], base["call_id"]) and selected[2] is not None:
        current = next((r for r in rounds if r["run_id"] == selected[2]), None)
        if current is None:
            raise LookupError("未找到指定轮次")
    runs = [{k: v for k, v in r.items() if not k.startswith("_")}
            for r in rounds if r["run_id"] is not None]
    return dict(base, **current, runs=runs, run_count=len(runs), group_id=None, parent=None, dependencies=[])


def _feedback(kind, sender, text, created):
    return dict(kind=kind, sender=sender, text=_text(text, 800), created=_epoch(created))


def _feedback_index(call, links):
    """Join reports, decisions and replies through their explicit references only."""
    reports = defaultdict(list)
    reviews = defaultdict(list)
    replies = defaultdict(list)
    runs = schema.get_call_runs(call)
    by_id = {r["run_id"]: r for r in runs}
    scene = "plan" in call["call"]
    messages = links[call["id"]]
    resolved = decisions.by_run([call, *messages]) if scene else {}
    for msg in messages:
        kind = msg["kind"]
        if kind == "report" and (msg["from"], msg["to"]) == (call["to"], call["from"]):
            report = msg["report"]
            rid = report.get("run_id")
            if ((not runs and rid is None and report.get("status") == call.get("status"))
                    or (isinstance(rid, str) and rid in by_id and report.get("status") == by_id[rid].get("status"))):
                reports[rid].append(msg)
        if kind != "review" or (msg["from"], msg["to"]) != (call["from"], call["to"]):
            continue
        review = msg["review"]
        if review.get("verdict") not in schema.VERDICTS or _epoch(msg.get("created_at")) is None:
            continue
        if scene:
            rid = review.get("run_id")
            if not isinstance(rid, str) or resolved.get((call["id"], rid)) is not msg:
                continue
            ids = [rid]
        elif any(review.get(k) is not None for k in decisions.REFERENCE_FIELDS):
            continue
        elif not runs:
            ids = [None] if not msg.get("accepted_run_ids") else []
        else:
            ids = msg.get("accepted_run_ids")
            if not isinstance(ids, list) or not ids or review["verdict"] != "accept":
                ids = []  # An old call-wide note cannot decide a specific run.
            else:
                ids = {rid for rid in ids if isinstance(rid, str) and rid in by_id
                       and by_id[rid].get("managed") is True}
        for rid in ids:
            finish = _epoch((by_id[rid] if rid else call).get("finished_at"))
            if finish is not None and _epoch(msg.get("created_at")) < finish:
                continue
            reviews[rid].append(msg)
            for reply in links[msg["id"]]:
                if (reply["kind"] == "reply" and reply["from"] == msg["to"] and reply["to"] == msg["from"]
                        and reply["reply"].get("stance") in schema.STANCES):
                    replies[rid].append(reply)
    return reports, reviews, replies


def _scene_manifest(call, run):
    plan = run.get("plan") or call["call"]["plan"]
    if (not isinstance(plan, dict) or plan.get("plan_id") != plans.digest(plan)
            or plan.get("call_id") != call["id"] or plan.get("project_id") != call["project"]):
        raise ValueError("计划不属于本轮")
    manifest = deliveries._validate_manifest(run["delivery"], project_id=call["project"],
                                              call_id=call["id"], run_id=run["run_id"])
    if manifest["plan_id"] != plan["plan_id"] or not manifest["files"]:
        raise ValueError("交付与计划不一致")
    return manifest


def _scene_accepted(call, run, decision, calls):
    """Check the persisted owner proof, including the exact video verification reference."""
    proof = decision["review"].get("evidence")
    if (not isinstance(proof, dict) or proof.get("checked") is not True
            or decision.get("accepted_run_ids") != [run["run_id"]] or not _epoch(run.get("acked_at"))):
        return False
    if (run.get("plan") or call["call"]["plan"]).get("action") != "video.render":
        return True
    check = proof.get("verification")
    if proof.get("played") is not True or not isinstance(check, dict):
        return False
    other = calls.get(check.get("call_id"))
    if (not other or not all(schema.can_read_message(other, call[k]) for k in ("from", "to"))
            or (schema.effective_visibility(call) == "project" and schema.effective_visibility(other) != "project")
            or sum(r["run_id"] == check.get("run_id") for r in schema.get_call_runs(other)) != 1):
        return False
    candidate = schema.get_run_record(other, check.get("run_id"))
    if not candidate or candidate.get("status") != "done" or candidate.get("managed") is not True:
        return False
    plan = candidate.get("plan") or other["call"].get("plan") or {}
    return (plan.get("action") == "video.verify" and plan.get("source") == plans.reference(run["delivery"])
            and plans.reference(_scene_manifest(other, candidate)) == check)


def _local_round(call, run, linked, calls, *, current, requested):
    rid = run.get("run_id")
    scene = "plan" in call["call"]
    state = run.get("status", "open" if rid is None else "unknown")
    exit_code = run.get("exit_code")
    if schema.is_timeout_error(state, exit_code):
        state = "timeout"
    approval = ""
    if scene and state in ("open", "pending"):
        approval = "场景计划等待批准"
    if current and state == "starting" and (_epoch(call.get("starting_expires_at")) or float("inf")) < time.time():
        state = "unknown"
    reports, reviews, replies = (items[rid] for items in linked)
    outcome = reviews[0] if reviews else None
    verdict = outcome["review"]["verdict"] if outcome else None
    evidence = []
    invalid = state == "done" and exit_code not in (None, 0)
    if current and rid and call.get("active_run_id") == rid and call.get("status") != run.get("status"):
        state, invalid = "unknown", True
    acknowledged = _epoch(run.get("acked_at"))
    if acknowledged and acknowledged < (_epoch(run.get("finished_at")) or 0):
        acknowledged, invalid = None, True
    available = False
    plan = run.get("plan") or call["call"].get("plan") or {}
    action = _text(plan.get("action"), 64)
    manifest = None
    if scene:
        if state == "done" or run.get("delivery"):
            try:
                manifest = _scene_manifest(call, run)
                evidence.append(_item("交付清单", manifest["delivery_id"]))
            except _INVALID:
                invalid = True
        available = state == "done" and manifest is not None
        if outcome:
            try:
                if not _epoch(outcome["review"].get("confirmed_at")):
                    invalid = True
                if verdict == "accept" and not _scene_accepted(call, run, outcome, calls):
                    invalid = True
            except _INVALID:
                invalid = True
    elif state in ("done", "timeout", "error"):
        if current and not acknowledged and len(schema.get_call_runs(call)) <= 1:
            acknowledged = _epoch(call.get("followup_acked_at"))
        available = bool(run.get("managed") or run.get("artifact_available") or reports or acknowledged)
        if verdict == "accept" and state == "done":
            acknowledged = acknowledged or _epoch(outcome["created_at"])
            available = True
    if verdict and state != "done":
        verdict = None
    if invalid:
        verdict = None
    source = ""
    if verdict:
        source = ("发起方确认" if scene else "发起方评价") + " · " + outcome["from"]
        evidence.append(_item("验收记录", outcome["id"]))
        if scene and verdict == "accept" and action == "video.render":
            evidence.append(_item("复验交付", outcome["review"]["evidence"]["verification"]["delivery_id"]))
    snapshot_id = run.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not schema.SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        snapshot_id = None
    expected = (*runners._run_rel_dir(call["project"], call["id"], rid), "snapshot.txt") if rid else None
    if (expected and snapshot_id and run.get("artifact_available")
            and run.get("snapshot_path") == "/".join(expected)):
        evidence.append(_item("输出快照", snapshot_id))
    if reports:
        evidence.append(_item("执行回执", reports[-1]["id"]))
    delivery = ("已查收" if acknowledged else "待查收") if available else "未交付"
    if not scene and state == "done" and not available and run.get("report_delivery_state") == "pending":
        delivery = "传输中"
    timing = _timing(run.get("created_at") or run.get("started_at") or call.get("created_at"),
                     run.get("started_at"), run.get("finished_at"), acknowledged,
                     *(m.get("created_at") for seq in (reports, reviews, replies) for m in seq))
    tail = call.get("stderr_tail") if current and isinstance(call.get("stderr_tail"), str) else ""
    note = run.get("summary") if isinstance(run.get("summary"), str) else ""
    if state == "cancelled" and current and isinstance(call.get("cancel_reason"), str):
        note = call["cancel_reason"]
    tokens = None
    if call["call"].get("cli") == "codex" and tail:
        matches = re.findall(r"(?i)tokens\s+used\s*[\r\n:]+\s*([\d,]{1,20})", tail)
        if matches and matches[-1].replace(",", "").isdigit():
            tokens = int(matches[-1].replace(",", ""))
    status = _status(state, delivery, verdict, approval=approval, note=tail or note, invalid=invalid)
    feedback = []
    if requested:
        ordered = sorted(reports + reviews + replies, key=lambda m: (_epoch(m.get("created_at")) or 0, m["id"]))
        for m in ordered[-32:]:
            block = m[m["kind"]]
            feedback.append(_feedback(m["kind"], m["from"], block.get("comment") or block.get("summary"),
                                      m.get("created_at")))
    return dict(run_id=rid, review_source=source, snapshot_id=snapshot_id, action=action,
                delivery_id=manifest["delivery_id"] if manifest else None,
                evidence_count=len(evidence), _evidence=evidence, _feedback=feedback,
                usage_tokens=tokens, usage_source="Codex 运行日志" if tokens is not None else "",
                usage_updated=timing["finished"] if tokens is not None else None,
                **timing, **status)


def _local_tasks(root, scope, issues, selected):
    calls = defaultdict(dict)
    links = defaultdict(lambda: defaultdict(list))
    messages = _mail(root, scope, issues, selected)
    messages.sort(key=lambda m: (_epoch(m.get("created_at")) or 0, m["id"]))
    for msg in messages:
        if msg["kind"] == "call":
            calls[msg["project"]][msg["id"]] = msg
        else:
            links[msg["project"]][msg[msg["kind"]]["target_id"]].append(msg)
    for pid, project_calls in calls.items():
        for mid, call in project_calls.items():
            try:
                scene = "plan" in call["call"]
                base = dict(project=pid, origin="local", call_id=mid, device="local", device_status="本机",
                            agent=call["to"], sender=call["from"], subject=_text(call.get("subject")) or mid,
                            kind="scene" if scene else "local")
                runs = schema.get_call_runs(call)
                ids = {schema.validate_run_id(r["run_id"]) for r in runs}
                if len(ids) != len(call.get("runs", [])) or (runs and call.get("active_run_id") not in
                                                           (None, runs[-1]["run_id"])):
                    raise ValueError("运行编号缺失、重复或活动轮次不符")
                for rid in ids:
                    peer_guard.inspect(rid)
                linked = _feedback_index(call, links[pid])
                requested = selected and selected[:2] == ("local", mid)
                # A revised, unapproved scene plan is not a new run yet.
                if not runs:
                    runs = [call]
                elif scene and runs[-1].get("plan") and runs[-1]["plan"] != call["call"]["plan"]:
                    runs.append({"status": "open"})
                rounds = [_local_round(call, r, linked, project_calls, current=r is runs[-1],
                                       requested=requested and (selected[2] == r.get("run_id")
                                                                 if selected[2] else r is runs[-1]))
                          for r in runs]
                task = _task(base, rounds, selected)
                if requested:
                    task["_call"] = call
                yield task
            except (AttributeError, *_INVALID):
                issues.add("有本机工单的轮次记录无效，已跳过")


_PEER_ROWS = """
SELECT j.origin, j.call_id, j.run_id, j.peer, j.state, j.created, j.updated, j.acked,
       j.cancelling, j.result IS NOT NULL AS delivered,
       CASE WHEN length(CAST(j.plan AS BLOB)) <= 8192 THEN j.plan END AS plan,
       CASE WHEN length(CAST(j.review AS BLOB)) <= 8192 THEN j.review END AS review,
       substr(j.reason, 1, 160) AS reason, l.enabled, l.last_seen, l.error != '' AS error,
       min(CASE WHEN h.event='running' THEN h.stamp END) AS started_at,
       max(CASE WHEN h.event IN ('done','cancelled','failed') THEN h.stamp END) AS finished_at,
       max(CASE WHEN h.event='review' THEN h.stamp END) AS reviewed_at,
       max(CASE WHEN h.event='pickup' THEN h.stamp END) AS picked_up_at
FROM jobs j JOIN links l ON l.id=j.peer
LEFT JOIN history h ON h.origin=j.origin AND h.call_id=j.call_id AND h.run_id=j.run_id
GROUP BY j.rowid ORDER BY j.rowid DESC LIMIT ?
"""


def _peer_round(node, row, online, requested):
    plan = _json(row["plan"])
    origin = peer_model.identifier(row["origin"])
    other = peer_model.identifier(row["peer"])
    outgoing = origin == node["id"]
    target = other if outgoing else node["id"]
    action = plan["action"]
    sender = peer_model._sender(plan["sender"]) if "sender" in plan else None
    if sender:
        peer_guard.inspect(sender)
    peer_model.identifier(row["call_id"], "call_")
    peer_model.identifier(row["run_id"], "run_")
    if (other == node["id"] or origin not in (node["id"], other) or plan["target"] != target
            or peer_store.jobkey(row) != peer_store.jobkey(plan) or plan["project_uid"] != node["uid"]
            or plan["agent"] != peer_model.ACTORS[action] or plan["version"] not in (1, 2, 3)
            or (plan["version"] == 3) != bool(sender) or (action in peer_model.PROJECTS and not sender)):
        raise ValueError("跨设备执行归属不符")
    revoked = not row["enabled"]
    device_status = "已撤权" if revoked else "在线" if online else "待核对" if row["error"] else "离线"
    base = dict(project=node["project"], origin=origin, call_id=row["call_id"], device=target if outgoing else "local",
                device_status=device_status, peer=other, direction="out" if outgoing else "in",
                sender=sender or "设备所有者", agent=plan["agent"], kind="peer",
                subject="已撤权的工单" if revoked else _text(plan["subject"]))
    state = "revoked" if revoked else row["state"]
    note = "" if revoked else row["reason"]
    if not revoked and row["cancelling"]:
        state = "cancelling"
    elif state == "running" and not online and outgoing:
        state = "unknown"
    elif state == "failed" and re.search(r"(?i)超时|timed?\s*out", note):
        state = "timeout"
    timing = _timing(row["created"], row["started_at"], row["finished_at"], row["updated"])
    verdict, source = None, ""
    feedback, evidence = [], []
    delivery = "未交付"
    invalid = False
    if not revoked:
        done = state == "done"
        ack, pickup, reviewed = map(_epoch, (row["acked"], row["picked_up_at"], row["reviewed_at"]))
        acknowledged = bool(ack and pickup and timing["finished"] and timing["finished"] <= ack <= pickup)
        invalid = (done != bool(row["delivered"]) or (done and not timing["finished"])
                   or (bool(row["acked"]) != acknowledged) or (acknowledged and not done)
                   or (bool(row["review"]) != bool(reviewed))
                   or (reviewed and (not acknowledged or reviewed < pickup)))
        if done and row["delivered"]:
            evidence.append(_item("交付记录", row["run_id"]))
            delivery = "已查收" if acknowledged else "待查收"
        if row["review"]:
            try:
                review = peer_model.checked_review(_json(row["review"]), action, measured=bool(sender))
                if not acknowledged or invalid:
                    raise ValueError("验收缺少对应的查收记录")
                verdict = review["verdict"]
                source = "发单端 · " + base["sender"]
                evidence.append(_item("验收来源", source))
                if requested:
                    feedback.append(_feedback("review", base["sender"], review["comment"], row["reviewed_at"]))
            except _INVALID:
                invalid = True
    status = _status(state, delivery, verdict, note=note or "", approval="等待接单端批准" if state == "waiting" else "",
                     offline=not online, invalid=invalid)
    result = dict(run_id=row["run_id"], review_source=source, snapshot_id=None, action=action,
                  plan_id=peer_model.reference(plan)["plan_id"], evidence_count=len(evidence),
                  usage_tokens=None, usage_source="", usage_updated=None, _evidence=evidence, _feedback=feedback,
                  **timing, **status)
    return base, result


def _peer_details(db, node, task):
    """Only extract the saved manifest. Never return a task input, a file body or a remote path."""
    if task["device_status"] == "已撤权":
        return
    key = peer_store.jobkey(task)
    events = db.execute("SELECT event FROM history WHERE " + peer_store.KEY +
                        " ORDER BY rowid DESC LIMIT 24", key)
    labels = {**_EXEC, "pickup": "已查收", "review": "验收", "cancel_requested": "中止请求",
              "uncertain": "状态待核对"}
    task["log"] = " → ".join(reversed([labels[e[0]] for e in events if e[0] in labels]))
    task["description"] = task["subject"]
    if task["execution"] != "已结束" or not task["_evidence"]:
        return
    try:
        # JSON1 is optional on some Python 3.9 builds. The summary does not depend on it.
        row = db.execute("SELECT substr(json_extract(result,'$.manifest'),1,?) FROM jobs WHERE "
                         + peer_store.KEY, (deliveries.MAX_MANIFEST_BYTES, *key)).fetchone()
        manifest = deliveries._validate_manifest(_json(row[0]), project_id=node["uid"],
                                                 call_id=task["call_id"], run_id=task["run_id"])
        if manifest["plan_id"] != task["plan_id"] or not manifest["files"]:
            raise ValueError("交付清单与工单不符")
        task["delivery_id"] = manifest["delivery_id"]
        task["_evidence"][0] = _item("交付清单", manifest["delivery_id"])
        task["output"] = "已交付 %d 个文件，共 %d 字节" % (
            len(manifest["files"]), sum(f["bytes"] for f in manifest["files"]))
    except sqlite3.OperationalError as exc:
        if "no such function" in str(exc):
            task["preview_issues"] = ["当前 SQLite 不支持清单预览"]
            return
        raise ValueError("交付清单不可读") from None
    except _INVALID:
        raise ValueError("交付清单无效") from None


def _peer_tasks(root, scope, issues, selected):
    folder = root / peer_store.FOLDER
    path = folder / peer_store.DATABASE
    try:
        _public(path)
        peer_store._safe(folder, True)
        peer_store._safe(path, False)
        with peer_store.connection_guard(path), contextlib.closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", timeout=.3, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            nodes = db.execute("SELECT id, project, uid FROM node LIMIT 2").fetchall()
            if len(nodes) != 1:
                raise ValueError("设备身份不唯一")
            node = nodes[0]
            peer_model.identifier(node["id"])
            if not scope.get(node["project"]):
                return
            rows = db.execute(_PEER_ROWS, (_MAX_RECORDS + 1,)).fetchall()
            if len(rows) > _MAX_RECORDS:
                issues.add("跨设备记录超过读取上限，列表可能不完整")
            groups = defaultdict(list)
            for row in reversed(rows[:_MAX_RECORDS]):
                groups[(row["origin"], row["call_id"])].append(row)
            for key, members in groups.items():
                try:
                    requested = selected and selected[:2] == key
                    rounds = []
                    base = None
                    online = peer_store.online(members[-1])
                    for row in members:
                        info, record = _peer_round(node, row, online, requested)
                        if base is not None and (base != info or rounds[0]["action"] != record["action"]):
                            raise ValueError("跨设备重发归属不符")
                        base = info
                        rounds.append(record)
                    task = _task(base, rounds, selected)
                    if requested:
                        _peer_details(db, node, task)
                    yield task
                except (AttributeError, *_INVALID):
                    issues.add("有跨设备工单未能核对归属或交付，已跳过")
    except FileNotFoundError:
        pass
    except (sqlite3.Error, *_READ_ERRORS):
        issues.add("跨设备队列暂不可读，已保留本机工单")


def _reference(origin, call_id):
    if origin == "local":
        deliveries._validate_call_id(call_id)
    else:
        peer_model.identifier(origin)
        peer_model.identifier(call_id, "call_")
    return origin, call_id


class _GroupError(ValueError):
    pass


def _groups(root, pid, index):
    """Validate the whole file before attaching a single edge. No implicit relationships."""
    raw = _json(_read(root, ("projects", pid, "task-groups.json"), _MAX_GROUP_BYTES))
    peer_model.exact(raw, "version groups")
    if type(raw["version"]) is not int or raw["version"] != 1 or not isinstance(raw["groups"], list):
        raise _GroupError("任务组版本或列表无效")

    def key(ref):
        peer_model.exact(ref, "origin call_id")
        k = _reference(ref["origin"], ref["call_id"])
        if k not in index:
            peer_guard.inspect(k[1])
            raise _GroupError(f"任务组引用未知工单 {k[1]}，请核对所属项目和发单端")
        return k

    groups, ids, graph = [], set(), {}
    for group in raw["groups"]:
        if (not isinstance(group, dict) or set(group) - {"id", "title", "goal", "acceptance", "tasks"}
                or not isinstance(group["tasks"], list) or not group["tasks"]):
            raise _GroupError("任务组字段无效或缺少工单")
        gid = deliveries._validate_call_id(group["id"])
        peer_guard.inspect(gid)
        if gid in ids:
            raise _GroupError("任务组编号重复")
        ids.add(gid)
        title = _text(peer_model.text(group["title"], 120), 120)
        if not all(isinstance(group.get(k, ""), str) for k in ("goal", "acceptance")):
            raise _GroupError("目标和验收标准必须是文本")
        tasks = []
        for member in group["tasks"]:
            if not isinstance(member, dict) or set(member) - {"origin", "call_id", "parent", "dependencies"}:
                raise _GroupError("任务组成员字段无效")
            parent = member.get("parent")
            deps = member.get("dependencies", [])
            if not isinstance(deps, list):
                raise _GroupError("依赖必须是列表")
            ref = dict(origin=member["origin"], call_id=member["call_id"])
            node = key(ref)
            if node in graph:
                raise _GroupError("工单重复入组")
            edges = {key(d) for d in deps}
            if len(edges) != len(deps):
                raise _GroupError("依赖重复")
            if parent is not None:
                edges.add(key(parent))
            graph[node] = edges
            tasks.append(dict(ref, parent=parent, dependencies=deps))
        groups.append(dict(project=pid, id=gid, title=title, goal=_text(group.get("goal"), 500),
                           acceptance=_text(group.get("acceptance"), 1000), tasks=tasks))
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as cycle:
        chain = " → ".join(node[1] for node in cycle.args[1][:6])
        raise _GroupError(f"父子或依赖关系存在循环 · {chain}") from None
    for group in groups:
        for member in group["tasks"]:
            task = index[(member["origin"], member["call_id"])]
            task.update(group_id=group["id"], parent=member["parent"], dependencies=member["dependencies"])
            waiting = sum(index[key(ref)]["stage"] != "done" for ref in task["dependencies"])
            if waiting and task["risk"] in ("idle", "waiting") and task["stage"] in ("plan", "develop"):
                task.update(risk="blocked", reason=f"等待 {waiting} 项依赖通过验收")
    return groups


def _local_details(root, task):
    call = task.pop("_call")
    run = schema.get_run_record(call, task["run_id"]) if task["run_id"] else None
    base = ("projects", task["project"], "artifacts", task["call_id"])
    task["description"] = _text(call.get("body"), 4000)
    if call["call"].get("input_path") == str(root.joinpath(*base, "input.md")):
        try:
            content = _read(root, (*base, "input.md"), 1024 * 1024)
            plan = (run or {}).get("plan") or call["call"].get("plan")
            if plan and hashlib.sha256(content).hexdigest() != plan.get("request_sha256"):
                raise ValueError("任务说明已变化")
            task["description"] = _text(content.decode("utf8"), 4000)
        except _READ_ERRORS:
            task["preview_issues"].append("任务文件不可用")
    if not run:
        if (not task["runs"] and task["execution"] == "已结束"
                and call["call"].get("output_path") == str(root.joinpath(*base, "output.txt"))):
            try:
                task["output"] = _text(_read(root, (*base, "output.txt")).decode("utf8"), 8000)
            except FileNotFoundError:
                pass
            except _READ_ERRORS:
                task["preview_issues"].append("旧工单产出不可用")
        return
    # Never follow a path from the envelope. Old runs must not show the mutable call-wide output.
    folder = (*base, "runs", task["run_id"])
    if run.get("snapshot_path"):
        try:
            if run["snapshot_path"] != "/".join((*folder, "snapshot.txt")) or not run.get("artifact_available"):
                raise ValueError("快照不属于本轮")
            content = _read(root, (*folder, "snapshot.txt"), runners.MAX_SNAPSHOT_BYTES)
            if task["snapshot_id"] != "snap_" + hashlib.sha256(content).hexdigest()[:16]:
                raise ValueError("快照摘要不符")
            text = content.decode("utf8")
            task["output"] = _text(text, 8000)
            task["output_truncated"] = bool(run.get("snapshot_truncated") or len(text) > 8000)
        except _READ_ERRORS:
            task["preview_issues"].append("本轮快照不可用或内容已变化")
    if run.get("runner_log_path"):
        try:
            if run["runner_log_path"] != "/".join((*folder, "runner.log")):
                raise ValueError("日志不属于本轮")
            data = _read(root, (*folder, "runner.log"), runners.MAX_RUNNER_LOG_BYTES)
            task["log"] = _text(data.decode("utf8"), 4000)
        except _READ_ERRORS:
            task["preview_issues"].append("本轮日志不可用")


def _collect(root, project, selected=None):
    root = Path(root).resolve()
    _public(root)
    if project is not None:
        projects._validate_project_id(project)
    issues = set()
    try:
        scope = _scope(root)
    except _READ_ERRORS:
        return dict(tasks=[], groups=[], issues=["项目表不可读，未加载工单"])
    scope.setdefault(projects.DEFAULT_ID, False)  # Legacy local calls can predate projects.json.
    if project is not None:
        scope = {project: scope[project]} if project in scope else {}
    if not scope:
        return dict(tasks=[], groups=[], issues=[])
    tasks = [*_local_tasks(root, scope, issues, selected), *_peer_tasks(root, scope, issues, selected)]
    index = defaultdict(dict)
    for task in tasks:
        index[task["project"]][(task["origin"], task["call_id"])] = task
        if selected and selected[:2] == (task["origin"], task["call_id"]):
            task["feedback"] = task["_feedback"]
            task["evidence"] = task["_evidence"]
            task.setdefault("preview_issues", [])
            for name in ("description", "output", "log"):
                task.setdefault(name, "")
            if task["origin"] == "local":
                _local_details(root, task)
        task.pop("_feedback")
        task.pop("_evidence")
    groups = []
    for pid in sorted(scope):
        try:
            groups.extend(_groups(root, pid, index[pid]))
        except FileNotFoundError:
            pass
        except _GroupError as error:
            issues.add(f"{pid} · {error}，未应用任务组")
        except _READ_ERRORS:
            issues.add(f"{pid} · 任务组不可安全读取或格式无效，未应用任务组")
    tasks.sort(key=lambda t: (t["created"], t["project"], t["origin"], t["call_id"]), reverse=True)
    return dict(tasks=tasks, groups=groups, issues=sorted(issues))


def snapshot(root: Path, project=None) -> dict:
    """One task per (project, origin, call_id), ordered by latest dispatch, newest first."""
    return _collect(root, project)


def detail(root: Path, project: str, origin: str, call_id: str, run_id: str | None = None) -> dict:
    """Resolve the requested round exactly. Missing rounds never fall back to newer ones."""
    projects._validate_project_id(project)
    _reference(origin, call_id)
    if run_id is not None:
        if origin == "local":
            schema.validate_run_id(run_id)
        else:
            peer_model.identifier(run_id, "run_")
    result = _collect(root, project, (origin, call_id, run_id))
    for task in result["tasks"]:
        if (task["origin"], task["call_id"]) == (origin, call_id):
            return task
    raise LookupError("未找到对应任务或轮次")
