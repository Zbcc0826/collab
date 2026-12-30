"""One pinned SSH stream carries both directions. No listening TCP port or reverse login."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from collab import peer_direct, peer_guard, peer_vault
from collab.peer_model import CURSOR, FILE, TASK, VIDEO, decode, encode, exact, identifier, pack, require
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
    # A v1 endpoint ignores the static marker. No new CLI option or first-packet
    # field can reach an old parser.
    marker = " COLLAB_DIRECT_V2=1" if action == "serve" else ""
    fixed = f'cd "$HOME/{directory}" && export COLLAB_ROOT="$PWD"{marker} && exec /usr/bin/python3 -B bin/collab peer {action}'
    if action == "serve":
        fixed += " --peer " + identifier(peer)
    return ["/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oForwardX11=no", "-oPermitLocalCommand=no",
            "-oControlPath=none", "-oConnectTimeout=8", "-oServerAliveInterval=8", "-oServerAliveCountMax=2",
            "--", host, fixed]


def enroll(store):
    """SSH bootstrap establishes transport only. Grants follow a separate native decision."""
    raw = sys.stdin.buffer.readline(4097)
    require(len(raw) <= 4096 and raw.endswith(b"\n"), "配对参数不完整")
    try:
        message = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("配对格式无效") from None
    exact(message, "version target origin uid key label")
    require(message["version"] == 2 and message["target"] == store.id and message["uid"] == store.node["uid"],
            "远端节点或项目不符")
    store._register(message["origin"], message["label"], decode(message["key"], 32))
    return store.identity()


def pair(store, host, directory, expected, send_cursor=False, receive_cursor=False, *,
         send_task=False, receive_task=False, video=False):
    store.active()
    identifier(expected)
    require(expected != store.id, "不能与本机配对")
    require(not (receive_cursor or receive_task) or store.node["cursor"], "本机未启用 Cursor")
    with store.tx(False) as db:
        old = db.execute("SELECT * FROM links WHERE id=?", (expected,)).fetchone()
    peer_guard.inspect(store.node["label"], "设备名称")
    key = secrets.token_bytes(32)
    fixed = (list(VIDEO) if video else []) + [FILE]
    send = ([TASK] if send_task else []) + fixed + ([CURSOR] if send_cursor else [])
    receive = ([TASK] if receive_task else []) + fixed + ([CURSOR] if receive_cursor else [])
    from collab import peer_consent
    if old:
        require((old["host"], old["remote_dir"]) == (host, directory), "设备地址已变更，无法复用")
        return peer_consent.request(store, expected, "pair", dict(send=send, receive=receive))
    message = dict(version=2, target=expected, origin=store.id, uid=store.node["uid"], key=encode(key),
                   label=store.node["label"])
    try:
        response = subprocess.run(ssh_command(host, directory, "enroll"), input=(pack(message)+"\n").encode(),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=18)
    except subprocess.TimeoutExpired:
        raise ValueError("SSH 配对超时，请核对两端登记情况") from None
    require(not response.returncode and len(response.stdout) <= 4096, "配对失败，请检查 SSH、目标节点、项目和已授权动作")
    identity = json.loads(response.stdout)
    exact(identity, "id label project uid")
    require(identity["id"] == expected and identity["uid"] == store.node["uid"], "远端登记结果不符")
    store._register(expected, identity["label"], key, host, directory)
    return peer_consent.request(store, expected, "pair", dict(send=send, receive=receive))


def exchange(store, peer, wire, *, initiator, stop=None, once=False, direct=False):
    wire.handshake(store.id, peer, store.pair_key(peer), initiator=initiator)
    with contextlib.closing(peer_direct.Session(store, peer, initiator=initiator, direct=direct)) as session:
        if initiator:
            while not stop.is_set():
                offered = session.outgoing()
                wire.send(offered)
                returned = wire.recv()
                changed = session.incoming(returned)
                if not (changed or offered["seq"] or returned["seq"]):
                    if once:
                        return
                    stop.wait(1.5)
        else:
            while True:
                session.incoming(wire.recv())
                wire.send(session.outgoing())


def serve(store, peer):
    # A shell on the remote system can launch this endpoint, but the endpoint still requires
    # the enrolled peer key. A different incoming stream never inherits authorization.
    identifier(peer)
    with exclusive(store, "in-"+peer) as held:
        require(held, "此设备已有会话")
        try:
            exchange(store, peer, Wire(sys.stdin.buffer, sys.stdout.buffer), initiator=False,
                     direct=os.environ.get("COLLAB_DIRECT_V2") == "1")
        finally:
            store.status(peer, "等待对端重新连接")


def dial(store, peer, stop, *, once=False, track=None):
    """track: 可选回调，SSH 子进程启动后以 proc 调用、结束后以 None 调用，供运行时在撤权或关闭时收回。"""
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
                    if track:
                        track(proc)
                    try:
                        exchange(store, peer, Wire(proc.stdout, proc.stdin, timeout=18),
                                 initiator=True, stop=stop, once=once)
                    finally:
                        proc.stdin.close()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        if track:
                            track(None)
                store.status(peer, "等待重新连接")
                return
            except (OSError, ValueError, EOFError, sqlite3.Error) as exc:
                if isinstance(exc, WireError) and exc.code in ("auth", "version", "protocol"):
                    reason = "身份或协议不匹配，已停止传输"
                elif isinstance(exc, peer_vault.VaultError):
                    reason = "设备密钥不可用，请核对登录状态与系统凭据库"
                elif isinstance(exc, peer_guard.SensitiveContent):
                    reason = "旧队列包含疑似凭据，传输已暂停"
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


# 出站路由表的轮询间隔（秒）。每轮只做一次只读查询，不写库；配对和撤权发生在其他 CLI 进程，只能靠轮询发现。
SCAN_SECONDS = 3.0
# 关闭时先给拨号线程的宽限期（秒），让会话按协议正常收尾，超时后再终止本运行时持有的 SSH 子进程。
GRACE_SECONDS = 1.0
OUTBOUND = "SELECT id FROM links WHERE host IS NOT NULL AND enabled=1"
FAILED = "本机服务不可用或授权已撤销"


def _signal(proc, force=False):
    """只向本运行时创建并仍未回收的子进程发信号；不按名称或进程组查杀，不波及其他进程。"""
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(OSError):
            if force:
                proc.kill()
            else:
                proc.terminate()


class _Route:
    """单个出站目标：专属停止信号、唯一拨号线程和当前持有的 SSH 子进程。"""

    def __init__(self, peer):
        self.peer = peer
        self.stop = threading.Event()
        self.thread = None
        self.proc = None
        self._lock = threading.Lock()

    def track(self, proc):
        # 由拨号线程调用；若停止信号先到，立即终止刚启动的子进程，避免握手阻塞到超时。
        with self._lock:
            self.proc = proc
            late = proc is not None and self.stop.is_set()
        if late:
            _signal(proc)

    def halt(self, terminate=True, force=False):
        self.stop.set()
        if terminate:
            with self._lock:
                proc = self.proc
            # 终止 SSH 会让阻塞中的 wire.recv 立即读到 EOF，拨号线程随即退出。
            _signal(proc, force)


class Runtime:
    """Starts only for a node explicitly initialized by the local owner."""

    def __init__(self, root, scan=SCAN_SECONDS):
        self.store = Store(root)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.scan = scan
        self.threads = []
        # peer id -> _Route；同一目标在本进程内最多一条存活拨号线程，跨进程由 out- 文件锁保证。
        self.routes = {}
        self._lock = threading.Lock()

    def _launch(self, fn, *args, stop=None, **kwargs):
        stop = stop or self.stop

        def supervise():
            while not stop.is_set():
                try:
                    fn(self.store, *args, stop, **kwargs)
                except (ValueError, OSError, sqlite3.Error):
                    if args and not self._note(args[0]):
                        return  # 已撤权：结束该路由，不再重试或写库
                    stop.wait(5)
                else:
                    return
        thread = threading.Thread(target=supervise, daemon=True)
        thread.start()
        return thread

    def _note(self, peer):
        """记录路由故障；只在错误文本变化时写库。链路已撤权或不存在时返回 False。"""
        try:
            link = self.store.link(peer)
        except ValueError:
            return False
        except (sqlite3.Error, OSError):
            return True
        if link["error"] != FAILED:
            with contextlib.suppress(sqlite3.Error, OSError, ValueError):
                self.store.status(peer, FAILED)
        return True

    def sync(self):
        """按 links 表增删出站路由：新增目标立即拨号，撤权或删除的目标停止并收回 SSH 子进程。"""
        with self.store.tx(False) as db:
            wanted = {row[0] for row in db.execute(OUTBOUND)}
        with self._lock:
            if self.stop.is_set():
                return
            for peer, route in list(self.routes.items()):
                if peer not in wanted:
                    route.halt()
                if not route.thread.is_alive():
                    del self.routes[peer]
            for peer in wanted:
                if peer not in self.routes:
                    route = _Route(peer)
                    route.thread = self._launch(dial, peer, stop=route.stop, track=route.track)
                    self.routes[peer] = route

    def refresh(self):
        """配对或撤权后可调用，立即重新核对路由，无需等待下一轮轮询。"""
        self.wake.set()

    def _watch(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.sync()
            except (sqlite3.Error, OSError, ValueError):
                pass  # 队列暂时不可读：保留现有路由，下一轮再核对
            self.wake.wait(self.scan)

    def start(self, *, desktop=False):
        self.threads.append(self._launch(executor))
        if desktop:
            from collab.peer_prompt import supervisor
            self.threads.append(self._launch(supervisor))
        self.sync()
        watcher = threading.Thread(target=self._watch, daemon=True)
        watcher.start()
        self.threads.append(watcher)

    def close(self):
        self.stop.set()
        self.wake.set()
        with self._lock:
            routes = list(self.routes.values())
        for route in routes:
            route.halt(terminate=False)
        deadline = time.monotonic() + 5
        grace = time.monotonic() + GRACE_SECONDS
        for route in routes:
            route.thread.join(max(0.0, grace - time.monotonic()))
        for route in routes:
            route.halt()
        for thread in self.threads + [route.thread for route in routes]:
            thread.join(max(0.0, deadline - time.monotonic()))
        for route in routes:
            route.halt(force=True)
        until = time.monotonic() + 1
        for route in routes:
            if route.thread.is_alive():
                route.thread.join(max(0.0, until - time.monotonic()))
