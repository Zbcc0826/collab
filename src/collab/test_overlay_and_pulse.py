"""任务 2 单测：群聊式浮层聚合、安全预览、无凭据模型额度、inbox 自适应退避与 HTTP 路由。"""

from __future__ import annotations

import contextlib
import fcntl
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import patch

from collab import availability, cli, projects, pulse, runners, schema, worktrees
from collab.overlay import data as overlay_data
from collab.overlay import server as overlay_server


class OverlayAndPulseCase(unittest.TestCase):
    def setUp(self) -> None:
        from collab._test_vault import mock_vault
        mock_vault(self)
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.root = Path(self._tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("测试任务正文\n", encoding="utf-8")
        self.output = self.root / "out.txt"
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "COLLAB_ROOT",
                "COLLAB_OVERLAY_PORT",
                "COLLAB_DAILY_TOKENS_CACHE",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE",
                "COLLAB_CODEX_SESSIONS_DIR",
                "COLLAB_CODEX_PROBE",
            )
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ.pop("COLLAB_OVERLAY_PORT", None)
        os.environ.pop("COLLAB_DAILY_TOKENS_CACHE", None)
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "_empty_codex_sessions")
        availability.invalidate_agy_live_cache()

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _post_call(self, **overrides: object) -> dict:
        raw = {
            "v": 1,
            "kind": "call",
            "from": "gemini",
            "to": "codex",
            "subject": "默认调用",
            "call": {
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
            },
        }
        raw.update(overrides)
        return schema.post_message(self.root, raw)


