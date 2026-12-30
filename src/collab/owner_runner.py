"""Single-attempt local execution for an already authenticated owner request.

The caller owns identity, authorization, idempotence, receipts and persistence.
There is intentionally no entry point for commands, providers or file paths.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

from collab import (deliveries, peer_checks, peer_guard, peer_mac, peer_project,
                    peer_store, peer_tasks, peer_worker, projects, registry, schema)
from collab.peer_model import ACTORS, LINUX_PROJECT, MAC_TASKS, PROJECTS, digest, pack, require

MAX_RESULT = 320 * 1024
PASSIVE = ("note", "append")
EXECUTE = ("question", "task")
_PATH = re.compile(
    r"(?i)(?:file:[/\\]|(?<![a-z0-9])[a-z]:[/\\]|\\\\[^\s\\]+\\|"
    r"(?:~[\w.-]*|\$(?:home|\{home\}|tmpdir)|%userprofile%)[/\\]|"
    r"/(?:Users|Volumes|private|home|root|var|tmp|etc|opt|usr|Library|Applications|System)(?:/|$)|"
    r"""(?:^|[\s"'=(\[{:：，])/(?![/\s*])[\w.-]+(?:/|[.]\w+\b))""",
    re.M,
)
_FAILURES = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RuntimeError)


class Reject(ValueError):
    """No model call was attempted."""


class Cancelled(RuntimeError):
    """Cancellation was observed. The caller must not retry the run."""


class Uncertain(RuntimeError):
    """The model may have been invoked. Never replay automatically."""

    def __init__(self, message, *, kind="unknown"):
        super().__init__(message)
        self.kind = kind


def _metadata(root, filename):
    # The normal registry reader initializes missing rows. Discovery must never
    # recreate a removed project or silently grant the default members access.
    with registry.public_file(registry.safe_path(root, filename), encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=deliveries._unique_fields)


def _members(root, project):
    projects._validate_project_id(project)
    data = _metadata(root, projects.FILENAME)
    require(isinstance(data, dict) and isinstance(data.get("projects"), list))
    rows = [r for r in data["projects"] if isinstance(r, dict) and r.get("id") == project]
    require(len(rows) == 1 and rows[0].get("archived", False) is False)
    members = rows[0].get("collaborators")
    require(isinstance(members, list) and all(isinstance(m, str) for m in members))
    records = _metadata(root, "agents.json")
    require(isinstance(records, list))
    agents = {}
    for row in records:
        registry.validate(root, row, existing=True)
        agent = row["id"]
        require(agent not in agents and agent != registry.LEGACY_CURSOR_ID)
        agents[agent] = row
    active = {a for a in members if a in agents and agents[a]["enabled"] is True}
    return agents, active, "scene" in rows[0]


