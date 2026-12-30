"""Execution is local to the destination. SSH never launches the model or selects an executable."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import selectors
import signal
import subprocess
import sys
import time
import tempfile
from pathlib import Path

from collab import deliveries, peer_checks, peer_guard, peer_mac, peer_project
from collab.peer_actions import inspect_file
from collab.peer_cursor import invocation
from collab.peer_model import (AGY, CODEX, CURSOR, FILE, LINUX_PROJECT, MAC_TASKS, PROJECTS,
                               TASK, VIDEO, challenge, cursor_files, reference, require)


@contextlib.contextmanager
def exclusive(store, name):
    fd = os.open(store.path / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def execution_slot(store, *, probe=False):
    """One active run across the peer worker and owner service for this root.

    executor.lock marks a live daemon and is held even when it is idle. This
    shorter lock starts before claim, so a busy worker never consumes a job.
    """
    from collab.peer_store import _safe
    name = "execution.lock"
    if not probe:
        store.path.mkdir(mode=0o700, exist_ok=True)
    try:
        _safe(store.path, True)
        if probe:
            _safe(store.path / name, False)
    except FileNotFoundError:
        if not probe:
            raise
        yield True
        return
    with exclusive(store, name) as held:
        _safe(store.path / name, False)
        yield held


def cursor_binary():
    # Never accept an executable, arguments, model, cwd or a prompt from the peer.
    for path in (Path.home()/".local/bin/cursor-agent", Path("/usr/local/bin/cursor-agent"),
                 Path("/opt/homebrew/bin/cursor-agent")):
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


class Interrupted(Exception):
    pass


class DeadlineReached(Interrupted):
    """Only raised out of _collect after its finally block reaps the owned process."""


class Stopped(Interrupted):
    """The running child is reaped in _collect before this reaches the worker."""


def _stop(child):
    if child.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)


def _answer(raw):
    # Only a normalized, independently verifiable numeric answer may leave this device.
    result = json.loads(raw)
    require(isinstance(result, dict) and not result.get("is_error") and result.get("type") == "result"
            and isinstance(result.get("result"), str), "Cursor 未返回可校验的答案")
    return result["result"].strip()


class SetupFailure(Exception):
    """Messages in this type are fixed local strings, never raw CLI output."""


def _classify(stderr):
    # Avoid putting CLI output, credentials, host paths or model transcripts in the mailbox.
    message = stderr.lower()
    if b"workspace trust required" in message:
        raise SetupFailure("Cursor 未确认空白样题目录，未发起模型请求")
    if b"sandbox failed to start" in message or b"sandbox mode is enabled but not available" in message:
        raise SetupFailure("Cursor 内置沙箱未就绪，未启动样题")
    if b"bwrap:" in message:
        raise SetupFailure("只读隔离环境未能启动，已停止")
    if b"not logged in" in message or b"authentication required" in message:
        raise SetupFailure("请在接单设备重新登录 Cursor")
    if any(m in message for m in (b"rate limit", b"quota", b"usage limit")):
        raise Interrupted("Cursor 报告用量限制，请核对额度")
    if any(m in message for m in (b"connection", b"network", b"timed out", b"unavailable", b"getaddrinfo")):
        raise Interrupted("Cursor 网络请求未完成，请在接单设备核对")
    raise Interrupted()


def _tool_event(value):
    """CLI families also report tools in nested assistant content or step events."""
    if isinstance(value, list):
        return any(_tool_event(item) for item in value)
    if not isinstance(value, dict):
        return False
    blocked = ("tool", "tool_call", "tool_use", "tool_result", "function_call", "command_execution", "mcp_tool_call")
    return (any(value.get(key) in blocked for key in ("type", "event", "step_type"))
            or bool(value.get("tool_call")) or any(_tool_event(item) for item in value.values()))


def _task_answer(raw):
    # Never deliver intermediate text, tool transcripts, paths or diagnostics.
    answer = None
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line, object_pairs_hook=deliveries._unique_fields)
        require(isinstance(event, dict), "Cursor 输出格式不符")
        if _tool_event(event):
            raise Interrupted("Cursor 尝试使用工具，已停止交付，请核对本轮用量")
        if event.get("type") == "result":
            require(answer is None, "Cursor 返回了多份结果")
            answer = _answer(line)
    require(answer, "没有最终答复")
    return answer


def _collect(child, cancelled, *, task=False, project=None):
    deadline = time.monotonic() + (180 if project else 140)
    out, err = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            for stream, buf in ((child.stdout, out), (child.stderr, err)):
                selector.register(stream, selectors.EVENT_READ, buf)
            while selector.get_map():
                if cancelled():
                    raise Stopped()
                if time.monotonic() >= deadline:
                    raise DeadlineReached("Agent 运行超时，进程已停止，请核对用量和交付" if project else
                                          "Cursor 运行超时，进程已停止，请核对用量和交付")
                for key, _ in selector.select(timeout=0.35):
                    chunk = os.read(key.fd, 8192)
                    if chunk:
                        key.data.extend(chunk)
                        if len(out)+len(err) > (1024*1024 if project else 512*1024 if task else 196608):
                            raise Interrupted("Agent 输出过大，已中止并等待核对" if project else
                                              "Cursor 输出过大，已中止并等待核对")
                    else:
                        selector.unregister(key.fileobj)
        status = child.wait(timeout=3)
        if project == CODEX:
            # Record only aggregate event counts, never a transcript, provider ID or diagnostic text.
            with contextlib.suppress(OSError, ValueError, RecursionError):
                print(_codex_diagnostics(status, out), file=sys.stderr, flush=True)
        if status != 0:
            if project:
                _project_error(bytes(err)+bytes(out))
            _classify(bytes(err)+bytes(out))
        if project:
            try:
                return _project_answer(project, bytes(out))
            except (ValueError, TypeError, KeyError, RecursionError):
                # Exit status was zero. Never classify a parser rejection from words
                # that may appear in a successful answer or a nonfatal CLI warning.
                raise SetupFailure("Agent 已退出，事件流缺少有效的最终答复或出现不允许的操作，未交付") from None
        return _task_answer(bytes(out)) if task else _answer(bytes(out))
    finally:
        _stop(child)
        child.stdout.close()
        child.stderr.close()


def ask(store, plan, cancelled):
    require(store.node["cursor"] and plan["action"] == CURSOR, "本机未启用 Cursor")
    program = cursor_binary()
    if not program:
        raise SetupFailure("本机未找到 Cursor CLI")
    prompt, _ = challenge(plan)
    with invocation(program, prompt) as (args, env, cwd):
        if cancelled():
            raise Stopped()
        child = subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return cursor_files(plan, _collect(child, cancelled))


def transform(store, plan, content, cancelled):
    from collab import peer_tasks
    require(store.node["cursor"] and plan["action"] == TASK, "本机未启用自定义 Cursor 任务")
    program = cursor_binary()
    if not program:
        raise SetupFailure("本机未找到 Cursor CLI")
    with invocation(program, None) as (args, env, cwd), tempfile.TemporaryFile() as input_file:
        # Keep the request out of process listings. The approved text is the only input.
        input_file.write(peer_tasks.instruction(content).encode("utf-8"))
        input_file.seek(0)
        if cancelled():
            raise Stopped()
        child = subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True, stdin=input_file,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        answer = _collect(child, cancelled, task=True)
    return peer_tasks.output(plan, content, peer_tasks.normalized(content, answer))


def model_available(store, action):
    """Check the fixed CLI installation only. Callers must verify membership."""
    try:
        if action in MAC_TASKS:
            return bool(peer_mac.binary(action))
        if action == LINUX_PROJECT:
            from collab import peer_cursor
            if not (sys.platform.startswith("linux") and store.node["cursor"] and os.access(peer_cursor.BWRAP, os.X_OK)):
                return False
            program = cursor_binary()
            if not program:
                return False
            # Match peer_cursor._linux before offering the action, without
            # opening a sign-in file or starting the installed executable.
            tool = Path(program).resolve(strict=True)
            versions = (Path.home()/".local/share/cursor-agent/versions").resolve()
            return (tool.name == "cursor-agent" and tool.parent.parent == versions
                    and (tool.parent/"node").is_file())
        return False
    except (AttributeError, OSError, ValueError, RuntimeError):
        return False


def supports(store, action):
    """Only local configuration can make a named executor available."""
    try:
        if action in MAC_TASKS:
            if not peer_mac.available(store, action):
                return False
        elif action == LINUX_PROJECT:
            from collab import projects, registry
            if not (model_available(store, action) and registry.read(store.root).get("cursor-cli", {}).get("enabled")):
                return False
            projects.require_collaborators(store.root, store.node["project"], "cursor-cli")
            with peer_checks._stdin():
                pass
        else:
            return False
        for suite in ("unittest", "node"):
            peer_checks._runtime(suite)
        return True
    except (AttributeError, OSError, ValueError, RuntimeError):
        return False


def _project_error(raw):
    text = raw.lower()
    if any(key in text for key in (b"not logged in", b"not signed in", b"authentication required")):
        raise SetupFailure("接单 Agent 需要在本机完成登录")
    if any(key in text for key in (b"unavailable model", b"unknown model", b"invalid model")):
        raise SetupFailure("本机未提供指定模型，未切换到其他模型")
    if any(key in text for key in (b"quota", b"rate limit", b"usage limit")):
        raise Interrupted("接单 Agent 报告用量限制，不会自动重试")
    if any(key in text for key in (b"unexpected argument", b"unknown flag", b"unknown option", b"invalid option")):
        raise SetupFailure("本机 Agent 版本与隔离参数不兼容，未切换执行器")
    if any(key in text for key in (b"connection", b"timed out", b"network", b"getaddrinfo", b"dns lookup")):
        raise Interrupted("接单 Agent 网络请求未完成，请在接单设备核对，未自动重试")
    if b"bwrap:" in text or b"sandbox-exec:" in text or b"operation not permitted" in text:
        raise SetupFailure("本机无法建立模型隔离，未转为普通执行")
    raise Interrupted("Agent 未正常返回，请在接单端核实登录、网络和用量")


def _codex_diagnostics(status, raw):
    counts = dict(warnings=0, errors=0, messages=0, completed=0, failed=0, other_items=0, invalid=0)
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            counts["invalid"] += 1
            continue
        if not isinstance(obj, dict):
            counts["invalid"] += 1
            continue
        kind = obj.get("type")
        if kind == "item.completed":
            item = obj.get("item")
            name = item.get("type") if isinstance(item, dict) else None
            if name == "error":
                counts["warnings" if item.get("severity") == "warning" else "errors"] += 1
            elif name == "agent_message":
                counts["messages"] += 1
            elif name not in ("reasoning", "todo_list"):
                counts["other_items"] += 1
        elif kind == "turn.completed":
            counts["completed"] += 1
        elif kind in ("turn.failed", "turn.cancelled"):
            counts["failed"] += 1
        elif kind == "error":
            counts["errors"] += 1
    return "[collab-peer] codex exit=%d " % status + " ".join(f"{k}={v}" for k,v in counts.items())


def _project_answer(action, raw):
    """Take one provider final message only. Never transmit diagnostic or reasoning events."""
    if action not in (CODEX, AGY):
        return _task_answer(raw)
    answer = None
    complete = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        obj = json.loads(line, object_pairs_hook=deliveries._unique_fields)
        require(isinstance(obj, dict) and not _tool_event(obj))
        if action == CODEX:
            kind = obj.get("type")
            require(not complete and kind not in ("turn.failed", "turn.cancelled"))
            if kind in ("item.started", "item.completed", "item.updated"):
                item = obj.get("item")
                require(isinstance(item, dict))
                # Codex CLI can emit a nonfatal diagnostic as an error item before
                # turn.started, followed by a valid final answer and turn.completed.
                if item.get("type") == "error" and item.get("severity") == "warning":
                    continue
                require(item.get("type") in ("agent_message", "reasoning", "todo_list"))
                if item["type"] == "agent_message" and kind == "item.completed":
                    if item.get("phase") == "commentary":
                        continue
                    require(item.get("phase") in (None, "final_answer") and answer is None)
                    answer = item.get("text")
            if kind == "turn.completed":
                complete = True
        else:
            event = obj.get("event")
            if event == "step_update":
                update = obj.get("step_update")
                require(isinstance(update, dict) and update.get("step_type") != "tool" and not update.get("tool_info"))
            if event == "result":
                result = obj.get("result")
                require(not complete and isinstance(result, dict) and result.get("status") == "SUCCESS"
                        and not result.get("denied_actions"))
                answer = result.get("response")
                complete = True
    require(complete and isinstance(answer, str) and answer.strip())
    return answer


def project_answer(store, plan, content, cancelled):
    action = plan["action"]
    if not supports(store, action):
        raise SetupFailure("本机 Agent 未启用、已离开项目或隔离测试环境未就绪")
    return _restricted_answer(action, peer_project.instruction(content), cancelled)


def _restricted_answer(action, prompt, cancelled):
    """A single model call using only the existing sandbox and stdin protocol."""
    require(action in PROJECTS, "未登记的执行动作")
    with contextlib.ExitStack() as stack:
        if action == LINUX_PROJECT:
            args, env, cwd = stack.enter_context(invocation(cursor_binary(), None))
        else:
            base, flags, env, cwd = stack.enter_context(peer_mac.invocation(action))
            args = [*base, *flags]
        if action == AGY:
            # One documented stdin event, not a free-form prompt in argv.
            prompt = json.dumps({"event":"user", "message":{"content":prompt}}, ensure_ascii=False)+"\n"
        stream = stack.enter_context(tempfile.TemporaryFile())
        stream.write(prompt.encode())
        stream.seek(0)
        if cancelled():
            raise Stopped()
        child = subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True, stdin=stream,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return _collect(child, cancelled, project=action)


def work_one(store, *, ask_fn=ask, task_fn=transform, project_fn=None, stop=None):
    with execution_slot(store) as held:
        if not held:
            return False
        return _work_one(store, ask_fn, task_fn, project_fn, stop)


def _work_one(store, ask_fn, task_fn, project_fn, stop):
    job = store.claim()
    if not job:
        return False
    plan, content = job
    ref = reference(plan)
    def cancelled():
        return (stop is not None and stop.is_set()) or store.cancelled(ref)

    try:
        if plan["action"] == FILE:
            files = inspect_file(content)
        elif plan["action"] in PROJECTS:
            answer = (project_fn or project_answer)(store, plan, content, cancelled)
            if cancelled():
                raise Stopped()
            try:
                changes = peer_project.parse_answer(peer_project.parse(content), answer)
            except peer_guard.SensitiveContent:
                raise
            except (ValueError, TypeError, RecursionError):
                raise SetupFailure("模型返回的改动无效，请核对 JSON、文件内容和可改动范围，未运行测试") from None
            try:
                results = peer_checks.run(content, changes, cancelled)
            except InterruptedError:
                raise Stopped() from None
            except (OSError, ValueError, subprocess.SubprocessError):
                raise SetupFailure("测试环境准备或完整性检查失败，请核对本机隔离条件") from None
            if cancelled():
                raise Stopped()
            files = peer_project.output(plan, content, changes, results)
            peer_project.save(store, plan, content, files)
        elif plan["action"] == TASK:
            from collab import peer_tasks, peer_copy
            files = task_fn(store, plan, content, cancelled)
            peer_tasks.verify(plan, content, files)
            if cancelled():
                raise Stopped()
            peer_copy.materialize(store.path, plan["run_id"], *peer_tasks.copies(content, files))
        elif plan["action"] in VIDEO:
            from collab import peer_video
            files = peer_video.execute(store, plan, content, lambda: not cancelled())
        else:
            files = ask_fn(store, plan, cancelled)
        store.finish(ref, files=files)
    except peer_guard.SensitiveContent:
        store.finish(ref, reason="交付含疑似凭证，已拦截，未写入副本或发送")
    except SetupFailure as exc:
        store.finish(ref, reason=str(exc))
    except Stopped:
        # Distinguish a requested cancellation from just shutting down the local HUD.
        store.finish(ref, reason="执行器已停止，请核对模型用量", uncertain=True, stopped=True)
    except DeadlineReached as exc:
        store.finish(ref, reason=str(exc), uncertain=not plan.get("sender"))
    except Interrupted as exc:
        store.finish(ref, reason=str(exc) or "Agent 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (OSError, subprocess.SubprocessError):
        if plan["action"] in VIDEO:
            store.finish(ref, reason="请核对接单设备的 FFmpeg、ffprobe 路径和可用空间")
        else:
            store.finish(ref, reason="Agent 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (TypeError, ValueError, RecursionError, KeyError) as exc:
        if plan["action"] in VIDEO:
            # Include only local fixed diagnostics, never raw subprocess output.
            reason = ("视频处理失败，请检查隔离、编码工具和逐帧证据" if not isinstance(exc, ValueError)
                      else "视频处理失败 · " + str(exc).replace("\n", " ")[:125])
        elif plan["action"] in PROJECTS:
            reason = "无法完成项目交付，请核对模型输出、可改路径、测试环境和包大小"
        elif plan["action"] == TASK:
            reason = "未能保存独立副本，请核对 Cursor 最终回复、交付长度和本机目录"
        else:
            reason = "执行失败或结果与样题不符，请检查执行端"
        store.finish(ref, reason=reason)
    return True


def executor(store, stop):
    with exclusive(store, "executor.lock") as held:
        if not held:
            raise ValueError("本机已有执行器")
        store.recover()
        while not stop.is_set():
            if not work_one(store, stop=stop):
                stop.wait(0.8)
