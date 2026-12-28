"""Execution is local to the destination. SSH never launches the model or selects an executable."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import selectors
import signal
import subprocess
import time
import tempfile
from pathlib import Path

from collab import peer_guard
from collab.peer_actions import inspect_file
from collab.peer_cursor import invocation
from collab.peer_model import CURSOR, FILE, TASK, VIDEO, challenge, cursor_files, reference, require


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


def _task_answer(raw):
    # Never deliver intermediate text, tool transcripts, paths or diagnostics.
    answer = None
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        require(isinstance(event, dict), "Cursor 输出格式不符")
        if event.get("type") == "tool_call" or event.get("tool_call"):
            raise Interrupted("Cursor 尝试使用工具，已停止交付，请核对本轮用量")
        if event.get("type") == "result":
            require(answer is None, "Cursor 返回了多份结果")
            answer = _answer(line)
    require(answer, "没有最终答复")
    return answer


def _collect(child, cancelled, *, task=False):
    deadline = time.monotonic()+140
    out, err = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            for stream, buf in ((child.stdout, out), (child.stderr, err)):
                selector.register(stream, selectors.EVENT_READ, buf)
            while selector.get_map():
                if cancelled():
                    raise Stopped()
                if time.monotonic() >= deadline:
                    raise DeadlineReached("Cursor 运行超时，进程已停止，请核对用量和交付")
                for key, _ in selector.select(timeout=0.35):
                    chunk = os.read(key.fd, 8192)
                    if chunk:
                        key.data.extend(chunk)
                        if len(out)+len(err) > (512*1024 if task else 196608):
                            raise Interrupted("Cursor 输出过大，已中止并等待核对")
                    else:
                        selector.unregister(key.fileobj)
        if child.wait(timeout=3) != 0:
            _classify(bytes(err)+bytes(out))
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


def work_one(store, *, ask_fn=ask, task_fn=transform, stop=None):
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
        store.finish(ref, reason="执行器已停止，请核对 Cursor 用量", uncertain=True, stopped=True)
    except DeadlineReached as exc:
        store.finish(ref, reason=str(exc), uncertain=not plan.get("sender"))
    except Interrupted as exc:
        store.finish(ref, reason=str(exc) or "Cursor 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (OSError, subprocess.SubprocessError):
        if plan["action"] in VIDEO:
            store.finish(ref, reason="请核对接单设备的 FFmpeg、ffprobe 路径和可用空间")
        else:
            store.finish(ref, reason="Cursor 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (TypeError, ValueError, RecursionError, KeyError) as exc:
        if plan["action"] in VIDEO:
            # Include only local fixed diagnostics, never raw subprocess output.
            reason = ("视频处理失败，请检查隔离、编码工具和逐帧证据" if not isinstance(exc, ValueError)
                      else "视频处理失败 · " + str(exc).replace("\n", " ")[:125])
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
