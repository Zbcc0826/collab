"""One pinned SSH stream carries both directions. No listening TCP port or reverse login."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from collab.peer_model import CURSOR, FILE, decode, encode, exact, identifier, pack, require
from collab.peer_store import Store
from collab.peer_wire import Wire, WireError
from collab.peer_worker import exclusive, executor


def ssh_command(host, directory, action, peer=None):
    require(isinstance(host, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,126}", host),
            "请指定已核对主机身份的 SSH 别名")
    require(isinstance(directory, str) and len(directory) < 180 and
            all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in directory.split("/")),
            "远端安装目录须为主目录下的相对路径，只允许英文字母、数字、下划线、点和短横线")
    require(action in ("enroll", "serve"), "不支持的远端动作")
    # SSH parses the command on the remote host. Only the above ASCII allow-list is interpolated.
    fixed = f'cd "$HOME/{directory}" && export COLLAB_ROOT="$PWD" && exec /usr/bin/python3 -B bin/collab peer {action}'
    if action == "serve":
        fixed += " --peer " + identifier(peer)
    return ["/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oForwardX11=no", "-oPermitLocalCommand=no",
            "-oControlPath=none", "-oConnectTimeout=8", "-oServerAliveInterval=8", "-oServerAliveCountMax=2",
            "--", host, fixed]


def enroll(store):
    """Owner-only bootstrap entered over a previously authenticated SSH login."""
    raw = sys.stdin.buffer.readline(4097)
    require(len(raw) <= 4096 and raw.endswith(b"\n"), "配对参数不完整")
    try:
        message = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("配对格式无效") from None
    exact(message, "version target origin uid key label send receive")
    require(message["version"] == 1 and message["target"] == store.id and message["uid"] == store.node["uid"],
            "远端节点或项目不符")
    store.pair(message["origin"], message["label"], decode(message["key"], 32),
               message["receive"], message["send"])
    return store.identity()


def pair(store, host, directory, expected, send_cursor=False, receive_cursor=False):
    store.active()
    identifier(expected)
    require(expected != store.id, "不能与本机配对")
    require(not receive_cursor or store.node["cursor"], "本机未启用 Cursor")
    with store.tx(False) as db:
        require(not db.execute("SELECT 1 FROM links WHERE id=?", (expected,)).fetchone(), "此节点已登记")
    key = secrets.token_bytes(32)
    send = [FILE] + ([CURSOR] if send_cursor else [])
    receive = [FILE] + ([CURSOR] if receive_cursor else [])
    message = dict(version=1, target=expected, origin=store.id, uid=store.node["uid"], key=encode(key),
                   label=store.node["label"], send=send, receive=receive)
    try:
        response = subprocess.run(ssh_command(host, directory, "enroll"), input=(pack(message)+"\n").encode(),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=18)
    except subprocess.TimeoutExpired:
        raise ValueError("SSH 配对超时，请核对两端登记情况") from None
    require(not response.returncode and len(response.stdout) <= 4096, "配对失败，请检查 SSH、目标节点、项目和已授权动作")
    identity = json.loads(response.stdout)
    exact(identity, "id label project uid")
    require(identity["id"] == expected and identity["uid"] == store.node["uid"], "远端登记结果不符")
    store.pair(expected, identity["label"], key, send, receive, host, directory)
    return identity


def exchange(store, peer, wire, *, initiator, stop=None, once=False):
    link = store.link(peer)
    wire.handshake(store.id, peer, link["secret"], initiator=initiator)
    if initiator:
        while not stop.is_set():
            offered = store.outgoing(peer)
            wire.send(offered)
            returned = wire.recv()
            changed = store.incoming(peer, returned)
            if once and not (changed or offered["seq"] or returned["seq"]):
                return
            if not changed and not (offered["seq"] or returned["seq"]):
                stop.wait(1.5)
    else:
        while True:
            packet = wire.recv()
            store.incoming(peer, packet)
            wire.send(store.outgoing(peer))


def serve(store, peer):
    # A shell on the remote system can launch this endpoint, but the endpoint still requires
    # the enrolled peer key. A different incoming stream never inherits authorization.
    identifier(peer)
    with exclusive(store, "in-"+peer) as held:
        require(held, "此设备已有会话")
        try:
            exchange(store, peer, Wire(sys.stdin.buffer, sys.stdout.buffer), initiator=False)
        finally:
            store.status(peer, "等待对端重新连接")


def dial(store, peer, stop, *, once=False):
    identifier(peer)
    with exclusive(store, "out-"+peer) as held:
        require(held, "该路由正由另一个进程维护")
        backoff = 1
        while not stop.is_set():
            link = store.link(peer)
            cmd = ssh_command(link["host"], link["remote_dir"], "serve", store.id)
            try:
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      bufsize=0, start_new_session=True) as proc:
                    try:
                        exchange(store, peer, Wire(proc.stdout, proc.stdin, timeout=18),
                                 initiator=True, stop=stop, once=once)
                    finally:
                        proc.stdin.close()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                store.status(peer, "等待重新连接")
                return
            except (OSError, ValueError, EOFError, sqlite3.Error) as exc:
                if isinstance(exc, WireError) and exc.code in ("auth", "version", "protocol"):
                    reason = "身份或协议不匹配，已停止传输"
                elif isinstance(exc, ValueError) and not isinstance(exc, WireError):
                    reason = "项目权限、事件或交付检查失败"
                else:
                    reason = "SSH 已断开，等待重连"
                store.status(peer, reason)
                if once:
                    raise ValueError(reason) from None
                if store.link(peer)["last_seen"] != link["last_seen"]:
                    backoff = 1
                stop.wait(backoff)
                backoff = min(20, backoff*2)


class Runtime:
    """Starts only for a node explicitly initialized by the local owner."""

    def __init__(self, root):
        self.store = Store(root)
        self.stop = threading.Event()
        self.threads = []

    def _launch(self, fn, *args):
        def supervise():
            while not self.stop.is_set():
                try:
                    fn(self.store, *args, self.stop)
                except (ValueError, OSError, sqlite3.Error):
                    if args:
                        with contextlib.suppress(sqlite3.Error, OSError, ValueError):
                            self.store.status(args[0], "本机服务不可用或授权已撤销")
                    self.stop.wait(5)
                else:
                    return
        thread = threading.Thread(target=supervise, daemon=True)
        thread.start()
        self.threads.append(thread)

    def start(self):
        self._launch(executor)
        with self.store.tx(False) as db:
            for row in db.execute("SELECT id FROM links WHERE host IS NOT NULL AND enabled=1"):
                self._launch(dial, row[0])

    def close(self):
        self.stop.set()
        deadline = time.monotonic() + 5
        for thread in self.threads:
            thread.join(max(0.0, deadline - time.monotonic()))
