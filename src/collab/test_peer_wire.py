"""peer_wire 传输层测试：线程 + os.pipe / 子进程管道，覆盖正常、拒绝、超时和 EOF。

不访问网络、SSH、真实密钥或收件箱；配对密钥均为每个用例现场生成的随机数。
"""

from __future__ import annotations

import json
import os
import secrets
import struct
import subprocess
import sys
import threading
import time
import unittest

from collab import peer_wire
from collab.peer_wire import MAX_FRAME_BYTES, MAX_JSON_DEPTH, Wire, WireError

NODE_A = "node_" + "a" * 32
NODE_B = "node_" + "b" * 32
NODE_C = "node_" + "c" * 32
# 子进程测试需要找到本副本的 src 目录。
SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 载荷中的标记串：用来证明错误信息不回显载荷。
SECRET_MARK = "PAYLOAD-MARK-7f3e"
_HDR = struct.Struct(">I")


def _close(fd):
    try:
        os.close(fd)
    except OSError:
        pass


def write_raw_frame(fd, kind, payload):
    """绕过 Wire 直接写一帧，用于模拟恶意或错误的对端。"""
    os.write(fd, _HDR.pack(1 + len(payload)) + bytes((kind,)) + payload)


def read_raw_frame(fd):
    """阻塞读取一整帧原始字节（含长度头）；EOF 返回 None。"""

    def exact(n):
        buf = b""
        while len(buf) < n:
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    header = exact(4)
    if header is None:
        return None
    body = exact(_HDR.unpack(header)[0])
    return None if body is None else header + body


