"""collab 收件箱变化检测与 5 分钟 → 4 小时自适应退避（pulse）。

设计契约：
- 只读采样（commit=False，供 HTTP /api/inbox-pulse 使用）绝不修改基线，避免打开浮层导致调度代理漏报。
- 提交采样（commit=True，供 CLI `collab pulse` 使用）在跨进程文件锁内读取基线、比较明细并原子落盘。
- 全局游标（"*"）与按收件人游标（agent 名）独立保存在 `<workspace_root>/.collab_pulse.json`。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from collab import projects, schema

STATE_FILENAME = ".collab_pulse.json"
LOCK_FILENAME = ".collab_pulse.lock"

# 六档退避阶梯（单位：秒）：初始 5 分钟，最长 4 小时
BACKOFF_STEPS: tuple[tuple[int, int], ...] = (
    (15 * 60, 5 * 60),       # idle < 15m   -> 5m (300s)
    (45 * 60, 15 * 60),      # < 45m        -> 15m (900s)
    (2 * 3600, 30 * 60),     # < 2h         -> 30m (1800s)
    (4 * 3600, 1 * 3600),    # < 4h         -> 1h (3600s)
    (8 * 3600, 2 * 3600),    # < 8h         -> 2h (7200s)
)
MAX_INTERVAL_SEC = 4 * 3600  # >= 8h        -> 4h (14400s)
MIN_INTERVAL_SEC = 5 * 60    # 初始/重置    -> 5m (300s)

WallClock = Callable[[], float]


def recommend_interval_sec(idle_sec: int) -> int:
    """根据无变化时长（秒）返回建议的下次检查间隔（秒）。"""
    safe_idle = max(0, int(idle_sec))
    for threshold, interval in BACKOFF_STEPS:
        if safe_idle < threshold:
            return interval
    return MAX_INTERVAL_SEC


def format_duration_zh(seconds: int) -> str:
    """将秒数格式化为简明中文时长。"""
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec} 秒"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins} 分钟" if rem_s == 0 else f"{mins} 分 {rem_s} 秒"
    hours, rem_m = divmod(mins, 60)
    return f"{hours} 小时" if rem_m == 0 else f"{hours} 小时 {rem_m} 分钟"


def _epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _scan_inbox(
    root: Path,
    agent: str | None,
    project: str | None = None,
    cached_header: Callable | None = None,
) -> tuple[dict[str, dict[str, Any]], int, int, list[str]]:
    """扫描收件箱并生成按相对路径索引的明细快照。

    返回 (entries, pending_calls, running_calls, errors)。
    若目标目录存在但不可读，会在 errors 中记录，调用方据此保留旧基线避免误报批量删除。
    """
    agents = schema.registry.read(root)
    if agent is not None and agent not in agents:
        raise ValueError(f"agent 只能是 {'、'.join(agents)}")
    if project is not None:
        projects.get_project(root, project)
    target_agents = (agent,) if agent else agents
    inbox_root = root / "inbox"
    entries: dict[str, dict[str, Any]] = {}
    pending_calls = 0
    running_calls = 0
    errors: list[str] = []

    if inbox_root.exists() and not inbox_root.is_dir():
        return entries, 0, 0, [f"inbox 不是目录：{inbox_root}"]
    if not inbox_root.exists():
        return entries, 0, 0, []

    for ag in target_agents:
        folder = inbox_root / ag
        if not folder.exists():
            continue
        try:
            paths = sorted(schema.registry.inbox_entries(folder))
        except OSError as exc:
            errors.append(f"无法读取收件箱 {folder}: {exc}")
            continue
        for path in paths:
            rel = f"{ag}/{path.name}"
            try:
                with schema.registry.public_file(path, "rb") as stream:
                    st = os.fstat(stream.fileno())
                    cached = cached_header(path, st) if cached_header else None
                    raw_bytes = stream.read() if cached is None else b""
            except OSError as exc:
                errors.append(f"无法读取留言 {rel}: {exc}")
                continue
            data: Any = None
            raw_id = path.stem
            kind = ""
            status: str | None = None
            subject = ""
            sender = ""
            recipient = ag
            msg_project = projects.DEFAULT_ID
            try:
                data = cached if cached is not None else json.loads(raw_bytes.decode("utf-8"))
                if isinstance(data, dict):
                    raw_id = str(data.get("id") or raw_id)
                    kind = str(data.get("kind") or "")
                    status = data.get("status") if isinstance(data.get("status"), str) else None
                    subject = str(data.get("subject") or "")[:80]
                    sender = str(data.get("from") or "")
                    recipient = str(data.get("to") or ag)
                    msg_project = projects.project_of(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                data = None
            msg_id = raw_id
            if project is not None and msg_project != project:
                continue
            if kind == "call":
                if status in (None, "", "open", "pending"):
                    pending_calls += 1
                elif status in ("starting", "running"):
                    running_calls += 1
            sha = cached["_pulse_sha"] if cached is not None else _semantic_sha16(data, raw_bytes)
            active_run_id = (
                data.get("active_run_id")
                if isinstance(data, dict) and isinstance(data.get("active_run_id"), str)
                else None
            )
            delivery_state = schema.project_delivery_state(data) if isinstance(data, dict) else "none"
            entries[rel] = {
                "id": msg_id,
                "project": msg_project,
                "kind": kind,
                "from": sender,
                "to": recipient,
                "status": status,
                "subject": subject,
                "active_run_id": active_run_id,
                "delivery_state": delivery_state,
                "mtime_ns": int(st.st_mtime_ns),
                "size": int(st.st_size),
                "sha16": sha,
            }
    return entries, pending_calls, running_calls, errors


def _semantic_sha16(data: Any, raw_bytes: bytes) -> str:
    """对 call 忽略已查收、回执投递态与日志路径改动，避免确认查收后重复发完成提醒。"""
    if isinstance(data, dict) and data.get("kind") == "call" and isinstance(data.get("runs"), list):
        norm = json.loads(json.dumps(data, ensure_ascii=False))
        cleaned_runs = []
        for row in norm.get("runs") or []:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            for ignored in ("acked_at", "acked_by", "report_id", "report_delivery_state", "runner_log_path"):
                item.pop(ignored, None)
            cleaned_runs.append(item)
        norm["runs"] = cleaned_runs
        encoded = json.dumps(norm, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]
    return hashlib.sha256(raw_bytes).hexdigest()[:16]


def _event_id(project: str, rel: str, chg_type: str, status: Any, sha16: str) -> str:
    raw = f"{project}:{rel}:{chg_type}:{status}:{sha16}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _diff_entries(
    old_entries: dict[str, dict[str, Any]],
    new_entries: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """对比两次快照，列出新增、删除、状态迁移与内容修改明细。"""
    changes: list[dict[str, Any]] = []
    for rel, cur in sorted(new_entries.items()):
        prev = old_entries.get(rel)
        proj = str(cur.get("project") or projects.DEFAULT_ID)
        sha16 = str(cur.get("sha16") or "")
        if prev is None:
            active_run_id = cur.get("active_run_id")
            if cur.get("delivery_state") == "awaiting_pickup" and active_run_id:
                ev_id = _event_id(proj, cur["id"], "entered_awaiting_pickup", active_run_id, "awaiting_pickup")
                changes.append({
                    "event_id": ev_id,
                    "type": "added",
                    "project": proj,
                    "path": rel,
                    "id": cur["id"],
                    "kind": cur["kind"],
                    "from": cur["from"],
                    "to": cur["to"],
                    "status": cur["status"],
                    "subject": cur["subject"],
                    "run_id": active_run_id,
                    "delivery_state": "awaiting_pickup",
                    "dedupe_key": f"{cur['id']}:{active_run_id}:entered_awaiting_pickup",
                })
            else:
                changes.append({
                    "event_id": _event_id(proj, rel, "added", cur.get("status"), sha16),
                    "type": "added",
                    "project": proj,
                    "path": rel,
                    "id": cur["id"],
                    "kind": cur["kind"],
                    "from": cur["from"],
                    "to": cur["to"],
                    "status": cur["status"],
                    "subject": cur["subject"],
                })
            continue
        if prev.get("status") != cur.get("status"):
            active_run_id = cur.get("active_run_id")
            if (
                cur.get("delivery_state") == "awaiting_pickup"
                and prev.get("delivery_state") != "awaiting_pickup"
                and active_run_id
            ):
                ev_id = _event_id(proj, cur["id"], "entered_awaiting_pickup", active_run_id, "awaiting_pickup")
                ev = {
                    "event_id": ev_id,
                    "type": "status_changed",
                    "project": proj,
                    "path": rel,
                    "id": cur["id"],
                    "kind": cur["kind"],
                    "from": cur["from"],
                    "to": cur["to"],
                    "old_status": prev.get("status"),
                    "status": cur.get("status"),
                    "subject": cur["subject"],
                    "run_id": active_run_id,
                    "delivery_state": "awaiting_pickup",
                    "dedupe_key": f"{cur['id']}:{active_run_id}:entered_awaiting_pickup",
                }
            else:
                ev = {
                    "event_id": _event_id(proj, rel, "status_changed", cur.get("status"), sha16),
                    "type": "status_changed",
                    "project": proj,
                    "path": rel,
                    "id": cur["id"],
                    "kind": cur["kind"],
                    "from": cur["from"],
                    "to": cur["to"],
                    "old_status": prev.get("status"),
                    "status": cur.get("status"),
                    "subject": cur["subject"],
                }
            changes.append(ev)
        elif (
            prev.get("sha16") != cur.get("sha16")
            or prev.get("mtime_ns") != cur.get("mtime_ns")
            or prev.get("size") != cur.get("size")
        ):
            if (
                prev.get("kind") == "call"
                and cur.get("kind") == "call"
                and prev.get("sha16") == sha16
                and prev.get("active_run_id") == cur.get("active_run_id")
            ):
                continue
            changes.append({
                "event_id": _event_id(proj, rel, "modified", cur.get("status"), sha16),
                "type": "modified",
                "project": proj,
                "path": rel,
                "id": cur["id"],
                "kind": cur["kind"],
                "from": cur["from"],
                "to": cur["to"],
                "status": cur.get("status"),
                "subject": cur["subject"],
            })
    for rel, prev in sorted(old_entries.items()):
        if rel not in new_entries:
            proj = str(prev.get("project") or projects.DEFAULT_ID)
            sha16 = str(prev.get("sha16") or "")
            changes.append({
                "event_id": _event_id(proj, rel, "removed", prev.get("status"), sha16),
                "type": "removed",
                "project": proj,
                "path": rel,
                "id": prev.get("id", ""),
                "kind": prev.get("kind", ""),
                "from": prev.get("from", ""),
                "to": prev.get("to", ""),
                "status": prev.get("status"),
                "subject": prev.get("subject", ""),
            })
    return changes


def _load_state_file(state_path: Path) -> tuple[dict[str, Any], bool]:
    """读取状态文件。返回 (state_dict, corrupted_flag)。"""
    if not state_path.exists():
        return {"v": 1, "cursors": {}}, False
    try:
        with schema.registry.public_file(state_path) as stream:
            data = json.load(stream)
        if isinstance(data, dict) and isinstance(data.get("cursors"), dict):
            return data, False
        return {"v": 1, "cursors": {}}, True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"v": 1, "cursors": {}}, True


def _write_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.parent / f".{state_path.name}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def check_pulse(
    root: Path,
    *,
    agent: str | None = None,
    project: str | None = None,
    commit: bool = True,
    now_fn: WallClock = time.time,
    cached_header: Callable | None = None,
) -> dict[str, Any]:
    """检测收件箱变化并计算自适应检查间隔。支持可选按 project 隔离游标。

    - commit=True：推进对应游标基线并持久化到 `<root>/.collab_pulse.json`（供调度 CLI 使用）。
    - commit=False：只读比较当前收件箱与已提交基线，不修改任何磁盘状态（供浮层 HTTP 接口使用）。
    """
    base_key = agent or "*"
    cursor_key = f"project:{project}:{base_key}" if project is not None else base_key
    state_path = root / STATE_FILENAME
    lock_path = root / LOCK_FILENAME
    now = float(now_fn())

    def _evaluate(state: dict[str, Any], corrupted: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
        # Only the read-only HUD can reuse inbox metadata. Never advance a baseline from a cache.
        entries, pending_calls, running_calls, scan_errors = _scan_inbox(
            root, agent, project=project, cached_header=None if commit else cached_header)
        cursors: dict[str, Any] = state.get("cursors") or {}
        prev_cursor = cursors.get(cursor_key)
        has_prev = isinstance(prev_cursor, dict) and isinstance(prev_cursor.get("entries"), dict)

        if scan_errors:
            # 采样不完整时保留旧基线，避免误报批量删除
            last_change_epoch = float(prev_cursor.get("last_change_epoch", now)) if has_prev else now
            idle_sec = max(0, int(now - last_change_epoch))
            next_interval = MIN_INTERVAL_SEC
            result = {
                "ok": False,
                "project": project,
                "cursor": cursor_key,
                "committed": False,
                "baseline_rebuilt": corrupted,
                "incomplete": True,
                "errors": scan_errors,
                "changed": False,
                "changes": [],
                "idle_sec": idle_sec,
                "idle_human": format_duration_zh(idle_sec),
                "next_interval_sec": next_interval,
                "next_interval_human": format_duration_zh(next_interval),
                "pending_calls": int(pending_calls),
                "running_calls": int(running_calls),
                "baseline_at": prev_cursor.get("checked_at") if has_prev else None,
                "checked_at": _epoch_to_iso(now),
                "message": f"收件箱采样不完整（保留旧基线）：{'; '.join(scan_errors)}",
            }
            return result, None

        if not has_prev:
            changes = _diff_entries({}, entries)
            changed = True
            idle_sec = 0
            last_change_epoch = now
            next_interval = MIN_INTERVAL_SEC
            rebuilt_note = "（状态文件损坏，基线已重建）" if corrupted else ""
            msg = (
                f"首次建立收件箱基线{rebuilt_note}，当前共 {len(entries)} 条留言"
                f"（待执行 {pending_calls}，执行中 {running_calls}），建议 {format_duration_zh(next_interval)} 后再次检查。"
            )
        else:
            changes = _diff_entries(prev_cursor["entries"], entries)
            changed = len(changes) > 0
            if changed:
                idle_sec = 0
                last_change_epoch = now
                next_interval = MIN_INTERVAL_SEC
                msg = (
                    f"检测到 {len(changes)} 处收件箱变化（待执行 {pending_calls}，执行中 {running_calls}），"
                    f"检查间隔已重置为 {format_duration_zh(next_interval)}。"
                )
            else:
                prev_change = float(prev_cursor.get("last_change_epoch", now))
                idle_sec = max(0, int(now - prev_change))
                last_change_epoch = min(prev_change, now)
                next_interval = recommend_interval_sec(idle_sec)
                msg = (
                    f"收件箱已无变化 {format_duration_zh(idle_sec)}"
                    f"（待执行 {pending_calls}，执行中 {running_calls}），"
                    f"建议将下次检查间隔调整为 {format_duration_zh(next_interval)}。"
                )

        new_state: dict[str, Any] | None = None
        if commit:
            updated_cursors = dict(cursors)
            updated_cursors[cursor_key] = {
                "checked_at": _epoch_to_iso(now),
                "last_change_at": _epoch_to_iso(last_change_epoch),
                "last_change_epoch": last_change_epoch,
                "entries": entries,
            }
            new_state = {"v": 1, "cursors": updated_cursors}

        result = {
            "ok": True,
            "project": project,
            "cursor": cursor_key,
            "committed": bool(commit),
            "baseline_rebuilt": bool(corrupted),
            "incomplete": False,
            "errors": [],
            "changed": bool(changed),
            "changes": changes,
            "idle_sec": int(idle_sec),
            "idle_human": format_duration_zh(idle_sec),
            "next_interval_sec": int(next_interval),
            "next_interval_human": format_duration_zh(next_interval),
            "pending_calls": int(pending_calls),
            "running_calls": int(running_calls),
            "baseline_at": prev_cursor.get("checked_at") if has_prev else None,
            "checked_at": _epoch_to_iso(now),
            "message": msg,
        }
        return result, new_state

    if not commit:
        state, corrupted = _load_state_file(state_path)
        result, _ = _evaluate(state, corrupted)
        return result

    root.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state, corrupted = _load_state_file(state_path)
            result, new_state = _evaluate(state, corrupted)
            if new_state is not None:
                _write_state_atomic(state_path, new_state)
            return result
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
