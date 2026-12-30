"""collab 留言格式与执行参数测试。不访问火山，也不启动真实 Codex / agy。"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import tempfile
import threading
import unittest
from pathlib import Path

from datetime import datetime, timedelta

from collab import availability, cli, mail, projects, runners, schema


class CollabCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.root = Path(self._tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("只回复两个字：成功\n", encoding="utf-8")
        self.output = self.root / "out.txt"
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "COLLAB_ROOT",
                "COLLAB_AGY_VIA_RELAY",
                "COLLAB_AGY_RELAY_DIR",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE",
                "COLLAB_CODEX_SESSIONS_DIR",
                "COLLAB_CODEX_PROBE",
            )
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ.pop("COLLAB_AGY_VIA_RELAY", None)
        os.environ.pop("COLLAB_AGY_RELAY_DIR", None)
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "_empty_codex_sessions")
        availability.invalidate_agy_live_cache()

    def tearDown(self) -> None:
        for key, val in self._old_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp.cleanup()

    def post_call(self, **overrides: object) -> dict:
        raw = {
            "v": 1,
            "kind": "call",
            "from": "cursor-cli",
            "to": "codex",
            "subject": "请完成任务",
            "call": {
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
            },
        }
        raw.update(overrides)
        return schema.post_message(self.root, raw)


class CancelTests(CollabCase):
    def orphaned_call(self, **fields):
        msg = self.post_call()
        path = schema.message_path(self.root, msg)
        msg.update(status="running", run_token="a" * 32)
        path.with_suffix(".owner.lock").write_text(msg["run_token"], encoding="ascii")
        msg.update(fields)
        schema.write_message(path, msg)
        return path, msg

    def test_pending_legacy_idempotence_and_force(self):
        for state in (None, "", "open", "pending"):
            msg = self.post_call()
            path = schema.message_path(self.root, msg)
            if state is None:
                del msg["status"]
            else:
                msg["status"] = state
            schema.write_message(path, msg)
            first = runners.cancel_call(self.root, msg["id"], "首次")
            self.assertEqual(first["status"], "cancelled")
            self.assertTrue(first["finished_at"])
            self.assertEqual(first, runners.cancel_call(self.root, msg["id"], "重复"))
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                runners.run_saved(self.root, msg["id"], force=True)
        self.assertFalse(self.output.exists())

    def test_external_handles_and_unknown_owner(self):
        for key in sorted(schema.RUN_FIELDS):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, "外部投递不能指定"):
                    self.post_call(**{key: "forged"})
        msg = self.post_call()
        path = schema.message_path(self.root, msg)
        for metadata in ({}, {"runner_pid": os.getpid(), "run_token": "stale"},
                         {"relay_job_id": "../escape"}):
            record = dict(msg, status="running", **metadata)
            schema.write_message(path, record)
            with self.assertRaisesRegex((ValueError, RuntimeError), "无法确认停止"):
                runners.cancel_call(self.root, msg["id"])
            self.assertEqual(schema.load_message(path), record)

    def test_orphan_before_spawn_can_cancel_without_pid(self):
        msg = self.post_call()
        path = schema.message_path(self.root, msg)
        write = schema.write_message

        def interrupt_before_spawn(path, record):
            if record.get("runner_stage") == "spawning":
                raise KeyboardInterrupt
            write(path, record)

        with patch.object(schema, "write_message", side_effect=interrupt_before_spawn):
            with patch.object(runners.subprocess, "Popen") as popen:
                with self.assertRaises(KeyboardInterrupt):
                    runners.run_saved(self.root, msg["id"], force=True)
                popen.assert_not_called()

        record = schema.load_message(path)
        self.assertEqual(record["runner_stage"], "pre_spawn")
        self.assertNotIn("runner_pid", record)
        with patch.object(runners.os, "killpg") as probe:
            cancelled = runners.cancel_call(self.root, msg["id"], "尚未启动")
            probe.assert_not_called()
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["cancel_reason"], "尚未启动")
        self.assertTrue(cancelled["finished_at"])
        self.assertTrue(cancelled["cancel_requested_at"])
        self.assertEqual(schema.load_message(path), cancelled)

    def test_orphan_during_spawn_without_pid_conflicts(self):
        msg = self.post_call()
        path = schema.message_path(self.root, msg)
        with patch.object(runners.subprocess, "Popen", side_effect=KeyboardInterrupt) as popen:
            with self.assertRaises(KeyboardInterrupt):
                runners.run_saved(self.root, msg["id"], force=True)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])

        record = schema.load_message(path)
        self.assertEqual(record["runner_stage"], "spawning")
        self.assertNotIn("runner_pid", record)
        with patch.object(runners.os, "killpg") as probe:
            with self.assertRaisesRegex(RuntimeError, "子进程可能已启动"):
                runners.cancel_call(self.root, msg["id"])
            probe.assert_not_called()
        self.assertEqual(schema.load_message(path), record)

    def test_orphan_with_exited_process_group_can_cancel(self):
        for state in ("running", "cancelling"):
            with self.subTest(state=state):
                request = ({"cancel_requested_at": schema.now_iso(), "cancel_reason": "首次"}
                           if state == "cancelling" else {})
                path, msg = self.orphaned_call(status=state, runner_stage="spawned",
                                               runner_pid=12345, **request)
                with patch.object(runners.os, "killpg", side_effect=ProcessLookupError) as probe:
                    cancelled = runners.cancel_call(self.root, msg["id"], "本次")
                    probe.assert_called_once_with(12345, 0)
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertTrue(cancelled["finished_at"])
                self.assertTrue(cancelled["cancel_requested_at"])
                self.assertEqual(cancelled["cancel_reason"], request.get("cancel_reason", "本次"))
                if request:
                    self.assertEqual(cancelled["cancel_requested_at"], request["cancel_requested_at"])
                self.assertEqual(schema.load_message(path), cancelled)

    def test_orphan_process_group_alive_or_probe_denied_conflicts(self):
        for error, expected in ((None, "仍存活"), (PermissionError, "无权探测")):
            with self.subTest(error=error):
                path, msg = self.orphaned_call(runner_stage="spawned", runner_pid=12345)
                with patch.object(runners.os, "killpg", side_effect=error) as probe:
                    with self.assertRaisesRegex(RuntimeError, expected):
                        runners.cancel_call(self.root, msg["id"])
                    probe.assert_called_once_with(12345, 0)
                self.assertEqual(schema.load_message(path), msg)

    def test_orphan_group_with_live_member_after_leader_exits_conflicts(self):
        script = ("import subprocess, sys\n"
                  "subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'])\n")
        with subprocess.Popen([sys.executable, "-c", script], start_new_session=True,
                              stdin=subprocess.PIPE) as leader:
            self.assertEqual(leader.wait(timeout=5), 0)
            path, msg = self.orphaned_call(runner_stage="spawned", runner_pid=leader.pid)
            with self.assertRaisesRegex(RuntimeError, "仍存活"):
                runners.cancel_call(self.root, msg["id"])
            self.assertEqual(schema.load_message(path), msg)

    def test_old_or_untrusted_handles_are_not_probed(self):
        cases = (
            {"runner_pid": 12345},
            {"runner_stage": "unknown", "runner_pid": 12345},
            {"runner_stage": "spawned", "runner_pid": 0},
            {"runner_stage": "spawned", "runner_pid": -1},
            {"runner_stage": "spawned", "runner_pid": True},
            {"runner_stage": "spawned", "runner_pid": "12345"},
            {"runner_stage": "spawned", "runner_pid": 2**31},
            {"runner_stage": "pre_spawn", "runner_pid": 12345},
            {"runner_stage": "pre_spawn", "relay_dir": str(self.root / "queue")},
        )
        for metadata in cases:
            with self.subTest(metadata=metadata):
                path, msg = self.orphaned_call(**metadata)
                with patch.object(runners.os, "killpg") as probe:
                    with self.assertRaisesRegex(RuntimeError, "缺少可核实"):
                        runners.cancel_call(self.root, msg["id"])
                    probe.assert_not_called()
                self.assertEqual(schema.load_message(path), msg)

        path, msg = self.orphaned_call(runner_stage="pre_spawn")
        msg["call"]["cli"] = "api"
        schema.write_message(path, msg)
        with patch.object(runners.os, "killpg") as probe:
            with self.assertRaisesRegex(RuntimeError, "缺少可核实"):
                runners.cancel_call(self.root, msg["id"])
            probe.assert_not_called()
        self.assertEqual(schema.load_message(path), msg)

    def test_stop_group_failure_requires_exit_evidence_before_cancelling(self):
        for probe_effect, expected_status in (
            (None, "cancelling"),
            (PermissionError, "cancelling"),
            (ProcessLookupError, "cancelled"),
        ):
            with self.subTest(probe_effect=probe_effect):
                msg = self.post_call()
                root = self.root
                call_id = msg["id"]

                class FakePopen:
                    def __init__(self, argv, **_kwargs):
                        self.pid = 12345
                        self.returncode = None
                        self._argv = argv

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc, tb):
                        return False

                    def communicate(self, timeout=None):
                        runners.cancel_call(root, call_id, "取消")
                        raise subprocess.TimeoutExpired(self._argv, timeout or 0.1)

                with patch.object(runners.subprocess, "Popen", FakePopen), \
                     patch.object(runners, "_stop_group", side_effect=PermissionError("denied")), \
                     patch.object(runners.os, "killpg", side_effect=probe_effect) as probe:
                    with self.assertRaises(PermissionError):
                        runners.run_saved(self.root, call_id)
                probe.assert_called_once_with(12345, 0)
                record = schema.find_message(self.root, call_id)[1]
                self.assertEqual(record["status"], expected_status)
                if expected_status == "cancelling":
                    self.assertNotIn("finished_at", record)
                else:
                    self.assertTrue(record.get("finished_at"))
                reports = [
                    m for m in schema.list_messages(self.root)
                    if m.get("kind") == "report" and m.get("report", {}).get("target_id") == call_id
                ]
                if expected_status == "cancelling":
                    self.assertEqual(reports, [])
                else:
                    self.assertEqual(len(reports), 1)
                self.assertFalse(self.output.exists())

    def test_spawn_exception_while_cancelling_keeps_cancelling(self):
        msg = self.post_call()

        def fail_spawn(*_args, **_kwargs):
            runners.cancel_call(self.root, msg["id"], "取消")
            raise OSError("spawn interrupted")

        with patch.object(runners.subprocess, "Popen", side_effect=fail_spawn), \
             patch.object(runners.os, "killpg") as probe:
            with self.assertRaisesRegex(OSError, "spawn interrupted"):
                runners.run_saved(self.root, msg["id"])
        probe.assert_not_called()
        record = schema.find_message(self.root, msg["id"])[1]
        self.assertEqual(record["status"], "cancelling")
        self.assertEqual(record["runner_stage"], "spawning")
        self.assertNotIn("finished_at", record)

    def test_owner_token_mismatch_conflicts_with_lock_held_or_free(self):
        path, msg = self.orphaned_call(runner_stage="spawned", runner_pid=12345, run_token="b" * 32)
        with path.with_suffix(".owner.lock").open("r") as owner, patch.object(runners.os, "killpg") as probe:
            fcntl.flock(owner, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "无法核实运行宿主归属"):
                runners.cancel_call(self.root, msg["id"])
            fcntl.flock(owner, fcntl.LOCK_UN)
            with self.assertRaisesRegex(RuntimeError, "无法核实运行宿主归属"):
                runners.cancel_call(self.root, msg["id"])
            probe.assert_not_called()
        self.assertEqual(schema.load_message(path), msg)

    def test_cancel_between_spawn_and_pid_registration(self):
        msg = self.post_call()
        started, release = threading.Event(), threading.Event()
        popen = subprocess.Popen
        children = []
        ready = self.root / "ready"

        def spawn(argv, **kwargs):
            script = ("import signal,sys,time; from pathlib import Path; "
                      "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                      "Path(sys.argv[1]).touch(); time.sleep(30)")
            child = popen([sys.executable, "-c", script, str(ready)], **kwargs)
            children.append(child)
            started.set()
            self.assertTrue(release.wait(10))
            return child

        with ThreadPoolExecutor(1) as pool, patch.object(runners.subprocess, "Popen", spawn):
            result = pool.submit(runners.run_saved, self.root, msg["id"])
            try:
                self.assertTrue(started.wait(5))
                deadline = time.monotonic() + 4
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(ready.exists())
                record = schema.find_message(self.root, msg["id"])[1]
                self.assertEqual(record["runner_stage"], "spawning")
                self.assertNotIn("runner_pid", record)
                # A separate CLI process must see the live claim before PID registration.
                with popen([str(Path(__file__).resolve().parents[2] / "bin/collab"), "cancel", msg["id"], "--reason", "中止"],
                           stdout=subprocess.PIPE, text=True) as cli_proc:
                    stdout, _ = cli_proc.communicate(timeout=5)
                self.assertEqual(cli_proc.returncode, 0)
                self.assertIn("cancelling", stdout)
            finally:
                release.set()
            done = result.result(timeout=6)
            self.assertEqual(done["status"], "cancelled")
            self.assertEqual(done["runner_stage"], "spawned")
            self.assertEqual(done["runner_pid"], children[0].pid)
        self.assertEqual(children[0].returncode, -9)
        self.assertFalse(self.output.exists())

    def test_claim_finish_and_exception_serialize_with_cancel(self):
        for fail in (False, True):
            msg = self.post_call()
            before_finish, release = threading.Event(), threading.Event()

            def execute(*args, **kwargs):
                before_finish.set()
                self.assertTrue(release.wait(5))
                if fail:
                    raise OSError("模拟失败")
                return 0, "未发布", ""

            with patch.object(runners, "execute_call", execute), ThreadPoolExecutor(1) as pool:
                result = pool.submit(runners.run_saved, self.root, msg["id"])
                try:
                    self.assertTrue(before_finish.wait(5))
                    with self.assertRaisesRegex(RuntimeError, "running"):
                        runners.run_saved(self.root, msg["id"], force=True)
                    first = runners.cancel_call(self.root, msg["id"], "第一次")
                    self.assertEqual(first["status"], "cancelling")
                    self.assertNotIn("finished_at", first)
                    self.assertEqual(first, runners.cancel_call(self.root, msg["id"], "第二次"))
                finally:
                    release.set()
                if fail:
                    with self.assertRaises(OSError):
                        result.result()
                else:
                    result.result()
            self.assertEqual(schema.find_message(self.root, msg["id"])[1]["status"], "cancelled")
            self.assertFalse(self.output.exists())

    def test_cancel_wins_before_claim_after_initial_read(self):
        msg = self.post_call()
        observed, release = threading.Event(), threading.Event()
        find = schema.find_message

        def pause_after_lookup(root, message_id):
            found = find(root, message_id)
            if threading.current_thread() is not threading.main_thread():
                observed.set()
                self.assertTrue(release.wait(5))
            return found

        with patch.object(schema, "find_message", pause_after_lookup), ThreadPoolExecutor(1) as pool:
            with patch.object(runners, "execute_call") as execute:
                result = pool.submit(runners.run_saved, self.root, msg["id"], force=True)
                try:
                    self.assertTrue(observed.wait(5))
                    self.assertEqual(runners.cancel_call(self.root, msg["id"])["status"], "cancelled")
                finally:
                    release.set()
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    result.result()
                execute.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_stale_token_cannot_publish_or_overwrite_status(self):
        msg = self.post_call()
        path = schema.message_path(self.root, msg)
        executing, release = threading.Event(), threading.Event()

        def execute(*args, **kwargs):
            executing.set()
            self.assertTrue(release.wait(5))
            return 0, "过期产出", ""

        with patch.object(runners, "execute_call", execute), ThreadPoolExecutor(1) as pool:
            result = pool.submit(runners.run_saved, self.root, msg["id"])
            try:
                self.assertTrue(executing.wait(5))
                with runners._locked_message(path) as record:
                    record["run_token"] = "replacement"
                    schema.write_message(path, record)
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "接管"):
                result.result()
        self.assertEqual(schema.load_message(path), record)
        self.assertFalse(self.output.exists())

    def test_completed_call_conflicts(self):
        for code, state in ((0, "done"), (1, "error")):
            msg = self.post_call()
            with patch.object(runners, "execute_call", return_value=(code, state, "")):
                done = runners.run_saved(self.root, msg["id"], force=True)
            with self.assertRaisesRegex(RuntimeError, state):
                runners.cancel_call(self.root, msg["id"])
            self.assertEqual(schema.find_message(self.root, msg["id"])[1], done)
            self.assertEqual(self.output.read_text().strip(), state)

    def test_relay_retraction_and_worker_ack(self):
        queue = self.root / "queue"
        for name in ("inbox", "processing", "outbox"):
            (queue / name).mkdir(parents=True)
        os.environ["COLLAB_AGY_RELAY_DIR"] = str(queue)
        for claimed in (False, True):
            msg = self.post_call(call={"cli": "agy", "input_path": str(self.task),
                                       "output_path": str(self.output), "cwd": str(self.root)})
            published, release = threading.Event(), threading.Event()

            def wait(_):
                published.set()
                self.assertTrue(release.wait(5))

            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(runners.run_saved, self.root, msg["id"], sleeper=wait)
                try:
                    self.assertTrue(published.wait(5))
                    job = schema.find_message(self.root, msg["id"])[1]["relay_job_id"]
                    request = queue / "inbox" / (job + ".json")
                    if claimed:
                        request.rename(queue / "processing" / request.name)
                    first = runners.cancel_call(self.root, msg["id"], "停止")
                    self.assertFalse(request.exists())
                    self.assertEqual(first, runners.cancel_call(self.root, msg["id"], "重复"))
                    self.assertEqual(first["status"], "cancelling" if claimed else "cancelled")
                    if claimed:
                        self.assertNotIn("finished_at", first)
                        self.assertTrue((queue / "cancel" / (job + ".flag")).exists())
                        (queue / "outbox" / request.name).write_text(json.dumps(
                            {"id": job, "ok": False, "status": "CANCELLED"}))
                finally:
                    release.set()
                self.assertEqual(result.result(timeout=5)["status"], "cancelled")
            self.assertFalse(self.output.exists())


class SchemaTests(CollabCase):
    def test_validate_call_timeout_defaults_and_override(self) -> None:
        for runner_cli, default in (("codex", 900), ("cursor-cli", 600), ("api", 600)):
            with self.subTest(cli=runner_cli):
                raw = {"cli": runner_cli, "input_path": str(self.task), "output_path": str(self.output)}
                self.assertEqual(schema.validate_call(raw, root=self.root)["timeout_sec"], default)
                self.assertEqual(schema.validate_call({**raw, "timeout_sec": None}, root=self.root)["timeout_sec"], default)
                for explicit in (30, 3600, 14400):
                    validated = schema.validate_call({**raw, "timeout_sec": explicit}, root=self.root)
                    self.assertEqual(validated["timeout_sec"], explicit)
                for invalid in (29, 14401, True):
                    with self.assertRaises(ValueError):
                        schema.validate_call({**raw, "timeout_sec": invalid}, root=self.root)

    def test_post_call_timeout_defaults_and_override(self) -> None:
        for runner_cli, default in (("codex", 900), ("cursor-cli", 600), ("api", 600)):
            for flags, expected in (([], default), (["--timeout", "75"], 75)):
                with self.subTest(cli=runner_cli, timeout=expected):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(cli.main([
                            "post", "call", "--from", "cursor-cli", "--to", "codex",
                            "--cli", runner_cli, "--subject", "执行时限", "--force",
                            "--input", str(self.task), "--output", str(self.output), *flags,
                        ]), 0)
                    _, message = schema.find_message(self.root, output.getvalue().splitlines()[0])
                    self.assertEqual(message["call"]["timeout_sec"], expected)
        self.assertIsNone(schema.project_completion_state("running", "accept"))
        self.assertIsNone(schema.project_completion_state("pending", "accept"))
        self.assertEqual(schema.project_completion_state("error", "accept"), "partial")

    def test_visibility_validation_and_related_call_inheritance(self) -> None:
        for raw in (None, ""):
            self.assertIsNone(schema.normalize_visibility(raw, strict=True))
        self.assertEqual(schema.normalize_visibility(" project ", strict=True), "project")
        for raw in (" ", "public", False, ["project"]):
            with self.subTest(raw=raw):
                self.assertEqual(schema.effective_visibility({"visibility": raw}), "participants")
                with self.assertRaisesRegex(ValueError, "visibility 只能是 project 或 participants"):
                    self.post_call(visibility=raw)
        private = self.post_call(visibility=" participants ")
        self.assertEqual(private["visibility"], "participants")
        self.assertEqual(schema.assemble_message(private, self.root, new=False)["visibility"], "participants")
        self.assertEqual(self.post_call(relates_to=private["id"])["visibility"], "participants")

        public = self.post_call()
        review = {
            "v": 1, "kind": "review", "from": "codex", "to": "cursor-cli", "subject": "关联评价",
            "relates_to": private["id"],
            "review": {"target_id": public["id"], "verdict": "accept", "comment": "示例评价"},
        }
        self.assertEqual(schema.post_message(self.root, review)["visibility"], "participants")
        with self.assertRaisesRegex(ValueError, "不能放宽"):
            schema.post_message(self.root, {**review, "visibility": "project"})

    def test_call_lands_in_recipient_inbox(self) -> None:
        message = self.post_call()
        path = self.root / "inbox" / "codex" / f"{message['id']}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(message["call"]["sandbox"], "read-only")
        self.assertEqual(message["status"], "open")
        listed = schema.list_messages(self.root, to="codex", kind="call")
        self.assertEqual([item["id"] for item in listed], [message["id"]])

    def test_review_copies_paths_and_reply_goes_back(self) -> None:
        call = self.post_call()
        review = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "review",
                "from": "agy",
                "to": "codex",
                "subject": "产出太空",
                "review": {
                    "target_id": call["id"],
                    "verdict": "revise",
                    "comment": "没有按要求只回复两个字。",
                },
            },
        )
        self.assertEqual(review["review"]["request_path"], str(self.task.resolve()))
        self.assertEqual(review["review"]["output_path"], str(self.output.resolve()))
        reply = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "reply",
                "from": "codex",
                "to": "agy",
                "subject": "接受修改意见",
                "reply": {
                    "target_id": review["id"],
                    "stance": "accept",
                    "comment": "下一次会只输出这两个字。",
                },
            },
        )
        self.assertEqual(reply["relates_to"], review["id"])
        with self.assertRaises(ValueError):
            schema.post_message(
                self.root,
                {
                    "v": 1,
                    "kind": "reply",
                    "from": "cursor-cli",
                    "to": "agy",
                    "subject": "越权回应",
                    "reply": {
                        "target_id": review["id"],
                        "stance": "disagree",
                        "comment": "这不是写给 Cursor 的评价。",
                    },
                },
            )

    def test_review_of_non_call_is_rejected(self) -> None:
        call = self.post_call()
        review = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "review",
                "from": "cursor-cli",
                "to": "codex",
                "subject": "先有一条评价",
                "review": {"target_id": call["id"], "verdict": "accept", "comment": "可以。"},
            },
        )
        with self.assertRaises(ValueError):
            schema.post_message(
                self.root,
                {
                    "v": 1,
                    "kind": "review",
                    "from": "agy",
                    "to": "cursor-cli",
                    "subject": "不能评价一条评价",
                    "review": {"target_id": review["id"], "verdict": "reject", "comment": "对象错了。"},
                },
            )

    def test_path_outside_home_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            schema.post_message(
                self.root,
                {
                    "v": 1,
                    "kind": "call",
                    "from": "cursor-cli",
                    "to": "codex",
                    "subject": "越界路径",
                    "call": {
                        "cli": "codex",
                        "input_path": "/tmp/not-allowed.md",
                        "output_path": str(self.output),
                        "cwd": str(self.root),
                    },
                },
            )

    def test_codex_cannot_set_agy_mode(self) -> None:
        with self.assertRaises(ValueError):
            self.post_call(call={
                "cli": "codex",
                "input_path": str(self.task),
                "output_path": str(self.output),
                "cwd": str(self.root),
                "mode": "plan",
            })

    def test_gemini_agent_inbox_review_reply_and_cli_rejection(self) -> None:
        # 从仅有旧收件箱的工作区开始
        for old_agent in ("cursor-cli", "codex", "agy"):
            (self.root / "inbox" / old_agent).mkdir(parents=True, exist_ok=True)
        self.assertFalse((self.root / "inbox" / "gemini").exists())

        call = self.post_call(
            **{
                "from": "cursor-cli",
                "to": "gemini",
                "call": {
                    "cli": "agy",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            }
        )
        self.assertTrue((self.root / "inbox" / "gemini" / f"{call['id']}.json").is_file())
        _p, found = schema.find_message(self.root, call["id"])
        self.assertEqual(found["to"], "gemini")
        self.assertEqual([m["id"] for m in schema.list_messages(self.root, to="gemini")], [call["id"]])

        # gemini 作为评价者与被评价者往返，并校验错误方向 reply 被拒
        review = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "review",
                "from": "gemini",
                "to": "codex",
                "subject": "核对实现",
                "review": {"target_id": call["id"], "verdict": "revise", "comment": "补充边界测试。"},
            },
        )
        self.assertEqual([m["id"] for m in schema.list_messages(self.root, sender="gemini")], [review["id"]])
        reply = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "reply",
                "from": "codex",
                "to": "gemini",
                "subject": "已补充",
                "reply": {"target_id": review["id"], "stance": "accept", "comment": "同意。"},
            },
        )
        self.assertEqual(reply["to"], "gemini")
        with self.assertRaises(ValueError):
            schema.post_message(
                self.root,
                {
                    "v": 1,
                    "kind": "reply",
                    "from": "gemini",
                    "to": "codex",
                    "subject": "方向反了",
                    "reply": {"target_id": review["id"], "stance": "clarify", "comment": "不能自己回自己。"},
                },
            )

        # cli=gemini 通过命令行与 post file 均被拒绝
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            self.assertEqual(cli.main([
                "post", "call", "--from", "cursor-cli", "--to", "gemini",
                "--subject", "非法cli", "--cli", "gemini",
                "--input", str(self.task), "--output", str(self.output),
            ]), 2)
        self.assertIn("未知 CLI 通道 'gemini'", error.getvalue())
        self.assertIn("collab runner register <cli_id>", error.getvalue())

        bad_file = self.root / "bad_cli.json"
        bad_file.write_text(
            json.dumps({
                "v": 1,
                "kind": "call",
                "from": "cursor-cli",
                "to": "gemini",
                "subject": "非法cli文件",
                "call": {
                    "cli": "gemini",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            }),
            encoding="utf-8",
        )
        with contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["post", "file", str(bad_file)])
        self.assertEqual(code, 2)

    def test_list_status_filter_and_compatibility(self) -> None:
        c_open = self.post_call(subject="正常open")
        c_missing = self.post_call(subject="历史缺status")
        p_missing, m_missing = schema.find_message(self.root, c_missing["id"])
        m_missing.pop("status", None)
        schema.write_message(p_missing, m_missing)

        c_pending = self.post_call(subject="显式pending")
        p_pending, m_pending = schema.find_message(self.root, c_pending["id"])
        m_pending["status"] = "pending"
        schema.write_message(p_pending, m_pending)

        c_running = self.post_call(subject="执行中")
        p_run, m_run = schema.find_message(self.root, c_running["id"])
        m_run["status"] = "running"
        schema.write_message(p_run, m_run)

        c_done = self.post_call(subject="已完成")
        p_done, m_done = schema.find_message(self.root, c_done["id"])
        m_done["status"] = "done"
        schema.write_message(p_done, m_done)

        c_err = self.post_call(subject="失败")
        p_err, m_err = schema.find_message(self.root, c_err["id"])
        m_err["status"] = "error"
        schema.write_message(p_err, m_err)

        c_unknown = self.post_call(subject="未知状态")
        p_unk, m_unk = schema.find_message(self.root, c_unknown["id"])
        m_unk["status"] = "weird"
        schema.write_message(p_unk, m_unk)

        # review 即使历史文件意外带 status 也不应被 --status 匹配
        rev = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "review",
                "from": "gemini",
                "to": "codex",
                "subject": "评价",
                "review": {"target_id": c_open["id"], "verdict": "accept", "comment": "好。"},
            },
        )
        p_rev, m_rev = schema.find_message(self.root, rev["id"])
        m_rev["status"] = "open"
        schema.write_message(p_rev, m_rev)

        pending_ids = {m["id"] for m in schema.list_messages(self.root, status="pending")}
        self.assertEqual(pending_ids, {c_open["id"], c_missing["id"], c_pending["id"]})
        self.assertEqual([m["id"] for m in schema.list_messages(self.root, status="running")], [c_running["id"]])
        self.assertEqual([m["id"] for m in schema.list_messages(self.root, status="done")], [c_done["id"]])
        self.assertEqual([m["id"] for m in schema.list_messages(self.root, status="error")], [c_err["id"]])
        self.assertEqual(schema.list_messages(self.root, kind="review", status="pending"), [])
        self.assertEqual(schema.list_messages(self.root, kind="reply", status="done"), [])

        # --status pending --json 保留原始 open / 缺字段，不改写
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["list", "--to", "codex", "--status", "pending", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        by_id = {row["id"]: row for row in parsed}
        self.assertEqual(by_id[c_open["id"]].get("status"), "open")
        self.assertNotIn("status", by_id[c_missing["id"]])

        # 空集文本与 JSON 输出
        buf_empty = io.StringIO()
        with contextlib.redirect_stdout(buf_empty):
            cli.main(["list", "--kind", "review", "--status", "pending"])
        self.assertEqual(buf_empty.getvalue().strip(), "没有留言。")
        buf_empty_json = io.StringIO()
        with contextlib.redirect_stdout(buf_empty_json):
            cli.main(["list", "--kind", "review", "--status", "pending", "--json"])
        self.assertEqual(json.loads(buf_empty_json.getvalue()), [])

        # 非法 status 报错退出 2
        with self.assertRaises(ValueError):
            schema.list_messages(self.root, status="open")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cli.main(["list", "--status", "open"])
            self.assertEqual(cm.exception.code, 2)

    def test_version_flag_matches_package_and_changelog(self) -> None:
        # 版本号只在 collab.__version__ 定义；--version、打包元数据和变更记录都要与它一致
        import collab

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(buf.getvalue().strip(), f"collab {collab.__version__}")

        repo = Path(__file__).resolve().parents[2]
        pyproject = repo / "pyproject.toml"
        if pyproject.is_file():
            text = pyproject.read_text(encoding="utf-8")
            self.assertIn('dynamic = ["version"]', text)
            self.assertIn('version = { attr = "collab.__version__" }', text)
        changelog = repo / "CHANGELOG.md"
        if changelog.is_file():
            self.assertIn(f"## [{collab.__version__}] - ", changelog.read_text(encoding="utf-8"))


class RunnerTests(CollabCase):
    def _make_relay(self) -> Path:
        relay = self.root / "fake_relay"
        (relay / "inbox").mkdir(parents=True)
        (relay / "outbox").mkdir(parents=True)
        return relay

    def test_codex_and_agy_argv(self) -> None:
        call = {
            "cli": "codex",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
            "sandbox": "workspace-write",
            "timeout_sec": 60,
        }
        argv = runners.codex_argv(call, "你好")
        self.assertIn("exec", argv)
        self.assertIn("workspace-write", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        agy = runners.agy_argv(
            {
                "cli": "agy",
                "cwd": str(self.root),
                "input_path": str(self.task),
                "timeout_sec": 90,
                "mode": "plan",
                "model": "gemini-4-hydrogen-high",
            }
        )
        self.assertIn("--prompt-file", agy)
        self.assertIn("--mode", agy)
        self.assertNotIn("--dangerously-skip-permissions", agy)

    def test_cursor_cli_defaults_to_plan_and_unwraps_result(self) -> None:
        import subprocess
        call = schema.validate_call({
            "cli": "cursor-cli",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
        })
        self.assertEqual(call["mode"], "plan")
        argv = runners.cursor_argv(call, "你好")
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertNotIn("--force", argv)
        self.assertNotIn("--yolo", argv)
        seen = {}

        def runner(argv, **kwargs):
            seen["argv"] = argv
            payload = '{"type":"result","is_error":false,"result":"审完了","session_id":"hidden"}\n'
            return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

        code, out, _err = runners.execute_call(call, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(out, "审完了")
        self.assertNotIn("session_id", out)
        self.assertNotIn("--force", seen["argv"])
        with self.assertRaises(ValueError):
            schema.validate_call({**call, "mode": "edit"})
        edited = schema.validate_call({**call, "mode": "edit", "sandbox": "workspace-write"})
        edit_argv = runners.cursor_argv(edited, "改文件")
        self.assertNotIn("--mode", edit_argv)
        self.assertNotIn("--force", edit_argv)

    def test_cursor_login_error_stops_before_the_task(self) -> None:
        def fake_run(argv, **kwargs):
            self.assertIn("status", argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"status":"unauthenticated","isAuthenticated":false}\n', stderr=""
            )

        with unittest.mock.patch("collab.runners.subprocess.run", fake_run):
            message = runners.cursor_login_error(str(Path.home() / ".local/bin/agent"))
        self.assertIn("agent login", message or "")
        call = schema.validate_call({
            "cli": "cursor-cli",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
        })
        with unittest.mock.patch("collab.runners.cursor_login_error", return_value=message):
            code, _out, err = runners.execute_call(call)
        self.assertEqual(code, 1)
        self.assertIn("agent login", err)

    def test_relay_routing_priority(self) -> None:
        self.assertIsNone(runners.resolve_agy_relay_dir())
        os.environ["COLLAB_AGY_RELAY_DIR"] = str(self.root / "q1")
        self.assertEqual(runners.resolve_agy_relay_dir(), self.root / "q1")
        os.environ["COLLAB_AGY_VIA_RELAY"] = "0"
        self.assertIsNone(runners.resolve_agy_relay_dir())
        os.environ["COLLAB_AGY_VIA_RELAY"] = "1"
        self.assertEqual(runners.resolve_agy_relay_dir(), self.root / "q1")
        os.environ.pop("COLLAB_AGY_RELAY_DIR", None)
        self.assertEqual(runners.resolve_agy_relay_dir(), Path(runners.DEFAULT_AGY_RELAY_DIR))
        os.environ["COLLAB_AGY_VIA_RELAY"] = "maybe"
        with self.assertRaises(ValueError):
            runners.resolve_agy_relay_dir()

    def test_relay_validation_rejects_bad_mode_and_invalid_model(self) -> None:
        relay = self._make_relay()
        base = {
            "cli": "agy",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
            "timeout_sec": 60,
        }
        with self.assertRaises(ValueError):
            runners.run_agy_via_relay({**base, "mode": "auto"}, relay)
        with self.assertRaises(ValueError):
            runners.run_agy_via_relay({**base, "model": "bad model!"}, relay)
        self.assertEqual(list((relay / "inbox").iterdir()), [])

    def test_relay_success_via_run_saved_and_default_model(self) -> None:
        relay = self._make_relay()
        os.environ["COLLAB_AGY_VIA_RELAY"] = "1"
        os.environ["COLLAB_AGY_RELAY_DIR"] = str(relay)
        msg = self.post_call(
            **{
                "from": "gemini",
                "to": "agy",
                "call": {
                    "cli": "agy",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                    "timeout_sec": 60,
                },
            }
        )
        seen_req: dict = {}

        def fake_sleep(_sec: float) -> None:
            for item in (relay / "inbox").glob("*.json"):
                seen_req.update(json.loads(item.read_text(encoding="utf-8")))
                job_id = item.stem
                item.unlink()
                (relay / "outbox" / f"{job_id}.json").write_text(
                    json.dumps({
                        "id": job_id,
                        "ok": True,
                        "status": "SUCCESS",
                        "text": "通了",
                        "conversation_id": "conv-123",
                    }, ensure_ascii=False),
                    encoding="utf-8",
                )

        # 第一次轮询时 inbox 已落盘，sleep 触发假消费者写出 outbox
        ticks = iter([0.0, 0.1, 0.2, 0.3])
        done = runners.run_saved(self.root, msg["id"], clock=lambda: next(ticks), sleeper=fake_sleep)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["exit_code"], 0)
        self.assertEqual(seen_req["model"], runners.AGY_MODEL)
        self.assertEqual(seen_req["prompt"], "只回复两个字：成功\n")
        self.assertNotIn("mode", seen_req)
        saved_out = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertTrue(saved_out["ok"])
        self.assertEqual(saved_out["text"], "通了")
        # 锁已释放
        lock_file = self.root / "inbox" / "agy" / f"{msg['id']}.json.lock"
        self.assertFalse(lock_file.exists())

    def test_relay_error_shapes_corrupt_wrong_id_and_oversized_json(self) -> None:
        relay = self._make_relay()
        call = {
            "cli": "agy",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
            "timeout_sec": 30,
        }

        def run_with_reply(reply_builder):
            def fake_sleep(_sec: float) -> None:
                for item in (relay / "inbox").glob("*.json"):
                    job_id = item.stem
                    item.unlink()
                    raw = reply_builder(job_id)
                    (relay / "outbox" / f"{job_id}.json").write_text(raw, encoding="utf-8")

            t = [0.0]

            def clock() -> float:
                val = t[0]
                t[0] += 5.0
                return val

            return runners.run_agy_via_relay(call, relay, clock=clock, sleeper=fake_sleep)

        # 1. 仅含 error 的失败包
        code, out, err = run_with_reply(lambda jid: json.dumps({"id": jid, "ok": False, "error": "agy 超时"}))
        self.assertEqual(code, 1)
        self.assertIn("agy 超时", err)
        self.assertEqual(json.loads(out)["ok"], False)

        # 2. AUTH 失败包
        code, out, err = run_with_reply(lambda jid: json.dumps({"id": jid, "ok": False, "status": "AUTH", "stderr_tail": "silent auth failed"}))
        self.assertEqual(code, 1)
        self.assertIn("silent auth failed", err)

        # 3. 错 ID
        code, _out, err = run_with_reply(lambda _jid: json.dumps({"id": "wrong-id", "ok": True}))
        self.assertEqual(code, 1)
        self.assertIn("不匹配", err)

        # 4. ok 为字符串 "false"（非布尔）
        code, _out, err = run_with_reply(lambda jid: json.dumps({"id": jid, "ok": "false"}))
        self.assertEqual(code, 1)
        self.assertIn("布尔值", err)

        # 5. 损坏 JSON 直至超时
        code, _out, err = run_with_reply(lambda _jid: "{not-json")
        self.assertEqual(code, 1)
        self.assertIn("损坏", err)

        # 6. 超长输出裁剪后仍为合法 JSON
        huge = "A" * (runners.MAX_OUTPUT_CHARS + 5000)
        code, out, _err = run_with_reply(lambda jid: json.dumps({"id": jid, "ok": True, "text": huge}))
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), runners.MAX_OUTPUT_CHARS)
        parsed = json.loads(out)
        self.assertTrue(parsed["truncated"])

    def test_relay_timeout_returns_124_and_late_reply_does_not_collide(self) -> None:
        relay = self._make_relay()
        call = {
            "cli": "agy",
            "input_path": str(self.task),
            "output_path": str(self.output),
            "cwd": str(self.root),
            "timeout_sec": 30,
        }
        now = [0.0]

        def clock() -> float:
            return now[0]

        def advance(dt: float) -> None:
            now[0] += max(dt, 15.0)

        code, _out, err = runners.run_agy_via_relay(call, relay, clock=clock, sleeper=advance)
        self.assertEqual(code, 124)
        self.assertIn("job_id=", err)
        # 模拟第一次任务迟到写入 outbox
        first_jobs = list((relay / "inbox").glob("*.json"))
        self.assertEqual(len(first_jobs), 1)
        first_id = first_jobs[0].stem
        first_jobs[0].unlink()
        (relay / "outbox" / f"{first_id}.json").write_text(
            json.dumps({"id": first_id, "ok": True, "text": "late"}), encoding="utf-8"
        )

        # 第二次执行拿到新的 job_id，不会串读迟到结果
        def consume_second(_dt: float) -> None:
            for item in (relay / "inbox").glob("*.json"):
                jid = item.stem
                self.assertNotEqual(jid, first_id)
                item.unlink()
                (relay / "outbox" / f"{jid}.json").write_text(
                    json.dumps({"id": jid, "ok": True, "text": "fresh"}), encoding="utf-8"
                )

        now[0] = 0.0
        code2, out2, _err2 = runners.run_agy_via_relay(call, relay, clock=clock, sleeper=consume_second)
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(out2)["text"], "fresh")

    def test_run_writes_output_and_refuses_second_run(self) -> None:
        message = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "call",
                "from": "cursor-cli",
                "to": "agy",
                "subject": "调用 API 通道",
                "call": {
                    "cli": "api",
                    "model": "demo-alias",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            },
        )

        def fake_api(model: str, prompt: str, timeout: int) -> str:
            self.assertEqual(model, "demo-alias")
            self.assertIn("成功", prompt)
            self.assertGreater(timeout, 0)
            return "成功"

        done = runners.run_saved(self.root, message["id"], api_complete=fake_api)
        self.assertEqual(done["status"], "done")
        self.assertEqual(self.output.read_text(encoding="utf-8").strip(), "成功")
        with self.assertRaises(RuntimeError):
            runners.run_saved(self.root, message["id"], api_complete=fake_api)

    def test_cli_post_and_list(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "cursor-cli",
                    "--to",
                    "codex",
                    "--subject",
                    "列出入口",
                    "--cli",
                    "codex",
                    "--input",
                    str(self.task),
                    "--output",
                    str(self.output),
                    "--cwd",
                    str(self.root),
                ]
            )
        self.assertEqual(code, 0)
        rows = schema.list_messages(self.root, sender="cursor-cli")
        self.assertEqual(len(rows), 1)
        with contextlib.redirect_stdout(io.StringIO()):
            shown = cli.main(["show", rows[0]["id"]])
        self.assertEqual(shown, 0)


class RegistryTests(CollabCase):
    def test_concurrent_processes_and_duplicate(self):
        binary = str(Path(__file__).resolve().parents[2] / "bin/collab")
        names = ["alpha", "beta", "alpha", "gamma"]
        processes = [subprocess.Popen([binary, "agent", "register", name, "--short", name[:2]],
                                      stderr=subprocess.PIPE) for name in names]
        for proc in processes:
            proc.communicate(timeout=10)
        self.assertEqual(sorted(proc.returncode for proc in processes), [0, 0, 0, 2])
        rows = json.loads(subprocess.check_output([binary, "agent", "list", "--json"]))
        self.assertEqual({row["id"] for row in rows}, set(schema.registry.DEFAULTS) | set(names))
        for row in rows:
            self.assertTrue((self.root / row["inbox"]).is_dir())
            self.assertTrue((self.root / row["cli_doc"]).is_file())

    def test_registration_retry_document_and_corruption(self):
        reg = schema.registry
        reg.read(self.root)
        row = reg.record("newbie", "新")
        with patch.object(reg, "write_json", side_effect=OSError):
            with self.assertRaises(OSError):
                reg.register(self.root, row)
        doc = self.root / row["cli_doc"]
        doc.write_text("已有说明")
        reg.register(self.root, row)
        self.assertEqual(doc.read_text(), "已有说明")
        (self.root / "linked").symlink_to(doc.parent)
        for bad in (reg.record("bad.id", "x"), reg.record("bad", "x", doc="../outside.md"),
                    reg.record("bad", "x", doc="linked/doc.md")):
            with self.assertRaises(ValueError):
                reg.register(self.root, bad)
        (self.root / "inbox/bad").symlink_to(doc.parent)
        with self.assertRaises(ValueError):
            reg.register(self.root, reg.record("bad", "x"))
        path = self.root / "agents.json"
        path.write_text("{broken")
        with self.assertRaises(ValueError):
            reg.read(self.root)
        self.assertEqual(path.read_text(), "{broken")

    def test_disabled_delivery_and_history(self):
        reg = schema.registry
        reg.register(self.root, reg.record("helper", "H"))
        call = self.post_call(to="helper")
        review = schema.post_message(self.root, dict(v=1, kind="review", to="cursor-cli", subject="review",
            review=dict(target_id=call["id"], verdict="accept", comment="ok"), **{"from": "helper"}))
        reply = dict(v=1, kind="reply", to="helper", subject="reply",
            reply=dict(target_id=review["id"], stance="accept", comment="ok"), **{"from": "cursor-cli"})
        schema.post_message(self.root, reply)
        self.assertEqual(cli.main(["agent", "disable", "helper"]), 0)
        with self.assertRaises(ValueError):
            schema.post_message(self.root, reply)
        with self.assertRaises(ValueError):
            self.post_call(**{"from": "helper"})
        self.assertEqual(len(schema.list_messages(self.root, to="helper")), 2)
        self.assertEqual(schema.find_message(self.root, review["id"])[1], review)
        self.assertEqual(cli.main(["agent", "enable", "helper"]), 0)
        self.post_call(to="helper")


class HelperModelTests(CollabCase):
    def setUp(self):
        from collab._test_vault import mock_vault
        mock_vault(self)
        super().setUp()
        from collab import helper_models
        self.models = helper_models
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.env = patch.dict(os.environ, HOME=str(Path(home.name).resolve()), TEST_HELPER_KEY="sentinel-key-7019")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.key = os.environ["TEST_HELPER_KEY"]
        self.base = "https://example.test:8443/v1"
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        for cm in (contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(self.stderr)):
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)

    def add(self, alias="custom", env=False):
        with patch("sys.stdin", io.StringIO(self.key + "\n")):
            return cli.main(["api", "add-model", alias, "--model", "Real-Model", "--base-url", self.base,
                             *(["--key-env", "TEST_HELPER_KEY"] if env else ["--key-stdin"])])

    def test_add_list_resolution_remove_and_private_permissions(self):
        self.assertEqual(self.add(), 0)
        path = self.models.credential_path(self.root, "custom")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        row, secret = self.models.resolve(self.root, "custom")
        self.assertEqual(secret, self.key)
        self.assertEqual(set(row), {"alias", "model_id", "base_url", "key_ref", "protocol"})
        self.assertEqual(cli.main(["api", "list-models"]), 0)
        self.assertNotIn("custom", schema.registry.read(self.root))
        self.assertFalse((self.root / "inbox/custom").exists())
        self.assertFalse(self.key in (self.root / "helper_models.json").read_text())
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.models.resolve(self.root, "custom")
        path.chmod(0o600)
        path.parent.chmod(0o755)
        with self.assertRaises(ValueError):
            self.models.resolve(self.root, "custom")
        path.parent.chmod(0o700)
        saved = path.with_suffix(".saved")
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises(ValueError):
            self.models.resolve(self.root, "custom")
        path.unlink()
        saved.rename(path)
        self.assertEqual(cli.main(["api", "remove-model", "custom"]), 0)
        self.assertFalse(path.exists())
        self.assertNotIn(self.key, self.stdout.getvalue() + self.stderr.getvalue())

    def test_vault_only_after_verified_migration_and_no_plaintext_fallback(self):
        from collab import peer_vault
        self.assertEqual(self.add(), 0)
        path = self.models.credential_path(self.root, "custom")
        self.assertNotIn(self.key, path.read_text())
        current = json.loads(path.read_text())
        account = self.models._account(path, current)
        old = dict(origin=current["origin"],key_ref=current["key_ref"],secret=self.key)
        path.write_text(json.dumps(old))
        with patch.object(peer_vault, "_backend", side_effect=RuntimeError(self.key)):
            with self.assertRaises(peer_vault.VaultError) as err:
                self.models.secure(self.root)
            self.assertNotIn(self.key,str(err.exception))
            self.assertEqual(json.loads(path.read_text()),old)
        saved = self.models.checkpoint(self.root, "isolated-test")
        self.assertNotIn(self.key, json.dumps(saved))
        self.assertEqual(peer_vault.get(saved[path.name]["account"]).decode(),self.key)
        self.assertEqual(self.models.secure(self.root),1)
        self.assertEqual(self.models.secure(self.root),0)
        self.assertNotIn(self.key,path.read_text())
        self.assertEqual(self.models.resolve(self.root,"custom")[1], self.key)
        with patch.object(peer_vault, "_backend", side_effect=RuntimeError(self.key)):
            with self.assertRaises(peer_vault.VaultError):
                self.models.resolve(self.root,"custom")
        self.assertEqual(self.add("byenv",env=True),0)
        self.assertEqual(self.models.secure(self.root),0)
        peer_vault.forget(account)
        self.assertEqual(self.models.resolve(self.root,"byenv")[1], self.key)

    def test_explicit_migration_from_owned_alias_of_same_moved_workspace(self):
        self.assertEqual(self.add(),0)
        old = Path(os.environ["HOME"]) / "formerly-here"
        old.symlink_to(self.root,target_is_directory=True)
        target = self.models.credential_path(self.root, "custom")
        prior = self.models._prior_path(self.root,"custom",old)
        self.assertNotEqual(target,prior)
        prior_data = json.loads(target.read_text())
        del prior_data["vault"]
        prior_data["secret"] = self.key
        target.rename(prior)
        prior.write_text(json.dumps(prior_data))
        self.assertEqual(self.models.binding_status(self.root)["missing"],1)
        self.assertEqual(self.models.binding_status(self.root,old)["previous"],1)
        self.assertEqual(self.models.secure(self.root),0)
        self.assertFalse(target.exists())
        with self.assertRaises(ValueError):
            self.models.secure(self.root,old.parent)
        wrong = dict(prior_data,origin=["https","unexpected.invalid",443])
        prior.write_text(json.dumps(wrong))
        with self.assertRaises(ValueError):
            self.models.secure(self.root,old)
        self.assertFalse(target.exists())
        prior.write_text(json.dumps(prior_data))
        backup = self.models.checkpoint(self.root,"test",old)
        self.assertNotIn(self.key,json.dumps(backup))
        self.assertEqual(self.models.secure(self.root,old),1)
        self.assertEqual(self.models.resolve(self.root,"custom")[1], self.key)
        self.assertEqual(self.models.secure(self.root,old),0)
        self.assertNotIn(self.key,prior.read_text()+target.read_text())
        self.assertEqual(self.models.binding_status(self.root,old)["current"],1)

    def test_tampering_blocked_before_network_for_both_key_sources(self):
        from collab import api_channel
        for env in (True, False):
            alias = "environment" if env else "stored"
            self.assertEqual(self.add(alias, env), 0)
            path = self.root / "helper_models.json"
            rows = json.loads(path.read_text())
            for field, replacement in (("base_url", "https://other.test/v1"),
                                        ("base_url", "https://example.test/v1"),
                                        ("base_url", "http://example.test:8443/v1"),
                                        ("key_ref", "env:OTHER")):
                changed = [dict(row, **{field: replacement}) if row["alias"] == alias else row for row in rows]
                path.write_text(json.dumps(changed))
                with patch.object(api_channel.Upstream, "open") as network:
                    self.assertNotEqual(cli.main(["api", "chat", alias, "hi"]), 0)
                    network.assert_not_called()
            path.write_text(json.dumps(rows))
        self.assertNotIn(self.key, self.stdout.getvalue() + self.stderr.getvalue())

    def test_call_redacts_errors_and_streamed_echo(self):
        import urllib.error
        from collab import api_channel
        self.assertEqual(self.add(), 0)
        args = ["api", "chat", "custom", "hello", "--thinking"]
        error = urllib.error.HTTPError(self.base, 403, self.key, {}, io.BytesIO(self.key.encode()))
        with patch.object(api_channel.Upstream, "open", side_effect=error):
            self.assertEqual(cli.main(args), 1)
        chunks = [{"choices": [{"delta": {"content": part, "reasoning_content": part}}]}
                  for part in (self.key[:4], self.key[4:])]
        data = "".join("data: " + json.dumps(c) + "\n" for c in chunks)
        def open_request(req, **kwargs):
            self.assertEqual(req.full_url, self.base + "/chat/completions")
            self.assertEqual(req.get_header("Authorization"), "Bearer " + self.key)
            self.assertEqual(json.loads(req.data)["model"], "Real-Model")
            return io.BytesIO(data.encode())
        with patch("urllib.request.OpenerDirector.open", side_effect=open_request):
            self.assertEqual(cli.main(args), 0)
        self.assertNotIn(self.key, self.stdout.getvalue() + self.stderr.getvalue())
        self.assertIn("HTTP 403", self.stderr.getvalue())

    def test_redirect_is_never_followed_and_http_requires_debug(self):
        import http.client
        import socket
        from collab import api_channel
        with patch.dict(os.environ, COLLAB_API_DEBUG_LOOPBACK="0", COLLAB_PLAN_DEBUG_LOOPBACK="0"):
            with self.assertRaises(ValueError):
                api_channel.Upstream(self.key, base="http://127.0.0.1")
        seen = []
        def connect(connection):
            seen.append(connection.host)
            connection.sock, peer = socket.socketpair()
            peer.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.2/leak\r\nContent-Length: 0\r\n\r\n")
            self.addCleanup(peer.close)
        with patch.dict(os.environ, COLLAB_API_DEBUG_LOOPBACK="1", no_proxy="*"):
            with self.assertRaises(ValueError):
                api_channel.Upstream(self.key, base="http://example.test")
            upstream = api_channel.Upstream(self.key, base="http://127.0.0.1")
            with patch.object(http.client.HTTPConnection, "connect", connect):
                with self.assertRaises(api_channel.urllib.error.HTTPError) as cm:
                    upstream.list_models()
                self.assertEqual(cm.exception.code, 302)
                cm.exception.close()
        self.assertEqual(seen, ["127.0.0.1"])

    def test_legacy_cli_flags_rejected_and_env_config(self):
        from collab import api_channel
        for flag in ("--api-key=secret", "--key-file=/tmp/k", "--env-file=/tmp/e"):
            self.assertEqual(api_channel.main([flag, "models"]), 2)
        self.assertEqual(api_channel.resolve_model("demo-model"), "demo-model")
        body = api_channel.prepare_body({"model": "demo-model", "messages": []})
        self.assertEqual(body["model"], "demo-model")
        self.assertEqual(body["max_tokens"], api_channel.DEFAULT_MAX_TOKENS)
        base, key, model = api_channel.load_default_api_config(
            environ={"COLLAB_API_BASE_URL": "https://api.example.test/v1/", "COLLAB_API_KEY": "api-secret-123", "COLLAB_API_MODEL": "m1"}
        )
        self.assertEqual(base, "https://api.example.test/v1")
        self.assertEqual(key, "api-secret-123")
        self.assertEqual(model, "m1")

    def test_run_saved_with_custom_helper_model(self):
        self.assertEqual(self.add("myhelper", env=True), 0)
        msg = self.post_call(
            **{
                "from": "cursor-cli",
                "to": "agy",
                "subject": "自定义辅助模型",
                "call": {
                    "cli": "api",
                    "model": "myhelper",
                    "input_path": str(self.task),
                    "output_path": str(self.output),
                    "cwd": str(self.root),
                },
            }
        )
        payload = json.dumps({"choices": [{"message": {"content": "辅助模型响应"}}]}).encode("utf-8")

        def open_request(req, **kwargs):
            self.assertEqual(req.full_url, self.base + "/chat/completions")
            self.assertEqual(req.get_header("Authorization"), "Bearer " + self.key)
            self.assertEqual(json.loads(req.data)["model"], "Real-Model")
            return io.BytesIO(payload)

        with patch("urllib.request.OpenerDirector.open", side_effect=open_request):
            done = runners.run_saved(self.root, msg["id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(self.output.read_text(encoding="utf-8").strip(), "辅助模型响应")


class AvailabilityTests(CollabCase):
    def test_live_quota_exhaustion_and_recovery(self) -> None:
        now = datetime(2026, 12, 1, 16, 0, 0).astimezone()
        future_5h = (now + timedelta(hours=2)).isoformat(timespec="seconds")
        future_wk = (now + timedelta(days=3)).isoformat(timespec="seconds")
        past_5h = (now - timedelta(minutes=10)).isoformat(timespec="seconds")

        schema.registry.register(self.root, schema.registry.record("planner", "Pl", quota="agy"))

        # 5h <= 0 且 reset_at 在未来 -> 不可用
        statuses = availability.check_all(
            self.root,
            now_dt=now,
            live_quotas={
                "codex": {
                    "available": True,
                    "quota_5h_remaining_pct": 0.0,
                    "quota_week_remaining_pct": 40.0,
                    "reset_5h_at": future_5h,
                    "reset_week_at": future_wk,
                },
                "agy": {
                    "available": True,
                    "quota_5h_remaining_pct": 60.0,
                    "quota_week_remaining_pct": 0.0,
                    "reset_at": future_wk,
                },
            },
        )
        self.assertFalse(statuses["codex"]["available"])
        self.assertEqual(statuses["codex"]["unavailable_reason"], "quota_exhausted")
        self.assertEqual(statuses["codex"]["available_at"], future_5h)
        self.assertFalse(statuses["agy"]["available"])
        self.assertEqual(statuses["agy"]["available_at"], future_wk)
        self.assertFalse(statuses["planner"]["available"])
        self.assertTrue(statuses["cursor-cli"]["available"])

        # reset_at 已在过去 -> 不因过期读数阻塞
        statuses_past = availability.check_all(
            self.root,
            now_dt=now,
            live_quotas={
                "codex": {
                    "available": True,
                    "quota_5h_remaining_pct": 0.0,
                    "quota_week_remaining_pct": 40.0,
                    "reset_5h_at": past_5h,
                    "reset_week_at": future_wk,
                },
                "agy": {"available": False},
            },
        )
        self.assertTrue(statuses_past["codex"]["available"])
        self.assertIsNone(statuses_past["codex"]["unavailable_reason"])
        self.assertIsNone(statuses_past["codex"]["available_at"])

    def test_parse_reset_at_and_run_saved_records_cooldown(self) -> None:
        base = datetime(2026, 12, 1, 16, 11, 0).astimezone()
        self.assertEqual(
            availability.parse_reset_at("You've hit your usage limit. Try again at 5:39 PM.", now=base),
            base.replace(hour=17, minute=39, second=0),
        )
        late = datetime(2026, 12, 1, 23, 30, 0).astimezone()
        self.assertEqual(
            availability.parse_reset_at("hit your usage limit, try again at 1:15 AM", now=late),
            (late + timedelta(days=1)).replace(hour=1, minute=15, second=0),
        )
        self.assertEqual(
            availability.parse_reset_at("rate limit exceeded without timestamp", now=base),
            base + timedelta(minutes=15),
        )
        self.assertEqual(
            availability.parse_reset_at("quota exceeded, retry after 300s", now=base),
            base + timedelta(minutes=5),
        )

        # code == 0 时即便 stdout 提到 rate limit 也不得标记冷却
        m_ok = self.post_call(subject="正常返回")
        with patch.object(runners, "execute_call", return_value=(0, "discussing rate limit docs", "")):
            res_ok = runners.run_saved(self.root, m_ok["id"])
        self.assertEqual(res_ok["status"], "done")
        self.assertTrue(availability.check_agent(self.root, "codex")["available"])

        # 普通失败不触发冷却
        m_err = self.post_call(subject="普通报错")
        with patch.object(runners, "execute_call", return_value=(1, "", "file not found")):
            res_err = runners.run_saved(self.root, m_err["id"], force=True)
        self.assertEqual(res_err["status"], "error")
        self.assertTrue(availability.check_agent(self.root, "codex")["available"])

        # 命中限流错误 -> 写入 .collab_availability.json
        m_limit = self.post_call(subject="撞限")
        with patch.object(
            runners,
            "execute_call",
            return_value=(1, "", "You've hit your usage limit. Try again at 11:59 PM."),
        ):
            res_limit = runners.run_saved(self.root, m_limit["id"], force=True)
        self.assertEqual(res_limit["status"], "error")
        self.assertTrue((self.root / availability.STATE_FILENAME).is_file())
        codex_status = availability.check_agent(self.root, "codex")
        self.assertFalse(codex_status["available"])
        self.assertEqual(codex_status["unavailable_reason"], "quota_exhausted")
        self.assertIsNotNone(codex_status["available_at"])

    def test_auto_recovery_by_expiry_live_quota_and_concurrent_writes(self) -> None:
        now = datetime(2026, 12, 1, 16, 0, 0).astimezone()
        avail_dt = now + timedelta(minutes=30)
        availability.record_cooldown(self.root, "codex", available_at=avail_dt, now_dt=now)

        # 未到期且实时额度为 0 -> 仍不可用
        st1 = availability.check_agent(
            self.root,
            "codex",
            now_dt=now + timedelta(minutes=5),
            live_quotas={"codex": {"available": True, "quota_5h_remaining_pct": 0.0, "quota_week_remaining_pct": 50.0}},
        )
        self.assertFalse(st1["available"])

        # 仅 5h > 0 但周额度仍为 0 -> 不提前恢复
        st2 = availability.check_agent(
            self.root,
            "codex",
            now_dt=now + timedelta(minutes=6),
            live_quotas={"codex": {"available": True, "quota_5h_remaining_pct": 50.0, "quota_week_remaining_pct": 0.0}},
        )
        self.assertFalse(st2["available"])

        # 5h 与周剩余额度均重新 > 0 -> 自动清理冷却并恢复可用
        st3 = availability.check_agent(
            self.root,
            "codex",
            now_dt=now + timedelta(minutes=7),
            live_quotas={"codex": {"available": True, "quota_5h_remaining_pct": 50.0, "quota_week_remaining_pct": 80.0}},
        )
        self.assertTrue(st3["available"])
        saved = json.loads((self.root / availability.STATE_FILENAME).read_text(encoding="utf-8"))
        self.assertNotIn("codex", saved["cooldowns"])

        # 到期自动恢复（无实时额度接口的 agent）
        availability.record_cooldown(self.root, "gemini", available_at=avail_dt, now_dt=now)
        self.assertFalse(availability.check_agent(self.root, "gemini", now_dt=now + timedelta(minutes=10))["available"])
        self.assertTrue(availability.check_agent(self.root, "gemini", now_dt=avail_dt)["available"])
        saved2 = json.loads((self.root / availability.STATE_FILENAME).read_text(encoding="utf-8"))
        self.assertNotIn("gemini", saved2["cooldowns"])

        # 并发写入不损坏状态文件
        def write_agent(ag: str) -> None:
            availability.record_cooldown(self.root, ag, available_at=avail_dt, now_dt=now)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(write_agent, ["codex", "agy", "gemini", "cursor-cli"]))
        final_state = json.loads((self.root / availability.STATE_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(set(final_state["cooldowns"]), {"codex", "agy", "gemini", "cursor-cli"})

    def test_cli_agent_list_post_call_and_run_with_force(self) -> None:
        future_dt = (datetime.now().astimezone() + timedelta(minutes=25)).replace(microsecond=0)
        availability.record_cooldown(self.root, "codex", available_at=future_dt, detail="hit your usage limit")

        # agent list --json 包含 available / unavailable_reason / available_at
        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json):
            rc = cli.main(["agent", "list", "--json"])
        self.assertEqual(rc, 0)
        rows = {row["id"]: row for row in json.loads(out_json.getvalue())}
        self.assertFalse(rows["codex"]["available"])
        self.assertEqual(rows["codex"]["unavailable_reason"], "quota_exhausted")
        self.assertEqual(rows["codex"]["available_at"], future_dt.isoformat(timespec="seconds"))
        self.assertTrue(rows["agy"]["available"])
        self.assertIsNone(rows["agy"]["unavailable_reason"])
        self.assertIsNone(rows["agy"]["available_at"])

        # post call --to codex 默认拒绝并打印提示与恢复时间
        err_post = io.StringIO()
        with contextlib.redirect_stderr(err_post):
            rc_reject = cli.main([
                "post", "call", "--from", "cursor-cli", "--to", "codex",
                "--subject", "受限派单", "--cli", "codex",
                "--input", str(self.task), "--output", str(self.output), "--cwd", str(self.root),
            ])
        self.assertEqual(rc_reject, 1)
        self.assertIn("不可用", err_post.getvalue())
        self.assertIn(future_dt.isoformat(timespec="seconds"), err_post.getvalue())
        self.assertEqual(schema.list_messages(self.root, to="codex"), [])

        # post call --force 显式覆盖
        out_post = io.StringIO()
        with contextlib.redirect_stdout(out_post):
            rc_force = cli.main([
                "post", "call", "--from", "cursor-cli", "--to", "codex",
                "--subject", "强制派单", "--cli", "codex",
                "--input", str(self.task), "--output", str(self.output), "--cwd", str(self.root),
                "--force",
            ])
        self.assertEqual(rc_force, 0)
        msg_id = out_post.getvalue().splitlines()[0].strip()

        # bin/collab run <id> 默认拒绝且不执行
        err_run = io.StringIO()
        with patch.object(runners, "execute_call") as exec_mock, contextlib.redirect_stderr(err_run):
            rc_run_reject = cli.main(["run", msg_id])
        self.assertEqual(rc_run_reject, 1)
        self.assertIn("不可用", err_run.getvalue())
        self.assertIn(future_dt.isoformat(timespec="seconds"), err_run.getvalue())
        exec_mock.assert_not_called()

        # bin/collab run <id> --force 显式覆盖并执行成功
        out_run = io.StringIO()
        with patch.object(runners, "execute_call", return_value=(0, "强跑完成", "")), contextlib.redirect_stdout(out_run):
            rc_run_force = cli.main(["run", msg_id, "--force"])
        self.assertEqual(rc_run_force, 0)
        self.assertEqual(schema.find_message(self.root, msg_id)[1]["status"], "done")
        self.assertEqual(self.output.read_text(encoding="utf-8").strip(), "强跑完成")


class ManualReportTests(CollabCase):
    def post_inbox_call(self, **overrides: object) -> dict:
        return self.post_call(**{
            "call": {"cli": None, "input_path": str(self.task), "output_path": str(self.output)},
            **overrides,
        })

    def post_report(self, call: dict, *options: str, sender: str | None = None) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["post", "report", "--from", sender or call["to"], "--target", call["id"], *options])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_done_delivers_redacted_report_and_updates_context_and_summary(self) -> None:
        call = self.post_inbox_call(subject="任" * schema.SUBJECT_MAX)
        self.assertIn("[手动·待推进]", projects.read_project_summary(self.root, "default")["text"])
        bearer_fixture = "fixture" * 3
        key_fixture = "sk-" + "example" * 3
        code, stdout, stderr = self.post_report(
            call, "--force", "--summary", f"核对通过 Bearer {bearer_fixture} {key_fixture}",
        )
        self.assertEqual(code, 0, stderr)
        report, = schema.list_messages(self.root, to=call["from"], kind="report")
        self.assertEqual(stdout.splitlines()[0], report["id"])
        self.assertEqual(report["from"], call["to"])
        self.assertEqual(report["subject"], ("回执：" + call["subject"])[:schema.SUBJECT_MAX])
        self.assertEqual(report["relates_to"], call["id"])
        self.assertEqual(report["report"]["summary"], "核对通过 Bearer *** sk-***")
        self.assertEqual(report["report"]["exit_code"], 0)
        self.assertNotIn("run_id", report["report"])
        self.assertEqual(schema.find_message(self.root, call["id"])[1], {
            **call, "status": "done", "finished_at": report["created_at"], "exit_code": 0,
        })

        context = mail.build_context(self.root, "default", call["from"], load_ids=[report["id"]])
        timeline = {row["id"]: row for row in context["timeline"]}
        self.assertEqual(timeline[call["id"]]["status_label"], "done")
        self.assertEqual(timeline[report["id"]]["lane"], "received")
        self.assertEqual(timeline[report["id"]]["thread_id"], call["id"])
        self.assertEqual(context["loaded"][0]["summary"], report["report"]["summary"])
        project_summary = projects.read_project_summary(self.root, "default")["text"]
        self.assertIn(f"[历史 · done]` `{call['id']}`", project_summary)
        self.assertNotIn("[手动·待推进]", project_summary)

    def test_report_options_and_exit_code_defaults(self) -> None:
        home = self.root / "test-home"
        home.mkdir()
        output = home / "result.txt"
        output.write_text("检查结果\n", encoding="utf-8")
        summary_file = self.root / "summary.txt"
        summary_file.write_text("未能完成\n请重新提交\n", encoding="utf-8")
        body_file = self.root / "body.txt"
        body_file.write_text("已中止。\nBearer " + "example" * 3, encoding="utf-8")
        for status, exit_code, options, expected_summary in (
            ("error", 1, ["--summary-file", str(summary_file)], "未能完成 请重新提交"),
            ("cancelled", None, ["--body-file", str(body_file)], "已中止。 Bearer ***"),
            ("done", 0, ["--body", "检查完成。"], "检查完成。"),
        ):
            with self.subTest(status=status), patch.object(schema, "HOME_ROOT", home):
                call = self.post_inbox_call(visibility="participants")
                code, stdout, stderr = self.post_report(
                    call, "--force", "--status", status, "--output", str(output), "--duration", "3",
                    "--to", call["from"], "--subject", "处理结果", "--tag", "result", "--project", "default",
                    *options,
                )
                self.assertEqual(code, 0, stderr)
                _, report = schema.find_message(self.root, stdout.splitlines()[0])
                self.assertEqual(report["subject"], "处理结果")
                self.assertEqual(report["visibility"], "participants")
                self.assertEqual(report["tags"], ["result"])
                self.assertEqual(report["report"], {
                    "target_id": call["id"], "status": status, "exit_code": exit_code,
                    "duration_sec": 3, "output_path": str(output), "summary": expected_summary,
                })
                if status == "cancelled":
                    self.assertEqual(report["body"], "已中止。\nBearer ***")
                self.assertEqual(schema.find_message(self.root, call["id"])[1], {
                    **call, "status": status, "finished_at": report["created_at"], "exit_code": exit_code,
                })

    def test_rejects_invalid_reports_without_updating_call(self) -> None:
        bound = self.post_call()
        call = self.post_inbox_call(visibility="participants")
        home = self.root / "test-home"
        home.mkdir()
        with patch.object(schema, "HOME_ROOT", home):
            for target, sender, options, error in (
                (bound, bound["to"], [], "已绑定可执行 CLI"),
                (call, call["from"], [], "原 call 的收件人"),
                (call, call["to"], ["--to", call["to"]], "原发件人"),
                (call, call["to"], ["--output", str(home / "missing.txt")], "不是已存在的文件"),
                (call, call["to"], ["--output", str(self.task)], "当前用户主目录下"),
                (call, call["to"], ["--visibility", "project"], "不能放宽"),
                (call, call["to"], ["--summary", "", "--summary-file", str(self.task)], "只能用一个"),
                (call, call["to"], ["--duration", "-1"], "非负整数"),
            ):
                with self.subTest(error=error):
                    code, stdout, stderr = self.post_report(target, "--force", *options, sender=sender)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(error, stderr)
                    self.assertEqual(stdout, "")
                    self.assertEqual(schema.find_message(self.root, target["id"])[1], target)
            self.assertEqual(schema.list_messages(self.root, kind="report"), [])

        with patch.object(availability, "check_all", return_value={call["from"]: {"available": False}}):
            code, _, stderr = self.post_report(call)
            self.assertEqual(code, 1, stderr)
            self.assertIn("--force", stderr)
            self.assertEqual(self.post_report(call, "--force")[0], 0)
        code, _, stderr = self.post_report(call, "--force", "--status", "error")
        self.assertEqual(code, 2, stderr)
        self.assertIn("已处于终态", stderr)
        report, = schema.list_messages(self.root, kind="report")
        self.assertEqual(report["report"]["status"], "done")
        code, _, stderr = self.post_report(report, "--force")
        self.assertEqual(code, 2, stderr)
        self.assertIn("kind=call", stderr)

    def test_schema_finalizes_only_new_inbox_reports_without_run_id(self) -> None:
        inbox = self.post_inbox_call()
        runner_bound = self.post_call()
        raw = {
            "v": 1, "kind": "report", "from": inbox["to"], "to": inbox["from"], "subject": "处理结果",
            "report": {"target_id": inbox["id"], "status": "error", "output_path": ""},
        }
        schema.assemble_message(raw, self.root, new=True)
        for call, report in (
            (inbox, {**raw["report"], "run_id": "run_example01"}),
            (runner_bound, {**raw["report"], "target_id": runner_bound["id"]}),
        ):
            schema.post_message(self.root, {**raw, "report": report})
            self.assertEqual(schema.find_message(self.root, call["id"])[1], call)

        report = schema.post_message(self.root, raw)
        self.assertEqual(schema.find_message(self.root, inbox["id"])[1], {
            **inbox, "status": "error", "finished_at": report["created_at"], "exit_code": 1,
        })
        schema.assemble_message(report, self.root, new=False)
        with self.assertRaisesRegex(ValueError, "已处于终态"):
            schema.post_message(self.root, raw)

    def test_guide_lists_report_after_inbox_call(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), patch.object(availability, "check_all", return_value={}):
            self.assertEqual(cli.main(["guide", "--json"]), 0)
        guide = json.loads(stdout.getvalue())
        onboarding = guide["onboarding"]
        self.assertIn("collab post report", onboarding["inbox_only"])
        self.assertTrue(onboarding["post_report_inbox"].endswith(
            "post report --from <your_id> --target <call_id> --status done --summary '<结果摘要>'"
        ))

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), patch.object(cli.adapters, "build_guide", return_value=guide):
            self.assertEqual(cli.main(["guide"]), 0)
        lines = stdout.getvalue().splitlines()
        index = lines.index(f"     {onboarding['post_call_inbox']}")
        self.assertEqual(lines[index + 1].strip(), onboarding["post_report_inbox"])
        setup_line = next(line for line in lines if "setup --client auto" in line)
        self.assertNotIn("#", setup_line)


class ReportFeedbackTests(CollabCase):
    def test_error_report_summary_redacts_before_keeping_tail(self) -> None:
        sensitive_value = "x" * 350 + "example-suffix"
        stderr = "前置日志\n" * 100 + sensitive_value + "\nRan 34 tests\n\nOK"
        with patch.dict(os.environ, {"COLLAB_TEST_SECRET": sensitive_value}):
            summary = runners._extract_report_summary(
                self.root, {"status": "error", "exit_code": 1}, stderr=stderr,
            )
        self.assertTrue(summary.startswith("..."))
        self.assertTrue(summary.endswith("*** Ran 34 tests OK"))
        self.assertNotIn("example-suffix", summary)

    def test_timeout_report_summary_uses_duration_and_keeps_tail(self) -> None:
        message = {
            "status": "error",
            "exit_code": 124,
            "started_at": "2026-12-01T10:00:00+00:00",
            "finished_at": "2026-12-01T10:08:02+00:00",
            "call": {"timeout_sec": 900},
        }
        prefix = "执行超时 (482s, exit_code=124)"
        self.assertEqual(runners._extract_report_summary(self.root, {**message, "stderr_tail": " 执行超时\n"}), prefix)
        summary = runners._extract_report_summary(
            self.root, message, stdout=json.dumps({"error": "前置日志 " * 100 + "Ran 34 tests OK"}),
        )
        self.assertTrue(summary.startswith(prefix + "：..."))
        self.assertTrue(summary.endswith("Ran 34 tests OK"))
        self.assertLessEqual(len(summary), runners._REPORT_SUMMARY_CHARS)
        self.assertEqual(
            runners._extract_report_summary(self.root, {**message, "finished_at": None}),
            "执行超时 (900s, exit_code=124)",
        )
        self.assertEqual(
            runners._extract_report_summary(self.root, {**message, "finished_at": None, "call": {"timeout_sec": True}}),
            "执行超时 (exit_code=124)",
        )

    def test_context_and_summary_project_latest_review_of_timed_out_call(self) -> None:
        call = self.post_call()
        call_id = call["id"]
        with patch.object(runners, "execute_call", return_value=(124, "", "执行超时")):
            finished = runners.run_saved(self.root, call_id, force=True)
        self.assertEqual(finished["status"], "error")
        report, = schema.list_messages(self.root, kind="report")
        report_id = report["id"]

        def context() -> dict:
            return mail.build_context(self.root, "default", "cursor-cli", load_ids=[call_id, report_id])

        timeline = {row["id"]: row for row in context()["timeline"]}
        self.assertEqual(timeline[call_id]["status_label"], "timeout")
        self.assertEqual(timeline[report_id]["status_label"], "timeout")

        # 同一秒的评价按完整 ID 决定先后。
        for index, verdict in enumerate(("accept", "revise", "accept", "reject"), start=1):
            with self.subTest(verdict=verdict), patch.object(schema, "now_iso", return_value="2026-12-02T00:00:00+00:00"):
                schema.post_message(self.root, {
                    "v": 1, "id": f"review-{index}", "kind": "review",
                    "from": call["from"], "to": call["to"], "subject": "检查产出",
                    "review": {"target_id": call_id, "verdict": verdict, "comment": "评价当前产出"},
                })
                partial = verdict == "accept"
                projected = context()
                timeline = {row["id"]: row for row in projected["timeline"]}
                label = "timeout·部分完成" if partial else "timeout"
                for message_id in (call_id, report_id):
                    self.assertEqual(timeline[message_id]["status"], "error")
                    self.assertEqual(timeline[message_id]["status_label"], label)
                self.assertEqual(timeline[call_id]["latest_verdict"], verdict)
                self.assertEqual(timeline[call_id]["completion_state"], "partial" if partial else None)
                for loaded in projected["loaded"]:
                    self.assertTrue(loaded["is_timeout"])
                    self.assertEqual(loaded["completion_state"], "partial" if partial else None)
                summary = projects.read_project_summary(self.root, "default")["text"]
                self.assertIn(f"[历史 · {label}]", summary)

                matches = mail.build_context(self.root, "default", "cursor-cli", kind="report", search="部分完成")
                self.assertEqual(matches["matched"], int(partial))
                if partial:
                    self.assertEqual(matches["threads"][0]["latest_status"], label)

        summary_path = self.root / "projects" / "default" / "summary.md"
        summary_path.write_text("<!-- collab summary visibility v1 -->\n[历史 · error]\n", encoding="utf-8")
        rebuilt = projects.read_project_summary(self.root, "default")
        self.assertTrue(rebuilt["rebuilt"])
        self.assertIn("[历史 · timeout]", rebuilt["text"])

    def test_private_call_report_inherits_visibility_and_cannot_widen(self) -> None:
        call = self.post_call(visibility="participants")
        with patch.object(runners, "execute_call", return_value=(0, "示例产出", "")):
            self.assertEqual(runners.run_saved(self.root, call["id"])["status"], "done")
        report, = schema.list_messages(self.root, kind="report")
        self.assertEqual(report["report"]["target_id"], call["id"])
        self.assertEqual(report["visibility"], "participants")
        raw = {key: value for key, value in report.items() if key not in ("id", "created_at")}
        with self.assertRaisesRegex(ValueError, "不能放宽"):
            schema.post_message(self.root, {**raw, "visibility": "project"})

    def test_report_schema_validation_and_self_loop(self) -> None:
        self_call = self.post_call(**{"from": "codex", "to": "codex", "subject": "自发自收"})
        rep = schema.post_message(
            self.root,
            {
                "v": 1,
                "kind": "report",
                "from": "codex",
                "to": "codex",
                "subject": "回执：自发自收",
                "relates_to": self_call["id"],
                "report": {
                    "target_id": self_call["id"],
                    "status": "done",
                    "exit_code": 0,
                    "duration_sec": 2,
                    "output_path": str(self.output),
                    "summary": "自发自收正常",
                },
            },
        )
        self.assertEqual(rep["kind"], "report")
        self.assertEqual(rep["relates_to"], self_call["id"])
        self.assertTrue((self.root / "inbox" / "codex" / f"{rep['id']}.json").is_file())

        # summary > 400 字、非法 status、bool exit_code、错误方向、指向非 call 均被拒绝
        for bad_report in (
            {
                "target_id": self_call["id"],
                "status": "done",
                "exit_code": 0,
                "duration_sec": 1,
                "output_path": str(self.output),
                "summary": "字" * 401,
            },
            {
                "target_id": self_call["id"],
                "status": "running",
                "exit_code": 0,
                "duration_sec": 1,
                "output_path": str(self.output),
                "summary": "bad",
            },
            {
                "target_id": self_call["id"],
                "status": "done",
                "exit_code": True,
                "duration_sec": 1,
                "output_path": str(self.output),
                "summary": "bad bool",
            },
            {
                "target_id": self_call["id"],
                "status": "done",
                "exit_code": 0,
                "duration_sec": 1,
                "output_path": str(self.output),
                "summary": "extra",
                "unexpected": 1,
            },
        ):
            with self.assertRaises(ValueError):
                schema.post_message(
                    self.root,
                    {
                        "v": 1,
                        "kind": "report",
                        "from": "codex",
                        "to": "codex",
                        "subject": "坏回执",
                        "report": bad_report,
                    },
                )

        # 方向错误（必须由 call.to 发回 call.from）
        cross_call = self.post_call(**{"from": "cursor-cli", "to": "codex", "subject": "跨代理"})
        with self.assertRaises(ValueError):
            schema.post_message(
                self.root,
                {
                    "v": 1,
                    "kind": "report",
                    "from": "agy",
                    "to": "cursor-cli",
                    "subject": "冒名回执",
                    "report": {
                        "target_id": cross_call["id"],
                        "status": "done",
                        "exit_code": 0,
                        "duration_sec": 0,
                        "output_path": str(self.output),
                        "summary": "冒名",
                    },
                },
            )

    def test_done_error_cancelled_auto_report_redaction_list_and_pulse(self) -> None:
        from collab import pulse

        # 先建立 cursor 的 pulse 基线
        p0 = pulse.check_pulse(self.root, agent="cursor-cli", commit=True)
        self.assertTrue(p0["ok"])

        # 1. done（JSON text 字段 + 超过 300 字截断 + 敏感凭据脱敏）
        call_done = self.post_call(**{"from": "cursor-cli", "to": "codex", "subject": "JSON产出任务"})
        long_json = json.dumps(
            {
                "id": "job-1",
                "ok": True,
                "text": "Authorization: Bearer secret-bearer-999999 sk-abcdefghijklmnop env-secret-value-12345 "
                + ("成" * 350),
            },
            ensure_ascii=False,
        )
        with patch.dict(os.environ, {"MY_TEST_API_KEY": "env-secret-value-12345"}):
            with patch.object(runners, "execute_call", return_value=(0, long_json, "")):
                done_msg = runners.run_saved(self.root, call_done["id"])
        self.assertEqual(done_msg["status"], "done")

        # collab list --to cursor 与 collab pulse --agent cursor 均可检测到新回执
        list_buf = io.StringIO()
        with contextlib.redirect_stdout(list_buf):
            self.assertEqual(cli.main(["list", "--to", "cursor-cli", "--kind", "report", "--json"]), 0)
        reports_done = json.loads(list_buf.getvalue())
        self.assertEqual(len(reports_done), 1)
        rep_done = reports_done[0]
        self.assertEqual(rep_done["from"], "codex")
        self.assertEqual(rep_done["to"], "cursor-cli")
        self.assertEqual(rep_done["relates_to"], call_done["id"])
        self.assertEqual(rep_done["report"]["target_id"], call_done["id"])
        self.assertEqual(rep_done["report"]["status"], "done")
        self.assertEqual(rep_done["report"]["exit_code"], 0)
        self.assertIsInstance(rep_done["report"]["duration_sec"], int)
        self.assertEqual(rep_done["report"]["output_path"], str(self.output.resolve()))
        self.assertLessEqual(len(rep_done["report"]["summary"]), 300)
        self.assertNotIn("secret-bearer-999999", rep_done["report"]["summary"])
        self.assertNotIn("sk-abcdefghijklmnop", rep_done["report"]["summary"])
        self.assertNotIn("env-secret-value-12345", rep_done["report"]["summary"])
        self.assertIn("Bearer ***", rep_done["report"]["summary"])

        pulse_buf = io.StringIO()
        with contextlib.redirect_stdout(pulse_buf):
            self.assertEqual(cli.main(["pulse", "--agent", "cursor-cli", "--json"]), 0)
        pulse_res = json.loads(pulse_buf.getvalue())
        self.assertTrue(pulse_res["changed"])
        self.assertEqual([c["id"] for c in pulse_res["changes"]], [rep_done["id"]])
        self.assertEqual(pulse_res["changes"][0]["kind"], "report")

        # 2. error（从 stderr_tail 提取并脱敏）
        call_err = self.post_call(**{"from": "gemini", "to": "codex", "subject": "报错任务"})
        with patch.dict(os.environ, {"MY_ERR_TOKEN": "tok-super-secret-8888"}):
            with patch.object(
                runners,
                "execute_call",
                return_value=(1, "", "调用失败 token=tok-super-secret-8888 找不到文件"),
            ):
                err_msg = runners.run_saved(self.root, call_err["id"], force=True)
        self.assertEqual(err_msg["status"], "error")
        err_reports = schema.list_messages(self.root, to="gemini", kind="report")
        self.assertEqual(len(err_reports), 1)
        self.assertEqual(err_reports[0]["report"]["status"], "error")
        self.assertEqual(err_reports[0]["report"]["exit_code"], 1)
        self.assertNotIn("tok-super-secret-8888", err_reports[0]["report"]["summary"])
        self.assertIn("找不到文件", err_reports[0]["report"]["summary"])

        # 3. cancelled（运行中被 cancel_call 中止后落盘 cancelled，自动投递 report）
        call_cancel = self.post_call(**{"from": "agy", "to": "codex", "subject": "待中止任务"})
        started_ev, release_ev = threading.Event(), threading.Event()

        def slow_exec(*_args, **_kwargs):
            started_ev.set()
            self.assertTrue(release_ev.wait(5))
            return 0, "不会落盘", ""

        with patch.object(runners, "execute_call", slow_exec), ThreadPoolExecutor(1) as pool:
            fut = pool.submit(runners.run_saved, self.root, call_cancel["id"], force=True)
            try:
                self.assertTrue(started_ev.wait(5))
                runners.cancel_call(self.root, call_cancel["id"], "用户点中止")
            finally:
                release_ev.set()
            cancelled_msg = fut.result(timeout=5)
        self.assertEqual(cancelled_msg["status"], "cancelled")
        cancel_reports = schema.list_messages(self.root, to="agy", kind="report")
        self.assertEqual(len(cancel_reports), 1)
        self.assertEqual(cancel_reports[0]["report"]["target_id"], call_cancel["id"])
        self.assertEqual(cancel_reports[0]["report"]["status"], "cancelled")
        self.assertIn("用户点中止", cancel_reports[0]["report"]["summary"])

    def test_no_feedback_flag_and_report_failure_isolation(self) -> None:
        # --no-feedback 不投递 report
        call_nf = self.post_call(**{"from": "cursor-cli", "to": "codex", "subject": "静默执行"})
        out_buf = io.StringIO()
        with patch.object(runners, "execute_call", return_value=(0, "静默完成", "")), contextlib.redirect_stdout(out_buf):
            rc = cli.main(["run", call_nf["id"], "--no-feedback"])
        self.assertEqual(rc, 0)
        self.assertEqual(schema.find_message(self.root, call_nf["id"])[1]["status"], "done")
        self.assertEqual(schema.list_messages(self.root, to="cursor-cli", kind="report"), [])

        # 回执投递失败不覆盖原 call 终态
        call_fail_rep = self.post_call(**{"from": "cursor-cli", "to": "codex", "subject": "回执失败隔离"})
        with patch.object(runners, "execute_call", return_value=(0, "主体成功", "")):
            with patch.object(schema, "post_message", side_effect=OSError("模拟 inbox 写入失败")):
                done_msg = runners.run_saved(self.root, call_fail_rep["id"], force=True)
        self.assertEqual(done_msg["status"], "done")
        self.assertEqual(done_msg["exit_code"], 0)
        persisted = schema.find_message(self.root, call_fail_rep["id"])[1]
        self.assertEqual(persisted["status"], "done")
        self.assertEqual(self.output.read_text(encoding="utf-8").strip(), "主体成功")
        self.assertEqual(schema.list_messages(self.root, to="cursor-cli", kind="report"), [])


if __name__ == "__main__":
    unittest.main()
