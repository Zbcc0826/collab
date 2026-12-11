"""collab setup 单元测试与端到端隔离 CLI 测试。"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import schema, setup_client


class SetupClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[2]
        self._tmp = tempfile.TemporaryDirectory(dir=self._repo)
        self.base = Path(self._tmp.name)
        self.root = self.base / "ws"
        self.root.mkdir(parents=True, exist_ok=True)
        self.home = self.base / "fake-home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_default_writes_nothing(self) -> None:
        report = setup_client.run_setup(
            self.root,
            clients=["antigravity"],
            home=self.home,
            apply=False,
        )
        self.assertFalse(report["applied"])
        self.assertEqual(len(report["targets"]), 1)
        actions = {a["kind"]: a for a in report["targets"][0]["actions"]}
        self.assertEqual(actions["skill"]["status"], "would_write")
        self.assertEqual(actions["mcp"]["status"], "would_write")
        # fake-home 下绝对没有任何文件被写入
        self.assertEqual(list(self.home.rglob("*")), [])
        rendered = setup_client.format_setup_report(report)
        self.assertIn("Dry-Run", rendered)
        self.assertIn("--apply", rendered)

    def test_antigravity_and_cursor_json_merge_preserves_existing_and_is_idempotent(self) -> None:
        agy_cfg = self.home / ".gemini/config/mcp_config.json"
        agy_cfg.parent.mkdir(parents=True, exist_ok=True)
        agy_cfg.write_text(
            json.dumps(
                {
                    "customFlag": True,
                    "mcpServers": {
                        "other_srv": {"command": "echo", "args": ["ok"]},
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        cursor_cfg = self.home / ".cursor/mcp.json"
        cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
        cursor_cfg.write_text(
            json.dumps({"mcpServers": {"codegraph": {"command": "cg", "args": []}}}, indent=2),
            encoding="utf-8",
        )

        # 1. Apply Antigravity & Cursor separately
        r_agy = setup_client.run_setup(self.root, clients=["agy"], home=self.home, apply=True)
        self.assertTrue(r_agy["applied"])
        agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
        self.assertTrue(agy_data["customFlag"])
        self.assertIn("other_srv", agy_data["mcpServers"])
        self.assertEqual(
            agy_data["mcpServers"]["collab"]["args"][-9:],
            [
                "mcp", "--root", str(self.root.resolve()), "--agent", "agy",
                "--default-wait-sec", "45", "--max-wait-sec", "50",
            ],
        )
        self.assertEqual(r_agy["targets"][0]["agent"], "agy")
        self.assertEqual(r_agy["targets"][0]["identity_mode"], "locked")
        self.assertIsNone(r_agy["targets"][0]["shared_config_warning"])
        self.assertEqual(r_agy["targets"][0]["wait_budget"], {"default_wait_sec": 45.0, "max_wait_sec": 50.0})

        agy_skill = self.home / ".gemini/config/skills/collab/SKILL.md"
        skill_text = agy_skill.read_text(encoding="utf-8")
        self.assertTrue(skill_text.startswith("---\nname: collab\n"))
        self.assertIn(str(self.root.resolve()), skill_text)
        self.assertIn("Locked Agent Identity**: `agy`", skill_text)

        # 2. Idempotent second run -> unchanged
        r_agy_2 = setup_client.run_setup(self.root, clients=["antigravity"], home=self.home, apply=True)
        statuses_2 = {a["kind"]: a["status"] for a in r_agy_2["targets"][0]["actions"]}
        self.assertEqual(statuses_2, {"skill": "unchanged", "mcp": "unchanged"})

        # 3. Cursor applies cleanly without clobbering codegraph
        setup_client.run_setup(self.root, clients=["cursor-cli"], home=self.home, apply=True)
        cur_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
        self.assertIn("codegraph", cur_data["mcpServers"])
        self.assertEqual(cur_data["mcpServers"]["collab"]["args"][-1], "cursor-cli")
        self.assertNotIn("--default-wait-sec", cur_data["mcpServers"]["collab"]["args"])

        # 4. Remove removes only collab & SKILL.md while preserving other_srv & customFlag
        r_rm = setup_client.run_setup(self.root, clients=["antigravity"], home=self.home, apply=True, remove=True)
        rm_statuses = {a["kind"]: a["status"] for a in r_rm["targets"][0]["actions"]}
        self.assertEqual(rm_statuses, {"skill": "removed", "mcp": "removed"})
        self.assertFalse(agy_skill.exists())
        agy_after = json.loads(agy_cfg.read_text(encoding="utf-8"))
        self.assertTrue(agy_after["customFlag"])
        self.assertIn("other_srv", agy_after["mcpServers"])
        self.assertNotIn("collab", agy_after["mcpServers"])

    def test_codex_toml_surgical_upsert_and_remove_preserves_other_tables(self) -> None:
        codex_cfg = self.home / ".codex/config.toml"
        codex_cfg.parent.mkdir(parents=True, exist_ok=True)
        original_toml = (
            "# User global Codex config\n"
            'model = "gpt-5"\n\n'
            "[mcp_servers.node_repl]\n"
            'command = "/usr/local/bin/node"\n'
            "args = []\n\n"
            "[mcp_servers.node_repl.env]\n"
            'NODE_ENV = "test"\n\n'
            "[desktop]\n"
            'theme = "dark"\n\n'
            '[projects."/example/project"]\n'
            'trust_level = "trusted"\n'
        )
        codex_cfg.write_text(original_toml, encoding="utf-8")

        # 1. Initial install
        r1 = setup_client.run_setup(self.root, clients=["codex"], home=self.home, apply=True)
        s1 = {a["kind"]: a["status"] for a in r1["targets"][0]["actions"]}
        self.assertEqual(s1, {"skill": "written", "mcp": "written"})
        written_toml = codex_cfg.read_text(encoding="utf-8")
        self.assertIn("# User global Codex config", written_toml)
        self.assertIn("[mcp_servers.node_repl]", written_toml)
        self.assertIn("[mcp_servers.node_repl.env]", written_toml)
        self.assertIn('[projects."/example/project"]', written_toml)
        self.assertIn("[mcp_servers.collab]", written_toml)

        # 2. Idempotent re-run
        r2 = setup_client.run_setup(self.root, clients=["codex"], home=self.home, apply=True)
        s2 = {a["kind"]: a["status"] for a in r2["targets"][0]["actions"]}
        self.assertEqual(s2, {"skill": "unchanged", "mcp": "unchanged"})

        # 3. Updating --agent replaces [mcp_servers.collab] in place without duplicating header
        r3 = setup_client.run_setup(self.root, clients=["codex"], agent="alt_bot", home=self.home, apply=True)
        self.assertEqual({a["kind"]: a["status"] for a in r3["targets"][0]["actions"]}, {"skill": "written", "mcp": "written"})
        updated_toml = codex_cfg.read_text(encoding="utf-8")
        self.assertEqual(updated_toml.count("[mcp_servers.collab]"), 1)
        self.assertIn('"alt_bot"', updated_toml)

        # 4. Remove restores exact original tables without leaving [mcp_servers.collab]
        r4 = setup_client.run_setup(self.root, clients=["codex"], home=self.home, apply=True, remove=True)
        self.assertEqual({a["kind"]: a["status"] for a in r4["targets"][0]["actions"]}, {"skill": "removed", "mcp": "removed"})
        after_rm = codex_cfg.read_text(encoding="utf-8")
        self.assertNotIn("mcp_servers.collab", after_rm)
        self.assertIn("[mcp_servers.node_repl]", after_rm)
        self.assertIn('[projects."/example/project"]', after_rm)

    def test_all_clients_and_validation_guards(self) -> None:
        # --client all configures antigravity/codex/cursor cleanly
        report = setup_client.run_setup(self.root, clients=["all"], home=self.home, apply=True)
        self.assertEqual([t["client"] for t in report["targets"]], ["antigravity", "codex", "cursor"])
        self.assertEqual([t["agent"] for t in report["targets"]], ["agy", "codex", "cursor-cli"])
        self.assertTrue((self.home / ".gemini/config/skills/collab/SKILL.md").is_file())
        self.assertTrue((self.home / ".codex/skills/collab/SKILL.md").is_file())
        self.assertTrue((self.home / ".cursor/skills/collab/SKILL.md").is_file())

        # Reject --agent with multiple clients
        with self.assertRaises(ValueError):
            setup_client.run_setup(self.root, clients=["all"], agent="agy", home=self.home)

        # Reject invalid server names (prevents TOML header injection)
        for bad in ("bad]", "foo.bar", "BadName", ""):
            with self.assertRaises(ValueError):
                setup_client.run_setup(self.root, clients=["codex"], server_name=bad, home=self.home)

        # Reject corrupted JSON without overwriting
        broken_json_path = self.home / ".claude.json"
        broken_json_path.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            setup_client.run_setup(self.root, clients=["claude"], home=self.home, apply=True)
        self.assertEqual(broken_json_path.read_text(encoding="utf-8"), "{broken json")

        # Reject a symlink whose target is not a regular file.
        outside = self.base / "outside.fifo"
        os.mkfifo(outside)
        sym_skill = self.home / ".agents/skills/collab/SKILL.md"
        sym_skill.parent.mkdir(parents=True, exist_ok=True)
        sym_skill.symlink_to(outside)
        with self.assertRaises(ValueError):
            setup_client.run_setup(self.root, clients=["generic"], home=self.home, apply=True)
        self.assertTrue(outside.is_fifo())
        self.assertTrue(sym_skill.is_symlink())

    def test_cli_subprocess_setup_json_and_generic_client(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self._repo / "src")
        env["COLLAB_ROOT"] = str(self.root)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "collab",
                "setup",
                "--client",
                "generic",
                "--home",
                str(self.home),
                "--apply",
                "--json",
            ],
            text=True,
            capture_output=True,
            env=env,
            cwd=str(self._repo),
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["applied"])
        self.assertEqual(payload["targets"][0]["client"], "generic")
        actions = {a["kind"]: a for a in payload["targets"][0]["actions"]}
        self.assertEqual(actions["skill"]["status"], "written")
        self.assertEqual(actions["mcp"]["status"], "snippet_only")
        self.assertIn("collab", payload["targets"][0]["mcp_snippet"]["mcpServers"])
        self.assertTrue((self.home / ".agents/skills/collab/SKILL.md").is_file())

    def test_auto_detect_installed_clients_and_generic_fallback(self) -> None:
        # 空主目录 -> 回退 generic
        r_empty = setup_client.run_setup(self.root, clients=["auto"], home=self.home, apply=True)
        self.assertEqual([t["client"] for t in r_empty["targets"]], ["generic"])
        self.assertTrue((self.home / ".agents/skills/collab/SKILL.md").is_file())

        # 存在 .gemini/config 与 .codex -> 仅识别这两个，不擅自创建 .cursor 或 .claude
        (self.home / ".gemini/config").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        r_det = setup_client.run_setup(self.root, clients=["auto"], home=self.home, apply=True)
        self.assertEqual([t["client"] for t in r_det["targets"]], ["antigravity", "codex"])
        self.assertEqual([t["agent"] for t in r_det["targets"]], ["agy", "codex"])
        self.assertFalse((self.home / ".cursor").exists())
        self.assertFalse((self.home / ".claude").exists())

    def test_auto_resolves_config_directory_and_file_symlinks(self) -> None:
        config_dir = self.base / "shared config"
        config_dir.mkdir()
        real_file = self.base / "actual settings.json"
        real_file.write_text('{"mcpServers":{"other":{"command":"echo"}}}', encoding="utf-8")
        config_link = self.home / ".gemini/config"
        config_link.parent.mkdir()
        config_link.symlink_to(config_dir, target_is_directory=True)
        file_link = config_dir / "mcp_config.json"
        file_link.symlink_to(real_file)

        for remove in (False, True):
            result = setup_client.run_setup(self.root, clients=["auto"], home=self.home, apply=True, remove=remove)
            target, = result["targets"]
            self.assertEqual(target["client"], "antigravity")
            actions = {action["kind"]: action for action in target["actions"]}
            self.assertEqual(actions["mcp"]["path"], str(real_file.resolve()))
            config = json.loads(real_file.read_text(encoding="utf-8"))["mcpServers"]
            self.assertIn("other", config)
            self.assertEqual("collab" in config, not remove)
            self.assertEqual((config_dir / "skills/collab/SKILL.md").exists(), not remove)
            self.assertTrue(config_link.is_symlink())
            self.assertTrue(file_link.is_symlink())

    def test_auto_rejects_circular_config_symlinks(self) -> None:
        config = self.home / ".gemini/config"
        config.parent.mkdir()
        other = config.with_name("other")
        config.symlink_to(other)
        other.symlink_to(config)
        with self.assertRaisesRegex(ValueError, "循环符号链接"):
            setup_client.run_setup(self.root, clients=["auto"], home=self.home, apply=True)
        self.assertEqual(set(config.parent.iterdir()), {config, other})

    def test_custom_client_json_and_toml_install_and_remove(self) -> None:
        custom_skill = self.home / ".my-agent/skills/collab/SKILL.md"
        custom_mcp_json = self.home / ".my-agent/mcp.json"
        r1 = setup_client.run_setup(
            self.root,
            clients=["custom"],
            agent="my-agent",
            home=self.home,
            skill_path=custom_skill,
            mcp_config=custom_mcp_json,
            mcp_format="json",
            apply=True,
        )
        self.assertEqual(r1["targets"][0]["agent"], "my-agent")
        self.assertTrue(custom_skill.is_file())
        cfg_json = json.loads(custom_mcp_json.read_text(encoding="utf-8"))
        self.assertEqual(cfg_json["mcpServers"]["collab"]["args"][-1], "my-agent")

        # TOML 自定义路径也可用且可无损卸载
        custom_toml = self.home / ".my-toml-agent/config.toml"
        setup_client.run_setup(
            self.root,
            clients=["custom"],
            agent="toml-bot",
            mode="mcp",
            home=self.home,
            mcp_config=custom_toml,
            mcp_format="toml",
            apply=True,
        )
        self.assertIn("[mcp_servers.collab]", custom_toml.read_text(encoding="utf-8"))
        setup_client.run_setup(
            self.root,
            clients=["custom"],
            home=self.home,
            skill_path=custom_skill,
            mcp_config=custom_mcp_json,
            mcp_format="json",
            apply=True,
            remove=True,
        )
        self.assertFalse(custom_skill.exists())
        self.assertNotIn("collab", json.loads(custom_mcp_json.read_text(encoding="utf-8"))["mcpServers"])

        # 非 custom 客户端拒绝 --skill-path / --mcp-config
        with self.assertRaises(ValueError):
            setup_client.run_setup(self.root, clients=["codex"], home=self.home, skill_path=custom_skill)

    def test_toml_edits_only_managed_values_and_preserves_crlf_bytes(self) -> None:
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        original = (
            '# 现有配置\r\n'
            'basic = """first line \\  \r\n'
            '[mcp_servers.collab]\r\n'
            'args = [false]\r\n'
            'ends with a quote""""\r\n'
            "literal = '''\r\n"
            '[mcp_servers.collab]\r\n'
            "command = 'fake'\r\n"
            "ends with a quote''''\r\n"
            '["foo[bar]"] # quoted header\r\n'
            'keep = "untouched"\r\n'
            '[mcp_servers."a[b]"]\r\n'
            'command = "untouched"\r\n'
            '[ "mcp_servers" . "c\\u006fllab" ] # managed table\r\n'
            '  "comm\\u0061nd" = "old"  # command comment\r\n'
            "args = [\r\n  'old',\r\n] # args comment\r\n"
            'env = { PLUGIN = "custom" }\r\n'
            'timeout = 6\r\n'
            'disabled = true\r\n'
            '[[mcp_servers.collab.hooks]] # nested array table\r\n'
            "command = 'preserve hook'\r\n"
            '[mcp_servers.collab.extra.env]\r\n'
            'TOKEN_NAME = "preserve me"\r\n'
            '[[other.entries]] # unrelated array table\r\n'
            "entry = 'keep'\r\n"
            '# final comment without newline'
        )
        path.write_bytes(original.encode())
        report = setup_client.run_setup(self.root, clients=["codex"], home=self.home, mode="mcp", apply=True)
        snippet = report["targets"][0]["mcp_snippet"]["toml"]
        command, args = (line.split(" = ", 1)[1] for line in snippet.splitlines()[1:])
        expected = original.replace('"old"  # command comment', f'{command}  # command comment')
        expected = expected.replace("[\r\n  'old',\r\n] # args comment", f"{args} # args comment")
        self.assertEqual(path.read_bytes(), expected.encode())
        second = setup_client.run_setup(self.root, clients=["codex"], home=self.home, mode="mcp", apply=True)
        self.assertEqual(second["targets"][0]["actions"][0]["status"], "unchanged")
        setup_client.run_setup(self.root, clients=["codex"], home=self.home, mode="mcp", apply=True, remove=True)
        removed = path.read_bytes()
        start = original.index('[ "mcp_servers"')
        end = original.index('[[other.entries]]')
        self.assertEqual(removed, (original[:start] + original[end:]).encode())

    def test_toml_inserts_missing_fields_without_rewriting_user_config(self) -> None:
        entry = {"command": "/a b/collab", "args": ["--root", "/root path"]}
        cases = (
            (
                '[mcp_servers.collab.env]\nKEY = "value"\n',
                '[mcp_servers.collab]\ncommand = "/a b/collab"\nargs = ["--root", "/root path"]\n',
            ),
            (
                'mcp_servers.collab.env.KEY = "value"\n',
                'mcp_servers.collab.command = "/a b/collab"\nmcp_servers.collab.args = ["--root", "/root path"]\n',
            ),
            (
                '[mcp_servers.collab] # eof',
                '\ncommand = "/a b/collab"\nargs = ["--root", "/root path"]\n',
            ),
        )
        for before, added in cases:
            with self.subTest(before=before):
                self.assertEqual(setup_client.upsert_toml_mcp_server(before, "collab", entry), (before + added, True))
        inline = 'mcp_servers = { other = {}, collab = { env = { X = "y" }, command = "old" } }\n'
        updated, _ = setup_client.upsert_toml_mcp_server(inline, "collab", entry)
        self.assertEqual(updated, inline.replace('"old"', '"/a b/collab", args = ["--root", "/root path"]'))
        self.assertEqual(
            setup_client.remove_toml_mcp_server(updated, "collab"),
            ('mcp_servers = { other = {} }\n', True),
        )

    def test_json_updates_only_managed_fields_and_rejects_ambiguous_config(self) -> None:
        old = {"command": "old", "args": [], "env": {"X": "y"}, "timeout": 7, "disabled": True}
        entry = {"command": "new", "args": ["new"]}
        updated, changed = setup_client.upsert_json_mcp_server(json.dumps({"mcpServers": {"collab": old}}), "collab", entry)
        self.assertTrue(changed)
        self.assertEqual(json.loads(updated)["mcpServers"]["collab"], {**old, **entry})
        self.assertEqual(setup_client.upsert_json_mcp_server(updated, "collab", entry), (updated, False))
        invalid = (
            '{"mcpServers": null}', '{"mcpServers": []}', '{"x": 1, "x": 2}',
            '{"mcpServers": {"collab": {"env": {"X": 1, "X": 2}}}}',
            '{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}', '{"x": 1e400}',
        )
        for config in invalid:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    setup_client.upsert_json_mcp_server(config, "collab", entry)
                with self.assertRaises(ValueError):
                    setup_client.remove_json_mcp_server(config, "collab")
        with self.assertRaises(ValueError):
            setup_client.upsert_json_mcp_server('{"mcpServers": {"collab": null}}', "collab", entry)

    def test_owned_skill_required_for_removal_and_preflight_preserves_other_client(self) -> None:
        setup_client.run_setup(self.root, clients=["agy", "cursor"], home=self.home, apply=True)
        handwritten = self.home / ".cursor/skills/collab/SKILL.md"
        handwritten.write_text("# My own Skill\n", encoding="utf-8")
        before = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaisesRegex(ValueError, "归属标记"):
                setup_client.run_setup(self.root, clients=["agy", "cursor"], home=self.home, apply=apply, remove=True)
            self.assertEqual({p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}, before)

    def test_invalid_last_client_leaves_earlier_clients_and_directories_untouched(self) -> None:
        broken = self.home / ".codex/config.toml"
        broken.parent.mkdir()
        for config in ('[x]\nvalue = """unterminated', '[x]\nvalue = [1,', '[x]\nvalue=1\nvalue=2\n'):
            with self.subTest(config=config):
                broken.write_text(config, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "TOML"):
                    setup_client.run_setup(self.root, clients=["agy", "codex"], home=self.home, apply=True)
                self.assertEqual(set(self.home.rglob("*")), {broken.parent, broken})
                self.assertEqual(broken.read_text(encoding="utf-8"), config)

    def test_custom_targets_stay_under_home_after_resolving_symlinks(self) -> None:
        outside = self.base / "other"
        outside.mkdir()
        inside = self.home / "inside"
        inside.mkdir()
        (self.home / "out-link").symlink_to(outside, target_is_directory=True)
        (inside / "in-link").symlink_to(inside, target_is_directory=True)
        (inside / "file-link").symlink_to(outside / "not-yet-created")
        cases = (
            outside / "mcp.json", Path("../other/mcp.json"), Path("out-link/sub/mcp.json"),
            Path("inside/file-link"), self.home,
        )
        for target in cases:
            with self.subTest(target=target), self.assertRaises(ValueError):
                setup_client.run_setup(self.root, clients=["custom"], mode="mcp", home=self.home, mcp_config=target)
        with self.assertRaises(ValueError):
            setup_client.run_setup(
                self.root, clients=["custom"], mode="skill", home=self.home, apply=True,
                skill_path=Path("inside/SKILL.md"), mcp_config=outside / "mcp.json",
            )
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((inside / "SKILL.md").exists())
        setup_client.run_setup(
            self.root, clients=["custom"], mode="mcp", home=self.home, apply=True,
            mcp_config=Path("inside/in-link/mcp.json"),
        )
        self.assertIn("collab", json.loads((inside / "mcp.json").read_text())["mcpServers"])

    def test_parent_swapped_after_preflight_cannot_redirect_write(self) -> None:
        cursor = self.home / ".cursor"
        cursor.mkdir()
        cfg = cursor / "mcp.json"
        cfg.write_bytes(b'{"mcpServers":{}}')
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / cfg.name
        sentinel.write_bytes(b"outside")
        original_apply = setup_client._SetupFiles.apply

        def swap_and_apply(files, changes):
            cursor.rename(self.home / ".moved")
            cursor.symlink_to(outside, target_is_directory=True)
            original_apply(files, changes)

        with patch.object(setup_client._SetupFiles, "apply", swap_and_apply):
            with self.assertRaisesRegex(ValueError, "符号链接"):
                setup_client.run_setup(self.root, clients=["agy", "cursor"], home=self.home, apply=True)
        self.assertEqual(sentinel.read_bytes(), b"outside")
        self.assertEqual((self.home / ".moved/mcp.json").read_bytes(), b'{"mcpServers":{}}')
        self.assertFalse((self.home / ".gemini").exists())

    def test_late_publish_failure_restores_earlier_changes(self) -> None:
        cursor = self.home / ".cursor/mcp.json"
        cursor.parent.mkdir()
        cursor.write_bytes(b'{"mcpServers":{}}')
        skill = self.home / ".gemini/config/skills/collab/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"existing skill\r\n")
        before = {p: p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}
        original_replace = os.replace

        def fail_cursor(src, dst, **kwargs):
            if dst == "mcp.json":
                raise OSError("synthetic publication failure")
            return original_replace(src, dst, **kwargs)

        with patch.object(setup_client.os, "replace", fail_cursor):
            with self.assertRaisesRegex(OSError, "synthetic publication failure"):
                setup_client.run_setup(self.root, clients=["agy", "cursor"], home=self.home, apply=True)
        self.assertEqual({p: p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}, before)

    def test_cli_dry_run_honors_explicit_root_and_has_no_lock_side_effects(self) -> None:
        future = self.base / "missing parent/workspace"
        env = dict(os.environ, COLLAB_ROOT=str(self.root), PYTHONPATH=str(self._repo / "src"))
        cli_args = [sys.executable, "-m", "collab", "setup", "--client", "codex", "--home", str(self.home), "--json"]
        for options, expected in (([], self.root), (["--root", str(future)], future)):
            proc = subprocess.run(cli_args + options, cwd=self.base, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["workspace_root"], str(expected))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(future.parent.exists())
        self.assertEqual(list(self.home.iterdir()), [])

        bad = self.base / "file"
        bad.touch()
        env["COLLAB_ROOT"] = str(bad)
        proc = subprocess.run(cli_args + ["--root", str(self.root)], cwd=self.base, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for options in ([], ["--root", str(bad)], ["--root", str(bad / "child")]):
            proc = subprocess.run(cli_args + options, cwd=self.base, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("协作目录", proc.stderr)

    def test_schema_workspace_fallback_does_not_create_directories(self) -> None:
        self.assertEqual(schema.DEFAULT_WORKSPACE, self._repo)
        self.assertTrue(schema._SOURCE_CHECKOUT)
        with patch.object(schema, "DEFAULT_WORKSPACE", self.base / "unavailable"), patch.dict(
            os.environ, {"HOME": str(self.home), "COLLAB_ROOT": ""},
        ):
            self.assertEqual(schema.workspace_root(), self.home / ".local/share/collab/workspace")
        with patch.object(schema, "_SOURCE_CHECKOUT", False), patch.object(
            schema, "DEFAULT_WORKSPACE", schema._PKG_PARENT
        ), patch.dict(os.environ, {"HOME": str(self.home), "COLLAB_ROOT": ""}):
            self.assertEqual(schema.workspace_root(), self.home / ".local/share/collab/workspace")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_relative_cli_and_workspace_with_spaces_are_quoted(self) -> None:
        root = self.base / "team's workspace"
        launcher = self.base / "my cli"
        launcher.touch(mode=0o755)
        env = dict(os.environ, PYTHONPATH=str(self._repo / "src"))
        proc = subprocess.run(
            [sys.executable, "-m", "collab", "setup", "--client", "cursor", "--apply", "--home", str(self.home),
             "--root", root.name, "--cli-path", "./my cli", "--json"],
            cwd=self.base, env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cfg = json.loads((self.home / ".cursor/mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["mcpServers"]["collab"], {
            "command": str(launcher), "args": ["mcp", "--root", str(root), "--agent", "cursor-cli"],
        })
        skill = (self.home / ".cursor/skills/collab/SKILL.md").read_text(encoding="utf-8")
        guide = next(command for command in skill.split("`") if command.endswith(" guide"))
        self.assertEqual(shlex.split(guide), [f"COLLAB_ROOT={root}", str(launcher), "guide"])
        self.assertFalse(root.exists())

    def test_setup_identity_confirmation_registry_status_and_shared_warning(self) -> None:
        from collab import registry

        # 1) antigravity 默认锁定 agy，不发共享配置警告
        r_agy = setup_client.run_setup(self.root, clients=["antigravity"], home=self.home, apply=False)
        t_agy = r_agy["targets"][0]
        agy_args = t_agy["mcp_snippet"]["mcpServers"]["collab"]["args"]
        self.assertEqual(t_agy["agent"], "agy")
        self.assertEqual(t_agy["identity_mode"], "locked")
        self.assertIsNone(t_agy["shared_config_warning"])
        self.assertIn("--agent", agy_args)
        self.assertEqual(agy_args[agy_args.index("--agent") + 1], "agy")
        rendered_agy = setup_client.format_setup_report(r_agy)
        self.assertIn("已确认绑定身份: agy", rendered_agy)

        # 2) generic 默认共享模式：无 --agent，也无 shared_config_warning
        r_shared = setup_client.run_setup(self.root, clients=["generic"], home=self.home, apply=False)
        t_shared = r_shared["targets"][0]
        self.assertIsNone(t_shared["agent"])
        self.assertEqual(t_shared["identity_mode"], "shared")
        self.assertIsNone(t_shared["agent_registry_status"])
        self.assertIsNone(t_shared["shared_config_warning"])
        self.assertNotIn("--agent", t_shared["mcp_snippet"]["mcpServers"]["collab"]["args"])
        rendered_shared = setup_client.format_setup_report(r_shared)
        self.assertIn("共享受限模式", rendered_shared)

        # 3) 未初始化工作区：只读检查，不产生副作用
        r_uninit = setup_client.run_setup(self.root, clients=["codex"], home=self.home, apply=False)
        self.assertEqual(r_uninit["targets"][0]["identity_mode"], "locked")
        self.assertEqual(r_uninit["targets"][0]["agent_registry_status"], "workspace_uninitialized")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("尚未初始化 agents.json", setup_client.format_setup_report(r_uninit))

        # 4) 共享配置上显式 --agent 仍确认身份并发出 shared_config_warning（generic）
        registry.read(self.root)
        r_agy_locked = setup_client.run_setup(
            self.root, clients=["generic"], agent="agy", home=self.home, apply=False,
        )
        t_locked = r_agy_locked["targets"][0]
        self.assertEqual(t_locked["identity_mode"], "locked")
        self.assertEqual(t_locked["agent_registry_status"], "registered_enabled")
        self.assertTrue(t_locked["shared_config_warning"])
        rendered_locked = setup_client.format_setup_report(r_agy_locked)
        self.assertIn("已确认绑定身份: agy", rendered_locked)
        self.assertIn("已注册且启用", rendered_locked)
        self.assertIn("共用", rendered_locked)

        # 5) 停用与未注册身份的状态检测
        registry.set_enabled(self.root, "codex", False)
        r_dis = setup_client.run_setup(self.root, clients=["codex"], home=self.home, apply=False)
        self.assertEqual(r_dis["targets"][0]["agent_registry_status"], "registered_disabled")
        r_ghost = setup_client.run_setup(
            self.root, clients=["codex"], agent="missing-bot", home=self.home, apply=False,
        )
        self.assertEqual(r_ghost["targets"][0]["agent_registry_status"], "unregistered")
        self.assertIn("未在 agents.json 注册", setup_client.format_setup_report(r_ghost))

    def test_per_client_wait_profiles_and_explicit_overrides(self) -> None:
        r_default = setup_client.run_setup(self.root, clients=["antigravity", "codex"], home=self.home, apply=False)
        agy_t, codex_t = r_default["targets"]
        self.assertEqual(agy_t["wait_budget"], {"default_wait_sec": 45.0, "max_wait_sec": 50.0})
        self.assertIsNone(codex_t["wait_budget"])
        self.assertIn("--default-wait-sec", agy_t["mcp_snippet"]["mcpServers"]["collab"]["args"])
        self.assertNotIn("--default-wait-sec", codex_t["mcp_snippet"]["toml"])

        # Explicit overrides work and invalid default > max fails loudly
        r_override = setup_client.run_setup(
            self.root, clients=["codex"], home=self.home, default_wait_sec=90, max_wait_sec=180, apply=False,
        )
        self.assertEqual(r_override["targets"][0]["wait_budget"], {"default_wait_sec": 90.0, "max_wait_sec": 180.0})
        self.assertIn("--default-wait-sec", r_override["targets"][0]["mcp_snippet"]["toml"])
        self.assertIn("--max-wait-sec", r_override["targets"][0]["mcp_snippet"]["toml"])

        with self.assertRaises(ValueError):
            setup_client.run_setup(
                self.root, clients=["codex"], home=self.home, default_wait_sec=100, max_wait_sec=50, apply=False,
            )


if __name__ == "__main__":
    unittest.main()
