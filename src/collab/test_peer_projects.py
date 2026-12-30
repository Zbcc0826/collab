"""Paired temporary nodes and synthetic projects. Never contact a model provider."""
from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from collab import peer_checks, peer_consent, peer_project as project, peer_worker, test_peer_agents, test_peers
from collab.peer_model import ACTORS, AGY, CLAUDE, CODEX, GROK, LINUX_PROJECT, MAC_TASKS, PROJECTS, TASK

CHECKS = {"tests/test_sum.py": """import unittest
from src.add import add
class Add(unittest.TestCase):
    def test_two(self):
        self.assertEqual(add(2, 3), 5)
""", "tests/sum.test.js": """const assert = require('node:assert/strict');
const test = require('node:test');
const {add} = require('../src/add.js');
test('two', () => assert.equal(add(2, 3), 5));
"""}
CHANGED = {"src/add.py": "def add(a,b): return a+b\n", "src/add.js": "exports.add=(a,b)=>a+b;\n",
           "old.txt": None, "说明.md": "合计"}
SPEC = dict(prompt="修复加法，清理旧说明，补上新说明。", criteria="两个测试必须通过",
            files={"src/add.py": "def add(a,b): return 0\n", "src/add.js": "exports.add=()=>0;\n",
                   "old.txt":"old", "keep.txt":"unmodified\n"}, writable=list(CHANGED), tests=CHECKS)


def rows(passed=True):
    return [dict(file=name, runner=project.framework(name), state="passed" if passed else "failed",
                 total=1, passed=int(passed), failed=int(not passed), skipped=0) for name in sorted(CHECKS)]


