"""Wiki CLI and bridge tests with a fake engine and no external requests."""

from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
from urllib.parse import urlsplit

from collab import api_channel, cli, wiki

TEST_KEY = 'fake-test-key-with-"quotes"'
MODEL = {"model_id": "provider/fixed-model", "base_url": "https://example.invalid/v1"}
ENGINE = """
const http = require('node:http');
const [command, ...args] = process.argv.slice(2);
const env = Object.fromEntries(Object.entries(process.env).sort());
function report(response) {
  if (command === 'lint') {
    process.stdout.write(' { "ok": false, "command": "lint" }\\n');
    process.exitCode = 4;
    return;
  }
  process.stdout.write(JSON.stringify({ command, args, env, response }) + '\\n');
}
if (!process.env.WIKI_OPENAI_BASE_URL) {
  report(null);
} else {
  const req = http.request(process.env.WIKI_OPENAI_BASE_URL + '/chat/completions', {
    method: 'POST',
    headers: {
      Authorization: 'Bearer ' + process.env.WIKI_OPENAI_API_KEY,
      'Content-Length': 2,
    },
  }, (res) => {
    let text = '';
    res.setEncoding('utf8');
    res.on('data', (chunk) => { text += chunk; });
    res.on('end', () => report({ status: res.statusCode, body: JSON.parse(text) }));
  });
  req.end('{}');
}
"""


class WikiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {
            "COLLAB_ROOT": str(self.root),
            "PATH": os.environ.get("PATH", ""),
            "SECRET_TEST_KEY": TEST_KEY,
            "COLLAB_API_KEY": TEST_KEY,
            "WIKI_OPENAI_API_KEY": TEST_KEY,
            "LLM_WIKI_HF_ENDPOINT": "https://example.invalid",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.engine = self.root / "engine.cjs"
        self.engine.write_text(ENGINE, encoding="utf-8")

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(["wiki", *args])
        return code, output.getvalue(), errors.getvalue()

