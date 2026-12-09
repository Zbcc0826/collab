"""Ticket C（12 工具同步等待与自动转异步、取消、EOF、分页查收与 CLI）验收测试。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from collab import adapters, cli, mcp_server, projects, registry, runners, schema


def _req(req_id: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def _ndjson_line(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


class _QueueReader:
    """线程安全伪 stdin：允许测试按严格交互时序喂入 NDJSON 帧并关闭触发 EOF。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._closed = False
        self._cond = threading.Condition()

    def push(self, payload: dict[str, Any]) -> None:
        raw = _ndjson_line(payload)
        with self._cond:
            self._buf.extend(raw)
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def readline(self, size: int = -1) -> bytes:
        with self._cond:
            while True:
                idx = self._buf.find(b"\n")
                if idx >= 0:
                    end = idx + 1 if size is None or size < 0 else min(idx + 1, size)
                    out = bytes(self._buf[:end])
                    del self._buf[:end]
                    return out
                if self._closed:
                    out = bytes(self._buf) if (size is None or size < 0) else bytes(self._buf[:size])
                    del self._buf[: len(out)]
                    return out
                self._cond.wait(timeout=0.5)


class McpAsyncWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self._old_root = os.environ.get("COLLAB_ROOT")
        os.environ["COLLAB_ROOT"] = str(self.root)
        registry.read(self.root)
        projects.ensure_default(self.root)

    def tearDown(self) -> None:
        current = threading.current_thread()
        for thread in list(threading.enumerate()):
            if thread is current or not thread.is_alive():
                continue
            if thread.name.startswith(("collab-mcp-wait", "collab-mcp-api", "collab-mcp-writer")):
                thread.join(timeout=3.0)
        with runners._DETACHED_LOCK:
            procs = list(runners._DETACHED_PROCS)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.wait(timeout=5.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        runners._reap_detached_workers()
        if self._old_root is None:
            os.environ.pop("COLLAB_ROOT", None)
        else:
            os.environ["COLLAB_ROOT"] = self._old_root
        self.tmp.cleanup()

    def _register_script_runner(self, runner_id: str, code: str) -> None:
        script = self.root / f"{runner_id.replace('-', '_')}.py"
        if not code.startswith("# -*- coding:"):
            code = "# -*- coding: utf-8 -*-\n" + code
        script.write_text(code, encoding="utf-8")
        adapters.register_runner(
            self.root,
            runner_id,
            [sys.executable, str(script), "{prompt}"],
            readonly=True,
            description=f"test runner {runner_id}",
            replace=True,
        )

    @staticmethod
    def _wait_terminal(root: Path, call_id: str, run_id: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, msg = schema.find_message(root, call_id)
            rec = schema.get_run_record(msg, run_id)
            if rec is not None and rec.get("status") in schema.TERMINAL_STATUSES:
                return msg
            time.sleep(0.03)
        raise TimeoutError(f"call {call_id} run {run_id} did not finish within {timeout}s")

    def test_fast_sync_run_leaves_awaiting_pickup_and_validation_rejects_out_of_range_wait(self) -> None:
        self._register_script_runner(
            "fast-cli",
            "import sys\nprint('fast-done:' + sys.argv[1].strip())\n",
        )
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy", default_wait_sec=45, max_wait_sec=50)

        # wait_sec 越界或负数直接报错，不静默裁剪
        for bad_wait in (-1, 51):
            bad_post = srv.call_tool("collab_run", {"id": "nonexistent", "wait_sec": bad_wait})
            self.assertTrue(bad_post["isError"], msg=bad_post)

        posted = srv.call_tool(
            "collab_post_call",
            {
                "to": "codex",
                "cli": "fast-cli",
                "subject": "快速任务",
                "prompt": "hello-sync",
                "force": True,
            },
        )
        self.assertFalse(posted["isError"], msg=posted)
        call_id = posted["structuredContent"]["id"]

        ran = srv.call_tool("collab_run", {"id": call_id, "no_feedback": True})
        self.assertFalse(ran["isError"], msg=ran)
        sc = ran["structuredContent"]
        self.assertEqual(sc["delivery_mode"], "sync")
        self.assertEqual(sc["status"], "done")
        self.assertEqual(sc["delivery_state"], "awaiting_pickup")
        self.assertIsNone(sc["acked_at"])
        self.assertTrue(sc["can_ack"])
        self.assertIn("fast-done:", sc["output_preview"]["text"])
        self.assertIn("hello-sync", sc["output_preview"]["text"])
        self.assertRegex(sc["run_id"], schema.RUN_ID_RE)
        self.assertRegex(sc["snapshot_id"], schema.SNAPSHOT_ID_RE)

    def test_wait_sec_escalation_already_running_and_idempotent_cas_force(self) -> None:
        gate = self.root / "gate.flag"
        started_flag = self.root / "started.flag"
        counter_file = self.root / "run_counter.txt"
        self._register_script_runner(
            "gated-cli",
            "from pathlib import Path\nimport sys, time\n"
            f"Path({str(started_flag)!r}).write_text('started', encoding='utf-8')\n"
            f"deadline = time.monotonic() + 8.0\n"
            f"while not Path({str(gate)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            f"cnt_p = Path({str(counter_file)!r})\n"
            "n = int(cnt_p.read_text(encoding='utf-8')) + 1 if cnt_p.exists() else 1\n"
            "cnt_p.write_text(str(n), encoding='utf-8')\n"
            "print(f'gated-output-{n}:' + sys.argv[1].strip())\n",
        )
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy", default_wait_sec=45, max_wait_sec=50)
        posted = srv.call_tool(
            "collab_post_call",
            {
                "to": "codex",
                "cli": "gated-cli",
                "subject": "长耗时任务",
                "prompt": "round1",
                "dispatch_mode": "manual",
                "force": True,
            },
        )
        self.assertFalse(posted["isError"], msg=posted)
        self.assertEqual(posted["structuredContent"]["call"]["dispatch_mode"], "manual")
        call_id = posted["structuredContent"]["id"]

        # 1) wait_sec=0 跳过等待，立即 async_escalated，且返回真实状态
        esc0 = srv.call_tool("collab_run", {"id": call_id, "wait_sec": 0, "idempotency_key": "k-round1", "no_feedback": True})
        self.assertFalse(esc0["isError"], msg=esc0)
        sc0 = esc0["structuredContent"]
        self.assertEqual(sc0["delivery_mode"], "async_escalated")
        self.assertIn(sc0["status"], ("starting", "running"))
        self.assertEqual(sc0["next_action"], "wait")
        run1 = sc0["run_id"]

        # 2) 同 idempotency_key 重试返回同一 run_id，不二次 spawn
        esc_idem = srv.call_tool(
            "collab_run",
            {"id": call_id, "wait_sec": 0.1, "idempotency_key": "k-round1", "no_feedback": True},
        )
        self.assertFalse(esc_idem["isError"], msg=esc_idem)
        self.assertEqual(esc_idem["structuredContent"]["run_id"], run1)
        self.assertTrue(esc_idem["structuredContent"]["reused"])

        # 3) 无 idempotency_key 重复 collab_run(force=False) 返回 typed already_running
        dup = srv.call_tool("collab_run", {"id": call_id, "wait_sec": 0.1, "no_feedback": True})
        self.assertTrue(dup["isError"], msg=dup)
        self.assertEqual(dup["structuredContent"]["error_code"], "already_running")
        self.assertEqual(dup["structuredContent"]["run_id"], run1)
        self.assertEqual(dup["structuredContent"]["next_action"], "wait")

        # 4) collab_wait(wait_sec=0) 纯只读查看仍运行
        waited0 = srv.call_tool("collab_wait", {"id": call_id, "run_id": run1, "wait_sec": 0})
        self.assertFalse(waited0["isError"], msg=waited0)
        self.assertEqual(waited0["structuredContent"]["delivery_mode"], "async_escalated")

        # 放行完成第 1 轮
        gate.write_text("go", encoding="utf-8")
        waited_done = srv.call_tool("collab_wait", {"id": call_id, "run_id": run1, "wait_sec": 8})
        self.assertFalse(waited_done["isError"], msg=waited_done)
        self.assertEqual(waited_done["structuredContent"]["delivery_mode"], "sync")
        self.assertEqual(waited_done["structuredContent"]["status"], "done")
        self.assertIsNone(waited_done["structuredContent"]["acked_at"])
        snap1 = waited_done["structuredContent"]["snapshot_id"]

        # 5) CAS force 重跑：错误 expected_run_id 被拒；正确 expected_run_id 开启第 2 轮且保留第 1 轮未确认记录
        bad_force = srv.call_tool("collab_run", {"id": call_id, "force": True, "expected_run_id": "run_wrong0000"})
        self.assertTrue(bad_force["isError"], msg=bad_force)
        self.assertEqual(bad_force["structuredContent"]["error_code"], "expected_run_mismatch")

        ok_force = srv.call_tool(
            "collab_run",
            {"id": call_id, "force": True, "expected_run_id": run1, "no_feedback": True, "wait_sec": 8},
        )
        self.assertFalse(ok_force["isError"], msg=ok_force)
        run2 = ok_force["structuredContent"]["run_id"]
        self.assertNotEqual(run2, run1)
        snap2 = ok_force["structuredContent"]["snapshot_id"]

        # 第 1 轮旧 snapshot_id 不能确认第 2 轮，但可按 (call_id, run1, snap1) 精准查收与确认
        stale_ack = srv.call_tool(
            "collab_pickup",
            {"id": call_id, "run_id": run2, "snapshot_id": snap1, "ack": True},
        )
        self.assertTrue(stale_ack["isError"], msg=stale_ack)
        self.assertEqual(stale_ack["structuredContent"]["error_code"], "expected_run_mismatch")

        ack1 = srv.call_tool(
            "collab_pickup",
            {"id": call_id, "run_id": run1, "snapshot_id": snap1, "ack": True},
        )
        self.assertFalse(ack1["isError"], msg=ack1)

        # 第 2 轮仍保持 awaiting_pickup
        listed = srv.call_tool("collab_pickup", {})
        self.assertEqual([item["run_id"] for item in listed["structuredContent"]["pending_pickups"]], [run2])
        ack2 = srv.call_tool(
            "collab_pickup",
            {"id": call_id, "run_id": run2, "snapshot_id": snap2, "ack": True},
        )
        self.assertFalse(ack2["isError"], msg=ack2)

    def test_dual_waiters_and_notifications_cancelled_suppresses_response_without_killing_worker(self) -> None:
        started_flag = self.root / "dual_started.flag"
        release_flag = self.root / "dual_release.flag"
        self._register_script_runner(
            "dual-cli",
            "from pathlib import Path\nimport sys, time\n"
            f"Path({str(started_flag)!r}).write_text('1', encoding='utf-8')\n"
            f"deadline = time.monotonic() + 8.0\n"
            f"while not Path({str(release_flag)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('dual-wait-finished')\n",
        )
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy", default_wait_sec=45, max_wait_sec=50)
        posted = srv.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "dual-cli", "subject": "双 waiter 测试", "prompt": "go", "force": True},
        )
        call_id = posted["structuredContent"]["id"]

        # 0.1s 后异步升级，拿到 run_id
        esc = srv.call_tool("collab_run", {"id": call_id, "wait_sec": 0.1, "no_feedback": True})
        self.assertEqual(esc["structuredContent"]["delivery_mode"], "async_escalated")
        run_id = esc["structuredContent"]["run_id"]

        reader = _QueueReader()
        out = io.BytesIO()
        srv_thread = threading.Thread(target=lambda: srv.serve_stdio(reader, out), daemon=True)
        srv_thread.start()

        # 同时发起两个 collab_wait，并额外发畸形与未知 requestId 取消通知
        reader.push(_req("w1", "collab_wait", {"id": call_id, "run_id": run_id, "wait_sec": 10}))
        reader.push(_req("w2", "collab_wait", {"id": call_id, "run_id": run_id, "wait_sec": 10}))
        reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "unknown-id"}})
        reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": True}})
        time.sleep(0.12)
        reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "w1", "reason": "client timeout"}})
        time.sleep(0.08)

        # 放行 worker，确认 w2 收到 sync 终态响应且 worker 未被中止
        release_flag.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 8.0
        responses: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            text = out.getvalue().decode("utf-8")
            lines = [json.loads(line) for line in text.splitlines() if line.strip()]
            responses = lines
            if any(r.get("id") == "w2" for r in responses):
                break
            time.sleep(0.03)
        reader.close()
        srv_thread.join(timeout=3.0)
        self.assertFalse(srv_thread.is_alive())

        ids = [r.get("id") for r in responses]
        self.assertNotIn("w1", ids)
        self.assertIn("w2", ids)
        w2_res = next(r for r in responses if r.get("id") == "w2")["result"]
        self.assertFalse(w2_res["isError"], msg=w2_res)
        self.assertEqual(w2_res["structuredContent"]["delivery_mode"], "sync")
        self.assertEqual(w2_res["structuredContent"]["status"], "done")
        self.assertIsNone(w2_res["structuredContent"]["acked_at"])

    def test_cancel_before_admission_prevents_spawn_and_eof_leaves_worker_alive(self) -> None:
        marker = self.root / "should_not_spawn.flag"
        self._register_script_runner(
            "no-spawn-cli",
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('spawned', encoding='utf-8')\nprint('ok')\n",
        )
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        c_abort = srv.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "no-spawn-cli", "subject": "占位前取消", "prompt": "x", "force": True},
        )["structuredContent"]["id"]

        # 排队前取消：阻塞 _tool_run 入口直到 notifications/cancelled 到达
        entered = threading.Event()
        gate = threading.Event()
        orig_find = schema.find_message

        def delayed_find(root: Path, message_id: str) -> tuple[Path, dict[str, Any]]:
            if message_id == c_abort:
                entered.set()
                gate.wait(timeout=3.0)
            return orig_find(root, message_id)

        reader = _QueueReader()
        out = io.BytesIO()
        with patch.object(schema, "find_message", side_effect=delayed_find):
            t = threading.Thread(target=lambda: srv.serve_stdio(reader, out), daemon=True)
            t.start()
            reader.push(_req(101, "collab_run", {"id": c_abort, "wait_sec": 10, "no_feedback": True}))
            self.assertTrue(entered.wait(timeout=3.0))
            reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 101}})
            time.sleep(0.05)
            gate.set()
            time.sleep(0.15)
            reader.close()
            t.join(timeout=3.0)
        self.assertFalse(marker.exists())
        self.assertEqual(out.getvalue().strip(), b"")

        # 占位后遇 EOF：serve_stdio 快速退出，worker 继续完工落盘
        eof_started = self.root / "eof_started.flag"
        eof_release = self.root / "eof_release.flag"
        self._register_script_runner(
            "eof-cli",
            "from pathlib import Path\nimport time\n"
            f"Path({str(eof_started)!r}).write_text('1', encoding='utf-8')\n"
            f"deadline = time.monotonic() + 8.0\n"
            f"while not Path({str(eof_release)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('finished-after-eof')\n",
        )
        c_eof = srv.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "eof-cli", "subject": "EOF 后继续完工", "prompt": "y", "force": True},
        )["structuredContent"]["id"]

        r2 = _QueueReader()
        o2 = io.BytesIO()
        t2 = threading.Thread(target=lambda: srv.serve_stdio(r2, o2), daemon=True)
        t2.start()
        r2.push(_req(202, "collab_run", {"id": c_eof, "wait_sec": 30, "no_feedback": True}))
        deadline = time.monotonic() + 5.0
        while not eof_started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(eof_started.exists())
        close_t0 = time.monotonic()
        r2.close()
        t2.join(timeout=2.0)
        self.assertFalse(t2.is_alive())
        self.assertLess(time.monotonic() - close_t0, 1.5)
        self.assertEqual(o2.getvalue().strip(), b"")

        eof_release.write_text("go", encoding="utf-8")
        final_msg = self._wait_terminal(self.root, c_eof)
        self.assertEqual(final_msg["status"], "done")
        self.assertEqual(schema.project_delivery_state(final_msg), "awaiting_pickup")

    def test_pickup_cursor_codepoint_pagination_budget_and_explicit_ack(self) -> None:
        # Unicode 多字节中文与 emoji 混合输出
        payload_text = "你好🚀世界✅ABCDE"
        self._register_script_runner(
            "uni-cli",
            f"print({payload_text!r})\n",
        )
        agy = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        codex_srv = mcp_server.CollabMCPServer(self.root, default_agent="codex")

        call_ids: list[str] = []
        run_ids: list[str] = []
        for idx in range(3):
            cid = agy.call_tool(
                "collab_post_call",
                {"to": "codex", "cli": "uni-cli", "subject": f"交付-{idx}", "prompt": f"p-{idx}", "force": True},
            )["structuredContent"]["id"]
            ran = agy.call_tool("collab_run", {"id": cid, "no_feedback": False, "wait_sec": 10})
            self.assertEqual(ran["structuredContent"]["status"], "done")
            call_ids.append(cid)
            run_ids.append(ran["structuredContent"]["run_id"])
            time.sleep(0.01)

        # 键集分页：limit=1 读取第 1 页后 ack 第 1 页，再按 cursor 读第 2 页不丢不重
        page1 = agy.call_tool("collab_pickup", {"limit": 1})
        self.assertFalse(page1["isError"], msg=page1)
        p1 = page1["structuredContent"]
        self.assertEqual(p1["total_pending"], 3)
        self.assertEqual(len(p1["pending_pickups"]), 1)
        self.assertTrue(p1["has_more"])
        first_item = p1["pending_pickups"][0]

        acked_first = agy.call_tool(
            "collab_pickup",
            {"id": first_item["id"], "run_id": first_item["run_id"], "snapshot_id": first_item["snapshot_id"], "ack": True},
        )
        self.assertFalse(acked_first["isError"], msg=acked_first)

        page2 = agy.call_tool("collab_pickup", {"limit": 1, "cursor": p1["next_cursor"]})
        self.assertFalse(page2["isError"], msg=page2)
        p2 = page2["structuredContent"]
        self.assertEqual(len(p2["pending_pickups"]), 1)
        self.assertNotEqual(p2["pending_pickups"][0]["id"], first_item["id"])
        self.assertTrue(p2["has_more"])

        # 列表模式传 ack=true 被拒
        self.assertTrue(agy.call_tool("collab_pickup", {"ack": True})["isError"])

        # 码点切片与末页不自动 ack（覆盖含 report_summary）
        c0, r0 = next((cid, rid) for cid, rid in zip(call_ids, run_ids) if cid != first_item["id"])
        slc1 = agy.call_tool("collab_pickup", {"id": c0, "run_id": r0, "max_output_chars": 200})
        self.assertFalse(slc1["isError"], msg=slc1)
        s1 = slc1["structuredContent"]
        snap0 = s1["snapshot_id"]
        self.assertFalse(s1["output_preview"]["has_more"])
        # 末页仍为 awaiting_pickup（无隐式自动 ack）
        self.assertEqual(s1["delivery_state"], "awaiting_pickup")
        self.assertFalse(s1["acked"])

        # 续页验证 Unicode 码点偏移精确性（offset_chars > 0 必须传 run_id + snapshot_id）
        self.assertTrue(agy.call_tool("collab_pickup", {"id": c0, "offset_chars": 2})["isError"])
        _, msg0 = schema.find_message(self.root, c0)
        part_a = mcp_server.build_pickup_detail(
            self.root, msg0, run_id=r0, snapshot_id=snap0, offset_chars=0, max_output_chars=4, viewer="agy", is_locked=True,
        )
        self.assertEqual(part_a["output_preview"]["text"], "你好🚀世")
        self.assertEqual(part_a["output_preview"]["next_offset"], 4)
        self.assertTrue(part_a["output_preview"]["has_more"])

        part_b = mcp_server.build_pickup_detail(
            self.root, msg0, run_id=r0, snapshot_id=snap0, offset_chars=4, max_output_chars=20, viewer="agy", is_locked=True,
        )
        self.assertEqual(part_b["output_preview"]["text"].strip(), "界✅ABCDE")
        self.assertFalse(part_b["output_preview"]["has_more"])

        # 极小响应预算下按码点收缩，绝不丢 snapshot_id 与 next_offset
        big_out = "测试内容🚀" * 1500
        self._register_script_runner("big-cli", f"print({big_out!r})\n")
        cbig = agy.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "big-cli", "subject": "预算收缩", "prompt": "big", "force": True},
        )["structuredContent"]["id"]
        rbig = agy.call_tool("collab_run", {"id": cbig, "no_feedback": True})["structuredContent"]
        _, msg_big = schema.find_message(self.root, cbig)
        bounded = mcp_server.build_pickup_detail(
            self.root,
            msg_big,
            run_id=rbig["run_id"],
            snapshot_id=rbig["snapshot_id"],
            max_output_chars=10_000,
            viewer="agy",
            is_locked=True,
            max_response_bytes=6_000,
        )
        self.assertTrue(bounded["output_preview"]["budget_clamped"])
        self.assertTrue(bounded["output_preview"]["has_more"])
        self.assertEqual(bounded["snapshot_id"], rbig["snapshot_id"])
        self.assertLess(bounded["output_preview"]["next_offset"], bounded["output_preview"]["total_chars"])

        # 接收方不能 ack（仅发起方 from==agy 可 ack），且缺 snapshot_id 被拒
        self.assertTrue(
            codex_srv.call_tool("collab_pickup", {"id": c0, "run_id": r0, "snapshot_id": snap0, "ack": True})["isError"]
        )
        self.assertTrue(agy.call_tool("collab_pickup", {"id": c0, "run_id": r0, "ack": True})["isError"])

        # 无产物 cancelled 终态轮次凭 manifest snapshot_id 允许显式确认
        c_can = agy.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "uni-cli", "subject": "未运行先取消", "prompt": "x", "force": True},
        )["structuredContent"]["id"]
        # 先预占位再在未认领前 cancel，制造 managed cancelled + artifact_available=False 轮次
        pre = runners.preclaim_run(self.root, c_can, managed=True)
        runners.cancel_call(self.root, c_can, "cancelled before start", run_id=pre["run_id"])
        _, msg_can = schema.find_message(self.root, c_can)
        can_snap = schema.get_run_record(msg_can, pre["run_id"])["snapshot_id"]
        ack_can = agy.call_tool(
            "collab_pickup",
            {"id": c_can, "run_id": pre["run_id"], "snapshot_id": can_snap, "ack": True},
        )
        self.assertFalse(ack_can["isError"], msg=ack_can)
        self.assertEqual(ack_can["structuredContent"]["delivery_state"], "picked_up")

    def test_guide_context_discovery_and_api_chat_max_wait_guard(self) -> None:
        self._register_script_runner("disc-cli", "print('discovery-ok')\n")
        agy = mcp_server.CollabMCPServer(self.root, default_agent="agy", default_wait_sec=45, max_wait_sec=50)
        shared = mcp_server.CollabMCPServer(self.root, default_wait_sec=45, max_wait_sec=50)

        cid = agy.call_tool(
            "collab_post_call",
            {"to": "codex", "cli": "disc-cli", "subject": "被动发现测试", "prompt": "go", "force": True},
        )["structuredContent"]["id"]
        ran = agy.call_tool("collab_run", {"id": cid, "no_feedback": True})["structuredContent"]

        # 共享模式不传 agent 时不泄露个人待收件
        g_shared_no_agent = shared.call_tool("collab_guide", {"include_models": False})
        self.assertEqual(g_shared_no_agent["structuredContent"]["pickup_scope"], "omitted_shared_no_agent")
        self.assertEqual(g_shared_no_agent["structuredContent"]["pending_pickups"], [])

        # 锁定模式下 guide & context 均带出 pending_pickups 与 recent_deliveries
        g_agy = agy.call_tool("collab_guide", {"include_models": False})
        self.assertEqual(g_agy["structuredContent"]["pending_pickups_total"], 1)
        self.assertEqual(g_agy["structuredContent"]["awaiting_my_ack_count"], 1)
        self.assertIn("待查收交付", g_agy["content"][0]["text"])

        ctx = agy.call_tool("collab_context", {"project": "default"})
        self.assertEqual(ctx["structuredContent"]["pending_pickups_total"], 1)
        self.assertIn("待查收", ctx["content"][0]["text"])

        pickup_list = agy.call_tool("collab_pickup", {})
        for result in (g_agy, ctx, pickup_list):
            note = result["structuredContent"]["pickup_note"]
            text = result["content"][0]["text"]
            self.assertEqual(text.splitlines()[1], note)
            self.assertIn("读取后状态仍为「待查收」", note)
            self.assertIn("collab_pickup(id=..., run_id=..., snapshot_id=..., ack=True)", note)

        # 确认后 Case C recent_deliveries 依然保留记录
        agy.call_tool(
            "collab_pickup",
            {"id": cid, "run_id": ran["run_id"], "snapshot_id": ran["snapshot_id"], "ack": True},
        )
        g_after = agy.call_tool("collab_guide", {"include_models": False})
        self.assertEqual(g_after["structuredContent"]["pending_pickups_total"], 0)
        self.assertNotIn("pickup_note", g_after["structuredContent"])
        self.assertEqual(g_after["structuredContent"]["recent_deliveries_total"], 1)

        # collab_api_chat 在 max_wait_sec=50 时，默认 timeout=120 或显式 timeout=60 均直接报错引导异步工单
        api_default_over = agy.call_tool("collab_api_chat", {"model": "m1", "prompt": "hi"})
        self.assertTrue(api_default_over["isError"], msg=api_default_over)
        self.assertIn("collab_post_call", api_default_over["content"][0]["text"])

        api_explicit_over = agy.call_tool("collab_api_chat", {"model": "m1", "prompt": "hi", "timeout_sec": 60})
        self.assertTrue(api_explicit_over["isError"], msg=api_explicit_over)

        with patch.object(runners, "_complete_api", return_value="ok-30s"):
            api_ok = agy.call_tool("collab_api_chat", {"model": "m1", "prompt": "hi", "timeout_sec": 30})
        self.assertFalse(api_ok["isError"], msg=api_ok)
        self.assertEqual(api_ok["structuredContent"]["text"], "ok-30s")

    def test_cli_detach_dispatch_mode_pickup_and_followup(self) -> None:
        self._register_script_runner("cli-echo", "import sys\nprint('cli-detached:' + sys.argv[1].strip())\n")

        def run_cli(argv: list[str]) -> tuple[int, str, str]:
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(argv)
            return rc, out.getvalue(), err.getvalue()

        rc_post, out_post, err_post = run_cli([
            "post", "call", "--from", "agy", "--to", "codex", "--cli", "cli-echo",
            "--dispatch-mode", "manual", "--subject", "CLI 异步测试", "--prompt", "hi-cli", "--force",
        ])
        self.assertEqual(rc_post, 0, msg=err_post)
        msg_id = out_post.splitlines()[0].strip()
        _, posted_msg = schema.find_message(self.root, msg_id)
        self.assertEqual(posted_msg["call"]["dispatch_mode"], "manual")

        # --detach 与 --worker 互斥
        rc_conflict, _, _ = run_cli(["run", "--detach", "--worker", msg_id])
        self.assertEqual(rc_conflict, 2)

        rc_det, out_det, err_det = run_cli(["run", "--detach", "--no-feedback", msg_id])
        self.assertEqual(rc_det, 0, msg=err_det)
        det_json = json.loads(out_det)
        self.assertEqual(det_json["id"], msg_id)
        run_id = det_json["run_id"]
        self._wait_terminal(self.root, msg_id, run_id)

        rc_list, out_list, err_list = run_cli(["pickup", "--agent", "agy", "--json"])
        self.assertEqual(rc_list, 0, msg=err_list)
        listed = json.loads(out_list)
        self.assertEqual(listed["total_pending"], 1)
        self.assertIn("读取后状态仍为「待查收」", listed["pickup_note"])
        self.assertIn("--snapshot-id <snapshot_id> --ack", listed["pickup_note"])

        rc_ctx, out_ctx, err_ctx = run_cli(["context", "--project", "default", "--agent", "agy"])
        self.assertEqual(rc_ctx, 0, msg=err_ctx)
        self.assertEqual(out_ctx.splitlines()[0], listed["pickup_note"])
        self.assertIn("[done·待查收]", out_ctx)

        rc_read, out_read, err_read = run_cli(["pickup", msg_id, "--run-id", run_id, "--json"])
        self.assertEqual(rc_read, 0, msg=err_read)
        detail = json.loads(out_read)
        self.assertIn("cli-detached:", detail["output_preview"]["text"])
        self.assertIn("hi-cli", detail["output_preview"]["text"])
        self.assertFalse(detail["acked"])

        rc_fol, out_fol, err_fol = run_cli(["followup", msg_id, "--run-id", run_id, "--json"])
        self.assertEqual(rc_fol, 0, msg=err_fol)
        fol_json = json.loads(out_fol)
        self.assertTrue(fol_json["acked"])
        self.assertEqual(fol_json["acked_by"], "user")


if __name__ == "__main__":
    unittest.main()
