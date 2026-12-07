"""Quota provider, snapshot, dispatch, overlay and CLI tests."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from collab import availability, cli, mcp_server, quota, registry
from collab.overlay import data as overlay_data


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.now = datetime(2026, 6, 1, 12, tzinfo=timezone.utc)
        self.no_builtin_readings = {"agy": {"available": False}, "codex": {"available": False}}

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

    def resolve(self, *, now=None, allow_command=False, force_refresh=False):
        return quota.resolve_agent_quota(
            self.root, "cursor-cli", "local-meter", now=now or self.now,
            allow_command=allow_command, force_refresh=force_refresh,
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
        self.assertEqual(len(names), 12)
        self.assertEqual(set(names), {
            "collab_guide", "collab_context", "collab_list_messages", "collab_show_message",
            "collab_post_call", "collab_post_review", "collab_post_reply", "collab_run",
            "collab_wait", "collab_pickup", "collab_cancel", "collab_api_chat",
        })
        self.assertFalse(any("quota" in name for name in names))


if __name__ == "__main__":
    unittest.main()