def _local(root, project):
    # The execution adapter needs only the workspace, current membership and
    # local Cursor switch. It never needs a pair secret or a network route.
    root = Path(root).resolve(strict=True)
    cursor = True
    if sys.platform.startswith("linux") and peer_store.enabled(root):
        directory = root / peer_store.FOLDER
        database = directory / peer_store.DATABASE
        peer_store._safe(directory, True)
        peer_store._safe(database, False)
        # Opening a Store can migrate old queues. Capability discovery must
        # leave them untouched and must honor an existing local opt-out.
        with peer_store.connection_guard(database), contextlib.closing(
                sqlite3.connect(database.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            cursor = db.execute("SELECT cursor FROM node").fetchall() == [(1,)]
    return SimpleNamespace(root=root, path=root / peer_store.FOLDER, node=dict(project=project, cursor=cursor))


def _catalog(local, *, only=None, busy=False):
    project = local.node["project"]
    registry_rows, active, scene = _members(local.root, project)
    rows = {}
    if sys.platform == "darwin":
        actions = MAC_TASKS
    elif sys.platform.startswith("linux"):
        actions = (LINUX_PROJECT,)
    else:
        actions = ()
    for action in actions:
        agent = ACTORS[action]
        if only is not None and agent != only:
            continue
        # The two Mac Cursor variants are named executors of the registered
        # cursor-cli account. An explicit alias registration can narrow access.
        account = peer_mac.ACCOUNTS.get(action, agent)
        if account not in active or (agent in registry_rows and agent not in active):
            continue
        available = not scene and peer_worker.model_available(local, action)
        # A model alias can run under the shared CLI, but its inbox can
        # only be read by a separately registered, locked MCP identity.
        mailbox = agent in active
        if available or mailbox:
            rows[agent] = _target(project, agent, action, registry_rows[account], available, busy, mailbox=mailbox)
    for agent in sorted(active):
        if agent not in rows and only in (None, agent):
            rows[agent] = _target(project, agent, "", registry_rows[agent], False, False)
    return rows


def _target(project, agent, action, account, available, busy, *, mailbox=True):
    modes = ["note", *EXECUTE, "append"] if available else list(PASSIVE)
    if not mailbox:
        modes = list(EXECUTE)
    model = peer_mac.MODELS.get(action, "CLI 默认") if available else "仅留言"
    binding = dict(v=1, project=project, agent=agent, action=action, model=model, modes=modes,
                   account=account["id"], wake=account.get("wake_mode", registry.DEFAULT_WAKE_MODE))
    return dict(agent=agent, action=action, model=model, modes=modes,
                policy="owner-v2-" + digest(pack(binding).encode()), busy=bool(available and busy))


def targets(root: Path, project: str) -> list[dict]:
    """No discovery-time model invocation or login. An invalid scope exposes nothing."""
    try:
        local = _local(root, project)
        with peer_worker.execution_slot(local, probe=True) as free:
            busy = not free
        return list(_catalog(local, busy=busy).values())
    except _FAILURES:
        return []


def _binding(local, agent, action, mode):
    row = _catalog(local, only=agent).get(agent)
    require(row and row["action"] == action and mode in row["modes"])
    return row["policy"]


def _safe_text(value, maximum, *, empty=False):
    peer_tasks._text(value, maximum, empty=empty)
    peer_guard.inspect(value, "直发内容")
    normalized = unicodedata.normalize("NFKC", value)
    expanded = unquote(normalized).replace("\\/", "/")
    expanded = re.sub(r"\\(?:u00|x)2[fF]", "/", expanded)
    expanded = "".join(c for c in expanded if unicodedata.category(c) != "Cf")
    if _PATH.search(expanded):
        raise peer_guard.SensitiveContent("直发内容含本机路径")


def _input(mode, body, bundle):
    _safe_text(body, schema.INLINE_PROMPT_MAX)
    if bundle is None:
        return None
    require(mode == "task")
    task = peer_project.parse(bundle)
    require(task["prompt"] == body)
    _safe_text(task["criteria"], 2000)
    for text in (*task["files"].values(), *task["tests"].values()):
        _safe_text(text, peer_project.FILE_BYTES, empty=True)
    return task


def _instruction(mode, body):
    goal = "Answer this question read-only." if mode == "question" else "Produce the requested text only."
    return (goal + " Use only the input below. Do not use tools, files, commands, network, "
            "environment variables, private context or external data. Return only your final response "
            "in the requested language. Do not claim to have run tests, changed files or approved work.\n"
            + json.dumps({"message": body}, ensure_ascii=False))


def _result(answer, changes=None, results=None):
    _safe_text(answer, MAX_RESULT)
    response = dict(answer=answer, changes=changes, results=[] if results is None else results)
    raw = json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    require(len(raw) <= MAX_RESULT)
    peer_guard.inspect(raw, "直发结果")
    return response


def _test_changes(task, bundle, answer, cancelled):
    changes = peer_project.parse_answer(task, answer)
    for content in changes.values():
        if content is not None:
            _safe_text(content, peer_project.FILE_BYTES, empty=True)
    try:
        results = peer_checks.run(bundle, changes, cancelled)
    except InterruptedError:
        raise peer_worker.Stopped() from None
    passed = peer_project._results(task, results)
    count = sum(r["state"] == "passed" for r in results)
    summary = f"已生成 {len(changes)} 个文件的改动，{count}/{len(results)} 个测试入口通过。"
    if not passed:
        summary += "测试未全部通过，请核对报告。"
    return _result(summary, changes, results)


def run(root, project, agent, action, mode, body, bundle, cancelled):
    """Run once, with no delivery side effects and no automatic fallback."""
    attempted = False
    denial = "请核对项目成员、执行能力、输入内容和授权范围，本次未启动"
    try:
        require(action in PROJECTS and ACTORS[action] == agent and mode in EXECUTE and callable(cancelled))
        if cancelled():
            raise peer_worker.Stopped()
        local = _local(root, project)
        policy = _binding(local, agent, action, mode)
        task = _input(mode, body, bundle)
        with peer_worker.execution_slot(local) as free:
            if not free:
                denial = "执行器正在处理另一项任务，本次未启动"
                raise ValueError
            if task is not None and not peer_worker.supports(local, action):
                denial = "隔离测试环境未就绪，本次未启动"
                raise ValueError
            next_check = 0.0

            def stopped(*, force=False):
                nonlocal next_check
                if cancelled():
                    return True
                now = time.monotonic()
                if force or now >= next_check:
                    current = _local(root, project) if action == LINUX_PROJECT else local
                    require(_binding(current, agent, action, mode) == policy)
                    next_check = now + 0.5
                return False

            if stopped(force=True):
                raise peer_worker.Stopped()
            # The first callback from the adapter runs just before Popen.
            next_check = 0.0
            attempted = True
            if task is not None:
                plan = dict(agent=agent, action=action, sha256=digest(bundle))
                answer = peer_worker.project_answer(local, plan, bundle, stopped)
                if stopped(force=True):
                    raise peer_worker.Stopped()
                result = _test_changes(task, bundle, answer, stopped)
            else:
                answer = peer_worker._restricted_answer(action, _instruction(mode, body), stopped)
                result = _result(answer)
            if stopped(force=True):
                raise peer_worker.Stopped()
            return result
    except peer_guard.SensitiveContent:
        if attempted:
            raise Uncertain("结果含疑似敏感信息或本机路径，已拦截交付，未自动重试", kind="blocked") from None
        raise Reject("输入含疑似敏感信息或本机路径，本次未启动") from None
    except peer_worker.Stopped:
        raise Cancelled("执行已取消。已启动的模型可能消耗额度，未自动重试") from None
    except (peer_worker.DeadlineReached, subprocess.TimeoutExpired, TimeoutError):
        raise Uncertain("执行超时，请核对本轮用量和结果，未自动重试", kind="timeout") from None
    except Exception:
        # Never propagate CLI stderr, tool output, secrets, a local path, or raw
        # exceptions thrown by callbacks. A started model may have incurred cost.
        if attempted:
            raise Uncertain("本轮未取得可安全交付的结果，请核对用量和执行状态，未自动重试") from None
        raise Reject(denial) from None
