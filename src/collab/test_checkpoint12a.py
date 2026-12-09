"""Checkpoint 12A coverage for registration, workspace checks, and HTTP access logs."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import tempfile
import unicodedata
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from collab import adapters, availability, cli, projects, registry, schema
from collab._test_http import loopback_http
from collab.overlay import server as overlay_server


class Checkpoint12ACase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {
            "COLLAB_ROOT": str(self.root),
            "COLLAB_CODEX_PROBE": "0",
            "COLLAB_CODEX_SESSIONS_DIR": str(self.root / "missing-sessions"),
            "COLLAB_AGY_LIVE_QUOTA_DISABLE": "1",
            "COLLAB_OVERLAY_ACCESS_LOG": "",
        })
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *argv: str, status: int = 0) -> tuple[str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = cli.main(list(argv))
        self.assertEqual(result, status, (argv, stdout.getvalue(), stderr.getvalue()))
        return stdout.getvalue(), stderr.getvalue()

    def test_registry_errors_identify_the_invalid_fields(self) -> None:
        row = registry.record("reader", "阅")
        for field, value, expected in (
            ("id", "Reader", "id 必须"),
            ("id", 3, "id 必须"),
            ("short_name", "ABC", "short_name 必须为 1–2 个可见字符"),
            ("short_name", "\u200b", "short_name 必须为 1–2 个可见字符"),
            ("short_name", "\u0301", "short_name 必须为 1–2 个可见字符"),
            ("display_name", "", "display_name 不能为空或不可见"),
            ("display_name", "\t", "display_name 不能为空或不可见"),
            ("quota_provider", "unknown", "quota_provider 未知"),
            ("wake_mode", "sleep", "wake_mode 只能是 poll 或 dispatch"),
            ("enabled", 1, "enabled 必须为布尔值"),
            ("cli_doc", "../reader.md", "cli_doc"),
            ("cli_doc", "reader.txt", "cli_doc"),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ValueError, expected):
                    registry.validate(self.root, dict(row, **{field: value}))
        with self.assertRaisesRegex(ValueError, "未知字段：extra.*缺失字段：enabled"):
            changed = dict(row, extra=True)
            del changed["enabled"]
            registry.validate(self.root, changed)
        with self.assertRaisesRegex(ValueError, "必须是对象"):
            registry.validate(self.root, [])
        del row["wake_mode"]
        registry.validate(self.root, row, existing=True)
        _, error = self.run_cli("agent", "register", "reader", "--short", "阅", "--name", "", status=2)
        self.assertIn("display_name 不能为空或不可见", error)

    def test_prepare_reports_template_creation_and_fills_placeholders(self) -> None:
        template = self.root / "Agent_Description/TEMPLATE.md"
        template.parent.mkdir()
        template.write_text("<AGENT_ID>\n<DISPLAY_NAME>\n<WAKE_MODE>\n<QUOTA_PROVIDER>\n", encoding="utf-8")
        row = registry.record("reader", "阅", "审阅 Agent", quota="codex", wake_mode="dispatch")
        self.assertIs(registry.prepare(self.root, row), True)
        doc = self.root / row["cli_doc"]
        self.assertEqual(doc.read_text(encoding="utf-8"), "reader\n审阅 Agent\ndispatch\ncodex\n")
        doc.write_text("已有内容", encoding="utf-8")
        self.assertIs(registry.prepare(self.root, row), False)
        self.assertEqual(doc.read_text(encoding="utf-8"), "已有内容")

    def test_registration_json_and_text_report_document_path(self) -> None:
        output, _ = self.run_cli(
            "agent", "register", "reader", "--short", "阅", "--name", "审阅 Agent",
            "--wake", "dispatch", "--quota", "codex", "--join", "default", "--join", "default", "--json",
        )
        saved = json.loads(output)
        self.assertEqual(saved, {
            "id": "reader", "short_name": "阅", "display_name": "审阅 Agent", "wake_mode": "dispatch",
            "quota_provider": "codex", "cli_doc": "Agent_Description/reader.md",
            "enabled": True, "doc_created": True, "joined": ["default"],
        })
        self.assertIn("reader", projects.get_project(self.root, "default")["collaborators"])

        existing_doc = self.root / "Agent_Description/shared.md"
        existing_doc.write_text("共享说明", encoding="utf-8")
        output, _ = self.run_cli(
            "agent", "register", "writer", "--short", "写", "--doc", "Agent_Description/shared.md", "--json",
        )
        self.assertIs(json.loads(output)["doc_created"], False)
        self.assertEqual(json.loads(output)["joined"], [])
        output, _ = self.run_cli("agent", "register", "reviewer", "--short", "审", "--doc", "Agent_Description/shared.md")
        self.assertEqual(output.strip(), "reviewer registered doc=Agent_Description/shared.md")
        self.assertEqual(existing_doc.read_text(encoding="utf-8"), "共享说明")
        output, _ = self.run_cli("agent", "register", "helper", "--short", "H")
        self.assertIn("helper registered doc=Agent_Description/helper.md", output)
        self.assertIn("已生成默认模板，请按实际能力补写", output)

    def test_agent_list_aligns_chinese_columns_and_keeps_json_fields(self) -> None:
        self.run_cli("agent", "register", "long-agent-name", "--short", "测试", "--name", "团队 Agent")
        self.run_cli("agent", "disable", "long-agent-name")
        availability.record_cooldown(self.root, "long-agent-name")
        output, _ = self.run_cli("agent", "list")
        header, *lines = output.splitlines()
        self.assertEqual(header.split(), ["ID", "SHORT", "NAME", "STATE", "WAKE", "AVAILABILITY", "INBOX", "DOC"])
        disabled = next(line for line in lines if line.startswith("long-agent-name "))
        codex = next(line for line in lines if line.startswith("codex "))

        def offset(line: str, value: str) -> int:
            return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
                       for char in line[:line.index(value)])

        for column, codex_cell, disabled_cell in (
            ("SHORT", "Cx", "测试"), ("NAME", "codex  ", "团队 Agent"),
            ("STATE", "enabled", "disabled"), ("WAKE", "poll", "poll"),
            ("AVAILABILITY", "available", "unavailable:"),
            ("INBOX", "inbox/codex", "inbox/long-agent-name"), ("DOC", "Agent_Description/", "Agent_Description/"),
        ):
            self.assertEqual(offset(header, column), offset(disabled, disabled_cell))
            if column != "NAME":  # The default display name and ID are both "codex".
                self.assertEqual(offset(header, column), offset(codex, codex_cell))
        output, _ = self.run_cli("agent", "list", "--json")
        listed = next(row for row in json.loads(output) if row["id"] == "long-agent-name")
        self.assertEqual(
            {key: value for key, value in listed.items() if key in registry._ALL_KEYS},
            registry.read(self.root)["long-agent-name"],
        )
        self.assertEqual(set(listed) - registry._ALL_KEYS, {"inbox", "available", "unavailable_reason", "available_at"})
        self.assertFalse(listed["available"])

    def test_remove_backs_up_original_rows_before_applying_changes(self) -> None:
        self.run_cli("agent", "register", "reader", "--short", "R", "--join", "default")
        projects.create_project(self.root, "Side project", ["codex"])
        agents_path = self.root / "agents.json"
        rows = json.loads(agents_path.read_text(encoding="utf-8"))
        original = next(row for row in rows if row["id"] == "reader")
        del original["wake_mode"]  # Preserve the exact legacy entry in the manifest.
        registry.write_json(agents_path, rows)
        members = {row["id"]: row["collaborators"] for row in projects.list_projects(self.root)}
        manifest_dir = self.root / ".collab_migrations"
        real_write = registry.write_json

        def check_write(path, content):
            if path == agents_path:
                manifest, = manifest_dir.glob("*-remove-reader.json")
                self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["agent_before"], original)
            real_write(path, content)

        with patch.object(registry, "write_json", side_effect=check_write):
            output, _ = self.run_cli("agent", "remove", "reader")
        manifest = Path(output.strip().split(" backup=", 1)[1])
        self.assertEqual(manifest.parent, manifest_dir)
        self.assertRegex(manifest.name, r"^\d{8}T\d{12}Z-remove-reader\.json$")
        backup = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(backup["project_collaborators_before"], members)
        self.assertEqual(backup["updated_projects"], ["default"])
        self.assertEqual(backup["removed_files"], ["inbox/reader", "Agent_Description/reader.md"])
        self.assertTrue(all(not (self.root / path).exists() for path in backup["removed_files"]))

    def test_remove_keeps_history_and_rolls_back_if_a_write_fails(self) -> None:
        self.run_cli("agent", "register", "reader", "--short", "R", "--join", "default")
        self.run_cli("agent", "register", "writer", "--short", "W", "--join", "default")
        output, _ = self.run_cli(
            "post", "call", "--from", "reader", "--to", "writer", "--subject", "历史", "--body", "保留",
        )
        message_path = Path(output.splitlines()[1])
        message_bytes = message_path.read_bytes()
        _, error = self.run_cli("agent", "remove", "reader", status=2)
        self.assertIn("历史留言", error)
        self.assertEqual(message_path.read_bytes(), message_bytes)

        self.run_cli("agent", "register", "helper", "--short", "H", "--join", "default")
        agents_path, projects_path = self.root / "agents.json", self.root / "projects.json"
        original = [path.read_bytes() for path in (agents_path, projects_path)]
        real_write = registry.write_json

        def fail_project_write(path, content):
            if path == projects_path:
                raise OSError("模拟写入失败")
            real_write(path, content)

        with patch.object(registry, "write_json", side_effect=fail_project_write):
            self.run_cli("agent", "remove", "helper", status=1)
        self.assertEqual([path.read_bytes() for path in (agents_path, projects_path)], original)
        self.assertTrue((self.root / "Agent_Description/helper.md").is_file())
        self.assertTrue((self.root / "inbox/helper").is_dir())
        self.assertEqual(list((self.root / ".collab_migrations").glob("*.json")), [])

    def test_workspace_check_without_path_and_legacy_single_message_mode(self) -> None:
        projects.ensure_default(self.root)
        registry.set_enabled(self.root, "gemini", False)
        output, _ = self.run_cli("check", "--json")
        self.assertEqual(json.loads(output), {
            "ok": True, "agents_count": len(registry.DEFAULTS), "projects_count": 1, "errors": [], "warnings": [],
        })
        output, _ = self.run_cli("check", "ignored.json", "--workspace")
        self.assertIn("工作区体检通过", output)

        message_path = self.root / "message.json"
        registry.write_json(message_path, {
            "v": 1, "kind": "call", "from": "codex", "to": "agy",
            "subject": "Check", "body": "Check only", "call": {},
        })
        for args in ((), ("--json",)):
            output, _ = self.run_cli("check", str(message_path), *args)
            self.assertEqual(output.strip(), "格式正确 call codex -> agy")
        self.assertEqual(list((self.root / "inbox").glob("*/*.json")), [])

    def test_workspace_check_reports_missing_files_dangling_members_and_orphans(self) -> None:
        projects.ensure_default(self.root)
        (self.root / "inbox/orphan").mkdir()
        output, _ = self.run_cli("check", "--json")
        self.assertEqual(json.loads(output)["warnings"], ["孤儿收件箱目录：inbox/orphan"])
        (self.root / "inbox/codex").rmdir()
        (self.root / "Agent_Description/agy.md").unlink()
        projects_path = self.root / "projects.json"
        data = json.loads(projects_path.read_text(encoding="utf-8"))
        data["projects"][0]["collaborators"].append("missing-agent")
        registry.write_json(projects_path, data)

        output, _ = self.run_cli("check", "--workspace", "--json", status=2)
        report = json.loads(output)
        self.assertFalse(report["ok"])
        self.assertIn("缺少收件箱目录：inbox/codex", report["errors"])
        self.assertIn("缺少 cli_doc 文件：Agent_Description/agy.md", report["errors"])
        self.assertIn("projects.json 项目 default：引用未知协作者 'missing-agent'", report["errors"])
        self.assertEqual(report["warnings"], ["孤儿收件箱目录：inbox/orphan"])
        self.assertFalse((self.root / "inbox/codex").exists())
        self.assertFalse((self.root / "Agent_Description/agy.md").exists())

    def test_workspace_check_validates_both_registries_without_initializing(self) -> None:
        output, _ = self.run_cli("check", "--json", status=2)
        self.assertEqual(json.loads(output)["errors"], ["agents.json：文件不存在", "projects.json：文件不存在"])
        self.assertEqual(list(self.root.iterdir()), [])

        agents_path = self.root / "agents.json"
        projects_path = self.root / "projects.json"
        agents_path.write_text("{invalid", encoding="utf-8")
        registry.write_json(projects_path, {"v": 1, "projects": [{"id": "default", "collaborators": "codex"}]})
        output, _ = self.run_cli("check", "--json", status=2)
        report = json.loads(output)
        self.assertEqual(report["projects_count"], 1)
        self.assertTrue(report["errors"][0].startswith("agents.json："))
        self.assertIn("collaborators 必须是字符串数组", report["errors"][1])
        self.assertEqual(agents_path.read_text(encoding="utf-8"), "{invalid")

        registry.write_json(agents_path, [registry.record("reader", "Bad")])
        projects_path.write_text("{invalid", encoding="utf-8")
        output, _ = self.run_cli("check", "--json", status=2)
        report = json.loads(output)
        self.assertEqual(report["agents_count"], 1)
        self.assertIn("short_name 必须为", report["errors"][0])
        self.assertTrue(report["errors"][1].startswith("projects.json："))

    def test_guide_documents_registration_lifecycle_and_placeholder_roles(self) -> None:
        output, _ = self.run_cli("guide", "--json")
        onboarding = json.loads(output)["onboarding"]
        text, _ = self.run_cli("guide")
        for expected in (
            "[--name <显示名>] [--doc <md路径>] [--quota <provider>]",
            "默认自动生成 Agent_Description/<id>.md",
            "agent rename <old_id> <new_id>", "agent remove <id>", "agent disable <id>",
            "历史留言不可变", "无需重启浮层或 watch", "仅修改 MCP 配置后需重载客户端",
            "--from <your_id> --to <target_id>", "--cli <cli_id>",
        ):
            self.assertIn(expected, "\n".join(onboarding.values()))
            self.assertIn(expected, text)
        self.assertNotIn("coordinator", text)
        self.assertNotIn("coordinator", output)

    def test_post_call_lists_channels_and_supports_registered_or_inbox_delivery(self) -> None:
        adapters.register_runner(self.root, "example-runner", ["example-bin", "{prompt}"])
        command = ("post", "call", "--from", "codex", "--to", "agy", "--subject", "Check", "--prompt", "Read")
        output, error = self.run_cli(*command, "--cli", "unknown-runner", status=2)
        self.assertEqual(output, "")
        self.assertIn("未知 CLI 通道 'unknown-runner'", error)
        self.assertIn("可用通道：codex、agy、cursor-cli、api、example-runner", error)
        self.assertIn("若需自定义 CLI，请先执行 collab runner register <cli_id> ...", error)
        self.assertEqual(list((self.root / "inbox").glob("*/*.json")), [])

        for args, expected_cli, expected_mode in (
            (("--cli", "example-runner"), "example-runner", "auto"),
            (("--cli", "none"), None, "manual"),
            ((), None, "manual"),
        ):
            output, _ = self.run_cli(*command, *args)
            saved = schema.load_message(Path(output.splitlines()[1]))
            self.assertEqual(saved["call"]["cli"], expected_cli)
            self.assertEqual(saved["call"]["dispatch_mode"], expected_mode)

    def test_overlay_access_log_filters_reads_and_scrubs_query_strings(self) -> None:
        handler = overlay_server.make_handler_class(self.root)

        class Handler(handler):
            def do_HEAD(self) -> None:
                self._send_bytes(302, "text/plain", b"")

        def request(port, method, target, expected, **kwargs):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, target, **kwargs)
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
            finally:
                conn.close()

        log = io.StringIO()
        with contextlib.redirect_stderr(log), loopback_http(Handler) as port:
            request(port, "GET", "/api/health?token=secret", 200)
            request(port, "HEAD", "/redirect?token=secret", 302)
            request(port, "GET", "/missing?token=secret", 404)
            request(port, "OTHER", "/missing?token=secret", 501)
            request(port, "POST", "/api/projects?token=secret", 200, body='{"name":"Test project"}',
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
            with patch.dict(os.environ, {"COLLAB_OVERLAY_ACCESS_LOG": "1"}):
                request(port, "GET", "/api/health?token=secret", 200)
                request(port, "HEAD", "/redirect?token=secret", 302)
        expected = ["GET /missing 404", "OTHER /missing 501", "POST /api/projects 200",
                    "GET /api/health 200", "HEAD /redirect 302"]
        self.assertEqual(len(log.getvalue().splitlines()), len(expected))
        for line, access in zip(log.getvalue().splitlines(), expected):
            timestamp, actual = line.split("] ", 1)
            self.assertIsNotNone(datetime.fromisoformat(timestamp[1:]).utcoffset())
            self.assertEqual(actual, access)

        log = io.StringIO()
        handler = overlay_server.make_handler_class(self.root, quiet=True)
        with (contextlib.redirect_stderr(log), loopback_http(handler) as port,
              patch.dict(os.environ, {"COLLAB_OVERLAY_ACCESS_LOG": "1"})):
            request(port, "GET", "/missing?token=secret", 404)
        self.assertEqual(log.getvalue(), "")