class OverlayDataTests(OverlayAndPulseCase):
    def test_messages_project_saved_worktree_metadata_without_probing_git(self) -> None:
        call = self._post_call()
        pending = self._post_call()
        legacy = self._post_call()
        path, saved = schema.find_message(self.root, call["id"])
        meta = {
            "branch": "collab/test-run",
            "base_ref": "HEAD",
            "base_commit": "a" * 40,
            "head_commit": "b" * 40,
            "status": "active",
            "dirty": True,
            "changed_files": 3,
            "commits_ahead": 1,
            "path": str(self.root / "worktree"),
            "repo_root": str(self.root / "repo"),
            "effective_cwd": str(self.root / "worktree" / "subdir"),
        }
        saved["call"]["worktree"] = True
        saved["worktree"] = dict(meta, branch="collab/older")
        saved["runs"] = [{"run_id": "run-fixture", "managed": True, "worktree": meta}]
        schema.write_message(path, saved)
        path, saved = schema.find_message(self.root, pending["id"])
        saved["call"].update(worktree=True, worktree_base="main")
        schema.write_message(path, saved)
        path, saved = schema.find_message(self.root, legacy["id"])
        saved["worktree"] = dict(meta, status="removed")
        schema.write_message(path, saved)

        with patch.object(worktrees, "inspect_worktree") as inspect, patch.object(worktrees, "_run_git") as git:
            rows = {row["id"]: row for row in overlay_data.build_messages_payload(self.root)["messages"]}
        inspect.assert_not_called()
        git.assert_not_called()
        entry = rows[call["id"]]
        expected = {key: value for key, value in meta.items() if key not in ("path", "repo_root", "effective_cwd")}
        expected["enabled"] = True
        self.assertEqual(entry["worktree"], expected)
        self.assertEqual(entry["worktree_run_id"], "run-fixture")
        self.assertEqual(entry["runs"][0]["worktree"], expected)
        self.assertNotIn(str(self.root), json.dumps(rows))
        self.assertEqual(rows[pending["id"]]["worktree"], {
            "enabled": True, "branch": "", "base_ref": "main", "base_commit": "", "head_commit": "",
            "status": "pending", "dirty": False, "changed_files": 0, "commits_ahead": 0,
        })
        self.assertIsNone(rows[pending["id"]]["worktree_run_id"])
        self.assertEqual(rows[legacy["id"]]["worktree"], dict(expected, status="removed"))
        self.assertIsNone(rows[legacy["id"]]["worktree_run_id"])

    def test_manual_inbox_report_projects_completion_and_timeout(self) -> None:
        for status, options, label, report_label in (
            ("done", [], "已完成", "已完成"),
            ("error", ["--exit-code", "124", "--duration", "12"], "执行超时", "执行超时 (12s)"),
        ):
            with self.subTest(status=status):
                call = self._post_call(call={"cli": None, "input_path": str(self.task)})
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    self.assertEqual(cli.main([
                        "post", "report", "--from", call["to"], "--target", call["id"], "--force",
                        "--status", status, "--summary", "人工处理结果", *options,
                    ]), 0)
                report_id = stdout.getvalue().splitlines()[0]
                payload = overlay_data.build_messages_payload(self.root)
                rows = {row["id"]: row for row in payload["messages"]}
                call_row = rows[call["id"]]
                report_row = rows[report_id]
                self.assertEqual(call_row["state"], status)
                self.assertEqual(call_row["state_label"], label)
                self.assertEqual(call_row["finished_at"], report_row["created_at"])
                self.assertEqual(call_row["runs"], [])
                self.assertEqual(report_row["state"], status)
                self.assertEqual(report_row["state_label"], report_label)
                self.assertEqual(report_row["target_id"], call["id"])
                self.assertEqual(report_row["summary"], "人工处理结果")
                self.assertEqual(report_row["exit_code"], 124 if status == "error" else 0)
                self.assertEqual(call_row["is_timeout"], status == "error")
                self.assertEqual(report_row["is_timeout"], status == "error")

    def test_timeout_and_latest_review_project_call_report_and_run_labels(self) -> None:
        call = self._post_call()
        now = "2026-12-01T00:00:00+00:00"

        def timeout(*args, **kwargs):
            nonlocal now
            now = "2026-12-01T00:08:02+00:00"
            return 124, "", "执行超时"

        with patch.object(schema, "now_iso", side_effect=lambda: now), patch.object(runners, "execute_call", side_effect=timeout):
            runners.run_saved(self.root, call["id"], managed=True, force=True)
        report, = schema.list_messages(self.root, kind="report")

        def rows() -> tuple[dict, dict]:
            payload = overlay_data.build_messages_payload(self.root)
            by_id = {m["id"]: m for m in payload["messages"]}
            return by_id[call["id"]], by_id[report["id"]]

        call_row, report_row = rows()
        self.assertEqual(call_row["state_label"], "执行超时 (482s)")
        self.assertTrue(call_row["is_timeout"])
        self.assertFalse(call_row["accepted_partial"])
        run, = call_row["runs"]
        self.assertTrue(run["is_timeout"])
        self.assertEqual(run["state_label"], "执行超时 (482s)")
        self.assertEqual(report_row["state_label"], "执行超时 (482s)")
        self.assertFalse(report_row["target_accepted_partial"])

        def review(verdict: str, created_at: str) -> None:
            with patch.object(schema, "now_iso", return_value=created_at):
                schema.post_message(self.root, {
                    "v": 1, "kind": "review", "from": call["from"], "to": call["to"], "subject": "审阅超时产出",
                    "review": {"target_id": call["id"], "verdict": verdict, "comment": "评价当前产出"},
                })

        review("accept", "2026-12-01T09:00:00+00:00")
        call_row, report_row = rows()
        self.assertEqual(call_row["state"], "error")
        self.assertEqual(call_row["state_label"], "部分完成（超时已 accept）")
        self.assertEqual(call_row["completion_state"], "partial")
        self.assertTrue(call_row["accepted_partial"])
        self.assertEqual(report_row["status"], "error")
        self.assertEqual(report_row["state"], "error")
        self.assertEqual(report_row["state_label"], "执行超时 (482s)")
        self.assertTrue(report_row["is_timeout"])
        self.assertEqual(report_row["completion_state"], "partial")
        self.assertEqual(report_row["target_latest_verdict"], "accept")
        self.assertTrue(report_row["target_accepted_partial"])
        filtered = overlay_data.build_messages_payload(self.root, status="error")
        self.assertEqual(filtered["counts"]["error"], 1)
        self.assertEqual([row["id"] for row in filtered["messages"]], [call["id"]])
        summary = projects.read_project_summary(self.root, "default")["text"]
        self.assertNotIn("[待 gemini 查收 · timeout·部分完成]", summary)
        self.assertIn("[已查收 · timeout·部分完成]", summary)

        # 评价按信封时间字符串排序，独立于浮层的 UTC 展示顺序。
        review("reject", "2026-12-01T10:00:00+08:00")
        call_row, report_row = rows()
        self.assertEqual(call_row["state_label"], "执行超时 (482s)")
        self.assertFalse(call_row["accepted_partial"])
        self.assertEqual(report_row["target_latest_verdict"], "reject")
        self.assertFalse(report_row["target_accepted_partial"])

    def test_cross_timezone_sort_dangling_target_unknown_state_and_rerun_cleanup(self) -> None:
        c1 = self._post_call(subject="较晚UTC+8")
        p1, m1 = schema.find_message(self.root, c1["id"])
        m1["created_at"] = "2026-12-01T10:00:00+08:00"  # 02:00Z
        m1["status"] = "weird_state"
        schema.write_message(p1, m1)

        c2 = self._post_call(subject="较早UTC+0")
        p2, m2 = schema.find_message(self.root, c2["id"])
        m2["created_at"] = "2026-12-01T01:30:00+00:00"  # 01:30Z -> 应排在 c1 之前
        m2["status"] = "running"
        schema.write_message(p2, m2)

        # 悬空引用 review
        dangling_path = self.root / "inbox" / "codex" / "20261201T100500-gemini-review-deadbeef.json"
        schema.write_message(
            dangling_path,
            {
                "v": 1,
                "id": "20261201T100500-gemini-review-deadbeef",
                "kind": "review",
                "from": "gemini",
                "to": "codex",
                "created_at": "2026-12-01T10:05:00+08:00",
                "subject": "悬空评价",
                "body": "",
                "relates_to": "missing-call-id",
                "tags": [],
                "review": {
                    "target_id": "missing-call-id",
                    "verdict": "revise",
                    "comment": "<script>alert(1)</script>需补充",
                },
            },
        )

        payload = overlay_data.build_messages_payload(self.root)
        ids = [m["id"] for m in payload["messages"]]
        self.assertEqual(ids, [c2["id"], c1["id"], "20261201T100500-gemini-review-deadbeef"])
        by_id = {m["id"]: m for m in payload["messages"]}
        self.assertEqual(by_id[c1["id"]]["state"], "unknown")
        self.assertEqual(by_id[c1["id"]]["state_label"], "状态未知")
        self.assertEqual(by_id[c2["id"]]["state"], "running")
        self.assertIsNone(by_id[c2["id"]]["started_at"])
        self.assertFalse(by_id["20261201T100500-gemini-review-deadbeef"]["target_available"])
        self.assertEqual(by_id["20261201T100500-gemini-review-deadbeef"]["mention"], "@codex")

        # 重跑时清理旧 exit_code / finished_at / stderr_tail 并写入 started_at
        c3 = self._post_call(
            subject="重跑清理",
            call={
                "cli": "api",
                "model": "demo-model",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
                "overwrite": True,
            },
        )
        p3, m3 = schema.find_message(self.root, c3["id"])
        m3["status"] = "error"
        m3["exit_code"] = 99
        m3["stderr_tail"] = "old error"
        m3.update(runner_stage="spawned", runner_pid=12345, run_token="old")
        schema.write_message(p3, m3)

        done = runners.run_saved(self.root, c3["id"], force=True, api_complete=lambda _m, _p, _t: "ok")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["exit_code"], 0)
        self.assertTrue(done.get("started_at"))
        self.assertEqual(done.get("stderr_tail"), "")
        self.assertNotEqual(done["run_token"], "old")
        self.assertNotIn("runner_stage", done)
        self.assertNotIn("runner_pid", done)

    def test_safe_preview_blocks_escape_symlink_and_binary(self) -> None:
        c = self._post_call()
        # 正常预览
        ok = overlay_data.read_safe_preview(self.root, c["id"], "input")
        self.assertTrue(ok["available"])
        self.assertIn("测试任务正文", ok["text"])

        # 产出尚未生成
        missing = overlay_data.read_safe_preview(self.root, c["id"], "output")
        self.assertFalse(missing["available"])

        # 符号链接被拒
        sym = self.root / "link.txt"
        sym.symlink_to(self.task)
        p, m = schema.find_message(self.root, c["id"])
        m["call"]["output_path"] = str(sym)
        schema.write_message(p, m)
        sym_res = overlay_data.read_safe_preview(self.root, c["id"], "output")
        self.assertFalse(sym_res["available"])
        self.assertIn("符号链接", sym_res["reason"])

        # 二进制文件被拒
        bin_file = self.root / "bin.dat"
        bin_file.write_bytes(b"\x00\x01\x02binary")
        m["call"]["output_path"] = str(bin_file)
        schema.write_message(p, m)
        bin_res = overlay_data.read_safe_preview(self.root, c["id"], "output")
        self.assertFalse(bin_res["available"])

        # 超大文本截断
        big = self.root / "big.txt"
        big.write_text("X" * (overlay_data.PREVIEW_MAX_BYTES + 200), encoding="utf-8")
        m["call"]["output_path"] = str(big)
        schema.write_message(p, m)
        big_res = overlay_data.read_safe_preview(self.root, c["id"], "output")
        self.assertTrue(big_res["available"])
        self.assertTrue(big_res["truncated"])

    def test_task_preview_reads_home_file_outside_workspace(self) -> None:
        # 任务文件在协作目录之外、用户主目录之内：任务预览可读，产出预览仍然拒绝
        with tempfile.TemporaryDirectory(dir=self.root.parent) as outside:
            task_dir = Path(outside) / "tasks"
            task_dir.mkdir()
            task = task_dir / "task_outside.md"
            sentinel = "preview-test-private-value"
            task.write_text(f"目录外的任务正文\n{sentinel}\n", encoding="utf-8")
            self.assertNotIn(self.root.resolve(), task.resolve().parents)
            c = self._post_call()
            p, m = schema.find_message(self.root, c["id"])
            m["call"]["input_path"] = str(task)
            m["call"]["output_path"] = str(task)
            schema.write_message(p, m)

            with patch.dict(os.environ, {"COLLAB_PREVIEW_TEST_TOKEN": sentinel}):
                shown = overlay_data.read_safe_preview(self.root, c["id"], "input")
            self.assertTrue(shown["available"])
            self.assertIn("目录外的任务正文", shown["text"])
            self.assertNotIn(sentinel, shown["text"])

            out = overlay_data.read_safe_preview(self.root, c["id"], "output")
            self.assertFalse(out["available"])
            self.assertIn("协作目录", out["reason"])

            # 任务文件是符号链接时照样拒绝
            link = Path(outside) / "task_link.md"
            link.symlink_to(task)
            m["call"]["input_path"] = str(link)
            schema.write_message(p, m)
            linked = overlay_data.read_safe_preview(self.root, c["id"], "input")
            self.assertFalse(linked["available"])
            self.assertIn("符号链接", linked["reason"])

            parent_link = Path(outside) / "linked_tasks"
            parent_link.symlink_to(task_dir, target_is_directory=True)
            m["call"]["input_path"] = str(parent_link / task.name)
            schema.write_message(p, m)
            linked_parent = overlay_data.read_safe_preview(self.root, c["id"], "input")
            self.assertFalse(linked_parent["available"])
            self.assertIn("符号链接", linked_parent["reason"])

        # 主目录之外的文件不读
        m["call"]["input_path"] = "/etc/hosts"
        schema.write_message(p, m)
        beyond = overlay_data.read_safe_preview(self.root, c["id"], "input")
        self.assertFalse(beyond["available"])
        self.assertIn("主目录", beyond["reason"])

    def test_quota_degrades_gracefully_and_distinguishes_unknown_vs_zero(self) -> None:
        # 1. 缺失缓存 -> today_tokens 为 None（非 0）
        missing_cache = self.root / "nonexistent_cache.json"
        q_missing = overlay_data.build_quota_payload(self.root, daily_cache_path=missing_cache)
        agy_ch = next(c for c in q_missing["channels"] if c["id"] == "agy")
        codex_ch = next(c for c in q_missing["channels"] if c["id"] == "codex")
        self.assertFalse(agy_ch["cache_available"])
        self.assertIsNone(agy_ch["today_tokens"])
        self.assertIsNone(codex_ch["known_tokens"])

        # 2. 损坏缓存
        bad_cache = self.root / "bad_cache.json"
        bad_cache.write_text("{broken", encoding="utf-8")
        q_bad = overlay_data.build_quota_payload(self.root, daily_cache_path=bad_cache)
        self.assertFalse(next(c for c in q_bad["channels"] if c["id"] == "agy")["cache_available"])

        # 3. 合法缓存（今日实测为 0 与缺失区分开）+ Codex 含 tokens used
        c = self._post_call()
        p, m = schema.find_message(self.root, c["id"])
        m["status"] = "done"
        m["stderr_tail"] = "tokens used\n12,345\n"
        schema.write_message(p, m)

        good_cache = self.root / "good_cache.json"
        good_cache.write_text(json.dumps({"version": 1, "savedAt": 1796100000000, "entries": {}}), encoding="utf-8")
        q_ok = overlay_data.build_quota_payload(self.root, daily_cache_path=good_cache)
        agy_ok = next(c for c in q_ok["channels"] if c["id"] == "agy")
        codex_ok = next(c for c in q_ok["channels"] if c["id"] == "codex")
        self.assertTrue(agy_ok["cache_available"])
        self.assertEqual(agy_ok["today_tokens"], 0)
        self.assertEqual(codex_ok["known_tokens"], 12345)
        self.assertEqual(codex_ok["tokens_known_calls"], 1)


