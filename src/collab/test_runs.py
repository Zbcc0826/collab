"""工单 B 回归测试：每轮交付清单、预占位握手、Detached Worker、O_NOFOLLOW fd 链与 dispatch_mode。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collab import adapters, projects, pulse, registry, runners, schema, watch


class TicketBRunsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[2]
        self._tmp = tempfile.TemporaryDirectory(dir=self._repo)
        self.root = Path(self._tmp.name)
        self._old_env = {
            key: os.environ.get(key)
            for key in ("COLLAB_ROOT", "COLLAB_CODEX_PROBE", "COLLAB_AGY_LIVE_QUOTA_DISABLE", "COLLAB_CODEX_SESSIONS_DIR")
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")
        registry.read(self.root)
        projects.ensure_default(self.root)

    def tearDown(self) -> None:
        for key, val in self._old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp.cleanup()

    def _post_call(self, *, cli_name: str = "codex", dispatch_mode: str | None = None, prompt: str = "测试任务", **extra) -> dict:
        call_block = {"cli": cli_name, "prompt": prompt}
        if dispatch_mode is not None:
            call_block["dispatch_mode"] = dispatch_mode
        call_block.update(extra.pop("call_extra", {}))
        payload = {
            "v": 1,
            "kind": "call",
            "from": "agy",
            "to": "codex",
            "subject": "工单 B 测试",
            "body": "",
            "call": call_block,
        }
        payload.update(extra)
        return schema.post_message(self.root, payload)

    def test_dispatch_mode_normalization_and_watch_dual_gate(self) -> None:
        cwd = str(self.root)
        inp = str(self.root / "in.md")
        Path(inp).write_text("task\n", encoding="utf-8")
        out = str(self.root / "out.txt")
        self.assertEqual(schema.validate_call({"cli": "codex", "input_path": inp, "output_path": out, "cwd": cwd})["dispatch_mode"], "auto")
        self.assertEqual(schema.validate_call({"cli": "codex", "input_path": inp, "output_path": out, "cwd": cwd, "dispatch_mode": "sync"})["dispatch_mode"], "auto")
        self.assertEqual(schema.validate_call({"cli": "codex", "input_path": inp, "output_path": out, "cwd": cwd, "dispatch_mode": "async"})["dispatch_mode"], "manual")
        with self.assertRaisesRegex(ValueError, "dispatch_mode"):
            self._post_call(dispatch_mode="invalid-mode")

        # 注册只读自定义 runner 且将 codex 设成 dispatch，以便观察 watch --dispatch 跳过策略
        script = self.root / "echo_agent.py"
        script.write_text("import sys; print('echo:' + sys.argv[1].strip())\n", encoding="utf-8")
        adapters.register_runner(self.root, "ro-echo", [sys.executable, str(script), "{prompt}"], readonly=True)
        registry.set_wake_mode(self.root, "codex", "dispatch")

        c_manual = self._post_call(cli_name="ro-echo", dispatch_mode="manual")
        c_legacy_async = self._post_call(cli_name="ro-echo", dispatch_mode="async")
        c_auto = self._post_call(cli_name="ro-echo", dispatch_mode="auto")

        # 扫描与抢占双门禁：c_manual 与兼容旧值 async 均在扫描跳过；仅 c_auto 被执行
        res = watch.watch_once(self.root, agent="codex", dispatch=True, max_errors=1)
        self.assertEqual([d["id"] for d in res["dispatched"]], [c_auto["id"]])
        self.assertEqual(res["consecutive_errors"], 0)
        self.assertFalse(res["circuit_open"])
        skipped_reasons = {s["id"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(skipped_reasons[c_manual["id"]], "dispatch_mode_manual")
        self.assertEqual(skipped_reasons[c_legacy_async["id"]], "dispatch_mode_manual")

        # 模拟并发：pending 任务被抢占成 starting，watch --dispatch 应记为 typed skip 而非熔断错误
        c_busy = self._post_call(cli_name="ro-echo", dispatch_mode="auto")
        runners.preclaim_run(self.root, c_busy["id"])
        # preclaim 后 status 变成 starting 不再进入 pending 扫描；再测在 run_saved 时触发 AlreadyRunningError
        c_race = self._post_call(cli_name="ro-echo", dispatch_mode="auto")
        orig_run = runners.run_saved

        def flip_to_busy(root, mid, **kw):
            if mid == c_race["id"]:
                raise runners.AlreadyRunningError("busy", run_id="run_20261206T000000Z_busy1234")
            return orig_run(root, mid, **kw)

        with patch.object(watch.runners, "run_saved", side_effect=flip_to_busy):
            res_race = watch.watch_once(self.root, agent="codex", dispatch=True, max_errors=1)
        self.assertEqual(res_race["consecutive_errors"], 0)
        self.assertFalse(res_race["circuit_open"])
        self.assertEqual({s["id"]: s["reason"] for s in res_race["skipped"]}[c_race["id"]], "already_running")

        # 若扫描为 auto 后在进锁前被改成 manual，ManualDispatchError 同样跳过且不计错
        c_flip = self._post_call(cli_name="ro-echo", dispatch_mode="auto")

        def flip_manual(root, mid, **kw):
            if mid == c_flip["id"]:
                raise runners.ManualDispatchError()
            return orig_run(root, mid, **kw)

        with patch.object(watch.runners, "run_saved", side_effect=flip_manual):
            res_flip = watch.watch_once(self.root, agent="codex", dispatch=True, max_errors=1)
        self.assertEqual(res_flip["consecutive_errors"], 0)
        self.assertEqual({s["id"]: s["reason"] for s in res_flip["skipped"]}[c_flip["id"]], "dispatch_mode_manual")

    def test_preclaim_stale_recovery_revoke_and_cancel(self) -> None:
        msg = self._post_call()
        c1 = runners.preclaim_run(self.root, msg["id"], starting_ttl_sec=5.0)
        run1 = c1["run_id"]

        # starting 状态拒绝重复 preclaim，抛出 AlreadyRunningError 并附带当前 run_id
        with self.assertRaises(runners.AlreadyRunningError) as cm:
            runners.preclaim_run(self.root, msg["id"])
        self.assertEqual(cm.exception.run_id, run1)

        # 未认领的 starting 可被 cancel_call(run_id=...) 直接中止，且不匹配 run_id 报 ExpectedRunMismatchError
        with self.assertRaises(runners.ExpectedRunMismatchError):
            runners.cancel_call(self.root, msg["id"], run_id="run_20261206T000000Z_wrong001")
        cancelled = runners.cancel_call(self.root, msg["id"], "取消占位", run_id=run1)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(schema.get_run_record(cancelled, run1)["status"], "cancelled")
        self.assertEqual(schema.project_delivery_state(cancelled), "none")

        # 另一条工单：验证过期占位回收与撤销后迟到 worker 拒绝执行
        msg2 = self._post_call()
        claimed2 = runners.preclaim_run(self.root, msg2["id"], starting_ttl_sec=1.0)
        run2 = claimed2["run_id"]
        path2 = claimed2["path"]
        rec2 = schema.load_message(path2)
        rec2["starting_expires_at"] = "2000-01-01T00:00:00+00:00"
        schema.write_message(path2, rec2)

        # 过期后再次 preclaim 安全接管产生 run3，run2 记录收敛为 error
        claimed3 = runners.preclaim_run(self.root, msg2["id"])
        run3 = claimed3["run_id"]
        self.assertNotEqual(run3, run2)
        loaded2 = schema.load_message(path2)
        self.assertEqual(schema.get_run_record(loaded2, run2)["status"], "error")
        self.assertEqual(loaded2["active_run_id"], run3)

        # 撤销 run3 后，迟到 worker 带 run3 认领必须直接 claim_lost
        revoked, _ = runners.revoke_starting_slot(self.root, msg2["id"], run3, reason="test_revoke")
        self.assertTrue(revoked)
        with self.assertRaises(runners.RunConflict) as cm_lost:
            runners.run_saved(self.root, msg2["id"], claim_run_id=run3, managed=True)
        self.assertEqual(cm_lost.exception.code, "claim_lost")

    def test_start_detached_run_real_worker_and_handshake_failures(self) -> None:
        script = self.root / "fast_worker.py"
        script.write_text(
            "import sys\nprint('多字节输出 中文😀 alpha token=synthetic-secret-xyz')\n",
            encoding="utf-8",
        )
        adapters.register_runner(self.root, "fast-echo", [sys.executable, str(script), "{prompt}"], readonly=True)

        msg = self._post_call(cli_name="fast-echo", prompt="请回显")
        res = runners.start_detached_run(self.root, msg["id"], handshake_timeout_sec=5.0)
        self.assertIn(res["state"], ("running", "terminal"))
        run_id = res["run_id"]
        import time as _time
        deadline = _time.monotonic() + 10.0
        cur_msg = res["message"]
        while cur_msg.get("status") not in schema.TERMINAL_STATUSES and _time.monotonic() < deadline:
            _time.sleep(0.02)
            cur_msg = schema.find_message(self.root, msg["id"])[1]
        runners._reap_detached_workers()
        run_rec = schema.get_run_record(cur_msg, run_id)
        self.assertIsNotNone(run_rec)
        assert run_rec is not None
        self.assertEqual(run_rec["status"], "done")
        self.assertTrue(run_rec["artifact_available"])
        self.assertEqual(schema.project_delivery_state(cur_msg), "awaiting_pickup")

        # 校验目录/文件权限与 runner.log
        run_dir = self.root / "projects/default/artifacts" / msg["id"] / "runs" / run_id
        self.assertEqual(os.stat(run_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(run_dir / "runner.log").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(run_dir / "snapshot.txt").st_mode & 0o777, 0o600)
        snap_text = (run_dir / "snapshot.txt").read_text(encoding="utf-8")
        self.assertNotIn("synthetic-secret-xyz", snap_text)
        self.assertIn("token=***", snap_text)
        log_text = runners.read_runner_log(self.root, res["runner_log_path"])
        self.assertIn('"event": "finished"', log_text)
        self.assertTrue((self.root / "projects/default/.summary.dirty").is_file())

        # 启动前 worker 非零退出 -> 撤销占位 + exec_failed
        m_fail = self._post_call(cli_name="fast-echo")

        class DeadProc:
            def poll(self):
                return 17

        with self.assertRaises(runners.RunConflict) as cm_dead:
            runners.start_detached_run(
                self.root,
                m_fail["id"],
                popen=lambda *a, **kw: DeadProc(),
                handshake_timeout_sec=0.3,
            )
        self.assertEqual(cm_dead.exception.code, "exec_failed")
        self.assertEqual(schema.find_message(self.root, m_fail["id"])[1]["status"], "error")

        # spawn 权限拒绝 -> spawn_denied + 撤销占位
        m_denied = self._post_call(cli_name="fast-echo")
        with self.assertRaises(runners.RunConflict) as cm_denied:
            runners.start_detached_run(
                self.root,
                m_denied["id"],
                popen=lambda *a, **kw: (_ for _ in ()).throw(PermissionError("blocked")),
            )
        self.assertEqual(cm_denied.exception.code, "spawn_denied")
        self.assertEqual(schema.find_message(self.root, m_denied["id"])[1]["status"], "error")

        # 握手超时且无人认领 -> start_timeout + 撤销占位
        m_timeout = self._post_call(cli_name="fast-echo")

        class HangingUnclaimed:
            def poll(self):
                return None

        t = [0.0]

        def fake_clock() -> float:
            t[0] += 0.03
            return t[0]

        with self.assertRaises(runners.RunConflict) as cm_to:
            runners.start_detached_run(
                self.root,
                m_timeout["id"],
                popen=lambda *a, **kw: HangingUnclaimed(),
                handshake_timeout_sec=0.05,
                clock=fake_clock,
                sleeper=lambda _s: None,
            )
        self.assertEqual(cm_to.exception.code, "start_timeout")
        self.assertEqual(schema.find_message(self.root, m_timeout["id"])[1]["status"], "error")

    def test_cas_force_idempotency_snapshot_pagination_ack_and_pulse_dedupe(self) -> None:
        p0 = pulse.check_pulse(self.root, commit=True)
        self.assertTrue(p0["ok"])

        msg = self._post_call(prompt="一轮任务")
        with patch.object(runners, "execute_call", return_value=(0, "中文第1段😀结束。\n", "")):
            m1 = runners.run_saved(self.root, msg["id"], managed=True)
        run1 = m1["active_run_id"]
        snap1 = schema.get_run_record(m1, run1)["snapshot_id"]
        self.assertEqual(schema.project_delivery_state(m1), "awaiting_pickup")

        # pulse 首次进入 awaiting_pickup 应带 dedupe_key（call 位于收件箱 inbox/codex）
        p1 = pulse.check_pulse(self.root, commit=True)
        self.assertTrue(p1["changed"])
        call_events = [c for c in p1["changes"] if c["id"] == msg["id"]]
        self.assertEqual(len(call_events), 1)
        self.assertEqual(call_events[0]["dedupe_key"], f"{msg['id']}:{run1}:entered_awaiting_pickup")

        # 同轮次幂等 report 不应重复发第二封回执
        rep_id_1, st_1 = runners._deliver_report_safe(self.root, m1, stdout="x", run_id=run1)
        rep_id_2, st_2 = runners._deliver_report_safe(self.root, m1, stdout="x", run_id=run1)
        self.assertEqual((rep_id_1, st_1), (rep_id_2, st_2))
        reports = schema.list_messages(self.root, to="agy", kind="report")
        self.assertEqual([r["id"] for r in reports if r["report"].get("run_id") == run1], [rep_id_1])

        # CAS --force：预期 run_id 不匹配报错；匹配 + idempotency_key 可幂等重用且保留未确认 run1
        with self.assertRaises(runners.ExpectedRunMismatchError):
            runners.run_saved(
                self.root,
                msg["id"],
                force=True,
                expected_run_id="run_20261206T000000Z_stale999",
                managed=True,
            )
        with patch.object(runners, "execute_call", return_value=(0, "二轮产出-甲乙丙丁戊", "")):
            m2 = runners.run_saved(
                self.root,
                msg["id"],
                force=True,
                expected_run_id=run1,
                idempotency_key="retry-key-1",
                managed=True,
                no_feedback=True,
            )
        run2 = m2["active_run_id"]
        self.assertNotEqual(run2, run1)
        # --no-feedback 不投递 report，但交付清单仍完整保存
        run2_rec = schema.get_run_record(m2, run2)
        self.assertEqual(run2_rec["report_delivery_state"], "skipped")
        snap2 = run2_rec["snapshot_id"]
        self.assertTrue(snap2)

        # 同一 idempotency_key 重试返回同一 run2，不产生第 3 轮
        with patch.object(runners, "execute_call", side_effect=AssertionError("should not rerun")):
            reused = runners.run_saved(
                self.root,
                msg["id"],
                force=True,
                expected_run_id=run1,
                idempotency_key="retry-key-1",
                managed=True,
            )
        self.assertEqual(len(schema.get_call_runs(reused)), 2)
        self.assertEqual(reused["active_run_id"], run2)

        # run1 仍保留且未 ack；用旧 snap1 试图 ack run2 被拒；显式 ack run1 不影响 run2
        self.assertEqual(schema.project_delivery_state(reused, schema.get_run_record(reused, run1)), "awaiting_pickup")
        with self.assertRaises(runners.ExpectedRunMismatchError):
            runners.ack_delivery(self.root, msg["id"], run_id=run2, snapshot_id=snap1, acked_by="agy")
        ack1 = runners.ack_delivery(self.root, msg["id"], run_id=run1, snapshot_id=snap1, acked_by="agy")
        self.assertFalse(ack1["already_acked"])
        self.assertEqual(schema.project_delivery_state(ack1["message"], schema.get_run_record(ack1["message"], run1)), "picked_up")
        self.assertEqual(schema.project_delivery_state(ack1["message"], schema.get_run_record(ack1["message"], run2)), "awaiting_pickup")
        self.assertNotIn("followup_acked_at", ack1["message"])

        # 重试同一 ack 幂等返回 already_acked=True
        ack1_again = runners.ack_delivery(self.root, msg["id"], run_id=run1, snapshot_id=snap1, acked_by="agy")
        self.assertTrue(ack1_again["already_acked"])

        # 先刷新 pulse 基线后确认 run2，pulse 不应触发冗余 modified/完工通知
        pulse.check_pulse(self.root, commit=True)
        runners.ack_delivery(self.root, msg["id"], run_id=run2, snapshot_id=snap2, acked_by="agy")
        p_after_ack = pulse.check_pulse(self.root, commit=True)
        self.assertFalse([c for c in p_after_ack["changes"] if c["id"] == msg["id"]])

        # 快照 Unicode 码点分页、过期 snapshot_id 拒绝、越界偏移拒绝
        p1_slice = runners.read_run_snapshot_slice(self.root, ack1_again["message"], run_id=run2, offset_chars=0, max_chars=4)
        self.assertEqual(p1_slice["text"], "二轮产出")
        self.assertTrue(p1_slice["has_more"])
        p2_slice = runners.read_run_snapshot_slice(
            self.root, ack1_again["message"], run_id=run2, snapshot_id=snap2, offset_chars=p1_slice["next_offset"], max_chars=10
        )
        self.assertEqual(p2_slice["text"], "-甲乙丙丁戊\n")
        self.assertFalse(p2_slice["has_more"])
        with self.assertRaises(ValueError):
            runners.read_run_snapshot_slice(self.root, ack1_again["message"], run_id=run2, offset_chars=2)
        with self.assertRaises(runners.ExpectedRunMismatchError):
            runners.read_run_snapshot_slice(
                self.root, ack1_again["message"], run_id=run2, snapshot_id=snap1, offset_chars=0
            )
        with self.assertRaises(ValueError):
            runners.read_run_snapshot_slice(
                self.root, ack1_again["message"], run_id=run2, snapshot_id=snap2, offset_chars=999
            )

    def test_security_symlinks_log_cap_and_nul_output(self) -> None:
        # 1) 符号链接锁文件拦截
        msg = self._post_call(prompt="锁安全")
        path = schema.message_path(self.root, msg)
        outside = self.root / "outside.txt"
        outside.write_text("do-not-touch", encoding="utf-8")
        path.with_suffix(".state.lock").symlink_to(outside)
        with self.assertRaises(runners.RunConflict) as cm_lock:
            runners.run_saved(self.root, msg["id"])
        self.assertEqual(cm_lock.exception.code, "unsafe_lock_file")

        # 2) runner.log 符号链接拒写与 64 KiB 上限封顶
        msg2 = self._post_call(prompt="日志上限")
        rel_dir = runners._run_rel_dir("default", msg2["id"], "run_20261206T000000Z_logtest1")
        with runners._walk_dir_fd(self.root, rel_dir, create=True, mode=0o700):
            pass
        log_path = self.root.joinpath(*rel_dir, "runner.log")
        log_path.write_bytes(b"a" * (runners.MAX_RUNNER_LOG_BYTES - 10))
        runners._append_runner_log(self.root, rel_dir, "overflow", detail="hello")
        self.assertLessEqual(log_path.stat().st_size, runners.MAX_RUNNER_LOG_BYTES)

        log_path.unlink()
        log_path.symlink_to(outside)
        runners._append_runner_log(self.root, rel_dir, "symlink_test", detail="blocked")
        self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch")

        # 3) 含 NUL 字节产出标记不可预览但可凭终态 snapshot_id 显式 ack
        msg3 = self._post_call(prompt="二进制")
        with patch.object(runners, "execute_call", return_value=(0, "abc\x00def", "")):
            m3 = runners.run_saved(self.root, msg3["id"], managed=True, no_feedback=True)
        run3 = m3["active_run_id"]
        rec3 = schema.get_run_record(m3, run3)
        self.assertFalse(rec3["artifact_available"])
        self.assertTrue(rec3["snapshot_id"])
        acked3 = runners.ack_delivery(
            self.root, msg3["id"], run_id=run3, snapshot_id=rec3["snapshot_id"], acked_by="agy"
        )
        self.assertEqual(schema.project_delivery_state(acked3["message"]), "picked_up")

    def test_agy_denied_actions_marks_error_when_empty_and_done_when_answered(self) -> None:
        denied_payload = json.dumps({
            "conversation_id": "conv-denied",
            "status": "SUCCESS",
            "response": "",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        }, ensure_ascii=False)
        msg_denied = self._post_call(cli_name="agy", prompt="run git")
        with patch.object(runners, "resolve_agy_relay_dir", return_value=None):
            res_denied = runners.run_saved(
                self.root,
                msg_denied["id"],
                managed=True,
                no_feedback=True,
                runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=denied_payload, stderr=""),
            )
        self.assertEqual(res_denied["status"], "error")
        self.assertEqual(res_denied["exit_code"], 1)
        self.assertIn("权限被拒", res_denied["stderr_tail"])
        self.assertIn("command (Bash)", res_denied["stderr_tail"])

        answered_payload = json.dumps({
            "conversation_id": "conv-answered",
            "status": "SUCCESS",
            "response": "已跳过受限命令并完成文件修改",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        }, ensure_ascii=False)
        msg_ok = self._post_call(cli_name="agy", prompt="edit file")
        with patch.object(runners, "resolve_agy_relay_dir", return_value=None):
            res_ok = runners.run_saved(
                self.root,
                msg_ok["id"],
                managed=True,
                no_feedback=True,
                runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=answered_payload, stderr=""),
            )
        self.assertEqual(res_ok["status"], "done")
        self.assertEqual(res_ok["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
