"""Regression checks for local 1.0 changes carried into the workbench."""
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from collab import cli, runners, schema
from collab.mcp_server import CollabMCPServer


class Baseline(unittest.TestCase):
    def test_weekly_command_returns_only_quota_fields(self):
        sample = dict(quota_week_remaining_pct=63, updated_at="2026-01-01T10:40:00Z",
                      plan_type="test", reset_week_at="2026-01-06T00:00:00Z", unrelated="private")
        command = Path(__file__).resolve().parents[2] / "bin/codex_weekly.py"
        stream = io.StringIO()
        with patch("collab.codex_probe.probe_codex", return_value=sample), redirect_stdout(stream), patch("sys.path", []):
            runpy.run_path(str(command), run_name="__main__")
        result = json.loads(stream.getvalue())
        self.assertEqual(result["cycles"], [dict(id="week", remaining_pct=63, reset_at=sample["reset_week_at"])])
        self.assertNotIn("private", stream.getvalue())
        with patch("collab.codex_probe.probe_codex", return_value=None), patch("sys.path", []):
            with self.assertRaises(SystemExit):
                runpy.run_path(str(command), run_name="__main__")

    def test_api_limits_reach_mcp_and_cli_only_for_api_calls(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2]) as folder:
            root = Path(folder)
            schema.ensure_inboxes(root)
            server = CollabMCPServer(root, default_agent="codex")
            args = dict(model="example", prompt="sample", max_tokens=1200)
            with patch.object(runners, "_complete_api", return_value="ok") as call:
                answer = server.call_tool("collab_api_chat", args)
                self.assertFalse(answer.get("isError"), answer.get("content"))
                self.assertEqual(call.call_args.kwargs["max_tokens"], 1200)
                rejected = server.call_tool("collab_api_chat", dict(args, max_tokens=-1))
                self.assertTrue(rejected["isError"])
                self.assertEqual(call.call_count, 1)
            options = cli.build_parser().parse_args(["post", "call", "--from", "codex", "--to", "agy",
                "--subject", "test", "--cli", "api", "--prompt", "sample", "--max-tokens", "777"])
            self.assertEqual(options.max_tokens, 777)
            src = root / "in.md"
            src.write_text("text")
            with self.assertRaisesRegex(ValueError, "max_tokens"):
                schema.validate_call(dict(cli="codex", cwd=folder, input_path=str(src),
                    output_path=str(root/"out.txt"), max_tokens=42), root=root)
