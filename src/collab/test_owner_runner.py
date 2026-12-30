"""Synthetic owner runs. No account, real model CLI, real test executable or network."""
from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collab import (owner_runner as owner, peer_checks, peer_cursor, peer_direct, peer_mac,
                    peer_project, peer_store, peer_worker, projects, registry)
from collab.peer_model import ACTORS, AGY, CLAUDE, CODEX, GROK, LINUX_PROJECT, PROJECTS
from collab.test_peer_projects import CHECKS, CHANGED, SPEC, rows

# The child reads exactly the protocol input. The simulated reply was generated
# locally by this test, never by interpreting the prompt, a file or a test.
_FAKE_MODEL = r"""
import json, os, sys, time
raw = sys.stdin.read()
assert not os.listdir('.')
assert 'COLLAB_ROOT' not in os.environ
assert sys.argv[1] in ('agy', 'codex', 'cursor')
if sys.argv[1] == 'agy':
    event = json.loads(raw)
    assert event['event'] == 'user'
    assert len(raw.splitlines()) == 1
    raw = event['message']['content']
key, rest = raw.split('\n', 1)
assert 'tool' in key
data = json.loads(rest)
assert set(data) in ({'message'}, {'prompt','criteria','files','tests','writable'})
if sys.argv[2] == 'hang':
    time.sleep(30)
if sys.argv[2] == 'fail':
    sys.stderr.write('network unavailable /private/tmp/do-not-leak password=private-example')
    sys.exit(1)
print(sys.argv[3])
"""

_FAKE_CHECK = r"""
import os, sys
assert os.path.isfile(sys.argv[1])
assert 'COLLAB_ROOT' not in os.environ
print('COLLAB-TEST [1, 1, 0, 0]' if sys.argv[2] == 'ok' else 'COLLAB-TEST [1, 0, 1, 0]')
"""


