"""协作台浮层的只读数据聚合层：群聊消息、安全文本预览与无凭据模型额度汇总。"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from collab import availability, helper_models, mail, projects, quota, runners, schema
from collab import codex_probe
from .. import worktrees

PREVIEW_MAX_BYTES = 16_384
DEFAULT_WORKTREE_DIFF_MAX_BYTES = worktrees.DEFAULT_DIFF_MAX_BYTES
TOKENS_USED_RE = re.compile(r"tokens\s+used\s*[\r\n:]+\s*([\d,]+)", re.IGNORECASE)
DEFAULT_DAILY_TOKENS_CACHE: Path | None = None

CALL_STATE_LABELS = {
    "pending": "等待执行",
    "starting": "启动中",
    "running": "执行中",
    "done": "已完成",
    "error": "执行失败",
    "unknown": "状态未知",
    "cancelling": "已请求中止",
    "cancelled": "已中止",
}


def _error_state_label(exit_code: int | None, duration_sec: int | None) -> str:
    if type(exit_code) is int and exit_code == 124:
        return f"执行超时 ({duration_sec}s)" if duration_sec is not None else "执行超时"
    return CALL_STATE_LABELS["error"]


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def normalize_call_state(raw_status: Any) -> str:
    """将 call 的原始 status 规范化为浮层状态。"""
    if raw_status in (None, "", "open", "pending"):
        return "pending"
    if raw_status in schema.STATUS_FILTERS:
        return str(raw_status)
    return "unknown"


def _call_status(item, verdict):
    """Use the same completion and timeout labels in full cards and the collapsed HUD."""
    state = normalize_call_state(item.get("status"))
    started = _parse_iso_epoch(item.get("started_at"))
    finished = _parse_iso_epoch(item.get("finished_at"))
    duration = int(round(finished - started)) if started is not None and finished is not None and finished >= started else None
    code = item.get("exit_code") if isinstance(item.get("exit_code"), int) else None
    timeout = schema.is_timeout_error(state, code)
    completion = schema.project_completion_state(state, verdict)
    partial = completion == "partial"
    if partial:
        label = "部分完成（超时已 accept）" if timeout else "部分完成（已 accept）"
    elif state == "error":
        label = _error_state_label(code, duration)
    else:
        label = CALL_STATE_LABELS[state]
    return dict(state=state, state_label=label, duration_sec=duration, exit_code=code,
                is_timeout=timeout, completion_state=completion, accepted_partial=partial)


def _parse_codex_tokens(stderr_tail: Any) -> int | None:
    if not isinstance(stderr_tail, str) or not stderr_tail:
        return None
    matches = TOKENS_USED_RE.findall(stderr_tail)
    if not matches:
        return None
    try:
        return int(matches[-1].replace(",", ""))
    except ValueError:
        return None


def _inbox_sources(root, project=None):
    # Resolve registry and filenames in one consistent scope. Never hold the registry lock
    # while reading bodies, checking delivery files, or talking to a peer store.
    with schema.registry.transaction(root) as agents:
        if project is not None:
            projects.get_project(root, project)
        return agents, schema.iter_message_files(root)


def _load_all_messages_checked(agents, paths, window=None, *, index=None) -> list[dict[str, Any]]:
    """读取全部 inbox 中满足基本信封字段的有效留言，并按带时区时刻 + 完整 ID 稳定排序。"""
    rows: list[tuple[int, float, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    index = window.index if window else index
    entries = index.scan(paths, _parse_codex_tokens) if index else None
    for path in (entries if index else paths):
        try:
            item = entries[path][1] if index else schema.load_message(path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        msg_id = item.get("id")
        kind = item.get("kind")
        sender = item.get("from")
        recipient = item.get("to")
        if (
            not isinstance(msg_id, str)
            or not msg_id.strip()
            or kind not in schema.KINDS
            or sender not in agents
            or recipient not in agents
        ):
            continue
        if msg_id in seen_ids:
            continue
        seen_ids.add(msg_id)
        if window:
            window.files[msg_id] = path, entries[path][0]
        epoch = _parse_iso_epoch(item.get("created_at"))
        # 无效时间戳排到有效时间戳之后，仍按完整 ID 稳定排序
        order_flag = 0 if epoch is not None else 1
        rows.append((order_flag, epoch if epoch is not None else 0.0, msg_id, item))
    rows.sort(key=lambda tup: (tup[0], tup[1], tup[2]))
    return [tup[3] for tup in rows]


def _compact_worktree(raw: Any, *, enabled: bool = False, base_ref: Any = None) -> dict[str, Any] | None:
    if isinstance(raw, dict) and (raw.get("branch") or raw.get("status")):
        return {
            "enabled": True,
            "branch": str(raw.get("branch") or ""),
            "base_ref": str(raw.get("base_ref") or base_ref or ""),
            "base_commit": str(raw.get("base_commit") or ""),
            "head_commit": str(raw.get("head_commit") or ""),
            "status": str(raw.get("status") or "active"),
            "dirty": bool(raw.get("dirty")),
            "changed_files": int(raw.get("changed_files") or 0),
            "commits_ahead": int(raw.get("commits_ahead") or 0),
        }
    if enabled:
        return {
            "enabled": True,
            "branch": "",
            "base_ref": str(base_ref or ""),
            "base_commit": "",
            "head_commit": "",
            "status": "pending",
            "dirty": False,
            "changed_files": 0,
            "commits_ahead": 0,
        }
    return None


def build_messages_payload(
    root: Path,
    *,
    to: str | None = None,
    sender: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    project: str | None = None,
    viewer: str | None = None,
    window=None,
) -> dict[str, Any]:
    """聚合群聊式交互记录。支持按项目、收件人、发件人、kind 和 call 状态筛选。

    viewer 是「以谁的收发来整理」：收到、发出排在前面，项目里其他人的往来仍保留。
    """
    agents, paths = _inbox_sources(root, project)
    if to is not None and to not in agents:
        raise ValueError(f"to 只能是 {'、'.join(agents)}")
    if sender is not None and sender not in agents:
        raise ValueError(f"from 只能是 {'、'.join(agents)}")
    if viewer is not None and viewer not in agents:
        raise ValueError(f"viewer 只能是 {'、'.join(agents)}")
    if kind is not None and kind not in schema.KINDS:
        raise ValueError(f"kind 只能是 {'、'.join(schema.KINDS)}")
    if status is not None and status not in schema.STATUS_FILTERS:
        raise ValueError(f"status 只能是 {'、'.join(schema.STATUS_FILTERS)}")
    if window:
        if window.pickup and window.pickup not in agents:
            raise ValueError("查收人无效")
        if window.mixed and (project or viewer or window.pickup or kind not in (None, "call") or window.item):
            raise ValueError("当前筛选范围无法混排")
    all_msgs = _load_all_messages_checked(agents, paths, window)
    if project is not None:
        all_msgs = [item for item in all_msgs if projects.project_of(item) == project]
    by_id = {m["id"]: m for m in all_msgs}
    latest_verdicts = mail._latest_verdicts_by_call(all_msgs)
    from collab import decisions
    round_reviews = decisions.by_run(all_msgs)
    accept_reviews = schema.initiator_accepts_by_call(all_msgs)
    matching_ids = {
        item["id"] for item in all_msgs
        if (not to or item.get("to") == to)
        and (not sender or item.get("from") == sender)
        and (not kind or item.get("kind") == kind)
        and (not status or (item.get("kind") == "call" and normalize_call_state(item.get("status")) == status))
    }
    followup_activity: dict[str, dict[str, Any]] = {}
    rev_to_call: dict[str, str] = {}
    for m in all_msgs:
        mkind = m.get("kind")
        if mkind == "review" and isinstance(m.get("review"), dict):
            tid = str(m["review"].get("target_id") or "")
            if tid:
                act = followup_activity.setdefault(
                    tid, {"reviews": 0, "replies": 0, "latest_verdict": latest_verdicts.get(tid)}
                )
                act["reviews"] += 1
                rev_to_call[str(m.get("id") or "")] = tid
        elif mkind == "reply" and isinstance(m.get("reply"), dict):
            rid = str(m["reply"].get("target_id") or "")
            tid = rev_to_call.get(rid, "")
            if tid:
                followup_activity[tid]["replies"] += 1

    counts = {"total": len(all_msgs), **dict.fromkeys(schema.STATUS_FILTERS, 0), "unknown": 0}
    pickup_counts_by_from: dict[str, int] = {}
    delivery_counts = {"running_async": 0, "awaiting_pickup": 0, "picked_up": 0, "manual_pending": 0}
    pending_pickups_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    recent_deliveries_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []

    def _compact_run(msg: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
        delivery = run.get("delivery")
        review = round_reviews.get((msg["id"], run.get("run_id")))
        dstate = schema.project_delivery_state(msg, run, accept_reviews=accept_reviews.get(msg["id"], ()))
        r_started = run.get("started_at") or msg.get("started_at")
        r_finished = run.get("finished_at") or msg.get("finished_at")
        rs_ep = _parse_iso_epoch(r_started)
        rf_ep = _parse_iso_epoch(r_finished)
        dur = int(round(rf_ep - rs_ep)) if rs_ep is not None and rf_ep is not None and rf_ep >= rs_ep else None
        acked_at = run.get("acked_at")
        acked_by = run.get("acked_by")
        runs_list = schema.get_call_runs(msg)
        if not acked_at and runs_list and run.get("run_id") == runs_list[-1].get("run_id"):
            acked_at = msg.get("followup_acked_at")
            acked_by = msg.get("followup_acked_by")
        r_state = str(run.get("status") or msg.get("status") or "")
        exit_val = run.get("exit_code")
        r_exit = exit_val if isinstance(exit_val, int) else None
        return {
            "run_id": run.get("run_id"),
            "status": r_state,
            "state_label": (
                _error_state_label(r_exit, dur) if r_state == "error" else CALL_STATE_LABELS.get(r_state, "状态未知")
            ),
            "is_timeout": schema.is_timeout_error(r_state, r_exit),
            "managed": bool(run.get("managed")),
            "delivery_state": dstate,
            "delivery_label": schema.DELIVERY_STATE_LABELS.get(dstate, ""),
            "snapshot_id": run.get("snapshot_id"),
            "started_at": r_started,
            "finished_at": r_finished,
            "duration_sec": dur,
            "exit_code": r_exit,
            "summary": runners._redact_summary(str(run.get("summary") or "")) if run.get("summary") else "",
            "artifact_available": bool(run.get("artifact_available")),
            "artifact_bytes": int(run.get("artifact_bytes") or 0),
            "report_id": run.get("report_id"),
            "report_delivery_state": run.get("report_delivery_state"),
            "runner_log_path": run.get("runner_log_path"),
            "acked_at": acked_at,
            "acked_by": acked_by,
            "worktree": _compact_worktree(run.get("worktree")),
            **({"delivery_id": delivery["delivery_id"], "manifest_digest": delivery["manifest_digest"],
                "verdict": review["review"]["verdict"] if review else None} if delivery else {}),
            **({"revision": run["plan"].get("revision", 1), "shot": run["plan"].get("shot"),
                "plan_id": run["plan"]["plan_id"]} if run.get("plan") else {}),
        }

    for m in all_msgs:
        if m.get("kind") != "call":
            continue
        st = normalize_call_state(m.get("status"))
        counts[st] = counts.get(st, 0) + 1
        cblk = m.get("call") if isinstance(m.get("call"), dict) else {}
        dmode = schema.normalize_dispatch_mode(cblk.get("dispatch_mode"))
        if st == "pending" and dmode == "manual":
            delivery_counts["manual_pending"] += 1

        runs = schema.get_call_runs(m)
        managed_runs = [r for r in runs if r.get("managed")]
        act = followup_activity.get(m["id"], {"reviews": 0, "replies": 0, "latest_verdict": None})
        if managed_runs:
            for index, r in enumerate(managed_runs, 1):
                if window:
                    review = round_reviews.get((m["id"], r["run_id"]))
                    cr = dict(run_id=r["run_id"], status=r.get("status") or st,
                              finished_at=r.get("finished_at") or m.get("finished_at"),
                              verdict=review["review"]["verdict"] if review else None,
                              delivery_state=schema.project_delivery_state(
                                  m, r, accept_reviews=accept_reviews.get(m["id"], ())))
                else:
                    cr = _compact_run(m, r)
                dstate = cr["delivery_state"]
                is_latest = r is managed_runs[-1]
                brief = {
                    "id": m["id"],
                    "short_id": m["id"][-8:],
                    "project": projects.project_of(m),
                    "subject": m.get("subject") or "",
                    "from": m["from"],
                    "to": m["to"],
                    "cli": cblk.get("cli") or "",
                    "superseded": not is_latest and "plan" not in cblk,
                    **({"round_number": index} if "plan" in cblk else {}),
                    "followup_activity": dict(act, latest_verdict=cr.get("verdict")) if "plan" in cblk else act,
                    **cr,
                }
                fin = str(cr.get("finished_at") or m.get("created_at") or "")
                key = (fin, m["id"], str(cr.get("run_id") or ""))
                if (is_latest or "plan" in cblk) and dstate == "awaiting_pickup" and m["id"] in matching_ids:
                    pickup_counts_by_from[m["from"]] = pickup_counts_by_from.get(m["from"], 0) + 1
                    pending_pickups_rows.append((key, brief))
                elif dstate in ("running_async", "picked_up"):
                    delivery_counts[dstate] += 1
                if cr["status"] in schema.TERMINAL_STATUSES:
                    recent_deliveries_rows.append((key, brief))
        elif st in schema.TERMINAL_STATUSES:
            fin = str(m.get("finished_at") or m.get("created_at") or "")
            recent_deliveries_rows.append(
                (
                    (fin, m["id"], ""),
                    {
                        "id": m["id"],
                        "short_id": m["id"][-8:],
                        "run_id": None,
                        "project": projects.project_of(m),
                        "subject": m.get("subject") or "",
                        "from": m["from"],
                        "to": m["to"],
                        "cli": cblk.get("cli") or "",
                        "status": st,
                        "managed": False,
                        "delivery_state": "none",
                        "delivery_label": "",
                        "snapshot_id": None,
                        "started_at": m.get("started_at"),
                        "finished_at": m.get("finished_at"),
                        "duration_sec": None,
                        "exit_code": m.get("exit_code") if isinstance(m.get("exit_code"), int) else None,
                        "summary": "",
                        "artifact_available": bool(cblk.get("output_path")),
                        "artifact_bytes": 0,
                        "report_id": None,
                        "report_delivery_state": None,
                        "runner_log_path": None,
                        "acked_at": m.get("followup_acked_at"),
                        "acked_by": m.get("followup_acked_by"),
                        "followup_activity": act,
                    },
                )
            )

    delivery_counts["awaiting_pickup"] = len(pending_pickups_rows)
    pending_pickups_rows.sort(key=lambda tup: tup[0], reverse=True)
    recent_deliveries_rows.sort(key=lambda tup: tup[0], reverse=True)

    extra = {}
    if window:
        # Count against the entire filtered inbox, but materialize only the visible cards.
        pending = {m["id"] for _, m in pending_pickups_rows if m["from"] == window.pickup}
        window.collect(all_msgs, by_id, matching_ids, pending, kind, to, status,
                       _parse_iso_epoch, normalize_call_state)
        if window.mixed:
            from collab.overlay import peer_api
            dashboard = peer_api.dashboard(root, window.mixed, None, grouped=True, window=window)
            if window.mode != "compact":
                # Exclude the heartbeat timestamp so an idle connection does not invalidate the ETag.
                extra["peer"] = dict(jobs=dashboard["jobs"], peers=[
                    {k: peer[k] for k in ("id", "label", "enabled", "online")} for peer in dashboard["peers"]])
        else:
            window.select()
        matching_ids = window.visible
        latest = None
        if window.latest_id:
            item = by_id[window.latest_id]
            info = _call_status(item, latest_verdicts.get(window.latest_id))
            latest = dict(id=window.latest_id, subject=item.get("subject"),
                          **{k: info[k] for k in ("state", "state_label", "accepted_partial")})
        extra.update(history=window.page, filtered_counts=window.counts, latest_call=latest)
        if window.mode == "week" and project:
            extra["video_sources"] = [
                dict(id=m["id"], subject=m.get("subject"), runs=[
                    dict(run_id=r["run_id"], **{k: r["delivery"][k] for k in ("delivery_id", "manifest_digest")})
                    if r.get("delivery") else {} for r in schema.get_call_runs(m)])
                for m in all_msgs if ((m.get("call") or {}).get("plan") or {}).get("action") == "video.render"]
        pending_pickups_rows = []
        if window.mode != "week":
            recent_deliveries_rows = []
        else:
            # The recent drawer fetches a full entry by id only on an explicit click.
            fields = ("id", "short_id", "run_id", "from", "to", "subject", "status", "delivery_state",
                      "superseded", "round_number", "verdict", "followup_activity")
            recent_deliveries_rows = [(key, {k: m[k] for k in fields if k in m})
                                      for key, m in recent_deliveries_rows[:8]]

    rendered: list[dict[str, Any]] = []
    for item in all_msgs:
        if item["id"] not in matching_ids:
            continue
        if window:
            item = window.read(item)

        msg_kind = item["kind"]
        visibility = schema.effective_visibility(item)
        is_private = visibility == "participants"
        entry: dict[str, Any] = {
            "id": item["id"],
            "short_id": item["id"][-8:],
            "kind": msg_kind,
            "from": item["from"],
            "to": item["to"],
            "mention": f"@{item['to']}",
            "created_at": item.get("created_at") or "",
            "subject": item.get("subject") or "",
            "body": item.get("body") or "",
            "tags": item.get("tags") if isinstance(item.get("tags"), list) else [],
            "relates_to": item.get("relates_to"),
            "project": projects.project_of(item),
            "visibility": visibility,
            "is_private": is_private,
            "visibility_label": "仅双方" if is_private else "项目",
            "lane": mail.lane_for(item, viewer) if viewer else None,
        }

        if msg_kind == "call":
            call_block = item.get("call") if isinstance(item.get("call"), dict) else {}
            entry["raw_status"] = item.get("status")
            entry["cli"] = call_block.get("cli") or ""
            if "plan" in call_block:
                entry["plan"] = call_block["plan"]
            entry["model"] = call_block.get("model")
            entry["mode"] = call_block.get("mode")
            entry["sandbox"] = call_block.get("sandbox")
            entry["started_at"] = item.get("started_at") or None
            entry["finished_at"] = item.get("finished_at") or None
            entry["has_input"] = bool(call_block.get("input_path"))
            output_path = schema.output_for_run(root, item)
            entry["has_output"] = bool(output_path)
            entry["output_exists"] = bool(output_path and Path(output_path).is_file())
            entry["has_error_tail"] = bool(item.get("stderr_tail"))
            entry["tokens_used"] = _parse_codex_tokens(item.get("stderr_tail"))
            entry["dispatch_mode"] = schema.normalize_dispatch_mode(call_block.get("dispatch_mode"))
            entry["active_run_id"] = item.get("active_run_id")
            runs_raw = schema.get_call_runs(item)
            compact_runs = [_compact_run(item, r) for r in runs_raw]
            entry["runs"] = compact_runs
            latest_run = next((r for r in reversed(compact_runs) if r["managed"]), None)
            if latest_run is None and compact_runs:
                active_id = entry["active_run_id"]
                latest_run = next((r for r in compact_runs if r["run_id"] == active_id), compact_runs[-1])
            wt_enabled = bool(call_block.get("worktree"))
            if latest_run and latest_run.get("worktree"):
                entry["worktree"] = latest_run["worktree"]
                entry["worktree_run_id"] = latest_run["run_id"]
            else:
                entry["worktree"] = _compact_worktree(
                    item.get("worktree"), enabled=wt_enabled, base_ref=call_block.get("worktree_base"),
                )
                entry["worktree_run_id"] = None
            entry["run_id"] = latest_run["run_id"] if latest_run else None
            entry["snapshot_id"] = latest_run["snapshot_id"] if latest_run else None
            entry["delivery_state"] = latest_run["delivery_state"] if latest_run else "none"
            if "plan" in call_block:
                entry["pending_count"] = sum(r["delivery_state"] == "awaiting_pickup" for r in compact_runs)
            entry["delivery_label"] = latest_run["delivery_label"] if latest_run else ""
            entry["acked_at"] = latest_run["acked_at"] if latest_run else item.get("followup_acked_at")
            entry["acked_by"] = latest_run["acked_by"] if latest_run else item.get("followup_acked_by")
            entry["runner_log_path"] = latest_run["runner_log_path"] if latest_run else None
            entry["artifact_available"] = latest_run["artifact_available"] if latest_run else bool(call_block.get("output_path"))
            entry["summary"] = latest_run["summary"] if latest_run else ""
            act = followup_activity.get(
                item["id"], {"reviews": 0, "replies": 0, "latest_verdict": None}
            )
            entry["followup_activity"] = act
            entry.update(_call_status(item, act.get("latest_verdict")))
        elif msg_kind == "review":
            rev = item.get("review") if isinstance(item.get("review"), dict) else {}
            tid = rev.get("target_id") or ""
            target = by_id.get(tid)
            entry["verdict"] = rev.get("verdict") or ""
            if "run_id" in rev:
                entry["run_id"] = rev["run_id"]
            entry["comment"] = rev.get("comment") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None
        elif msg_kind == "reply":
            rep = item.get("reply") if isinstance(item.get("reply"), dict) else {}
            tid = rep.get("target_id") or ""
            target = by_id.get(tid)
            entry["stance"] = rep.get("stance") or ""
            entry["comment"] = rep.get("comment") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None
        elif msg_kind == "report":
            rep = item.get("report") if isinstance(item.get("report"), dict) else {}
            tid = rep.get("target_id") or ""
            target = by_id.get(tid)
            rep_status = rep.get("status") or "done"
            if rep_status not in schema.REPORT_STATUSES:
                rep_status = "unknown"
            entry["status"] = rep_status
            entry["state"] = rep_status
            exit_val = rep.get("exit_code")
            entry["exit_code"] = exit_val if isinstance(exit_val, int) and not isinstance(exit_val, bool) else None
            dur_val = rep.get("duration_sec")
            entry["duration_sec"] = dur_val if isinstance(dur_val, int) and not isinstance(dur_val, bool) else None
            act = followup_activity.get(tid, {"reviews": 0, "replies": 0, "latest_verdict": None})
            verdict = mail._latest_verdict_for(item, latest_verdicts)
            comp = schema.project_completion_state(rep_status, verdict)
            entry["is_timeout"] = schema.is_timeout_error(rep_status, entry["exit_code"])
            entry["completion_state"] = comp
            entry["target_latest_verdict"] = verdict
            entry["target_accepted_partial"] = comp == "partial"
            entry["state_label"] = (
                _error_state_label(entry["exit_code"], entry["duration_sec"])
                if rep_status == "error" else CALL_STATE_LABELS.get(rep_status, "状态未知")
            )
            entry["output_path"] = rep.get("output_path") or ""
            entry["summary"] = rep.get("summary") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None

        rendered.append(entry)

    if viewer:
        lane_rank = {"received": 0, "sent": 1, "other": 2}
        rendered.sort(key=lambda entry: (lane_rank.get(entry.get("lane"), 9), entry.get("created_at") or "", entry["id"]))

    return {
        "ok": True,
        "workspace": str(root),
        "agents": list(agents),
        "project": project,
        "viewer": viewer,
        "counts": counts,
        "pickup_counts_by_from": pickup_counts_by_from,
        "delivery_counts": delivery_counts,
        "pending_pickups": [item for _, item in pending_pickups_rows[:20]],
        "recent_deliveries": [item for _, item in recent_deliveries_rows[:16]],
        "messages": rendered,
        **extra,
    }


def read_worktree_diff(
    root: Path, message_id: str, *, run_id: str | None = None,
    max_bytes: int = DEFAULT_WORKTREE_DIFF_MAX_BYTES,
) -> dict[str, Any]:
    clamped = max(1024, min(max_bytes, DEFAULT_WORKTREE_DIFF_MAX_BYTES))
    try:
        info = worktrees.diff_worktree(root, message_id, run_id=run_id, max_bytes=clamped)
    except ValueError as exc:
        # schema.find_message reports a missing id as ValueError.
        if str(exc) == f"找不到留言 {message_id}":
            raise FileNotFoundError(str(exc)) from None
        raise
    return {
        "ok": True,
        "call_id": info["call_id"],
        "run_id": info.get("run_id"),
        "branch": info.get("branch") or "",
        "base_ref": info.get("base_ref") or "",
        "base_commit": info.get("base_commit") or "",
        "head_commit": info.get("head_commit") or "",
        "dirty": bool(info.get("dirty")),
        "changed_files": int(info.get("changed_files") or 0),
        "commits_ahead": int(info.get("commits_ahead") or 0),
        "untracked_files": list(info.get("untracked_files") or []),
        "diff": str(info.get("diff") or ""),
        "truncated": bool(info.get("truncated")),
    }


def _read_text_fd_chain(
    root: Path, raw_path: Path, slot: str, message_id: str, *, allow_home: bool = False,
) -> dict[str, Any]:
    """基于 O_NOFOLLOW 目录 fd 链安全读取文本文件（拦截符号链接/硬链接/范围外路径）。

    默认只读协作目录内的文件。allow_home 只给「任务」预览用：工单登记的任务文件可以放在
    协作目录之外，但必须仍在用户主目录内，这与投递时对 input_path 的限制一致。
    """
    resolved_root = root.resolve()
    try:
        link_st = os.lstat(raw_path)
    except FileNotFoundError:
        return {"ok": False, "available": False, "reason": "文件尚未生成", "text": ""}
    except OSError:
        return {"ok": False, "available": False, "reason": "读取失败", "text": ""}
    if stat.S_ISLNK(link_st.st_mode):
        return {"ok": False, "available": False, "reason": "拒绝读取符号链接", "text": ""}

    if ".." in raw_path.parts:
        return {"ok": False, "available": False, "reason": "路径超出当前协作目录，摘要不可用", "text": ""}
    # 保留原路径的目录分量，让 fd 链检查每一级是否为符号链接。
    anchor = resolved_root
    if resolved_root not in raw_path.parents:
        if not allow_home:
            return {"ok": False, "available": False, "reason": "路径超出当前协作目录，摘要不可用", "text": ""}
        home = schema.home_root()
        if home not in raw_path.parents:
            return {"ok": False, "available": False, "reason": "任务文件不在用户主目录内，摘要不可用", "text": ""}
        anchor = home
    rel = raw_path.relative_to(anchor)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(anchor, dir_flags)
        try:
            for part in rel.parts[:-1]:
                try:
                    child_fd = os.open(part, dir_flags, dir_fd=parent_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        return {"ok": False, "available": False, "reason": "拒绝读取符号链接", "text": ""}
                    raise
                os.close(parent_fd)
                parent_fd = child_fd
            fd = os.open(rel.parts[-1], os.O_RDONLY | no_follow, dir_fd=parent_fd)
            fh = None
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    return {"ok": False, "available": False, "reason": "不是普通文件", "text": ""}
                if fst.st_nlink != 1 or fst.st_uid != os.geteuid():
                    return {"ok": False, "available": False, "reason": "拒绝读取非独立普通文件", "text": ""}
                fh = os.fdopen(fd, "rb")
                fd = -1
                with fh:
                    chunk = fh.read(PREVIEW_MAX_BYTES + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(parent_fd)
    except FileNotFoundError:
        return {"ok": False, "available": False, "reason": "文件尚未生成", "text": ""}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return {"ok": False, "available": False, "reason": "拒绝读取符号链接", "text": ""}
        return {"ok": False, "available": False, "reason": "读取失败", "text": ""}

    if b"\x00" in chunk[:2048]:
        return {"ok": False, "available": False, "reason": "二进制文件不支持文本预览", "text": ""}

    truncated = len(chunk) > PREVIEW_MAX_BYTES
    text = runners._redact_text(chunk[:PREVIEW_MAX_BYTES].decode("utf-8", errors="replace"))
    return {
        "ok": True,
        "available": True,
        "slot": slot,
        "message_id": message_id,
        "filename": raw_path.name,
        "truncated": truncated,
        "text": text,
    }


def read_safe_preview(
    root: Path,
    message_id: str,
    slot: str,
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """读取并脱敏工单登记的文本。仅任务文件可访问协作目录外的用户主目录。"""
    if slot not in ("input", "output", "snapshot", "runner_log"):
        raise ValueError("slot 只能是 input、output、snapshot 或 runner_log")
    if run_id is not None and run_id != "":
        run_id = schema.validate_run_id(run_id)
    else:
        run_id = None
    _msg_path, message = schema.find_message(root, message_id)
    if message.get("kind") != "call":
        raise ValueError("仅支持预览 call 留言的任务或产出文件")
    call_block = message.get("call") if isinstance(message.get("call"), dict) else {}

    if slot == "runner_log":
        target_run = schema.get_run_record(message, run_id)
        if target_run is None or not target_run.get("runner_log_path"):
            return {"ok": False, "available": False, "reason": "暂无 runner.log", "text": ""}
        try:
            text = runners.read_runner_log(root, str(target_run["runner_log_path"]), max_bytes=PREVIEW_MAX_BYTES)
        except FileNotFoundError:
            return {"ok": False, "available": False, "reason": "runner.log 尚未生成", "text": ""}
        except (OSError, ValueError, PermissionError) as exc:
            return {"ok": False, "available": False, "reason": str(exc) or "读取失败", "text": ""}
        return {
            "ok": True,
            "available": True,
            "slot": "runner_log",
            "message_id": message_id,
            "run_id": target_run.get("run_id"),
            "filename": "runner.log",
            "truncated": len(text.encode("utf-8")) >= PREVIEW_MAX_BYTES,
            "text": text,
        }

    if slot == "snapshot":
        target_run = schema.get_run_record(message, run_id)
        if target_run is not None:
            try:
                slc = runners.read_run_snapshot_slice(
                    root, message, run_id=str(target_run["run_id"]), offset_chars=0, max_chars=PREVIEW_MAX_BYTES,
                )
            except (FileNotFoundError, OSError, ValueError, PermissionError) as exc:
                return {"ok": False, "available": False, "reason": str(exc) or "读取失败", "text": ""}
            if not slc["available"]:
                return {"ok": False, "available": False, "reason": "该轮次无托管快照，可切换查看 output", "text": ""}
            return {
                "ok": True,
                "available": True,
                "slot": "snapshot",
                "message_id": message_id,
                "run_id": slc["run_id"],
                "snapshot_id": slc["snapshot_id"],
                "filename": "snapshot.txt",
                "truncated": bool(slc["has_more"]),
                "text": str(slc["text"]),
            }
        # 历史未托管工单无 runs 清单时兼容回退到 output
        slot = "output"

    raw_path = call_block.get("input_path") if slot == "input" else schema.output_for_run(root, message, run_id)
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "available": False, "reason": "路径未记录", "text": ""}
    # 只有任务文件放宽到用户主目录；产出仍然只读协作目录内的文件
    return _read_text_fd_chain(root, Path(raw_path), slot, message_id, allow_home=slot == "input")


def _load_daily_tokens_cache(cache_path: Path | None) -> dict[str, Any]:
    """只读读取无凭据的 daily_tokens_cache.json（需显式参数或 COLLAB_DAILY_TOKENS_CACHE）。"""
    path = cache_path
    if path is None:
        override = (os.environ.get("COLLAB_DAILY_TOKENS_CACHE") or "").strip()
        if override:
            path = Path(override).expanduser()
        elif DEFAULT_DAILY_TOKENS_CACHE is not None:
            path = DEFAULT_DAILY_TOKENS_CACHE
    if path is None or not path.is_file():
        return {"available": False, "reason": "来源未提供", "updated_at": None, "today_tokens": None, "days_7": []}
    try:
        with schema.registry.public_file(path) as stream:
            raw = json.load(stream)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"available": False, "reason": "缓存损坏", "updated_at": None, "today_tokens": None, "days_7": []}
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
        return {"available": False, "reason": "格式不兼容", "updated_at": None, "today_tokens": None, "days_7": []}

    by_date: dict[str, dict[str, Any]] = {}
    for entry in raw["entries"].values():
        if not isinstance(entry, dict):
            continue
        daily = entry.get("dailyUsage")
        if not isinstance(daily, dict):
            continue
        for date_key, bucket in daily.items():
            if not isinstance(bucket, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date_key)):
                continue
            in_tok = int(bucket.get("inTok") or 0)
            cache_tok = int(bucket.get("cacheTok") or 0)
            out_tok = int(bucket.get("outTok") or 0)
            tot = in_tok + cache_tok + out_tok
            agg = by_date.setdefault(date_key, {"total": 0, "in": 0, "cache": 0, "out": 0, "models": {}})
            agg["total"] += tot
            agg["in"] += in_tok
            agg["cache"] += cache_tok
            agg["out"] += out_tok
            models = bucket.get("models")
            if isinstance(models, dict):
                for m_name, m_tok in models.items():
                    if isinstance(m_name, str) and isinstance(m_tok, (int, float)) and m_tok > 0:
                        agg["models"][m_name] = agg["models"].get(m_name, 0) + int(m_tok)

    today = datetime.now().astimezone().date()
    days_7: list[dict[str, Any]] = []
    for i in range(7):
        dk = (today - timedelta(days=i)).isoformat()
        agg = by_date.get(dk)
        days_7.append({
            "date": dk,
            "total_tokens": agg["total"] if agg else 0,
            "input_tokens": agg["in"] if agg else 0,
            "cache_tokens": agg["cache"] if agg else 0,
            "output_tokens": agg["out"] if agg else 0,
            "models": agg["models"] if agg else {},
        })
    saved_at = raw.get("savedAt")
    updated_at: str | None = None
    if isinstance(saved_at, (int, float)) and saved_at > 0:
        updated_at = datetime.fromtimestamp(saved_at / 1000.0).astimezone().isoformat(timespec="seconds")
    return {
        "available": True,
        "reason": "",
        "updated_at": updated_at,
        "today_tokens": days_7[0]["total_tokens"],
        "days_7": days_7,
    }


DEFAULT_CODEX_SESSIONS_DIR = availability.DEFAULT_CODEX_SESSIONS_DIR
FALLBACK_CODEX_SESSIONS_DIR = availability.FALLBACK_CODEX_SESSIONS_DIR
DEFAULT_AGY_DAEMON_DIRS = availability.DEFAULT_AGY_DAEMON_DIRS
_AGY_LIVE_CACHE = availability._AGY_LIVE_CACHE
_epoch_to_local_iso = availability._epoch_to_local_iso
_pid_alive = availability._pid_alive
_load_codex_live_quota = availability.load_codex_live_quota
_post_local_hub = availability._post_local_hub
_load_agy_live_quota = availability.load_agy_live_quota


def _load_helper_models_summary(root: Path, api_model_calls: dict[str, int]) -> list[dict[str, Any]]:
    """无凭据地汇总已接入的 Helper API 模型列表（不返回 key_ref 或任何密钥）。"""
    try:
        rows = helper_models.metadata(root)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    items: list[dict[str, Any]] = []
    for alias in sorted(rows):
        row = rows[alias]
        host = urlsplit(row.get("base_url") or "").hostname or ""
        items.append(
            {
                "alias": alias,
                "model_id": str(row.get("model_id") or ""),
                "host": host,
                "calls": int(api_model_calls.get(alias, 0)),
            }
        )
    return items


def build_quota_payload(
    root: Path,
    *,
    daily_cache_path: Path | None = None,
    codex_sessions_dir: Path | None = None,
    probe_codex: bool = False,
    inbox_index=None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """聚合常驻简易额度条与详细用量面板数据（支持 agy 本机 Hub 与 Codex 本地会话实时额度，不泄露任何凭据）。"""
    agents, paths = _inbox_sources(root)
    all_msgs = _load_all_messages_checked(agents, paths, index=inbox_index)
    moment = now.astimezone() if isinstance(now, datetime) else datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    today = moment.date()
    seven_days_ago = today - timedelta(days=6)

    cli_stats: dict[str, dict[str, Any]] = {
        "agy": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "codex": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "cursor-cli": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "api": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
    }
    by_sender: dict[str, int] = {ag: 0 for ag in agents}
    by_recipient: dict[str, int] = {ag: 0 for ag in agents}
    by_recipient_7d: dict[str, int] = {ag: 0 for ag in agents}

    for item in all_msgs:
        if item.get("kind") != "call":
            continue
        call_block = item.get("call") if isinstance(item.get("call"), dict) else {}
        cli_name = str(call_block.get("cli") or "")
        if cli_name == "cursor":
            cli_name = "cursor-cli"
        elif cli_name == "plan":
            cli_name = "api"
        if not cli_name:
            continue
        st = cli_stats.setdefault(
            cli_name,
            {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        )
        st["calls_total"] += 1
        by_sender[item["from"]] = by_sender.get(item["from"], 0) + 1
        by_recipient[item["to"]] = by_recipient.get(item["to"], 0) + 1

        state = normalize_call_state(item.get("status"))
        if state == "done":
            st["done_calls"] += 1

        ts_epoch = _parse_iso_epoch(item.get("finished_at")) or _parse_iso_epoch(item.get("created_at"))
        if ts_epoch is not None:
            dt_date = datetime.fromtimestamp(ts_epoch).astimezone().date()
            if seven_days_ago <= dt_date <= today:
                st["calls_7d"] += 1
                by_recipient_7d[item["to"]] = by_recipient_7d.get(item["to"], 0) + 1

        model_key = str(call_block.get("model") or ("codex-local" if cli_name == "codex" else "unknown"))
        st["models"][model_key] = st["models"].get(model_key, 0) + 1

        tok = item.get("_tokens") if inbox_index else _parse_codex_tokens(item.get("stderr_tail"))
        if tok is not None:
            st["tokens_known_calls"] += 1
            st["known_tokens"] += tok

    agy_cache = _load_daily_tokens_cache(daily_cache_path)
    agy_live = _load_agy_live_quota(agy_daemon_dirs)
    if probe_codex:
        # 窗口到点或还没确认过时，在后台向 Codex 读一次。HTTP 请求立即返回，不阻塞浮层。
        codex_live = codex_probe.refresh_if_due(
            root,
            sessions_dir=codex_sessions_dir,
            now=moment,
            blocking=False,
        )
    else:
        session_live = _load_codex_live_quota(codex_sessions_dir)
        cache_live = codex_probe.read_cache(root)
        codex_live, _ = codex_probe.select_reading(session_live, cache_live, moment)
    avail_map = availability.check_all(
        root,
        live_quotas={"agy": agy_live, "codex": codex_live},
        now_dt=moment,
        background_command=True,
    )

    helper_list = _load_helper_models_summary(root, cli_stats["api"]["models"])
    api_status = (
        f"已接入 {len(helper_list)} 个 Helper 模型（直调 collab api 不计入 inbox）"
        if helper_list
        else "按本地调用留言统计（直调 collab api 不计入 inbox）"
    )
    channels = [
        {
            "id": "agy",
            "label": "Antigravity / Gemini",
            "quota_tracks": quota.builtin_tracks("agy", agy_live),
            "quota_5h_remaining_pct": agy_live.get("quota_5h_remaining_pct") if agy_live.get("available") else None,
            "quota_week_remaining_pct": agy_live.get("quota_week_remaining_pct") if agy_live.get("available") else None,
            "reset_at": agy_live.get("reset_at") if agy_live.get("available") else None,
            "quota_groups": agy_live.get("groups", []) if agy_live.get("available") else [],
            "quota_status": (
                f"实时连接本机 Antigravity Hub（{agy_live['selected_pool']}）"
                if agy_live.get("available") and agy_live.get("selected_pool")
                else ("实时连接本机 Antigravity Hub" if agy_live.get("available") else "Antigravity Hub 未运行或未提供实时额度")
            ),
            "today_tokens": agy_cache["today_tokens"],
            "cache_updated_at": agy_cache["updated_at"],
            "cache_available": agy_cache["available"],
            "cache_note": agy_cache["reason"] or "本地历史缓存",
            "inbox_calls_total": cli_stats["agy"]["calls_total"],
            "inbox_calls_7d": cli_stats["agy"]["calls_7d"],
            "models": cli_stats["agy"]["models"],
        },
        {
            "id": "codex",
            "label": "Codex CLI",
            "quota_tracks": quota.builtin_tracks("codex", codex_live),
            "quota_5h_remaining_pct": codex_live.get("quota_5h_remaining_pct") if codex_live.get("available") else None,
            "quota_week_remaining_pct": codex_live.get("quota_week_remaining_pct") if codex_live.get("available") else None,
            "reset_at": codex_live.get("reset_5h_at") if codex_live.get("available") else None,
            "reset_week_at": codex_live.get("reset_week_at") if codex_live.get("available") else None,
            "plan_type": codex_live.get("plan_type") if codex_live.get("available") else None,
            "today_tokens": codex_live.get("today_tokens"),
            "probing": bool(codex_live.get("probing")),
            "quota_status": (
                (
                    codex_live.get("quota_note")
                    or (
                        "已按刷新时间向 Codex 读取额度"
                        if codex_live.get("source") == "probe"
                        else f"实时读取 Codex 本地会话（{codex_live.get('plan_type') or 'local'}）"
                    )
                )
                if codex_live.get("available")
                else "按本地调用留言统计"
            ),
            "inbox_calls_total": cli_stats["codex"]["calls_total"],
            "inbox_calls_7d": cli_stats["codex"]["calls_7d"],
            "tokens_known_calls": cli_stats["codex"]["tokens_known_calls"],
            "known_tokens": cli_stats["codex"]["known_tokens"] if cli_stats["codex"]["tokens_known_calls"] > 0 else None,
            "models": cli_stats["codex"]["models"],
        },
        {
            "id": "api",
            "label": "API 通道 (OpenAI-compatible)",
            "quota_tracks": quota.builtin_tracks("none", {"status_note": api_status}),
            "quota_5h_remaining_pct": None,
            "quota_week_remaining_pct": None,
            "reset_at": None,
            "quota_status": api_status,
            "inbox_calls_total": cli_stats["api"]["calls_total"],
            "inbox_calls_7d": cli_stats["api"]["calls_7d"],
            "models": cli_stats["api"]["models"],
            "helper_models": helper_list,
            "helper_models_count": len(helper_list),
        },
    ]

    providers = {ch["id"]: ch for ch in channels}
    channels = []
    for agent, row in agents.items():
        provider = row["quota_provider"]
        if provider in ("agy", "codex"):
            channel = dict(providers[provider])
        else:
            if provider == "none":
                tracks = quota.builtin_tracks("none", None)
                quota_status = "无实时额度接口，按本地留言统计"
            else:
                tracks = quota.resolve_agent_quota(
                    root, agent, provider, now=moment, allow_command=True, background_command=True,
                )
                if tracks["last_error"]:
                    quota_status = f"额度探测失败：{tracks['last_error']}"
                elif tracks["stale"]:
                    quota_status = "额度快照已过期"
                elif tracks["available"]:
                    quota_status = tracks["status_note"] or "已读取额度快照"
                else:
                    quota_status = tracks["status_note"] or "暂无可用额度快照"
            channel = {
                "quota_5h_remaining_pct": None,
                "quota_week_remaining_pct": None,
                "reset_at": None,
                "quota_status": quota_status,
                "quota_tracks": tracks,
                "inbox_calls_total": by_recipient.get(agent, 0),
                "inbox_calls_7d": by_recipient_7d.get(agent, 0),
            }
            if provider != "none":
                channel.update(plan_type=tracks["plan_type"], quota_groups=[], probing=bool(tracks.get("probing")))
        if agent != provider:
            channel["inbox_calls_total"] = by_recipient.get(agent, 0)
            channel["inbox_calls_7d"] = by_recipient_7d.get(agent, 0)
        avail = avail_map.get(
            agent,
            {"available": True, "unavailable_reason": None, "available_at": None},
        )
        channel.update(
            id=agent,
            label=row["display_name"],
            short_name=row["short_name"],
            quota_provider=provider,
            enabled=row["enabled"],
            available=avail["available"],
            unavailable_reason=avail["unavailable_reason"],
            available_at=avail["available_at"],
        )
        channels.append(channel)
    if "api" not in agents:
        api_ch = dict(providers["api"])
        api_ch.update(available=True, unavailable_reason=None, available_at=None)
        channels.append(api_ch)

    return {
        "ok": True,
        "generated_at": schema.now_iso(),
        "timezone": datetime.now().astimezone().tzname() or "LOCAL",
        "channels": channels,
        "agy_daily_7d": agy_cache["days_7"],
        "distribution": {
            "by_from": by_sender,
            "by_to": by_recipient,
        },
    }
