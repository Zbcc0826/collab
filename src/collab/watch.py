"""事件通知与用户显式开启的受控分发器（watch）。

安全边界：
- 默认纯被动通知（dispatch=False），绝不擅自拉起任何订阅制 CLI。
- 仅在用户显式启用 dispatch=True 时，按单并发排队执行 wake_mode == "dispatch" 的待办 call；
  默认仅放行只读任务，内置跳数上限（max_hops）、额度校验与连续错误熔断。
"""

from __future__ import annotations

import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from collab import adapters, availability, mail, projects, pulse, registry, runners, schema

MIN_INTERVAL_SEC = 5
DEFAULT_INTERVAL_SEC = 10
DEFAULT_MAX_HOPS = 3
DEFAULT_MAX_ERRORS = 3


def is_readonly_call(call: dict[str, Any], *, root: Path | None = None) -> bool:
    """判断一条 call 是否严格处于只读安全模式，且自动派发产出不得落在本工作区之外。"""
    if root is not None:
        raw_out = call.get("output_path")
        if isinstance(raw_out, str) and raw_out.strip():
            resolved_root = root.resolve()
            resolved_out = Path(raw_out).resolve()
            if resolved_out != resolved_root and resolved_root not in resolved_out.parents:
                return False
    cli = call.get("cli")
    if cli == "codex":
        return (call.get("sandbox") or "read-only") == "read-only"
    if cli in ("cursor", "cursor-cli"):
        return (call.get("mode") or "plan") in ("plan", "ask") and (call.get("sandbox") or "read-only") == "read-only"
    if cli == "agy":
        return call.get("mode") == "plan"
    if cli in ("api", "plan"):
        return True
    if root is not None and isinstance(cli, str):
        adapter = adapters.get_runner(root, cli)
        if adapter is not None:
            return bool(adapter.get("readonly")) and (call.get("sandbox") or "read-only") == "read-only"
    return False


def chain_depth(msg_id: str, by_id: dict[str, dict[str, Any]]) -> int:
    """沿目标引用/relates_to 向上追踪调用链深度（0 表示根任务，循环安全）。"""
    depth = 0
    cur = msg_id
    seen = {cur}
    for _ in range(32):
        msg = by_id.get(cur)
        if msg is None:
            break
        parent = mail._parent_id(msg)
        if not parent or parent not in by_id or parent in seen:
            break
        seen.add(parent)
        depth += 1
        cur = parent
    return depth