def run_parallel(*fns, join_timeout=15):
    """并行执行若干函数，返回 [(结果, 异常)]。"""
    results = [(None, None)] * len(fns)

    def runner(i, fn):
        try:
            results[i] = (fn(), None)
        except BaseException as exc:  # noqa: BLE001 - 测试需要捕获所有异常
            results[i] = (None, exc)

    threads = [threading.Thread(target=runner, args=(i, fn), daemon=True) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(join_timeout)
        if t.is_alive():
            raise AssertionError("线程未在限定时间内结束")
    return results


class Relay(threading.Thread):
    """单向中继：逐帧从 src 读出，经 mutate(index, frame, history) 处理后写入 dst，模拟中间人。"""

    def __init__(self, src, dst, mutate=None):
        super().__init__(daemon=True)
        self.src, self.dst = src, dst
        self.mutate = mutate
        self.history = []

    def run(self):
        try:
            while True:
                frame = read_raw_frame(self.src)
                if frame is None:
                    break
                idx = len(self.history)
                self.history.append(frame)
                out = [frame] if self.mutate is None else self.mutate(idx, frame, self.history)
                for f in out:
                    os.write(self.dst, f)
        except OSError:
            pass
        finally:
            _close(self.dst)


class PipeCase(unittest.TestCase):
    """提供成对管道与握手辅助。A 为拨号方(initiator)，B 为接入方。"""

    def setUp(self):
        self.key = secrets.token_bytes(32)
        self.owned = set()

    def release(self, fd):
        if fd in self.owned:
            self.owned.remove(fd)
            _close(fd)

    def finish_relay(self, relay, writer, reader):
        # A relay owns its write end. Joining it prevents closing a descriptor recycled
        # by the next test. Closing the opposite ends releases blocked reads or writes.
        self.release(writer)
        self.release(reader)
        relay.join(3)
        self.assertFalse(relay.is_alive())

    def fd_pair(self):
        r, w = os.pipe()
        self.owned.update((r, w))
        self.addCleanup(self.release, r)
        self.addCleanup(self.release, w)
        return r, w

    def make_wires(self, *, timeout=5, relay_a_to_b=None):
        """返回 (wa, wb, fds)。fds 暴露原始 fd，供测试注入字节或关闭管道。"""
        b_r, a_w = self.fd_pair()  # A -> B
        a_r, b_w = self.fd_pair()  # B -> A
        fds = {"a_r": a_r, "a_w": a_w, "b_r": b_r, "b_w": b_w}
        relay = None
        if relay_a_to_b is not None:
            # A 写入 a_w -> 中继读 relay_src -> 中继写 relay_dst -> B 从 b_r2 读
            relay_src = b_r
            b_r2, relay_dst = self.fd_pair()
            relay = Relay(relay_src, relay_dst, relay_a_to_b)
            self.owned.remove(relay_dst)
            relay.start()
            self.addCleanup(self.finish_relay, relay, a_w, b_r2)
            fds["b_r"] = b_r2
            fds["relay_dst"] = relay_dst
        wa = Wire(fds["a_r"], fds["a_w"], timeout=timeout)
        wb = Wire(fds["b_r"], fds["b_w"], timeout=timeout)
        return wa, wb, fds, relay

    def handshake_pair(self, wa, wb, *, key_a=None, key_b=None, a_ids=(NODE_A, NODE_B), b_ids=(NODE_B, NODE_A),
                       a_init=True, b_init=False, fds=None):
        """并行握手；失败一方关闭自己的写端，让对端尽快看到 EOF（与真实进程退出一致）。"""
        key_a = self.key if key_a is None else key_a
        key_b = self.key if key_b is None else key_b

        def side(w, ids, key, init, wfd):
            try:
                w.handshake(ids[0], ids[1], key, initiator=init)
            except BaseException:
                if wfd is not None:
                    self.release(wfd)
                raise

        return run_parallel(
            lambda: side(wa, a_ids, key_a, a_init, fds and fds["a_w"]),
            lambda: side(wb, b_ids, key_b, b_init, fds and fds["b_w"]),
        )

    def connected(self, **kw):
        wa, wb, fds, relay = self.make_wires(**kw)
        res = self.handshake_pair(wa, wb)
        self.assertEqual([e for _, e in res], [None, None])
        return wa, wb, fds, relay

    def assertWireError(self, exc, code):
        self.assertIsInstance(exc, WireError, repr(exc))
        self.assertIsInstance(exc, ValueError)
        self.assertEqual(exc.code, code, str(exc))
        # 错误信息永不包含密钥或载荷标记。
        self.assertNotIn(self.key.hex(), str(exc))
        self.assertNotIn(SECRET_MARK, str(exc))
        self.assertNotIn(SECRET_MARK, repr(exc))


class TestNormal(PipeCase):
    def test_handshake_and_bidirectional_messages(self):
        wa, wb, _, _ = self.connected()
        self.assertTrue(wa.authenticated and wb.authenticated)
        self.assertEqual(wa.session_id, wb.session_id)
        self.assertEqual(len(wa.session_id), 64)
        self.assertEqual((wa.remote_id, wb.remote_id), (NODE_B, NODE_A))
        self.assertTrue(wa.initiator)
        self.assertFalse(wb.initiator)
        self.assertNotIn(self.key.hex(), repr(wa))

        msgs = [{"i": i, "text": "中文✓", "nested": {"l": [1, 2.5, None, True]}} for i in range(5)]
        res = run_parallel(lambda: [wa.send(m) for m in msgs], lambda: [wb.recv() for _ in msgs])
        self.assertIsNone(res[0][1])
        self.assertEqual(res[1][0], msgs)

        wb.send({"reply": "ok"})
        self.assertEqual(wa.recv(), {"reply": "ok"})

    def test_session_ids_differ_between_sessions(self):
        wa1, _, _, _ = self.connected()
        wa2, _, _, _ = self.connected()
        self.assertNotEqual(wa1.session_id, wa2.session_id)

    def test_full_duplex_concurrent(self):
        wa, wb, _, _ = self.connected()
        n = 200
        res = run_parallel(
            lambda: [wa.send({"from": "a", "i": i}) for i in range(n)],
            lambda: [wb.send({"from": "b", "i": i}) for i in range(n)],
            lambda: [wa.recv() for _ in range(n)],
            lambda: [wb.recv() for _ in range(n)],
        )
        self.assertEqual([e for _, e in res], [None] * 4)
        self.assertEqual(res[2][0], [{"from": "b", "i": i} for i in range(n)])
        self.assertEqual(res[3][0], [{"from": "a", "i": i} for i in range(n)])

    def test_near_max_frame_roundtrip(self):
        wa, wb, _, _ = self.connected(timeout=20)
        big = {"blob": "x" * (MAX_FRAME_BYTES - 200)}
        res = run_parallel(lambda: wa.send(big), wb.recv)
        self.assertIsNone(res[0][1])
        self.assertEqual(res[1][0], big)

    def test_accepts_file_objects(self):
        b_r, a_w = os.pipe()
        a_r, b_w = os.pipe()
        files = [os.fdopen(fd, mode) for fd, mode in ((a_r, "rb"), (a_w, "wb"), (b_r, "rb"), (b_w, "wb"))]
        for f in files:
            self.addCleanup(f.close)
        wa = Wire(files[0], files[1], timeout=5)
        wb = Wire(files[2], files[3], timeout=5)
        res = self.handshake_pair(wa, wb)
        self.assertEqual([e for _, e in res], [None, None])
        res = run_parallel(lambda: wa.send({"k": 1}), wb.recv)
        self.assertEqual(res[1][0], {"k": 1})


class TestSubprocessStdio(PipeCase):
    """真实子进程：子端用 sys.stdin.buffer/stdout.buffer，父端用 Popen.stdout/stdin。"""

    CHILD = r"""
import os, sys
from collab.peer_wire import Wire
key_fd = int(sys.argv[1])
key = b""
while len(key) < 32:
    chunk = os.read(key_fd, 32 - len(key))
    if not chunk:
        break
    key += chunk
os.close(key_fd)
w = Wire(sys.stdin.buffer, sys.stdout.buffer, timeout=10)
w.handshake(sys.argv[2], sys.argv[3], key, initiator=False)
while True:
    msg = w.recv()
    if msg.get("op") == "bye":
        w.send({"op": "bye-ack"})
        break
    w.send({"echo": msg})
"""

    def test_popen_echo(self):
        # 密钥经单独的继承管道传给子进程，不出现在 argv/环境变量中。
        key_r, key_w = os.pipe()
        env = dict(os.environ, PYTHONPATH=SRC_DIR)
        proc = subprocess.Popen(
            [sys.executable, "-c", self.CHILD, str(key_r), NODE_B, NODE_A],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(key_r,),
            env=env,
        )
        os.close(key_r)
        os.write(key_w, self.key)
        os.close(key_w)
        try:
            w = Wire(proc.stdout, proc.stdin, timeout=10)
            w.handshake(NODE_A, NODE_B, self.key, initiator=True)
            for i in range(3):
                w.send({"i": i, "s": "数据"})
                self.assertEqual(w.recv(), {"echo": {"i": i, "s": "数据"}})
            w.send({"op": "bye"})
            self.assertEqual(w.recv(), {"op": "bye-ack"})
            self.assertEqual(proc.wait(10), 0)
            stderr = proc.stderr.read()
            self.assertNotIn(self.key.hex().encode(), stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
            for f in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    f.close()
                except OSError:
                    pass

    def test_popen_wrong_key_rejected(self):
        key_r, key_w = os.pipe()
        env = dict(os.environ, PYTHONPATH=SRC_DIR)
        proc = subprocess.Popen(
            [sys.executable, "-c", self.CHILD, str(key_r), NODE_B, NODE_A],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(key_r,),
            env=env,
        )
        os.close(key_r)
        child_key = secrets.token_bytes(32)
        os.write(key_w, child_key)
        os.close(key_w)
        try:
            w = Wire(proc.stdout, proc.stdin, timeout=10)
            with self.assertRaises(WireError) as cm:
                w.handshake(NODE_A, NODE_B, self.key, initiator=True)
            self.assertWireError(cm.exception, "auth")
            proc.stdin.close()
            self.assertNotEqual(proc.wait(10), 0)
            stderr = proc.stderr.read()
            self.assertNotIn(child_key.hex().encode(), stderr)
            self.assertNotIn(self.key.hex().encode(), stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
            for f in (proc.stdout, proc.stderr):
                f.close()


class TestHandshakeRejects(PipeCase):
    def test_wrong_key(self):
        wa, wb, fds, _ = self.make_wires(timeout=3)
        res = self.handshake_pair(wa, wb, key_b=secrets.token_bytes(32), fds=fds)
        self.assertWireError(res[0][1], "auth")
        self.assertIn(res[1][1].code, ("eof", "timeout"))
        self.assertFalse(wa.authenticated or wb.authenticated)
        self.assertIsNone(wa.session_id)

    def test_wrong_remote_node_misdial(self):
        # A 以为在连 C，实际接到 B：B 发现 hello.to 不是自己，拒绝。
        wa, wb, fds, _ = self.make_wires(timeout=3)
        res = self.handshake_pair(wa, wb, a_ids=(NODE_A, NODE_C), fds=fds)
        self.assertWireError(res[1][1], "auth")
        self.assertWireError(res[0][1], "eof")

    def test_unexpected_initiator_identity(self):
        # B 期待来自 C 的拨号，但来的是 A。
        wa, wb, fds, _ = self.make_wires(timeout=3)
        res = self.handshake_pair(wa, wb, b_ids=(NODE_B, NODE_C), fds=fds)
        self.assertWireError(res[1][1], "auth")
        self.assertWireError(res[0][1], "eof")

    def test_both_initiators(self):
        wa, wb, fds, _ = self.make_wires(timeout=3)
        res = self.handshake_pair(wa, wb, b_init=True, fds=fds)
        for _, exc in res:
            self.assertIsInstance(exc, WireError)
            self.assertIn(exc.code, ("protocol", "eof"))

    def test_both_responders_time_out(self):
        wa, wb, fds, _ = self.make_wires(timeout=0.3)
        res = self.handshake_pair(wa, wb, a_init=False, fds=fds)
        codes = sorted(exc.code for _, exc in res)
        self.assertIn("timeout", codes)
        self.assertFalse(wa.authenticated or wb.authenticated)

    def test_reflection_to_self(self):
        # 拨号方的输出被直接回环到自己的输入（例如错误地接到了自己）。
        r, w = self.fd_pair()
        wa = Wire(r, w, timeout=2)
        with self.assertRaises(WireError) as cm:
            wa.handshake(NODE_A, NODE_B, self.key, initiator=True)
        self.assertWireError(cm.exception, "protocol")

    def test_tampered_hello_nonce_detected(self):
        def mutate(idx, frame, _hist):
            if idx == 0:
                ba = bytearray(frame)
                pos = ba.index(b'"nonce":"') + len(b'"nonce":"')
                ba[pos] = ord("0") if ba[pos] != ord("0") else ord("1")
                return [bytes(ba)]
            return [frame]

        wa, wb, fds, _ = self.make_wires(timeout=3, relay_a_to_b=mutate)
        res = self.handshake_pair(wa, wb, fds=fds)
        self.assertWireError(res[0][1], "auth")
        self.assertIsNotNone(res[1][1])

    def _responder_vs_raw(self, payload, timeout=2):
        """B 作为接入方，测试直接向其写入一帧原始握手帧。"""
        b_r, t_w = self.fd_pair()
        t_r, b_w = self.fd_pair()
        wb = Wire(b_r, b_w, timeout=timeout)
        write_raw_frame(t_w, 0x01, payload)
        with self.assertRaises(WireError) as cm:
            wb.handshake(NODE_B, NODE_A, self.key, initiator=False)
        self.assertFalse(wb.authenticated)
        return cm.exception

    def _hello(self, **over):
        base = {"t": "hello", "proto": "collab-peer-wire", "v": 1, "role": "initiator",
                "from": NODE_A, "to": NODE_B, "nonce": "ab" * 32}
        base.update(over)
        return json.dumps(base).encode()

    def test_version_mismatch(self):
        self.assertWireError(self._responder_vs_raw(self._hello(v=2)), "protocol")
        self.assertWireError(self._responder_vs_raw(self._hello(v=True)), "protocol")

    def test_wrong_proto_or_role(self):
        self.assertWireError(self._responder_vs_raw(self._hello(proto="other")), "protocol")
        self.assertWireError(self._responder_vs_raw(self._hello(role="responder")), "protocol")

    def test_bad_nonce_format(self):
        self.assertWireError(self._responder_vs_raw(self._hello(nonce="AB" * 32)), "protocol")
        self.assertWireError(self._responder_vs_raw(self._hello(nonce="ab" * 16)), "protocol")

    def test_handshake_strict_json(self):
        dup = self._hello()[:-1] + b', "t": "hello"}'
        self.assertWireError(self._responder_vs_raw(dup), "json")
        nan = self._hello()[:-1] + b', "x": NaN}'
        self.assertWireError(self._responder_vs_raw(nan), "json")
        self.assertWireError(self._responder_vs_raw(self._hello(extra=SECRET_MARK)), "protocol")
        self.assertWireError(self._responder_vs_raw(b"\xff\xfe" + SECRET_MARK.encode()), "json")

    def test_handshake_frame_size_limit(self):
        b_r, t_w = self.fd_pair()
        t_r, b_w = self.fd_pair()
        wb = Wire(b_r, b_w, timeout=2)
        os.write(t_w, _HDR.pack(peer_wire.MAX_HANDSHAKE_FRAME_BYTES + 1))
        with self.assertRaises(WireError) as cm:
            wb.handshake(NODE_B, NODE_A, self.key, initiator=False)
        self.assertWireError(cm.exception, "size")

    def test_data_frame_during_handshake(self):
        b_r, t_w = self.fd_pair()
        t_r, b_w = self.fd_pair()
        wb = Wire(b_r, b_w, timeout=2)
        write_raw_frame(t_w, 0x02, b"\x00" * 40)
        with self.assertRaises(WireError) as cm:
            wb.handshake(NODE_B, NODE_A, self.key, initiator=False)
        self.assertWireError(cm.exception, "protocol")


class TestStateAndConfig(PipeCase):
    def test_send_recv_before_handshake(self):
        wa, _, _, _ = self.make_wires()
        with self.assertRaises(WireError) as cm:
            wa.send({"a": 1})
        self.assertWireError(cm.exception, "state")
        with self.assertRaises(WireError) as cm:
            wa.recv()
        self.assertWireError(cm.exception, "state")

    def test_handshake_only_once(self):
        wa, _, _, _ = self.connected()
        with self.assertRaises(WireError) as cm:
            wa.handshake(NODE_A, NODE_B, self.key, initiator=True)
        self.assertWireError(cm.exception, "state")

    def test_failed_handshake_cannot_retry(self):
        wa, _, fds, _ = self.make_wires(timeout=0.2)
        with self.assertRaises(WireError):
            wa.handshake(NODE_A, NODE_B, self.key, initiator=True)
        with self.assertRaises(WireError) as cm:
            wa.handshake(NODE_A, NODE_B, self.key, initiator=True)
        self.assertWireError(cm.exception, "state")
        self.assertTrue(wa.broken)

    def test_config_validation(self):
        wa, _, _, _ = self.make_wires()
        bad_calls = [
            (("node_" + "A" * 32, NODE_B, self.key), {"initiator": True}),
            (("node_" + "a" * 31, NODE_B, self.key), {"initiator": True}),
            (("peer_" + "a" * 32, NODE_B, self.key), {"initiator": True}),
            ((NODE_A, NODE_A, self.key), {"initiator": True}),
            ((NODE_A, NODE_B, self.key[:31]), {"initiator": True}),
            ((NODE_A, NODE_B, self.key.hex()), {"initiator": True}),
            ((NODE_A, NODE_B, self.key), {"initiator": 1}),
        ]
        for args, kw in bad_calls:
            with self.assertRaises(WireError) as cm:
                wa.handshake(*args, **kw)
            self.assertWireError(cm.exception, "config")
        # 参数错误不消耗握手机会。
        self.assertFalse(wa.broken)

        r, w = self.fd_pair()
        for t in (0, -1, float("nan"), float("inf"), True, "5"):
            with self.assertRaises(WireError) as cm:
                Wire(r, w, timeout=t)
            self.assertWireError(cm.exception, "config")
        with self.assertRaises(WireError) as cm:
            Wire(object(), w)
        self.assertWireError(cm.exception, "config")
        with self.assertRaises(WireError) as cm:
            Wire(-1, w)
        self.assertWireError(cm.exception, "config")


class TestDataRejects(PipeCase):
    def test_send_side_validation_keeps_connection(self):
        wa, wb, _, _ = self.connected()
        deep = {}
        cur = deep
        for _ in range(MAX_JSON_DEPTH):
            cur["d"] = {}
            cur = cur["d"]
        bad = [
            [1, 2],
            "str",
            {"x": float("nan")},
            {"x": float("inf")},
            {1: "int key"},
            {"x": {1, 2}},
            {"x": 2**63},
            {"x": "\ud800"},
            deep,
            {"blob": SECRET_MARK + "x" * MAX_FRAME_BYTES},
        ]
        for obj in bad:
            with self.assertRaises(WireError) as cm:
                wa.send(obj)
            self.assertIn(cm.exception.code, ("json", "size"))
            self.assertWireError(cm.exception, cm.exception.code)
        self.assertFalse(wa.broken)
        ok_depth = {}
        cur = ok_depth
        for _ in range(MAX_JSON_DEPTH - 1):
            cur["d"] = {}
            cur = cur["d"]
        res = run_parallel(lambda: wa.send(ok_depth), wb.recv)
        self.assertEqual(res[1][0], ok_depth)

    def _forged(self, envelope):
        """用发送方的合法会话密钥发出一个任意信封，验证接收方的严格解析。"""
        wa, wb, _, _ = self.connected(timeout=3)
        with wa._send_lock:
            wa._send_envelope(envelope, time.monotonic() + 3)
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertTrue(wb.broken)
        return cm.exception

    def test_recv_strict_json(self):
        m = SECRET_MARK.encode()
        cases = {
            b'{"seq":0,"dir":"i2r","body":{"a":"' + m + b'","a":1}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":NaN,"m":"' + m + b'"}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":Infinity}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":-Infinity}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":1e999}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":99999999999999999999999}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":"\xff' + m + b'"}}': "json",
            b'{"seq":0,"dir":"i2r","body":{"a":"\\ud800"}}': "json",
            b'{"seq":0,"dir":"i2r","body":[1]}': "json",
            b'{"seq":0,"dir":"i2r","body":{}, "seq":0}': "json",
            b'{"seq":0,"dir":"i2r","body":{},"x":1}': "protocol",
            b'{"seq":1,"dir":"i2r","body":{}}': "auth",
            b'{"seq":0,"dir":"r2i","body":{}}': "auth",
            b"not json " + m: "json",
        }
        for env, code in cases.items():
            with self.subTest(code=code, env=env[:40]):
                self.assertWireError(self._forged(env), code)

    def test_recv_too_deep(self):
        depth = MAX_JSON_DEPTH + 1
        body = b'{"d":' * depth + b"1" + b"}" * depth
        self.assertWireError(self._forged(b'{"seq":0,"dir":"i2r","body":' + body + b"}"), "json")
        very = 5000
        body = b"[" * very + b"]" * very
        self.assertWireError(self._forged(b'{"seq":0,"dir":"i2r","body":{"x":' + body + b"}}"), "json")

    def test_recv_oversize_frame_header(self):
        wa, wb, fds, _ = self.connected(timeout=2)
        os.write(fds["a_w"], _HDR.pack(MAX_FRAME_BYTES + 1))
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "size")
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "state")

    def test_tampered_data_frame(self):
        def mutate(idx, frame, _hist):
            if idx == 2:  # 0=hello, 1=confirm, 2=第一条数据帧
                ba = bytearray(frame)
                ba[-3] ^= 0x01
                return [bytes(ba)]
            return [frame]

        wa, wb, _, _ = self.connected(timeout=3, relay_a_to_b=mutate)
        wa.send({"v": SECRET_MARK})
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "auth")

    def test_replayed_frame(self):
        def mutate(idx, frame, hist):
            if idx == 3:
                return [hist[2]]  # 用第一条数据帧替换第二条
            return [frame]

        wa, wb, _, _ = self.connected(timeout=3, relay_a_to_b=mutate)
        wa.send({"n": 1})
        wa.send({"n": 2})
        self.assertEqual(wb.recv(), {"n": 1})
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "auth")

    def test_reordered_and_dropped_frames(self):
        held = []

        def reorder(idx, frame, _hist):
            if idx == 2:
                held.append(frame)
                return []
            if idx == 3:
                return [frame, held[0]]
            return [frame]

        wa, wb, _, _ = self.connected(timeout=3, relay_a_to_b=reorder)
        wa.send({"n": 1})
        wa.send({"n": 2})
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "auth")

        wa, wb, _, _ = self.connected(timeout=3, relay_a_to_b=lambda i, f, h: [] if i == 2 else [f])
        wa.send({"n": 1})
        wa.send({"n": 2})
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "auth")

    def test_reflected_frame_wrong_direction(self):
        wa, wb, fds, relay = self.connected(timeout=3, relay_a_to_b=lambda i, f, h: [f])
        wa.send({"n": 1})
        self.assertEqual(wb.recv(), {"n": 1})
        # 把 A 自己发出的帧（i2r, seq0）回灌给 A（期待 r2i, seq0）。
        os.write(fds["b_w"], relay.history[2])
        with self.assertRaises(WireError) as cm:
            wa.recv()
        self.assertWireError(cm.exception, "auth")

    def test_cross_session_replay(self):
        wa1, wb1, _, relay1 = self.connected(timeout=3, relay_a_to_b=lambda i, f, h: [f])
        wa1.send({"n": 1})
        self.assertEqual(wb1.recv(), {"n": 1})
        old = relay1.history[2]
        _, wb2, fds2, _ = self.connected(timeout=3)
        os.write(fds2["a_w"], old)
        with self.assertRaises(WireError) as cm:
            wb2.recv()
        self.assertWireError(cm.exception, "auth")


