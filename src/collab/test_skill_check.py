"""Isolated CLI tests for registered Skill copies and setup previews."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import cli, projects, registry


STAMP = re.compile(rb"<!-- collab skill-content-version: ([0-9a-f]{12}) -->\n")


class SkillCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="collab-skill-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "home"
        self.root = self.base / "workspace"
        self.home.mkdir()
        self.root.mkdir()
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "COLLAB_ROOT": str(self.root),
            "COLLAB_PRIVATE_DIR": str(self.base / "private"),
        })
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *args, status=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main(list(args))
        self.assertEqual(result, status, (args, out.getvalue(), err.getvalue()))
        return out.getvalue(), err.getvalue()

    def register_copy(self, agent, path):
        self.run_cli("agent", "skill-copy", agent, "--path", str(path))

    def install_skill(self, client, *, mode="skill", args=()):
        out, _ = self.run_cli("setup", "--client", client, "--mode", mode, "--apply", "--json", *args)
        target, = json.loads(out)["targets"]
        action = next(action for action in target["actions"] if action["kind"] == "skill")
        self.assertEqual(action["status"], "written")
        return Path(action["path"])

    def check_copies(self, *args, status=0):
        out, _ = self.run_cli("check", "--skills", "--json", *args, status=status)
        return json.loads(out)

    def test_register_update_and_clear_without_creating_the_copy(self):
        missing = self.home / "not installed" / "SKILL.md"
        out, _ = self.run_cli("agent", "register", "reader", "--short", "Re", "--skill-copy", str(missing), "--json")
        self.assertEqual(json.loads(out)["skill_copy"], str(missing))
        self.assertFalse(missing.parent.exists())
        self.assertEqual(registry.read(self.root)["reader"]["skill_copy"], str(missing))
        self.assertNotIn("skill_copy", registry.read(self.root)["codex"])

        _, error = self.run_cli("agent", "register", "reader", "--short", "Re", status=2)
        self.assertIn("Agent 已注册", error)
        for command in (
            ("register", "writer", "--short", "Wr", "--skill-copy"),
            ("skill-copy", "codex", "--path"),
        ):
            _, error = self.run_cli("agent", *command, "relative/SKILL.md", status=2)
            self.assertIn("绝对文件路径", error)

        self.register_copy("codex", missing)
        replacement = self.home / "other" / "SKILL.md"
        self.register_copy("codex", replacement)
        self.assertEqual(registry.read(self.root)["codex"]["skill_copy"], str(replacement))
        self.run_cli("agent", "skill-copy", "codex", "--clear")
        self.assertNotIn("skill_copy", registry.read(self.root)["codex"])
        self.assertFalse(replacement.parent.exists())

    def test_client_profiles_stamp_and_read_only_check(self):
        projects.ensure_default(self.root)
        for agent, short in (("worker", "Wk"), ("demo-bot", "Dm")):
            self.run_cli("agent", "register", agent, "--short", short)
        copies = {
            "cursor-cli": self.install_skill("cursor-cli"),
            "codex": self.install_skill("codex", mode="both"),
            "agy": self.install_skill("agy"),
        }
        for agent, path in copies.items():
            self.register_copy(agent, path)

        self.assertIn(b"Locked Agent Identity**: `cursor-cli`", copies["cursor-cli"].read_bytes())
        self.assertIn(b"Locked Agent Identity**: `codex`", copies["codex"].read_bytes())
        self.assertIn(b"Preferred Interface (MCP", copies["codex"].read_bytes())
        self.assertIn(b"Locked Agent Identity**: `agy`", copies["agy"].read_bytes())
        self.assertIn(b"default `45s`, max `50s`", copies["agy"].read_bytes())
        snapshot = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.base.rglob("*") if path.is_file()}
        report = self.check_copies()["skills"]
        self.assertTrue(report["ok"])
        self.assertEqual({tuple(row["agents"]) for row in report["copies"]}, {(agent,) for agent in copies})
        for row in report["copies"]:
            agent, = row["agents"]
            content, _ = snapshot[copies[agent]]
            stamp = STAMP.search(content)
            self.assertIsNotNone(stamp)
            self.assertTrue(content[:stamp.start()].endswith(b"<!-- collab setup: managed skill -->\n"))
            version = hashlib.sha256(STAMP.sub(b"", content, count=1)).hexdigest()[:12]
            self.assertEqual(row["status"], "current")
            self.assertEqual(row["installed_version"], stamp[1].decode())
            self.assertEqual(row["expected_version"], version)
        self.assertEqual(
            {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.base.rglob("*") if path.is_file()},
            snapshot,
        )

    def test_skill_refresh_replaces_outdated_guide_without_changing_mcp_config(self):
        installed = self.install_skill("codex", mode="both")
        self.register_copy("codex", installed)
        config = self.home / ".codex/config.toml"
        before = config.read_bytes()
        body = STAMP.sub(b"", installed.read_bytes()).split(b"## Quick Workflow")[0]
        body += b"## Quick Workflow (legacy)\n"
        marker = b"<!-- collab setup: managed skill -->\n"
        stamp = hashlib.sha256(body).hexdigest()[:12].encode()
        previous = body.replace(marker, marker + b"<!-- collab skill-content-version: " + stamp + b" -->\n")
        installed.write_bytes(previous)
        stale, = self.check_copies(status=2)["skills"]["copies"]
        self.assertEqual(stale["status"], "outdated")
        preview = shlex.split(stale["preview_command"])[1:]
        self.run_cli(*preview)
        self.assertEqual(installed.read_bytes(), previous)
        self.run_cli(*preview, "--apply")
        current, = self.check_copies()["skills"]["copies"]
        self.assertEqual(current["status"], "current")
        text = installed.read_text(encoding="utf-8")
        for term in ("collab_owner_read", "intent", "collab_list_messages", "collab_show_message"):
            self.assertIn(term, text)
        report, _ = self.run_cli(*preview, "--json")
        self.assertEqual(json.loads(report)["targets"][0]["actions"][0]["status"], "unchanged")
        self.assertEqual(config.read_bytes(), before)

    def test_outdated_missing_and_workspace_exit_codes(self):
        projects.ensure_default(self.root)
        old = self.install_skill("codex")
        original = old.read_bytes()
        old.write_bytes(original + b"local change\n")
        missing = self.home / ".cursor/skills/collab/SKILL.md"
        self.register_copy("codex", old)
        self.register_copy("cursor-cli", missing)
        report = self.check_copies(status=2)
        self.assertNotIn("ok", report)
        rows = {row["agents"][0]: row for row in report["skills"]["copies"]}
        self.assertEqual(rows["codex"]["status"], "outdated")
        self.assertEqual(rows["codex"]["installed_version"], rows["codex"]["expected_version"])
        self.assertEqual(rows["cursor-cli"]["status"], "missing")
        self.assertIsNone(rows["cursor-cli"]["installed_version"])
        self.assertRegex(rows["cursor-cli"]["expected_version"], "^[0-9a-f]{12}$")
        self.assertEqual(old.read_bytes(), original + b"local change\n")
        self.assertFalse(missing.parent.exists())

        before, _ = self.run_cli("check", "--workspace", "--json")
        combined = self.check_copies("--workspace")
        self.assertEqual(combined.pop("skills"), report["skills"])
        self.assertEqual(combined, json.loads(before))
        out, _ = self.run_cli("check", "--workspace", "--skills")
        self.assertIn("工作区体检通过", out)
        self.assertIn("落后，需预览核对", out)
        self.assertIn("确认后在预览命令末尾加 --apply", out)
        (self.root / "projects.json").unlink()
        self.assertFalse(self.check_copies("--workspace", status=2)["ok"])

    def test_legacy_unstamped_and_wrong_stamp(self):
        path = self.install_skill("agy", mode="both")
        original = path.read_bytes()
        self.register_copy("agy", path)
        path.write_bytes(STAMP.sub(b"", original))
        out, _ = self.run_cli("check", "--skills")
        self.assertIn("内容一致但未盖戳", out)
        row, = self.check_copies()["skills"]["copies"]
        self.assertEqual(row["status"], "unstamped")
        self.assertIsNone(row["installed_version"])
        self.assertEqual(row["expected_version"], STAMP.search(original)[1].decode())

        path.write_bytes(STAMP.sub(b"<!-- collab skill-content-version: 0123456789ab -->\n", original))
        row, = self.check_copies(status=2)["skills"]["copies"]
        self.assertEqual(row["status"], "outdated")
        self.assertEqual(row["installed_version"], "0123456789ab")

    def test_parent_symlink_and_duplicate_paths(self):
        linked_parent = self.home / ".gemini/config"
        linked_parent.parent.mkdir()
        destination = self.base / "shared config"
        destination.mkdir()
        linked_parent.symlink_to(destination, target_is_directory=True)
        real_path = self.install_skill("agy")
        linked_path = linked_parent / "skills/collab/SKILL.md"
        self.register_copy("agy", linked_path)
        self.run_cli("agent", "register", "mirror", "--short", "Mi", "--skill-copy", str(real_path))

        row, = self.check_copies()["skills"]["copies"]
        self.assertEqual(row["agents"], ["agy", "mirror"])
        self.assertEqual(row["status"], "current")
        self.assertEqual(row["path"], str(linked_path))
        self.assertEqual(row["real_path"], str(real_path))
        self.assertTrue(linked_parent.is_symlink())

    def test_file_symlink_is_reported_and_setup_refuses_it(self):
        path = self.install_skill("codex")
        real_path = self.base / "real skill.md"
        path.rename(real_path)
        path.symlink_to(real_path)
        original = real_path.read_bytes()
        self.register_copy("codex", path)
        self.run_cli("agent", "register", "mirror", "--short", "Mi", "--skill-copy", str(real_path))
        row, = self.check_copies(status=2)["skills"]["copies"]
        self.assertEqual(row["status"], "symlink")
        self.assertEqual(row["agents"], ["codex", "mirror"])
        self.assertEqual(row["symlink_paths"], [str(path)])
        self.assertIsNone(row["installed_version"])
        args = shlex.split(row["preview_command"])[1:]
        for extra in ([], ["--apply"]):
            _, error = self.run_cli(*args, *extra, status=2)
            self.assertIn("拒绝操作符号链接", error)
        self.assertTrue(path.is_symlink())
        self.assertEqual(real_path.read_bytes(), original)

    def test_preview_targets_a_nonstandard_registered_path(self):
        path = self.base / "custom home" / "team's skill.md"
        self.register_copy("agy", path)
        row, = self.check_copies(status=2)["skills"]["copies"]
        self.assertEqual(row["status"], "missing")
        args = shlex.split(row["preview_command"])[1:]
        self.assertEqual(args[:5], ["setup", "--client", "agy", "--mode", "skill"])
        out, _ = self.run_cli(*args, "--json")
        target, = json.loads(out)["targets"]
        action, = target["actions"]
        self.assertEqual(action, {"kind": "skill", "path": str(path), "status": "would_write"})
        self.assertFalse(path.parent.exists())
        self.run_cli(*args, "--apply")
        current, = self.check_copies()["skills"]["copies"]
        self.assertEqual(current["installed_version"], row["expected_version"])
        self.assertEqual(current["status"], "current")

    def test_read_only_on_uninitialized_and_legacy_registries(self):
        self.assertFalse(self.check_copies(status=2)["skills"]["ok"])
        self.assertEqual(list(self.root.iterdir()), [])
        registry_path = self.root / "agents.json"
        legacy = b'[{"id":"cursor","short_name":"Cu","display_name":"Cursor","cli_doc":"Agent_Description/cursor.md","quota_provider":"none","enabled":true}]'
        registry_path.write_bytes(legacy)
        cursor_inbox = self.root / "inbox/cursor"
        cursor_inbox.mkdir(parents=True)
        self.assertEqual(self.check_copies()["skills"]["copies"], [])
        self.assertEqual(registry_path.read_bytes(), legacy)
        self.assertTrue(cursor_inbox.is_dir())
        self.assertFalse(cursor_inbox.with_name("cursor-cli").exists())


if __name__ == "__main__":
    unittest.main()