class Protocol(unittest.TestCase):
    def test_allowlist_and_immutable_tests(self):
        raw = project.build(**SPEC)
        self.assertEqual(project.parse(raw)["writable"], sorted(CHANGED))
        for fields in (dict(tests={}), dict(tests={"tests/run.sh":"1"}), dict(writable=[]),
                       dict(writable=["src/add.js"]*2), dict(files={"a.py":"x"*(project.FILE_BYTES+1)}),
                       dict(files={"x.py":"a", "x.py/data.md":"b"}), dict(files={"Src/x.txt":"a"}),
                       dict(files={"TESTS/util.js":"a"}), dict(files={"tests/test_sum.py":"oops"}),
                       dict(tests={"test_sum.py":"api_key="+"x"*28})):
            with self.subTest(fields=list(fields)), self.assertRaises(ValueError):
                project.build(**dict(SPEC, **fields))
        for path in ("../out.py", "/tmp/x.txt", "x//out.js", ".git/t.py", "a\\b.py", ".env", "auth.json",
                     "x/credentials.json", "src/ADD.py", "tests/test_sum.py", "Tests/a.js", "a.test.js",
                     "node_modules/package.js", "z/sitecustomize.py", "-v.js", "a.exe"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                project.build(**dict(SPEC, writable=[path]))
        for changes in ({}, {"keep.txt":""}, {"tests/test_sum.py":"OK"}, {"src/add.py":2}, {"说明.md":None},
                        {"..":None}, SPEC["files"], {"src/add.py":"api_key="+"x"*28}):
            with self.assertRaises(ValueError):
                project.updated(SPEC, changes)
        for message in ('{"changes":{"old.txt":"x","old.txt":null}}', '[]', '{"changes":{"old.txt":null},"cmd":1}'):
            with self.assertRaises(ValueError):
                project.parse_answer(SPEC, message)
        self.assertEqual(project.parse_answer(SPEC, json.dumps(dict(changes=CHANGED))), CHANGED)
        with self.assertRaises(ValueError):
            project.parse(raw + b"\n")

    def test_complete_diff_reproduces_exact_tree(self):
        old = dict(SPEC["files"], **{"trailing.txt":"1\r\nend", "empty.txt":""})
        new = dict(project.updated(SPEC, CHANGED), **{"trailing.txt":"a\r\nb\n", "new.txt":""})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, text in old.items():
                (root/name).parent.mkdir(parents=True, exist_ok=True)
                (root/name).write_bytes(text.encode())
            subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=root, input=project._diff(old, new),
                           check=True, capture_output=True)
            self.assertEqual({str(f.relative_to(root)):f.read_bytes() for f in root.rglob("*") if f.is_file()},
                             {k:v.encode() for k,v in new.items()})

    def test_report_counts_and_test_identity(self):
        self.assertTrue(project._results(SPEC, rows()))
        self.assertFalse(project._results(SPEC, rows(False)))
        for row in (dict(passed=0), dict(total=True), dict(total=0, passed=0),
                    dict(state="timeout"), dict(file="fake"), dict(runner="shell")):
            bad = rows()
            bad[0].update(row)
            with self.assertRaises(ValueError):
                project._results(SPEC, bad)
        with self.assertRaises(ValueError):
            project._results(SPEC, rows()[:-1])

    @unittest.skipUnless(sys.platform == "darwin", "Mac CLI profile")
    def test_cursor_short_private_home_ignores_long_tmpdir(self):
        from collab import peer_mac
        with tempfile.TemporaryDirectory() as parent, patch.object(peer_mac, "binary",
                return_value=Path("/usr/bin/false")), patch.object(Path, "home", return_value=Path(parent)):
            with patch.object(tempfile, "tempdir", parent + "/long-" + "q"*100):
                with peer_mac.invocation(GROK) as (cmd, flags, env, job):
                    home = Path(env["HOME"])
                    self.assertTrue(home.is_dir())
                    self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(job.stat().st_mode & 0o777, 0o500)
                    self.assertEqual(env["TMPDIR"], str(home))
                    self.assertLessEqual(len(str(home/".cursor").encode()), 83)
                    self.assertNotIn("/tmp/.cursor", cmd[cmd.index("-p")+1])
                    self.assertEqual(flags[flags.index("--model")+1], peer_mac.MODELS[GROK])
                self.assertFalse(home.exists())
                self.assertFalse(job.exists())

    def test_codex_proxy_is_only_a_system_loopback_port(self):
        from collab import peer_mac
        good = dict(HTTPSEnable="1", HTTPSProxy="127.0.0.1", HTTPSPort="18080")
        self.assertEqual(peer_mac._loopback_port(good), 18080)
        for change in (dict(HTTPSEnable="0"), dict(HTTPSProxy="example.org"),
                       dict(HTTPSProxy="user@localhost"), dict(HTTPSPort="1"), dict(HTTPSPort="65536"),
                       dict(HTTPSPort="2000)"), dict(HTTPSPort="00000004200")):
            self.assertIsNone(peer_mac._loopback_port(dict(good, **change)))

    def test_codex_warning_can_precede_a_completed_answer_but_cannot_replace_it(self):
        def event(kind, **item):
            return json.dumps(dict(type=kind, item=item)).encode()+b"\n"
        warn = event("item.completed", type="error", severity="warning", message="diagnostic")
        final = event("item.completed", type="agent_message", phase="final_answer", text="OK")
        progress = event("item.completed", type="agent_message", phase="commentary", text="not final")
        done = b'{"type":"turn.completed","usage":{}}\n'
        valid = b'{"type":"thread.started"}\n'+warn+b'{"type":"turn.started"}\n'+progress+final+done
        self.assertEqual(peer_worker._project_answer(CODEX, valid), "OK")
        self.assertEqual(peer_worker._codex_diagnostics(0, valid),
                         "[collab-peer] codex exit=0 warnings=1 errors=0 messages=2 completed=1 "
                         "failed=0 other_items=0 invalid=0")
        self.assertNotIn("private", peer_worker._codex_diagnostics(1, b"private data\n"+warn))
        for raw in (warn+done, warn+progress+done, warn+final, final+final+done, valid+done, valid+final,
                    event("item.completed", type="error", severity="error")+final+done,
                    event("item.completed", type="error")+final+done,
                    event("item.started", type="command_execution", severity="warning")+final+done,
                    warn+final+b'{"type":"turn.failed"}\n'+done):
            with self.assertRaises(ValueError):
                peer_worker._project_answer(CODEX, raw)

    def test_adapter_returns_only_final_text(self):
        def parse(action, *items):
            return peer_worker._project_answer(action, b"\n".join(json.dumps(x).encode() for x in items))
        done = dict(type="turn.completed")
        text = dict(type="item.completed", item=dict(type="agent_message", text="OK"))
        thought = dict(type="item.completed", item=dict(type="reasoning", text="ignore"))
        self.assertEqual(parse(CODEX, thought, text, done), "OK")
        data = dict(event="result", result=dict(status="SUCCESS", response="OK"))
        self.assertEqual(parse(AGY, data), "OK")
        for action in (CLAUDE, GROK, LINUX_PROJECT):
            result = dict(type="result", result="OK", is_error=False)
            self.assertEqual(parse(action, result), "OK")
            with self.assertRaises(peer_worker.Interrupted):
                parse(action, dict(type="tool_call"), result)
        for action, events in [(CODEX, [text]), (CODEX, [dict(type="item.started", item=dict(type="command_execution")),
                                                        text, done]),
                               (AGY, [data, data]), (AGY, [dict(event="step_update",
                                                                 step_update=dict(step_type="tool")), data])]:
            with self.assertRaises(ValueError):
                parse(action, *events)


