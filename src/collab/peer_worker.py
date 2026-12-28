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
from pathlib import Path

from collab.peer_actions import inspect_file
from collab.peer_cursor import invocation
from collab.peer_model import CURSOR, FILE, challenge, cursor_files, reference, require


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


def _collect(child, cancelled):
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
                    raise Interrupted("Cursor 运行超时，进程已停止，请核对用量和交付")
                for key, _ in selector.select(timeout=0.35):
                    chunk = os.read(key.fd, 8192)
                    if chunk:
                        key.data.extend(chunk)
                        if len(out)+len(err) > 196608:
                            raise Interrupted("Cursor 输出过大，已中止并等待核对")
                    else:
                        selector.unregister(key.fileobj)
        if child.wait(timeout=3) != 0:
            _classify(bytes(err)+bytes(out))
        return _answer(bytes(out))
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


def work_one(store, *, ask_fn=ask, stop=None):
    job = store.claim()
    if not job:
        return False
    plan, content = job
    ref = reference(plan)
    try:
        if plan["action"] == FILE:
            files = inspect_file(content)
        else:
            files = ask_fn(store, plan, lambda: (stop is not None and stop.is_set()) or store.cancelled(ref))
    except SetupFailure as exc:
        store.finish(ref, reason=str(exc))
    except Stopped:
        # Distinguish a requested cancellation from just shutting down the local HUD.
        store.finish(ref, reason="执行器已停止，请核对 Cursor 用量", uncertain=True, stopped=True)
    except Interrupted as exc:
        store.finish(ref, reason=str(exc) or "Cursor 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (OSError, subprocess.SubprocessError):
        # An interrupted model request might already have consumed quota.
        store.finish(ref, reason="Cursor 中断或未返回，请核对登录和额度，不会自动重试", uncertain=True)
    except (TypeError, ValueError, RecursionError):
        store.finish(ref, reason="执行失败或结果与样题不符，请检查执行端")
    else:
        store.finish(ref, files=files)
    return True


def executor(store, stop):
    with exclusive(store, "executor.lock") as held:
        if not held:
            raise ValueError("本机已有执行器")
        store.recover()
        while not stop.is_set():
            if not work_one(store, stop=stop):
                stop.wait(0.8)
