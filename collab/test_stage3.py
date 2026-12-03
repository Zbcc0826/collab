"""阶段 3 单测：--cli cursor-cli 接入、wake_mode 区分、项目级 pulse/watch 分发与项目生命周期。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import unittest.mock
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from collab import availability, cli, mail, projects, pulse, registry, runners, schema, watch
from collab.overlay import server as overlay_server


class Stage3Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self._tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("只读检查。\n", encoding="utf-8")
        self.output = self.root / "out.txt"
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "COLLAB_ROOT",
                "COLLAB_CODEX_PROBE",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE",
                "COLLAB_CODEX_SESSIONS_DIR",
                "COLLAB_CURSOR",
            )
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")
        codex_probe_mod = __import__("collab.codex_probe", fromlist=["reset_runtime_state"])
        codex_probe_mod.reset_runtime_state()

    def tearDown(self) -> None:
        for k, val in self._old_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        self._tmp.cleanup()

    def _call(self, **extra) -> dict:
        raw = {
            "v": 1,
            "kind": "call",
            "from": "agy",
            "to": "cursor-cli",
            "subject": "阶段3测试调用",
            "call": {
                "cli": "cursor-cli",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
            },
        }
        raw.update(extra)
        return schema.post_message(self.root, raw)

    def test_cursor_cli_runner_argv_modes_and_report_summary(self) -> None:
        os.environ["COLLAB_CURSOR"] = "/tmp/fake-cursor-agent"
        default_argv = runners.cursor_argv({"cwd": str(self.root)}, "hello")
        self.assertEqual(default_argv[0], "/tmp/fake-cursor-agent")
        self.assertIn("--print", default_argv)
        self.assertIn("--mode", default_argv)
        self.assertEqual(default_argv[default_argv.index("--mode") + 1], "plan")
        self.assertNotIn("--force", default_argv)
        self.assertNotIn("--yolo", default_argv)

        ask_argv = runners.cursor_argv({"cwd": str(self.root), "mode": "ask", "model": "sonnet-4"}, "hi")
        self.assertEqual(ask_argv[ask_argv.index("--mode") + 1], "ask")
        self.assertEqual(ask_argv[ask_argv.index("--model") + 1], "sonnet-4")

        edit_argv = runners.cursor_argv(
            {"cwd": str(self.root), "mode": "edit", "sandbox": "workspace-write"},
            "edit",
        )
        self.assertNotIn("--mode", edit_argv)
        with self.assertRaises(ValueError):
            runners.cursor_argv({"cwd": str(self.root), "mode": "edit", "sandbox": "read-only"}, "bad")
        with self.assertRaises(ValueError):
            runners.cursor_argv({"cwd": str(self.root), "mode": "plan", "sandbox": "workspace-write"}, "bad")

        # cursor-cli mode=edit 必须配 sandbox=workspace-write；gemini 仍严禁作为 cli
        with self.assertRaises(ValueError):
            schema.validate_call({
                "cli": "cursor-cli",
                "mode": "edit",
                "sandbox": "read-only",
                "input_path": str(self.task),
                "output_path": str(self.output),
            })
        valid_edit = schema.validate_call({
            "cli": "cursor-cli",
            "mode": "edit",
            "sandbox": "workspace-write",
            "input_path": str(self.task),
            "output_path": str(self.output),
        })
        self.assertEqual(valid_edit["mode"], "edit")
        self.assertEqual(valid_edit["sandbox"], "workspace-write")

        with self.assertRaises(ValueError):
            schema.validate_call({"cli": "gemini", "input_path": str(self.task), "output_path": str(self.output)})
        with self.assertRaises(ValueError):
            schema.validate_call({"cli": "codex", "mode": "plan", "input_path": str(self.task), "output_path": str(self.output)})

        msg = self._call(call={"cli": "cursor-cli", "mode": "plan", "prompt": "Cursor 审查测试"})
        seen: list[list[str]] = []

        def fake_runner(argv, **_kwargs):
            seen.append(argv)
            payload = json.dumps({"type": "result", "subtype": "success", "result": "CURSOR_REVIEW_OK"})
            return unittest.mock.Mock(returncode=0, stdout=payload, stderr="")

        res = runners.run_saved(self.root, msg["id"], runner=fake_runner)
        self.assertEqual(res["status"], "done")
        self.assertTrue(seen and seen[0][0] == "/tmp/fake-cursor-agent")
        reports = schema.list_messages(self.root, to="agy", kind="report")
        self.assertEqual(len(reports), 1)
        self.assertIn("CURSOR_REVIEW_OK", reports[0]["report"]["summary"])

    def test_registry_wake_mode_backward_compat_and_cli(self) -> None:
        # 旧 6 字段 agents.json（含旧 id "cursor" 且无 wake_mode）读取时自动迁为 cursor-cli 且默认 poll
        legacy_rows = [
            {
                "id": "cursor",
                "short_name": "Cu",
                "display_name": "cursor",
                "cli_doc": "Agent_Description/cursor.md",
                "quota_provider": "none",
                "enabled": True,
            },
            {
                "id": "codex",
                "short_name": "Cx",
                "display_name": "codex",
                "cli_doc": "Agent_Description/codex.md",
                "quota_provider": "codex",
                "enabled": True,
            },
        ]
        for row in legacy_rows:
            registry.prepare(self.root, {**row, "wake_mode": "poll"})
        (self.root / "agents.json").write_text(json.dumps(legacy_rows, ensure_ascii=False), encoding="utf-8")

        loaded = registry.read(self.root)
        self.assertIn("cursor-cli", loaded)
        self.assertEqual(loaded["cursor-cli"]["wake_mode"], "poll")
        self.assertEqual(loaded["codex"]["wake_mode"], "poll")

        self.assertEqual(cli.main(["agent", "register", "worker", "--short", "Wk", "--wake", "dispatch"]), 0)
        self.assertEqual(registry.read(self.root)["worker"]["wake_mode"], "dispatch")
        self.assertEqual(cli.main(["agent", "wake", "cursor-cli", "dispatch"]), 0)
        self.assertEqual(registry.read(self.root)["cursor-cli"]["wake_mode"], "dispatch")

    def test_project_scoped_pulse_and_event_id(self) -> None:
        alpha = projects.create_project(self.root, "Alpha", ["agy", "cursor-cli", "codex"])
        beta = projects.create_project(self.root, "Beta", ["agy", "cursor-cli", "codex"])

        self._call(project=alpha["id"], subject="Alpha任务1")
        p_alpha_1 = pulse.check_pulse(self.root, project=alpha["id"], commit=True)
        p_beta_ro = pulse.check_pulse(self.root, project=beta["id"], commit=False)
        self.assertEqual(p_alpha_1["pending_calls"], 1)
        self.assertEqual(p_beta_ro["pending_calls"], 0)
        self.assertTrue(p_alpha_1["changes"][0]["event_id"])

        # 只读采样不会消费变化；切到 beta 提交基线也不会影响 alpha 基线
        p_beta_1 = pulse.check_pulse(self.root, project=beta["id"], commit=True)
        self.assertEqual(p_beta_1["pending_calls"], 0)
        self._call(project=beta["id"], subject="Beta任务1")
        p_alpha_2 = pulse.check_pulse(self.root, project=alpha["id"], commit=True)
        p_beta_2 = pulse.check_pulse(self.root, project=beta["id"], commit=False)
        self.assertFalse(p_alpha_2["changed"])
        self.assertTrue(p_beta_2["changed"])
        self.assertEqual(p_beta_2["pending_calls"], 1)

    def test_watch_passive_and_dispatch_guardrails(self) -> None:
        alpha = projects.create_project(self.root, "WatchProj", ["agy", "cursor-cli", "codex"], cwd=str(self.root))
        c1 = self._call(project=alpha["id"], to="cursor-cli", subject="默认poll等待巡检")
        deduper = watch.EventDeduper()

        # 1) 默认 dispatch=False 绝不执行任务，且 EventDeduper 对同一事件去重
        res_notify = watch.watch_once(self.root, project=alpha["id"], dispatch=False, deduper=deduper)
        self.assertEqual(res_notify["dispatched"], [])
        self.assertEqual(len(res_notify["notifications"]), 1)
        _, raw_c1 = schema.find_message(self.root, c1["id"])
        self.assertEqual(raw_c1["status"], "open")

        res_dup = watch.watch_once(self.root, project=alpha["id"], dispatch=False, deduper=deduper)
        self.assertEqual(res_dup["notifications"], [])

        # 2) 开启 dispatch=True，cursor-cli 仍是 poll -> 跳过并保留待办
        res_skip_poll = watch.watch_once(
            self.root,
            project=alpha["id"],
            dispatch=True,
            runner=lambda *_a, **_kw: self.fail("wake_mode=poll 不应触发 runner"),
        )
        self.assertEqual(res_skip_poll["dispatched"], [])
        self.assertEqual(res_skip_poll["skipped"][0]["reason"], "wake_mode_poll")

        # 3) 把 cursor-cli 设为 dispatch，edit+workspace-write 仍需 allow_writes，plan 只读才会执行
        registry.set_wake_mode(self.root, "cursor-cli", "dispatch")
        c_edit = self._call(
            project=alpha["id"],
            to="cursor-cli",
            subject="可写调用需审批",
            call={"cli": "cursor-cli", "mode": "edit", "sandbox": "workspace-write", "prompt": "修改代码"},
        )
        seen_runs: list[str] = []

        def ok_runner(argv, **_kw):
            seen_runs.append(argv[-1])
            return unittest.mock.Mock(returncode=0, stdout=json.dumps({"result": "DISPATCH_OK"}), stderr="")

        res_disp = watch.watch_once(self.root, project=alpha["id"], dispatch=True, allow_writes=False, runner=ok_runner)
        self.assertEqual([d["id"] for d in res_disp["dispatched"]], [c1["id"]])
        self.assertTrue(any(s["id"] == c_edit["id"] and s["reason"] == "write_requires_approval" for s in res_disp["skipped"]))

        # agy 省略 mode 属于默认可写，allow_writes=False 必须拦截；仅显式 mode="plan" 视作只读
        self.assertFalse(watch.is_readonly_call({"cli": "agy"}))
        self.assertFalse(watch.is_readonly_call({"cli": "agy", "mode": "accept-edits"}))
        self.assertTrue(watch.is_readonly_call({"cli": "agy", "mode": "plan"}))

        # 4) 跳数熔断 max_hops
        rev = schema.post_message(self.root, {
            "v": 1,
            "kind": "review",
            "from": "agy",
            "to": "cursor-cli",
            "subject": "hop1",
            "review": {"target_id": c1["id"], "verdict": "revise", "comment": "hop1"},
        })
        c_hop2 = self._call(
            project=alpha["id"],
            to="cursor-cli",
            relates_to=rev["id"],
            subject="hop2超深",
            call={"cli": "cursor-cli", "mode": "plan", "prompt": "太深了"},
        )
        res_hops = watch.watch_once(
            self.root,
            project=alpha["id"],
            dispatch=True,
            max_hops=2,
            runner=ok_runner,
        )
        self.assertTrue(any(s["id"] == c_hop2["id"] and s["reason"] == "max_hops" for s in res_hops["skipped"]))

        # 5) 冷却期内跳过；连续失败熔断 max_errors=1
        availability.record_cooldown(self.root, "cursor-cli", available_at=datetime.now().astimezone() + timedelta(minutes=10))
        res_cool = watch.watch_once(self.root, project=alpha["id"], dispatch=True, max_hops=10)
        self.assertTrue(any(s["reason"] == "unavailable" for s in res_cool["skipped"]))
        availability.clear_cooldown(self.root, "cursor-cli")

        self._call(project=alpha["id"], to="cursor-cli", subject="必然失败", call={"cli": "cursor-cli", "prompt": "fail"})
        res_err = watch.watch_once(
            self.root,
            project=alpha["id"],
            dispatch=True,
            max_hops=10,
            max_errors=1,
            runner=lambda *_a, **_kw: unittest.mock.Mock(returncode=1, stdout="", stderr="boom"),
        )
        self.assertTrue(res_err["circuit_open"])
        self.assertEqual(res_err["consecutive_errors"], 1)
        self.assertGreaterEqual(len(res_err["dispatched"]), 1)

    def test_project_lifecycle_and_http_endpoints(self) -> None:
        alpha = projects.create_project(self.root, "生命周期", ["cursor-cli", "codex", "agy"], cwd=str(self.root))
        msg = self._call(project=alpha["id"], subject="归档前保留历史", call={"cli": "cursor-cli", "prompt": "留档"})

        # 成员移除 & 不能移除最后一人 & 重命名
        self.assertEqual(cli.main(["project", "members", alpha["id"], "--agent", "agy", "--remove"]), 0)
        self.assertEqual(projects.get_project(self.root, alpha["id"])["collaborators"], ["cursor-cli", "codex"])
        with self.assertRaises(ValueError):
            projects.remove_collaborators(self.root, alpha["id"], ["cursor-cli", "codex"])
        self.assertEqual(cli.main(["project", "rename", alpha["id"], "--name", "新名字"]), 0)
        self.assertEqual(projects.get_project(self.root, alpha["id"])["name"], "新名字")

        # HTTP: GET /api/projects, GET /api/inbox-pulse?project=..., POST /api/projects/update
        srv = overlay_server.OverlayServer(self.root, port=0, quiet=True)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            req = urllib.request.Request(
                f"{base}/api/projects/update",
                data=json.dumps({"id": alpha["id"], "name": "浮层改名", "archived": True}).encode("utf-8"),
                method="POST",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                up = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(up["ok"])
            self.assertEqual(up["project"]["name"], "浮层改名")
            self.assertTrue(up["project"]["archived"])

            with urllib.request.urlopen(f"{base}/api/projects", timeout=5) as resp:
                plist = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(any(p["id"] == alpha["id"] for p in plist["projects"]))
            self.assertTrue(any("wake_mode" in a for a in plist["agents"]))

            with urllib.request.urlopen(f"{base}/api/inbox-pulse?project=default", timeout=5) as resp:
                pulse_payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(pulse_payload["project"], "default")
        finally:
            srv.shutdown()
            srv.server_close()

        # 已归档项目禁止新投递，但仍可读历史上下文，也可取消归档
        with self.assertRaises(ValueError):
            self._call(project=alpha["id"], subject="归档后禁止")
        ctx = mail.build_context(self.root, alpha["id"], "cursor-cli", load_ids=[msg["id"]])
        self.assertEqual(ctx["loaded"][0]["id"], msg["id"])
        self.assertEqual(cli.main(["project", "unarchive", alpha["id"]]), 0)
        self.assertFalse(projects.get_project(self.root, alpha["id"])["archived"])
        with self.assertRaises(ValueError):
            projects.update_project(self.root, "default", archived=True)

        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("btn-project-edit", ui_text)
        self.assertIn("/api/projects/update", ui_text)
        self.assertIn("/api/inbox-pulse?project=", ui_text)


if __name__ == "__main__":
    unittest.main()
