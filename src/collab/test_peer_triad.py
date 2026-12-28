"""三节点并发跨机工单验收：真实 peer serve 子进程 + 本地管道，只替换 SSH 启动。

不访问真实主机、不拨 SSH、不调用模型。A 与 C 使用同名设备标签和同一文件检查执行者，
同时向 B 派发同标题、不同内容的工单，核对交付/查收/评审隔离、跨设备决策范围、
配对不传递、撤权后剩余链路，以及子进程回收。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from collab._test_vault import seed_pair
from collab import peer_link, peer_worker
from collab.peer_actions import inspect_file, verify_inspection
from collab.peer_model import FILE, digest, encode
from collab.peer_store import Store

# 同标题、不同内容：用来证明路由不能只靠工单名称或设备显示名。
SUBJECT = "同名文件检查"
LABEL_SENDER = "工作电脑"
LABEL_WORKER = "实验电脑"
PAYLOAD_A = "来自A的检查内容\n第二行\n".encode("utf-8")
PAYLOAD_C = b"from-C-other-bytes\x00tail"
PAYLOAD_A2 = "A在撤权后的第二单\n".encode("utf-8")
REVIEW_A = {"verdict": "accept", "comment": "A本轮通过"}
REVIEW_C = {"verdict": "accept", "comment": "C本轮通过"}
REVIEW_A2 = {"verdict": "accept", "comment": "A第二轮通过"}
# 等待上限只用于失败退出，同步靠状态轮询而不是固定睡眠。
WAIT_SEC = 25.0
POLL_SEC = 0.05
SRC_DIR = str(Path(__file__).resolve().parents[1])


def wait_until(predicate, timeout, message):
    """轮询直到条件成立；超时带上最后一次观察值，避免用固定 sleep 赌时序。"""
    deadline = time.monotonic() + timeout
    last = None
    idle = threading.Event()
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        idle.wait(POLL_SEC)
    raise AssertionError("%s: %r" % (message, last))


def sha256_hex(data):
    """独立计算输入摘要，不经过被测交付路径。"""
    return hashlib.sha256(data).hexdigest()


def pair_dialer(local, remote):
    """发起端登记路由；对端只登记身份。配对密钥当场生成，不落测试夹具。"""
    key = secrets.token_bytes(32)
    seed_pair(local, remote.id, remote.node["label"], key, [FILE], [FILE], remote.id, "preview")
    seed_pair(remote, local.id, local.node["label"], key, [FILE], [FILE])


def report_sha(detail):
    """从交付报告读取 SHA-256，供和独立复算结果对照。"""
    return json.loads(detail["files"]["report.json"])["sha256"]


def running_count(detail):
    """统计该轮进入 running 的次数，用来核对开工次数。"""
    return sum(1 for item in detail["history"] if item["event"] == "running")


class PeerTriadTests(unittest.TestCase):
    def setUp(self):
        from collab._test_vault import mock_vault
        mock_vault(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        uid = "p-" + secrets.token_hex(14)
        # A 与 C 故意使用同一设备标签，B 必须靠节点编号区分来源。
        self.a = self._node("a", LABEL_SENDER, uid)
        self.b = self._node("b", LABEL_WORKER, uid)
        self.c = self._node("c", LABEL_SENDER, uid)
        pair_dialer(self.a, self.b)
        pair_dialer(self.c, self.b)
        self.spawned = []
        self.serve_peers = []
        self.thread_errors = []

    def _node(self, folder, label, uid):
        path = self.root / folder
        path.mkdir()
        return Store.init(path, label, "default", cursor=False, uid=uid)

    def _peer_map(self, store):
        return {item["id"]: item for item in store.dashboard()["peers"]}

    def _assert_unpaired(self):
        """C 与 B 配对不得在 A、C 之间生成隐含链路。"""
        self.assertEqual(set(self._peer_map(self.a)), {self.b.id})
        self.assertEqual(set(self._peer_map(self.c)), {self.b.id})
        self.assertEqual(set(self._peer_map(self.b)), {self.a.id, self.c.id})
        self.assertEqual(self.a.node["label"], self.c.node["label"])
        self.assertEqual(self._peer_map(self.b)[self.a.id]["label"], LABEL_SENDER)
        self.assertEqual(self._peer_map(self.b)[self.c.id]["label"], LABEL_SENDER)
        self.assertNotEqual(self.a.id, self.c.id)
        with self.assertRaises(ValueError):
            self.a.post(self.c.id, SUBJECT, FILE, PAYLOAD_A)
        with self.assertRaises(ValueError):
            self.c.post(self.a.id, SUBJECT, FILE, PAYLOAD_C)
        with self.assertRaises(ValueError):
            self.a.link(self.c.id)
        with self.assertRaises(ValueError):
            self.c.link(self.a.id)

    def _local_pipe(self, host, directory, action, peer):
        """把 SSH 启动替换成本地 Python 子进程，仍然走 peer_link.serve。"""
        if (host, directory, action) != (self.b.id, "preview", "serve"):
            raise ValueError("测试只允许对本机 B 启动 serve")
        if peer not in (self.a.id, self.c.id):
            raise ValueError("serve 对端不是已登记的发起节点")
        self.serve_peers.append(peer)
        return [sys.executable, "-B", "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);"
                "from collab.peer_store import Store;from collab.peer_link import serve;"
                f"from collab._test_vault import install;install({self.test_vault!r});"
                "serve(Store(sys.argv[2]),sys.argv[3])",
                SRC_DIR, str(self.b.root), peer]

    def _track_popen(self, real_popen):
        def spawn(*args, **kwargs):
            command = args[0] if args else kwargs.get("args")
            if command and command[0] == "/usr/bin/ssh":
                raise AssertionError("测试禁止启动真实 SSH")
            proc = real_popen(*args, **kwargs)
            self.spawned.append(proc)
            return proc
        return spawn

    def _start_thread(self, target, name):
        def guarded():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - 后台线程异常必须带回主测试
                self.thread_errors.append((name, exc))
        thread = threading.Thread(target=guarded, name=name, daemon=True)
        thread.start()
        return thread

    def _dial_loop(self, store, peer, stop):
        peer_link.dial(store, peer, stop, once=False)

    def _alive_children(self):
        return [proc.pid for proc in self.spawned if proc.poll() is None]

    def _stop_runtime(self, stops, threads):
        for event in stops:
            event.set()
        # dial 在 recv 上最长可能等到传输超时，回收窗口必须覆盖该上限。
        deadline = time.monotonic() + 22
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        for proc in self.spawned:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        leftover_threads = [thread.name for thread in threads if thread.is_alive()]
        leftover_pids = self._alive_children()
        self.assertFalse(leftover_threads, "后台线程未退出: %s" % leftover_threads)
        self.assertFalse(leftover_pids, "serve 子进程未回收: %s" % leftover_pids)
        self.assertFalse(self.thread_errors, "后台线程失败: %s" % self.thread_errors)

    def _job_state(self, store, ref):
        try:
            return store.detail(ref)["state"]
        except ValueError:
            return None

    def _assert_independent_delivery(self, issuer, ref, payload, peer_id):
        """发单端与执行端看到同一份独立复算交付，且绑定本轮输入。"""
        local = issuer.detail(ref)
        remote = self.b.detail(ref)
        self.assertEqual(local["state"], "done")
        self.assertEqual(remote["state"], "done")
        self.assertEqual(local["peer"], peer_id)
        self.assertEqual(remote["peer"], issuer.id)
        self.assertEqual(local["plan"]["agent"], "file-check")
        self.assertEqual(local["plan"]["sha256"], sha256_hex(payload))
        self.assertEqual(local["plan"]["sha256"], digest(payload))
        self.assertEqual(local["started"], 1)
        self.assertEqual(remote["started"], 1)
        self.assertEqual(running_count(local), 1)
        self.assertEqual(running_count(remote), 1)
        self.assertEqual(local["delivery"], remote["delivery"])
        self.assertEqual(local["files"], remote["files"])
        files = {name: text.encode("utf-8") for name, text in local["files"].items()}
        verify_inspection(payload, files)
        expected = inspect_file(payload)
        self.assertEqual(files, expected)
        self.assertEqual(report_sha(local), sha256_hex(payload))
        self.assertEqual(local["size"], len(payload))
        self.assertNotIn(encode(payload), json.dumps(local["files"]))
        return local

    def test_cb_pair_does_not_imply_ac_pair(self):
        self._assert_unpaired()
        self.assertFalse(self.a.dashboard()["jobs"])
        self.assertFalse(self.c.dashboard()["jobs"])
        self.assertFalse(self.b.dashboard()["jobs"])

    def test_concurrent_same_name_dispatch_isolation_and_revoke(self):
        self._assert_unpaired()
        stop_a = threading.Event()
        stop_c = threading.Event()
        stop_exec = threading.Event()
        threads = []
        real_popen = subprocess.Popen

        def run_executor():
            peer_worker.executor(self.b, stop_exec)

        with patch.object(peer_link, "ssh_command", side_effect=self._local_pipe), \
                patch.object(peer_link.subprocess, "Popen", side_effect=self._track_popen(real_popen)):
            try:
                threads.append(self._start_thread(run_executor, "b-executor"))
                threads.append(self._start_thread(
                    lambda: self._dial_loop(self.a, self.b.id, stop_a), "a-dial"))
                dial_c = self._start_thread(
                    lambda: self._dial_loop(self.c, self.b.id, stop_c), "c-dial")
                threads.append(dial_c)

                wait_until(lambda: self._peer_map(self.a).get(self.b.id, {}).get("online")
                           and self._peer_map(self.c).get(self.b.id, {}).get("online")
                           and self._peer_map(self.b).get(self.a.id, {}).get("online")
                           and self._peer_map(self.b).get(self.c.id, {}).get("online"),
                           WAIT_SEC, "A-B 与 C-B 未同时在线")
                wait_until(lambda: self.b.worker_active(), WAIT_SEC, "B 执行器未持锁")
                self.assertTrue(self.spawned, "未拉起 peer serve 子进程")
                self.assertTrue(all(proc.args[0] != "/usr/bin/ssh" for proc in self.spawned))

                barrier = threading.Barrier(2)

                def post_from(store, payload):
                    barrier.wait(timeout=5)
                    return store.post(self.b.id, SUBJECT, FILE, payload)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    future_a = pool.submit(post_from, self.a, PAYLOAD_A)
                    future_c = pool.submit(post_from, self.c, PAYLOAD_C)
                    ref_a = future_a.result(timeout=10)
                    ref_c = future_c.result(timeout=10)

                self.assertNotEqual(ref_a["run_id"], ref_c["run_id"])
                self.assertNotEqual(ref_a["call_id"], ref_c["call_id"])
                self.assertEqual(ref_a["origin"], self.a.id)
                self.assertEqual(ref_c["origin"], self.c.id)

                wait_until(lambda: self._job_state(self.a, ref_a) == "done"
                           and self._job_state(self.c, ref_c) == "done",
                           WAIT_SEC, "并发工单未分别完成交付")

                detail_a = self._assert_independent_delivery(self.a, ref_a, PAYLOAD_A, self.b.id)
                detail_c = self._assert_independent_delivery(self.c, ref_c, PAYLOAD_C, self.b.id)
                self.assertEqual(detail_a["subject"], SUBJECT)
                self.assertEqual(detail_c["subject"], SUBJECT)
                self.assertNotEqual(detail_a["plan"]["sha256"], detail_c["plan"]["sha256"])
                self.assertNotEqual(detail_a["delivery"]["delivery_id"], detail_c["delivery"]["delivery_id"])
                self.assertNotEqual(detail_a["delivery"]["manifest_digest"],
                                    detail_c["delivery"]["manifest_digest"])
                self.assertNotEqual(detail_a["files"], detail_c["files"])
                self.assertEqual({job["ref"]["run_id"] for job in self.b.dashboard()["jobs"]},
                                 {ref_a["run_id"], ref_c["run_id"]})
                self.assertEqual(len(self.a.dashboard()["jobs"]), 1)
                self.assertEqual(len(self.c.dashboard()["jobs"]), 1)
                self.assertEqual(self.a.dashboard()["jobs"][0]["ref"], ref_a)
                self.assertEqual(self.c.dashboard()["jobs"][0]["ref"], ref_c)

                # 误引用他人轮次、交付或由执行端/对端越权决策，都必须拒绝。
                with self.assertRaises(ValueError):
                    self.a.detail(ref_c)
                with self.assertRaises(ValueError):
                    self.c.detail(ref_a)
                with self.assertRaises(ValueError):
                    self.a.pickup(ref_c, detail_c["delivery"])
                with self.assertRaises(ValueError):
                    self.c.pickup(ref_a, detail_a["delivery"])
                with self.assertRaises(ValueError):
                    self.a.pickup(ref_a, detail_c["delivery"])
                with self.assertRaises(ValueError):
                    self.c.pickup(ref_c, detail_a["delivery"])
                with self.assertRaises(ValueError):
                    self.b.pickup(ref_a, detail_a["delivery"])
                with self.assertRaises(ValueError):
                    self.b.pickup(ref_c, detail_c["delivery"])
                with self.assertRaises(ValueError):
                    self.a.decide_incoming(ref_a, True)
                with self.assertRaises(ValueError):
                    self.b.decide_incoming(ref_a, True)
                with self.assertRaises(ValueError):
                    self.a.pickup(ref_a, detail_a["delivery"], REVIEW_A)

                self.a.pickup(ref_a, detail_a["delivery"])
                self.assertTrue(self.a.detail(ref_a)["acked"])
                self.assertFalse(self.c.detail(ref_c)["acked"])
                self.assertIsNone(self.c.detail(ref_c)["review"])
                with self.assertRaises(ValueError):
                    self.a.pickup(ref_a, detail_c["delivery"], REVIEW_A)
                with self.assertRaises(ValueError):
                    self.c.pickup(ref_c, detail_a["delivery"], REVIEW_C)

                self.c.pickup(ref_c, detail_c["delivery"])
                self.a.pickup(ref_a, detail_a["delivery"], REVIEW_A)
                self.assertEqual(self.a.detail(ref_a)["review"], REVIEW_A)
                self.assertIsNone(self.c.detail(ref_c)["review"])
                self.c.pickup(ref_c, detail_c["delivery"], REVIEW_C)

                wait_until(lambda: self.b.detail(ref_a).get("review") == REVIEW_A
                           and self.b.detail(ref_c).get("review") == REVIEW_C
                           and self.a.detail(ref_a).get("review") == REVIEW_A
                           and self.c.detail(ref_c).get("review") == REVIEW_C,
                           WAIT_SEC, "评审未分别回到对应发单端和执行端")
                self.assertEqual(self.b.detail(ref_a)["review"]["comment"], "A本轮通过")
                self.assertEqual(self.b.detail(ref_c)["review"]["comment"], "C本轮通过")
                self.assertEqual(self.a.detail(ref_a)["started"], 1)
                self.assertEqual(self.c.detail(ref_c)["started"], 1)
                self.assertEqual(running_count(self.b.detail(ref_a)), 1)
                self.assertEqual(running_count(self.b.detail(ref_c)), 1)

                # 先停 C 的拨号再撤权，避免 dial 在 link() 上抛出未捕获的撤权错误。
                stop_c.set()
                wait_until(lambda: not dial_c.is_alive(), WAIT_SEC, "C 拨号线程未退出")
                self.b.deactivate(self.c.id)
                self.c.deactivate(self.b.id)
                wait_until(lambda: not self._peer_map(self.b)[self.c.id]["enabled"]
                           and not self._peer_map(self.c)[self.b.id]["enabled"],
                           WAIT_SEC, "C 撤权未生效")
                wait_until(lambda: self._peer_map(self.a)[self.b.id]["online"]
                           and self._peer_map(self.b)[self.a.id]["online"],
                           WAIT_SEC, "撤销 C 后 A-B 连接中断")
                with self.assertRaises(ValueError):
                    self.c.post(self.b.id, SUBJECT, FILE, b"c-after-revoke")
                with self.assertRaises(ValueError):
                    self.b.post(self.c.id, SUBJECT, FILE, b"b-to-revoked-c")
                with self.assertRaises(ValueError):
                    peer_link.dial(self.c, self.b.id, threading.Event(), once=True)

                ref_a2 = self.a.post(self.b.id, SUBJECT, FILE, PAYLOAD_A2)
                wait_until(lambda: self._job_state(self.a, ref_a2) == "done",
                           WAIT_SEC, "撤权后 A 的第二单未完成")
                detail_a2 = self._assert_independent_delivery(self.a, ref_a2, PAYLOAD_A2, self.b.id)
                self.assertNotEqual(detail_a2["delivery"]["delivery_id"], detail_a["delivery"]["delivery_id"])
                self.assertNotEqual(report_sha(detail_a2), report_sha(detail_a))
                self.assertEqual(self.b.detail(ref_c)["review"], REVIEW_C)
                self.assertEqual(self.b.detail(ref_c)["started"], 1)
                self.assertEqual(len([job for job in self.b.dashboard()["jobs"]
                                      if job["peer"] == self.c.id]), 1)
                self.assertFalse(any(job["ref"] == ref_a2 for job in self.c.dashboard()["jobs"]))

                self.a.pickup(ref_a2, detail_a2["delivery"])
                self.a.pickup(ref_a2, detail_a2["delivery"], REVIEW_A2)
                wait_until(lambda: self.b.detail(ref_a2).get("review") == REVIEW_A2,
                           WAIT_SEC, "第二单评审未回到 B")
                self.assertEqual(self.a.detail(ref_a)["review"], REVIEW_A)
                self.assertEqual(self.a.detail(ref_a2)["started"], 1)
                self.assertEqual(running_count(self.a.detail(ref_a2)), 1)
                self.assertEqual(self.a.dashboard()["attention"], 0)
                self.assertEqual(self.c.detail(ref_c)["state"], "done")
            finally:
                self._stop_runtime((stop_a, stop_c, stop_exec), threads)

        self.assertGreaterEqual(len(self.spawned), 2)
        self.assertIn(self.a.id, self.serve_peers)
        self.assertIn(self.c.id, self.serve_peers)
        self.assertFalse(self._alive_children())
        for proc in self.spawned:
            self.assertIsNotNone(proc.returncode)
            self.assertFalse(proc.pid and _pid_alive(proc.pid), "子进程仍在运行: %s" % proc.pid)


def _pid_alive(pid):
    """确认 PID 已退出；进程不存在时视为已清理。"""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    unittest.main()
