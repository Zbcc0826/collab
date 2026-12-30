"""Quota provider, snapshot, dispatch, overlay and CLI tests."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from collab import availability, cli, mcp_server, quota, registry
from collab.overlay import data as overlay_data


SLASH_FIXTURE = r"""
import os
import signal
import subprocess
import sys
import time
import tty
from pathlib import Path

if sys.argv[1:] == ["child"]:
    while True:
        signal.pause()


def read_exact(size):
    data = bytearray()
    while len(data) < size:
        chunk = os.read(0, size - len(data))
        if not chunk:
            raise EOFError("terminal closed")
        data.extend(chunk)
    return bytes(data)


assert Path(sys.argv[2]) == Path.cwd()
assert os.get_terminal_size(0) == (132, 48)
tty.setraw(0)
with Path("probe-count").open("a", encoding="utf-8") as counter:
    counter.write(sys.argv[1] + "\n")
Path("probe-pid").write_text(str(os.getpid()), encoding="utf-8")
os.write(1, b"\x1b[")
time.sleep(0.02)
os.write(1, b"6n\x1b[6n")
assert read_exact(12) == b"\x1b[1;1R" * 2
os.write(1, b"Plan: Banner\r\nEsc to close\r\nReady\r\n")
assert read_exact(7) == b"/usage\r"

if Path("balance").exists():
    balance = Path("balance").read_bytes()
    os.write(1, b"\x1b[32mBalance:\x1b[2C" + balance + b"\x1b[0m\r\n")
    sys.exit(0)

scenario_path = Path("scenario")
scenario = scenario_path.read_text(encoding="utf-8") if scenario_path.exists() else "usage"
if scenario == "usage":
    os.write(1, b"\x1b]0;Title\x07\x1b[2J\x1b[H\x1b[32mPlan: Pro\x1b[0m\r\n")
    os.write(1, b"Available\rNote: Current\x1b[2;1HShort\x1b[8C85%\x1b[1BWeek\t\t60%\r\n")
    os.write(1, b"Monthly\x1b[3C32%\r\nBudget: disabled\r\nCredits: 1,234.50\r\n")
    os.write(1, b"Reset: 2026-06-01T14:00:00+00:00\x1b[1E\x1b[1;1fShort\x1b[4C73%\r\n")
else:
    child = subprocess.Popen([sys.executable, __file__, "child"])
    Path("child-pid").write_text(str(child.pid), encoding="utf-8")

    def exit_group(signum, frame):
        child.wait(timeout=1)
        sys.exit(0)

    signal.signal(signal.SIGTERM, exit_group)
    os.write(1, b"authorization: Bearer fixture-value\r\n")
    if scenario == "timeout":
        while True:
            signal.pause()

os.write(1, b"Esc to close\r\n")
assert read_exact(7) == b"/close\r"
if scenario == "unmatched":
    child.terminate()
    child.wait(timeout=1)