class Projects(test_peers.Nodes):
    server = test_peer_agents.Agents.server
    call = test_peer_agents.Agents.call
    review = test_peer_agents.Agents.review

    def setUp(self):
        super().setUp()
        self.mcp = self.server(self.a, "codex")
        self.remote = self.server(self.b, "cursor-cli")
        for owner in (self.a, self.b):
            lock = peer_worker.exclusive(owner, "executor.lock")
            lock.__enter__()
            self.addCleanup(lock.__exit__, None, None, None)
        self.sync()

    def proposal(self, action=LINUX_PROJECT, **kwargs):
        return dict(dict(project="default", device="auto", to=ACTORS[action], subject="加法",
                         remote=dict(SPEC, action=action)), **kwargs)

    def grant(self):
        with patch.object(peer_worker, "supports", return_value=True):
            approval = self.a.enable(self.b.id, [LINUX_PROJECT], list(MAC_TASKS))
            self.sync()
        rid = approval["id"]
        for store in self.a, self.b:
            msg = peer_consent.pending(store, rid)
            self.assertEqual(msg["id"], rid)
            for label in ("Codex", "agy", "Cursor Grok", "Cursor Claude", "unittest", "Node", "只读",
                          "sender → remote", "remote → sender"):
                self.assertIn(label, msg["body"])
        peer_consent._vote(self.b, rid, "approved")
        self.sync()
        self.assertFalse(peer_consent.pending(self.a))
        self.assertFalse(peer_consent.pending(self.b))
        with self.assertRaises(ValueError):
            peer_consent._vote(self.a, rid, "approved")

    def test_request_missing_executor_is_unavailable(self):
        with patch.object(peer_worker, "supports", return_value=False):
            with self.assertRaises(ValueError):
                self.a.enable(self.b.id, [], [CODEX])
            self.a.enable(self.b.id, [LINUX_PROJECT], [])
            self.sync()
            self.assertFalse(peer_consent.pending(self.a))
            self.assertFalse(peer_consent.pending(self.b))
            self.call("post_call", **self.proposal(), reject=True)

    def test_no_inherited_or_reversed_grant_or_parameter_override(self):
        from collab._test_vault import seed_grants
        seed_grants(self.a, self.b.id, [TASK], [])
        self.call("post_call", **self.proposal(), reject=True)
        self.grant()
        self.call("post_call", **self.proposal(CODEX), reject=True)
        self.call("post_call", **self.proposal(), server=self.remote, reject=True)
        self.call("post_call", **self.proposal(CLAUDE, to="cursor-grok"), server=self.remote, reject=True)
        for key in ("cwd", "mode", "model", "cmd", "shell", "test_command", "args", "path"):
            bad = self.proposal()
            bad["remote"][key] = "custom"
            self.call("post_call", **bad, reject=True)
        self.assertEqual(self.a.dashboard()["jobs"], [])
        self.assertEqual(self.b.dashboard()["jobs"], [])

    def complete(self, server, dest, job, passed=True):
        self.call("run", server=server, id=job["id"], wait_sec=0)
        self.sync()
        with patch.object(peer_checks, "run", return_value=rows(passed)) as test:
            self.assertTrue(peer_worker.work_one(dest, project_fn=lambda *_: json.dumps(dict(changes=CHANGED))))
            self.assertEqual(test.call_count, 1)
            self.assertEqual(test.call_args.args[:2], (project.build(**SPEC), CHANGED))
            self.assertFalse(peer_worker.work_one(dest, project_fn=lambda *_: self.fail("duplicate run")))
        self.sync()
        done = self.call("wait", server=server, id=job["id"], run_id=job["run_id"], wait_sec=0)
        self.assertEqual(done["state"], "done", done.get("reason"))
        self.assertIs(done["tests_passed"], passed)
        return dict(id=job["id"], run_id=job["run_id"], snapshot_id=done["snapshot_id"])

    def test_five_automatic_routes_pickup_and_accept(self):
        self.grant()
        for action in PROJECTS:
            with self.subTest(action=action):
                sender, dest = (self.mcp, self.b) if action == LINUX_PROJECT else (self.remote, self.a)
                job = self.call("post_call", server=sender, **self.proposal(action))
                self.assertEqual(job["device"], dest.id)
                self.assertEqual(job["to"], ACTORS[action])
                key = self.complete(sender, dest, job)
                got = self.call("pickup", **key, server=sender)
                self.assertFalse(got["acked"])
                self.assertEqual(got["test_results"], rows())
                files = json.loads(got["output"])["files"]
                self.assertEqual(json.loads(files[project.CHANGES])["changes"], CHANGED)
                self.assertIn("diff --git", files[project.PATCH])
                self.assertNotIn(project.ARCHIVE, files)
                self.review(key, "accept", ACTORS[action], server=sender, reject=True)
                for _ in range(2):
                    got = self.call("pickup", **key, ack=True, server=sender)
                    self.assertTrue(got["acked"])
                self.review(key, "accept", ACTORS[action], server=sender)
                self.sync()
                detail = dest.detail(job["ref"])
                self.assertEqual(detail["review"]["verdict"], "accept")
                self.assertNotIn("export", detail)
                self.assertEqual(detail["task"]["tests"], CHECKS)
                _, data = dest.read_delivery(job["ref"], detail["delivery"])
                with zipfile.ZipFile(io.BytesIO(data[project.ARCHIVE])) as z:
                    self.assertEqual({k:z.read(k).decode() for k in z.namelist()},
                                     {**project.updated(SPEC, CHANGED), **CHECKS})
        self.assertEqual(len(peer_consent.statuses(self.a)), 1)

    def test_revise_preserves_tests_and_supersedes_failed_snapshot(self):
        self.grant()
        job = self.call("post_call", **self.proposal())
        key = self.complete(self.mcp, self.b, job, False)
        self.call("pickup", **key, ack=True)
        self.review(key, "accept", "cursor-cli", reject=True)
        self.review(key, "revise", "cursor-cli")
        self.sync()
        params = dict(id=job["id"], force=True, expected_run_id=job["run_id"], wait_sec=0)
        altered = copy.deepcopy(SPEC)
        altered["tests"]["tests/test_sum.py"] += "# changed\n"
        self.call("run", revision=altered, **params, reject=True)
        again = self.call("run", revision=SPEC, **params)
        self.assertEqual(again["id"], key["id"])
        self.assertNotEqual(again["run_id"], key["run_id"])
        new = self.complete(self.mcp, self.b, again)
        self.call("pickup", **dict(new, snapshot_id=key["snapshot_id"]), ack=True, reject=True)
        self.call("pickup", **new, ack=True)
        self.review(new, "accept", "cursor-cli")
        self.sync()
        self.assertEqual(self.a.dashboard(grouped=True)["jobs"][0]["round_count"], 2)

    def test_tampering_prevents_ack_or_review(self):
        self.grant()
        item = self.call("post_call", **self.proposal())
        self.complete(self.mcp, self.b, item)
        ref = item["ref"]
        delivered = self.a.detail(ref)["delivery"]
        _, files = self.a.read_delivery(ref, delivered)
        with self.a.tx(False) as db:
            plan = json.loads(db.execute("SELECT plan FROM jobs").fetchone()[0])
        raw = project.build(**SPEC)
        for name in files:
            with self.assertRaises(ValueError):
                project.verify(plan, raw, {**files, name:files[name]+b" "})
        with self.assertRaises(ValueError):
            project.verify(dict(plan, run_id="run_"+"0"*32), raw, files)
        with self.assertRaises(ValueError):
            project.verify(plan, project.build(**dict(SPEC, prompt="other")), files)


