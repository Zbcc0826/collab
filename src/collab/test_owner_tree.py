"""Local owner WT contracts. All repositories and all delivery data are synthetic."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from collab import owner_tree, peer_project, registry, workbench_trees as trees

PATHS = dict(files=["src/base.py"], writable=["src/calc.py", "obsolete.txt", "docs/new.md"],
             tests=["tests/test_calc.py", "tests/calc.test.js"])
CHANGES = {"src/calc.py": "value = 42\n", "obsolete.txt": None, "docs/new.md": "交付说明\n"}
HEAD_FILES = {
    "src/base.py": "seed = 21\n", "src/calc.py": "value = 0\n", "obsolete.txt": "old\n",
    "tests/test_calc.py": "import unittest\n", "tests/calc.test.js": "const x = 1;\n",
    "unselected.txt": "not part of the model input\n",
}
CALL = "owner_1a2b3c4d"
RUN = "run_11223344"


class OwnerTreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root, self.source = self.home / "runtime", self.home / "source code"
        self.root.mkdir()
        self.source.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(self.home), COLLAB_ROOT=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CEILING_DIRECTORIES=str(self.home), GIT_ALLOW_PROTOCOL="")
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "--template=", "--", ".")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        for name, content in HEAD_FILES.items():
            file = self.source / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        (self.source / "src/calc.py").chmod(0o755)
        self.commit()
        self.base = self.git("rev-parse", "HEAD")
        self.project()
        self.path = self.root / "projects" / "demo" / "worktrees" / CALL / RUN
        self.marker = self.path.parent / (".owner-" + RUN + ".jsonl")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.source), *args],
                              timeout=8, check=True, text=True, capture_output=True).stdout.strip()

    def project(self, **options):
        registry.write_json(self.root / "projects.json", dict(v=1, projects=[
            dict({"id": "demo", "cwd": str(self.source)}, **options), {"id": "other", "cwd": str(self.source)}
        ]))

    def commit(self):
        self.git("add", "--all")
        self.git("-c", "user.name=Worktree Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "fixture")

    def prepare(self, paths=PATHS):
        return owner_tree.prepare(self.root, "demo", paths)

    def apply(self, signature, changes=CHANGES, **options):
        return owner_tree.apply(**dict(dict(root=self.root, project="demo", call_id=CALL, run_id=RUN,
                                           paths=PATHS, signature=signature, changes=changes), **options))

    def stages(self):
        return [json.loads(line)["stage"] for line in self.marker.read_text().splitlines()]

    def test_prepare_reads_head_only_and_has_no_side_effects(self):
        original = self.prepare()
        (self.source / "src/calc.py").write_text("not approved\n")
        self.git("add", "--", "src/calc.py")
        (self.source / "tests/test_calc.py").write_text("dirty test\n")
        (self.source / "src/base.py").unlink()
        (self.source / "docs").mkdir()
        (self.source / "docs/new.md").write_text("untracked local bytes\n")
        index = (self.source / ".git/index").read_bytes()
        prepared = self.prepare()
        self.assertEqual(prepared, original)
        self.assertEqual(set(prepared), {"bundle", "base", "signature"})
        self.assertEqual(prepared["base"], self.base)
        self.assertRegex(prepared["signature"], r"^[0-9a-f]{64}$")
        bundle = prepared["bundle"]
        peer_project.parse(peer_project.build("calculate", "test", **bundle))
        self.assertEqual(bundle["files"], {n: HEAD_FILES[n] for n in ("src/base.py", "src/calc.py", "obsolete.txt")})
        self.assertEqual(bundle["tests"], {n: HEAD_FILES[n] for n in PATHS["tests"]})
        self.assertEqual(bundle["writable"], sorted(PATHS["writable"]))
        self.assertFalse((self.root / "projects").exists())
        self.assertEqual(index, (self.source / ".git/index").read_bytes())
        self.assertEqual(self.prepare({k: list(reversed(v)) for k, v in PATHS.items()}), original)

    def test_approved_changes_are_isolated_and_projectable(self):
        prepared = self.prepare()
        (self.source / "src/calc.py").write_text("keep staged\n")
        self.git("add", "--", "src/calc.py")
        (self.source / "unselected.txt").write_text("keep local\n")
        index = (self.source / ".git/index").read_bytes()
        info = self.apply(prepared["signature"])
        self.assertEqual(info["base_commit"], self.base)
        self.assertEqual(info["base_ref"], "HEAD")
        self.assertEqual(info["head_commit"], self.base)
        self.assertEqual(info["status"], "active")
        self.assertEqual(info["repo_root"], str(self.source))
        self.assertEqual(info["path"], str(self.path))
        self.assertEqual(info["dirty"], True)
        self.assertEqual(info["changed_files"], 3)
        self.assertEqual(info["commits_ahead"], 0)
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("branch", "--show-current", cwd=self.path), info["branch"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.path), self.base)
        self.assertEqual(index, (self.source / ".git/index").read_bytes())
        self.assertEqual((self.source / "src/calc.py").read_text(), "keep staged\n")
        self.assertEqual((self.source / "unselected.txt").read_text(), "keep local\n")
        self.assertFalse((self.source / "docs/new.md").exists())
        self.assertTrue((self.source / "obsolete.txt").exists())
        self.assertFalse((self.path / "obsolete.txt").exists())
        for name, text in {**HEAD_FILES, **CHANGES}.items():
            if text is not None:
                self.assertEqual((self.path / name).read_bytes(), text.encode())
        self.assertTrue((self.path / "src/calc.py").stat().st_mode & 0o100)
        self.assertEqual(self.stages(), ["reserved", "linked", "checked_out", "writing", "complete"])
        for secret in (str(self.home), "value = 42", "docs/new.md", "交付说明"):
            self.assertNotIn(secret, self.marker.read_text())
        msg = dict(id=CALL, to="test-worker", subject="fixture", call=dict(worktree=True, cwd=str(self.source)))
        run = dict(run_id=RUN, status="done", worktree=info)
        tree = trees._managed(self.root, "demo", msg, run, None)
        detail = trees._read_detail(self.root, tree, 65536)
        self.assertIn("+value = 42", detail["diff"])
        self.assertIn("docs/new.md", detail["untracked_files"])
        self.assertEqual(detail["scope"], "run")

    def test_rejects_retargeting_replay_and_malformed_selectors(self):
        signature = self.prepare()["signature"]
        self.assertNotEqual(signature, owner_tree.prepare(self.root, "other", PATHS)["signature"])
        for change in (
            {"cwd": str(self.source)}, {"branch": "other"}, {"command": "forbidden"},
            {"files": "src/base.py"}, {"files": [1]}, {"tests": []}, {"writable": []},
            {"files": ["src/calc.py"]}, {"files": ["tests/test_calc.py"]},
            {"files": ["src/base.py"] * 2}, {"writable": ["src/Calc.py"]},
            {"writable": ["src/base.py/new.txt"]}, {"files": ["missing.py"]},
            {"tests": ["tests/test_calc.py"] * 9}, {"writable": [f"src/a{i}.py" for i in range(17)]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.prepare(dict(PATHS, **change))
        for name in ("../x.py", "/tmp/out.py", ".git/HEAD", ".github/hooks.py", "sub/.env.local",
                     "ssh/id_rsa.txt", "auth.json", "tokens.txt", "password.txt", "secret.json", "api-key.json",
                     "service_account.json", "assets/x.bin", "docs//x.md", "tests/x.py", "test_other.py",
                     "src/sitecustomize.py", "--option.py", "src\\x.py", "src/*.py", "README"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare(dict(PATHS, writable=[name]))
        for options in ({"project": "other"}, {"project": "../"}, {"call_id": ".."}, {"call_id": "../x"},
                        {"run_id": "main"}, {"run_id": "run_abc/../tmp"}, {"call_id": ".git"},
                        {"paths": dict(PATHS, files=[])}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.apply(signature, **options)
        for value in (None, "1" * 64, "x", [], 123):
            with self.assertRaises(ValueError):
                self.apply(value)
        self.assertFalse((self.root / "projects").exists())

    def test_changes_guard_before_any_git_writes(self):
        signature = self.prepare()["signature"]
        for changes in ({}, None, {"tests/test_calc.py": "edit"}, {"src/base.py": "edit"},
                        {"docs/new.md": None}, {"src/calc.py": HEAD_FILES["src/calc.py"]},
                        {"src/calc.py": 1}, {"src/calc.py": "text\0"},
                        {"src/calc.py": "token=" + "x" * 40}, {"../escape.py": "edit"},
                        {"src/calc.py": "z" * (peer_project.FILE_BYTES + 1)},
                        {"src/calc.py": "a" * 44000, "docs/new.md": "b" * 44000}):
            with self.subTest(changes=type(changes)), self.assertRaises(ValueError):
                self.apply(signature, changes)
        self.assertFalse((self.root / "projects").exists())
        self.assertEqual(self.git("branch", "--list"), "* main")

    def test_rejects_new_head_mismatched_registration_and_archive(self):
        now = self.prepare()
        self.project(archived=True)
        with self.assertRaises(ValueError):
            self.apply(now["signature"])
        self.project(cwd=str(self.source / "src"))
        with self.assertRaises(ValueError):
            self.prepare()
        self.project(cwd=str(self.home / "missing"))
        with self.assertRaises(ValueError):
            self.prepare()
        self.project()
        (self.source / "unselected.txt").write_text("next commit\n")
        self.commit()
        self.assertEqual(self.prepare()["bundle"], now["bundle"])
        self.assertNotEqual(self.prepare()["signature"], now["signature"])
        with self.assertRaises(ValueError):
            self.apply(now["signature"])
        self.assertFalse(self.path.exists())

    def test_secret_non_utf8_and_limits_use_safe_diagnostics(self):
        marker = "never-return-this-fixture-value"
        for data in (b"\xff", b"\x00", ("password=" + marker).encode(), b"a" * (peer_project.FILE_BYTES + 1)):
            (self.source / "src/calc.py").write_bytes(data)
            self.commit()
            with self.assertRaises(ValueError) as cm:
                self.prepare()
            for secret in (marker, str(self.source), "calc.py"):
                self.assertNotIn(secret, str(cm.exception))
        for name in ("src/base.py", "src/calc.py", "obsolete.txt"):
            (self.source / name).write_bytes(b"x" * 35000)
        self.commit()
        with self.assertRaises(ValueError):
            self.prepare()

    def test_committed_links_gitlinks_and_directory_aliases(self):
        (self.source / "alias").symlink_to(self.home, target_is_directory=True)
        (self.source / "link.py").symlink_to(self.source / "src/base.py")
        self.commit()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},module")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "gitlink")
        for path in ("alias/new.py", "link.py", "module/new.py", "Src/other.py", "SRC/BASE.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.prepare(dict(PATHS, writable=[path]))
        self.assertFalse((self.home / "new.py").exists())

    def test_inherited_environment_hooks_and_programs_are_inert(self):
        marker = self.home / "executed"
        hooks = self.home / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "reference-transaction", "post-index-change", "probe"):
            script = hooks / name
            script.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
            script.chmod(0o700)
        self.git("config", "core.hooksPath", str(hooks))
        self.git("config", "core.fsmonitor", str(hooks / "probe"))
        self.git("config", "diff.external", str(hooks / "probe"))
        global_config = self.home / "config"
        global_config.write_text(f'[filter "fixture"]\n  smudge = {hooks}/probe\n')
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config), "GIT_DIR": str(self.home / "bad"),
                                    "GIT_WORK_TREE": str(self.home / "bad"), "GIT_CONFIG_COUNT": "1",
                                    "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": str(hooks)}):
            info = self.apply(self.prepare()["signature"])
            self.assertEqual(info["status"], "active")
        self.assertFalse(marker.exists())
        self.git("config", "filter.fixture.smudge", str(hooks / "probe"))
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(marker.exists())

    def test_destination_and_ref_symlinks_are_rejected(self):
        signature = self.prepare()["signature"]
        outside = self.home / "outside"
        outside.mkdir()
        parent = self.root / "projects"
        parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertEqual(list(outside.iterdir()), [])
        parent.unlink()
        ref = self.source / ".git/refs/heads/collab"
        ref.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.path.exists())

    def test_never_claim_existing_empty_or_nonempty_destination(self):
        self.path.mkdir(parents=True)
        signature = self.prepare()["signature"]
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.apply(signature)
        sentinel = self.path / "sentinel"
        sentinel.write_text("do not touch\n")
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.apply(signature)
        self.assertEqual(sentinel.read_text(), "do not touch\n")
        self.assertFalse(self.marker.exists())

    def test_single_use_race_and_retry(self):
        signature = self.prepare()["signature"]
        def run():
            try:
                self.apply(signature)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: run(), range(2))), [False, True])
        self.assertEqual(self.stages().count("complete"), 1)
        (self.path / "src/calc.py").write_text("owner edits\n")
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertEqual((self.path / "src/calc.py").read_text(), "owner edits\n")

    def test_failure_after_link_is_retained_and_never_replayed(self):
        signature = self.prepare()["signature"]
        marker = "do-not-expose-raw-error"
        with patch.object(owner_tree, "_write", side_effect=OSError(marker)):
            with self.assertRaisesRegex(ValueError, "保留记录") as cm:
                self.apply(signature)
        self.assertNotIn(marker, str(cm.exception))
        self.assertNotIn(marker, self.marker.read_text())
        self.assertIn("linked", self.stages())
        self.assertEqual(self.stages()[-1], "failed")
        self.assertTrue((self.path / ".git").is_file())
        self.assertEqual((self.source / "src/calc.py").read_text(), HEAD_FILES["src/calc.py"])
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertEqual(self.stages().count("reserved"), 1)

    def test_replaced_parent_symlink_before_write_cannot_escape(self):
        signature = self.prepare()["signature"]
        outside = self.home / "outside"
        outside.mkdir()
        write = owner_tree._write
        def swapped(*args):
            (self.path / "docs").symlink_to(outside, target_is_directory=True)
            write(*args)
        with patch.object(owner_tree, "_write", side_effect=swapped):
            with self.assertRaisesRegex(ValueError, "保留记录"):
                self.apply(signature)
        self.assertEqual(self.stages()[-1], "failed")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue((self.path / "obsolete.txt").exists())

    def test_registered_linked_tree_uses_exact_source_and_commit(self):
        previous = self.prepare()
        linked = self.home / "registered-linked"
        self.git("worktree", "add", "-b", "v2-feature", "--", str(linked), "HEAD")
        self.project(cwd=str(linked))
        bound = self.prepare()
        self.assertEqual(bound["base"], previous["base"])
        self.assertNotEqual(bound["signature"], previous["signature"])
        with self.assertRaisesRegex(ValueError, "重新确认"):
            self.apply(previous["signature"])
        self.assertFalse(self.path.exists())
        (linked / "src/base.py").write_text("dirty linked source\n")
        result = self.apply(bound["signature"])
        self.assertEqual(result["repo_root"], str(linked))
        self.assertEqual((linked / "src/base.py").read_text(), "dirty linked source\n")
        self.assertEqual((self.path / "src/base.py").read_text(), HEAD_FILES["src/base.py"])

    def test_aggregate_file_limit_counts_existing_writable_files(self):
        names = [f"extra{i}.txt" for i in range(31)]
        for name in names:
            (self.source / name).write_text("x")
        self.commit()
        with self.assertRaises(ValueError):
            self.prepare(dict(PATHS, files=names))
        state = self.prepare(dict(PATHS, files=names[:30]))
        self.assertEqual(len(state["bundle"]["files"]), peer_project.MAX_FILES)

    def test_missing_writable_is_not_read_from_working_tree(self):
        (self.source / "docs").mkdir()
        (self.source / "docs/new.md").write_text("password=not-in-head\n")
        state = self.prepare()
        self.assertNotIn("docs/new.md", state["bundle"]["files"])
        self.apply(state["signature"], {"docs/new.md": ""})
        self.assertEqual((self.path / "docs/new.md").read_bytes(), b"")
        self.assertEqual((self.source / "docs/new.md").read_text(), "password=not-in-head\n")

    def test_path_substitution_and_project_registry_symlinks_have_no_effect(self):
        signature = self.prepare()["signature"]
        target = self.home / "registry"
        listing = self.root / "projects.json"
        listing.rename(target)
        listing.symlink_to(target)
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertFalse(self.path.exists())
        listing.unlink()
        target.rename(listing)
        destination = self.home / "elsewhere"
        destination.mkdir()
        self.path.parent.mkdir(parents=True)
        self.path.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.apply(signature)
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(destination.iterdir()), [])

    def test_hardlink_after_checkout_does_not_change_original(self):
        signature = self.prepare()["signature"]
        write = owner_tree._write
        def replace_file(*args):
            target = self.path / "src/calc.py"
            target.unlink()
            os.link(self.source / "src/calc.py", target)
            write(*args)
        with patch.object(owner_tree, "_write", side_effect=replace_file):
            with self.assertRaisesRegex(ValueError, "保留记录"):
                self.apply(signature, {"src/calc.py": "answer = 1\n"})
        self.assertEqual(self.stages()[-1], "failed")
        self.assertEqual((self.source / "src/calc.py").read_text(), HEAD_FILES["src/calc.py"])

    def test_ignore_rules_cannot_produce_false_success(self):
        (self.source / ".gitignore").write_text("docs/new.md\n")
        self.commit()
        with self.assertRaisesRegex(ValueError, "保留记录"):
            self.apply(self.prepare()["signature"], {"docs/new.md": "hidden"})
        self.assertNotIn("complete", self.stages())
        self.assertFalse((self.source / "docs/new.md").exists())