Path("probe-closed").touch()
"""


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.now = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        self.no_builtin_readings = {"agy": {"available": False}, "codex": {"available": False}}

    def tearDown(self):
        quota.wait_for_probes()
        quota.reset_runtime_state()

    def register_push(self, *, ttl=3600, bind=True):
        spec = quota.register_provider(self.root, "cursor-meter", {
            "mode": "push",
            "label": "Cursor billing",
            "how_to_fetch": "Export a billing snapshot",
            "ttl_sec": ttl,
            "tracks": {
                "cycles": {
                    "windows": [
                        {"id": "billing", "label": "Billing cycle", "period_label": "Monthly",
                         "window_sec": 2592000, "mode": "used", "fields": ["remaining_pct"]},
                        {"id": "account", "label": "Account", "blocking": True},
                    ],
                    "schema": {"used_pct": "Billing period usage"},
                },
                "budget": [
                    {"id": "on-demand", "label": "On-demand", "kind": "spend", "unit": "USD",
                     "blocking": True, "schema": {"limit": "Configured cap"}},
                ],
            },
        })
        if bind:
            registry.set_quota_provider(self.root, "cursor-cli", "cursor-meter")
        return spec

    def register_command(self, script, *, ttl=120):
        (self.root / "probe.py").write_text(script, encoding="utf-8")
        spec = quota.register_provider(self.root, "local-meter", {
            "mode": "command",
            "command": {"argv": [sys.executable, "probe.py", "{agent}", "{root}"], "cwd": "."},
            "ttl_sec": ttl,
            "tracks": {"cycles": [], "budget": []},
        })
        registry.set_quota_provider(self.root, "cursor-cli", "local-meter")
        return spec

    def slash_provider(self):
        (self.root / "slash_probe.py").write_text(SLASH_FIXTURE, encoding="utf-8")
        return {
            "mode": "slash", "tracks": {"cycles": [], "budget": []},
            "arcs": ["cycles:short:remaining", "cycles:week:used"],
            "slash": {
                "argv": [sys.executable, "slash_probe.py", "{agent}", "{root}"],
                "command": "/usage", "cols": 132, "rows": 48, "timeout_sec": 3,
                "ready_pattern": "^Ready$", "confirm_delay_sec": 0.02,
                "done_pattern": "^Esc to close$", "settle_sec": 0.02, "exit_keys": ["/close"],
                "extract": {
                    "available_regex": "^Available$", "plan_type_regex": "^Plan: (.+)$",
                    "status_note_regex": "^Note: (.+)$",
                    "cycles": [
                        {"id": "short", "label": "Short window", "period_label": "Five hours", "blocking": True,
                         "remaining_pct_regex": r"^Short (\d+)%$", "reset_at_regex": "^Reset: (.+)$"},
                        {"id": "week", "mode": "used", "remaining_pct_regex": r"^Week (\d+)%$"},
                        {"id": "month", "remaining_pct_regex": r"^Monthly (\d+)%$"},
                        {"id": "absent", "remaining_pct_regex": r"^Absent (\d+)%$"},
                    ],
                    "budget": [
                        {"id": "spend", "kind": "spend", "unit": "USD", "note_regex": "^Budget: (.+)$"},
                        {"id": "credits", "kind": "credits", "unit": "credits",
                         "remaining_regex": r"^Credits: ([\d,.]+)$"},
                    ],
                },
            },
        }

    def register_slash(self, spec):
        registered = quota.register_provider(self.root, "local-meter", spec)
        registry.set_quota_provider(self.root, "cursor-cli", "local-meter")
        return registered

    def resolve(self, *, now=None, allow_command=False, force_refresh=False, background_command=False):
        return quota.resolve_agent_quota(
            self.root, "cursor-cli", "local-meter", now=now or self.now,
            allow_command=allow_command, force_refresh=force_refresh, background_command=background_command,
        )

    def check(self, now=None, overrides=None):
        return availability.check_all(
            self.root, now_dt=now or self.now, live_quotas={**self.no_builtin_readings, **(overrides or {})},
        )["cursor-cli"]

    def run_cli(self, *args, code=0, stdin=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"COLLAB_ROOT": str(self.root)}):
            with patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(stdout), redirect_stderr(stderr):
                actual = cli.main(list(args))
        self.assertEqual(actual, code, stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def test_provider_crud_and_nested_transaction(self):
        self.assertEqual(tuple(quota.builtin_providers()), ("none", "agy", "codex"))
        self.assertFalse(quota.is_valid_provider_id("A/x"))
        self.assertFalse(quota.is_known_provider(self.root, "unregistered"))
        self.assertTrue(quota.is_known_provider(self.root, "codex"))
        for pid in quota.BUILTIN_PROVIDER_IDS:
            with self.subTest(pid=pid):
                with self.assertRaises(ValueError):
                    quota.register_provider(self.root, pid, {"mode": "push"}, overwrite=True)
                with self.assertRaises(ValueError):
                    quota.remove_provider(self.root, pid)
        with registry.transaction(self.root):
            spec = self.register_push()
            registry.set_quota_provider(self.root, "gemini", "cursor-meter")
            quota.report_snapshot(self.root, "gemini", {}, now=self.now)
            self.assertTrue(quota.clear_snapshot(self.root, "gemini"))
            self.assertEqual(quota.get_provider(self.root, "cursor-meter"), spec)
        self.assertEqual(quota.list_providers(self.root)[-1], spec)
        with self.assertRaisesRegex(ValueError, "already registered"):
            self.register_push()
        with self.assertRaisesRegex(ValueError, "cursor-cli, gemini"):
            quota.remove_provider(self.root, "cursor-meter")
        overwritten = quota.register_provider(self.root, "cursor-meter", {
            "mode": "push", "tracks": {"cycles": {"enabled": False}, "budget": "none"},
        }, overwrite=True)
        self.assertEqual(overwritten["tracks"], {"cycles": None, "budget": None})
        file_data = json.loads((self.root / quota.PROVIDERS_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(file_data, {"v": 1, "providers": {"cursor-meter": overwritten}})
        self.assertTrue(quota.remove_provider(self.root, "cursor-meter", reset_agents=True))
        self.assertFalse(quota.remove_provider(self.root, "cursor-meter"))
        self.assertEqual(registry.read(self.root)["cursor-cli"]["quota_provider"], "none")
        self.assertEqual(registry.read(self.root)["gemini"]["quota_provider"], "none")
        with self.assertRaisesRegex(ValueError, "unknown quota provider"):
            registry.set_quota_provider(self.root, "gemini", "cursor-meter")

    def test_probe_argv_and_provider_security(self):
        invalid = (
            ["sh", "meter.sh"], ["bash", "meter.sh"], ["env", "probe"],
            ["python3", "-c", "print(1)"], ["python3", "-m", "probe"],
            ["python3", "../probe.py"], ["python3", "{root}/probe.py"],
            ["probe", "{prompt}"], ["probe", "source={input_path}"], ["probe", "{other}"],
            ["probe", "{{agent}}"], ["{root}/probe"], ["../probe"], ["with space"], ["probe", "--force"],
            ["probe", "--force=true"], ["probe", "token=fixture-value"], ["probe", "bad\x00arg"],
            ["probe", "bad\narg"], ["probe", "x" * 257], ["probe"] * 33,
        )
        for argv in invalid:
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                quota.validate_probe_argv(argv)
        self.assertEqual(quota.validate_probe_argv(["python3", "probe.py"]), ["python3", "probe.py"])
        good = ["meter", "root={root}", "{agent}"]
        self.assertEqual(quota.validate_probe_argv(good), good)
        forbidden_specs = (
            {"label": "api_key=fixture-value"},
            {"description": "authorization: Basic fixture-value"},
            {"how_to_fetch": "cookie=fixture-value"},
            {"how_to_fetch": "-----BEGIN TEST PRIVATE KEY-----\nfixture-value"},
            {"tracks": {"cycles": {"schema": {"sample": "password=fixture-value"}}}},
            {"tracks": {"budget": {"schema": {"Bearer fixture-value": "sample"}}}},
            {"command": {"argv": ["probe"], "env": {"ANY": "fixture-value"}}},
        )
        for fields in forbidden_specs:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                quota.register_provider(self.root, "meter", {"mode": "push", **fields})
        with self.assertRaises(ValueError):
            quota.register_provider(self.root, "meter", {
                "mode": "command", "command": {"argv": ["probe"], "env": {"ANY": "fixture-value"}},
            })
        self.assertFalse((self.root / quota.PROVIDERS_FILENAME).exists())

    def test_slash_provider_rejects_unsafe_configuration(self):
        extract = {"cycles": [{"id": "short", "used_pct_regex": r"Used: (\d+)"}]}
        base = {"argv": ["meter"], "command": "/usage", "extract": extract}

        def register(**changes):
            return quota.register_provider(self.root, "local-meter", {"mode": "slash", "slash": dict(base, **changes)})

        for command in ("usage", "/usage hello", "/usage\nexplain", "/usage\n", "", "//usage", "/Usage",
                        "/../etc", "/" + "a" * 33, ["/usage"]):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "slash.command"):
                register(command=command)
        for field, values in {
            "submit_keys": ([], ["enter"] * 5, ["enter", "/other"], ["answer yes"], [None], "enter"),
            "exit_keys": (["q"] * 7, ["/usage"], ["/exit\n"], ["/quit now"], ["finish"], [{}], "esc"),
            "cwd": ("..", "nested/../probe", "{agent}", ""),
            "timeout_sec": (None, 0.9, 31, True), "startup_delay_sec": (None, -1, 16),
            "confirm_delay_sec": (-1, 11), "settle_sec": (-1, 11),
            "rows": (11, 121, False), "cols": (39, 241, 120.0),
            "ready_pattern": ("", "[", "x\ny", "x" * (quota.MAX_SLASH_REGEX_LEN + 1)),
            "done_pattern": ([], "(", "\t"),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "slash." + field):
                    register(**{field: value})
        for fields in ({"extract": None}, {"parser_argv": ["meter"]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "exactly one"):
                register(**fields)
        invalid_argv = (["sh", "probe.sh"], ["python3", "-c", "print(1)"], ["meter", "--force=true"],
                        ["meter", "token=fixture-value"], ["meter", "{prompt}"], ["meter", "{input_path}"])
        for argv in invalid_argv:
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(ValueError, "slash.argv"):
                    register(argv=argv)
                with self.assertRaisesRegex(ValueError, "slash.parser_argv"):
                    register(extract=None, parser_argv=argv)
        command = {"argv": ["meter"]}
        for raw in (
            {"mode": "slash", "slash": base, "command": command}, {"mode": "slash"},
            {"mode": "push", "slash": base}, {"mode": "push", "command": command},
            {"mode": "command", "slash": base, "command": command}, {"mode": "command"},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                quota.register_provider(self.root, "local-meter", raw)
        self.run_cli("quota", "provider", "register", "local-meter", "--slash", "[]", code=2)
        self.assertFalse((self.root / quota.PROVIDERS_FILENAME).exists())

    def test_slash_extract_spec_validates_rules_and_keeps_patterns_serializable(self):
        rule = {"id": "sample", "note_regex": "^Meter: (.+)$"}
        bad_extracts = ([], {}, {"require_match": False}, {"plan_type_regex": "Plan"},
                        {"plan_type_regex": ")"}, {"require_match": 1}, {"cycles": {}}, {"budget": None},
                        {"cycles": [rule, rule]}, {"budget": [rule] * (quota.MAX_TRACK_ITEMS + 1)},
                        {"cycles": [{"id": "sample"}]}, {"cycles": [dict(rule, remaining_regex="x")]},
                        {"cycles": [dict(rule, mode="invalid")]}, {"cycles": [dict(rule, period_label="a\nb")]},
                        {"budget": [dict(rule, kind="invalid")]}, {"budget": [dict(rule, label="")]},
                        {"budget": [dict(rule, baseline_mode="invalid")]}, {"budget": [dict(rule, unit=False)]},
                        {"budget": [dict(rule, optional=0)]}, {"budget": [dict(rule, blocking="yes")]},
                        {"budget": [dict(rule, note_regex="[")]}, {"extra": "Plan"})
        for extract in bad_extracts:
            with self.subTest(extract=extract), self.assertRaises(ValueError):
                quota._slash_extract_spec(extract)
        raw = {"mode": "slash", "slash": {"argv": ["meter"], "command": "/usage:meter_1-test",
               "extract": {"cycles": [rule], "budget": [dict(rule, baseline_mode="fixed")]},
               "submit_keys": list(quota.SAFE_SUBMIT_KEYS)[:4], "exit_keys": ["/exit", "/quit", "/close"]}}
        spec = quota.register_provider(self.root, "local-meter", raw)
        stored = json.loads((self.root / quota.PROVIDERS_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(stored["providers"]["local-meter"], spec)
        self.assertEqual(quota.get_provider(self.root, "local-meter"), spec)
        self.assertEqual(spec["ttl_sec"], quota.DEFAULT_COMMAND_TTL_SEC)
        self.assertEqual(spec["slash"]["extract"]["budget"][0]["note_regex"], rule["note_regex"])
        self.assertTrue(spec["slash"]["extract"]["cycles"][0]["optional"])

    def test_slash_text_cleaning_and_extraction(self):
        raw = (b"\x1b]a\x07\x1b]b\x1b\\\x1bPsecret\ntext\x1b\\\x1bXtext\x1b\\"
               b"\x1b^text\x1b\\\x1b_text\x1b\\\x1bM\x1b[2JFirst\x1b[Ccolumn\x1b[3Cnext\r\n"
               b"\x1b[1;1H \x00 Second\x1b[2BThird\x1b[2E\tFourth  word\x1b[3;1fFifth\x7f\rEnd\xff")
        self.assertEqual(quota._strip_ansi(raw), "First column next\nSecond\nThird\nFourth word\nFifth\nEnd\ufffd")
        char = "\u20ac"
        text = quota._strip_ansi(b"prefix\r\n" + char.encode() * quota.MAX_SLASH_TEXT_BYTES)
        self.assertEqual(text, char * (quota.MAX_SLASH_TEXT_BYTES // 3))
        spec = quota._slash_extract_spec({"require_match": False, "available_regex": "^Ready$",
                                          "plan_type_regex": "Basic", "status_note_regex": "^Note: (.+)$"})
        self.assertEqual(quota._extract_slash_snapshot("Basic\nNote: Current", spec),
                         {"available": False, "plan_type": "Basic", "status_note": "Current", "cycles": [], "budget": []})
        required = quota._slash_extract_spec({"budget": [{"id": "funds", "optional": False,
                                                         "remaining_regex": "^Funds: (.+)$"}]})
        with self.assertRaisesRegex(ValueError, "missing required budget item: funds"):
            quota._extract_slash_snapshot("No funds listed", required)
        for invalid in ("NaN", "inf", "not a number"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "finite number"):
                quota._extract_slash_snapshot("Funds: " + invalid, required)

    def test_dual_track_normalization_and_redaction(self):
        spec = self.register_push()
        updated = self.now.isoformat()
        saved = quota.report_snapshot(self.root, "cursor-cli", {
            "updated_at": updated,
            "plan_type": "Pro",
            "status_note": "cookie=fixture-value; sid=fixture-value",
            "cycles": [
                {"id": "billing", "used_pct": 42.5, "reset_at": "2026-07-01T00:00:00Z",
                 "groups": [{"label": "password=fixture-value"}]},
                {"id": "requests", "label": "Requests", "unit": "requests", "used": 33, "limit": 100},
            ],
            "budget": [
                {"id": "on-demand", "used": 12.4, "limit": 50, "note": "Bearer fixture-value"},
                {"id": "credits", "label": "Credits", "kind": "credits", "unit": "credits",
                 "limit": 200, "remaining": 150},
                {"id": "reverse", "label": "Spend", "unit": "USD", "limit": 50, "remaining": 37.6},
            ],
            "extra": {
                "nested": ["-----BEGIN TEST PRIVATE KEY-----\nfixture-value\n-----END TEST PRIVATE KEY-----"],
                "authorization": "fixture-value",
            },
        }, now=self.now)
        billing, requests = saved["cycles"]
        self.assertEqual((billing["label"], billing["period_label"], billing["mode"]),
                         ("Billing cycle", "Monthly", "used"))
        self.assertEqual((billing["used_pct"], billing["remaining_pct"]), (42.5, 57.5))
        self.assertEqual((billing["window_sec"], billing["reset_at"]), (2592000, "2026-07-01T00:00:00Z"))
        self.assertEqual((requests["used_pct"], requests["remaining_pct"]), (33.0, 67.0))
        on_demand, credits, reverse = saved["budget"]
        self.assertEqual((on_demand["unit"], on_demand["remaining"], on_demand["used_pct"]), ("USD", 37.6, 24.8))
        self.assertEqual((credits["remaining_pct"], credits["used_pct"]), (75.0, 25.0))
        self.assertEqual(reverse["used"], 12.4)
        snapshot_file = self.root / quota.SNAPSHOT_DIRNAME / "cursor-cli.json"
        self.assertEqual(stat.S_IMODE(snapshot_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(snapshot_file.parent.stat().st_mode), 0o700)
        self.assertNotIn("fixture-value", snapshot_file.read_text(encoding="utf-8"))
        self.assertEqual(saved, quota.read_snapshot(self.root, "cursor-cli"))
        tracks = quota.resolve_agent_quota(self.root, "cursor-cli", "cursor-meter", now=self.now)
        self.assertEqual(tracks["schema"]["cycles"], spec["tracks"]["cycles"]["schema"])
        self.assertEqual(tracks["budget"][0]["schema"], {"limit": "Configured cap"})
        self.assertEqual(tracks["how_to_fetch"], "Export a billing snapshot")
        self.assertEqual(tracks["plan_type"], "Pro")
        self.assertEqual(tracks["updated_at"], updated)

    def test_arc_bindings_preserve_all_four_collected_items(self):
        spec = self.register_push()
        agent = "cursor-cli"
        readings = {
            "cycles": [{"id": "billing", "used_pct": 42.567}, {"id": "account", "remaining_pct": 92}],
            "budget": [
                {"id": "on-demand", "used": 125, "limit": 100},
                {"id": "funds", "label": "Funds", "kind": "balance", "unit": "USD", "remaining": 70},
            ],
        }
        quota.report_snapshot(self.root, agent, {
            "budget": [dict(readings["budget"][1], remaining=100)],
        }, now=self.now)
        snapshot = quota.report_snapshot(self.root, agent, readings, now=self.now)

        def resolve_arcs():
            tracks = quota.resolve_agent_quota(self.root, agent, spec["id"], now=self.now)
            self.assertEqual(tracks["cycles"], snapshot["cycles"])
            self.assertEqual(tracks["budget"], snapshot["budget"])
            return tracks["arcs"]

        for raw in ("none", []):
            with self.subTest(raw=raw):
                quota.set_provider_arcs(self.root, spec["id"], raw)
                self.assertEqual(resolve_arcs(), {"mode": "none", "top": None, "bottom": None})

        quota.set_provider_arcs(self.root, spec["id"], ["cycles:billing:remaining"])
        arcs = resolve_arcs()
        self.assertEqual(arcs["mode"], "explicit")
        self.assertIsNone(arcs["bottom"])
        self.assertEqual((arcs["top"]["display"], arcs["top"]["pct"]), ("remaining", 57.43))

        quota.set_provider_arcs(self.root, spec["id"], [
            "cycles:billing", {"track": "budget", "id": "funds", "label": "Credit", "unit": "dollars"},
        ])
        arcs = resolve_arcs()
        self.assertEqual((arcs["top"]["id"], arcs["top"]["display"], arcs["top"]["pct"]),
                         ("billing", "used", 42.57))
        self.assertEqual(arcs["bottom"], {
            "track": "budget", "id": "funds", "label": "Credit", "display": "remaining", "pct": 70.0,
            "remaining_pct": 70.0, "used_pct": 30.0, "unit": "dollars",
            "kind": "balance", "baseline_mode": "high_water", "missing": False,
        })
        for display, pct in (("used", 100.0), ("remaining", 0.0)):
            with self.subTest(display=display):
                slot = "budget:on-demand" if display == "used" else "budget:on-demand:remaining"
                quota.set_provider_arcs(self.root, spec["id"], {"top": "cycles:account", "bottom": slot})
                bottom = resolve_arcs()["bottom"]
                self.assertEqual((bottom["kind"], bottom["display"], bottom["pct"]), ("spend", display, pct))
                self.assertEqual((bottom["used_pct"], bottom["remaining_pct"]), (125.0, -25.0))

    def test_arc_validation(self):
        spec = self.register_push()
        disabled = quota.register_provider(self.root, "disabled-meter", {
            "mode": "push", "tracks": {"cycles": {"enabled": False}, "budget": "none"},
        })
        for pid, raw, error in (
            (spec["id"], ["cycles:billing"] * 3, "at most 2 primary slots"),
            (spec["id"], {"bottom": "cycles:billing"}, "single arc must be bound to top"),
            (disabled["id"], ["cycles:billing"], "disabled track"),
            (disabled["id"], ["budget:funds"], "disabled track"),
            (spec["id"], ["cycles:billing", "cycles:billing:used"], "same track item twice"),
            (spec["id"], {"middle": "cycles:billing"}, "top/bottom"),
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, error):
                quota.set_provider_arcs(self.root, pid, raw)
        for raw in (
            "cycles", "other:billing", "cycles:Billing", "cycles:billing:invalid",
            {"track": "cycles", "id": "billing", "display": None},
            {"track": "cycles", "id": "billing", "other": "value"},
            {"track": "cycles", "id": "billing", "label": ""},
            {"track": "cycles", "id": "billing", "label": "x" * 41},
            {"track": "cycles", "id": "billing", "unit": "x" * 17},
            {"track": "cycles", "id": "billing", "unit": "bad\nunit"},
            {"track": "cycles", "id": "billing", "label": "password=fixture-value"},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                quota.parse_arc_slot(raw)
        for pid in quota.BUILTIN_PROVIDER_IDS:
            with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, "protected"):
                quota.set_provider_arcs(self.root, pid, "none")
        with self.assertRaisesRegex(ValueError, "unknown quota provider"):
            quota.set_provider_arcs(self.root, "missing", "none")
        self.assertEqual(quota.get_provider(self.root, spec["id"]), spec)

    def test_explicit_arcs_before_first_snapshot(self):
        spec = self.register_push()
        top = {
            "track": "cycles", "id": "billing", "label": "Billing cycle", "display": "used",
            "pct": None, "remaining_pct": None, "used_pct": None, "unit": "%",
            "kind": None, "baseline_mode": None, "missing": True,
        }
        for bindings, bottom_id in ((["cycles:billing"], None), (["cycles:billing", "budget:funds"], "funds")):
            with self.subTest(bindings=bindings):
                quota.set_provider_arcs(self.root, spec["id"], bindings)
                tracks = quota.resolve_agent_quota(self.root, "cursor-cli", spec["id"], now=self.now)
                arcs = tracks["arcs"]
                self.assertEqual(arcs["mode"], "explicit")
                self.assertEqual(arcs["top"], top)
                if bottom_id is None:
                    self.assertIsNone(arcs["bottom"])
                else:
                    bottom = arcs["bottom"]
                    self.assertEqual((bottom["id"], bottom["label"], bottom["display"]),
                                     (bottom_id, bottom_id, "remaining"))
                    self.assertIsNone(bottom["pct"])
                    self.assertTrue(bottom["missing"])

    def test_legacy_providers_auto_select_declared_then_live_items(self):
        spec = self.register_push()
        del spec["arcs"]
        registry.write_json(self.root / quota.PROVIDERS_FILENAME, {"v": 1, "providers": {spec["id"]: spec}})
        self.assertIsNone(quota.get_provider(self.root, spec["id"])["arcs"])

        def resolve_arcs():
            tracks = quota.resolve_agent_quota(self.root, "cursor-cli", spec["id"], now=self.now)
            self.assertEqual(tracks["arcs"]["mode"], "auto")
            return tracks["arcs"]

        arcs = resolve_arcs()
        self.assertEqual([arcs[slot]["id"] for slot in ("top", "bottom")], ["billing", "account"])
        self.assertTrue(arcs["top"]["missing"])
        self.assertTrue(arcs["bottom"]["missing"])
        readings = {"budget": [{"id": "on-demand", "used": 25, "limit": 100}]}
        quota.report_snapshot(self.root, "cursor-cli", readings, now=self.now)
        arcs = resolve_arcs()
        self.assertEqual((arcs["top"]["id"], arcs["top"]["display"], arcs["top"]["pct"]), ("on-demand", "used", 25.0))
        self.assertFalse(arcs["top"]["missing"])
        self.assertIsNone(arcs["bottom"])
        readings["cycles"] = [{"id": "account", "remaining_pct": 66}]
        quota.report_snapshot(self.root, "cursor-cli", readings, now=self.now)
        arcs = resolve_arcs()
        self.assertEqual([arcs[slot]["id"] for slot in ("top", "bottom")], ["account", "on-demand"])

    def test_builtin_arcs_and_probing(self):
        providers = quota.builtin_providers()
        none = {"top": None, "bottom": None}
        self.assertEqual(providers["none"]["arcs"], none)
        tracks = quota.builtin_tracks("none", None)
        self.assertEqual(tracks["arcs"], dict(none, mode="none"))
        self.assertFalse(tracks["probing"])

        for pid in ("agy", "codex"):
            with self.subTest(pid=pid):
                self.assertEqual(providers[pid]["arcs"], {
                    "top": {"track": "cycles", "id": "5h", "display": "remaining"},
                    "bottom": {"track": "cycles", "id": "week", "display": "remaining"},
                })
                tracks = quota.builtin_tracks(pid, {
                    "available": True, "probing": True,
                    "quota_5h_remaining_pct": 70, "quota_week_remaining_pct": 80,
                })
                arcs = tracks["arcs"]
                self.assertEqual(arcs["mode"], "explicit")
                self.assertEqual((arcs["top"]["pct"], arcs["bottom"]["pct"]), (70.0, 80.0))
                self.assertTrue(tracks["probing"])

    def test_command_probe_timeout_limit(self):
        raw = {"mode": "command", "command": {"argv": ["python3", "probe.py"], "timeout_sec": 30}}
        self.assertEqual(quota.register_provider(self.root, "meter", raw)["command"]["timeout_sec"], 30)
        raw["command"]["timeout_sec"] = 31
        with self.assertRaisesRegex(ValueError, "command.timeout_sec"):
            quota.register_provider(self.root, "meter", raw, overwrite=True)
        self.assertEqual(quota.get_provider(self.root, "meter")["command"]["timeout_sec"], 30)

    def test_prepaid_reports_persist_the_high_water_mark(self):
        self.register_push()
        readings = (
            ("funds", 20.0, 20.0, 100.0, 0.0, 0.0),
            ("funds", 14.0, 20.0, 70.0, 6.0, 30.0),
            ("funds", 64.0, 64.0, 100.0, 0.0, 0.0),
            ("funds", 48.0, 64.0, 75.0, 16.0, 25.0),
            ("empty", 0.0, 0.0, 0.0, 0.0, None),
            ("empty", 10.0, 10.0, 100.0, 0.0, 0.0),
        )
        for item_id, remaining, baseline, remaining_pct, used, used_pct in readings:
            with self.subTest(item_id=item_id, remaining=remaining):
                saved = quota.report_snapshot(self.root, "cursor-cli", {"budget": [
                    {"id": item_id, "kind": "balance", "unit": "USD", "remaining": remaining},
                ]}, now=self.now)
                self.assertEqual(quota.read_snapshot(self.root, "cursor-cli"), saved)
                item, = saved["budget"]
                expected = dict(baseline=baseline, limit=baseline, baseline_mode="high_water",
                                remaining_pct=remaining_pct, used=used, used_pct=used_pct)
                self.assertEqual({key: item[key] for key in expected}, expected)

    def test_budget_baseline_mode_defaults_and_overrides(self):
        balance = {"label": "Funds", "kind": "balance", "unit": "USD"}
        spec = quota.register_provider(self.root, "prepaid", {
            "mode": "push", "tracks": {"budget": [
                dict(balance, id="fixed-funds", baseline_mode="fixed"),
                dict(balance, id="high-water-funds", baseline_mode="high_water"),
            ]},
        })
        spec = quota.get_provider(self.root, spec["id"])
        cases = (
            ({"id": "spend", "kind": "spend", "unit": "USD"}, "fixed", 20.0),
            (dict(balance, id="default-funds"), "fixed", 20.0),
            ({"id": "fixed-funds"}, "fixed", 20.0),
            ({"id": "fixed-funds", "baseline_mode": None, "limit": None}, "fixed", None),
            ({"id": "high-water-funds"}, "high_water", 25.0),
            ({"id": "high-water-funds", "baseline_mode": "fixed"}, "fixed", 20.0),
            ({"id": "fixed-funds", "baseline_mode": "high_water"}, "high_water", 25.0),
        )
        for entry, mode, limit in cases:
            with self.subTest(entry=entry):
                snapshot = quota.normalize_snapshot(spec, {
                    "budget": [{"limit": 20.0, "remaining": 25.0, **entry}],
                }, now=self.now)
                item, = snapshot["budget"]
                self.assertEqual((item["baseline_mode"], item["limit"]), (mode, limit))
                if mode == "fixed":
                    self.assertNotIn("baseline", item)
                else:
                    self.assertEqual(item["baseline"], limit)

    def test_legacy_balance_limit_and_invalid_previous_baselines(self):
        spec = self.register_push()
        raw = {"budget": [{"id": "funds", "kind": "balance", "unit": "USD", "remaining": 0.5}]}
        cases = [({"limit": 20.0}, 20.0), ({"baseline": 0.0, "limit": 20.0}, 0.5)]
        cases.extend(({"baseline": value}, 0.5) for value in (True, -1, "20", float("inf"), float("nan")))
        for old_values, expected in cases:
            with self.subTest(old_values=old_values):
                saved = quota.normalize_snapshot(
                    spec, raw, now=self.now, previous_snapshot={"budget": [{"id": "funds", **old_values}]},
                )
                self.assertEqual(saved["budget"][0]["baseline"], expected)

    def test_snapshot_validation_and_ttl(self):
        spec = self.register_push(ttl=20)
        invalid = (
            [],
            {"available": 1},
            {"updated_at": "a moment ago"},
            {"extra": {str(i): i for i in range(17)}},
            {"extra": {"nested": [float("inf")]}},
            {"cycles": [{"id": "billing", "used_pct": 101}]},
            {"cycles": [{"id": "billing", "remaining_pct": -1}]},
            {"cycles": [{"id": "billing", "remaining_pct": True}]},
            {"cycles": [{"id": "billing", "window_sec": True}]},
            {"cycles": [{"id": "billing", "used_pct": float("nan")}]},
            {"cycles": [{"id": "billing", "used": -1, "limit": 50}]},
            {"cycles": [{"id": "billing", "used": 51, "limit": 50}]},
            {"cycles": [{"id": "billing", "used": 1}, {"id": "billing", "used": 2}]},
            {"cycles": [{"id": str(i)} for i in range(quota.MAX_TRACK_ITEMS + 1)]},
            {"budget": [{"id": "on-demand", "used": -1}]},
            {"budget": [{"id": "on-demand", "limit": -1}]},
            {"budget": [{"id": "on-demand", "remaining": -1}]},
            {"budget": [{"id": "on-demand", "limit": False}]},
            {"budget": [{"id": "on-demand", "used": float("inf")}]},
        )
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                quota.normalize_snapshot(spec, raw, now=self.now)
        for mode in ("unknown", "", False, 1, [], {}):
            with self.subTest(mode=mode):
                entry = {"id": "on-demand", "baseline_mode": mode}
                with self.assertRaisesRegex(ValueError, "baseline_mode"):
                    quota.normalize_snapshot(spec, {"budget": [entry]}, now=self.now)
                with self.assertRaisesRegex(ValueError, "baseline_mode"):
                    quota.register_provider(self.root, "invalid-mode", {
                        "mode": "push", "tracks": {"budget": [dict(entry, label="Spend", unit="USD")]},
                    })
        sample = quota.normalize_snapshot(spec, {}, now=self.now)
        self.assertFalse(quota.is_snapshot_stale(sample, spec, now=self.now + timedelta(seconds=20)))
        self.assertTrue(quota.is_snapshot_stale(sample, spec, now=self.now + timedelta(seconds=21)))
        self.assertFalse(quota.is_snapshot_stale(sample, dict(spec, ttl_sec=0), now=self.now + timedelta(days=90)))
        self.assertFalse(quota.is_snapshot_stale({"updated_at": None}, spec, now=self.now))
        hidden = quota.register_provider(self.root, "hidden", {
            "mode": "push", "tracks": {"cycles": {"enabled": False}, "budget": "none"},
        })
        snap = quota.normalize_snapshot(hidden, {"cycles": {"ignored": 1}, "budget": [{"ignored": 2}]})
        self.assertIsNone(snap["cycles"])
        self.assertIsNone(snap["budget"])
        for agent in ("agy", "gemini", "unknown"):
            with self.subTest(agent=agent), self.assertRaises(ValueError):
                quota.report_snapshot(self.root, agent, {})
        self.assertIsNone(quota.read_snapshot(self.root, "cursor-cli"))

    def test_snapshot_paths_reject_symlinks_and_traversal(self):
        self.register_push()
        with self.assertRaises(ValueError):
            quota.read_snapshot(self.root, "../escape")
        directory = self.root / quota.SNAPSHOT_DIRNAME
        target = self.root / "target"
        target.mkdir()
        directory.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            quota.report_snapshot(self.root, "cursor-cli", {})
        self.assertEqual(list(target.iterdir()), [])
        directory.unlink()
        directory.mkdir()
        sensitive = target / "file.json"
        sensitive.write_text("{}", encoding="utf-8")
        (directory / "cursor-cli.json").symlink_to(sensitive)
        for operation in (quota.read_snapshot, quota.clear_snapshot):
            with self.assertRaises(ValueError):
                operation(self.root, "cursor-cli")
        self.assertEqual(sensitive.read_text(encoding="utf-8"), "{}")

    def test_command_probe_cache_failure_backoff_and_recovery(self):
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "counter = Path(sys.argv[2]) / 'count'\n"
            "counter.open('a').write(sys.argv[1] + '\\n')\n"
            "if Path('fail').exists():\n"
            "    sys.exit('authorization: Bearer fixture-value')\n"
            "print(json.dumps({'plan_type': sys.argv[1], 'cycles': ["
            "{'id': '5h', 'label': 'Five hours', 'remaining_pct': 78}], 'budget': ["
            "{'id': 'funds', 'label': 'Funds', 'kind': 'balance', 'unit': 'USD', 'remaining': 2}]}))\n"
        )
        self.register_command(script)
        counter = self.root / "count"
        initial = self.resolve()
        self.assertFalse(initial["available"])
        self.assertFalse(counter.exists())
        ok = self.resolve(allow_command=True)
        self.assertEqual(ok["plan_type"], "cursor-cli")
        self.assertEqual(ok["cycles"][0]["remaining_pct"], 78)
        self.assertEqual(ok["budget"][0]["remaining"], 2)
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["source"], "command")
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["cursor-cli"])
        cached = self.resolve(now=self.now + timedelta(seconds=60), allow_command=True)
        self.assertEqual(cached, ok)
        self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["cursor-cli"])
        fail_flag = self.root / "fail"
        fail_flag.touch()
        failed_at = self.now + timedelta(seconds=121)
        failed = self.resolve(now=failed_at, allow_command=True)
        self.assertTrue(failed["available"])
        self.assertTrue(failed["stale"])
        for key in ("updated_at", "cycles", "budget"):
            self.assertEqual(failed[key], ok[key])
        self.assertIn("status 1", failed["last_error"])
        self.assertNotIn("fixture-value", failed["last_error"])
        snapshot = quota.read_snapshot(self.root, "cursor-cli")
        self.assertEqual(snapshot["last_probe_at"], failed_at.isoformat())
        cached_error = self.resolve(now=failed_at + timedelta(seconds=59), allow_command=True)
        self.assertEqual(cached_error, failed)
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 2)
        fail_flag.unlink()
        recovered = self.resolve(now=failed_at + timedelta(seconds=60), allow_command=True)
        self.assertFalse(recovered["stale"])
        self.assertIsNone(recovered["last_error"])
        self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 3)

    def test_background_probe_is_nonblocking_and_single_flight(self):
        self.register_command(
            "import time\n"
            "from pathlib import Path\n"
            "time.sleep(0.25)\n"
            "with Path('count').open('a', encoding='utf-8') as counter:\n"
            "    counter.write('probe\\n')\n"
            "print('{\"plan_type\": \"Fresh\"}')\n"
        )
        started, release = threading.Event(), threading.Event()
        probe_agent = quota.probe_agent

        def probe(*args, **kwargs):
            started.set()
            if not release.wait(timeout=2.0):
                raise AssertionError("background probe blocked its caller")
            return probe_agent(*args, **kwargs)

        with patch.object(quota, "probe_agent", side_effect=probe):
            try:
                first = self.resolve(allow_command=True, background_command=True)
                self.assertTrue(first["probing"])
                self.assertFalse(first["available"])
                self.assertTrue(started.wait(timeout=2.0))
                self.assertTrue(quota.is_probing(self.root, "cursor-cli"))
                self.assertEqual(self.resolve(allow_command=True, background_command=True), first)
                self.assertTrue(self.resolve()["probing"])
                with patch.object(overlay_data, "_load_agy_live_quota", return_value=self.no_builtin_readings["agy"]):
                    with patch.object(overlay_data, "_load_codex_live_quota", return_value=self.no_builtin_readings["codex"]):
                        payload = overlay_data.build_quota_payload(self.root, now=self.now)
                channel = next(row for row in payload["channels"] if row["id"] == "cursor-cli")
                self.assertTrue(channel["probing"])
                self.assertTrue(channel["quota_tracks"]["probing"])
            finally:
                release.set()
                quota.wait_for_probes()

        self.assertEqual((self.root / "count").read_text(encoding="utf-8").splitlines(), ["probe"])
        self.assertFalse(quota.is_probing(self.root, "cursor-cli"))
        fresh = self.resolve(now=datetime.now(timezone.utc), allow_command=True, background_command=True)
        self.assertTrue(fresh["available"])
        self.assertFalse(fresh["stale"])
        self.assertFalse(fresh["probing"])
        self.assertEqual(fresh["plan_type"], "Fresh")

    @unittest.skipUnless(os.name == "posix", "requires POSIX PTY support")
    def test_slash_pty_probe_and_cli_register_refresh(self):
        raw = self.slash_provider()
        self.register_slash(raw)

        def check_readings(snapshot):
            self.assertTrue(snapshot["available"])
            self.assertIsNone(snapshot["last_error"])
            self.assertEqual(snapshot["plan_type"], "Pro")
            self.assertEqual(snapshot["status_note"], "Current")
            self.assertEqual([(item["id"], item["remaining_pct"]) for item in snapshot["cycles"]],
                             [("short", 73), ("week", 60), ("month", 32)])
            first = snapshot["cycles"][0]
            self.assertEqual(first["period_label"], "Five hours")
            self.assertTrue(first["blocking"])
            self.assertEqual(first["reset_at"], "2026-06-01T14:00:00+00:00")
            spend, credits = snapshot["budget"]
            self.assertEqual((spend["id"], spend["note"], spend["used_pct"]), ("spend", "disabled", None))
            self.assertEqual((credits["id"], credits["remaining"]), ("credits", 1234.5))

        def check_arcs(row):
            arcs = row["arcs"]
            self.assertEqual(set(arcs), {"mode", "top", "bottom"})
            self.assertEqual(arcs["mode"], "explicit")
            self.assertEqual((arcs["top"]["id"], arcs["top"]["pct"]), ("short", 73))
            self.assertEqual((arcs["bottom"]["id"], arcs["bottom"]["pct"]), ("week", 40))

        snapshot = quota.probe_agent(self.root, "cursor-cli", now=self.now)
        check_readings(snapshot)
        self.assertEqual(snapshot["source"], "slash")
        check_arcs(self.resolve())
        close_marker = self.root / "probe-closed"
        self.assertTrue(close_marker.exists())
        close_marker.unlink()

        slash = dict(raw["slash"], command="/overridden", argv=["missing-meter"], timeout_sec=30)
        self.run_cli("quota", "provider", "register", "cli-meter", "--slash", json.dumps(slash),
                     "--slash-command", "/usage", "--argv", json.dumps(raw["slash"]["argv"]), "--timeout", "3",
                     "--cycles", "[]", "--budget", "[]", "--arcs", json.dumps(raw["arcs"]))
        shown, _ = self.run_cli("quota", "provider", "show", "cli-meter")
        self.assertTrue(any(line.startswith("slash ") for line in shown.splitlines()))
        shown, _ = self.run_cli("quota", "provider", "show", "cli-meter", "--json")
        provider = json.loads(shown)
        self.assertEqual(provider["mode"], "slash")
        self.assertEqual(provider["slash"], quota.get_provider(self.root, "local-meter")["slash"])

        self.run_cli("agent", "quota", "cursor-cli", "cli-meter")
        refreshed, _ = self.run_cli("quota", "refresh", "cursor-cli", "--json")
        row = json.loads(refreshed)
        self.assertEqual(row["mode"], "slash")
        check_readings(row)
        check_arcs(row)
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["source"], "slash")
        self.assertTrue(close_marker.exists())

        path = self.root / "provider.json"
        path.write_text(json.dumps({"slash": raw["slash"]}), encoding="utf-8")
        self.run_cli("quota", "provider", "register", "file-meter", "--mode", "slash", "--file", str(path),
                     "--argv", json.dumps(raw["slash"]["argv"]), "--timeout", "4")
        self.assertEqual(quota.get_provider(self.root, "file-meter")["slash"]["timeout_sec"], 4.0)

    @unittest.skipUnless(os.name == "posix", "requires POSIX PTY support")
    def test_slash_parser_persists_high_water_balance_and_redacts_errors(self):
        spec = self.slash_provider()
        parser = self.root / "parse_usage.py"
        parser.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "assert Path(sys.argv[2]) == Path.cwd()\n"
            "text = sys.stdin.read()\n"
            "assert text.startswith('Balance: ')\n"
            "item = dict(id='funds', kind='balance', unit='USD', baseline_mode='high_water', "
            "remaining=float(text.split()[1]))\n"
            "print(json.dumps(dict(plan_type=sys.argv[1], budget=[item])))\n",
            encoding="utf-8",
        )
        spec["slash"].update(extract=None, done_pattern=None, parser_argv=[sys.executable, parser.name, "{agent}", "{root}"])
        self.register_slash(spec)
        for remaining, pct in ((20, 100), (14, 70)):
            with self.subTest(remaining=remaining):
                (self.root / "balance").write_text(str(remaining), encoding="utf-8")
                snapshot = quota.probe_agent(self.root, "cursor-cli", now=self.now)
                self.assertIsNone(snapshot["last_error"])
                self.assertEqual((snapshot["source"], snapshot["plan_type"]), ("slash", "cursor-cli"))
                item, = snapshot["budget"]
                self.assertEqual(item["baseline_mode"], "high_water")
                self.assertEqual((item["baseline"], item["remaining"], item["remaining_pct"]), (20, remaining, pct))

        parser.write_text("import sys\nsys.exit('authorization: Bearer fixture-value')\n", encoding="utf-8")
        failed = quota.probe_agent(self.root, "cursor-cli", now=self.now + timedelta(seconds=1))
        self.assertEqual(failed["budget"], snapshot["budget"])
        self.assertIn("status 1", failed["last_error"])
        self.assertIn("***", failed["last_error"])
        self.assertNotIn("fixture-value", failed["last_error"])
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli"), failed)

    @unittest.skipUnless(os.name == "posix", "requires POSIX PTY support")
    def test_slash_failures_preserve_snapshot_and_reap_process_group(self):
        spec = self.slash_provider()
        spec["slash"]["timeout_sec"] = 1.5
        self.register_slash(spec)
        previous = quota.probe_agent(self.root, "cursor-cli", now=self.now)
        self.assertIsNone(previous["last_error"])
        self.assertTrue(previous["available"])

        for seconds, scenario, expected in (
            (1, "timeout", "timed out waiting for done_pattern"),
            (2, "unmatched", "did not match any extraction rule"),
        ):
            with self.subTest(scenario=scenario):
                (self.root / "scenario").write_text(scenario, encoding="utf-8")
                now = self.now + timedelta(seconds=seconds)
                failed = quota.probe_agent(self.root, "cursor-cli", now=now)
                self.assertIn(expected, failed["last_error"])
                self.assertNotIn("fixture-value", failed["last_error"])
                self.assertEqual(failed["last_probe_at"], now.isoformat())
                self.assertEqual(failed, dict(previous, last_probe_at=now.isoformat(), last_error=failed["last_error"]))
                self.assertEqual(quota.read_snapshot(self.root, "cursor-cli"), failed)
                leader = int((self.root / "probe-pid").read_text(encoding="utf-8"))
                child = int((self.root / "child-pid").read_text(encoding="utf-8"))
                for pid in (leader, child):
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                with self.assertRaises(ProcessLookupError):
                    os.killpg(leader, 0)

    @unittest.skipUnless(os.name == "posix", "requires POSIX PTY support")
    def test_slash_background_probe_is_single_flight(self):
        self.register_slash(self.slash_provider())
        started, release = threading.Event(), threading.Event()
        run_pty = quota._run_slash_pty

        def run(*args):
            started.set()
            if not release.wait(timeout=2.0):
                raise AssertionError("background slash probe blocked its caller")
            return run_pty(*args)

        with patch.object(quota, "_run_slash_pty", side_effect=run) as probe:
            try:
                first = self.resolve(allow_command=True, background_command=True)
                self.assertTrue(first["probing"])
                self.assertFalse(first["available"])
                self.assertTrue(started.wait(timeout=2.0))
                self.assertEqual(self.resolve(allow_command=True, background_command=True), first)
                self.assertTrue(self.resolve()["probing"])
            finally:
                release.set()
                quota.wait_for_probes()
            probe.assert_called_once()

        self.assertEqual((self.root / "probe-count").read_text(encoding="utf-8").splitlines(), ["cursor-cli"])
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["source"], "slash")
        fresh = self.resolve(now=datetime.now(timezone.utc), allow_command=True, background_command=True)
        self.assertTrue(fresh["available"])
        self.assertFalse(fresh["probing"])
        self.assertEqual(fresh["plan_type"], "Pro")

    @unittest.skipUnless(os.name == "posix", "requires POSIX PTY support")
    def test_slash_closes_pty_master_before_sigterm_and_sigkill_reap(self):
        script = self.root / "stubborn_pty.py"
        script.write_text(
            "import os, signal, time, tty\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            # Force startup past the old 50 ms guess. tty.setraw discards already-queued keys.
            "time.sleep(0.09)\n"
            "tty.setraw(0)\n"
            "os.write(1, b'probe-ready\\r\\n')\n"
            "Path('stubborn-pid').write_text(str(os.getpid()), encoding='utf-8')\n"
            "buf = b''\n"
            "while len(buf) < 7:\n"
            "    buf += os.read(0, 7 - len(buf))\n"
            "os.write(1, b'Plan: Ultra\\r\\nIncluded 79% used\\r\\nEsc to close\\r\\n')\n"
            "os.write(1, b'X' * 32768)\n"
            "while True:\n"
            "    time.sleep(0.2)\n",
            encoding="utf-8",
        )
        spec = {
            "mode": "slash",
            "tracks": {"cycles": [{"id": "included", "label": "Included", "mode": "used"}], "budget": None},
            "slash": {
                "argv": [sys.executable, script.name],
                "command": "/usage",
                "timeout_sec": 4,
                "startup_delay_sec": 2,
                "ready_pattern": "^probe-ready$",
                "confirm_delay_sec": 0.02,
                "done_pattern": "^Esc to close$",
                "settle_sec": 0.02,
                "exit_keys": ["esc", "ctrl_c"],
                "extract": {
                    "plan_type_regex": "^Plan: (.+)$",
                    "cycles": [{"id": "included", "used_pct_regex": r"^Included (\d+)% used$"}],
                },
            },
        }
        self.register_slash(spec)
        snapshot = quota.probe_agent(self.root, "cursor-cli", now=self.now)
        self.assertIsNone(snapshot["last_error"])
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["plan_type"], "Ultra")
        self.assertEqual(snapshot["cycles"][0]["used_pct"], 79.0)
        pid = int((self.root / "stubborn-pid").read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_command_probe_errors_and_force_refresh(self):
        self.register_command(f"print('x' * {quota.MAX_PROBE_STDOUT_BYTES + 1})\n")
        result = self.resolve(allow_command=True)
        self.assertFalse(result["available"])
        self.assertIsNone(result["updated_at"])
        self.assertIn("65536", result["last_error"])
        with patch.object(quota.subprocess, "run") as run:
            self.assertEqual(self.resolve(now=self.now + timedelta(seconds=5), allow_command=True), result)
            run.assert_not_called()
        (self.root / "probe.py").write_text("print('invalid document')\n", encoding="utf-8")
        malformed = self.resolve(now=self.now + timedelta(seconds=10), force_refresh=True)
        self.assertIn("invalid JSON", malformed["last_error"])
        with patch.object(quota.subprocess, "run", side_effect=subprocess.TimeoutExpired("meter", 5.0)) as run:
            timed_out = self.resolve(now=self.now + timedelta(seconds=20), force_refresh=True)
            self.assertIn("timed out", timed_out["last_error"])
            self.assertEqual(run.call_args.kwargs, {
                "shell": False, "stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE, "cwd": self.root, "timeout": 5.0, "check": False,
            })

    def test_command_probes_persist_the_baseline_per_provider(self):
        spec = self.register_command(
            "import json\n"
            "from pathlib import Path\n"
            "remaining = float(Path('balance').read_text(encoding='utf-8'))\n"
            "print(json.dumps({'budget': ["
            "{'id': 'funds', 'kind': 'balance', 'unit': 'USD', 'remaining': remaining}]}))\n"
        )
        balance_file = self.root / "balance"
        for remaining, baseline, remaining_pct in ((20, 20, 100), (14, 20, 70), (64, 64, 100)):
            with self.subTest(remaining=remaining):
                balance_file.write_text(str(remaining), encoding="utf-8")
                snapshot = quota.probe_agent(self.root, "cursor-cli", now=self.now)
                self.assertEqual(snapshot, quota.read_snapshot(self.root, "cursor-cli"))
                item, = snapshot["budget"]
                self.assertEqual((item["baseline"], item["remaining_pct"]), (baseline, remaining_pct))

        quota.register_provider(self.root, "new-meter", dict(spec, id="new-meter"))
        registry.set_quota_provider(self.root, "cursor-cli", "new-meter")
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["provider_id"], "local-meter")
        balance_file.write_text("12", encoding="utf-8")
        snapshot = quota.probe_agent(self.root, "cursor-cli", now=self.now)
        self.assertEqual(snapshot["provider_id"], "new-meter")
        item, = snapshot["budget"]
        self.assertEqual((item["baseline"], item["limit"], item["remaining_pct"]), (12.0, 12.0, 100.0))

    def test_probe_does_not_overwrite_concurrent_report(self):
        self.register_command("print('{}')\n")

        def run(*args, **kwargs):
            self.assertFalse(registry.holds_lock(self.root))
            quota.report_snapshot(self.root, "cursor-cli", {"plan_type": "Pushed"}, now=self.now)
            return subprocess.CompletedProcess(args[0], 0, b'{"plan_type": "Probed"}', b"")

        with patch.object(quota.subprocess, "run", side_effect=run):
            self.assertEqual(self.resolve(force_refresh=True)["plan_type"], "Pushed")
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["source"], "push")

    def test_dispatch_checks_blocking_freshness_resets_and_overrides(self):
        self.register_push(ttl=120)
        quota.report_snapshot(self.root, "cursor-cli", {
            "cycles": [{"id": "billing", "used_pct": 100}],
            "budget": [{"id": "soft", "unit": "USD", "used": 25, "limit": 25}],
        }, now=self.now)
        self.assertTrue(self.check()["available"])
        quota.report_snapshot(self.root, "cursor-cli", {
            "cycles": [{"id": "account", "remaining_pct": 0}],
            "budget": [
                {"id": "on-demand", "used": 40, "limit": 40,
                 "reset_at": (self.now + timedelta(hours=1)).isoformat()},
            ],
        }, now=self.now)
        blocked = self.check()
        self.assertFalse(blocked["available"])
        self.assertEqual(blocked["unavailable_reason"], availability.REASON_QUOTA_EXHAUSTED)
        self.assertEqual(blocked["available_at"], (self.now + timedelta(hours=1)).isoformat())
        self.assertTrue(self.check(self.now + timedelta(seconds=121))["available"])
        cases = (
            ({"cycles": [{"id": "account", "remaining_pct": 0}]}, False),
            ({"cycles": [{"id": "account", "remaining_pct": 0, "reset_at": self.now.isoformat()}]}, True),
            ({"budget": [{"id": "on-demand", "used": 9, "limit": 9}]}, False),
            ({"budget": [{"id": "on-demand", "used": 0, "limit": 0}]}, True),
            ({"budget": [{"id": "prepaid", "unit": "USD", "kind": "balance",
                          "remaining": 0, "blocking": True}]}, False),
            ({"cycles": [{"id": "account", "remaining_pct": 0}], "available": False}, True),
        )
        for override, expected in cases:
            with self.subTest(override=override):
                self.assertEqual(self.check(overrides={"cursor-meter": override})["available"], expected)
        overridden = self.check(overrides={
            "cursor-meter": {"cycles": [{"id": "account", "remaining_pct": 0}]},
            "cursor-cli": {"available": True, "stale": True},
        })
        self.assertTrue(overridden["available"])

    def test_cooldown_clears_only_on_new_all_positive_blocking_readings(self):
        self.register_push(ttl=120)
        availability.record_cooldown(self.root, "cursor-cli", now_dt=self.now)
        ready = {
            "cycles": [{"id": "account", "remaining_pct": 10}],
            "budget": [{"id": "on-demand", "used": 2, "limit": 10}],
        }
        quota.report_snapshot(self.root, "cursor-cli", ready, now=self.now)
        later = self.now + timedelta(seconds=10)
        self.assertFalse(self.check(later)["available"])
        quota.report_snapshot(self.root, "cursor-cli", {
            "cycles": [{"id": "billing", "remaining_pct": 10}],
        }, now=later)
        self.assertFalse(self.check(later)["available"])
        quota.report_snapshot(self.root, "cursor-cli", {
            **ready, "budget": [{"id": "on-demand", "limit": 10}],
        }, now=later)
        self.assertFalse(self.check(later)["available"])
        quota.report_snapshot(self.root, "cursor-cli", ready, now=later)
        self.assertTrue(self.check(later)["available"])
        self.assertFalse(availability.clear_cooldown(self.root, "cursor-cli"))

    def test_overlay_adds_tracks_without_changing_legacy_readings(self):
        self.register_push()
        quota.report_snapshot(self.root, "cursor-cli", {
            "plan_type": "Pro", "status_note": "Latest billing report",
            "cycles": [{"id": "billing", "used_pct": 25}],
        }, now=self.now)
        groups = [{"label": "Gemini Models", "buckets": []}]
        agy = {"available": True, "quota_5h_remaining_pct": 70, "groups": groups}
        codex = {"available": True, "quota_5h_remaining_pct": 55, "quota_week_remaining_pct": 83,
                 "plan_type": "plus", "updated_at": self.now.isoformat()}
        with patch.object(overlay_data, "_load_agy_live_quota", return_value=agy):
            with patch.object(overlay_data, "_load_codex_live_quota", return_value=codex):
                payload = overlay_data.build_quota_payload(self.root, now=self.now)
        channels = {row["id"]: row for row in payload["channels"]}
        self.assertEqual(set(channels), {"cursor-cli", "agy", "codex", "gemini", "api"})
        keys = set(quota.builtin_tracks("none", None))
        for row in channels.values():
            self.assertEqual(set(row["quota_tracks"]), keys)
            self.assertIn("quota_5h_remaining_pct", row)
            self.assertIn("quota_week_remaining_pct", row)
            self.assertIn("reset_at", row)
            self.assertIn("quota_status", row)
        self.assertEqual(channels["agy"]["quota_groups"], groups)
        self.assertEqual(channels["agy"]["quota_tracks"]["cycles"][0]["groups"], groups)
        self.assertEqual(channels["codex"]["quota_week_remaining_pct"], 83)
        self.assertEqual(channels["codex"]["quota_tracks"]["cycles"][1]["remaining_pct"], 83)
        custom = channels["cursor-cli"]
        self.assertIsNone(custom["quota_5h_remaining_pct"])
        self.assertEqual(custom["plan_type"], "Pro")
        self.assertEqual(custom["quota_status"], "Latest billing report")
        self.assertEqual(custom["quota_tracks"]["cycles"][0]["remaining_pct"], 75)
        for name in ("api", "gemini"):
            self.assertIsNone(channels[name]["quota_tracks"]["cycles"])
            self.assertIsNone(channels[name]["quota_tracks"]["budget"])
        self.assertEqual(quota.builtin_tracks("agy", None)["cycles"][0]["groups"], [])

    def test_cli_provider_agent_report_and_show(self):
        self.run_cli("quota", "provider", "register", "hidden", "--mode", "push", "--label", "Hidden",
                     "--cycles", "none", "--budget", "none", "--ttl", "0")
        listed, _ = self.run_cli("quota", "provider", "list", "--json")
        self.assertEqual([row["id"] for row in json.loads(listed)], ["none", "agy", "codex", "hidden"])
        shown, _ = self.run_cli("quota", "provider", "show", "hidden", "--json")
        self.assertEqual(json.loads(shown)["tracks"], {"cycles": None, "budget": None})
        self.run_cli("agent", "register", "meter-agent", "--short", "Mt", "--quota", "hidden")
        self.run_cli("agent", "register", "other-agent", "--short", "Ot", "--quota", "missing", code=2)
        self.run_cli("agent", "quota", "cursor-cli", "hidden")
        self.run_cli("quota", "report", "cursor-cli", "--stdin", "--plan", "Pro", "--note", "Current",
                     stdin='{"cycles":[{"id":"hidden","used_pct":42}]}')
        shown, _ = self.run_cli("quota", "show", "cursor-cli", "--json")
        self.assertEqual(json.loads(shown)["plan_type"], "Pro")
        self.assertIsNone(json.loads(shown)["cycles"])
        self.assertIsNone(json.loads(shown)["budget"])
        self.run_cli("quota", "report", "cursor-cli", "--json-data", '{"plan_type":"Basic"}')
        self.run_cli("quota", "report", "cursor-cli", "--clear")
        self.assertIsNone(quota.read_snapshot(self.root, "cursor-cli"))
        _, error = self.run_cli("quota", "provider", "remove", "hidden", code=2)
        self.assertIn("cursor-cli, meter-agent", error)
        self.run_cli("quota", "provider", "remove", "hidden", "--reset-agents")
        self.assertEqual(registry.read(self.root)["meter-agent"]["quota_provider"], "none")

    def test_cli_register_and_update_arcs(self):
        self.run_cli("quota", "provider", "register", "meter", "--mode", "push",
                     "--cycles", "[]", "--budget", "[]", "--arcs", '["cycles:billing","budget:funds"]')
        self.run_cli("agent", "quota", "cursor-cli", "meter")
        command = ("quota", "provider", "arcs", "meter")

        def update(*args):
            output, _ = self.run_cli(*command, *args, "--json")
            return json.loads(output)["arcs"]

        arcs = update("--top", "cycles:billing:used")
        self.assertEqual(arcs["top"], {"track": "cycles", "id": "billing", "display": "used"})
        self.assertEqual(arcs["bottom"], {"track": "budget", "id": "funds"})
        arcs = update("--bottom", "budget:spend")
        self.assertEqual(arcs["top"]["display"], "used")
        self.assertEqual(arcs["bottom"], {"track": "budget", "id": "spend"})
        arcs = update("--top", '{"track":"cycles","id":"billing","label":"Monthly"}', "--bottom", "none")
        self.assertEqual(arcs, {"top": {"track": "cycles", "id": "billing", "label": "Monthly"}, "bottom": None})
        shown, _ = self.run_cli("quota", "show", "cursor-cli")
        self.assertIn("arcs top=cycles:billing:remaining", shown)
        shown, _ = self.run_cli("quota", "show", "cursor-cli", "--json")
        self.assertEqual(json.loads(shown)["arcs"]["top"]["label"], "Monthly")
        self.assertIsNone(json.loads(shown)["arcs"]["bottom"])
        self.assertFalse(json.loads(shown)["probing"])

        self.assertEqual(update("--none"), {"top": None, "bottom": None})
        shown, _ = self.run_cli("quota", "show", "cursor-cli")
        self.assertIn("arcs none", shown)
        self.assertIsNone(update("--auto"))
        shown, _ = self.run_cli("quota", "show", "cursor-cli")
        self.assertNotIn("arcs", shown)
        for args in (
            ("--none", "--auto"), ("--none", "--top", "cycles:billing"),
            ("--auto", "--bottom", "none"), ("--bottom", "budget:funds"), ("--bottom", "none"),
        ):
            with self.subTest(args=args):
                self.run_cli(*command, *args, code=2)
        self.assertIsNone(quota.get_provider(self.root, "meter")["arcs"])

    def test_cli_register_file_refresh_and_show_refresh(self):
        script = self.root / "local_probe.py"
        script.write_text(
            "import json, sys\nprint(json.dumps({'plan_type': sys.argv[1], 'budget': []}))\n", encoding="utf-8",
        )
        provider_file = self.root / "provider.json"
        provider_file.write_text(json.dumps({
            "mode": "command", "tracks": {"cycles": [], "budget": []}, "ttl_sec": 0,
        }), encoding="utf-8")
        self.run_cli("quota", "provider", "register", "local-meter", "--file", str(provider_file),
                     "--argv", json.dumps([sys.executable, script.name, "{agent}"]), "--timeout", "2",
                     "--description", "Local meter", "--how-to-fetch", "Refresh from the workspace")
        self.run_cli("agent", "quota", "cursor-cli", "local-meter")
        report_file = self.root / "report.json"
        report_file.write_text('{"plan_type":"Pushed"}', encoding="utf-8")
        self.run_cli("quota", "report", "cursor-cli", "--file", str(report_file))
        shown, _ = self.run_cli("quota", "show", "cursor-cli", "--json")
        self.assertEqual(json.loads(shown)["plan_type"], "Pushed")
        refreshed, _ = self.run_cli("quota", "refresh", "--all", "--json")
        self.assertEqual([row["agent"] for row in json.loads(refreshed)], ["cursor-cli"])
        shown, _ = self.run_cli("quota", "show", "cursor-cli", "--refresh", "--json")
        self.assertEqual(json.loads(shown)["plan_type"], "cursor-cli")
        refreshed, _ = self.run_cli("quota", "refresh", "cursor-cli", "--json")
        self.assertEqual(json.loads(refreshed)["mode"], "command")
        self.run_cli("quota", "refresh", "gemini", code=2)

    def test_cli_report_resets_the_prepaid_baseline(self):
        self.register_push()
        entry = {"id": "funds", "kind": "balance", "unit": "USD"}
        report = ("quota", "report", "cursor-cli", "--json-data")
        self.run_cli(*report, json.dumps({"budget": [dict(entry, remaining=20.0)]}))
        raw = json.dumps({"budget": [dict(entry, remaining=14.0)]})
        self.run_cli(*report, raw)
        self.assertEqual(quota.read_snapshot(self.root, "cursor-cli")["budget"][0]["baseline"], 20.0)
        self.run_cli(*report, raw, "--reset-baseline")
        shown, _ = self.run_cli("quota", "show", "cursor-cli", "--json")
        item, = json.loads(shown)["budget"]
        self.assertEqual((item["baseline"], item["limit"], item["remaining_pct"]), (14.0, 14.0, 100.0))

    def test_mcp_keeps_exact_tool_set(self):
        server = mcp_server.CollabMCPServer(self.root)
        response = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [tool["name"] for tool in response["result"]["tools"]]
        # MCP 工具集包含绑定身份的单条留言读取，仍不含 quota 或 owner 发送
        self.assertEqual(len(names), mcp_server.MCP_TOOL_COUNT)
        self.assertEqual(set(names), {
            "collab_guide", "collab_context", "collab_list_messages", "collab_show_message",
            "collab_post_call", "collab_post_review", "collab_post_reply", "collab_run",
            "collab_wait", "collab_pickup", "collab_cancel", "collab_api_chat",
            "collab_memory_record", "collab_memory_resolve", "collab_owner_read",
        })
        self.assertFalse(any("quota" in name for name in names))


if __name__ == "__main__":
    unittest.main()
