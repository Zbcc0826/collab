"""collab setup 单元测试与端到端隔离 CLI 测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from collab import setup_client


class SetupClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[1]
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
            agy_data["mcpServers"]["collab"]["args"][-5:],
            ["mcp", "--root", str(self.root.resolve()), "--agent", "agy"],
        )

        agy_skill = self.home / ".gemini/config/skills/collab/SKILL.md"
        skill_text = agy_skill.read_text(encoding="utf-8")
        self.assertTrue(skill_text.startswith("---\nname: collab\n"))
        self.assertIn(str(self.root.resolve()), skill_text)
        self.assertIn("`agy`", skill_text)

        # 2. Idempotent second run -> unchanged
        r_agy_2 = setup_client.run_setup(self.root, clients=["antigravity"], home=self.home, apply=True)
        statuses_2 = {a["kind"]: a["status"] for a in r_agy_2["targets"][0]["actions"]}
        self.assertEqual(statuses_2, {"skill": "unchanged", "mcp": "unchanged"})

        # 3. Cursor applies cleanly without clobbering codegraph
        setup_client.run_setup(self.root, clients=["cursor-cli"], home=self.home, apply=True)
        cur_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
        self.assertIn("codegraph", cur_data["mcpServers"])
        self.assertEqual(cur_data["mcpServers"]["collab"]["args"][-1], "cursor-cli")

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

        # Reject symlink target files
        outside = self.base / "outside.md"
        outside.write_text("do not touch", encoding="utf-8")
        sym_skill = self.home / ".agents/skills/collab/SKILL.md"
        sym_skill.parent.mkdir(parents=True, exist_ok=True)
        sym_skill.symlink_to(outside)
        with self.assertRaises(ValueError):
            setup_client.run_setup(self.root, clients=["generic"], home=self.home, apply=True)
        self.assertEqual(outside.read_text(encoding="utf-8"), "do not touch")

    def test_cli_subprocess_setup_json_and_generic_client(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self._repo)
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


if __name__ == "__main__":
    unittest.main()
