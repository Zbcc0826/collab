"""项目、共享往来压缩，以及 Codex 额度到点自动读取。不启动真实 Codex。"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from collab import availability, cli, codex_probe, mail, mcp_server, projects, registry, runners, schema
from collab.overlay import data as overlay_data
from collab.overlay import server as overlay_server


class ProjectCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.root = Path(self._tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("任务正文不要整段进时间线。" + ("甲" * 400), encoding="utf-8")
        self.output = self.root / "out.txt"
        self._old_env = {
            key: os.environ.get(key)
            for key in ("COLLAB_ROOT", "COLLAB_CODEX_PROBE", "COLLAB_AGY_LIVE_QUOTA_DISABLE", "COLLAB_CODEX_SESSIONS_DIR")
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")

    def tearDown(self) -> None:
        for key, old_val in self._old_env.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        self._tmp.cleanup()

    def _call(self, **extra) -> dict:
        raw = {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "核对入口",
            "body": "这是一封很长的正文，" + ("乙" * 300),
            "call": {
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
            },
        }
        raw.update(extra)
        return schema.post_message(self.root, raw)

    def test_default_project_includes_registered_agents_and_legacy_mail(self) -> None:
        message = self._call()
        self.assertEqual(message["project"], "default")
        stored = json.loads((self.root / "inbox" / "codex" / f"{message['id']}.json").read_text(encoding="utf-8"))
        del stored["project"]
        (self.root / "inbox" / "codex" / f"{message['id']}.json").write_text(
            json.dumps(stored, ensure_ascii=False),
            encoding="utf-8",
        )
        rows = projects.list_projects(self.root)
        default = next(row for row in rows if row["id"] == "default")
        self.assertEqual(default["name"], "默认项目")
        self.assertIn("codex", default["collaborators"])
        self.assertIn("cursor-cli", default["collaborators"])
        visible = schema.list_messages(self.root, project="default")
        self.assertEqual([item["id"] for item in visible], [message["id"]])

    def test_cli_call_routing_migration_and_json_validation(self) -> None:
        def run(*args: str) -> tuple[int, str, str]:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = cli.main(list(args))
            return status, out.getvalue(), err.getvalue()

        repo = self.root / "repo"
        repo.mkdir()
        team = projects.create_project(self.root, "Example project", ["cursor-cli", "codex"], cwd=str(repo))
        call = (
            "post", "call", "--from", "cursor-cli", "--to", "codex", "--subject", "路由测试",
            "--prompt", "仅测试投递", "--cwd", str(repo), "--force",
        )

        status, output, info = run(*call)
        self.assertEqual(status, 0, info)
        message_id, message_path = output.splitlines()
        self.assertTrue(Path(message_path).is_file())
        self.assertEqual(schema.find_message(self.root, message_id)[1]["project"], "default")
        self.assertIn(schema.CALL_PROJECT_WARNING, info)
        status, _, stderr = run(*call, "--relates-to", "")
        self.assertNotEqual(status, 0)
        self.assertIn("id 必须是", stderr)
        self.assertEqual(run("project", "call-routing", "strict"), (0, "strict\n", ""))

        status, output, info = run(*call, "--project", team["id"])
        self.assertEqual(status, 0, info)
        parent_id = output.splitlines()[0]
        self.assertEqual(info.strip(), f"project={team['id']}")

        status, output, info = run(*call, "--relates-to", parent_id)
        self.assertEqual(status, 0, info)
        self.assertEqual(schema.find_message(self.root, output.splitlines()[0])[1]["project"], team["id"])
        before = schema.iter_message_files(self.root)
        artifacts = set(self.root.glob("projects/*/artifacts/*"))
        for options, error in (
            ((), schema.CALL_PROJECT_REQUIRED),
            (("--relates-to", "missing-call"), "找不到留言"),
            (("--project", "default", "--relates-to", "missing-call"), "找不到留言"),
            (("--project", "default", "--relates-to", parent_id), "同一个项目"),
        ):
            with self.subTest(options=options):
                status, _, stderr = run(*call, *options)
                self.assertNotEqual(status, 0)
                self.assertIn(error, stderr)

        raw_path = self.root / "call.json"
        raw = {
            "v": 1, "kind": "call", "from": "cursor-cli", "to": "codex",
            "subject": "JSON 路由测试", "call": {"prompt": "仅测试投递"},
        }
        for fields, error in (({}, schema.CALL_PROJECT_REQUIRED), ({"relates_to": "missing-call"}, "找不到留言")):
            raw_path.write_text(json.dumps({**raw, **fields}), encoding="utf-8")
            status, _, stderr = run("post", "file", str(raw_path))
            self.assertNotEqual(status, 0)
            self.assertIn(error, stderr)
        self.assertEqual(set(schema.iter_message_files(self.root)), set(before))
        self.assertEqual(set(self.root.glob("projects/*/artifacts/*")), artifacts)

        raw_path.write_text(json.dumps({**raw, "project": "default"}), encoding="utf-8")
        status, output, info = run("post", "file", str(raw_path))
        self.assertEqual(status, 0, info)
        self.assertEqual(schema.find_message(self.root, output.splitlines()[0])[1]["project"], "default")

    def test_mcp_interleaved_project_dispatch_and_strict_preflight(self) -> None:
        server = mcp_server.CollabMCPServer(self.root, default_agent="gemini")
        call = {"to": "cursor-cli", "subject": "路由测试", "prompt": "仅测试投递", "force": True}
        legacy = server.call_tool("collab_post_call", call)
        self.assertIn("warning", legacy["structuredContent"])
        self.assertEqual(legacy["structuredContent"]["project"], "default")
        blank_related = server.call_tool("collab_post_call", {**call, "relates_to": ""})
        self.assertTrue(blank_related["isError"])
        self.assertIn("id 必须是", blank_related["content"][0]["text"])

        projects.set_call_routing_mode(self.root, "strict")
        members = ["gemini", "cursor-cli"]
        alpha = projects.create_project(self.root, "skills project", members)["id"]
        beta = projects.create_project(self.root, "bid project", members)["id"]
        for project in (alpha, beta, alpha, "default"):
            result = server.call_tool("collab_post_call", {**call, "project": project})
            self.assertFalse(result["isError"], result)
            payload = result["structuredContent"]
            self.assertNotIn("warning", payload)
            self.assertEqual(payload["project"], project)
            if project == alpha:
                parent_id = payload["id"]
        child = server.call_tool("collab_post_call", {**call, "relates_to": parent_id})
        self.assertEqual(child["structuredContent"]["project"], alpha)
        for fields, error in (
            ({"cwd": str(self.root)}, schema.CALL_PROJECT_REQUIRED),
            ({"relates_to": "missing-call"}, "找不到留言"),
            ({"project": beta, "relates_to": parent_id}, "同一个项目"),
        ):
            with self.subTest(fields=fields):
                with unittest.mock.patch.object(mcp_server, "compose_call_prompt_with_memory") as compose:
                    result = server.call_tool("collab_post_call", {**call, **fields})
                    self.assertTrue(result["isError"], result)
                    self.assertIn(error, result["content"][0]["text"])
                    compose.assert_not_called()

    def test_legacy_cursor_registration_becomes_cursor_cli(self) -> None:
        legacy = registry.record("cursor", "Cu", doc="Agent_Description/cursor.md")
        registry.write_json(self.root / "agents.json", [legacy, registry.record("codex", "Cx", quota="codex")])
        (self.root / "inbox" / "codex").mkdir(parents=True)
        registry.write_json(
            self.root / "inbox" / "codex" / "old.json",
            {"v": 1, "id": "old", "from": "cursor", "to": "codex", "call": {"cli": "cursor"}},
        )
        registry.write_json(
            self.root / "projects.json",
            {"v": 1, "projects": [{"id": "default", "name": "默认项目", "collaborators": ["cursor", "codex"]}]},
        )
        agents = registry.read(self.root)
        self.assertIn("cursor-cli", agents)
        self.assertNotIn("cursor", agents)
        self.assertEqual(agents["cursor-cli"]["cli_doc"], "Agent_Description/Cursor_CLI.md")
        stored = json.loads((self.root / "inbox" / "codex" / "old.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["from"], "cursor-cli")
        self.assertEqual(stored["call"]["cli"], "cursor-cli")
        projects_data = json.loads((self.root / "projects.json").read_text(encoding="utf-8"))
        self.assertEqual(projects_data["projects"][0]["collaborators"], ["cursor-cli", "codex"])

    def test_create_selects_collaborators_and_rejects_outsiders(self) -> None:
        omitted = projects.create_project(self.root, "全选项目")
        self.assertGreaterEqual(len(omitted["collaborators"]), 4)
        created = projects.create_project(self.root, "示例核查", ["cursor-cli", "codex"])
        self.assertEqual(created["collaborators"], ["cursor-cli", "codex"])
        self._call(project=created["id"])
        with self.assertRaises(ValueError):
            self._call(project=created["id"], **{"from": "agy", "to": "codex"})
        with self.assertRaises(ValueError):
            projects.create_project(self.root, "空", [])
        registry.register(self.root, registry.record("planner", "Pl", name="Planner"))
        registry.set_enabled(self.root, "planner", False)
        with self.assertRaises(ValueError):
            projects.create_project(self.root, "停用", ["planner"])
        added = projects.add_collaborators(self.root, "default", ["cursor-cli"])
        self.assertIn("cursor-cli", added["collaborators"])

    def test_review_cannot_cross_projects(self) -> None:
        alpha = projects.create_project(self.root, "alpha", ["cursor-cli", "codex", "agy"])
        call = self._call(project=alpha["id"])
        # 显式传冲突的项目 id 仍然必须拒绝
        with self.assertRaises(ValueError):
            schema.post_message(self.root, {
                "v": 1,
                "kind": "review",
                "from": "codex",
                "to": "cursor-cli",
                "project": "default",
                "subject": "跨项目冲突",
                "review": {"target_id": call["id"], "verdict": "accept", "comment": "不行"},
            })
        # 省略 --project 时，review 和 reply 自动继承 target 所属项目
        review = schema.post_message(self.root, {
            "v": 1,
            "kind": "review",
            "from": "codex",
            "to": "cursor-cli",
            "subject": "自动继承项目",
            "review": {"target_id": call["id"], "verdict": "revise", "comment": "补测试"},
        })
        self.assertEqual(review["project"], alpha["id"])
        reply = schema.post_message(self.root, {
            "v": 1,
            "kind": "reply",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "回应自动继承项目",
            "reply": {"target_id": review["id"], "stance": "accept", "comment": "已补"},
        })
        self.assertEqual(reply["project"], alpha["id"])
        with self.assertRaises(ValueError):
            schema.post_message(self.root, {
                "v": 1,
                "kind": "call",
                "from": "cursor-cli",
                "to": "codex",
                "project": alpha["id"],
                "subject": "关联跨项目",
                "relates_to": self._call()["id"],
                "call": {
                    "cli": "codex",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            })

    def test_project_default_cwd_and_explicit_override(self) -> None:
        proj_dir = self.root / "repo-a"
        other_dir = self.root / "repo-b"
        proj_dir.mkdir()
        other_dir.mkdir()
        created = projects.create_project(self.root, "仓库项目", ["cursor-cli", "codex"], cwd=str(proj_dir))
        self.assertEqual(created["cwd"], str(proj_dir.resolve()))

        inherited = schema.post_message(self.root, {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "project": created["id"],
            "subject": "继承项目 cwd",
            "call": {
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
            },
        })
        self.assertEqual(inherited["call"]["cwd"], str(proj_dir.resolve()))

        overridden = schema.post_message(self.root, {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "project": created["id"],
            "subject": "显式 cwd 优先",
            "call": {
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(other_dir),
            },
        })
        self.assertEqual(overridden["call"]["cwd"], str(other_dir.resolve()))

        updated = projects.set_cwd(self.root, created["id"], str(other_dir))
        self.assertEqual(updated["cwd"], str(other_dir.resolve()))
        self.assertEqual(cli.main(["project", "cwd", created["id"], "--clear"]), 0)
        self.assertIsNone(projects.get_project(self.root, created["id"])["cwd"])

    def test_managed_artifacts_inline_body_prompt_and_explicit_precedence(self) -> None:
        alpha = projects.create_project(self.root, "托管附件项目", ["cursor-cli", "codex"], cwd=str(self.root))
        # collab check (assemble_message) 不应提前建目录或写文件
        preview = schema.assemble_message({
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "仅校验不写盘",
            "call": {"cli": "codex", "prompt": "只读检查，不应写盘"},
            "project": alpha["id"],
        }, self.root, new=True)
        self.assertIn(f"projects/{alpha['id']}/artifacts/", preview["call"]["input_path"])
        self.assertFalse((self.root / "projects" / alpha["id"] / "artifacts").exists())

        # 省略 input/output 时从 body 落盘并执行到托管 output.txt
        self.assertEqual(cli.main([
            "post", "call",
            "--project", alpha["id"],
            "--from", "cursor-cli",
            "--to", "codex",
            "--subject", "内联正文邮件",
            "--cli", "codex",
            "--body", "请执行托管任务正文",
        ]), 0)
        calls = schema.list_messages(self.root, project=alpha["id"], kind="call")
        posted = next(item for item in calls if item["subject"] == "内联正文邮件")
        in_path = Path(posted["call"]["input_path"])
        out_path = Path(posted["call"]["output_path"])
        self.assertEqual(in_path.name, "input.md")
        self.assertEqual(out_path.name, "output.txt")
        self.assertIn(f"projects/{alpha['id']}/artifacts/{posted['id']}", str(in_path))
        self.assertEqual(in_path.read_text(encoding="utf-8").strip(), "请执行托管任务正文")

        ran = runners.run_saved(
            self.root,
            posted["id"],
            runner=lambda *_a, **_kw: unittest.mock.Mock(returncode=0, stdout="MANAGED_OK\n", stderr=""),
        )
        self.assertEqual(ran["status"], "done")
        self.assertEqual(out_path.read_text(encoding="utf-8"), "MANAGED_OK\n")

        # --prompt + 显式 --output：只托管 input.md，保留显式 output
        explicit_out = self.root / "explicit-out.txt"
        self.assertEqual(cli.main([
            "post", "call",
            "--project", alpha["id"],
            "--from", "cursor-cli",
            "--to", "codex",
            "--subject", "prompt加显式产出",
            "--cli", "codex",
            "--prompt", "使用 prompt 写入托管输入",
            "--output", str(explicit_out),
        ]), 0)
        msg_prompt = next(
            item for item in schema.list_messages(self.root, project=alpha["id"], kind="call")
            if item["subject"] == "prompt加显式产出"
        )
        self.assertEqual(Path(msg_prompt["call"]["input_path"]).read_text(encoding="utf-8").strip(), "使用 prompt 写入托管输入")
        self.assertEqual(msg_prompt["call"]["output_path"], str(explicit_out.resolve()))

        # 显式 --input + 省略 --output：保留显式 input，只托管 output.txt
        self.assertEqual(cli.main([
            "post", "call",
            "--project", alpha["id"],
            "--from", "cursor-cli",
            "--to", "codex",
            "--subject", "显式输入加托管产出",
            "--cli", "codex",
            "--input", str(self.task),
        ]), 0)
        msg_explicit_in = next(
            item for item in schema.list_messages(self.root, project=alpha["id"], kind="call")
            if item["subject"] == "显式输入加托管产出"
        )
        self.assertEqual(msg_explicit_in["call"]["input_path"], str(self.task.resolve()))
        self.assertEqual(Path(msg_explicit_in["call"]["output_path"]).name, "output.txt")
        self.assertTrue(Path(msg_explicit_in["call"]["output_path"]).parent.is_dir())

        # 同时给 --input 和 --prompt 拒绝；缺 --input 又无正文拒绝
        with self.assertRaises(ValueError):
            schema.post_message(self.root, {
                "v": 1, "kind": "call", "from": "cursor-cli", "to": "codex",
                "subject": "冲突", "project": alpha["id"],
                "call": {"cli": "codex", "input_path": str(self.task), "prompt": "冲突"},
            })
        with self.assertRaises(ValueError):
            schema.post_message(self.root, {
                "v": 1, "kind": "call", "from": "cursor-cli", "to": "codex",
                "subject": "全空", "project": alpha["id"],
                "call": {"cli": "codex"},
            })

    def test_legacy_messages_without_project_still_compatible(self) -> None:
        legacy = self._call(subject="历史默认邮件")
        path, raw = schema.find_message(self.root, legacy["id"])
        raw.pop("project", None)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        rev = schema.post_message(self.root, {
            "v": 1,
            "kind": "review",
            "from": "codex",
            "to": "cursor-cli",
            "subject": "评价历史邮件",
            "review": {"target_id": legacy["id"], "verdict": "accept", "comment": "历史兼容"},
        })
        self.assertEqual(rev["project"], "default")
        ctx = mail.build_context(self.root, "default", "codex", load_ids=[legacy["id"], rev["id"]])
        self.assertEqual({item["id"] for item in ctx["loaded"]}, {legacy["id"], rev["id"]})

    def test_context_thread_folding_and_combined_filters_before_truncate(self) -> None:
        alpha = projects.create_project(self.root, "线程过滤项目", ["cursor-cli", "codex", "agy"], cwd=str(self.root))
        root_call = schema.post_message(self.root, {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "project": alpha["id"],
            "subject": "目标线程：审计缓存锁",
            "body": "重点检查 flock 与幂等",
            "call": {"cli": "codex", "input_path": str(self.task), "output_path": str(self.output)},
        })
        ran = runners.run_saved(
            self.root,
            root_call["id"],
            runner=lambda *_a, **_kw: unittest.mock.Mock(returncode=0, stdout="DONE_LOCK\n", stderr=""),
        )
        self.assertEqual(ran["status"], "done")
        reports = schema.list_messages(self.root, project=alpha["id"], kind="report")
        target_report = reports[0]
        rev = schema.post_message(self.root, {
            "v": 1,
            "kind": "review",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "复核缓存锁单测",
            "review": {"target_id": root_call["id"], "verdict": "revise", "comment": "补充并发用例 keyword-needle"},
        })
        rep = schema.post_message(self.root, {
            "v": 1,
            "kind": "reply",
            "from": "codex",
            "to": "cursor-cli",
            "subject": "已补充并发用例",
            "reply": {"target_id": rev["id"], "stance": "accept", "comment": "完成"},
        })

        # 插入多条噪音留言，确保如果不先过滤会被 limit=4 挤掉
        for idx in range(6):
            schema.post_message(self.root, {
                "v": 1,
                "kind": "call",
                "from": "agy",
                "to": "cursor-cli",
                "project": alpha["id"],
                "subject": f"无关噪音任务 {idx}",
                "body": "普通日常消息",
                "call": {"cli": "codex", "prompt": f"noise {idx}"},
            })

        # 用最末端的 reply id 作为 --thread，依然先过滤出整条 4 封线程，不被 limit 截断
        by_thread = mail.build_context(self.root, alpha["id"], "codex", thread_id=rep["id"], limit=4)
        self.assertEqual(by_thread["matched"], 4)
        self.assertEqual(len(by_thread["timeline"]), 4)
        self.assertEqual(len(by_thread["threads"]), 1)
        folded = by_thread["threads"][0]
        self.assertEqual(folded["thread_id"], root_call["id"])
        self.assertEqual(folded["count"], 4)
        self.assertEqual(set(folded["message_ids"]), {root_call["id"], target_report["id"], rev["id"], rep["id"]})

        # 组合过滤：thread + kind + search + since，并通过 CLI --json 验证
        today_str = datetime.now().astimezone().date().isoformat()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main([
                "context",
                "--project", alpha["id"],
                "--agent", "codex",
                "--thread", rep["id"],
                "--kind", "review",
                "--since", today_str,
                "--search", "keyword-needle",
                "--limit", "2",
                "--json",
            ])
        self.assertEqual(rc, 0)
        cli_payload = json.loads(buf.getvalue())
        self.assertEqual(cli_payload["matched"], 1)
        self.assertEqual([row["id"] for row in cli_payload["timeline"]], [rev["id"]])

        # 未来日期 since 应过滤为空
        future_date = (datetime.now().astimezone().date() + timedelta(days=2)).isoformat()
        empty_ctx = mail.build_context(self.root, alpha["id"], "codex", since=future_date)
        self.assertEqual(empty_ctx["matched"], 0)
        self.assertEqual(empty_ctx["timeline"], [])

        # --search 可以命中内联 --prompt 写入托管 input.md 的正文关键词
        self.assertEqual(cli.main([
            "post", "call",
            "--project", alpha["id"],
            "--from", "cursor-cli",
            "--to", "codex",
            "--subject", "无body内联任务",
            "--cli", "codex",
            "--prompt", "托管正文关键词 managed-prompt-needle",
        ]), 0)
        by_prompt = mail.build_context(self.root, alpha["id"], "codex", search="managed-prompt-needle")
        self.assertEqual(by_prompt["matched"], 1)
        self.assertEqual(by_prompt["timeline"][0]["subject"], "无body内联任务")

        # 冷却期内 post review / post reply 支持 --force
        availability.record_cooldown(self.root, "codex", available_at=datetime.now().astimezone() + timedelta(minutes=20))
        self.assertEqual(cli.main([
            "post", "review",
            "--from", "cursor-cli",
            "--to", "codex",
            "--subject", "冷却期强制评价",
            "--target", root_call["id"],
            "--verdict", "accept",
            "--comment", "强行送达",
            "--force",
        ]), 0)
        rev_forced = next(
            item for item in schema.list_messages(self.root, project=alpha["id"], kind="review")
            if item["subject"] == "冷却期强制评价"
        )
        availability.record_cooldown(self.root, "cursor-cli", available_at=datetime.now().astimezone() + timedelta(minutes=20))
        self.assertEqual(cli.main([
            "post", "reply",
            "--from", "codex",
            "--to", "cursor-cli",
            "--subject", "冷却期强制回应",
            "--target", rev_forced["id"],
            "--stance", "accept",
            "--comment", "强行回信",
            "--force",
        ]), 0)

    def test_context_is_compressed_until_a_letter_is_loaded(self) -> None:
        other = self._call(**{"from": "agy", "to": "gemini", "subject": "旁人的信"})
        mine = self._call()
        self.output.write_text("产出摘要\n", encoding="utf-8")
        outside = Path("/tmp") / f"collab-outside-{mine['id']}.txt"
        outside.write_text("不该被读进来", encoding="utf-8")
        self.addCleanup(outside.unlink, missing_ok=True)
        # 把产出路径改到协作目录外，确认摘录会拒绝。
        path, raw = schema.find_message(self.root, mine["id"])
        raw["call"]["output_path"] = str(outside)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        brief = mail.build_context(self.root, "default", "codex", limit=10)
        self.assertNotIn("乙" * 200, brief["digest"])
        self.assertTrue(any(row["lane"] == "received" for row in brief["timeline"]))
        self.assertEqual(brief["loaded"], [])
        loaded = mail.build_context(self.root, "default", "codex", load_ids=[mine["id"], other["id"], "missing-id-99"])
        self.assertEqual(loaded["missing"], ["missing-id-99"])
        full = next(item for item in loaded["loaded"] if item["id"] == mine["id"])
        self.assertIn("乙", full["body"])
        notes = [item.get("note") for item in full["work"]]
        self.assertTrue(any(note and "协作目录外" in note for note in notes))
        with self.assertRaises(ValueError):
            mail.build_context(self.root, projects.create_project(self.root, "两人", ["cursor-cli", "agy"])["id"], "codex")

    def test_overlay_groups_one_viewer_without_hiding_the_rest(self) -> None:
        self._call(**{"from": "agy", "to": "gemini", "subject": "其他人"})
        self._call()
        payload = overlay_data.build_messages_payload(self.root, project="default", viewer="codex")
        lanes = [item["lane"] for item in payload["messages"]]
        self.assertEqual(lanes, sorted(lanes, key=lambda name: {"received": 0, "sent": 1, "other": 2}[name]))
        self.assertIn("other", lanes)
        self.assertIn("received", lanes)

    def test_cli_project_and_context(self) -> None:
        code = cli.main(["project", "create", "--name", "命令行项目", "--agent", "cursor-cli", "--agent", "codex"])
        self.assertEqual(code, 0)
        self.assertEqual(cli.main(["context", "--project", "default", "--agent", "codex"]), 0)

    def test_cli_visibility_and_overlay_metadata(self) -> None:
        for visibility in schema.VISIBILITIES:
            with self.subTest(visibility=visibility), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([
                    "post", "call", "--from", "cursor-cli", "--to", "codex", "--cli", "codex",
                    "--subject", f"工单 {visibility}", "--body", "示例说明", "--force",
                    "--visibility", visibility,
                ]), 0)
        calls = {m["visibility"]: m for m in schema.list_messages(self.root, kind="call")}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                "post", "review", "--from", "codex", "--to", "cursor-cli", "--subject", "示例评价",
                "--target", calls["project"]["id"], "--verdict", "accept", "--comment", "评价正文",
                "--force", "--visibility", "participants",
            ]), 0)
            review = schema.list_messages(self.root, kind="review")[0]
            self.assertEqual(cli.main([
                "post", "reply", "--from", "cursor-cli", "--to", "codex", "--subject", "示例回应",
                "--target", review["id"], "--stance", "accept", "--comment", "回应正文",
                "--force", "--visibility", "participants",
            ]), 0)
        private = calls["participants"]
        context = mail.build_context(self.root, "default", "agy", load_ids=[private["id"]])
        self.assertEqual(context["loaded"][0]["body"], "示例说明")
        with self.assertRaisesRegex(PermissionError, "无权加载仅双方可见"):
            mail.build_context(self.root, "default", "agy", load_ids=[private["id"]], enforce_visibility=True)

        path, legacy = schema.find_message(self.root, private["id"])
        del legacy["visibility"]
        legacy["relates_to"] = calls["project"]["id"]
        private_output = Path(legacy["call"]["output_path"]).with_name("private-output-example.txt")
        legacy["call"]["output_path"] = str(private_output)
        schema.write_message(path, legacy)
        thread_context = mail.build_context(self.root, "default", "agy", thread_id=calls["project"]["id"])
        thread, = thread_context["threads"]
        self.assertFalse(thread["redacted"])
        self.assertEqual(thread["subject"], calls["project"]["subject"])
        self.assertIn("output.txt", thread["work_files"])
        self.assertNotIn(private_output.name, thread["work_files"])

        payload = overlay_data.build_messages_payload(self.root, project="default", viewer="agy")
        for row in payload["messages"]:
            is_private = row["id"] != calls["project"]["id"]
            with self.subTest(kind=row["kind"], ident=row["id"]):
                self.assertEqual(row["visibility"], "participants" if is_private else "project")
                self.assertIs(row["is_private"], is_private)
                self.assertEqual(row["visibility_label"], "仅双方" if is_private else "项目")

    def test_context_call_status_labels_and_counts_without_threads(self) -> None:
        cases = (
            ("open", "auto", False, False, "pending", "none"),
            ("open", "manual", False, False, "pending·manual", "none"),
            ("starting", "auto", True, False, "starting", "running_async"),
            ("running", "auto", True, False, "running", "running_async"),
            ("cancelling", "auto", True, False, "cancelling", "running_async"),
            ("done", "auto", True, False, "done·待查收", "awaiting_pickup"),
            ("done", "auto", True, True, "done·已查收", "picked_up"),
            ("error", "auto", False, False, "error", "none"),
            ("cancelled", "auto", False, False, "cancelled", "none"),
        )
        for i, (status, mode, managed, acked, label, delivery_state) in enumerate(cases):
            with self.subTest(label=label):
                call = self._call(**{
                    "from": "agy" if status == "running" else "cursor-cli",
                    "subject": f"示例状态 {i}",
                    "visibility": "participants" if managed else "project",
                    "call": {"cli": "codex", "prompt": "示例任务", "dispatch_mode": mode},
                })
                path = schema.message_path(self.root, call)
                call["status"] = status
                if managed:
                    call["runs"] = [{
                        "run_id": f"run_{i:08d}", "managed": True, "status": status,
                        "acked_at": call["created_at"] if acked else None,
                    }]
                schema.write_message(path, call)
                context = mail.build_context(self.root, "default", "agy", thread_id=call["id"])
                row, = context["timeline"]
                self.assertEqual(row["status"], "pending" if status == "open" else status)
                self.assertEqual(row["status_label"], label)
                self.assertEqual(row["delivery_state"], delivery_state)
                self.assertEqual(context["threads"][0]["latest_status"], label)
                self.assertIn(f"call [{label}] {row['subject']}", context["digest"])
                if managed and status != "running":
                    self.assertTrue(row["redacted"])
                    self.assertIn(f"call [{label}] {mail.REDACTED_SUBJECT} ({call['id']})", context["digest"])

        filtered = mail.build_context(self.root, "default", "agy", search="no-such-message")
        self.assertEqual(filtered["timeline"], [])
        self.assertEqual(filtered["project_active_runs_count"], 3)
        self.assertEqual(filtered["my_active_runs_count"], 1)
        self.assertIn("当前项目运行中任务：3 条（你参与 1 条）。", filtered["digest"])

    def test_summary_hides_private_and_legacy_titles_and_run_summaries(self) -> None:
        for visibility in ("project", "participants", None):
            label = visibility or "legacy"
            call = self._call(subject=f"summary-title-{label}", visibility=visibility)
            if visibility is None:
                del call["visibility"]
                self.assertNotIn("visibility", schema.assemble_message(call, self.root, new=False))
            call["status"] = "done"
            call["runs"] = [{
                "run_id": f"run_{label}", "managed": True, "status": "done",
                "summary": f"summary-result-{label}", "acked_at": call["created_at"] if visibility is None else None,
            }]
            schema.write_message(schema.message_path(self.root, call), call)

        private_manual = self._call(
            subject="summary-title-private-manual", visibility="participants",
            call={"cli": "codex", "prompt": "示例", "dispatch_mode": "manual"},
        )
        running = self._call(subject="summary-title-private-running", visibility="participants")
        running["status"] = "running"
        running["runs"] = [{"run_id": "run_00000001", "managed": True, "status": "running"}]
        schema.write_message(schema.message_path(self.root, running), running)

        # 模拟升级前留下的干净缓存。
        folder = self.root / "projects" / "default"
        summary_path = folder / projects.SUMMARY_FILENAME
        summary_path.write_text("summary-title-legacy\n", encoding="utf-8")
        (folder / projects.SUMMARY_DIRTY_FILENAME).unlink(missing_ok=True)
        result = projects.read_project_summary(self.root, "default")
        self.assertTrue(result["rebuilt"])
        text = result["text"]
        self.assertEqual(summary_path.read_text(encoding="utf-8"), text)
        for label in ("[私密 · 手动·待推进]", "[私密 · 后台异步运行中 · running]",
                      "[私密 · 待 cursor-cli 查收 · done]", "[私密 · 已查收 · done]", "[私密 · 待审阅]"):
            self.assertIn(label, text)
        self.assertIn(f"`{private_manual['id']}` [私密] {mail.REDACTED_SUBJECT}", text)
        for key in ("summary-title", "summary-result"):
            self.assertIn(f"{key}-project", text)
            self.assertNotIn(f"{key}-participants", text)
            self.assertNotIn(f"{key}-legacy", text)
        self.assertNotIn("summary-title-private", text)
        self.assertFalse(projects.read_project_summary(self.root, "default")["rebuilt"])

    def test_project_summary_rules_crash_recovery_symlink_and_lock_ordering(self) -> None:
        registry.read(self.root)
        # 1) post_message 写入后应在业务锁外生成 .summary.dirty 脏标记
        c_done = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "agy", "to": "codex",
            "subject": "待查收交付 sk-proj-secretshouldredact999",
            "call": {"cli": "codex", "prompt": "hi", "overwrite": True},
        })
        dirty_path = self.root / "projects" / "default" / projects.SUMMARY_DIRTY_FILENAME
        self.assertTrue(dirty_path.is_file())

        # 受管执行完成 -> awaiting_pickup
        pre = runners.preclaim_run(self.root, c_done["id"], managed=True)
        runners.run_saved(
            self.root,
            c_done["id"],
            claim_run_id=pre["run_id"],
            managed=True,
            no_feedback=True,
            runner=lambda *_a, **_kw: unittest.mock.Mock(returncode=0, stdout="SUMMARY_RESULT token=secret_xyz\n", stderr=""),
        )

        # 手动待推进工单
        c_manual = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "agy", "to": "codex",
            "subject": "手工门禁工单",
            "call": {"cli": "codex", "prompt": "manual step", "dispatch_mode": "manual"},
        })

        # 2) 单向锁序断言：rebuild_project_summary 绝不反向申请 registry.transaction
        with unittest.mock.patch.object(
            registry, "transaction", side_effect=AssertionError("rebuild must not acquire registry lock"),
        ):
            first = projects.read_project_summary(self.root, "default")
        self.assertTrue(first["rebuilt"])
        self.assertFalse(dirty_path.exists())
        self.assertLessEqual(first["bytes"], projects.SUMMARY_MAX_BYTES)
        self.assertIn("## Action Required", first["text"])
        self.assertIn("## Recent Deliveries", first["text"])
        self.assertIn("## Active Threads", first["text"])
        self.assertIn(c_done["id"], first["text"])
        self.assertIn(c_manual["id"], first["text"])
        self.assertIn("手动·待推进", first["text"])
        self.assertNotIn("sk-proj-secretshouldredact999", first["text"])

        # 无脏标记时再次读取直接命中磁盘缓存（rebuilt=False）
        cached = projects.read_project_summary(self.root, "default")
        self.assertFalse(cached["rebuilt"])

        # 3) 崩溃兜底：提交新留言写入 .summary.dirty 后未刷新，下次读取自动重建
        c_new = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "agy", "to": "codex",
            "subject": "崩后恢复新增工单",
            "call": {"cli": "codex", "prompt": "recover"},
        })
        self.assertTrue(dirty_path.is_file())
        recovered = projects.read_project_summary(self.root, "default")
        self.assertTrue(recovered["rebuilt"])
        self.assertFalse(dirty_path.exists())
        self.assertIn(c_new["id"], recovered["text"])

        # 4) 大文本尺寸封顶 <= 16 KiB 与 CLI `project summary`
        for idx in range(40):
            schema.post_message(self.root, {
                "v": 1, "kind": "call", "from": "agy", "to": "codex",
                "subject": f"批量压测主题-{idx}-" + ("超长内容" * 18),
                "call": {"cli": "codex", "prompt": "bulk"},
            })
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["project", "summary", "default", "--refresh", "--json"])
        self.assertEqual(rc, 0)
        cli_res = json.loads(buf.getvalue())
        self.assertTrue(cli_res["rebuilt"])
        self.assertLessEqual(cli_res["bytes"], projects.SUMMARY_MAX_BYTES)
        self.assertLessEqual(len(Path(cli_res["path"]).read_bytes()), projects.SUMMARY_MAX_BYTES)

        # 5) 并发压测：registry.read / post_message 与 read_project_summary(refresh=True) 并发零死锁
        errors: list[Exception] = []

        def writer_loop() -> None:
            try:
                for n in range(6):
                    schema.post_message(self.root, {
                        "v": 1, "kind": "call", "from": "agy", "to": "codex",
                        "subject": f"并发写-{n}", "call": {"cli": "codex", "prompt": "w"},
                    })
            except Exception as exc:
                errors.append(exc)

        def reader_loop() -> None:
            try:
                for _ in range(8):
                    res = projects.read_project_summary(self.root, "default", refresh=True)
                    self.assertLessEqual(res["bytes"], projects.SUMMARY_MAX_BYTES)
            except Exception as exc:
                errors.append(exc)

        t_w = threading.Thread(target=writer_loop)
        t_r = threading.Thread(target=reader_loop)
        t_w.start()
        t_r.start()
        t_w.join(timeout=8.0)
        t_r.join(timeout=8.0)
        self.assertFalse(t_w.is_alive())
        self.assertFalse(t_r.is_alive())
        self.assertEqual(errors, [])

        # 6) 符号链接防御：summary.md 若被替换为 symlink，读取和刷新均拒绝
        summary_file = self.root / "projects" / "default" / projects.SUMMARY_FILENAME
        summary_file.unlink()
        summary_file.symlink_to(self.task)
        with self.assertRaises((PermissionError, ValueError, OSError, runners.RunConflict)):
            projects.read_project_summary(self.root, "default")
        with self.assertRaises((PermissionError, ValueError, OSError, runners.RunConflict)):
            projects.read_project_summary(self.root, "default", refresh=True)


class CodexProbeCase(unittest.TestCase):
    def test_rpc_window_duration(self):
        for primary, secondary, expected in [
            ({"windowDurationMins": 10080, "usedPercent": 8}, None, (None, 92)),
            ({"windowDurationMins": 300, "usedPercent": 6},
             {"windowDurationMins": 10080, "usedPercent": 9}, (94, 91)),
            ({"usedPercent": 6}, {"usedPercent": 9}, (94, 91)),
        ]:
            reading = codex_probe._from_rpc(
                {"rateLimits": {"primary": primary, "secondary": secondary}},
                self.now.isoformat(),
            )
            self.assertEqual((reading["quota_5h_remaining_pct"],
                              reading["quota_week_remaining_pct"]), expected)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.root = Path(self._tmp.name)
        self.now = datetime.now().astimezone().replace(microsecond=0)
        self._old_env = {
            key: os.environ.get(key)
            for key in ("COLLAB_CODEX_PROBE", "COLLAB_AGY_LIVE_QUOTA_DISABLE", "COLLAB_CODEX_SESSIONS_DIR")
        }
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")
        codex_probe.reset_runtime_state()

    def tearDown(self) -> None:
        codex_probe.reset_runtime_state()
        for key, old_val in self._old_env.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        self._tmp.cleanup()

    def _iso(self, delta: timedelta) -> str:
        return (self.now + delta).isoformat(timespec="seconds")

    def _live(
        self,
        remaining: float | None,
        reset_delta: timedelta,
        stamp: str,
        *,
        week_remaining: float | None = None,
        week_reset_delta: timedelta | None = None,
        source: str = "session",
        probe_started_at: str | None = None,
        plan_type: str = "plus",
    ) -> dict:
        wk_rem = remaining if week_remaining is None else week_remaining
        wk_delta = reset_delta if week_reset_delta is None else week_reset_delta
        data = {
            "available": True,
            "quota_5h_remaining_pct": remaining,
            "quota_week_remaining_pct": wk_rem,
            "reset_5h_at": self._iso(reset_delta) if remaining is not None else None,
            "reset_week_at": self._iso(wk_delta) if wk_rem is not None else None,
            "updated_at": stamp,
            "plan_type": plan_type,
            "source": source,
        }
        if probe_started_at is not None:
            data["probe_started_at"] = probe_started_at
        return data

    def test_expired_window_probes_once_and_does_not_keep_zero(self) -> None:
        calls = {"n": 0}

        def runner():
            calls["n"] += 1
            return self._live(100.0, timedelta(hours=5), self._iso(timedelta(seconds=1)), source="probe")

        stale = self._live(0.0, timedelta(hours=-1), self._iso(timedelta(hours=-6)))
        chosen, should = codex_probe.select_reading(stale, None, self.now)
        self.assertTrue(should)
        self.assertIsNone(chosen["quota_5h_remaining_pct"])
        with unittest.mock.patch("collab.codex_probe.availability.load_codex_live_quota", return_value=stale):
            first = codex_probe.refresh_if_due(self.root, now=self.now, runner=runner)
            second = codex_probe.refresh_if_due(self.root, now=self.now, runner=runner)
        self.assertEqual(first["quota_5h_remaining_pct"], 100.0)
        self.assertEqual(second["quota_5h_remaining_pct"], 100.0)
        self.assertEqual(calls["n"], 1)

    def test_failed_probe_backs_off_and_hides_stale_zero(self) -> None:
        calls = {"n": 0}

        def runner():
            calls["n"] += 1
            return None

        stale = self._live(0.0, timedelta(minutes=-5), self._iso(timedelta(hours=-6)))
        with unittest.mock.patch("collab.codex_probe.availability.load_codex_live_quota", return_value=stale):
            first = codex_probe.refresh_if_due(self.root, now=self.now, runner=runner)
            second = codex_probe.refresh_if_due(self.root, now=self.now + timedelta(seconds=10), runner=runner)
        self.assertIsNone(first["quota_5h_remaining_pct"])
        self.assertEqual(calls["n"], 1)
        self.assertIsNone(second["quota_5h_remaining_pct"])

    def test_overlay_payload_uses_probe_when_enabled(self) -> None:
        fresh_reading = self._live(80.0, timedelta(hours=4), self._iso(timedelta(seconds=2)), source="probe")

        def runner():
            return fresh_reading

        with unittest.mock.patch("collab.codex_probe.availability.load_codex_live_quota", return_value={"available": False}):
            reading = codex_probe.refresh_if_due(self.root, now=self.now, runner=runner)
        self.assertEqual(reading["quota_5h_remaining_pct"], 80.0)
        with unittest.mock.patch("collab.overlay.data._load_codex_live_quota", return_value=reading), \
                unittest.mock.patch("collab.overlay.data._load_agy_live_quota", return_value={"available": False}):
            payload = overlay_data.build_quota_payload(
                self.root,
                probe_codex=False,
                daily_cache_path=self.root / "missing.json",
                now=self.now,
            )
        codex = next(item for item in payload["channels"] if item["id"] == "codex")
        self.assertEqual(codex["quota_5h_remaining_pct"], 80.0)

    def test_cross_day_expired_reading_is_blanked(self) -> None:
        old_reading = self._live(80.0, timedelta(hours=4), self._iso(timedelta(seconds=2)), source="probe")
        codex_probe._mark_attempt(self.root, self.now, old_reading)
        two_days_later = self.now + timedelta(days=2)
        with unittest.mock.patch("collab.overlay.data._load_codex_live_quota", return_value={"available": False}), \
                unittest.mock.patch("collab.overlay.data._load_agy_live_quota", return_value={"available": False}):
            payload = overlay_data.build_quota_payload(
                self.root,
                probe_codex=False,
                daily_cache_path=self.root / "missing.json",
                now=two_days_later,
            )
        codex = next(item for item in payload["channels"] if item["id"] == "codex")
        self.assertIsNone(codex["quota_5h_remaining_pct"])
        self.assertIsNone(codex["quota_week_remaining_pct"])

    def test_half_blanked_5h_expired_week_positive_not_fresh_and_preserves_cooldown(self) -> None:
        # 5 小时窗口已过期、周窗口仍在未来 3 天且为 90%：既不能判为完整新鲜，也不能误清冷却。
        stale_5h = self._live(
            0.0,
            timedelta(minutes=-10),
            self._iso(timedelta(hours=-2)),
            week_remaining=90.0,
            week_reset_delta=timedelta(days=3),
            source="session",
        )
        chosen, should = codex_probe.select_reading(stale_5h, None, self.now)
        self.assertTrue(should)
        self.assertFalse(codex_probe.fresh(chosen, self.now))
        self.assertIsNone(chosen["quota_5h_remaining_pct"])
        self.assertEqual(chosen["quota_week_remaining_pct"], 90.0)

        avail_dt = self.now + timedelta(minutes=45)
        availability.record_cooldown(self.root, "codex", available_at=avail_dt, now_dt=self.now, live_quota=stale_5h)

        # 半空读数不会解除冷却
        half_probe = codex_probe.blank_expired(
            self._live(
                0.0,
                timedelta(minutes=-10),
                self._iso(timedelta(seconds=5)),
                week_remaining=90.0,
                week_reset_delta=timedelta(days=3),
                source="probe",
                probe_started_at=self._iso(timedelta(seconds=5)),
            ),
            self.now,
        )
        st_half = availability.check_agent(
            self.root,
            "codex",
            now_dt=self.now + timedelta(seconds=10),
            live_quotas={"codex": half_probe},
        )
        self.assertFalse(st_half["available"])

        # 早于冷却记录时间的旧探测快照同样不能提前解冷
        old_probe = self._live(
            100.0,
            timedelta(hours=5),
            self._iso(timedelta(seconds=-30)),
            week_remaining=90.0,
            week_reset_delta=timedelta(days=3),
            source="probe",
            probe_started_at=self._iso(timedelta(seconds=-30)),
        )
        st_old = availability.check_agent(
            self.root,
            "codex",
            now_dt=self.now + timedelta(seconds=10),
            live_quotas={"codex": old_probe},
        )
        self.assertFalse(st_old["available"])

        # source=probe 若缺 reset_5h_at 或缺 plan_type（与快照不一致）同样不能提前解冷
        missing_reset_probe = self._live(
            100.0,
            timedelta(hours=5),
            self._iso(timedelta(seconds=12)),
            week_remaining=90.0,
            week_reset_delta=timedelta(days=3),
            source="probe",
            probe_started_at=self._iso(timedelta(seconds=12)),
        )
        missing_reset_probe["reset_5h_at"] = None
        self.assertFalse(
            availability.check_agent(
                self.root,
                "codex",
                now_dt=self.now + timedelta(seconds=13),
                live_quotas={"codex": missing_reset_probe},
            )["available"]
        )
        missing_plan_probe = self._live(
            100.0,
            timedelta(hours=5),
            self._iso(timedelta(seconds=14)),
            week_remaining=90.0,
            week_reset_delta=timedelta(days=3),
            source="probe",
            probe_started_at=self._iso(timedelta(seconds=14)),
            plan_type="",
        )
        self.assertFalse(
            availability.check_agent(
                self.root,
                "codex",
                now_dt=self.now + timedelta(seconds=14),
                live_quotas={"codex": missing_plan_probe},
            )["available"]
        )

        # 冷却后新探测双窗均正且未过期 -> 正常解冷恢复
        new_probe = self._live(
            100.0,
            timedelta(hours=5),
            self._iso(timedelta(seconds=15)),
            week_remaining=90.0,
            week_reset_delta=timedelta(days=3),
            source="probe",
            probe_started_at=self._iso(timedelta(seconds=15)),
        )
        st_recovered = availability.check_agent(
            self.root,
            "codex",
            now_dt=self.now + timedelta(seconds=20),
            live_quotas={"codex": new_probe},
        )
        self.assertTrue(st_recovered["available"])

    def test_nonblocking_slow_probe_returns_immediately_and_populates_cache(self) -> None:
        gate = threading.Event()
        calls = {"n": 0}

        def slow_runner():
            calls["n"] += 1
            gate.wait(timeout=3.0)
            return self._live(100.0, timedelta(hours=5), self._iso(timedelta(seconds=1)), source="probe")

        stale = self._live(0.0, timedelta(minutes=-5), self._iso(timedelta(hours=-6)))
        t0 = time.monotonic()
        with unittest.mock.patch("collab.codex_probe.availability.load_codex_live_quota", return_value=stale):
            imm = codex_probe.refresh_if_due(self.root, now=self.now, runner=slow_runner, blocking=False)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertTrue(imm.get("probing"))
            self.assertIsNone(imm.get("quota_5h_remaining_pct"))
            # 后台仍在进行时二次调用也不会重复起线程
            codex_probe.refresh_if_due(self.root, now=self.now, runner=slow_runner, blocking=False)
            gate.set()
            self.assertTrue(codex_probe.wait_background(self.root, timeout=3.0))
        cached = codex_probe.read_cache(self.root)
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached["quota_5h_remaining_pct"], 100.0)
        self.assertEqual(calls["n"], 1)

    def test_cross_process_flock_prevents_duplicate_probe(self) -> None:
        calls = {"n": 0}

        def runner():
            calls["n"] += 1
            return self._live(100.0, timedelta(hours=5), self._iso(timedelta(seconds=1)), source="probe")

        stale = self._live(0.0, timedelta(minutes=-5), self._iso(timedelta(hours=-6)))
        lock_path = self.root / codex_probe.LOCK_NAME
        with open(lock_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with unittest.mock.patch("collab.codex_probe.availability.load_codex_live_quota", return_value=stale):
                    res = codex_probe.refresh_if_due(self.root, now=self.now, runner=runner, blocking=True)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(calls["n"], 0)
        self.assertIsNone(res.get("quota_5h_remaining_pct"))

    def test_cli_availability_shares_probe_cache(self) -> None:
        # 会话文件还停留在过期 0%，但 .collab_codex_quota.json 已在冷却后刷新为 100%
        stale_session = self._live(0.0, timedelta(minutes=-5), self._iso(timedelta(hours=-6)))
        availability.record_cooldown(
            self.root,
            "codex",
            available_at=self.now + timedelta(minutes=30),
            now_dt=self.now,
            live_quota=stale_session,
        )
        fresh_probe = self._live(
            100.0,
            timedelta(hours=5),
            self._iso(timedelta(seconds=10)),
            source="probe",
            probe_started_at=self._iso(timedelta(seconds=10)),
        )
        codex_probe._mark_attempt(self.root, self.now + timedelta(seconds=10), fresh_probe)
        with unittest.mock.patch("collab.availability.load_codex_live_quota", return_value=stale_session):
            status = availability.check_agent(self.root, "codex", now_dt=self.now + timedelta(seconds=12))
        self.assertTrue(status["available"])

    def test_outside_workspace_output_report_hides_stdout(self) -> None:
        registry.read(self.root)
        task = self.root / "task.md"
        task.write_text("请输出摘要\n", encoding="utf-8")
        outside_dir = tempfile.TemporaryDirectory(dir=self.root.parent)
        self.addCleanup(outside_dir.cleanup)
        outside = Path(outside_dir.name) / "outside-out.txt"
        msg = schema.post_message(self.root, {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "工作区外产出",
            "call": {
                "cli": "codex",
                "input_path": str(task),
                "output_path": str(outside),
                "cwd": str(self.root),
                "overwrite": True,
            },
        })

        def fake_runner(*_args, **_kwargs):
            return unittest.mock.Mock(returncode=0, stdout="INTERNAL_SECRET_BODY_DO_NOT_LEAK\n", stderr="")

        res = runners.run_saved(self.root, msg["id"], runner=fake_runner)
        self.assertEqual(res["status"], "done")
        self.assertIn("INTERNAL_SECRET_BODY_DO_NOT_LEAK", outside.read_text(encoding="utf-8"))
        reports = schema.list_messages(self.root, to="cursor-cli", kind="report")
        self.assertEqual(len(reports), 1)
        summary = reports[0]["report"]["summary"]
        self.assertNotIn("INTERNAL_SECRET_BODY_DO_NOT_LEAK", summary)
        self.assertIn("协作目录外", summary)

    def test_overlay_ui_storage_and_polling_guards(self) -> None:
        ui_text = overlay_server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertNotIn("sessionStorage", ui_text)
        self.assertIn("localStorage", ui_text)
        self.assertIn("state.msgSeq", ui_text)
        self.assertIn("schedulePoll", ui_text)
        self.assertNotIn("setInterval(() => refreshAll", ui_text)


if __name__ == "__main__":
    unittest.main()
