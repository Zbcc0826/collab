"""Checkpoint 11A coverage for inbox delivery, agent migrations and sandbox fallbacks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import adapters, availability, cli, mail, mcp_server, projects, registry, runners, schema, watch
from collab._test_http import socketpair_http
from collab.overlay import data as overlay_data
from collab.overlay import server as overlay_server


class Checkpoint11ACase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {
            "COLLAB_ROOT": str(self.root),
            "COLLAB_CODEX_PROBE": "0",
            "COLLAB_CODEX_SESSIONS_DIR": str(self.root / "missing-sessions"),
            "COLLAB_AGY_LIVE_QUOTA_DISABLE": "1",
        })
        env.start()
        self.addCleanup(env.stop)

    def run_cli(self, *argv: str, status: int = 0) -> str:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(cli.main(list(argv)), status, stderr.getvalue())
        return stdout.getvalue() if status == 0 else stderr.getvalue()

    def post(self, sender: str, recipient: str, *, project: str = "default") -> dict:
        return schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": sender, "to": recipient, "project": project,
            "subject": "Inbox task", "body": "Please read", "call": {},
        })

    def test_cli_posts_without_runner_and_renderers_handle_the_message(self) -> None:
        self.run_cli("agent", "register", "desktop", "--short", "D", "--join", "default", "--wake", "dispatch")
        post = ("post", "call", "--from", "agy", "--to", "desktop", "--subject", "Inbox task")
        for cli_args, content_args, body in (
            ((), ("--body", "Read from the inbox"), "Read from the inbox"),
            (("--cli", "none"), ("--prompt", "Managed prompt"), "Managed prompt"),
        ):
            with self.subTest(cli=cli_args):
                ident, saved_path = self.run_cli(*post, *cli_args, *content_args).splitlines()
                path = Path(saved_path)
                message = schema.load_message(path)
                call = message["call"]
                self.assertIsNone(call["cli"])
                self.assertEqual(call["dispatch_mode"], "manual")
                self.assertEqual(Path(call["input_path"]).read_text(), body + "\n")
                self.assertEqual(Path(call["output_path"]).parent, Path(call["input_path"]).parent)

                with patch.object(availability, "check_agent") as check_agent:
                    with self.assertRaisesRegex(ValueError, "未绑定可执行 CLI"):
                        runners.preclaim_run(self.root, ident)
                check_agent.assert_not_called()
                with self.assertRaisesRegex(ValueError, "未绑定可执行 CLI"):
                    runners.execute_call(call)
                self.assertFalse(path.with_suffix(".state.lock").exists())
                self.assertEqual(schema.load_message(path), message)

        for args, detail in (
            (("--dispatch-mode", "auto"), "仅支持 manual"),
            (("--dispatch-mode", "sync"), "仅支持 manual"),
            (("--sandbox", "read-only"), "执行器参数"),
            (("--mode", "plan"), "执行器参数"),
            (("--model", "model"), "执行器参数"),
        ):
            with self.subTest(args=args):
                self.assertIn(detail, self.run_cli(*post, "--body", "Do not post", *args, status=2))
        self.assertEqual(len(schema.list_messages(self.root, to="desktop")), 2)

        # Even an old or hand-edited message with auto dispatch must never run.
        message["call"]["dispatch_mode"] = "auto"
        schema.write_message(path, message)
        with patch.object(runners, "run_saved") as run:
            event = watch.watch_once(self.root, agent="desktop", dispatch=True)
        run.assert_not_called()
        self.assertEqual({row["reason"] for row in event["skipped"]}, {"no_runner"})
        loaded, = mail.build_context(self.root, "default", "desktop", load_ids=[ident])["loaded"]
        self.assertNotIn("cli", loaded)
        rendered = overlay_data.build_messages_payload(self.root, viewer="desktop")
        self.assertTrue(all(not entry.get("cli") for entry in rendered["messages"]))
        summary = projects.rebuild_project_summary(self.root, "default")["text"]
        self.assertIn("由收件人处理", summary)
        self.assertNotIn("collab run", summary)

    def test_mcp_posts_without_cli_and_degrades_on_denied_live_quota(self) -> None:
        server = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        base = {"to": "codex", "subject": "Inbox task", "prompt": "Read this"}
        original_is_dir = Path.is_dir
        denied = {self.root / "missing-sessions", Path.home() / ".codex" / "sessions"}

        def is_dir(path):
            if path in denied:
                raise PermissionError(path)
            return original_is_dir(path)

        with patch.object(Path, "is_dir", is_dir):
            self.assertEqual(availability.load_codex_live_quota(self.root / "missing-sessions"), {"available": False})
            with patch.dict(os.environ, {"COLLAB_CODEX_SESSIONS_DIR": ""}):
                self.assertEqual(availability.load_codex_live_quota(), {"available": False})
                guide = server.call_tool("collab_guide", {"include_models": False})
                self.assertFalse(guide["isError"], msg=guide)
                policy = guide["structuredContent"]["onboarding"]
                self.assertNotIn("--cli", policy["post_call_inbox"])
                for line in (
                    "runner register", "manual", "零 Token 双轨额度", "quota provider register",
                    "agent quota", "README.md", "<COLLAB_ROOT>/avatars/<agent-id>.png", "征求用户同意",
                ):
                    self.assertIn(line, guide["content"][0]["text"])
                for cli_arg in ({}, {"cli": "none"}, {"cli": ""}):
                    posted = server.call_tool("collab_post_call", {**base, **cli_arg})
                    self.assertFalse(posted["isError"], msg=posted)
                    call = posted["structuredContent"]["call"]
                    self.assertIsNone(call["cli"])
                    self.assertEqual(call["dispatch_mode"], "manual")

        for invalid in ({"dispatch_mode": "sync"}, {"sandbox": "read-only"}, {"mode": "plan"}, {"model": ""}):
            with self.subTest(invalid=invalid):
                posted = server.call_tool("collab_post_call", {**base, **invalid})
                self.assertTrue(posted["isError"], msg=posted)

    def test_runner_executable_path_spaces_keep_existing_validation(self) -> None:
        exe = "/Applications/Example Bot.app/Contents/MacOS/example"
        self.assertEqual(adapters.validate_argv([exe, "{prompt}"]), [exe, "{prompt}"])
        for argv in (
            [f" {exe}", "{prompt}"], [f"{exe} ", "{prompt}"], ["example bot", "{prompt}"],
            [f"{exe}\nfile", "{prompt}"], [f"{exe}\x00", "{prompt}"], [f"{exe}/../example", "{prompt}"],
            [f"{exe}/{{model}}", "{prompt}"], ["/Applications/Bot Tools/bash", "{prompt}"],
            ["/Applications/Bot Tools/python3", "-c", "{prompt}"], [exe, "--yolo=true", "{prompt}"],
        ):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                adapters.validate_argv(argv)

    def test_rename_migrates_messages_and_assets_and_saves_manifest(self) -> None:
        self.run_cli("agent", "register", "desktop", "--short", "D", "--name", "Desktop", "--join", "default")
        side = projects.create_project(self.root, "Shared Work", ["codex", "desktop"])["id"]
        data = projects._load(self.root)
        project = next(row for row in data["projects"] if row["id"] == side)
        project["collaborators"] = ["codex", "desktop", "new-desktop", "desktop"]
        before_project = list(project["collaborators"])
        projects._save(self.root, data)
        incoming = self.post("agy", "desktop")
        outgoing = self.post("desktop", "codex", project=side)
        for message in (incoming, outgoing):
            path = schema.message_path(self.root, message)
            message.update(runs=[{"acked_by": "desktop"}, {"acked_by": "codex"}], followup_acked_by="desktop")
            schema.write_message(path, message)
        old_paths = (
            "Agent_Description/desktop.md", "avatars/desktop.png", "avatars/desktop.webp",
            ".collab_quotas/desktop.json",
        )
        for name in old_paths:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(name)
        (self.root / ".collab_quotas/new-desktop.json").write_text("stale snapshot")
        availability.record_cooldown(self.root, "desktop", live_quota={"available": False})
        state_path = self.root / availability.STATE_FILENAME
        cooldown_before = json.loads(state_path.read_text())["cooldowns"]["desktop"]

        def mark(root, project_id):
            self.assertFalse(registry.holds_lock(root))

        with patch.object(schema, "mark_summary_dirty", side_effect=mark) as dirty:
            result = json.loads(self.run_cli(
                "agent", "rename", "desktop", "new-desktop", "--short", "ND", "--name", "New Desktop", "--json",
            ))
        self.assertEqual({call.args[1] for call in dirty.call_args_list}, {"default", side})
        self.assertEqual(set(result["migrated_messages"]), {incoming["id"], outgoing["id"]})
        self.assertEqual(set(result["updated_projects"]), {"default", side})
        self.assertEqual(result["moved_files"]["inbox/desktop"], "inbox/new-desktop")
        manifest_path = Path(result["backup_manifest"])
        self.assertEqual(manifest_path.parent, self.root / ".collab_migrations")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest["agent_before"]["display_name"], "Desktop")
        self.assertEqual(manifest["moved_files"], result["moved_files"])
        self.assertEqual(manifest["migrated_messages"], result["migrated_messages"])
        backed_up = {row["id"]: row["collaborators"] for row in manifest["affected_projects"]}
        self.assertEqual(backed_up[side], before_project)
        self.assertEqual(projects.get_project(self.root, side)["collaborators"], ["codex", "new-desktop"])
        agents = registry.read(self.root)
        self.assertNotIn("desktop", agents)
        self.assertEqual(agents["new-desktop"]["display_name"], "New Desktop")
        self.assertEqual(agents["new-desktop"]["short_name"], "ND")
        self.assertEqual(agents["new-desktop"]["cli_doc"], "Agent_Description/new-desktop.md")
        self.assertFalse((self.root / "inbox/desktop").exists())
        for original, key in ((incoming, "to"), (outgoing, "from")):
            path, message = schema.find_message(self.root, original["id"])
            self.assertEqual(path.name, original["id"] + ".json")
            self.assertEqual(message[key], "new-desktop")
            self.assertEqual(message["runs"], [{"acked_by": "new-desktop"}, {"acked_by": "codex"}])
            self.assertEqual(message["followup_acked_by"], "new-desktop")
        for name in old_paths:
            self.assertFalse((self.root / name).exists())
            self.assertEqual((self.root / result["moved_files"][name]).read_text(), name)
        self.assertEqual(json.loads(state_path.read_text())["cooldowns"], {"new-desktop": cooldown_before})

    def test_rename_rejects_inbox_collision_and_rolls_back_failed_move(self) -> None:
        self.run_cli("agent", "register", "desktop", "--short", "D", "--join", "default")
        message = self.post("agy", "desktop")
        paths = [self.root / "agents.json", self.root / "projects.json", schema.message_path(self.root, message)]
        before = {path: path.read_bytes() for path in paths}
        collision = self.root / "inbox/collision"
        collision.mkdir()
        with self.assertRaisesRegex(ValueError, "inbox/collision 已存在"):
            registry.rename_agent(self.root, "desktop", "collision")
        original_rename = Path.rename

        def fail_doc_move(path, target):
            if path == self.root / "Agent_Description/desktop.md":
                raise OSError("synthetic move failure")
            return original_rename(path, target)

        with patch.object(Path, "rename", fail_doc_move), self.assertRaisesRegex(OSError, "synthetic move failure"):
            registry.rename_agent(self.root, "desktop", "collision-free")
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertFalse((self.root / "inbox/collision-free").exists())
        self.assertEqual(list((self.root / ".collab_migrations").glob("*.json")), [])

    def test_rename_leaves_linked_doc_and_existing_avatar_and_waits_for_active_call(self) -> None:
        self.run_cli("agent", "register", "desktop", "--short", "D", "--join", "default")
        document = self.root / "Agent_Description/desktop.md"
        document.unlink()
        original = self.root / "original.md"
        original.write_text("shared document")
        document.symlink_to(original)
        avatars = self.root / "avatars"
        avatars.mkdir()
        (avatars / "desktop.png").write_bytes(b"source")
        (avatars / "reader.png").write_bytes(b"destination")

        _, saved_path = self.run_cli(
            "post", "call", "--from", "agy", "--to", "desktop",
            "--cli", "codex", "--subject", "Held call", "--body", "Never executed",
        ).splitlines()
        path = Path(saved_path)
        message = schema.load_message(path)
        claim = runners.preclaim_run(self.root, message["id"], force=True)
        with self.assertRaisesRegex(ValueError, "正在执行"):
            registry.rename_agent(self.root, "desktop", "reader")
        self.assertTrue(path.is_file())
        self.assertNotIn("reader", registry.read(self.root))
        schema.write_message(path, message)

        result = registry.rename_agent(self.root, "desktop", "reader")
        self.assertEqual(result["migrated_messages"], [claim["message"]["id"]])
        self.assertEqual(result["moved_files"], {"inbox/desktop": "inbox/reader"})
        self.assertTrue(document.is_symlink())
        self.assertEqual(original.read_text(), "shared document")
        self.assertEqual((avatars / "desktop.png").read_bytes(), b"source")
        self.assertEqual((avatars / "reader.png").read_bytes(), b"destination")

    def test_remove_blocks_history_and_last_project_member(self) -> None:
        self.run_cli("agent", "register", "desktop", "--short", "D", "--join", "default")
        self.post("desktop", "codex")
        error = self.run_cli("agent", "remove", "desktop", status=2)
        self.assertIn("历史留言", error)
        self.assertIn("collab agent disable desktop", error)
        self.assertIn("collab agent rename desktop", error)
        self.assertIn("desktop", registry.read(self.root))

        self.run_cli("agent", "register", "reader", "--short", "R")
        project = projects.create_project(self.root, "Solo project", ["reader"])
        with self.assertRaisesRegex(ValueError, project["id"]):
            registry.remove_agent(self.root, "reader")

        own_inbox = self.root / "inbox/reader/unknown.json"
        own_inbox.write_text("{}")
        with self.assertRaisesRegex(ValueError, "历史留言"):
            registry.remove_agent(self.root, "reader")

    def test_remove_cleans_empty_identity_and_cli_reports_mutations(self) -> None:
        self.assertIn("helper registered", self.run_cli("agent", "register", "helper", "--short", "H", "--join", "default"))
        self.assertIn("helper disabled", self.run_cli("agent", "disable", "helper"))
        self.assertIn("helper enabled", self.run_cli("agent", "enable", "helper"))
        self.assertIn("helper renamed to reader", self.run_cli("agent", "rename", "helper", "reader"))
        old_paths = [self.root / name for name in (
            "Agent_Description/reader.md", "avatars/reader.png", "avatars/reader.webp", ".collab_quotas/reader.json",
        )]
        for path in old_paths:
            path.parent.mkdir(exist_ok=True)
            path.write_text("asset")
        availability.record_cooldown(self.root, "reader", live_quota={"available": False})
        result = json.loads(self.run_cli("agent", "remove", "reader", "--json"))
        self.assertEqual(result["updated_projects"], ["default"])
        self.assertTrue(result["removed_cooldown"])
        self.assertTrue(all(not path.exists() for path in old_paths))
        self.assertFalse((self.root / "inbox/reader").exists())
        self.assertNotIn("reader", registry.read(self.root))
        self.assertNotIn("reader", projects.get_project(self.root, "default")["collaborators"])
        self.assertNotIn("reader", availability._load_state_unlocked(self.root)["cooldowns"])
        report = self.run_cli("project", "members", "default", "--remove", "--agent", "reader", "--agent", "codex")
        self.assertIn("removed=codex missing=reader remaining=", report)
        report = self.run_cli("project", "members", "default", "--remove", "--agent", "reader")
        self.assertIn("removed=none missing=reader remaining=", report)

    def test_overlay_status_checks_loopback_when_ps_is_blocked(self) -> None:
        pid, port = os.getpid(), 18973
        overlay_server._write_pid_file(self.root, pid, port)

        def check_status(workspace):
            with (
                socketpair_http(overlay_server.make_handler_class(workspace, quiet=True), port),
                patch.object(overlay_server.subprocess, "run", side_effect=PermissionError) as ps,
            ):
                status = self.run_cli("overlay", "status")
            self.assertEqual(ps.call_args.args[0][0], "/bin/ps")
            return status

        self.assertIn("collab-overlay running", check_status(self.root))
        self.assertIn("状态未知", check_status(self.root.parent))