    def test_config_reads_updates_and_clears(self):
        code, output, _ = self.invoke("config", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {"engine_path": "", "model_alias": ""})
        self.assertFalse((self.root / "wiki.json").exists())
        code, output, _ = self.invoke("config", "--engine", str(self.engine), "--model", "test-model", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), {"engine_path": str(self.engine), "model_alias": "test-model"})
        self.assertEqual(self.invoke("config", "--clear-model")[0], 0)
        self.assertEqual(wiki.load_config(self.root), {"engine_path": str(self.engine), "model_alias": ""})

    def test_config_rejects_secrets_and_invalid_schema(self):
        with self.assertRaisesRegex(ValueError, "禁止保存密钥"):
            wiki.save_config(self.root, api_key=TEST_KEY)
        path = self.root / "wiki.json"
        self.assertFalse(path.exists())
        for invalid in (
            json.dumps({"key_ref": TEST_KEY}), '{"engine_path": 123}', '{"model_alias": "bad alias"}',
            '{"model_alias": "", "model_alias": "other"}', '[]',
        ):
            with self.subTest(invalid=invalid):
                path.write_text(invalid, encoding="utf-8")
                code, output, _ = self.invoke("config", "--json")
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(output)["code"], "CONFIG_ERROR")
                self.assertNotIn(TEST_KEY, output)

    def test_missing_engine_model_and_node(self):
        with patch.object(wiki, "EphemeralModelBridge") as bridge:
            code, _, error = self.invoke("status")
            self.assertEqual(code, 2)
            self.assertIn("未找到 Wiki 引擎", error)
            self.assertIn("collab wiki config --engine", error)
            wiki.save_config(self.root, engine_path=str(self.engine))
            for args in (("query", "问题"), ("ingest", "--text", "材料", "--yes")):
                code, _, error = self.invoke(*args)
                self.assertEqual(code, 2)
                self.assertIn("collab api add-model", error)
                self.assertIn("collab wiki config --model <alias>", error)
            with patch.object(wiki.shutil, "which", return_value=None):
                code, _, error = self.invoke("status")
            self.assertEqual(code, 2)
            self.assertIn("请安装 Node.js", error)
            bridge.assert_not_called()

    def test_ingest_requires_explicit_approval(self):
        with patch.object(wiki, "EphemeralModelBridge") as bridge, patch.object(wiki, "load_config") as config:
            code, output, errors = self.invoke("ingest", "--text", "材料")
            self.assertEqual(code, 3)
            self.assertEqual(errors, "")
            payload = json.loads(output)
            self.assertEqual(payload, {
                "ok": False, "command": "ingest", "code": "NOT_APPROVED", "message": payload["message"],
            })
            self.assertIn("--yes", payload["message"])
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke("ingest", "--text", "材料", "--y")
            self.assertEqual(error.exception.code, 2)
            bridge.assert_not_called()
            config.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_non_llm_commands_use_exact_flags_and_env_whitelist(self):
        wiki.save_config(self.root, engine_path="/missing/engine.cjs")
        cases = (
            (["init"], []), (["status"], []), (["parsers"], []),
            (["read", "example"], ["--slug", "example"]),
            (["graph", "example", "--hops", "2", "--predicate", "cites"],
             ["--start", "example", "--hops", "2", "--predicate", "cites"]),
            (["retrieve", "问题", "--no-embed", "--k", "3"], ["--question", "问题", "--k", "3", "--no-embed"]),
            (["lint"], []),
        )
        run = subprocess.run
        with patch.dict(os.environ, {"COLLAB_WIKI_BIN": str(self.engine)}), \
                patch.object(wiki, "EphemeralModelBridge") as bridge, \
                patch.object(wiki.subprocess, "run", side_effect=lambda *a, **kw: run(*a, **kw, capture_output=True)) as child:
            for argv, flags in cases:
                with self.subTest(argv=argv):
                    self.assertEqual(self.invoke(*argv)[0], 4 if argv[0] == "lint" else 0)
                    passed = child.call_args.kwargs["env"]
                    self.assertEqual(passed, {
                        "PATH": os.environ["PATH"], "LLM_WIKI_HF_ENDPOINT": "https://example.invalid",
                        "LLM_WIKI_ROOT": str(self.root / "wiki"),
                    })
                    self.assertEqual(child.call_args.args[0][2:], [argv[0], *flags])
            bridge.assert_not_called()
        self.assertEqual(wiki.load_config(self.root)["engine_path"], "/missing/engine.cjs")

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_entry_point_passes_child_stdout_and_exit_code(self):
        wiki.save_config(self.root, engine_path=str(self.engine))
        env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])}
        child = subprocess.run(
            [sys.executable, "-c", "from collab.cli import main; raise SystemExit(main())", "wiki", "lint"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(child.returncode, 4, child.stderr)
        self.assertEqual(child.stderr, "")
        self.assertEqual(child.stdout, ' { "ok": false, "command": "lint" }\n')

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_llm_child_uses_loopback_then_releases_port(self):
        wiki.save_config(self.root, engine_path=str(self.engine), model_alias="default-model")
        run = subprocess.run
        results = []

        def capture(*args, **kwargs):
            result = run(*args, **kwargs, capture_output=True, text=True)
            self.assertEqual(result.stderr, "")
            payload = json.loads(result.stdout)
            if sys.platform == "darwin":
                # macOS can add its locale metadata when starting Node.
                payload["env"].pop("__CF_USER_TEXT_ENCODING", None)
            self.assertEqual(payload["env"], kwargs["env"])
            results.append(payload)
            return result

        with patch.object(wiki.subprocess, "run", side_effect=capture), \
                patch.object(wiki.helper_models, "resolve", return_value=(MODEL, TEST_KEY)) as resolve, \
                patch.object(api_channel, "Upstream") as upstream:
            upstream.return_value.open.side_effect = mock_response
            self.assertEqual(self.invoke("query", "问题", "--model", "override", "--no-embed")[0], 0)
            self.assertEqual(self.invoke("ingest", "--path", "source.txt", "--title", "标题",
                                         "--media-type", "text/plain", "--yes")[0], 0)
        self.assertEqual([call.args for call in resolve.call_args_list],
                         [(self.root, "override"), (self.root, "default-model")])
        self.assertEqual(results[0]["args"], ["--question", "问题", "--no-embed"])
        self.assertEqual(results[1]["args"],
                         ["--path", "source.txt", "--title", "标题", "--media-type", "text/plain", "--yes"])
        self.assertNotEqual(results[0]["env"]["WIKI_OPENAI_API_KEY"], results[1]["env"]["WIKI_OPENAI_API_KEY"])
        for result, alias in zip(results, ("override", "default-model")):
            env = result["env"]
            self.assertEqual(set(env), {
                "PATH", "LLM_WIKI_HF_ENDPOINT", "LLM_WIKI_ROOT",
                "WIKI_OPENAI_BASE_URL", "WIKI_OPENAI_MODEL", "WIKI_OPENAI_API_KEY",
            })
            self.assertEqual(env["WIKI_OPENAI_MODEL"], alias)
            self.assertNotIn(TEST_KEY, json.dumps(result))
            self.assertEqual(result["response"], {"status": 200, "body": {"message": "key=***"}})
            assert_port_closed(self, env["WIKI_OPENAI_BASE_URL"])

    def test_child_timeout_closes_bridge(self):
        wiki.save_config(self.root, engine_path=str(self.engine), model_alias="test-model")
        with patch.object(wiki.shutil, "which", return_value="/test/node"), \
                patch.object(wiki.helper_models, "resolve", return_value=(MODEL, TEST_KEY)), \
                patch.object(api_channel, "Upstream"), \
                patch.object(wiki.subprocess, "run", side_effect=subprocess.TimeoutExpired(TEST_KEY, 1)) as child:
            code, _, errors = self.invoke("ingest", "--text", "材料", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("超时", errors)
        self.assertNotIn(TEST_KEY, errors)
        kwargs = child.call_args.kwargs
        self.assertGreater(kwargs["timeout"], 0)
        assert_port_closed(self, kwargs["env"]["WIKI_OPENAI_BASE_URL"])


def mock_response(_path, body, *, timeout):
    response = io.BytesIO(json.dumps({"message": "key=" + TEST_KEY}).encode())
    response.status = 200
    return response, body


def assert_port_closed(test_case, url):
    parsed = urlsplit(url)
    with test_case.assertRaises(ConnectionRefusedError):
        socket.create_connection((parsed.hostname, parsed.port), timeout=2).close()


class BridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        resolve = patch.object(wiki.helper_models, "resolve", return_value=(MODEL, TEST_KEY))
        self.resolve = resolve.start()
        self.addCleanup(resolve.stop)
        upstream = patch.object(api_channel, "Upstream")
        self.upstream = upstream.start()
        self.addCleanup(upstream.stop)
        self.upstream.return_value.open.side_effect = mock_response

    def request(self, bridge, *, path=wiki.CHAT_PATH, method="POST", token=None, headers=None, body=b"{}"):
        parsed = urlsplit(bridge.base_url)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
        self.addCleanup(conn.close)
        conn.request(method, path, body=body, headers={
            "Authorization": "Bearer " + (bridge.token if token is None else token), **(headers or {}),
        })
        with conn.getresponse() as result:
            return result.status, result.read()

    def test_auth_route_fixed_non_streaming_model_and_quota(self):
        with wiki.EphemeralModelBridge(self.root, "test-model", max_requests=1) as bridge:
            self.assertEqual(self.request(bridge, token="wrong")[0], 401)
            self.assertEqual(self.request(bridge, token="é")[0], 401)
            self.assertEqual(self.request(bridge, path="/v1/models", method="GET")[0], 404)
            for path in ("/models", "/chat/completions", wiki.CHAT_PATH + "?extra", "/" + wiki.CHAT_PATH):
                self.assertEqual(self.request(bridge, path=path)[0], 404)
            status, body = self.request(bridge, body=b'{"model":"wrong", "stream":true, "messages":[]}')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["message"], "key=***")
            self.assertEqual(self.request(bridge)[0], 429)
        self.resolve.assert_called_once_with(self.root, "test-model")
        self.upstream.assert_called_once_with(TEST_KEY, base=MODEL["base_url"], model_id=MODEL["model_id"])
        call = self.upstream.return_value.open.call_args
        self.assertEqual(call.args, ("/chat/completions", {"model": MODEL["model_id"], "stream": False, "messages": []}))
        self.assertGreater(call.kwargs["timeout"], 0)
        assert_port_closed(self, bridge.base_url)
        with self.assertRaisesRegex(RuntimeError, "只能启动一次"):
            with bridge:
                pass

    def test_body_limit_and_upstream_error_redaction_on_exception_cleanup(self):
        error_body = io.BytesIO(TEST_KEY.encode())
        error = urllib.error.HTTPError("https://example.invalid", 418, TEST_KEY, None, error_body)
        self.upstream.return_value.open.side_effect = error
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            with wiki.EphemeralModelBridge(self.root, "test-model") as bridge:
                status, _ = self.request(bridge, headers={"Content-Length": str(api_channel.MAX_BODY_BYTES + 1)})
                self.assertEqual(status, 413)
                self.upstream.return_value.open.assert_not_called()
                status, payload = self.request(bridge)
                self.assertEqual(status, 418)
                self.assertEqual(json.loads(payload)["error"]["message"], "上游请求失败")
                self.assertNotIn(TEST_KEY.encode(), payload)
                self.assertTrue(error_body.closed)
                raise RuntimeError("simulated")
        assert_port_closed(self, bridge.base_url)

    def test_expired_bridge_does_not_forward(self):
        with wiki.EphemeralModelBridge(self.root, "test-model") as bridge:
            with patch.object(bridge, "remaining", return_value=0):
                self.assertEqual(self.request(bridge)[0], 504)
        self.upstream.return_value.open.assert_not_called()
