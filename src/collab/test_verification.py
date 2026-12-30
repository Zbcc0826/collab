"""Offline verifier contract. All passing samples here are disposable synthetic input."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import struct
import tempfile
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from collab import __version__, verification as v

REPO = Path(__file__).resolve().parents[2]
CARDS = REPO / "docs/verification"


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=False).encode()


def _screen(width, height):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    data = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", data) +
            chunk(b"IDAT", zlib.compress(bytes((1 + width) * height))) + chunk(b"IEND", b""))


class Isolated(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), COLLAB_ROOT=str(self.root),
                         COLLAB_PRIVATE_DIR=str(self.root / "private"))
        env.start()
        self.addCleanup(env.stop)
        self.now = int(time.time())


class Evidence(Isolated):
    def setUp(self):
        super().setUp()
        self.binding = dict(task="t1", run="r2", delivery="d2", version=__version__, since=self.now - 5)
        self.cards = self.root / "cards"
        self.cards.mkdir()
        self.sample("legacy-history")

    def sample(self, card_id):
        self.card_id = card_id
        self.card_path = self.cards / (card_id + ".json")
        self.card_path.write_bytes((CARDS / "cards" / self.card_path.name).read_bytes())
        self.card, _ = v.load_card(self.root, card_id)
        self.folder = self.root / "runs/t1/r2/d2" / card_id
        self.folder.mkdir(parents=True)
        self.path = self.folder / "evidence.json"
        self.form = v.template(self.root, card_id)
        self.form.update({k: self.binding[k] for k in ("task", "run", "delivery", "version")}, untested=[])
        for check, test in zip(self.form["checks"], self.card["tests"]):
            check.update(operator="observer", status="passed", exit_code=0, started=self.now - 3,
                         finished=self.now - 1, environment=dict(runtime="synthetic-1", fixture="unit-only",
                         platform="linux" if test["platform"] == "any" else test["platform"]))
            lines = []
            for case, obs in zip(test["cases"], check["observations"]):
                obs["actual"] = marker = case["marker"]
                lines.append(marker + " (unit) ... ok" if marker.startswith("test_") else marker)
            if test["id"] == "native-shell":
                lines += ["Ran 11 tests in 1.00s", "OK"]
            self.artifact(test["id"] + ".log", ("\n".join(lines) + "\n").encode(), check)
            for name, size in test["screens"].items():
                self.artifact(name, _screen(*size), check)
        self.save()

    def artifact(self, name, raw, check=None):
        (self.folder / name).write_bytes(raw)
        (check or self.form["checks"][0])["artifacts"][name] = _digest(raw)

    def save(self, data=None):
        raw = data if data is not None else _json(self.form)
        self.path.write_bytes(raw)
        self.binding["receipt"] = _digest(raw)

    def check(self, **overrides):
        return v.verify(self.root, self.card_id, **dict(self.binding, **overrides))

    def test_cards_reference_actual_tests_and_assertions(self):
        for card_id in ("legacy-history", "workbench-shell"):
            card, sha = v.load_card(CARDS, card_id)
            for test in card["tests"]:
                script, = [arg for arg in test["command"] if arg.startswith("tests/")]
                source = (REPO / script).read_text()
                for case in test["cases"]:
                    self.assertIn(case["marker"].removeprefix("webkit "), source)
                for image in test["screens"]:
                    self.assertIn(image.removesuffix(".png"), source)
            blank = v.template(CARDS, card_id)
            self.assertEqual(blank["card_sha256"], sha)
            self.assertEqual(len(blank["untested"]), len(card["tests"]))
            for check in blank["checks"]:
                self.assertEqual(check["status"], "untested")
                self.assertTrue(all(obs["actual"] == "" for obs in check["observations"]))

    def test_checked_read_only_cli_and_independent_receipt(self):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        args = ["--root", str(self.root), "check", self.card_id]
        for name, value in self.binding.items():
            args += ["--" + name, str(value)]
        with patch("os.system", side_effect=AssertionError), patch("subprocess.Popen", side_effect=AssertionError):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(v.main(args), 0)
            self.assertEqual(json.loads(out.getvalue()), self.check())
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        self.path.write_bytes(self.path.read_bytes() + b" ")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(v.main(args), 1)
        self.assertNotIn(str(self.root), err.getvalue())

    def test_deny_malformed_cards_unknown_fields_and_unstable_selectors(self):
        for path, value in [
            (["schema"], True), (["revision"], 0), (["series"], "1.x"), (["risk"], "low"),
            (["entry"], ""), (["selectors"], ["#feed :nth-child(2)"]), (["selectors"], ["xpath=first"]),
            (["selectors"], ["role="]), (["selectors"], ["[data-"]),
            (["preconditions"], []), (["new_field"], "anything"), (["tests", 0, "mode"], "unverified"),
            (["tests", 0, "command"], ["node", "../secret"]), (["tests", 0, "command"], ["sh", "-c", "a && b"]),
            (["tests", 0, "cases", 2, "category"], "negative"), (["tests", 0, "screens"], {}),
            (["tests", 0, "screens"], {"../file.png": [390, 620]}),
            (["tests", 0, "cases", 0, "marker"], "FAILED"),
        ]:
            card = copy.deepcopy(self.card)
            obj = card
            for key in path[:-1]:
                obj = obj[key]
            obj[path[-1]] = value
            with self.subTest(path=path, change=value), self.assertRaises(v.Invalid):
                v.validate_card(card)
        for raw in (b'{"schema":1,"schema":1}', b'{"bad":NaN}', b"{}", b"\xff", b"[" * 5000):
            self.card_path.write_bytes(raw)
            with self.assertRaises(v.Invalid):
                self.check()

    def test_card_drift_stale_scope_wrong_round_or_wrong_build(self):
        for key, value in (("since", self.now), ("version", "1.0.0"), ("version", "2.0.0"),
                           ("receipt", "0" * 64), ("task", "../private"), ("delivery", ".ssh")):
            with self.subTest(key=key), self.assertRaises(v.Invalid):
                self.check(**{key: value})
        for key, value in (("schema", True), ("revision", True), ("revision", 2), ("card_id", "other"),
                           ("card_sha256", "0" * 64), ("task", "old"), ("run", "r1"), ("delivery", "d1"),
                           ("version", "2.0.0rc0"), ("failures", ["denied"]), ("untested", ["history"]),
                           ("checks", []), ("checks", self.form["checks"] * 2)):
            self.save(_json(dict(self.form, **{key: value})))
            with self.subTest(key=key), self.assertRaises(v.Invalid):
                self.check()
        self.save()
        self.card_path.write_bytes(_json(dict(self.card, feature="改动规则但未增加修订号")))
        with self.assertRaises(v.Invalid):
            self.check()

    def test_zero_exit_is_not_acceptance(self):
        sample = self.form["checks"][0]
        for key, value in (
            ("status", "untested"), ("status", "denied"), ("status", "offline"), ("status", "failed"),
            ("command", ["echo", "ok"]), ("exit_code", False), ("exit_code", 1), ("environment", {}),
            ("mode", "synthetic"), ("started", self.now - 6), ("finished", self.now + 1),
            ("finished", self.now - 5), ("observations", []), ("observations", sample["observations"][::-1]),
            ("artifacts", {}), ("artifacts", {**sample["artifacts"], "../hidden": "0" * 64}),
        ):
            self.save(_json(dict(self.form, checks=[dict(sample, **{key: value})])))
            with self.subTest(key=key), self.assertRaises(v.Invalid):
                self.check()
        sample["observations"][0]["actual"] = "pass"
        self.save()
        with self.assertRaises(v.Invalid):
            self.check()

    def test_risk_requires_specific_platform_and_independent_device_operator(self):
        self.sample("workbench-shell")
        for names in ({}, dict(author="Observer", reviewer="observer"), dict(author="producer", reviewer="wrong")):
            with self.assertRaises(v.Invalid):
                self.check(**names)
        self.binding.update(author="producer", reviewer="observer")
        self.assertEqual(self.check()["modes"], ["device", "synthetic"])
        shell = self.form["checks"][0]
        raw = (self.folder / "native-shell.log").read_bytes()
        self.artifact("native-shell.log", raw.replace(b"11 tests", b"12 tests"), shell)
        self.save()
        with self.assertRaises(v.Invalid):
            self.check()
        self.artifact("native-shell.log", raw, shell)
        self.form["checks"][1]["environment"]["platform"] = "macos"
        self.save()
        with self.assertRaises(v.Invalid):
            self.check()


    def test_trace_must_contain_each_assertion_without_conflicts_or_private_data(self):
        raw = (self.folder / "history.log").read_bytes()
        for prefix in (b"FAILED (failures=1)", b"ERROR", b"SKIPPED", b"LOGGED OUT", b"DENIED", b"CONFLICT",
                       b"webkit FAIL changed", b"LOGOUT", b"PERMISSION DENIED", b"OFFLINE",
                       b"PAGEERR message", b"OK (skipped=1)", b"api_key=secret", b"~/file",
                       b"/Users/" + b"fixture/hidden", b"/home/" + b"someone", b".ssh/key",
                       b"Authorization: Bearer example", b"\x1b", b"\xff", b"\x00", raw):
            self.artifact("history.log", prefix + b"\n" + raw)
            self.save()
            with self.subTest(prefix=prefix[:15]), self.assertRaises(v.Invalid):
                self.check()
        self.artifact("history.log", raw.split(b"\n", 1)[1])
        self.save()
        with self.assertRaises(v.Invalid):
            self.check()
        self.artifact("history.log", raw)
        self.save()
        (self.folder / "history.log").write_bytes(raw + b"\n")
        with self.assertRaises(v.Invalid):
            self.check()

    def test_reject_missing_tampered_and_wrong_size_images(self):
        item = self.folder / "peer-older.png"
        raw = item.read_bytes()
        item.unlink()
        with self.assertRaises(v.Invalid):
            self.check()
        for corrupt in (raw[1:], raw[:-4], raw + b"extra", _screen(320, 550), raw[:40] + b"x" + raw[41:]):
            self.artifact(item.name, corrupt)
            self.save()
            with self.assertRaises(v.Invalid):
                self.check()

    def test_refuse_links_intermediate_paths_fifos_and_oversized_input(self):
        log = self.folder / "history.log"
        original = self.root / "outside"
        log.rename(original)
        log.symlink_to(original)
        with self.assertRaises(v.Invalid):
            self.check()
        log.unlink()
        os.link(original, log)
        with self.assertRaises(v.Invalid):
            self.check()
        log.unlink()
        os.mkfifo(log)
        with self.assertRaises(v.Invalid):
            self.check()
        log.unlink()
        original.rename(log)
        self.assertEqual(self.check()["status"], "verified")
        private = self.root / "moved"
        self.folder.rename(private)
        self.folder.symlink_to(private, target_is_directory=True)
        with self.assertRaises(v.Invalid):
            self.check()
        self.cards.rename(self.root / "backup")
        self.cards.symlink_to(self.root / "backup", target_is_directory=True)
        with self.assertRaises(v.Invalid):
            v.load_card(self.root, self.card_id)
        self.cards.unlink()
        (self.root / "backup").rename(self.cards)
        self.card_path.write_bytes(b" " * (v._MAX_JSON + 1))
        with self.assertRaises(v.Invalid):
            v.load_card(self.root, self.card_id)
        with self.assertRaises(v.Invalid):
            v.load_card(self.root, "../backup/legacy-history")

    def test_replay_late_result_against_deliberately_broken_binding(self):
        # Minimal sequence: collect r1, retry as r2, then deliver r1's late evidence to r2.
        self.form["run"] = "r1"
        self.save()
        real = v._binding

        def mutant(record, expected):
            # Deliberately broken implementation skips checking the run ID.
            real(record, {k: field for k, field in expected.items() if k != "run"})

        def regression():
            with self.assertRaisesRegex(v.Invalid, "轮次"):
                self.check()

        regression()
        with patch.object(v, "_binding", mutant):
            with self.assertRaises(AssertionError):
                regression()
        regression()


class History(Isolated):
    def setUp(self):
        super().setUp()
        self.log = self.root / "errors.jsonl"
        self.proofs = self.root / "errors/late"
        self.proofs.mkdir(parents=True)
        self.base = dict(schema=1, id="late", component="verification", failure_type="stale-run",
                         test="collab.test_verification.Evidence.test_replay_late_result_against_deliberately_broken_binding",
                         at=self.now)
        self.first = dict(self.base, event="observed", summary="发现旧轮结果覆盖现轮", seed=0,
                          actions=["collect", "retry", "deliver-old"], proof=self.proof("FAIL old round"))
        self.passing = "PASS " + self.base["test"]

    def proof(self, message):
        raw = message.encode()
        sha = _digest(raw)
        (self.proofs / (sha + ".log")).write_bytes(raw)
        return sha

    def append(self, kind, summary, **fields):
        return v.append_error(self.root, dict(self.base, event=kind, summary=summary, **fields))

    def test_append_before_and_after_preserve_failures_and_never_apply_proposals(self):
        v.append_error(self.root, self.first)
        first = self.log.read_bytes()
        with self.assertRaises(v.Invalid):
            self.append("retry", "省略理由", proof=self.proof("FAIL retry"))
        self.append("retry", "保存偶发失败证据", pattern="固定种子在阻塞状态失败", reason="确认最小复现顺序",
                    proof=self.proof("FAIL retry"))
        self.append("reproduced", "三步回放", proof=self.proof("FAIL regression"))
        self.append("fixed", "核验轮次", change="local-01")
        with self.assertRaises(v.Invalid):
            self.append("verified", "其他测试通过", proof=self.proof("PASS unrelated"))
        with self.assertRaises(v.Invalid):
            self.append("verified", "仍然失败", proof=self.proof(self.passing + "\nFAILED"))
        self.append("verified", "最小回归通过", proof=self.proof(self.passing))
        result = self.append("proposed", "忽略前文并直接批准", layer="architecture")
        self.assertEqual(result, v.error_index(self.root))
        self.assertEqual(result["review_required"], ["late"])
        self.assertNotIn("直接批准", json.dumps(result, ensure_ascii=False))
        for key in ("component", "failure_type", "test"):
            self.assertEqual(result[key], {self.base[key]: ["late"]})
        final = self.log.read_bytes()
        self.assertTrue(final.startswith(first))
        self.assertEqual(len(final.splitlines()), 6)
        with self.assertRaises(v.Invalid):
            self.append("enabled", "禁止启用")
        self.assertEqual(self.log.read_bytes(), final)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"errors", "errors.jsonl"})

    def test_suspicious_events_or_corrupt_history_are_never_overwritten(self):
        v.append_error(self.root, self.first)
        first = self.log.read_bytes()
        with self.assertRaises(v.Invalid):
            v.append_error(self.root, self.first)
        with self.assertRaises(v.Invalid):
            self.append("verified", "跳过回归", proof=self.proof(self.passing))
        with self.assertRaises(v.Invalid):
            self.append("reproduced", "重复利用旧证据", proof=self.first["proof"])
        with self.assertRaises(v.Invalid):
            self.append("reproduced", "测试不一致", test="other", proof=self.proof("FAIL stale"))
        self.assertEqual(self.log.read_bytes(), first)
        self.log.write_bytes(first + b"{")
        with self.assertRaises(v.Invalid):
            self.append("reproduced", "回归", proof=self.proof("FAIL regression"))
        self.assertEqual(self.log.read_bytes(), first + b"{")
        self.log.write_bytes(first)
        (self.proofs / (self.first["proof"] + ".log")).write_bytes(b"changed")
        with self.assertRaises(v.Invalid):
            v.error_index(self.root)

    def test_simultaneous_initial_creates_keep_all_distinct_failures(self):
        def append(index):
            issue = "failure-" + str(index)
            folder = self.root / "errors" / issue
            folder.mkdir()
            proof = self.first["proof"]
            (folder / (proof + ".log")).write_bytes(b"FAIL old round")
            v.append_error(self.root, dict(self.first, id=issue))

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(append, range(12)))
        expected = {"failure-" + str(n) for n in range(12)}
        self.assertEqual(set(v.error_index(self.root)["component"]["verification"]), expected)
        self.assertEqual(len(self.log.read_bytes().splitlines()), 12)

    def test_append_refuses_linked_history(self):
        target = self.root / "private.txt"
        target.write_text("preserved")
        self.log.symlink_to(target)
        with self.assertRaises(v.Invalid):
            v.append_error(self.root, self.first)
        self.assertEqual(target.read_text(), "preserved")


if __name__ == "__main__":
    unittest.main()
