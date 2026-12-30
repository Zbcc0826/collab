import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from collab import api_channel, runners, schema


class AstraTests(unittest.TestCase):
    def test_bound_alias(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2]) as folder:
            task = Path(folder) / "task.txt"
            task.write_text("sample input")
            raw = dict(cli="api", model="openai-astra", input_path=str(task),
                       output_path=str(task.with_suffix(".out")), cwd=folder)
            row = dict(model_id="gpt-6.3-astra", base_url="https://example.test/v1")
            with patch.object(runners.helper_models, "resolve", return_value=(row, "fake-test-key-123456")), \
                    patch("urllib.request.build_opener") as opener:
                send = opener.return_value.open
                for limit in (None, 24000, 128000):
                    call = schema.validate_call(dict(raw, max_tokens=limit), root=Path(folder))
                    send.return_value = io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
                    self.assertEqual(runners.execute_call(call), (0, "ok", ""))
                    payload = json.loads(send.call_args.args[0].data)
                    self.assertEqual(payload["max_completion_tokens"], limit or 128000)
                    self.assertNotIn("max_tokens", payload)
                send.reset_mock()
                call = schema.validate_call(dict(raw, max_tokens=128001), root=Path(folder))
                self.assertIn("128000", runners.execute_call(call)[2])
                send.assert_not_called()
                for invalid in (0, -1, True, "123"):
                    with self.assertRaises(ValueError):
                        schema.validate_call(dict(raw, max_tokens=invalid), root=Path(folder))
                error = {"error": {"code": "bad_param", "param": "max_tokens",
                                   "message": "unsupported fake-test-key-123456 sample input"}}
                body = io.BytesIO(json.dumps(error).encode())
                send.side_effect = urllib.error.HTTPError("https://example.test", 400, "",
                                                         {"x-request-id": "req_test"}, body)
                code, _, detail = runners.execute_call(schema.validate_call(raw, root=Path(folder)))
                self.assertEqual(code, 1)
                self.assertTrue(body.closed)
                for part in ("400", "req_test", "bad_param", "max_tokens", "unsupported"):
                    self.assertIn(part, detail)
                for part in ("fake-test-key", "sample input"):
                    self.assertNotIn(part, detail)

    def test_compatibility(self):
        prepare = api_channel.prepare_body
        self.assertEqual(prepare({"model": "legacy"})["max_tokens"], 2048)
        for model in ("legacy", "gpt-6.3-astra"):
            body = dict(model=model, max_completion_tokens=987)
            self.assertEqual(prepare(body), body)
            with self.assertRaises(ValueError):
                prepare(dict(body, max_tokens=100))