class Residency(unittest.TestCase):
    """Keep the resource guard live even if a macOS pid sample races exit or exec."""
    def check(self, readings):
        import itertools
        values = itertools.chain(readings, itertools.repeat(readings[-1]))
        with tempfile.TemporaryDirectory() as tmp:
            program = ("import time; time.sleep(.12); "
                       "print('COLLAB-TEST [1, 1, 0, 0]')")
            cmd = [sys.executable, "-I", "-B", "-S", "-c", program]
            with patch.object(peer_checks, "_rss_probe", return_value=lambda pid: next(values)):
                result = peer_checks._run(cmd, tmp, lambda: False)
            return result

    def test_exit_race_still_reaps_exact_child_and_closes_pipe(self):
        for alive in (False, True):
            child = Mock(pid=123)
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired("synthetic", .05) if alive else 0, 0]
            with patch.object(peer_checks.os, "killpg", side_effect=PermissionError) as kill_group:
                peer_checks._close_test(child)
            kill_group.assert_called_once_with(child.pid, peer_checks.signal.SIGKILL)
            self.assertEqual(child.kill.call_count, int(alive))
            child.wait.assert_called_with(timeout=3)
            child.stdout.close.assert_called_once_with()

    def test_single_unavailable_sample_requires_recheck(self):
        self.assertEqual(self.check([None, 1024]), ("passed", (1, 1, 0, 0)))

    def test_missing_monitor_and_over_budget_both_fail_closed(self):
        over = peer_checks.MAX_RSS + 1
        self.assertEqual(self.check([None]), ("error", (0, 0, 0, 0)))
        self.assertEqual(self.check([None, over]), ("limit", (0, 0, 0, 0)))
        self.assertEqual(self.check([over, 1024]), ("limit", (0, 0, 0, 0)))