class Restricted(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir(mode=0o700)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {
            "HOME": str(self.base), "COLLAB_ROOT": str(self.root),
            "COLLAB_PRIVATE_DIR": str(self.base/"private"),
        }))
        self.stack.enter_context(patch.object(sys, "platform", "darwin"))
        self.stack.enter_context(patch.object(peer_mac, "binary", return_value=Path(sys.executable)))
        self.cli = self.base / ".local/share/cursor-agent/versions/test/cursor-agent"
        self.cli.parent.mkdir(mode=0o700, parents=True)
        self.cli.touch(mode=0o700)
        (self.cli.parent/"node").touch(mode=0o700)
        self.stack.enter_context(patch.object(peer_worker, "cursor_binary", return_value=str(self.cli)))
        self.stack.enter_context(patch.object(peer_cursor, "BWRAP", sys.executable))
        self.stack.enter_context(patch.object(peer_mac, "invocation", side_effect=self.fake_mac))
        self.stack.enter_context(patch.object(peer_worker, "invocation", side_effect=self.fake_linux))
        self.stack.enter_context(patch.object(peer_checks, "_runtime", return_value=(Path(sys.executable), self.base)))
        self.stack.enter_context(patch.object(peer_checks, "_command", side_effect=self.check_command))
        self.stack.enter_context(patch.object(peer_checks, "_stdin",
                                              side_effect=lambda: contextlib.nullcontext(subprocess.DEVNULL)))
        self.stack.enter_context(patch.object(peer_checks, "_rss_probe", return_value=None))
        self.stack.enter_context(patch.object(peer_project, "save", side_effect=AssertionError("no materialization")))
        self.real_popen = subprocess.Popen
        self.stack.enter_context(patch.object(peer_worker.subprocess, "Popen", side_effect=self.launch))
        self.processes, self.checked, self.jobs = [], [], []
        self.behaviour = "ok"
        self.reply = "合成回答"
        self.prelude = []
        self.pass_checks = True
        self.project = projects.ensure_default(self.root)["id"]

    def stream(self, action):
        if action == CODEX:
            final = [dict(type="item.completed", item=dict(type="agent_message", text=self.reply)),
                     dict(type="turn.completed")]
        elif action == AGY:
            final = [dict(event="result", result=dict(status="SUCCESS", response=self.reply))]
        else:
            final = [dict(type="result", result=self.reply, is_error=False)]
        return "\n".join(json.dumps(row, ensure_ascii=False) for row in [*self.prelude, *final])

    @contextlib.contextmanager
    def fake_mac(self, action):
        self.assertIn(action, (CODEX, AGY, GROK, CLAUDE))
        with tempfile.TemporaryDirectory(dir=self.base) as work:
            actor = {CODEX: "codex", AGY: "agy"}.get(action, "cursor")
            self.jobs.append(Path(work))
            yield ([sys.executable, "-I", "-B", "-S", "-c", _FAKE_MODEL],
                   [actor, self.behaviour, self.stream(action)], {"HOME":work}, work)

    @contextlib.contextmanager
    def fake_linux(self, program, prompt):
        self.assertEqual(program, str(self.cli))
        self.assertIsNone(prompt)
        with tempfile.TemporaryDirectory(dir=self.base) as work:
            self.jobs.append(Path(work))
            args = [sys.executable, "-I", "-B", "-S", "-c", _FAKE_MODEL,
                    "cursor", self.behaviour, self.stream(LINUX_PROJECT)]
            yield args, {"HOME":work}, work

    def launch(self, args, **kw):
        self.assertEqual(args[:5], [sys.executable, "-I", "-B", "-S", "-c"])
        self.assertIn(args[5], (_FAKE_MODEL, _FAKE_CHECK))
        self.assertTrue(kw["start_new_session"])
        self.assertNotIn("shell", kw)
        self.assertNotIn("COLLAB_ROOT", kw["env"])
        self.assertFalse(Path(kw["cwd"]).is_relative_to(self.root))
        self.assertNotIn("APPROVED_BODY", " ".join(args))
        self.assertNotIn("APPROVED_BODY", str(kw["env"]))
        process = self.real_popen(args, **kw)
        self.processes.append(process)
        return process

    def check_command(self, framework, name, folder):
        self.assertEqual(framework, peer_project.framework(name))
        self.assertFalse(folder.is_relative_to(self.root))
        self.assertNotIn(folder, self.checked)
        self.checked.append(folder)
        expected = {**peer_project.updated(SPEC, CHANGED), **CHECKS}
        observed = {}
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
                observed[path.relative_to(folder).as_posix()] = path.read_text()
        self.assertEqual(observed, expected)
        return [sys.executable, "-I", "-B", "-S", "-c", _FAKE_CHECK, name, "ok" if self.pass_checks else "bad"]

    def catalog(self):
        return {row["agent"]: row for row in owner.targets(self.root, self.project)}

    def call(self, action=CODEX, mode="question", body="APPROVED_BODY", bundle=None, cancelled=lambda:False, **kw):
        return owner.run(self.root, self.project, kw.get("agent", ACTORS[action]), action, mode, body, bundle, cancelled)

    def test_discovery_is_read_only_and_binds_platform_model_and_policy(self):
        before = {p.relative_to(self.root) for p in self.root.rglob("*")}
        self.assertEqual(owner.targets(self.base / "missing", "default"), [])
        self.assertEqual(owner.targets(self.root, "unknown"), [])
        catalog = self.catalog()
        self.assertEqual(set(a for a, r in catalog.items() if "task" in r["modes"]),
                         {"cursor-grok", "cursor-claude", "agy", "codex"})
        self.assertEqual(catalog["codex"]["model"], "CLI 默认")
        self.assertEqual(catalog["cursor-grok"]["model"], peer_mac.MODELS[GROK])
        self.assertNotEqual(catalog["cursor-grok"]["policy"], catalog["cursor-claude"]["policy"])
        self.assertEqual(catalog["gemini"]["action"], "")
        self.assertEqual(catalog["gemini"]["modes"], ["note", "append"])
        self.assertEqual(catalog, self.catalog())
        with patch.dict(peer_mac.MODELS, {GROK:"changed-local-model"}):
            self.assertNotEqual(catalog["cursor-grok"]["policy"], self.catalog()["cursor-grok"]["policy"])
        with patch.object(peer_mac, "binary", side_effect=FileNotFoundError("/private/example")):
            self.assertEqual(self.catalog()["codex"]["modes"], ["note", "append"])
            with self.assertRaises(owner.Reject):
                self.call()
        with patch.object(sys, "platform", "linux"):
            linux = self.catalog()
            self.assertEqual(set(a for a, r in linux.items() if "task" in r["modes"]), {"cursor-cli"})
            self.assertEqual(linux["cursor-cli"]["model"], "CLI 默认")
            self.assertEqual(linux["cursor-cli"]["action"], LINUX_PROJECT)
        self.assertEqual(before, {p.relative_to(self.root) for p in self.root.rglob("*")})
        self.assertEqual(self.processes, [])

    def test_only_a_registered_identity_can_read_an_alias_mailbox(self):
        alias = "cursor-grok"
        before = self.catalog()[alias]
        self.assertEqual(before["modes"], ["question", "task"])
        self.assertEqual(peer_direct._targets([before], [GROK]), [before])
        self.assertEqual(self.catalog()["cursor-cli"]["modes"], ["note", "append"])
        with patch.object(peer_worker, "model_available", return_value=False):
            self.assertNotIn(alias, self.catalog())
        registry.register(self.root, registry.record(alias, "Gr"))
        projects.add_collaborators(self.root, self.project, [alias])
        after = self.catalog()[alias]
        self.assertEqual(after["modes"], ["note", "question", "task", "append"])
        self.assertNotEqual(before["policy"], after["policy"])
        with patch.object(peer_worker, "model_available", return_value=False):
            self.assertEqual(self.catalog()[alias]["modes"], ["note", "append"])
        self.assertEqual(self.processes, [])

    def test_catalog_uses_exact_existing_direct_contract_and_scoped_grants(self):
        rows = [row for row in self.catalog().values() if row["action"]]
        self.assertEqual(len(rows), 4)
        filtered = peer_direct._targets(rows, [CODEX, CLAUDE])
        self.assertEqual({r["agent"] for r in filtered}, {"codex", "cursor-claude"})
        with patch.object(sys, "platform", "linux"):
            rows = [row for row in self.catalog().values() if row["action"]]
            self.assertEqual([r["agent"] for r in peer_direct._targets(rows)], ["cursor-cli"])
            with patch.object(peer_worker, "cursor_binary", return_value=sys.executable):
                self.assertEqual(self.catalog()["cursor-cli"]["modes"], ["note", "append"])
            (self.cli.parent/"node").unlink()
            self.assertEqual(self.catalog()["cursor-cli"]["modes"], ["note", "append"])
        self.assertEqual(self.processes, [])

    def test_duplicate_project_and_disabled_members_are_not_reinitialized(self):
        path = self.root / projects.FILENAME
        data = json.loads(path.read_text())
        data["projects"].append(data["projects"][0])
        path.write_text(json.dumps(data))
        self.assertEqual(self.catalog(), {})
        with self.assertRaises(owner.Reject):
            self.call()
        self.assertEqual(json.loads(path.read_text()), data)
        path.unlink()
        self.assertEqual(self.catalog(), {})
        self.assertFalse(path.exists())
        self.assertEqual(self.processes, [])

    def test_generic_registry_member_can_only_receive_messages(self):
        registry.register(self.root, registry.record("api-local", "Ap"))
        projects.add_collaborators(self.root, self.project, ["api-local"])
        with patch.object(peer_worker, "_restricted_answer") as answer:
            self.assertEqual(self.catalog()["api-local"]["modes"], ["note", "append"])
            for action, agent, mode in (("api","api-local","task"), ("","api-local","question"),
                                        (CODEX,"agy","question"), (CODEX,"codex","append"),
                                        (CODEX,"codex","note"), (LINUX_PROJECT,"cursor-cli","task"),
                                        ("cursor.ask","cursor-cli","task"), ("shell","codex","task")):
                with self.subTest(action=action, mode=mode), self.assertRaises(owner.Reject):
                    owner.run(self.root, self.project, agent, action, mode, "test", None, lambda:False)
            answer.assert_not_called()

    def test_disabled_archived_scene_removed_and_alias_membership_are_enforced(self):
        registry.set_enabled(self.root, "cursor-cli", False)
        self.assertNotIn("cursor-grok", self.catalog())
        with self.assertRaises(owner.Reject):
            self.call(GROK)
        registry.set_enabled(self.root, "cursor-cli", True)
        registry.register(self.root, registry.record("cursor-grok", "Gr"))
        self.assertNotIn("cursor-grok", self.catalog())
        projects.add_collaborators(self.root, self.project, ["cursor-grok"])
        self.assertIn("cursor-grok", self.catalog())
        registry.set_enabled(self.root, "cursor-grok", False)
        self.assertNotIn("cursor-grok", self.catalog())
        projects.remove_collaborators(self.root, self.project, ["codex"])
        self.assertNotIn("codex", self.catalog())
        with self.assertRaises(owner.Reject):
            self.call()
        self.project = projects.create_project(self.root, "scoped", collaborators=["agy"],
                        scene=dict(preset="blank", enabled_groups=[], config_rev=0))["id"]
        self.assertEqual(self.catalog()["agy"]["modes"], ["note", "append"])
        with self.assertRaises(owner.Reject):
            self.call(AGY)
        projects.update_project(self.root, self.project, archived=True)
        self.assertEqual(self.catalog(), {})
        self.assertEqual(self.processes, [])

    def test_local_unpaired_all_five_fixed_adapters_use_only_protocol_input(self):
        for action in PROJECTS:
            system = "linux" if action == LINUX_PROJECT else "darwin"
            with self.subTest(action=action), patch.object(sys, "platform", system):
                for mode in ("question", "task"):
                    result = self.call(action, mode, 'APPROVED_BODY\n"quoted"\n/ignored command\n$(echo hello)')
                    self.assertEqual(result, dict(answer=self.reply, changes=None, results=[]))
                    self.assertFalse(self.catalog()[ACTORS[action]]["busy"])
        self.assertEqual(len(self.processes), len(PROJECTS) * 2)
        self.assertTrue(all(proc.poll() is not None for proc in self.processes))
        self.assertTrue(all(not path.exists() for path in self.jobs))
        self.assertFalse(peer_store.enabled(self.root))
        self.assertFalse((self.root/"projects").exists())
        self.assertFalse((self.root/peer_store.FOLDER/"work").exists())

    def test_linux_existing_disabled_switch_never_auto_enables(self):
        peer_store.Store.init(self.root, "synthetic", self.project, cursor=False)
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(self.catalog()["cursor-cli"]["modes"], ["note", "append"])
            with self.assertRaises(owner.Reject):
                self.call(LINUX_PROJECT)
        self.assertEqual(self.processes, [])

    def project_call(self):
        return self.call(GROK, "task", SPEC["prompt"], peer_project.build(**SPEC))

    def test_project_runner_rebuilds_separate_readonly_copies_and_keeps_failures(self):
        self.reply = json.dumps({"changes": CHANGED}, ensure_ascii=False)
        with patch.object(peer_worker, "project_answer", wraps=peer_worker.project_answer) as invoked, \
                patch.object(peer_checks, "run", wraps=peer_checks.run) as checks:
            for passing in (True, False):
                self.pass_checks = passing
                report = self.project_call()
                self.assertEqual(report["changes"], CHANGED)
                self.assertEqual(report["results"], rows(passing))
                self.assertEqual(json.loads(json.dumps(report)), report)
                self.assertEqual("未全部通过" in report["answer"], not passing)
                self.assertFalse((self.root/"projects").exists())
                self.assertFalse((self.root/peer_store.FOLDER/"work").exists())
                self.assertTrue(all(not d.exists() for d in self.checked))
            self.assertEqual(invoked.call_count, 2)
            self.assertEqual(checks.call_count, 2)
        self.assertEqual(len(self.processes), 2 + 2*len(CHECKS))
        self.assertEqual(len(self.checked), 2*len(CHECKS))

    def test_timeouts_empty_and_limits_do_not_turn_into_passing_tests(self):
        self.reply = json.dumps({"changes":CHANGED})
        for state in ("empty", "timeout", "limit", "error"):
            results = rows()
            results[0].update(state=state, total=0, passed=0)
            with self.subTest(state=state), patch.object(peer_checks, "run", return_value=results):
                report = self.project_call()
                self.assertEqual(report["results"], results)
                self.assertIn("未全部通过", report["answer"])
        self.assertEqual(len(self.processes), 4)

    def test_project_invalid_or_different_prompt_and_readonly_questions_never_launch(self):
        raw = peer_project.build(**SPEC)
        for mode, text, data in (("task","unapproved",raw), ("task",SPEC["prompt"],raw+b" "),
                                 ("task",SPEC["prompt"],"input.txt"), ("question",SPEC["prompt"],raw),
                                 ("question","",None), ("task"," \t",None)):
            with self.assertRaises(owner.Reject):
                self.call(GROK, mode, text, data)
        with patch.object(peer_worker, "supports", return_value=False):
            with self.assertRaises(owner.Reject):
                self.project_call()
        self.assertEqual(self.processes, [])

    def test_invalid_changes_or_malformed_reports_cannot_escape_as_final(self):
        for change in ({"../oops.py":"bad"}, {"old.txt":"password=not-public"},
                       {"old.txt":"/private/tmp/do-not-leak"}, {"tests/test_sum.py":"bad"}, {}):
            self.reply = json.dumps({"changes":change})
            with self.subTest(path=list(change)):
                with self.assertRaises(owner.Uncertain) as caught:
                    self.project_call()
                self.assertNotIn("do-not-leak", str(caught.exception))
        self.assertEqual(self.checked, [])
        self.reply = json.dumps({"changes":CHANGED})
        with patch.object(peer_checks, "run", return_value=rows()[:1]), self.assertRaises(owner.Uncertain):
            self.project_call()
        self.assertEqual(len(self.processes), 6)

    def test_private_inputs_and_host_paths_are_rejected_before_launch(self):
        account = self.base.name
        for body in (str(Path("/Users") / account / "confidential"),
                     "见 "+str(Path("/home") / account / "private"), "file:///example/path",
                     "含%2Fprivate%2Ftmp%2Fdata", "读取 ~/Library/file", "bearer "+("x"*30),
                     r"save C:\work\file.txt", "password=secret-example",
                     "missing\u0000content", "shell\u202eignored"):
            with self.subTest(body=body[:5]):
                with self.assertRaises(owner.Reject) as caught:
                    self.call(body=body)
                self.assertNotIn(body, str(caught.exception))
        self.assertEqual(self.processes, [])
        private = Path("/Volumes") / account / "a.py"
        data = peer_project.build(**dict(SPEC, files={"a.py": f"print('{private}')"}))
        with self.assertRaises(owner.Reject):
            self.call(GROK, "task", SPEC["prompt"], data)
        self.assertEqual(self.processes, [])

    def test_output_sizing_uses_encoded_json_and_returns_no_partial_reply(self):
        self.reply = "A link to https://example.invalid/a and 1 / 2"
        self.assertEqual(self.call(AGY)["answer"], self.reply)
        for bad in ("password=do-not-leak", "/private/tmp/do-not-leak", "stderr\n~/do-not-leak",
                    r"secret D:\private\do-not-leak", "字"*(owner.MAX_RESULT//3), "\n"*170000+"OK"):
            with patch.object(peer_worker, "_restricted_answer", return_value=bad) as infer, \
                    self.assertRaises(owner.Uncertain) as err:
                self.call()
            self.assertNotIn("do-not-leak", str(err.exception))
            infer.assert_called_once()
        valid = "字"*((owner.MAX_RESULT-256)//3)
        with patch.object(peer_worker, "_restricted_answer", return_value=valid):
            self.assertEqual(self.call()["answer"], valid)

    def test_tool_events_suppressed_for_all_cli_families(self):
        for action in PROJECTS:
            system = "linux" if action == LINUX_PROJECT else "darwin"
            self.prelude = [dict(type="assistant", message={"content":[dict(type="tool_use", name="do-not-leak")]})]
            with self.subTest(action=action), patch.object(sys, "platform", system):
                with self.assertRaises(owner.Uncertain) as err:
                    self.call(action)
                self.assertNotIn("do-not-leak", str(err.exception))
        self.assertEqual(len(self.processes), len(PROJECTS))

    def test_cancelled_before_start_during_model_and_during_checks(self):
        with self.assertRaises(owner.Cancelled):
            self.call(cancelled=lambda: True)
        self.assertEqual(self.processes, [])
        self.behaviour = "hang"
        with self.assertRaises(owner.Cancelled):
            self.call(cancelled=lambda: bool(self.processes))
        self.assertEqual(len(self.processes), 1)
        self.assertIsNotNone(self.processes[0].poll())
        self.behaviour = "ok"
        self.reply = json.dumps({"changes":CHANGED})
        with patch.object(peer_checks, "run", side_effect=InterruptedError("do-not-leak")), \
                self.assertRaises(owner.Cancelled) as err:
            self.project_call()
        self.assertNotIn("do-not-leak", str(err.exception))
        self.assertEqual(len(self.processes), 2)
        self.assertFalse(self.catalog()["codex"]["busy"])

    def test_timeout_and_other_failures_are_distinct_and_never_retry(self):
        self.behaviour = "hang"
        clock = SimpleNamespace(monotonic=iter((0.0, 181.0)).__next__)
        with patch.object(peer_worker, "time", clock), self.assertRaises(owner.Uncertain) as err:
            self.call()
        self.assertIn("超时", str(err.exception))
        self.assertEqual(err.exception.kind, "timeout")
        self.assertEqual(len(self.processes), 1)
        self.assertIsNotNone(self.processes[0].poll())
        self.behaviour = "fail"
        with self.assertRaises(owner.Uncertain) as err:
            self.call()
        self.assertEqual(err.exception.kind, "unknown")
        self.assertNotIn("/private", str(err.exception))
        self.assertNotIn("password", str(err.exception))
        self.assertEqual(len(self.processes), 2)
        self.assertTrue(all(p.poll() is not None for p in self.processes))

    def test_permission_withdrawal_before_launch_and_before_delivery(self):
        @contextlib.contextmanager
        def disable_before_launch(action):
            with self.fake_mac(action) as params:
                registry.set_enabled(self.root, "codex", False)
                yield params

        with patch.object(peer_mac, "invocation", side_effect=disable_before_launch), self.assertRaises(owner.Uncertain):
            self.call()
        self.assertEqual(self.processes, [])
        registry.set_enabled(self.root, "codex", True)

        def remove_before_return(*_):
            projects.remove_collaborators(self.root, self.project, ["codex"])
            return "answer must not be released"

        with patch.object(peer_worker, "_restricted_answer", side_effect=remove_before_return) as invoke, \
                self.assertRaises(owner.Uncertain):
            self.call()
        invoke.assert_called_once()
        self.assertNotIn("codex", self.catalog())

    def test_owner_and_peer_share_one_slot_independent_of_daemon_liveness(self):
        local = peer_store.Store.init(self.root, "synthetic", self.project)
        with peer_worker.exclusive(local, "executor.lock") as alive:
            self.assertTrue(alive)
            before = self.catalog()["codex"]
            self.assertFalse(before["busy"])
            with peer_worker.execution_slot(local) as held:
                self.assertTrue(held)
                self.assertTrue(self.catalog()["codex"]["busy"])
                self.assertEqual(before["policy"], self.catalog()["codex"]["policy"])
                self.assertFalse(self.catalog()["gemini"]["busy"])
                with self.assertRaises(owner.Reject):
                    self.call()
            self.assertFalse(self.catalog()["codex"]["busy"])

            def while_active(*args):
                self.assertTrue(self.catalog()["codex"]["busy"])
                with patch.object(local, "claim") as claim:
                    self.assertFalse(peer_worker.work_one(local))
                    claim.assert_not_called()
                with self.assertRaises(owner.Reject):
                    self.call(AGY)
                return "done"

            with patch.object(peer_worker, "_restricted_answer", side_effect=while_active):
                self.assertEqual(self.call()["answer"], "done")
        self.assertEqual(self.processes, [])
        self.assertEqual(local.dashboard()["jobs"], [])

    def test_callback_and_adapter_errors_cannot_supply_the_user_facing_message(self):
        def failed(*args):
            raise owner.Reject("password=do-not-leak /private/example")
        with self.assertRaises(owner.Reject) as denied:
            self.call(cancelled=failed)
        self.assertNotIn("do-not-leak", str(denied.exception))
        with patch.object(peer_worker, "_restricted_answer", side_effect=failed) as infer, \
                self.assertRaises(owner.Uncertain) as blocked:
            self.call()
        infer.assert_called_once()
        self.assertNotIn("do-not-leak", str(blocked.exception))

    def test_private_lock_symlink_and_missing_membership_block_execution(self):
        external = self.base/"other"
        external.mkdir(mode=0o700)
        folder = self.root/peer_store.FOLDER
        folder.symlink_to(external)
        with self.assertRaises(owner.Reject):
            self.call()
        self.assertEqual(list(external.iterdir()), [])
        folder.unlink()
        agents = self.root/"agents.json"
        agents.unlink()
        self.assertEqual(self.catalog(), {})
        with self.assertRaises(owner.Reject):
            self.call()
        self.assertFalse(agents.exists())
        self.assertEqual(self.processes, [])


if __name__ == "__main__":
    unittest.main()
