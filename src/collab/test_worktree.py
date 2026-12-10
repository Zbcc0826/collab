"""Temporary repositories and fake runners for worktree isolation."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from collab import adapters, cli, mail, mcp_server, projects, registry, runners, schema, worktrees


class WorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {
            "COLLAB_ROOT": str(self.root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        registry.register(self.root, registry.record("test-sender", "Ts"))
        registry.register(self.root, registry.record("test-worker", "Tw"))
        script = self.root / "fixture_runner.py"
        script.write_text("raise AssertionError('Runner must be mocked')\n", encoding="utf-8")
        adapters.register_runner(self.root, "fixture-cli", [sys.executable, str(script), "{input_path}"])

    def git(self, cwd: Path, *args: str) -> str:
        result = worktrees._run_git(cwd, list(args))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_repo(self, *, commit: bool = True) -> Path:
        repo = self.root / "source"
        repo.mkdir()
        self.git(repo, "init", "--template=", "--", ".")
        if commit:
            (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
            self.commit(repo, "initial", "tracked.txt")
        return repo

    def commit(self, cwd: Path, subject: str, *paths: str) -> str:
        self.git(cwd, "add", "--", *paths)
        self.git(cwd, "-c", "user.name=Test Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", subject, "--")
        return self.git(cwd, "rev-parse", "--verify", "--end-of-options", "HEAD")

    def command(self, *args: str, expected_code: int = 0) -> str:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, expected_code, err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def post(self, cwd: Path, *flags: str, prompt: str = "edit", expected_code: int = 0) -> str:
        output = self.command(
            "post", "call", "--from", "test-sender", "--to", "test-worker", "--subject", "fixture call",
            "--cli", "fixture-cli", "--cwd", str(cwd), "--prompt", prompt, "--force", *flags,
            expected_code=expected_code,
        )
        return output.splitlines()[0] if expected_code == 0 else output

    @staticmethod
    def edit(argv: list[str], *, cwd: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        text = Path(argv[-1]).read_text(encoding="utf-8")
        (Path(cwd) / "tracked.txt").write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "finished", "")

    def test_base_ref_validation(self) -> None:
        for ref in (None, ""):
            self.assertIsNone(worktrees.validate_base_ref(ref))
        for ref in ("HEAD", "refs/heads/topic", "HEAD~2^", "@", "a-b_c.d"):
            self.assertEqual(worktrees.validate_base_ref(f" {ref} "), ref)
        for ref in (False, 1, [], " ", "x" * 121, "--help", "a..b", "a//b", "test.lock", "a/", "a@{1}", "a;b", "a b"):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "无效的 worktree_base"):
                worktrees.validate_base_ref(ref)

    def test_post_rejects_invalid_git_context_and_cli_options(self) -> None:
        non_git = self.root / "plain"
        non_git.mkdir()
        self.assertIn("cwd 必须位于 Git 仓库内", self.post(non_git, "--worktree", expected_code=2))
        unborn = self.init_repo(commit=False)
        self.assertIn("无法解析 Git 基准提交：HEAD", self.post(unborn, "--worktree", expected_code=2))
        (unborn / "tracked.txt").touch()
        self.commit(unborn, "initial", "tracked.txt")
        self.assertIn("无效的 worktree_base", self.post(unborn, "--worktree", "--worktree-base=a..b", expected_code=2))
        self.assertIn("无法解析 Git 基准提交", self.post(unborn, "--worktree", "--worktree-base=absent", expected_code=2))
        self.assertIn("必须同时启用 worktree", self.post(unborn, "--worktree-base=HEAD", expected_code=2))
        for channel in ("none", "api"):
            with self.subTest(channel=channel):
                self.assertIn("不能使用 --worktree", self.post(unborn, "--cli", channel, "--worktree", expected_code=2))
        with self.assertRaisesRegex(ValueError, "不能使用 --worktree"):
            schema.validate_call({"cli": None, "worktree": True})
        with self.assertRaisesRegex(ValueError, "worktree 必须是布尔值"):
            schema.validate_call({"cli": "fixture-cli", "worktree": 1})
        self.assertEqual(schema.list_messages(self.root, kind="call"), [])

    def test_runner_uses_worktree_and_persists_metadata_and_report(self) -> None:
        repo = self.init_repo()
        base = self.git(repo, "rev-parse", "--verify", "--end-of-options", "HEAD")
        call_id = self.post(repo, "--worktree")
        _, posted = schema.find_message(self.root, call_id)
        self.assertTrue(posted["call"]["worktree"])
        self.assertNotIn("worktree", posted)

        def edit_and_check(argv: list[str], *, cwd: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            _, running = schema.find_message(self.root, call_id)
            self.assertEqual(running["status"], "running")
            self.assertEqual(running["call"]["cwd"], str(repo))
            self.assertEqual(running["worktree"], running["runs"][0]["worktree"])
            self.assertEqual(running["worktree"]["effective_cwd"], cwd)
            self.assertFalse(running["worktree"]["dirty"])
            return self.edit(argv, cwd=cwd, **kwargs)

        result = runners.run_saved(self.root, call_id, runner=edit_and_check)
        run = result["runs"][0]
        meta = result["worktree"]
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["call"]["cwd"], str(repo))
        self.assertEqual(run["worktree"], meta)
        self.assertEqual(meta["status"], "active")
        wt_path = self.root / "projects" / "default" / "worktrees" / call_id / run["run_id"]
        self.assertEqual(meta["path"], str(wt_path))
        short = [re.sub(r"[^a-z0-9]", "", value.lower())[-8:] for value in (call_id, run["run_id"])]
        self.assertEqual(meta["branch"], "collab/" + "-".join(short))
        self.assertEqual(self.git(wt_path, "symbolic-ref", "--short", "--", "HEAD"), meta["branch"])
        self.assertEqual(meta["base_commit"], base)
        self.assertEqual(meta["head_commit"], base)
        self.assertTrue(meta["dirty"])
        self.assertEqual(meta["changed_files"], 1)
        self.assertEqual(meta["commits_ahead"], 0)
        self.assertEqual((wt_path / "tracked.txt").read_text(encoding="utf-8"), "edit\n")
        self.assertEqual((repo / "tracked.txt").read_text(encoding="utf-8"), "original\n")
        self.assertEqual(self.git(repo, "status", "--porcelain=v1", "--"), "")
        summary = f"finished [worktree: {meta['branch']}, changed=1, ahead=0]"
        self.assertEqual(run["summary"], summary)
        _, report = schema.find_message(self.root, run["report_id"])
        self.assertEqual(report["report"]["summary"], summary)
        log = runners.read_runner_log(self.root, run["runner_log_path"])
        self.assertIn('"event": "worktree_created"', log)
        self.assertIn(f"branch={meta['branch']} path={wt_path}", log)

    def test_nested_cwd_and_fallback_at_older_base(self) -> None:
        repo = self.init_repo()
        sub = repo / "sub"
        sub.mkdir()
        (sub / "tracked.txt").write_text("nested\n", encoding="utf-8")
        self.commit(repo, "add subdirectory", "sub/tracked.txt")
        nested = runners.run_saved(self.root, self.post(sub, "--worktree"), runner=self.edit)
        meta = nested["worktree"]
        self.assertEqual(nested["call"]["cwd"], str(sub))
        self.assertEqual(meta["rel_subdir"], "sub")
        self.assertEqual(meta["effective_cwd"], str(Path(meta["path"]) / "sub"))
        self.assertEqual((Path(meta["effective_cwd"]) / "tracked.txt").read_text(encoding="utf-8"), "edit\n")
        self.assertEqual((sub / "tracked.txt").read_text(encoding="utf-8"), "nested\n")

        old = runners.run_saved(self.root, self.post(sub, "--worktree", "--worktree-base=HEAD~1"), runner=self.edit)
        meta = old["worktree"]
        self.assertEqual(meta["base_ref"], "HEAD~1")
        self.assertEqual(meta["base_commit"], self.git(repo, "rev-parse", "--verify", "--end-of-options", "HEAD~1"))
        self.assertEqual(meta["effective_cwd"], meta["path"])

    def test_parallel_calls_edit_same_file_independently(self) -> None:
        repo = self.init_repo()
        calls = [self.post(repo, "--worktree", prompt=prompt) for prompt in ("first", "second")]
        barrier = threading.Barrier(2)

        def parallel_edit(argv: list[str], *, cwd: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=10)
            result = self.edit(argv, cwd=cwd, **kwargs)
            barrier.wait(timeout=10)
            self.assertEqual((Path(cwd) / "tracked.txt").read_text(encoding="utf-8"), Path(argv[-1]).read_text(encoding="utf-8"))
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(runners.run_saved, self.root, call, runner=parallel_edit, no_feedback=True) for call in calls]
            first, second = [future.result(timeout=20) for future in futures]
        self.assertEqual([first["status"], second["status"]], ["done", "done"])
        self.assertNotEqual(first["worktree"]["path"], second["worktree"]["path"])
        self.assertNotEqual(first["worktree"]["branch"], second["worktree"]["branch"])
        self.assertEqual((repo / "tracked.txt").read_text(encoding="utf-8"), "original\n")

    def test_rerun_keeps_separate_worktrees_and_cli_selects_each_run(self) -> None:
        call_id = self.post(self.init_repo(), "--worktree")
        first = runners.run_saved(self.root, call_id, runner=self.edit)
        second = runners.run_saved(self.root, call_id, runner=self.edit, force=True)
        first_run, second_run = second["runs"]
        self.assertNotEqual(first_run["run_id"], second_run["run_id"])
        self.assertNotEqual(first_run["worktree"]["path"], second_run["worktree"]["path"])
        self.assertEqual(first_run["worktree"], first["worktree"])
        self.assertEqual(second_run["worktree"], second["worktree"])
        rows = json.loads(self.command("worktree", "list", "--project", "default", "--json"))
        self.assertEqual([row["run_id"] for row in rows], [first_run["run_id"], second_run["run_id"]])
        default_diff = json.loads(self.command("worktree", "diff", call_id, "--json"))
        self.assertEqual(default_diff["run_id"], second_run["run_id"])
        first_diff = json.loads(self.command("worktree", "diff", call_id, "--run-id", first_run["run_id"], "--json"))
        self.assertEqual(first_diff["path"], first_run["worktree"]["path"])
        self.command("worktree", "cleanup", call_id, "--run-id", first_run["run_id"], "--force")
        _, message = schema.find_message(self.root, call_id)
        self.assertEqual(message["runs"][0]["worktree"]["status"], "removed")
        self.assertEqual(message["worktree"], second["worktree"])
        self.assertTrue(Path(second["worktree"]["path"]).is_dir())

    def test_diff_and_cleanup_guard_dirty_unmerged_and_removed(self) -> None:
        repo = self.init_repo()
        call_id = self.post(repo, "--worktree", prompt="committed change")
        final = runners.run_saved(self.root, call_id, runner=self.edit)
        meta = final["worktree"]
        wt_path = Path(meta["path"])
        head = self.commit(wt_path, "isolated edit", "tracked.txt")
        marker = "example-value-" * 3
        (wt_path / "tracked.txt").write_text(f"committed change\n未提交\npassword={marker}\n", encoding="utf-8")
        (wt_path / "untracked.txt").touch()

        result = json.loads(self.command("worktree", "diff", call_id, "--json"))
        self.assertEqual(result["head_commit"], head)
        self.assertEqual(result["base_commit"], meta["base_commit"])
        self.assertEqual(result["commits_ahead"], 1)
        self.assertEqual(result["changed_files"], 2)
        self.assertTrue(result["dirty"])
        self.assertEqual(result["untracked_files"], ["untracked.txt"])
        self.assertIn("+committed change", result["diff"])
        self.assertIn("+未提交", result["diff"])
        self.assertIn("+password=***", result["diff"])
        self.assertNotIn(marker, result["diff"])
        first_non_ascii = result["diff"].index("未")
        max_bytes = len(result["diff"][:first_non_ascii].encode("utf-8")) + 1
        limited = json.loads(self.command("worktree", "diff", call_id, "--max-bytes", str(max_bytes), "--json"))
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["diff"], result["diff"][:first_non_ascii])

        self.assertIn("存在未提交改动", self.command("worktree", "cleanup", call_id, expected_code=2))
        (wt_path / "untracked.txt").unlink()
        (wt_path / "tracked.txt").write_text("committed change\n", encoding="utf-8")
        self.assertIn("分支仍有未合并提交", self.command("worktree", "cleanup", call_id, "--delete-branch", expected_code=2))
        (wt_path / "untracked.txt").touch()
        removed = json.loads(self.command("worktree", "cleanup", call_id, "--force", "--delete-branch", "--json"))
        self.assertEqual(removed["status"], "removed")
        self.assertTrue(removed["branch_deleted"])
        self.assertFalse(wt_path.exists())
        self.assertNotIn(meta["branch"], self.git(repo, "branch", "--list"))
        _, saved = schema.find_message(self.root, call_id)
        self.assertEqual(saved["worktree"], saved["runs"][0]["worktree"])
        self.assertEqual(saved["worktree"]["status"], "removed")
        self.assertFalse(saved["worktree"]["dirty"])
        self.assertTrue(saved["worktree"]["removed_at"])
        self.assertEqual(json.loads(self.command("worktree", "list", "--json"))[0]["status"], "removed")
        self.assertIn("已移除或不存在", self.command("worktree", "diff", call_id, expected_code=2))
        again = json.loads(self.command("worktree", "cleanup", call_id, "--delete-branch", "--json"))
        self.assertFalse(again["branch_deleted"])

    def test_cleanup_allows_a_merged_branch(self) -> None:
        repo = self.init_repo()
        call_id = self.post(repo, "--worktree")
        result = runners.run_saved(self.root, call_id, runner=self.edit)
        meta = result["worktree"]
        self.commit(Path(meta["path"]), "mergeable edit", "tracked.txt")
        self.git(repo, "merge", "--ff-only", "--", meta["branch"])
        removed = json.loads(self.command("worktree", "cleanup", call_id, "--delete-branch", "--json"))
        self.assertTrue(removed["branch_deleted"])

    def test_cleanup_refuses_running_call_and_cancelled_run_keeps_changes(self) -> None:
        call_id = self.post(self.init_repo(), "--worktree")

        def edit_and_cancel(argv: list[str], *, cwd: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.assertIn("运行中的工单", self.command("worktree", "cleanup", call_id, "--force", expected_code=2))
            result = self.edit(argv, cwd=cwd, **kwargs)
            self.assertEqual(runners.cancel_call(self.root, call_id)["status"], "cancelling")
            return result

        result = runners.run_saved(self.root, call_id, runner=edit_and_cancel)
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(result["worktree"]["dirty"])
        self.assertEqual(result["worktree"], result["runs"][0]["worktree"])
        self.assertIn("changed=1, ahead=0", result["runs"][0]["summary"])

    def test_runner_exception_preserves_worktree_state(self) -> None:
        call_id = self.post(self.init_repo(), "--worktree")

        def edit_and_fail(argv: list[str], *, cwd: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.edit(argv, cwd=cwd, **kwargs)
            raise RuntimeError("fixture runner failed")

        with self.assertRaisesRegex(RuntimeError, "fixture runner failed"):
            runners.run_saved(self.root, call_id, runner=edit_and_fail)
        _, saved = schema.find_message(self.root, call_id)
        self.assertEqual(saved["status"], "error")
        self.assertTrue(saved["worktree"]["dirty"])
        self.assertEqual(saved["worktree"], saved["runs"][0]["worktree"])
        self.assertIn("changed=1, ahead=0", saved["runs"][0]["summary"])

    def test_diff_and_cleanup_reject_symlinked_worktree(self) -> None:
        call_id = self.post(self.init_repo(), "--worktree")
        result = runners.run_saved(self.root, call_id, runner=self.edit)
        real_path = Path(result["worktree"]["path"])
        link = real_path.with_name("link")
        link.symlink_to(real_path, target_is_directory=True)
        path, message = schema.find_message(self.root, call_id)
        message["runs"][0]["worktree"]["path"] = str(link)
        schema.write_message(path, message)
        self.assertIn("路径不能经过符号链接", self.command("worktree", "diff", call_id, expected_code=2))
        self.assertIn("路径不能经过符号链接", self.command("worktree", "cleanup", call_id, "--force", expected_code=2))
        self.assertTrue(real_path.is_dir())

    def test_mcp_posts_worktree_with_exactly_fourteen_tools(self) -> None:
        repo = self.init_repo()
        server = mcp_server.CollabMCPServer(self.root, default_agent="test-sender")
        definitions = server.tool_definitions()
        # 工具数目与 MCP_TOOL_COUNT 对齐，并覆盖新增 memory 工具可见性
        self.assertEqual(len(definitions), mcp_server.MCP_TOOL_COUNT)
        names = [tool["name"] for tool in definitions]
        self.assertIn("collab_memory_record", names)
        self.assertIn("collab_memory_resolve", names)
        post_tool = next(tool for tool in definitions if tool["name"] == "collab_post_call")
        props = post_tool["inputSchema"]["properties"]
        self.assertEqual(props["worktree"]["type"], "boolean")
        self.assertEqual(props["worktree_base"]["type"], "string")
        args = {"to": "test-worker", "cli": "fixture-cli", "subject": "fixture call", "prompt": "edit", "cwd": str(repo)}
        result = server.call_tool("collab_post_call", dict(args, worktree=True, worktree_base="HEAD"))
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertIs(payload["worktree"], True)
        _, saved = schema.find_message(self.root, payload["id"])
        self.assertIs(saved["call"]["worktree"], True)
        self.assertEqual(saved["call"]["worktree_base"], "HEAD")

        regular = server.call_tool("collab_post_call", dict(args, worktree=False))
        self.assertFalse(regular["isError"], regular)
        self.assertIs(regular["structuredContent"]["worktree"], False)
        self.assertNotIn("worktree", regular["structuredContent"]["call"])
        self.assertNotIn("worktree_base", regular["structuredContent"]["call"])

    def test_context_projects_worktree_only_for_readable_calls(self) -> None:
        repo = self.init_repo()
        registry.register(self.root, registry.record("test-observer", "Ob"))
        projects.add_collaborators(self.root, "default", ["test-observer"])
        public_id = self.post(repo, "--worktree", "--worktree-base", "HEAD")
        private_id = self.post(repo, "--worktree", "--visibility", "participants")
        pending = mail.build_context(self.root, "default", "test-observer", thread_id=public_id)
        self.assertEqual(pending["timeline"][0]["worktree"], {
            "enabled": True, "status": "pending", "base_ref": "HEAD",
        })
        public = runners.run_saved(self.root, public_id, runner=self.edit)
        private = runners.run_saved(self.root, private_id, runner=self.edit)

        with patch.object(worktrees, "_run_git") as git:
            context = mail.build_context(
                self.root, "default", "test-observer", kind="call",
                load_ids=[public_id], enforce_visibility=True,
            )
            with self.assertRaises(PermissionError):
                mail.build_context(
                    self.root, "default", "test-observer", load_ids=[private_id], enforce_visibility=True,
                )
        git.assert_not_called()
        rows = {row["id"]: row for row in context["timeline"]}
        timeline_meta = rows[public_id]["worktree"]
        self.assertEqual(timeline_meta, {
            "enabled": True, "branch": public["worktree"]["branch"], "base_ref": "HEAD",
            "status": "active", "dirty": True, "changed_files": 1, "commits_ahead": 0,
        })
        self.assertNotIn(str(self.root), json.dumps(timeline_meta))
        self.assertTrue(rows[private_id]["redacted"])
        self.assertNotIn("worktree", rows[private_id])
        self.assertNotIn(private["worktree"]["branch"], json.dumps(context))
        loaded = context["loaded"][0]["worktree"]
        for key in ("path", "effective_cwd", "base_commit", "head_commit"):
            self.assertEqual(loaded[key], public["worktree"][key])

    def test_summary_shows_public_worktree_tags_and_rebuilds_old_cache(self) -> None:
        repo = self.init_repo()
        public_id = self.post(repo, "--worktree")
        private_id = self.post(repo, "--worktree", "--visibility", "participants")
        manual_id = self.post(repo, "--worktree", "--dispatch-mode", "manual")
        public = runners.run_saved(self.root, public_id, runner=self.edit, managed=True)
        private = runners.run_saved(self.root, private_id, runner=self.edit, managed=True)
        public_branch = public["worktree"]["branch"]
        private_branch = private["worktree"]["branch"]
        summary = projects.read_project_summary(self.root, "default")
        self.assertIn(f"[wt={public_branch}, changed=1, ahead=0]", summary["text"])
        self.assertNotIn(private_branch, summary["text"])
        manual_line = next(line for line in summary["text"].splitlines() if "手动·待推进" in line)
        self.assertIn(manual_id, manual_line)
        self.assertIn("[worktree]", manual_line)
        for line in summary["text"].splitlines():
            if private_id in line:
                self.assertNotIn("[wt=", line)
                self.assertNotIn("[worktree]", line)
                self.assertNotIn("changed=", line)
                self.assertNotIn("ahead=", line)

        marker = projects._SUMMARY_FORMAT_MARKER
        self.assertIn(marker, summary["text"])
        Path(summary["path"]).write_text(
            summary["text"].replace(marker, "<!-- collab summary format v3 -->"), encoding="utf-8",
        )
        rebuilt = projects.read_project_summary(self.root, "default")
        self.assertTrue(rebuilt["rebuilt"])
        self.assertIn(marker, rebuilt["text"])

        worktrees.cleanup_worktree(self.root, public_id, force=True)
        cleaned = projects.read_project_summary(self.root, "default", refresh=True)
        self.assertIn(f"[wt={public_branch}·已清理]", cleaned["text"])

    def test_guide_includes_worktree_commands_without_shell_comments(self) -> None:
        guide = adapters.build_guide(self.root)
        rendered = adapters.format_guide_text(guide)
        commands = {
            "post_call_worktree": "post call --from <your_id> --to <target_id> --project '<project_id>' --cli <cli_id> --worktree "
                                  "--subject '<标题>' --prompt '<任务内容>'",
            "worktree_list": "worktree list",
            "worktree_diff": "worktree diff <msg_id>",
            "worktree_cleanup": "worktree cleanup <msg_id>",
        }
        for name, args in commands.items():
            with self.subTest(name=name):
                command = guide["onboarding"][name]
                self.assertEqual(command, f"{guide['cli_path']} {args}")
                self.assertNotIn("#", command)
                self.assertIn(command, rendered)
