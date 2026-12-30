"""项目记忆 CLI/MCP 入口与内联派单 refs 的接口测试（不覆盖 memory 模块本身）。"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from collab import cli, mcp_server, projects, schema


class MemoryInterfaceTests(unittest.TestCase):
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
        # transaction 会播种默认 Agent；这里只建专用项目供记忆权限与派单使用
        projects.ensure_default(self.root)
        self.project_id = projects.create_project(
            self.root,
            "记忆接口验收",
            ["cursor-cli", "codex", "agy"],
            cwd=str(self.root),
        )["id"]

    def tearDown(self) -> None:
        for key, val in self._old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp.cleanup()

    def _cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        import sys

        old_out, old_err = sys.stdout, sys.stderr
        try:
            sys.stdout, sys.stderr = stdout, stderr
            code = cli.main(argv)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        return code, stdout.getvalue(), stderr.getvalue()

    def _record_confirmed_decision(self, *, text: str = "接口层采用托管 input 快照") -> dict[str, Any]:
        from collab import memory

        source = memory.record(
            self.root,
            self.project_id,
            "cursor-cli",
            kind="source",
            text="原始需求：派单时固化已确认决定",
        )
        candidate = memory.record(
            self.root,
            self.project_id,
            "cursor-cli",
            kind="candidate",
            text=text,
            source=source["id"],
        )
        return memory.resolve(
            self.root,
            self.project_id,
            "cursor-cli",
            ref=candidate["id"],
            verdict="confirm",
        )

    def test_mcp_tool_count_includes_memory_writers(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        names = [tool["name"] for tool in srv.tool_definitions()]
        self.assertEqual(len(names), mcp_server.MCP_TOOL_COUNT)
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("collab_memory_record", names)
        self.assertIn("collab_memory_resolve", names)

    def test_cli_memory_query_record_resolve_and_dispatch_snapshot(self) -> None:
        code, out, err = self._cli(
            [
                "memory",
                "record",
                "--project",
                self.project_id,
                "--agent",
                "cursor-cli",
                "--kind",
                "source",
                "--text",
                "验收原文：两字检索与随单快照",
            ]
        )
        self.assertEqual(code, 0, msg=err)
        source = json.loads(out)
        self.assertEqual(source["kind"], "source")
        self.assertIn("id", source)

        code, out, err = self._cli(
            [
                "memory",
                "record",
                "--project",
                self.project_id,
                "--agent",
                "cursor-cli",
                "--kind",
                "candidate",
                "--text",
                "决定：CLI 与 MCP 共用 brief 快照",
                "--source",
                source["id"],
            ]
        )
        self.assertEqual(code, 0, msg=err)
        candidate = json.loads(out)

        code, out, err = self._cli(
            [
                "memory",
                "resolve",
                "--project",
                self.project_id,
                "--agent",
                "cursor-cli",
                "--ref",
                candidate["id"],
                "--verdict",
                "confirm",
            ]
        )
        self.assertEqual(code, 0, msg=err)
        decided = json.loads(out)
        self.assertEqual(decided.get("kind"), "decision")
        self.assertEqual(decided.get("status"), "active")

        code, out, err = self._cli(
            [
                "memory",
                "query",
                "--project",
                self.project_id,
                "--agent",
                "codex",
                "--search",
                "快照",
            ]
        )
        self.assertEqual(code, 0, msg=err)
        queried = json.loads(out)
        self.assertIn("items", queried)

        code, out, err = self._cli(
            [
                "post",
                "call",
                "--from",
                "cursor-cli",
                "--to",
                "codex",
                "--cli",
                "none",
                "--project",
                self.project_id,
                "--subject",
                "携带决定派单",
                "--prompt",
                "请按下列已确认决定执行。",
                "--memory-ref",
                decided["id"],
                "--force",
            ]
        )
        self.assertEqual(code, 0, msg=err)
        call_id = out.strip().splitlines()[0]
        _, message = schema.find_message(self.root, call_id)
        input_path = Path(message["call"]["input_path"])
        text = input_path.read_text(encoding="utf-8")
        self.assertIn("请按下列已确认决定执行。", text)
        self.assertIn(decided["id"], text)
        # 重跑同一工单仍读原任务文件（快照已固化）
        before = text
        again = input_path.read_text(encoding="utf-8")
        self.assertEqual(again, before)

    def test_external_input_rejects_memory_refs(self) -> None:
        decided = self._record_confirmed_decision()
        external = self.root / "external-task.md"
        external.write_text("外部任务文件\n", encoding="utf-8")
        code, _out, err = self._cli(
            [
                "post",
                "call",
                "--from",
                "cursor-cli",
                "--to",
                "codex",
                "--cli",
                "none",
                "--project",
                self.project_id,
                "--subject",
                "外部 input 冲突",
                "--input",
                str(external),
                "--memory-ref",
                decided["id"],
                "--force",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("内联", err)

    def test_context_without_memory_params_unchanged(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        result = srv.call_tool(
            "collab_context",
            {"project": self.project_id, "limit": 5},
        )
        self.assertFalse(result["isError"], msg=result)
        payload = result["structuredContent"]
        self.assertNotIn("memory", payload)
        self.assertIn("digest", payload)

    def test_mcp_context_memory_query_and_locked_writes(self) -> None:
        locked = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        shared = mcp_server.CollabMCPServer(self.root)

        denied = shared.call_tool(
            "collab_memory_record",
            {
                "agent": "cursor-cli",
                "project": projects.DEFAULT_ID,
                "kind": "source",
                "text": "共享会话不应写入",
            },
        )
        self.assertTrue(denied["isError"])
        self.assertIn("禁止写入项目记忆", denied["content"][0]["text"])

        recorded = locked.call_tool(
            "collab_memory_record",
            {
                "project": self.project_id,
                "kind": "source",
                "text": "MCP 锁定写入原文",
            },
        )
        self.assertFalse(recorded["isError"], msg=recorded)
        source_id = recorded["structuredContent"]["id"]

        candidate = locked.call_tool(
            "collab_memory_record",
            {
                "project": self.project_id,
                "kind": "candidate",
                "text": "MCP 候选决定正文",
                "source": source_id,
            },
        )
        self.assertFalse(candidate["isError"], msg=candidate)
        resolved = locked.call_tool(
            "collab_memory_resolve",
            {
                "project": self.project_id,
                "ref": candidate["structuredContent"]["id"],
                "verdict": "confirm",
            },
        )
        self.assertFalse(resolved["isError"], msg=resolved)
        decision_id = resolved["structuredContent"]["id"]

        overview = locked.call_tool(
            "collab_context",
            {"project": self.project_id, "include_memory": True, "memory_limit": 8},
        )
        self.assertFalse(overview["isError"], msg=overview)
        self.assertIn("memory", overview["structuredContent"])
        self.assertIn("items", overview["structuredContent"]["memory"])

        posted = locked.call_tool(
            "collab_post_call",
            {
                "to": "codex",
                "cli": "none",
                "project": self.project_id,
                "subject": "MCP 携带决定",
                "prompt": "一次性执行器任务",
                "memory_refs": [decision_id],
                "force": True,
            },
        )
        self.assertFalse(posted["isError"], msg=posted)
        input_path = Path(posted["structuredContent"]["call"]["input_path"])
        body = input_path.read_text(encoding="utf-8")
        self.assertIn("一次性执行器任务", body)
        self.assertIn(decision_id, body)

    def test_setup_skill_matches_mcp_tools_and_explains_owner_and_scene_scope(self) -> None:
        from collab import setup_client

        server = mcp_server.CollabMCPServer(self.root)
        names = [item["name"] for item in server.tool_definitions()]
        self.assertEqual(len(names), 15)
        self.assertEqual(set(names), set(server._handlers))
        for include_mcp in (True, False):
            with self.subTest(include_mcp=include_mcp):
                text = setup_client.render_skill_md(
                    self.root, display_cli="/tmp/collab", agent="cursor-cli",
                    server_name="collab", include_mcp=include_mcp,
                )
                self.assertIn(f"{len(names)}-Tool", text)
                self.assertIn(f"{len(names)} tools", text)
                self.assertIn(", ".join(f"`{name}`" for name in names), text)
                self.assertIn("owner_unread", text)
                self.assertIn("collab_owner_read(project, source, id)", text)
                self.assertIn("collab_guide(include_scenes=true)", text)
                self.assertIn("scene_projects", text)
                self.assertIn('`intent`', text)
                self.assertIn("scenes.groups", text)
                self.assertIn("锁定", text)
                self.assertIn("已读", text)
                self.assertIn("本机用户", text)

    def _seed_default_decision(self, text: str = "default 项目决定不应泄漏") -> dict[str, Any]:
        from collab import memory

        source = memory.record(
            self.root,
            projects.DEFAULT_ID,
            "cursor-cli",
            kind="source",
            text="default 原文",
        )
        candidate = memory.record(
            self.root,
            projects.DEFAULT_ID,
            "cursor-cli",
            kind="candidate",
            text=text,
            source=source["id"],
        )
        return memory.resolve(
            self.root,
            projects.DEFAULT_ID,
            "cursor-cli",
            ref=candidate["id"],
            verdict="confirm",
        )

    def _post_parent_call(self, project_id: str) -> dict[str, Any]:
        return schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "call",
                "from": "cursor-cli",
                "to": "codex",
                "subject": "父工单供继承项目",
                "body": "父任务正文",
                "project": project_id,
                "call": {"cli": None, "prompt": "父任务\n"},
            },
        )

    def test_cli_memory_refs_inherit_project_from_relates_to(self) -> None:
        """省略 --project 时，memory brief 必须跟随 relates_to 继承的非 default 项目。"""
        decided = self._record_confirmed_decision(text="继承项目内的正确决定")
        leaked = self._seed_default_decision()
        parent = self._post_parent_call(self.project_id)

        code, out, err = self._cli(
            [
                "post",
                "call",
                "--from",
                "cursor-cli",
                "--to",
                "codex",
                "--cli",
                "none",
                "--subject",
                "省略 project 携带决定",
                "--prompt",
                "请按继承项目的决定执行。",
                "--relates-to",
                parent["id"],
                "--memory-ref",
                decided["id"],
                "--force",
            ]
        )
        self.assertEqual(code, 0, msg=err)
        call_id = out.strip().splitlines()[0]
        _, message = schema.find_message(self.root, call_id)
        self.assertEqual(message["project"], self.project_id)
        text = Path(message["call"]["input_path"]).read_text(encoding="utf-8")
        self.assertIn(decided["id"], text)
        self.assertIn("继承项目内的正确决定", text)
        self.assertNotIn(leaked["id"], text)
        self.assertNotIn("default 项目决定不应泄漏", text)

    def test_cli_rejects_foreign_project_memory_when_relates_to_inherits(self) -> None:
        """relates_to 继承非 default 后，禁止把 default 记忆带入该工单。"""
        leaked = self._seed_default_decision()
        parent = self._post_parent_call(self.project_id)
        code, _out, err = self._cli(
            [
                "post",
                "call",
                "--from",
                "cursor-cli",
                "--to",
                "codex",
                "--cli",
                "none",
                "--subject",
                "跨项目记忆应失败",
                "--prompt",
                "不应成功",
                "--relates-to",
                parent["id"],
                "--memory-ref",
                leaked["id"],
                "--force",
            ]
        )
        self.assertEqual(code, 2, msg=err)
        self.assertTrue(err.strip())

    def test_mcp_memory_refs_inherit_project_from_relates_to(self) -> None:
        decided = self._record_confirmed_decision(text="MCP 继承项目决定")
        leaked = self._seed_default_decision(text="MCP default 泄漏决定")
        parent = self._post_parent_call(self.project_id)
        locked = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        posted = locked.call_tool(
            "collab_post_call",
            {
                "to": "codex",
                "cli": "none",
                "subject": "MCP 省略 project 携带决定",
                "prompt": "一次性执行",
                "relates_to": parent["id"],
                "memory_refs": [decided["id"]],
                "force": True,
            },
        )
        self.assertFalse(posted["isError"], msg=posted)
        self.assertEqual(posted["structuredContent"]["project"], self.project_id)
        body = Path(posted["structuredContent"]["call"]["input_path"]).read_text(encoding="utf-8")
        self.assertIn(decided["id"], body)
        self.assertIn("MCP 继承项目决定", body)
        self.assertNotIn(leaked["id"], body)
        self.assertNotIn("MCP default 泄漏决定", body)

    def test_mcp_context_text_includes_bounded_memory(self) -> None:
        """只消费 text 的客户端也应读到有界决定/来源，而不是仅数量。"""
        decided = self._record_confirmed_decision(text="文本客户端可读决定正文")
        locked = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        overview = locked.call_tool(
            "collab_context",
            {"project": self.project_id, "include_memory": True, "memory_limit": 8},
        )
        self.assertFalse(overview["isError"], msg=overview)
        text = overview["content"][0]["text"]
        self.assertIn(decided["id"], text)
        self.assertIn("文本客户端可读决定正文", text)
        self.assertIn(decided.get("kind", "decision"), text)


if __name__ == "__main__":
    unittest.main()