class TestTimeoutAndEof(PipeCase):
    def test_idle_recv_timeout_is_recoverable(self):
        wa, wb, _, _ = self.connected()
        t0 = time.monotonic()
        with self.assertRaises(WireError) as cm:
            wb.recv(timeout=0.2)
        self.assertWireError(cm.exception, "timeout")
        self.assertLess(time.monotonic() - t0, 2)
        self.assertFalse(wb.broken)
        res = run_parallel(lambda: wa.send({"after": "timeout"}), wb.recv)
        self.assertEqual(res[1][0], {"after": "timeout"})

    def test_partial_frame_timeout_breaks(self):
        wa, wb, fds, _ = self.connected()
        os.write(fds["a_w"], b"\x00\x00")
        with self.assertRaises(WireError) as cm:
            wb.recv(timeout=0.2)
        self.assertWireError(cm.exception, "timeout")
        self.assertTrue(wb.broken)
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "state")

    def test_partial_body_timeout_breaks(self):
        wa, wb, fds, _ = self.connected()
        os.write(fds["a_w"], _HDR.pack(100) + b"\x02" + b"z" * 10)
        with self.assertRaises(WireError) as cm:
            wb.recv(timeout=0.2)
        self.assertWireError(cm.exception, "timeout")
        self.assertTrue(wb.broken)

    def test_send_timeout_when_peer_not_reading(self):
        wa, _, _, _ = self.connected()
        with self.assertRaises(WireError) as cm:
            wa.send({"blob": "y" * (512 * 1024)}, timeout=0.3)
        self.assertWireError(cm.exception, "timeout")
        self.assertTrue(wa.broken)

    def test_handshake_timeout_no_peer(self):
        b_r, _ = self.fd_pair()
        _, b_w = self.fd_pair()
        wb = Wire(b_r, b_w, timeout=0.2)
        with self.assertRaises(WireError) as cm:
            wb.handshake(NODE_B, NODE_A, self.key, initiator=False)
        self.assertWireError(cm.exception, "timeout")

    def test_eof_at_frame_boundary(self):
        wa, wb, fds, _ = self.connected()
        self.release(fds["a_w"])
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "eof")
        self.assertTrue(wb.broken)

    def test_eof_mid_frame(self):
        wa, wb, fds, _ = self.connected()
        os.write(fds["a_w"], _HDR.pack(100) + b"\x02" + b"z" * 10)
        self.release(fds["a_w"])
        with self.assertRaises(WireError) as cm:
            wb.recv()
        self.assertWireError(cm.exception, "eof")

    def test_eof_during_handshake(self):
        b_r, t_w = self.fd_pair()
        _, b_w = self.fd_pair()
        wb = Wire(b_r, b_w, timeout=2)
        os.write(t_w, _HDR.pack(50) + b"\x01{")
        self.release(t_w)
        with self.assertRaises(WireError) as cm:
            wb.handshake(NODE_B, NODE_A, self.key, initiator=False)
        self.assertWireError(cm.exception, "eof")

    def test_send_after_peer_closed_reader(self):
        wa, _, fds, _ = self.connected()
        self.release(fds["b_r"])
        with self.assertRaises(WireError) as cm:
            wa.send({"x": 1})
        self.assertWireError(cm.exception, "eof")
        self.assertTrue(wa.broken)


if __name__ == "__main__":
    unittest.main()