@unittest.skipUnless(os.getenv("COLLAB_PEER_PROJECT_TESTS") == "1", "opt-in local offline test sandboxes")
class LocalIsolation(unittest.TestCase):
    def run_checks(self, tests, changes=None):
        data = project.build(**dict(SPEC, tests=tests))
        return peer_checks.run(data, changes or CHANGED, lambda: False)

    def test_real_unittest_and_node(self):
        self.assertEqual(self.run_checks(CHECKS), rows())
        broken = dict(CHANGED, **{"src/add.py":"def add(a,b): return 0\n", "src/add.js":"exports.add=()=>0;\n"})
        self.assertEqual(self.run_checks(CHECKS, broken), rows(False))

    def test_isolated_readonly_no_network_no_other_project(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp).resolve()/"outside.txt"
            marker.write_text("unrelated synthetic data")
            tests = {
                "tests/test_policy.py": """import os, pathlib, socket, unittest
class Policy(unittest.TestCase):
    def test_access(self):
        self.assertNotIn('COLLAB_PROBE',os.environ)
        self.assertTrue(pathlib.Path('keep.txt').read_text().startswith('unmodified'))
        with self.assertRaises(OSError):
            pathlib.Path(%r).read_bytes()
        with self.assertRaises(OSError):
            pathlib.Path('extra.txt').write_text('blocked')
        with self.assertRaises(OSError):
            pathlib.Path(__file__).write_text('blocked')
        with self.assertRaises(OSError):
            with socket.socket() as s:
                s.bind(('127.0.0.1',0))
""" % str(marker),
                "tests/policy.test.cjs": """const fs=require('node:fs'), test=require('node:test');
const assert=require('node:assert/strict');
test('policy',()=>{
    assert.equal(process.env.COLLAB_PROBE, undefined);
    assert.ok(fs.readFileSync('keep.txt','utf8').startsWith('unmodified'));
    assert.throws(()=>fs.readFileSync(%s));
    assert.throws(()=>fs.writeFileSync(__filename,'blocked'));
    assert.throws(()=>fs.writeFileSync('extra.txt','blocked'));
});""" % json.dumps(str(marker))}
            with patch.dict(os.environ, COLLAB_PROBE="private-synthetic-value"):
                got = self.run_checks(tests)
            self.assertEqual([row["state"] for row in got], ["passed"]*2, got)
            self.assertEqual(marker.read_text(), "unrelated synthetic data")

    @unittest.skipUnless(sys.platform == "darwin", "macOS residency monitor")
    def test_memory_ceiling_without_allocating_large_buffers(self):
        with patch.object(peer_checks, "MAX_RSS", 1):
            row = self.run_checks({"test_a.py":"import time; time.sleep(2)"})[0]
        self.assertEqual(row["state"], "limit")

    def test_skips_empty_timeout_and_cancel_do_not_pass(self):
        results = self.run_checks({"test_a.py":"import unittest\n", "empty.test.js":"// empty",
                                   "skip.test.mjs":"import test from 'node:test';test.skip('a',()=>{});",
                                   "test_b.py":"""import unittest
class S(unittest.TestCase):
    @unittest.skip('skipped')
    def test_skip(self): pass
"""})
        self.assertFalse(any(row["state"] == "passed" for row in results), results)
        with patch.object(peer_checks, "SECONDS", .35):
            self.assertEqual(self.run_checks({"test_a.py":"import time; time.sleep(15)"})[0]["state"], "timeout")
        with self.assertRaises(InterruptedError):
            peer_checks.run(project.build(**SPEC), CHANGED, lambda: True)
