"""Real temporary repositories, no network, agent CLI, production data or user Git settings."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import registry, schema, workbench_trees as trees, worktrees


class WorkbenchTreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "collab"
        self.root.mkdir()
        self.repo = self.home / "source with spaces"
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(self.home), COLLAB_ROOT=str(self.root), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="")
        env_patch = patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.inbox = self.root / "inbox/test-worker"
        self.inbox.mkdir(parents=True)
        self.registration = self.root / "projects/default" / trees.REGISTRATION
        registry.write_json(self.root / "agents.json", [registry.record("test-worker", "Tw")])
        registry.write_json(self.root / "projects.json", {"v": 1, "projects": [
            {"id": "default", "cwd": str(self.repo)}, {"id": "other"},
        ]})

    def git(self, path, *args):
        return subprocess.run(["git", "-C", str(path), *args], stdout=subprocess.PIPE, text=True,
                              stderr=subprocess.PIPE, check=True, timeout=8).stdout.strip()

    def init(self, path=None, *, unborn=False):
        path = path or self.repo
        path.mkdir()
        self.git(path, "init", "--template=", "--", ".")
        self.git(path, "symbolic-ref", "HEAD", "refs/heads/main")
        if not unborn:
            self.commit(path, "original")

    def commit(self, path, text):
        (path / "tracked.txt").write_text(text + "\n", encoding="utf-8")
        self.git(path, "add", "--", "tracked.txt")
        self.git(path, "-c", "user.name=Tree Fixture", "-c", "user.email=tree@example.invalid", "commit", "-m", "fixture")
        return self.git(path, "rev-parse", "HEAD")

    def register(self, **extra):
        self.registration.parent.mkdir(parents=True, exist_ok=True)
        registry.write_json(self.registration, {"repo_root": str(self.repo), **extra})

    def post(self, *, ids=("run_00000001",), project="default", cid="fixture-1", source=None):
        repo = source or self.repo
        msg = dict(id=cid, kind="call", to="test-worker", project=project, subject="核对结果",
                   call={"worktree": True, "cwd": str(repo)}, runs=[], status="running", active_run_id=ids[-1])
        for rid in ids:
            wt = worktrees.create_worktree(self.root, project, cid, rid, repo)
            msg["runs"].append(dict(run_id=rid, worktree=wt, status="running" if rid == ids[-1] else "done"))
        msg["worktree"] = msg["runs"][-1]["worktree"]
        self.save(msg)
        return msg

    def save(self, msg):
        registry.write_json(self.inbox / (msg["id"] + ".json"), msg)

    def scan(self, project=None):
        return trees._scan(self.root, project)["trees"]

    def detail(self, row):
        return trees.detail(self.root, row["project"], row["id"], row["call_id"], row["run_id"])

    def poll(self):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            result = trees.snapshot(self.root)
            if not result["pending"]:
                return result
            time.sleep(.01)
        self.fail("background scan did not complete")

    def test_run_scoped_diff_grouping_and_distinct_comparisons(self):
        self.init()
        msg = self.post(ids=("run_first123", "run_again123"))
        self.register(target_ref="main")
        paths = [Path(run["worktree"]["path"]) for run in msg["runs"]]
        head = self.commit(paths[0], "committed by first")
        target = self.commit(self.repo, "independent change")
        (paths[0] / "tracked.txt").write_text("committed by first\nworking edit\n")
        (paths[0] / "new").mkdir()
        for name in ("untracked", "second\nfile"):
            (paths[0] / "new" / name).write_text("untracked bodies stay private")
        (paths[1] / "tracked.txt").write_text("only in retry\n")
        (self.inbox / "fixture-1.json").rename(self.inbox / "fixture-1.collab2")
        first, second, external = self.scan()
        self.assertEqual((first["kind"], external["kind"]), ("managed", "external"))
        self.assertEqual((first["busy"], second["busy"], external["busy"]), (False, True, None))
        self.assertEqual((first["dirty"], first["changed_files"], first["untracked_count"]), (True, 3, 2))
        self.assertEqual((first["ahead"], first["behind"]), (1, 0))
        self.assertEqual((first["target_ahead"], first["target_behind"]), (1, 1))
        self.assertEqual((second["target_ahead"], second["target_behind"]), (0, 1))
        self.assertEqual((first["head_commit"], first["target_commit"]), (head, target))
        self.assertEqual((first["origin"], first["device"], first["agent"]), ("local", "local", "test-worker"))
        self.assertNotEqual(first["id"], second["id"])
        info = self.detail(first)
        self.assertEqual(info["scope"], "run")
        self.assertIn("+committed by first", info["diff"])
        self.assertIn("+working edit", info["diff"])
        self.assertNotIn("untracked bodies", info["diff"])
        self.assertNotIn("only in retry", info["diff"])
        self.assertIn({"status": "M", "path": "tracked.txt"}, info["files"])
        self.assertEqual(set(info["untracked_files"]), {"new/untracked", "new/second\\nfile"})
        self.assertIn("only in retry", self.detail(second)["diff"])
        self.assertEqual(self.scan("other"), [])
        self.assertEqual(self.scan("default")[0]["id"], first["id"])
        for args in (
            ("other", first["id"], msg["id"], first["run_id"]),
            ("default", first["id"], msg["id"], second["run_id"]),
            ("default", first["id"]), ("default", first["id"], msg["id"]),
            ("default", external["id"], msg["id"], first["run_id"]),
            ("default", str(paths[0]), msg["id"], first["run_id"]),
            ("../", first["id"]), ("default", first["id"], "../", first["run_id"]),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                trees.detail(self.root, *args)

    def test_readonly_no_registry_creation_or_workspace_write(self):
        blank = self.home / "empty"
        blank.mkdir()
        self.assertEqual(trees._scan(blank, None)["trees"], [])
        self.assertEqual(list(blank.iterdir()), [])
        self.init()
        self.post()
        self.register()
        def state():
            return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.home.rglob("*")}
        before = state()
        with patch.object(registry, "transaction", side_effect=AssertionError):
            managed, external = self.scan()
            for row in (managed, external):
                self.assertIs(row["dirty"], False)
                self.assertEqual(self.detail(row)["diff"], "")
        self.assertEqual(state(), before)

    def test_external_registration_is_opt_in_scoped_and_revocable(self):
        self.init()
        linked = self.home / "linked"
        self.git(self.repo, "worktree", "add", "-b", "feature/local", "--", str(linked), "HEAD")
        (linked / "tracked.txt").write_text("manual edit\n")
        with patch.object(trees, "_git", side_effect=AssertionError):
            self.assertEqual(self.scan(), [])
            self.register(repo_root=str(linked))
            self.assertTrue(trees._scan(self.root, None)["issues"])
            self.register(target_ref="--help")
            self.assertEqual(self.scan(), [])
            self.register(include_external=False, target_ref="main")
            self.assertEqual(self.scan(), [])
        self.register(target_ref="refs/heads/main")
        main, other = self.scan()
        self.assertEqual((main["path"], other["path"]), (str(self.repo), str(linked)))
        self.assertIsNone(other["base_commit"])
        self.assertIsNone(other["ahead"])
        self.assertEqual(other["target_ahead"], 0)
        self.assertEqual(other["branch"], "feature/local")
        self.assertIs(other["dirty"], True)
        self.assertIn("+manual edit", self.detail(other)["diff"])
        linked.rename(self.home / "moved")
        self.assertEqual(self.scan()[1]["status"], "missing")
        with self.assertRaises(ValueError):
            self.detail(other)
        self.registration.unlink()
        with self.assertRaises(ValueError):
            self.detail(main)
        self.assertEqual(self.scan(), [])

    def test_external_non_git_unborn_and_detached(self):
        self.register()
        self.assertEqual(self.scan()[0]["status"], "missing")
        self.repo.mkdir()
        self.assertEqual(self.scan()[0]["status"], "blocked")
        self.repo.rmdir()
        self.init(unborn=True)
        (self.repo / "first.txt").write_text("staged\n")
        self.git(self.repo, "add", "--", "first.txt")
        row, = self.scan()
        self.assertIsNone(row["head_commit"])
        self.assertIs(row["dirty"], True)
        self.assertIn("+staged", self.detail(row)["diff"])
        self.commit(self.repo, "base")
        self.git(self.repo, "checkout", "--detach", "HEAD")
        row, = self.scan()
        self.assertIsNone(row["branch"])
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["head_commit"], self.git(self.repo, "rev-parse", "HEAD"))

    def test_only_same_repository_same_branch_is_a_conflict(self):
        self.init()
        self.post()
        other = self.home / "unrelated"
        self.init(other)
        self.post(cid="fixture-2", project="other", source=other)
        a, b = self.scan()
        self.git(Path(b["path"]), "symbolic-ref", "HEAD", "refs/heads/" + a["branch"])
        self.git(other, "branch", a["branch"], "main")
        self.assertFalse(any(x["conflict"] for x in self.scan()))
        self.post(cid="fixture-3")
        c = self.scan()[-1]
        self.git(Path(c["path"]), "symbolic-ref", "HEAD", "refs/heads/" + a["branch"])
        rows = self.scan()
        self.assertEqual([x["conflict"] for x in rows], [True, False, True])
        self.assertTrue(any("分支" in w for w in rows[0]["warnings"]))

    def test_missing_removed_unavailable_and_spoofed_paths_do_not_fall_back(self):
        self.init()
        msg = self.post(ids=("run_00000001", "run_00000002"))
        first, second = self.scan()
        before = Path(first["path"])
        moved = self.home / "moved"
        before.rename(moved)
        self.assertEqual(self.scan()[0]["status"], "missing")
        with self.assertRaises(ValueError):
            self.detail(first)
        meta = msg["runs"][0]["worktree"]
        meta["status"] = "removed"
        self.save(msg)
        self.assertEqual(self.scan()[0]["status"], "removed")
        moved.rename(before)
        self.assertEqual(self.scan()[0]["status"], "blocked")
        meta.update(status="active", path=second["path"])
        self.save(msg)
        spoof = self.scan()[0]
        self.assertEqual(spoof["status"], "blocked")
        self.assertIsNone(spoof["path"])
        with self.assertRaises(ValueError):
            self.detail(first)
        meta.update(path=first["path"], base_commit="--help")
        self.save(msg)
        self.assertEqual(self.scan()[0]["status"], "blocked")
        meta["base_commit"] = "a" * 40
        self.save(msg)
        self.assertEqual([x["status"] for x in self.scan()], ["stale", "active"])
        with self.assertRaises(ValueError):
            self.detail(first)

    def test_symlinks_and_forged_git_links_blocked_before_git(self):
        self.init()
        self.post()
        row, = self.scan()
        path = Path(row["path"])
        moved = self.home / "real"
        path.rename(moved)
        path.symlink_to(moved, target_is_directory=True)
        with patch.object(trees, "_git", side_effect=AssertionError):
            self.assertEqual(self.scan()[0]["status"], "blocked")
            with self.assertRaises(ValueError):
                self.detail(row)
        path.unlink()
        moved.rename(path)
        original = (path / ".git").read_text()
        (path / ".git").write_text(f"gitdir: {self.repo}/.git\n")
        self.assertEqual(self.scan()[0]["status"], "blocked")
        (path / ".git").write_text(original)
        private = Path(original.removeprefix("gitdir: ").strip())
        (private / "gitdir").write_text(f"{self.home}/decoy/.git\n")
        self.assertEqual(self.scan()[0]["status"], "blocked")
        self.register()
        moved = self.home / "registration"
        self.registration.rename(moved)
        self.registration.symlink_to(moved)
        self.assertEqual([x["kind"] for x in self.scan()], ["managed"])
        self.assertTrue(trees._scan(self.root, None)["issues"])

    def test_dangerous_filters_includes_and_alternates_are_never_processed(self):
        self.init()
        self.post()
        marker = self.home / "filter-was-run"
        row, = self.scan()
        path = Path(row["path"])
        (path / ".gitattributes").write_text("*.txt filter=fixture\n")
        (path / "tracked.txt").write_text("modified\n")
        config = self.repo / ".git/config"
        original = config.read_text()
        with patch.dict(os.environ, {"GIT_DIR": "/not/used", "GIT_CONFIG_COUNT": "1",
                                     "GIT_CONFIG_KEY_0": "filter.fixture.clean",
                                     "GIT_CONFIG_VALUE_0": f"touch {marker}"}):
            self.assertIn("+modified", self.detail(row)["diff"])
        self.git(self.repo, "config", "filter.fixture.clean", f"touch {marker}")
        self.assertEqual(self.scan()[0]["status"], "blocked")
        with self.assertRaises(ValueError):
            self.detail(row)
        self.assertFalse(marker.exists())
        config.write_text(original + '[includeIf "gitdir:**"]\n\tpath = other\n')
        self.assertEqual(self.scan()[0]["status"], "blocked")
        config.write_text(original)
        (self.repo / ".git/objects/info/alternates").write_text(str(self.home / "elsewhere"))
        self.assertEqual(self.scan()[0]["status"], "blocked")

    def test_hooks_diff_textconv_and_fsmonitor_are_inert(self):
        self.init()
        self.post()
        marker = self.home / "should-not-run"
        script = self.home / "fixture"
        script.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        script.chmod(0o700)
        for key in ("core.fsmonitor", "diff.fixture.command", "diff.fixture.textconv", "diff.external"):
            self.git(self.repo, "config", key, str(script))
        hooks = self.home / "hooks"
        hooks.mkdir()
        (hooks / "post-index-change").symlink_to(script)
        self.git(self.repo, "config", "core.hooksPath", str(hooks))
        row, = self.scan()
        path = Path(row["path"])
        (path / ".gitattributes").write_text("tracked.txt diff=fixture\n")
        (path / "tracked.txt").write_text("new text\n")
        self.assertIn("+new text", self.detail(row)["diff"])
        self.assertFalse(marker.exists())

    def test_content_redaction_sensitive_files_and_truncation(self):
        self.init()
        self.post()
        row, = self.scan()
        path = Path(row["path"])
        marker = "example-value-" * 3
        (path / "tracked.txt").write_text(
            f"password={marker}\n-----BEGIN OPENSSH PRIVATE KEY-----\n{marker}\n"
            "-----END OPENSSH PRIVATE KEY-----\n" + "字" * 100000 + "\n")
        (path / ".env.local").write_text(marker)
        self.git(path, "add", "--", ".env.local")
        info = self.detail(row)
        self.assertIn("+password=***", info["diff"])
        self.assertNotIn(marker, json.dumps(info))
        self.assertTrue(info["truncated"])
        self.assertLessEqual(len(info["diff"].encode()), worktrees.DEFAULT_DIFF_MAX_BYTES)
        self.assertIn({"path": ".env.local", "status": "A"}, info["files"])
        self.assertTrue(info["warnings"])

    def test_registration_permissions_and_bad_inputs(self):
        self.init()
        self.register()
        self.registration.chmod(0o666)
        self.assertEqual(self.scan(), [])
        self.registration.chmod(0o600)
        for ref in ("--output=test", "refs/remotes/origin/main", "main..other", "x^{}", "one\nmore", 1):
            with self.subTest(ref=ref):
                self.register(target_ref=ref)
                self.assertEqual(self.scan(), [])
        self.register(target_ref="unknown")
        current, = self.scan()
        self.assertEqual(current["status"], "active")
        self.assertIsNone(current["target_ahead"])
        self.assertTrue(current["warnings"])

    def test_ambiguous_ids_and_broken_inbox_do_not_borrow_another_run(self):
        self.init()
        msg = self.post()
        row, = self.scan()
        (self.inbox / "broken.json").write_text("{")
        self.assertTrue(trees._scan(self.root, None)["issues"])
        self.assertEqual(self.scan()[0]["id"], row["id"])
        registry.write_json(self.inbox / "fixture-1.collab2", msg)
        self.assertEqual(self.scan(), [])
        with self.assertRaises(ValueError):
            self.detail(row)
        (self.inbox / "fixture-1.collab2").unlink()
        msg["runs"].append(msg["runs"][0])
        self.save(msg)
        self.assertEqual(self.scan(), [])
        msg["runs"] = []
        self.save(msg)
        self.assertEqual(self.scan(), [])

    def test_apply_invalidates_prior_and_inflight_worktree_views(self):
        started, resume = threading.Event(), threading.Event()
        before = dict(trees=[], scanned_at=42, pending=False, issues=["before"])
        after = dict(trees=[], scanned_at=42, pending=False, issues=["after"])
        def delayed(*args):
            if not started.is_set():
                started.set()
                self.assertTrue(resume.wait(3))
                return before
            return after
        with patch.object(trees, "_scan", return_value=before):
            self.assertEqual(self.poll(), before)
            end = time.monotonic() + 5
            while trees.snapshot(self.root, "default")["pending"]:
                self.assertLess(time.monotonic(), end)
                time.sleep(.01)
        with patch.object(trees, "_scan", side_effect=delayed):
            self.assertTrue(trees.snapshot(self.root, refresh=True)["pending"])
            self.assertTrue(started.wait(1))
            trees.invalidate(self.root)
            self.assertTrue(trees.snapshot(self.root, "default")["pending"])
            self.assertIsNone(trees.snapshot(self.root)["scanned_at"])
            resume.set()
            self.assertEqual(self.poll(), after)
            end = time.monotonic() + 5
            while trees.snapshot(self.root, "default")["pending"]:
                self.assertLess(time.monotonic(), end)
                time.sleep(.01)
            self.assertEqual(trees.snapshot(self.root, "default"), after)

    def test_nonblocking_cache_refresh_isolation_and_expiry(self):
        self.init()
        self.post()
        started, resume = threading.Event(), threading.Event()
        original = trees._scan
        def delayed(*args):
            started.set()
            if not resume.wait(3):
                raise AssertionError("snapshot waited for Git")
            return original(*args)
        with patch.object(trees, "_scan", side_effect=delayed) as worker:
            first = trees.snapshot(self.root)
            self.assertEqual(first, dict(trees=[], pending=True, scanned_at=None, issues=[]))
            self.assertTrue(started.wait(1))
            self.assertTrue(trees.snapshot(self.root, refresh=True)["pending"])
            resume.set()
            self.assertEqual(self.poll()["trees"][0]["status"], "active")
            self.assertEqual(worker.call_count, 1)
        before = trees.snapshot(self.root)
        path = Path(before["trees"][0]["path"])
        before["trees"][0]["warnings"].append("tamper")
        self.assertEqual(trees.snapshot(self.root)["trees"][0]["warnings"], [])
        (path / "changed").touch()
        refreshing = trees.snapshot(self.root, refresh=True)
        self.assertTrue(refreshing["pending"])
        self.assertEqual(refreshing["trees"][0]["status"], "stale")
        self.assertIsNone(refreshing["trees"][0]["path"])
        self.assertTrue(self.poll()["trees"][0]["dirty"])
        with patch.object(trees, "_CACHE_SECONDS", 0):
            self.assertTrue(trees.snapshot(self.root)["pending"])
        self.poll()
        with self.assertRaises(ValueError):
            trees.snapshot(self.root, "../caller")

    def test_timeout_and_bad_git_do_not_hide_other_trees(self):
        self.init()
        self.post(ids=("run_00000001", "run_00000002"))
        read = trees._status
        def fail_first(repo):
            if repo.path.name == "run_00000001":
                raise trees._Unavailable("sensitive-diagnostic-must-not-escape")
            return read(repo)
        with patch.object(trees, "_status", side_effect=fail_first):
            rows = self.scan()
        self.assertEqual([x["status"] for x in rows], ["stale", "active"])
        self.assertNotIn("sensitive-diagnostic", json.dumps(rows))
        with self.assertRaises(trees._Unavailable):
            trees._git(["status"], time.monotonic() - 1)

    def test_legacy_overlay_uses_same_run_and_preview_guards(self):
        from collab.overlay import data
        self.init()
        msg = self.post(ids=("run_first123", "run_again123"))
        first, second = msg["runs"]
        path = Path(first["worktree"]["path"])
        (path / "tracked.txt").write_text("only first\n")
        result = data.read_worktree_diff(self.root, msg["id"], run_id=first["run_id"])
        self.assertIn("+only first", result["diff"])
        self.assertNotIn(str(self.home), json.dumps(result))
        self.assertNotIn("path", result)
        first["worktree"]["path"] = second["worktree"]["path"]
        self.save(msg)
        with self.assertRaises(ValueError):
            data.read_worktree_diff(self.root, msg["id"], run_id=first["run_id"])
        first["worktree"]["path"] = str(path)
        self.save(msg)
        self.git(self.repo, "config", "filter.fixture.clean", "unused")
        with self.assertRaises(ValueError):
            data.read_worktree_diff(self.root, msg["id"], run_id=first["run_id"])

    def test_read_deadline_reaps_process_and_caps_output(self):
        import sys
        popen = subprocess.Popen
        commands = []
        def replace(script):
            def launch(argv, **opts):
                process = popen([sys.executable, "-B", "-S", "-c", script], **opts)
                commands.append(process)
                return process
            return launch
        with patch.object(trees.subprocess, "Popen", side_effect=replace("import time; time.sleep(4)")):
            start = time.monotonic()
            with self.assertRaises(trees._Unavailable):
                trees._git(["status"], start + .15)
            self.assertLess(time.monotonic() - start, 2)
            self.assertIsNotNone(commands[-1].returncode)
        with patch.object(trees.subprocess, "Popen", side_effect=replace("print('x'*1000000)")):
            raw, clipped = trees._git(["status"], time.monotonic() + 2, limit=20, clip=True)
            self.assertEqual((raw, clipped), (b"x" * 20, True))
            self.assertIsNotNone(commands[-1].returncode)
            with self.assertRaises(trees._Unavailable):
                trees._git(["status"], time.monotonic() + 2, limit=20)

    def test_rename_literal_pathspecs_and_colliding_neighbor(self):
        self.init()
        self.post()
        row, = self.scan()
        path = Path(row["path"])
        name = ":(glob)*.txt"
        self.git(path, "mv", "--", "tracked.txt", name)
        (path / ".env").write_text("sensitive neighbor\n")
        self.git(path, "add", "--", ".env")
        row, = self.scan()
        self.assertEqual(row["changed_files"], 2)
        preview = self.detail(row)
        self.assertIn({"path": name, "status": "A"}, preview["files"])
        self.assertIn({"path": "tracked.txt", "status": "D"}, preview["files"])
        self.assertNotIn("sensitive neighbor", preview["diff"])
        self.assertIn("+original", preview["diff"])

    def test_target_only_registration_shallow_repo_and_outside_path(self):
        self.init()
        self.post()
        self.register(target_ref="main", include_external=False)
        row, = self.scan()
        self.assertEqual((row["target_ref"], row["target_behind"]), ("main", 0))
        (self.repo / ".git/shallow").write_text(row["head_commit"] + "\n")
        shallow, = self.scan()
        self.assertIsNone(shallow["target_ahead"])
        self.assertIsNone(shallow["behind"])
        self.assertTrue(shallow["warnings"])
        with self.assertRaises(ValueError):
            trees._location(self.root, str(self.home.parent / "outside"))

    def test_simultaneous_previews_capped_and_slots_released(self):
        self.init()
        self.post()
        row, = self.scan()
        with trees._preview_slot(), trees._preview_slot():
            with self.assertRaisesRegex(ValueError, "繁忙"):
                self.detail(row)
        self.assertEqual(self.detail(row)["diff"], "")

    def test_single_project_still_warns_about_other_project_on_same_branch(self):
        self.init()
        self.post()
        self.post(cid="fixture-2", project="other")
        one, two = self.scan()
        self.git(Path(two["path"]), "symbolic-ref", "HEAD", "refs/heads/" + one["branch"])
        for pid, other in (("default", "fixture-2"), ("other", "fixture-1")):
            row, = self.scan(pid)
            self.assertEqual(row["project"], pid)
            self.assertTrue(row["conflict"])
            self.assertNotIn(other, json.dumps(row))

    def test_config_drift_between_status_and_diff_requires_fresh_validation(self):
        self.init()
        self.post()
        row, = self.scan()
        read = trees._status
        def change_config(repo):
            status = read(repo)
            self.git(self.repo, "config", "filter.fixture.clean", "unused")
            return status
        with patch.object(trees, "_status", side_effect=change_config):
            with self.assertRaisesRegex(ValueError, "无法安全读取"):
                self.detail(row)

    def test_multiple_projects_and_retries_keep_each_real_binding(self):
        self.init()
        for i in range(6):
            self.post(cid=f"project-call-{i}", ids=(f"run_{i:07}a", f"run_{i:07}b"),
                      project="other" if i % 2 else "default")
        first = trees.snapshot(self.root)
        self.assertTrue(first["pending"])
        result = self.poll()
        self.assertEqual(result["issues"], [])
        rows = result["trees"]
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({row["id"] for row in rows}), 12)
        self.assertEqual(sum(row["busy"] for row in rows), 6)
        self.assertEqual({row["project"] for row in rows}, {"default", "other"})
        for row in rows:
            expected = self.root / "projects" / row["project"] / "worktrees" / row["call_id"] / row["run_id"]
            self.assertEqual(row["path"], str(expected))
            self.assertEqual(row["status"], "active")
            self.assertIs(row["dirty"], False)
            self.assertFalse(row["conflict"])
