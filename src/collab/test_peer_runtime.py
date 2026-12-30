"""运行中的出站路由：新增、撤权、故障隔离与关闭。只替换 SSH 启动命令，不连接任何实机。"""
from __future__ import annotations

import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from collab._test_vault import seed_pair
from collab import peer_link
from collab.peer_model import FILE
from collab.peer_store import Store

# 假 SSH 的导入路径：指向本副本的 src 目录。
SRC = str(Path(__file__).resolve().parents[1])
# 挂起型假 SSH：既不握手也不退出，模拟网络黑洞或卡死的远端。
HANG = "hang-host"


def until(condition, timeout=10.0, step=0.05):
    """轮询等待条件成立，超时返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return condition()


class RuntimeRoutes(unittest.TestCase):
    def setUp(self):
        from collab._test_vault import mock_vault
        mock_vault(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.a = self.node("a", "sender")
        self.b = self.node("b", "remote")
        self.c = self.node("c", "third")
        # host -> 远端工作区；HANG 不在表内，走挂起分支。
        self.remotes = {}
        self.dials = []
        self.lock = threading.Lock()
        launcher = patch.object(peer_link, "ssh_command", side_effect=self.fake_ssh)
        launcher.start()
        self.addCleanup(launcher.stop)
        self.runtime = peer_link.Runtime(self.a.root, scan=0.1)
        self.addCleanup(self.runtime.close)

    def node(self, folder, label):
        path = self.root / folder
        path.mkdir()
        uid = self.a.node["uid"] if folder != "a" else None
        return Store.init(path, label, "default", uid=uid)

    def link(self, other, host=None):
        """模拟运行中由另一个 CLI 进程完成配对：A 端登记 host，对端只登记入站。"""
        key = secrets.token_bytes(32)
        host = host or other.id
        # Match peer_link.pair: the remote has enrolled by the time the
        # watch thread can see a dialable outbound row. Publishing it earlier
        # could send a healthy route into the intentionally hung fixture.
        seed_pair(other, self.a.id, self.a.node["label"], key, [FILE], [FILE])
        if host != HANG:
            self.remotes[host] = str(other.root)
        seed_pair(self.a, other.id, other.node["label"], key, [FILE], [FILE], host, "preview")

    def fake_ssh(self, host, directory, action, peer):
        self.assertEqual((directory, action, peer), ("preview", "serve", self.a.id))
        with self.lock:
            self.dials.append(host)
        if host == HANG:
            return [sys.executable, "-B", "-c", "import time;time.sleep(60)"]
        return [sys.executable, "-B", "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from collab.peer_store import Store;from collab.peer_link import serve;"
                f"from collab._test_vault import install;install({self.test_vault!r});"
                "serve(Store(sys.argv[2]),sys.argv[3])", SRC, self.remotes[host], peer]

    def count(self, host):
        with self.lock:
            return self.dials.count(host)

    def delivered(self, other, ref):
        try:
            return other.detail(ref)["state"] == "queued"
        except ValueError:
            return False

    def route_proc(self, peer):
        route = self.runtime.routes.get(peer)
        return route and route.proc

    def test_route_added_while_running_without_restart(self):
        self.runtime.start()
        self.assertEqual(self.runtime.routes, {})
        self.link(self.b)
        ref = self.a.post(self.b.id, "运行中新增", FILE, b"hello")
        self.runtime.refresh()
        self.assertTrue(until(lambda: self.delivered(self.b, ref)))
        # 第三台在运行中接入，同样无需重启。
        self.link(self.c)
        ref = self.a.post(self.c.id, "第三台", FILE, b"third")
        self.assertTrue(until(lambda: self.delivered(self.c, ref)))
        # 反复核对路由不会为同一目标再开拨号或子进程。
        for _ in range(20):
            self.runtime.sync()
        self.assertEqual(set(self.runtime.routes), {self.b.id, self.c.id})
        self.assertEqual((self.count(self.b.id), self.count(self.c.id)), (1, 1))

    def test_revoke_stops_route_reaps_ssh_and_spares_others(self):
        self.link(self.b)
        self.link(self.c)
        self.runtime.start()
        self.assertTrue(until(lambda: self.route_proc(self.b.id) and self.route_proc(self.c.id)))
        proc = self.route_proc(self.b.id)
        thread = self.runtime.routes[self.b.id].thread
        status = patch.object(self.runtime.store, "status", wraps=self.runtime.store.status)
        spy = status.start()
        self.addCleanup(status.stop)

        self.a.deactivate(self.b.id)
        self.assertTrue(until(lambda: not thread.is_alive(), timeout=5))
        self.assertIsNotNone(proc.poll())
        self.assertTrue(until(lambda: self.b.id not in self.runtime.routes, timeout=2))
        # 撤权后不再拨号，也不再反复写入该链路状态。
        settled = (self.count(self.b.id), sum(1 for c in spy.call_args_list if c.args[0] == self.b.id))
        time.sleep(0.6)
        self.assertEqual(settled, (self.count(self.b.id), sum(1 for c in spy.call_args_list
                                                                if c.args[0] == self.b.id)))
        self.assertEqual(self.count(self.b.id), 1)
        # 另一条连接保持同一会话并继续传输。
        ref = self.a.post(self.c.id, "撤权之后", FILE, b"still")
        self.assertTrue(until(lambda: self.delivered(self.c, ref)))
        self.assertEqual(self.count(self.c.id), 1)

    def test_hung_target_isolated_and_close_reaps_only_own_children(self):
        self.link(self.b, host=HANG)
        self.link(self.c)
        bystander = subprocess.Popen([sys.executable, "-B", "-c", "import time;time.sleep(60)"])
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        self.runtime.start()
        self.assertTrue(until(lambda: self.route_proc(self.b.id)))
        hung = self.route_proc(self.b.id)
        # 挂起的目标卡在握手中，另一台照常收发。
        ref = self.a.post(self.c.id, "隔离", FILE, b"ok")
        self.assertTrue(until(lambda: self.delivered(self.c, ref)))
        live = self.route_proc(self.c.id)
        threads = [r.thread for r in self.runtime.routes.values()] + self.runtime.threads

        started = time.monotonic()
        self.runtime.close()
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertIsNotNone(hung.poll())
        self.assertIsNotNone(live.poll())
        self.assertIsNone(bystander.poll())
        # 关闭后不会再新建路由。
        self.runtime.sync()
        self.assertEqual(self.count(HANG), 1)


if __name__ == "__main__":
    unittest.main()