class PulseTests(OverlayAndPulseCase):
    def test_backoff_exact_thresholds(self) -> None:
        cases = [
            (0, 300),
            (15 * 60 - 1, 300),
            (15 * 60, 900),
            (45 * 60 - 1, 900),
            (45 * 60, 1800),
            (2 * 3600 - 1, 1800),
            (2 * 3600, 3600),
            (4 * 3600 - 1, 3600),
            (4 * 3600, 7200),
            (8 * 3600 - 1, 7200),
            (8 * 3600, 14400),
            (24 * 3600, 14400),
        ]
        for idle, expected in cases:
            self.assertEqual(pulse.recommend_interval_sec(idle), expected, f"idle={idle}")

    def test_pulse_readonly_does_not_consume_change_and_tracks_diff_and_clock_rollback(self) -> None:
        t = [1_700_000_000.0]
        now = lambda: t[0]

        # 首次空箱建立基线
        r0 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertTrue(r0["ok"])
        self.assertTrue(r0["changed"])
        self.assertEqual(r0["idle_sec"], 0)
        self.assertEqual(r0["next_interval_sec"], 300)

        # 16 分钟无变化 -> 退避到 15 分钟
        t[0] += 16 * 60
        r1 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertFalse(r1["changed"])
        self.assertEqual(r1["idle_sec"], 16 * 60)
        self.assertEqual(r1["next_interval_sec"], 900)

        # 新留言到达
        c = self._post_call(subject="新任务")
        t[0] += 60

        # 浮层连续只读调用（commit=False）不能消费变化
        ro1 = pulse.check_pulse(self.root, commit=False, now_fn=now)
        ro2 = pulse.check_pulse(self.root, commit=False, now_fn=now)
        self.assertTrue(ro1["changed"])
        self.assertTrue(ro2["changed"])
        self.assertFalse(ro2["committed"])

        # CLI 正式提交时依然能完整看到这条新增变化，并重置回 5 分钟
        r2 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertTrue(r2["changed"])
        self.assertEqual(r2["next_interval_sec"], 300)
        self.assertEqual(r2["changes"][0]["type"], "added")
        self.assertEqual(r2["changes"][0]["id"], c["id"])

        # 状态迁移（open -> done）检测
        p, m = schema.find_message(self.root, c["id"])
        m["status"] = "done"
        schema.write_message(p, m)
        t[0] += 30
        r3 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertTrue(r3["changed"])
        self.assertEqual(r3["changes"][0]["type"], "status_changed")

        # 时钟回拨不能产生负 idle_sec
        t[0] -= 500
        r4 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertFalse(r4["changed"])
        self.assertEqual(r4["idle_sec"], 0)

        # 损坏状态文件自愈
        (self.root / pulse.STATE_FILENAME).write_text("{corrupt", encoding="utf-8")
        r5 = pulse.check_pulse(self.root, commit=True, now_fn=now)
        self.assertTrue(r5["ok"])
        self.assertTrue(r5["baseline_rebuilt"])

        # CLI --json 输出为合法单 JSON
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["pulse", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("next_interval_sec", parsed)


class OverlayHttpTests(OverlayAndPulseCase):
    @contextlib.contextmanager
    def _http_base(self):
        with contextlib.ExitStack() as stack:
            try:
                srv = overlay_server.OverlayServer(self.root, 0, quiet=True)
            except PermissionError:
                port = 18790
                # Exercise HTTP over a streaming socket when the test sandbox forbids binding.
                def connect(connection):
                    connection.sock, peer = socket.socketpair()
                    def serve():
                        with peer:
                            handler = overlay_server.make_handler_class(self.root, quiet=True)
                            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", port)))
                    threading.Thread(target=serve, daemon=True).start()
                stack.enter_context(patch.object(http.client.HTTPConnection, "connect", connect))
            else:
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                stack.callback(srv.server_close)
                stack.callback(srv.shutdown)
            yield f"http://127.0.0.1:{port}"

    def _post_cancel(self, body, headers=None):
        if headers is None:
            headers = ["Host: 127.0.0.1:18790", "Origin: http://127.0.0.1:18790"]
        data = json.dumps(body).encode()
        lines = ["POST /api/cancel HTTP/1.1", *headers, "Content-Type: application/json",
                 f"Content-Length: {len(data)}", "", ""]
        client, peer = socket.socketpair()
        with client, peer:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            client.settimeout(5)
            client.sendall("\r\n".join(lines).encode() + data)
            client.shutdown(socket.SHUT_WR)
            handler = overlay_server.make_handler_class(self.root, quiet=True)
            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
            response = http.client.HTTPResponse(client)
            response.begin()
            return response.status, json.loads(response.read())

    def test_cancel_http_headers_limits_and_states(self):
        call = self._post_call()
        authority = "127.0.0.1:18790"
        host = f"Host: {authority}"
        origin = f"Origin: http://{authority}"

        body = {"id": call["id"]}
        for headers in ([host], [origin], [], [host, host, origin], [host, origin, origin],
                        [host, "Origin: https://" + authority], [host, "Origin: http://evil.test"],
                        [host, "Origin: http://localhost:18790"], [host, "Origin: http://127.0.0.1:18791"],
                        ["Host: localhost:18790", origin]):
            with self.subTest(headers=headers):
                self.assertEqual(self._post_cancel(body, headers)[0], 403)
        for invalid, expected in (({"id": "x"*81}, 400), ({**body, "reason": "a"*501}, 400),
                                  ({**body, "reason": "x"*8200}, 413)):
            self.assertEqual(self._post_cancel(invalid)[0], expected)
        review = schema.post_message(self.root, {"v": 1, "kind": "review", "from": "codex", "to": "gemini",
            "subject": "评价", "review": {"target_id": call["id"], "verdict": "accept", "comment": "好"}})
        self.assertEqual(self._post_cancel({"id": review["id"]})[0], 400)
        result = self._post_cancel(body)
        self.assertEqual(result, (200, {"ok": True, "id": call["id"], "status": "cancelled"}))
        cancelled, = overlay_data.build_messages_payload(self.root, status="cancelled")["messages"]
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["state_label"], "部分完成（已 accept）")

    def test_cancel_http_reports_conflict_and_reprobes_cancelling_call(self):
        call = self._post_call()
        path = schema.message_path(self.root, call)
        call.update(status="running", run_token="a" * 32, runner_stage="spawned", runner_pid=12345)
        schema.write_message(path, call)
        body = {"id": call["id"]}

        with path.with_suffix(".owner.lock").open("w", encoding="ascii") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            owner.write(call["run_token"])
            owner.flush()
            self.assertEqual(self._post_cancel({**body, "reason": "首次请求"}),
                             (200, {"ok": True, **body, "status": "cancelling"}))

        prior = schema.load_message(path)
        with patch.object(runners.os, "killpg", side_effect=PermissionError("/private/owner-token")) as probe:
            self.assertEqual(self._post_cancel(body), (409, {
                "ok": False, "error": "无法确认停止：无权探测目标进程组，请人工核查",
            }))
            probe.assert_called_once_with(12345, 0)
        self.assertEqual(schema.load_message(path), prior)
        with patch.object(runners.os, "killpg", side_effect=ProcessLookupError) as probe:
            self.assertEqual(self._post_cancel(body), (200, {"ok": True, **body, "status": "cancelled"}))
            probe.assert_called_once_with(12345, 0)
        cancelled = schema.load_message(path)
        self.assertEqual(cancelled["cancel_reason"], "首次请求")
        self.assertEqual(cancelled["cancel_requested_at"], prior["cancel_requested_at"])

    def test_cancel_http_masks_unexpected_failure_details(self):
        for failure, code in ((RuntimeError, 409), (ValueError, 400), (PermissionError, 500)):
            with self.subTest(failure=failure):
                with patch.object(runners, "cancel_call", side_effect=failure("token=/private/secret")):
                    self.assertEqual(self._post_cancel({"id": "call-id"}),
                                     (code, {"ok": False, "error": "请求处理失败"}))

    def test_overlay_asset_lookup_prefers_workspace_avatars_and_blocks_symlinks(self) -> None:
        fallback_dir = self.root / "builtin_assets"
        fallback_dir.mkdir()
        fallback_bytes = b"\x89PNG\r\n\x1a\nfallback"
        workspace_bytes = b"\x89PNG\r\n\x1a\nworkspace"
        (fallback_dir / "demo.png").write_bytes(fallback_bytes)

        def fetch(asset_path: str) -> tuple[int, str | None, bytes]:
            lines = [
                f"GET {asset_path} HTTP/1.1",
                "Host: 127.0.0.1:18790",
                "Origin: http://127.0.0.1:18790",
                "",
                "",
            ]
            client, peer = socket.socketpair()
            with client, peer:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
                client.settimeout(5)
                client.sendall("\r\n".join(lines).encode())
                client.shutdown(socket.SHUT_WR)
                handler = overlay_server.make_handler_class(self.root, assets_dir=fallback_dir, quiet=True)
                handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
                response = http.client.HTTPResponse(client)
                response.begin()
                return response.status, response.getheader("Content-Type"), response.read()

        # 1) <COLLAB_ROOT>/avatars 不存在时回退到内置 assets_dir
        self.assertEqual(fetch("/assets/demo.png"), (200, "image/png", fallback_bytes))
        self.assertEqual(fetch("/assets/missing.png")[0], 404)

        # 2) <COLLAB_ROOT>/avatars 存在同名文件时优先返回工作区头像
        avatars_dir = self.root / "avatars"
        avatars_dir.mkdir()
        (avatars_dir / "demo.png").write_bytes(workspace_bytes)
        self.assertEqual(fetch("/assets/demo.png"), (200, "image/png", workspace_bytes))

        # 3) avatars 中的符号链接和硬链接必须直接 403，禁止静默回退到内置目录
        secret = self.root / "secret.png"
        secret.write_bytes(b"SECRET")
        (avatars_dir / "demo.png").unlink()
        (avatars_dir / "demo.png").symlink_to(secret)
        self.assertEqual(fetch("/assets/demo.png")[0], 403)
        (avatars_dir / "demo.png").unlink()

        os.link(secret, avatars_dir / "hard.png")
        self.assertEqual(fetch("/assets/hard.png")[0], 403)

        # 4) 目录穿越与非 .png/.webp 扩展名返回 403
        for bad_path in ("/assets/../secret.png", "/assets/%2e%2e%2fsecret.png", "/assets/demo.jpg"):
            with self.subTest(bad_path=bad_path):
                self.assertEqual(fetch(bad_path)[0], 403)

        # 5) <COLLAB_ROOT>/avatars 本身为符号链接目录时也必须直接 403
        for item in list(avatars_dir.iterdir()):
            item.unlink()
        avatars_dir.rmdir()
        ext_dir = self.root / "ext_avatars"
        ext_dir.mkdir()
        (ext_dir / "demo.png").write_bytes(b"ESCAPED")
        avatars_dir.symlink_to(ext_dir)
        self.assertEqual(fetch("/assets/demo.png")[0], 403)

    def test_messages_conditional_poll(self) -> None:
        self._post_call(subject="首次交付")
        with self._http_base() as base:
            url = base + "/api/messages"
            with urllib.request.urlopen(url) as r:
                tag = r.headers["ETag"]
                self.assertTrue(tag)
                self.assertEqual(len(json.load(r)["messages"]), 1)
            headers = {"If-None-Match": tag}
            request = urllib.request.Request(url, headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as unchanged:
                urllib.request.urlopen(request)
            with unchanged.exception as r:
                self.assertEqual(r.code, 304)
                self.assertEqual(r.headers["ETag"], tag)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                self.assertEqual(r.read(), b"")
            with urllib.request.urlopen(urllib.request.Request(url + "?kind=report", headers=headers)) as r:
                self.assertEqual(json.load(r)["messages"], [])
            self._post_call(subject="第二次交付")
            with urllib.request.urlopen(request) as r:
                self.assertNotEqual(r.headers["ETag"], tag)
                self.assertEqual(len(json.load(r)["messages"]), 2)

    def test_http_endpoints_host_origin_and_400_404(self) -> None:
        self._post_call(subject="HTTP冒烟")
        with self._http_base() as base:
            with urllib.request.urlopen(f"{base}/") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), overlay_server.UI_HTML_PATH.read_bytes())
            with urllib.request.urlopen(f"{base}/api/messages") as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertEqual(len(data["messages"]), 1)
            with urllib.request.urlopen(f"{base}/api/quota") as r:
                q = json.loads(r.read().decode("utf-8"))
                self.assertTrue(q["ok"])
            with urllib.request.urlopen(f"{base}/api/inbox-pulse") as r:
                p = json.loads(r.read().decode("utf-8"))
                self.assertFalse(p["committed"])

            # 非法筛选 -> 400
            with self.assertRaises(urllib.error.HTTPError) as cm400:
                urllib.request.urlopen(f"{base}/api/messages?status=invalid")
            self.assertEqual(cm400.exception.code, 400)

            # 未知路径 -> 404
            with self.assertRaises(urllib.error.HTTPError) as cm404:
                urllib.request.urlopen(f"{base}/api/unknown")
            self.assertEqual(cm404.exception.code, 404)

            # 跨域 Origin -> 403
            req = urllib.request.Request(f"{base}/api/messages", headers={"Origin": "https://evil.example"})
            with self.assertRaises(urllib.error.HTTPError) as cm403:
                urllib.request.urlopen(req)
            self.assertEqual(cm403.exception.code, 403)

    def test_worktree_diff_http_preview_and_errors(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        tracked_name = "tracked.txt"
        marker = "fixture-value-" * 3
        (repo / tracked_name).write_text("original\n", encoding="utf-8")

        def edit(argv, *, cwd, **_kwargs):
            worktree = Path(cwd)
            (worktree / tracked_name).write_text(
                f"changed\npassword={marker}\n" + "x" * 1500 + "\n", encoding="utf-8",
            )
            (worktree / "untracked.txt").touch()
            return subprocess.CompletedProcess(argv, 0, "finished", "")

        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
            for args in (
                ["init", "--template=", "--", "."],
                ["add", "--", tracked_name],
                ["-c", "user.name=Test Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "base", "--"],
            ):
                result = worktrees._run_git(repo, args)
                self.assertEqual(result.returncode, 0, result.stderr)
            call = self._post_call(call={
                "cli": "codex", "input_path": str(self.task), "output_path": str(self.output),
                "cwd": str(repo), "worktree": True,
            })
            executed = runners.run_saved(self.root, call["id"], runner=edit)
            self.assertEqual(executed["status"], "done")
            run_id = executed["runs"][0]["run_id"]
            regular = self._post_call()
            query = urlencode({"id": call["id"], "run_id": run_id})
            with self._http_base() as base:
                endpoint = f"{base}/api/worktree_diff"
                with urllib.request.urlopen(f"{endpoint}?{query}", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    raw = response.read().decode("utf-8")
                payload = json.loads(raw)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["call_id"], call["id"])
                self.assertEqual(payload["run_id"], run_id)
                self.assertEqual(payload["branch"], executed["worktree"]["branch"])
                self.assertEqual(payload["changed_files"], 2)
                self.assertEqual(payload["untracked_files"], ["untracked.txt"])
                self.assertIn("+changed", payload["diff"])
                self.assertIn("+password=***", payload["diff"])
                self.assertNotIn(marker, raw)
                self.assertNotIn(str(self.root), raw)
                for key in ("path", "repo_root", "effective_cwd"):
                    self.assertNotIn(key, payload)
                with urllib.request.urlopen(f"{endpoint}?{query}&max_bytes=1", timeout=5) as response:
                    limited = json.load(response)
                self.assertTrue(limited["truncated"])
                self.assertEqual(len(limited["diff"].encode("utf-8")), 1024)

                for params, headers, status, error in (
                    ("", {}, 400, "缺少 id 参数"),
                    (urlencode({"id": regular["id"]}), {}, 400, "worktree"),
                    ("id=missing-fixture", {}, 404, "找不到留言"),
                    (query, {"Origin": "https://example.invalid"}, 403, "禁止跨域"),
                    (query, {"Host": "example.invalid"}, 403, "非法 Host"),
                    *((f"{query}&max_bytes={value}", {}, 400, "max_bytes") for value in ("", "0", "-1", "1.5", "bad")),
                ):
                    with self.subTest(params=params, headers=headers):
                        request = urllib.request.Request(f"{endpoint}?{params}", headers=headers)
                        with self.assertRaises(urllib.error.HTTPError) as cm:
                            urllib.request.urlopen(request, timeout=5)
                        self.assertEqual(cm.exception.code, status)
                        with cm.exception as response:
                            failure = json.load(response)
                        self.assertFalse(failure["ok"])
                        self.assertIn(error, failure["error"])

    def test_worktree_preview_ui_contract(self) -> None:
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        for marker in ("wt-tag", "openWorktreeDiff", "/api/worktree_diff"):
            self.assertIn(marker, ui_text)
        self.assertNotIn("innerHTML", ui_text)

    def test_missing_avatar_stops_polling_until_manual_refresh(self) -> None:
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        for marker in ("missingAvatars", "resetAvatarCache", "avatarSrc", "刷新头像"):
            self.assertIn(marker, ui_text)
        self.assertNotIn("innerHTML", ui_text)

        fallback_dir = self.root / "builtin_assets"
        fallback_dir.mkdir()
        avatar_bytes = b"\x89PNG\r\n\x1a\navatar"
        (fallback_dir / "demo.png").write_bytes(avatar_bytes)
        lines = [
            "GET /assets/demo.png?v=123456 HTTP/1.1",
            "Host: 127.0.0.1:18790",
            "Origin: http://127.0.0.1:18790",
            "",
            "",
        ]
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(5)
            client.sendall("\r\n".join(lines).encode())
            client.shutdown(socket.SHUT_WR)
            handler = overlay_server.make_handler_class(self.root, assets_dir=fallback_dir, quiet=True)
            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
            response = http.client.HTTPResponse(client)
            response.begin()
            self.assertEqual((response.status, response.read()), (200, avatar_bytes))

        node = shutil.which("node")
        if node is None:
            return
        script, = re.findall(r"<script>(.*?)</script>", ui_text, re.S)
        checked = subprocess.run([node, "--check", "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        parts = [
            re.search(r"^  const PALETTE = .*?^  const avatarFile = .*?;", script, re.M | re.S)[0],
            re.search(r"^  const missingAvatars = new Set\(\);.*?^  function resetAvatarCache\(.*?^  \}", script, re.M | re.S)[0],
            re.search(r"^  function makeChannelAvatar\(ch\).*?^  \}", script, re.M | re.S)[0],
            re.search(r"^  function makeAvatar\(from\).*?^  \}", script, re.M | re.S)[0],
        ]
        harness = r"""
const assert = require('node:assert/strict');
const state = {};
let createdImgs = 0;
function makeNode(tag, cls = '', text = '') {
  return {
    tag, cls, textContent: text, children: [], listeners: {}, style: {},
    classList: {
      set: new Set(),
      add(c) { this.set.add(c); },
      has(c) { return this.set.has(c); }
    },
    append(...items) { this.children.push(...items); },
    addEventListener(ev, fn) { this.listeners[ev] = fn; }
  };
}
const el = (tag, cls, text) => makeNode(tag, cls, text);
const document = {
  createElement(tag) {
    if (tag === 'img') createdImgs += 1;
    return makeNode(tag);
  }
};
const ch = { id: 'api', label: 'API', shortName: 'Ap' };
const av1 = makeChannelAvatar(ch);
assert.equal(createdImgs, 1);
assert.equal(av1.children[0].src, '/assets/api.png');
av1.children[0].listeners.error();
assert.equal(av1.classList.has('fallback'), true);

const av2 = makeChannelAvatar(ch);
assert.equal(createdImgs, 1);
assert.equal(av2.classList.has('fallback'), true);
assert.equal(av2.children.length, 1);

const cardAv = makeAvatar('api');
assert.equal(createdImgs, 1);
assert.equal(cardAv.classList.has('fallback'), true);

resetAvatarCache('api');
const av3 = makeChannelAvatar(ch);
assert.equal(createdImgs, 2);
assert.match(av3.children[0].src, /^\/assets\/api\.png\?v=\d+$/);

const codex = { id: 'codex', label: 'Codex', shortName: 'Cx' };
assert.equal(makeChannelAvatar(codex).children[0].src, '/assets/codex.png');
resetAvatarCache();
assert.match(makeChannelAvatar(codex).children[0].src, /^\/assets\/codex\.png\?v=\d+$/);
// With bitmap support, a burst of identical cards must share one decode.
let fetched = 0, released = 0;
globalThis.fetch = async () => { fetched++; return {ok:true, blob:async()=>({})}; };
globalThis.createImageBitmap = async () => ({width:1200,height:1200,close(){released++;}});
const create = document.createElement;
document.createElement = tag => tag === 'canvas' ? {
  getContext(){return {drawImage(){}};},
  toDataURL(){assert.equal(this.width,96);return 'data:image/png;base64,test';}
} : create(tag);
(async () => {
  const cards = Array.from({length:80}, () => makeAvatar('codex'));
  await avatarQueue;
  assert.equal(fetched,1);
  assert.equal(released,1);
  assert.ok(cards.every(card=>card.children[0].src==='data:image/png;base64,test'));
  resetAvatarCache('codex');
  makeChannelAvatar(codex);
  await avatarQueue;
  assert.equal(fetched,2);
  assert.equal(released,2);
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        executed = subprocess.run(
            [node, "-"], input="\n".join(parts) + harness, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)

    def test_dynamic_agent_short_name_disabled_history_and_no_secret_leak(self) -> None:
        from collab import helper_models, registry
        registry.register(self.root, registry.record("planner", "Pl", name="Planner", quota="agy"))
        call = self._post_call(
            **{
                "from": "cursor-cli",
                "to": "planner",
                "subject": "动态注册测试",
                "call": {
                    "cli": "agy",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            }
        )
        # pulse 扫描到新注册收件箱
        p_res = pulse.check_pulse(self.root, agent="planner", commit=True)
        self.assertTrue(p_res["ok"])
        self.assertEqual([ch["id"] for ch in p_res["changes"]], [call["id"]])

        # 停用后拒绝新投递，但历史仍可读
        registry.set_enabled(self.root, "planner", False)
        with self.assertRaises(ValueError):
            self._post_call(to="planner", subject="停用后不可投递")

        # 写入私有凭据测试密钥，验证浮层绝不泄露
        with tempfile.TemporaryDirectory() as fake_home:
            sentinel = "sentinel-overlay-secret-9988"
            with patch.dict(os.environ, {"HOME": str(Path(fake_home).resolve())}):
                helper_models.add(self.root, "custom", "m1", "https://example.test/v1", None, sentinel)
                q_payload = overlay_data.build_quota_payload(self.root, daily_cache_path=self.root / "no.json")
                m_payload = overlay_data.build_messages_payload(self.root)
        self.assertIn("planner", m_payload["agents"])
        self.assertEqual([m["id"] for m in m_payload["messages"]], [call["id"]])
        planner_ch = next(c for c in q_payload["channels"] if c["id"] == "planner")
        self.assertEqual(planner_ch["short_name"], "Pl")
        self.assertFalse(planner_ch["enabled"])
        self.assertNotIn(sentinel, json.dumps(q_payload, ensure_ascii=False))
        self.assertNotIn(sentinel, json.dumps(m_payload, ensure_ascii=False))

    def test_quota_availability_fields_auto_recovery_and_ui_contract(self) -> None:
        sessions_dir = self.root / "codex_sessions"
        sessions_dir.mkdir()
        future_reset = int((datetime.now().astimezone() + timedelta(hours=1)).timestamp())
        session_file = sessions_dir / "rollout-1.jsonl"
        session_file.write_text(
            json.dumps({
                "timestamp": "2026-12-01T15:55:00Z",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "plan_type": "plus",
                        "primary": {"used_percent": 100.0, "resets_at": future_reset},
                        "secondary": {"used_percent": 20.0, "resets_at": future_reset + 86400},
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )

        # 同时为 agy 写入运行时冷却
        agy_avail_dt = (datetime.now().astimezone() + timedelta(minutes=20)).replace(microsecond=0)
        availability.record_cooldown(self.root, "agy", available_at=agy_avail_dt, detail="quota exceeded")

        q1 = overlay_data.build_quota_payload(
            self.root,
            daily_cache_path=self.root / "no.json",
            codex_sessions_dir=sessions_dir,
        )
        by_id = {c["id"]: c for c in q1["channels"]}
        for ch in q1["channels"]:
            self.assertIn("available", ch)
            self.assertIn("unavailable_reason", ch)
            self.assertIn("available_at", ch)
        self.assertFalse(by_id["codex"]["available"])
        self.assertEqual(by_id["codex"]["unavailable_reason"], "quota_exhausted")
        self.assertTrue(by_id["codex"]["available_at"])
        self.assertFalse(by_id["agy"]["available"])
        self.assertEqual(by_id["agy"]["unavailable_reason"], "quota_exhausted")
        self.assertEqual(by_id["agy"]["available_at"], agy_avail_dt.isoformat(timespec="seconds"))
        self.assertTrue(by_id["api"]["available"])

        # 实时会话额度恢复 > 0 后，codex（含冷却清理）恢复可用
        availability.record_cooldown(
            self.root,
            "codex",
            available_at=agy_avail_dt,
            codex_sessions_dir=sessions_dir,
        )
        session_file.write_text(
            json.dumps({
                "timestamp": "2026-12-01T16:05:00Z",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "plan_type": "plus",
                        "primary": {"used_percent": 10.0, "resets_at": future_reset},
                        "secondary": {"used_percent": 20.0, "resets_at": future_reset + 86400},
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )
        q2 = overlay_data.build_quota_payload(
            self.root,
            daily_cache_path=self.root / "no.json",
            codex_sessions_dir=sessions_dir,
        )
        by_id2 = {c["id"]: c for c in q2["channels"]}
        self.assertTrue(by_id2["codex"]["available"])
        self.assertIsNone(by_id2["codex"]["unavailable_reason"])
        self.assertIsNone(by_id2["codex"]["available_at"])

        # 校验 ui.html 保留灰白双弧与告警态/恢复提示文案
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("stroke: activeStroke", ui_text)
        self.assertIn("'#ffffff'", ui_text)
        self.assertIn("rgba(255,255,255,.24)", ui_text)
        self.assertIn(".ch-btn.unavailable", ui_text)
        self.assertIn("unavail-badge", ui_text)
        self.assertIn("状态：额度已耗尽（暂不可用，预计", ui_text)
        self.assertIn(".msg.kind-report", ui_text)
        self.assertIn("['report', 'report']", ui_text)
        self.assertIn("\u21a9 回执：", ui_text)
        self.assertIn("makeChannelAvatar", ui_text)
        self.assertIn("ch-av", ui_text)
        self.assertIn("ch-arcs", ui_text)
        self.assertIn("usage-badge", ui_text)
        self.assertIn(".ch-btn.no-dual", ui_text)
        # 校验窄宽响应式布局、去掉独立 #viewer 下拉，以及底部合并状态与建议间隔
        self.assertNotIn('<select id="viewer"', ui_text)
        self.assertIn("narrow-top", ui_text)
        self.assertIn("narrow-bar", ui_text)
        self.assertIn("proj-compact", ui_text)
        self.assertIn("syncResponsiveLayout", ui_text)
        self.assertIn("updateChannelScrollHints", ui_text)
        footer_idx = ui_text.index('<footer id="footer"')
        footer_end = ui_text.index("</footer>", footer_idx)
        footer_html = ui_text[footer_idx:footer_end]
        self.assertIn('id="stats"', footer_html)
        self.assertIn('id="pulse-backoff"', footer_html)

    def test_overlay_topbar_keeps_brand_and_split_prism_mark(self) -> None:
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(ui_text, r"body:not\(\.collapsed\)\s+#hud\.narrow-top\s+\.brand\s*\{\s*display\s*:\s*none\b")

        topbar = re.search(r'<header\b[^>]*\bid="topbar"[^>]*>(.*?)</header>', ui_text, re.DOTALL)
        self.assertIsNotNone(topbar)
        topbar_html = topbar.group(1)
        self.assertIn('id="proj"', topbar_html)
        self.assertRegex(topbar_html, r'\bclass="(?:[^"]*\s)?acts(?:\s[^"]*)?"')
        self.assertRegex(
            ui_text,
            r'<div\b[^>]*\bid="chanbar"[^>]*>\s*<div\b[^>]*\bid="channels"',
        )

        mark = re.search(r'<svg\b[^>]*\bid="sdot"[^>]*>.*?</svg>', topbar_html, re.DOTALL)
        self.assertIsNotNone(mark)
        mark_html = mark.group()
        svg_tag = mark_html.split(">", 1)[0]
        classes = re.search(r'\bclass="([^"]*)"', svg_tag)
        self.assertIsNotNone(classes)
        self.assertTrue({"cm-b", "state-idle"}.issubset(classes.group(1).split()))
        point_lists = re.findall(r'<polygon\b[^>]*\bpoints="([^"]+)"', mark_html)
        polygons = {tuple(float(value) for value in re.split(r"[\s,]+", points.strip())) for points in point_lists}
        self.assertEqual(
            polygons,
            {
                (3, 12, 7.5, 4.5, 12, 4.5, 10.5, 7.5, 9, 7.5, 6, 12, 9, 16.5, 10.5, 16.5, 9, 19.5, 7.5, 19.5),
                (21, 12, 16.5, 19.5, 12, 19.5, 13.5, 16.5, 15, 16.5, 18, 12, 15, 7.5, 13.5, 7.5, 15, 4.5, 16.5, 4.5),
                (12, 9.75, 14.25, 12, 12, 14.25, 9.75, 12),
            },
        )

    def test_ui_user_select_rules_carry_webkit_prefix(self) -> None:
        # macOS 外壳的 WebKit 只认 -webkit-user-select；每条 user-select 都要带前缀，否则标题、按钮可被划选
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        style = ui_text.split("</style>", 1)[0]
        bare = re.findall(r"(?<![-\w])user-select:(\w+)", style)
        prefixed = re.findall(r"-webkit-user-select:(\w+);user-select:\1", style)
        self.assertTrue(bare)
        self.assertEqual(len(bare), len(prefixed))
        self.assertIn("img,svg{-webkit-user-drag:none;user-drag:none}", style)
        self.assertIn("input,textarea,[contenteditable]{-webkit-user-select:text;user-select:text}", style)

    def test_ui_double_click_title_toggles_collapse(self) -> None:
        # 等双击完成再收起，第二次按下时仍允许拖拽
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        self.assertIn("postMessage({ type: 'toggleCollapse' })", ui_text)
        self.assertNotIn("e.detail >= 2", ui_text)
        self.assertIn("type: 'startDrag', x: e.clientX, y: e.clientY", ui_text)
        self.assertIn("document.querySelector('.brand').addEventListener('dblclick', toggleCollapseFromTitle);", ui_text)
        swift = (Path(overlay_data.__file__).resolve().parents[3] / "macos" / "Sources" / "main.swift")
        if swift.is_file():
            swift_text = swift.read_text(encoding="utf-8")
            self.assertIn('case "toggleCollapse":', swift_text)
            self.assertNotIn('panel.performDrag(with:', swift_text)
            self.assertIn('if panel.canToggleFromTitle', swift_text)
            # 展开记下胶囊原位、朝空间大的一侧长；收起时窗口未动就回原位，动过就贴最近的屏幕角
            for needle in ("pillFrameBeforeExpand = cur", "frameAfterExpand = panel.frame",
                           "let growUp = cur.midY < screenFrame.midY", "let nearBottom ="):
                self.assertIn(needle, swift_text)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swift"), "requires macOS Swift")
    def test_mac_drag_keeps_the_title_reachable(self) -> None:
        swift = Path(__file__).resolve().parents[2] / "macos" / "Sources" / "main.swift"
        source = swift.read_text(encoding="utf-8")
        drag = source[source.index("struct OverlayDrag {"):source.index("final class FloatingOverlayPanel")]
        # 负坐标副屏，同时覆盖展开、胶囊，以及胶囊在用量窗右下角的情况。
        script = "import AppKit\n" + drag + """
let screen = NSRect(x: -1440, y: 24, width: 1440, height: 800)
let start = NSPoint(x: -400, y: 600)
let origin = NSPoint(x: -450, y: 100)
for grip in [NSRect(x: 0, y: 582, width: 430, height: 38),
             NSRect(x: 0, y: 10, width: 310, height: 38),
             NSRect(x: 70, y: 10, width: 310, height: 38)] {
    var drag = OverlayDrag(start: start, origin: origin)
    func move(_ x: CGFloat, _ y: CGFloat) -> NSPoint? {
        drag.update(to: NSPoint(x: start.x + x, y: start.y + y), grip: grip, screen: screen)
    }
    precondition(move(50, 50) == nil)
    drag.enabled = true
    precondition(move(2, 2) == nil)
    precondition(move(10, -5) == NSPoint(x: -440, y: 95))
    for dx in [-3000.0, 3000.0] {
        for dy in [-2000.0, 2000.0] {
            let pos = move(dx, dy)!
            let title = NSRect(x: pos.x + grip.minX, y: pos.y + grip.minY, width: 96, height: 38)
            precondition(screen.contains(title))
        }
    }
    precondition(move(0, 0) == origin)
}
"""
        with tempfile.TemporaryDirectory() as cache:
            result = subprocess.run(
                ["swift", "-module-cache-path", cache, "-"], input=script, capture_output=True, text=True, timeout=120
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_ui_collapsed_avatar_click_opens_quota_panel_via_shell(self) -> None:
        # 收起状态点头像：胶囊窗口放不下用量窗，由 macOS 外壳朝展开方向长出窗口后再打开；关闭时通知外壳缩回
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        self.assertIn("btn.addEventListener('click', () => { hideQPop(); openQuotaFromChannel(ch.id); });", ui_text)
        self.assertIn("macBridge().postMessage({ type: 'quotaPanel', open: true });", ui_text)
        self.assertIn("macBridge()?.postMessage({ type: 'quotaPanel', open: false });", ui_text)
        self.assertIn("window.__collabSetQuotaPanel = (phase, up, right) => {", ui_text)
        # 再点同一个头像关闭用量面板
        self.assertIn("$('modal').classList.contains('open') && quotaFocusId === id) {", ui_text)
        self.assertIn("quotaFocusId = target ? target.id : '';", ui_text)
        # 点在胶囊和用量窗以外的透明区域也要关闭
        self.assertIn("!e.target.closest('#hud, .mbox')) closeModal();", ui_text)
        self.assertIn("body.desktop-mode.collapsed.quota-panel.qp-up #hud{top:auto;bottom:10px}", ui_text)
        swift = (Path(overlay_data.__file__).resolve().parents[3] / "macos" / "Sources" / "main.swift")
        if swift.is_file():
            swift_text = swift.read_text(encoding="utf-8")
            for needle in ('case "quotaPanel":', "func openQuotaPanel()", "func closeQuotaPanel()",
                           "guard isCollapsed, !quotaPanelOpen else { return }",
                           "NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown])",
                           "__collabSetQuotaPanel('open', \\(growUp), \\(growRight))"):
                self.assertIn(needle, swift_text)

    def test_ui_expand_from_pill_scrolls_feed_to_latest(self) -> None:
        # 收起时消息区不显示、滚动位置丢失；从胶囊展开后要落到最新一条
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        self.assertIn("const wasCollapsed = document.body.classList.contains('collapsed');", ui_text)
        self.assertIn("if (wasCollapsed && !flag) {", ui_text)
        self.assertIn("const toBottom = () => { const feed = $('feed'); feed.scrollTop = feed.scrollHeight; };", ui_text)

    def test_ui_message_time_shows_date_before_today(self) -> None:
        # 今天的消息只显示时间；自然日更早的加「月-日」，跨年再加年份
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        match = re.search(r"(const rawTime = .*?)\n\s*const timeEl = ", ui_text, re.S)
        self.assertIsNotNone(match)
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required for this UI check")
        script = (
            "const assert = require('node:assert/strict');\n"
            "function fmt(time, dispatch, mix = false, child = false) {\n"
            "  const m = {time}, thread = {root: child ? {} : m, dispatch};\n"
            + match.group(1) + "\n  return timeText;\n}\n"
            "const now = new Date();\n"
            "const noon = (y, mo, d) => new Date(y, mo, d, 12, 34, 56).toISOString();\n"
            "const p2 = n => String(n).padStart(2, '0');\n"
            "assert.equal(fmt(noon(now.getFullYear(), now.getMonth(), now.getDate())), '12:34:56');\n"
            "const y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);\n"
            "const yText = fmt(noon(y.getFullYear(), y.getMonth(), y.getDate()));\n"
            "assert.ok(yText.endsWith(`${p2(y.getMonth() + 1)}-${p2(y.getDate())} 12:34:56`), yText);\n"
            "assert.equal(fmt(noon(now.getFullYear() - 2, 2, 5)), `${now.getFullYear() - 2}-03-05 12:34:56`);\n"
            # All projects uses the most recent dispatch only on the grouped call.
            "const later = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 15, 6, 7).getTime();\n"
            "const prior = noon(y.getFullYear(), y.getMonth(), y.getDate());\n"
            "assert.equal(fmt(prior, later, true), '15:06:07');\n"
            "assert.equal(fmt(prior, later, true, true), yText);\n"
            "assert.equal(fmt(prior, later), yText);\n"
            # 解析不了的时间串退回原来的截取方式
            "assert.equal(fmt('garbageT09:08:07xyz'), '09:08:07');\n"
        )
        done = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_ui_long_tags_truncate_inside_card(self) -> None:
        # 窄窗口下长标签（如 Worktree 分支名）要在卡片内省略，不能撑出去；完整分支名在悬停提示里
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        tag_rule = re.search(r"^\.tag\{([^}]*)\}", ui_text, re.M)
        self.assertIsNotNone(tag_rule)
        for needle in ("max-width:100%", "min-width:0", "overflow:hidden", "text-overflow:ellipsis"):
            self.assertIn(needle, tag_rule.group(1))
        self.assertIn("badge.title = `分支: ${branch || '待创建'} | 基准: ", ui_text)

    def test_ui_all_projects_option_and_project_switch_pins_bottom(self) -> None:
        # 「全部项目」选项：请求不带 project 参数，服务端即返回所有项目的留言
        ui_text = (Path(overlay_data.__file__).parent / "ui.html").read_text(encoding="utf-8")
        self.assertIn("const ALL_PROJECTS = '*';", ui_text)
        self.assertIn("allOpt.textContent = '◈ 全部项目';", ui_text)
        self.assertIn("if (reqProj !== ALL_PROJECTS) p.set('project', reqProj);", ui_text)
        self.assertIn("#project.all-proj{", ui_text)
        self.assertIn(".tag.proj-tag{", ui_text)
        # 切换项目（下拉、新建、归档）后第一次渲染要落到最新一条
        for action in ("state.project = peers ?", "state.project = data.project.id;",
                       "state.project = 'default';",
                       "function resetMessages()"):
            with self.subTest(action=action):
                block = ui_text.rsplit(action, 1)[1].split("}", 1)[0]
                self.assertIn("state.pinBottom = true;", block)
        self.assertIn("{ scrollToBottom: pin }", ui_text)
        # '*' 不是合法项目 id，不会与真实项目重名
        with self.assertRaises(ValueError):
            projects.get_project(self.root, "*")

        other = projects.create_project(self.root, "另一个项目", ["gemini", "codex"])
        self._post_call()
        self._post_call(project=other["id"])
        everything = overlay_data.build_messages_payload(self.root)
        self.assertEqual({m["project"] for m in everything["messages"]}, {"default", other["id"]})
        only = overlay_data.build_messages_payload(self.root, project=other["id"])
        self.assertEqual({m["project"] for m in only["messages"]}, {other["id"]})

    def test_overlay_dual_track_and_latest_call_icon_state(self) -> None:
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        for needle in ("quota_tracks", "high_water", "how_to_fetch", ".qbar", "上弧", "下弧", "probing", "不消耗模型 token", "arc-pill"):
            self.assertIn(needle, ui_text)
        self.assertNotIn("counts.error ? 'state-err'", ui_text)
        self.assertNotIn("dot.className", ui_text)
        self.assertNotIn("innerHTML", ui_text)
        self.assertIn("latestSt === 'error' && !latestCall.accepted_partial", ui_text)
        self.assertIn("latestCall.state_label || latestSt || 'done'", ui_text)
        for marker in (
            ".msg.st-timeout", ".msg.st-partial", ".tag.st-timeout", ".tag.st-partial",
            "m.accepted_partial", "m.target_accepted_partial", "部分完成 · 已 accept",
        ):
            self.assertIn(marker, ui_text)
        self.assertLess(ui_text.index(".msg.st-timeout"), ui_text.index(".msg.st-partial"))

    def test_api_messages_kind_report_rendering(self) -> None:
        call = self._post_call(**{"from": "cursor-cli", "to": "codex", "subject": "浮层回执测试"})
        with patch.object(runners, "execute_call", return_value=(0, "浮层回执摘要正文", "")):
            done = runners.run_saved(self.root, call["id"])
        self.assertEqual(done["status"], "done")

        with contextlib.ExitStack() as stack:
            try:
                srv = overlay_server.OverlayServer(self.root, 0, quiet=True)
            except PermissionError:
                port = 18790

                def connect(connection):
                    connection.sock, peer = socket.socketpair()

                    def serve():
                        with peer:
                            handler = overlay_server.make_handler_class(self.root, quiet=True)
                            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", port)))

                    threading.Thread(target=serve, daemon=True).start()

                stack.enter_context(patch.object(http.client.HTTPConnection, "connect", connect))
            else:
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                stack.callback(srv.server_close)
                stack.callback(srv.shutdown)

            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/api/messages?kind=report") as r:
                self.assertEqual(r.status, 200)
                payload = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(payload["messages"]), 1)
            rep = payload["messages"][0]
            self.assertEqual(rep["kind"], "report")
            self.assertEqual(rep["from"], "codex")
            self.assertEqual(rep["to"], "cursor-cli")
            self.assertEqual(rep["mention"], "@cursor-cli")
            self.assertEqual(rep["target_id"], call["id"])
            self.assertEqual(rep["target_short_id"], call["id"][-8:])
            self.assertEqual(rep["target_subject"], "浮层回执测试")
            self.assertEqual(rep["status"], "done")
            self.assertEqual(rep["state_label"], "已完成")
            self.assertEqual(rep["summary"], "浮层回执摘要正文")
            self.assertEqual(rep["output_path"], str(self.output.resolve()))
            self.assertTrue(rep["target_available"])

    def test_agy_live_quota_prefers_gemini_pool_over_claude_gpt(self) -> None:
        daemon_dir = self.root / "agy_daemon"
        daemon_dir.mkdir()
        (daemon_dir / "hub_1.json").write_text(
            json.dumps({"pid": os.getpid(), "httpPort": 54321, "csrfToken": "tok"}),
            encoding="utf-8",
        )
        summary_resp = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 0.853, "resetTime": "2026-12-08T06:05:19Z"},
                        {"window": "5h", "remainingFraction": 0.869, "resetTime": "2026-12-03T08:04:12Z"},
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 0.452, "resetTime": "2026-12-04T06:25:23Z"},
                        {"window": "5h", "remainingFraction": 0.0, "resetTime": "2026-12-03T07:00:00Z"},
                    ],
                },
            ]
        }
        env_clean = {k: v for k, v in os.environ.items() if k != "COLLAB_AGY_LIVE_QUOTA_DISABLE"}
        with patch.dict(os.environ, env_clean, clear=True), \
                patch.object(availability, "_post_local_hub", return_value=summary_resp):
            res = availability.load_agy_live_quota((daemon_dir,))
        self.assertTrue(res["available"])
        self.assertEqual(res["selected_pool"], "Gemini Models")
        self.assertEqual(res["quota_5h_remaining_pct"], 86.9)
        self.assertEqual(res["quota_week_remaining_pct"], 85.3)
        self.assertEqual(res["reset_5h_at"], "2026-12-03T08:04:12Z")
        self.assertEqual(res["reset_week_at"], "2026-12-08T06:05:19Z")
        avail_map = availability.check_all(self.root, live_quotas={"agy": res, "codex": {"available": False}})
        self.assertTrue(avail_map["agy"]["available"])

        # 无 Gemini 分组时回退读取可用池
        fallback_resp = {
            "groups": [
                {
                    "displayName": "Default Pool",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 0.61, "resetTime": "2026-12-09T00:00:00Z"},
                        {"window": "5h", "remainingFraction": 0.42, "resetTime": "2026-12-03T09:00:00Z"},
                    ],
                }
            ]
        }
        with patch.dict(os.environ, env_clean, clear=True), \
                patch.object(availability, "_post_local_hub", return_value=fallback_resp):
            fb = availability.load_agy_live_quota((daemon_dir,))
        self.assertTrue(fb["available"])
        self.assertIsNone(fb["selected_pool"])
        self.assertEqual(fb["quota_5h_remaining_pct"], 42.0)
        self.assertEqual(fb["quota_week_remaining_pct"], 61.0)

    def test_helper_models_collapsed_into_single_api_channel_and_modal_focus(self) -> None:
        from collab import helper_models

        with tempfile.TemporaryDirectory() as fake_home:
            secrets = ("secret-helper-alpha-111", "secret-helper-beta-222", "secret-helper-gamma-333")
            with patch.dict(os.environ, {"HOME": str(Path(fake_home).resolve())}):
                helper_models.add(self.root, "m-one", "model-one", "https://provider-a.example/v1", None, secrets[0])
                helper_models.add(self.root, "m-two", "model-two", "https://provider-a.example/v1", None, secrets[1])
                helper_models.add(self.root, "m-three", "model-three", "https://provider-b.example/v1", None, secrets[2])
                q_payload = overlay_data.build_quota_payload(self.root, daily_cache_path=self.root / "no.json")

        channel_ids = [c["id"] for c in q_payload["channels"]]
        self.assertEqual(channel_ids.count("api"), 1)
        for alias in ("m-one", "m-two", "m-three"):
            self.assertNotIn(alias, channel_ids)
        api_ch = next(c for c in q_payload["channels"] if c["id"] == "api")
        self.assertEqual(api_ch["helper_models_count"], 3)
        self.assertEqual(
            [(m["alias"], m["model_id"], m["host"]) for m in api_ch["helper_models"]],
            [
                ("m-one", "model-one", "provider-a.example"),
                ("m-three", "model-three", "provider-b.example"),
                ("m-two", "model-two", "provider-a.example"),
            ],
        )
        dumped = json.dumps(q_payload, ensure_ascii=False)
        for secret in secrets:
            self.assertNotIn(secret, dumped)
        self.assertNotIn("key_ref", dumped)

        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("openQuotaModal(ch.id)", ui_text)
        self.assertIn("qtabs", ui_text)
        self.assertIn("helperModels", ui_text)

    def _http_post_json(self, path: str, body: dict[str, Any], headers: list[str] | None = None) -> tuple[int, dict[str, Any]]:
        if headers is None:
            headers = ["Host: 127.0.0.1:18790", "Origin: http://127.0.0.1:18790"]
        data = json.dumps(body).encode("utf-8")
        lines = [
            f"POST {path} HTTP/1.1",
            *headers,
            "Content-Type: application/json",
            f"Content-Length: {len(data)}",
            "",
            "",
        ]
        client, peer = socket.socketpair()
        with client, peer:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            client.settimeout(5)
            client.sendall("\r\n".join(lines).encode("utf-8") + data)
            client.shutdown(socket.SHUT_WR)
            handler = overlay_server.make_handler_class(self.root, quiet=True)
            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
            response = http.client.HTTPResponse(client)
            response.begin()
            return response.status, json.loads(response.read())

    def _http_get_json(self, path: str) -> tuple[int, dict[str, Any]]:
        lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1:18790", "Origin: http://127.0.0.1:18790", "", ""]
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(5)
            client.sendall("\r\n".join(lines).encode("utf-8"))
            client.shutdown(socket.SHUT_WR)
            handler = overlay_server.make_handler_class(self.root, quiet=True)
            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
            response = http.client.HTTPResponse(client)
            response.begin()
            return response.status, json.loads(response.read())

    def test_overlay_delivery_views_followup_endpoint_preview_summary_and_ui_isolation(self) -> None:
        # 1) 受管已完成单 + 后续 review（验证 recent_deliveries 不被 review 隐藏） + manual 待推进单 + starting 单
        c_done = self._post_call(subject="待查收交付")
        pre1 = runners.preclaim_run(self.root, c_done["id"], managed=True)
        runners.run_saved(
            self.root,
            c_done["id"],
            claim_run_id=pre1["run_id"],
            managed=True,
            no_feedback=False,
            runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="DELIVERY_OUT token=tok_secret_123\n", stderr=""),
        )
        schema.post_message(self.root, {
            "v": 1, "kind": "review", "from": "codex", "to": "gemini",
            "subject": "补充审阅", "review": {"target_id": c_done["id"], "verdict": "accept", "comment": "ok"},
        })

        c_manual = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "gemini", "to": "codex",
            "subject": "人工确认任务",
            "call": {"cli": "codex", "input_path": str(self.task), "output_path": str(self.root / "manual.txt"), "dispatch_mode": "manual"},
        })
        c_start = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "gemini", "to": "codex",
            "subject": "刚预占位",
            "call": {"cli": "codex", "input_path": str(self.task), "output_path": str(self.root / "start.txt")},
        })
        runners.preclaim_run(self.root, c_start["id"], managed=True)

        payload = overlay_data.build_messages_payload(self.root)
        self.assertEqual(payload["pickup_counts_by_from"].get("gemini"), 1)
        self.assertEqual(payload["delivery_counts"]["awaiting_pickup"], 1)
        self.assertEqual(payload["delivery_counts"]["running_async"], 1)
        self.assertEqual(payload["delivery_counts"]["manual_pending"], 1)

        by_id = {m["id"]: m for m in payload["messages"]}
        self.assertEqual(by_id[c_start["id"]]["state_label"], "启动中")
        self.assertEqual(by_id[c_manual["id"]]["dispatch_mode"], "manual")
        self.assertEqual(by_id[c_done["id"]]["delivery_state"], "awaiting_pickup")
        self.assertEqual(by_id[c_done["id"]]["followup_activity"]["reviews"], 1)
        # 即使存在后续 review，recent_deliveries 依然保留该交付记录
        self.assertEqual(len(payload["recent_deliveries"]), 1)
        self.assertEqual(payload["recent_deliveries"][0]["followup_activity"]["reviews"], 1)

        # 2) read_safe_preview 支持 snapshot 与 runner_log 并脱敏
        snap_pv = overlay_data.read_safe_preview(self.root, c_done["id"], "snapshot", run_id=pre1["run_id"])
        self.assertTrue(snap_pv["available"])
        self.assertIn("DELIVERY_OUT", snap_pv["text"])
        self.assertNotIn("tok_secret_123", snap_pv["text"])
        log_pv = overlay_data.read_safe_preview(self.root, c_done["id"], "runner_log", run_id=pre1["run_id"])
        self.assertTrue(log_pv["available"])
        self.assertIn("finished", log_pv["text"])

        # 3) POST /api/followup 同源校验与条件确认
        self.assertEqual(
            self._http_post_json("/api/followup", {"id": c_done["id"], "run_id": pre1["run_id"]}, ["Host: 127.0.0.1:18790"])[0],
            403,
        )
        self.assertEqual(
            self._http_post_json("/api/followup", {"id": c_done["id"], "run_id": pre1["run_id"], "snapshot_id": "snap_00000000"})[0],
            409,
        )
        snap_id = by_id[c_done["id"]]["snapshot_id"]
        ok_code, ok_body = self._http_post_json(
            "/api/followup",
            {"id": c_done["id"], "run_id": pre1["run_id"], "snapshot_id": snap_id},
        )
        self.assertEqual(ok_code, 200)
        self.assertTrue(ok_body["ok"])
        self.assertEqual(ok_body["acked_by"], "user")
        self.assertEqual(ok_body["delivery_state"], "picked_up")
        # 确认后 recent_deliveries 依然存在（不吞历史交付），pickup_counts_by_from 归零
        after = overlay_data.build_messages_payload(self.root)
        self.assertEqual(after["pickup_counts_by_from"], {})
        self.assertEqual(len(after["recent_deliveries"]), 1)

        # 4) 新开 --force 第 2 轮并完成：旧 run_id 确认不能误清第 2 轮提醒
        pre2 = runners.preclaim_run(self.root, c_done["id"], force=True, expected_run_id=pre1["run_id"], managed=True)
        runners.run_saved(
            self.root,
            c_done["id"],
            force=True,
            claim_run_id=pre2["run_id"],
            managed=True,
            no_feedback=True,
            runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="ROUND2\n", stderr=""),
        )
        self._http_post_json("/api/followup", {"id": c_done["id"], "run_id": pre1["run_id"], "snapshot_id": snap_id})
        after_r2 = overlay_data.build_messages_payload(self.root)
        self.assertEqual(after_r2["delivery_counts"]["awaiting_pickup"], 1)

        # 5) GET /api/summary 返回规则摘要
        sum_code, sum_body = self._http_get_json("/api/summary?project=default&refresh=1")
        self.assertEqual(sum_code, 200)
        self.assertTrue(sum_body["ok"])
        self.assertIn("## Action Required", sum_body["text"])

        # 6) ui.html 视觉隔离与查收口令文案校验
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn(".pickup-badge", ui_text)
        self.assertIn("bottom:-4px;right:-4px", ui_text)
        self.assertIn("#pickup-bar", ui_text)
        self.assertIn("#recent-bar", ui_text)
        self.assertIn("/api/followup", ui_text)
        self.assertIn("collab_pickup(", ui_text)
        self.assertIn("客户端取消等待 ≠ 中止任务", ui_text)

    def test_start_overlay_daemon_delegates_to_app_on_darwin_and_respects_no_app(self) -> None:
        app_dir = self.root / "macos" / "build" / "CollabOverlay.app"
        app_dir.mkdir(parents=True)
        pid_file = overlay_server._pid_file(self.root)

        def fake_open(cmd, **_kwargs):
            self.assertEqual(cmd[:3], ["/usr/bin/open", "-n", str(app_dir)])
            overlay_server._write_pid_file(self.root, port=18888, pid=43210)
            return SimpleNamespace(returncode=0)

        with patch.object(overlay_server.sys, "platform", "darwin"), \
             patch.dict(os.environ, {"COLLAB_OVERLAY_NO_APP": ""}, clear=False), \
             patch.object(overlay_server.subprocess, "run", side_effect=fake_open) as run_mock, \
             patch.object(overlay_server, "_inspect_overlay_pid", return_value="match"), \
             patch.object(overlay_server.subprocess, "Popen") as popen_mock:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = overlay_server.start_overlay_daemon(self.root, port=18888)
        self.assertEqual(rc, 0)
        run_mock.assert_called_once()
        popen_mock.assert_not_called()
        self.assertIn("managed_by=", buf.getvalue())
        self.assertTrue(pid_file.is_file())

        pid_file.unlink()
        stderr = io.StringIO()
        with patch.object(overlay_server.sys, "platform", "darwin"), \
             patch.dict(os.environ, {"COLLAB_OVERLAY_NO_APP": ""}, clear=False), \
             patch.object(overlay_server.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(overlay_server, "_wait_for_overlay_pid", return_value=None) as wait_mock, \
             patch.object(overlay_server.subprocess, "Popen") as popen_mock, \
             contextlib.redirect_stderr(stderr):
            rc = overlay_server.start_overlay_daemon(self.root, port=18888)
        self.assertEqual(rc, 1)
        wait_mock.assert_called_once_with(pid_file, self.root.resolve(), 18888, timeout_sec=8.0)
        popen_mock.assert_not_called()
        self.assertIn("等待浮层服务 PID 超时", stderr.getvalue())
        self.assertIn(str(overlay_server._log_file(self.root)), stderr.getvalue())

        class FakeProc:
            pid = 54321

            @staticmethod
            def poll():
                return None

        def fake_popen(cmd, **_kwargs):
            if cmd[0] == "/usr/bin/open":
                return None
            self.assertEqual(cmd[1:4], ["-m", "collab", "overlay"])
            overlay_server._write_pid_file(self.root, port=18889, pid=54321)
            return FakeProc()

        for no_app in ("", "1"):
            with self.subTest(no_app=no_app), \
                 patch.object(overlay_server.sys, "platform", "darwin"), \
                 patch.dict(os.environ, {"COLLAB_OVERLAY_NO_APP": no_app}, clear=False), \
                 patch.object(overlay_server.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as run_mock, \
                 patch.object(overlay_server, "_wait_for_overlay_pid") as wait_mock, \
                 patch.object(overlay_server.subprocess, "Popen", side_effect=fake_popen) as popen_mock:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = overlay_server.start_overlay_daemon(self.root, port=18889)
                self.assertEqual(rc, 0)
                wait_mock.assert_not_called()
                if no_app:
                    run_mock.assert_not_called()
                    popen_mock.assert_called_once()
                else:
                    run_mock.assert_called_once()
                self.assertEqual(popen_mock.call_args_list[0].args[0][1:4], ["-m", "collab", "overlay"])
                self.assertIn("pid=54321", stdout.getvalue())
                pid_file.unlink()


if __name__ == "__main__":
    unittest.main()