class EventDeduper:
    """有界 FIFO 事件去重器，避免重复通知同一 event_id。"""

    def __init__(self, max_size: int = 512) -> None:
        self.max_size = max(16, int(max_size))
        self._order: deque[str] = deque()
        self._seen: set[str] = set()

    def filter_new(self, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        fresh: list[dict[str, Any]] = []
        for chg in changes:
            eid = str(chg.get("event_id") or "")
            if not eid:
                fresh.append(chg)
                continue
            if eid in self._seen:
                continue
            if len(self._order) >= self.max_size:
                evicted = self._order.popleft()
                self._seen.discard(evicted)
            self._order.append(eid)
            self._seen.add(eid)
            fresh.append(chg)
        return fresh


def notify_macos(title: str, subtitle: str, body: str) -> None:
    """只通过 osascript 参数传递发送本机系统通知，不拼接 shell。"""
    script = "on run argv\n  display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)\nend run"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, title[:60], subtitle[:60], body[:140]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except OSError:
        pass


def _minimal_event(chg: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_id": chg.get("event_id"),
        "type": chg.get("type"),
        "project": chg.get("project"),
        "id": chg.get("id"),
        "kind": chg.get("kind"),
        "from": chg.get("from"),
        "to": chg.get("to"),
        "status": chg.get("status"),
    }


def watch_once(
    root: Path,
    *,
    project: str | None = None,
    agent: str | None = None,
    dispatch: bool = False,
    allow_writes: bool = False,
    max_hops: int = DEFAULT_MAX_HOPS,
    max_errors: int = DEFAULT_MAX_ERRORS,
    consecutive_errors: int = 0,
    deduper: EventDeduper | None = None,
    notify: bool = False,
    runner: runners.Runner | None = None,
    plan_complete: Callable[[str, str, int], str] | None = None,
) -> dict[str, Any]:
    """执行一次事件巡检；仅在 dispatch=True 时受控拉起允许唤醒的待办 call。"""
    if max_hops < 1 or max_errors < 1:
        raise ValueError("max_hops 与 max_errors 必须 >= 1")
    pulse_res = pulse.check_pulse(root, agent=agent, project=project, commit=True)
    raw_changes = list(pulse_res.get("changes") or [])
    new_changes = deduper.filter_new(raw_changes) if deduper is not None else raw_changes
    notifications = [_minimal_event(chg) for chg in new_changes]

    if notify and notifications:
        first = notifications[0]
        notify_macos(
            "Collab 收件箱更新",
            f"项目 {first.get('project') or 'default'}",
            f"{len(notifications)} 条新动态：{first.get('from')}→{first.get('to')} ({first.get('id')})",
        )

    dispatched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    cur_errors = max(0, int(consecutive_errors))
    circuit_open = bool(dispatch and cur_errors >= max_errors)

    if dispatch and not circuit_open:
        agents = registry.read(root)
        all_project_msgs = schema.list_messages(root, project=project)
        by_id = {str(m.get("id")): m for m in all_project_msgs}
        pending = schema.list_messages(
            root,
            to=agent,
            kind="call",
            status="pending",
            project=project,
        )
        proj_map = {p["id"]: p for p in projects.list_projects(root, include_archived=True)}
        avail_map = availability.check_all(root)

        for msg in pending:
            mid = str(msg.get("id"))
            msg_proj = projects.project_of(msg)
            proj_info = proj_map.get(msg_proj)
            if proj_info and proj_info.get("archived"):
                skipped.append({"id": mid, "to": msg.get("to"), "reason": "project_archived"})
                continue

            recipient = str(msg.get("to") or "")
            reg_row = agents.get(recipient)
            if not reg_row or not reg_row.get("enabled"):
                skipped.append({"id": mid, "to": recipient, "reason": "agent_disabled"})
                continue
            if reg_row.get("wake_mode", registry.DEFAULT_WAKE_MODE) != "dispatch":
                skipped.append({"id": mid, "to": recipient, "reason": "wake_mode_poll"})
                continue

            call_block = msg.get("call") if isinstance(msg.get("call"), dict) else {}
            if call_block.get("cli") is None:
                skipped.append({"id": mid, "to": recipient, "reason": "no_runner"})
                continue
            if schema.normalize_dispatch_mode(call_block.get("dispatch_mode")) == "manual":
                skipped.append({"id": mid, "to": recipient, "reason": "dispatch_mode_manual"})
                continue
            if not allow_writes and not is_readonly_call(call_block, root=root):
                skipped.append({"id": mid, "to": recipient, "reason": "write_requires_approval"})
                continue

            depth = chain_depth(mid, by_id)
            if depth >= max_hops:
                skipped.append({"id": mid, "to": recipient, "reason": "max_hops", "depth": depth})
                continue

            avail = avail_map.get(recipient)
            if avail is not None and not avail.get("available"):
                skipped.append({
                    "id": mid,
                    "to": recipient,
                    "reason": "unavailable",
                    "available_at": avail.get("available_at"),
                })
                continue

            try:
                res = runners.run_saved(
                    root,
                    mid,
                    runner=runner,
                    plan_complete=plan_complete,
                    reject_manual=True,
                )
            except runners.ManualDispatchError:
                skipped.append({"id": mid, "to": recipient, "reason": "dispatch_mode_manual"})
                continue
            except runners.AlreadyRunningError:
                skipped.append({"id": mid, "to": recipient, "reason": "already_running"})
                continue
            except RuntimeError as exc:
                msg_text = str(exc)
                cur_errors += 1
                dispatched.append({"id": mid, "to": recipient, "status": "error", "error": msg_text})
                if cur_errors >= max_errors:
                    circuit_open = True
                    break
                avail_map = availability.check_all(root)
                continue

            st = str(res.get("status") or "")
            dispatched.append({"id": mid, "to": recipient, "status": st})
            if st == "done":
                cur_errors = 0
            else:
                cur_errors += 1
                if cur_errors >= max_errors:
                    circuit_open = True
                    break
            avail_map = availability.check_all(root)

    return {
        "ok": bool(pulse_res.get("ok")),
        "project": project,
        "agent": agent,
        "dispatch": bool(dispatch),
        "notifications": notifications,
        "dispatched": dispatched,
        "skipped": skipped,
        "consecutive_errors": cur_errors,
        "circuit_open": circuit_open,
        "pulse": pulse_res,
    }


def watch_loop(
    root: Path,
    *,
    project: str | None = None,
    agent: str | None = None,
    dispatch: bool = False,
    allow_writes: bool = False,
    interval_sec: int = DEFAULT_INTERVAL_SEC,
    max_hops: int = DEFAULT_MAX_HOPS,
    max_errors: int = DEFAULT_MAX_ERRORS,
    notify: bool = False,
    once: bool = False,
    max_cycles: int | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    on_cycle: Callable[[dict[str, Any]], None] | None = None,
    runner: runners.Runner | None = None,
    plan_complete: Callable[[str, str, int], str] | None = None,
) -> list[dict[str, Any]]:
    """前台事件监听循环（once=True 或 max_cycles 控制运行轮次）。"""
    safe_interval = max(MIN_INTERVAL_SEC, int(interval_sec))
    deduper = EventDeduper()
    consecutive_errors = 0
    results: list[dict[str, Any]] = []
    cycles = 0
    try:
        while True:
            res = watch_once(
                root,
                project=project,
                agent=agent,
                dispatch=dispatch,
                allow_writes=allow_writes,
                max_hops=max_hops,
                max_errors=max_errors,
                consecutive_errors=consecutive_errors,
                deduper=deduper,
                notify=notify,
                runner=runner,
                plan_complete=plan_complete,
            )
            results.append(res)
            consecutive_errors = int(res.get("consecutive_errors") or 0)
            if on_cycle is not None:
                on_cycle(res)
            cycles += 1
            if once or res.get("circuit_open") or (max_cycles is not None and cycles >= max_cycles):
                break
            sleeper(safe_interval)
    except KeyboardInterrupt:
        pass
    return results
