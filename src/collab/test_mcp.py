"""纯标准库本地 stdio MCP 服务（collab mcp）单元测试与子进程往返测试。"""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from collab import adapters, helper_models, mcp_server, projects, registry, runners, schema


def _encode_content_length(payload: dict[str, Any]) -> bytes:
    return _frame_content_length(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _frame_content_length(raw: bytes) -> bytes:
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw


def _decode_content_length_stream(data: bytes) -> list[dict[str, Any]]:
    buf = io.BytesIO(data)
    items: list[dict[str, Any]] = []
    while True:
        msg, mode = mcp_server.read_message(buf)
        if msg is mcp_server._EOF:
            break
        assert mode == "content-length"
        items.append(msg)
    return items


def _tool_request(req_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


_PING = {"jsonrpc": "2.0", "id": 99, "method": "ping"}
_PING_FRAME = json.dumps(_PING).encode() + b"\n"
_PONG = {"jsonrpc": "2.0", "id": 99, "result": {}}


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[2]
        self._tmp = tempfile.TemporaryDirectory(dir=self._repo)
        self.root = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "COLLAB_ROOT",
                "COLLAB_PRIVATE_DIR",
                "COLLAB_API_DEBUG_LOOPBACK",
                "COLLAB_CODEX_PROBE",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE",
                "COLLAB_CODEX_SESSIONS_DIR",
            )
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")
        codex_probe_mod = __import__("collab.codex_probe", fromlist=["reset_runtime_state"])
        codex_probe_mod.reset_runtime_state()

    def tearDown(self) -> None:
        for k, val in self._old_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        self._tmp.cleanup()

    def _serve(self, frames: bytes, srv: mcp_server.CollabMCPServer | None = None) -> bytes:
        server = srv if srv is not None else mcp_server.CollabMCPServer(self.root, default_agent="agy")
        out = io.BytesIO()
        self.assertEqual(server.serve_stdio(io.BytesIO(frames), out), 0)
        return out.getvalue()

    def test_initialize_instructions_ping_notifications_and_errors(self) -> None:
        srv_with_agent = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        init_res = srv_with_agent.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        self.assertIsNotNone(init_res)
        assert init_res is not None
        self.assertEqual(init_res["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "collab")
        self.assertIn("agy", init_res["result"]["instructions"])
        self.assertIn(str(self.root.resolve()), init_res["result"]["instructions"])

        srv_plain = mcp_server.CollabMCPServer(self.root)
        init_fallback = srv_plain.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}
        )
        assert init_fallback is not None
        self.assertEqual(init_fallback["result"]["protocolVersion"], mcp_server.DEFAULT_PROTOCOL_VERSION)
        self.assertIn("collab_guide", init_fallback["result"]["instructions"])

        # 通知绝不回包
        self.assertIsNone(srv_with_agent.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        ping_res = srv_with_agent.handle_request({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        self.assertEqual(ping_res, {"jsonrpc": "2.0", "id": 3, "result": {}})

        bad_method = srv_with_agent.handle_request({"jsonrpc": "2.0", "id": 4, "method": "no/suchMethod"})
        self.assertEqual(bad_method["error"]["code"], -32601)

        bad_rpc = srv_with_agent.handle_request({"id": 5, "method": "ping"})
        self.assertEqual(bad_rpc["error"]["code"], -32600)

        with self.assertRaises(ValueError):
            mcp_server.CollabMCPServer(self.root, default_agent="Invalid Agent!")

        # 超大帧与非法 JSON 处理
        bad_json_in = io.BytesIO(b"{not-valid-json\n")
        bad_json_out = io.BytesIO()
        srv_with_agent.serve_stdio(bad_json_in, bad_json_out)
        err_obj = json.loads(bad_json_out.getvalue().decode("utf-8").strip())
        self.assertEqual(err_obj["error"]["code"], -32700)

        oversize = io.BytesIO(b"Content-Length: 999999999\r\n\r\n{}")
        oversize_out = io.BytesIO()
        srv_with_agent.serve_stdio(oversize, oversize_out)
        oversize_items = _decode_content_length_stream(oversize_out.getvalue())
        self.assertEqual(len(oversize_items), 1)
        self.assertEqual(oversize_items[0]["error"]["code"], -32600)

    def test_ndjson_and_content_length_stdio_framing(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")

        # 1) NDJSON framing + notification silence
        nd_req = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            + "\n"
        ).encode("utf-8")
        nd_out = io.BytesIO()
        self.assertEqual(srv.serve_stdio(io.BytesIO(nd_req), nd_out), 0)
        lines = [json.loads(line) for line in nd_out.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[1]["id"], 2)
        self.assertEqual(len(lines[1]["result"]["tools"]), 10)

        # 2) Content-Length framing
        cl_req = (
            _encode_content_length({"jsonrpc": "2.0", "id": 10, "method": "ping"})
            + _encode_content_length({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + _encode_content_length({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "collab_guide", "arguments": {}}})
        )
        cl_out = io.BytesIO()
        self.assertEqual(srv.serve_stdio(io.BytesIO(cl_req), cl_out), 0)
        decoded = _decode_content_length_stream(cl_out.getvalue())
        self.assertEqual([item["id"] for item in decoded], [10, 11])
        self.assertFalse(decoded[1]["result"]["isError"])
        self.assertEqual(decoded[1]["result"]["structuredContent"]["default_agent"], "agy")

    def test_invalid_frames_and_ids_leave_following_ping_readable(self) -> None:
        cases = (
            (b"null", -32600),
            (b'"a:b"', -32600),
            (b"[" * 1500 + b"0" + b"]" * 1500, -32600),
            (b"[" * 65 + b"0" + b"]" * 65, -32600),
            (b'"\xff"', -32700),
            (b"NaN", -32700),
            (b"Infinity", -32700),
            (b"-Infinity", -32700),
            (b"1e400", -32700),
        )
        for raw_id in (b"true", b"false", b"1.0", b"[]", b"{}", br'"\ud800"', br'"\udfff"', b"NaN"):
            cases += ((b'{"jsonrpc":"2.0","method":"ping","id":' + raw_id + b"}",
                       -32700 if raw_id == b"NaN" else -32600),)
        for raw, error_code in cases:
            with self.subTest(raw=raw[:80]):
                lines = self._serve(raw + b"\n" + _PING_FRAME).splitlines()
                err, pong = map(json.loads, lines)
                self.assertIsNone(err["id"])
                self.assertEqual(err["error"]["code"], error_code)
                self.assertEqual(pong, _PONG)

        for value in (None, -17, "中文🙂"):
            with self.subTest(valid_id=value):
                req = dict(_PING, id=value)
                self.assertEqual(json.loads(self._serve(json.dumps(req).encode())), dict(_PONG, id=value))

    def test_content_length_errors_and_header_limits(self) -> None:
        valid = b"Content-Type: application/json\r\n" + _encode_content_length(_PING)
        for raw, code in ((b"null", -32600), (b"{", -32700), (b"[" * 65 + b"]" * 65, -32600)):
            with self.subTest(body=raw):
                err, pong = _decode_content_length_stream(self._serve(_frame_content_length(raw) + valid))
                self.assertEqual(err["error"]["code"], code)
                self.assertEqual(pong, _PONG)

        malformed = (
            (b"Content-Length: 2\r\ncontent-length : 2\r\n\r\n{}", "重复"),
            (b"Content-Length: 2\r\nmissing colon\r\n\r\n{}", "无效"),
            (b"Content-Length: 2\n" + b"X: v\n" * mcp_server.MAX_HEADER_LINES + b"\n{}", "行数"),
            (b"Content-Length: 2\nX: " + b"a" * mcp_server.MAX_HEADER_BYTES + b"\n\n{}", "字节"),
            (b"X: " + b"a" * mcp_server.MAX_HEADER_BYTES + b"\nContent-Length: 2\n\n{}", "字节"),
            (b"Content-Length: " + b"9" * 5000 + b"\n\n{}", "范围"),
        )
        for frame, message in malformed:
            with self.subTest(message=message, frame=frame[:50]):
                err, = _decode_content_length_stream(self._serve(frame))
                self.assertEqual(err["error"]["code"], -32600)
                self.assertIn(message, err["error"]["message"])

    @unittest.skipUnless(hasattr(sys, "set_int_max_str_digits"), "解释器没有 JSON 整数位数限制")
    def test_json_integer_digit_limit_leaves_following_ping_readable(self) -> None:
        prior = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, prior)
        sys.set_int_max_str_digits(4300)
        raw = b'{"jsonrpc":"2.0","method":"ping","id":' + b"9" * 5000 + b"}"
        err, pong = map(json.loads, self._serve(raw + b"\n" + _PING_FRAME).splitlines())
        self.assertEqual(err["error"]["code"], -32700)
        self.assertEqual(pong, _PONG)

    def test_oversized_ndjson_is_discarded_once_through_newline_or_eof(self) -> None:
        limit = mcp_server.MAX_RPC_BYTES
        raw = b'"' + b"x" * (limit + 16_384) + b'"'
        for ending in (b"\n" + _PING_FRAME, b""):
            with self.subTest(following_ping=bool(ending)):
                rows = [json.loads(line) for line in self._serve(raw + ending).splitlines()]
                self.assertEqual(rows[0]["error"]["code"], -32600)
                self.assertEqual(rows[1:], [_PONG] if ending else [])
        exact = json.dumps(_PING).encode().ljust(limit, b" ")
        self.assertEqual(json.loads(self._serve(exact + b"\r\n")), _PONG)

    def test_response_budget_surrogates_and_non_finite_serialization(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root)
        name = "collab_list_messages"
        request = _tool_request(1, name, {})
        for mode in ("ndjson", "content-length"):
            with self.subTest(mode=mode):
                encode = _encode_content_length if mode == "content-length" else lambda obj: json.dumps(obj).encode() + b"\n"
                long_text = "界" * (mcp_server.MAX_RESPONSE_BYTES // 2)
                srv._handlers[name] = Mock(return_value=mcp_server._tool_ok(long_text, {"field": long_text}))
                wire = self._serve(encode(request) + encode(_PING), srv)
                buf = io.BytesIO(wire)
                result, response_mode = mcp_server.read_message(buf)
                self.assertEqual(response_mode, mode)
                self.assertLessEqual(buf.tell(), mcp_server.MAX_RESPONSE_BYTES)
                self.assertFalse(result["result"]["isError"])
                self.assertIn("[truncated]", result["result"]["content"][0]["text"])
                self.assertEqual(result["result"]["structuredContent"], {"truncated": True})
                self.assertEqual(mcp_server.read_message(buf), (_PONG, mode))

        srv._handlers[name] = Mock(return_value=mcp_server._tool_ok("surrogate\ud800", {"bad": "\udfff"}))
        wire = self._serve(json.dumps(request).encode() + b"\n" + _PING_FRAME, srv)
        result, pong = map(json.loads, wire.decode("utf-8").splitlines())
        self.assertEqual(result["result"]["structuredContent"]["bad"], "\udfff")
        self.assertEqual(pong, _PONG)

        srv._handlers[name] = Mock(return_value=mcp_server._tool_ok("non-finite", {"bad": float("nan")}))
        err, pong = map(json.loads, self._serve(json.dumps(request).encode() + b"\n" + _PING_FRAME, srv).splitlines())
        self.assertEqual(err["error"]["code"], -32603)
        self.assertEqual(pong, _PONG)

    def test_subprocess_bin_collab_mcp_roundtrip(self) -> None:
        # Emulate an explicit workspace outside HOME and a different configured root.
        fake_home = self.root / "fake-home"
        fake_home.mkdir()
        payload = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "collab_guide", "arguments": {}},
                }
            )
            + "\n"
            + json.dumps(_tool_request(4, "collab_post_call", {
                "to": "codex", "cli": "codex", "subject": "explicit root", "prompt": "test prompt",
                "force": True, "cwd": str(self.root),
            }))
            + "\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self._repo / "src")
        env["HOME"] = str(fake_home)
        env["COLLAB_ROOT"] = str(fake_home / "other-workspace")
        proc = subprocess.run(
            [sys.executable, "-m", "collab", "mcp", "--root", str(self.root), "--agent", "agy"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            cwd=str(self._repo),
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        rows = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in rows], [1, 2, 3, 4])
        tool_names = [t["name"] for t in rows[1]["result"]["tools"]]
        self.assertIn("collab_post_call", tool_names)
        self.assertIn("collab_api_chat", tool_names)
        self.assertEqual(rows[2]["result"]["structuredContent"]["workspace_root"], str(self.root.resolve()))
        posted = rows[3]["result"]
        self.assertFalse(posted["isError"], msg=posted)
        self.assertTrue(Path(posted["structuredContent"]["call"]["input_path"]).is_relative_to(self.root.resolve()))

    def test_guide_lists_api_models_without_leaking_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as priv_tmp:
            priv_resolved = Path(priv_tmp).resolve()
            os.chmod(priv_resolved, 0o700)
            os.environ["COLLAB_PRIVATE_DIR"] = str(priv_resolved)
            secret_val = "example-test-credential-value-998877"
            helper_models.add(
                self.root,
                "reasoner-model",
                "deep-reasoner-v2",
                "https://api.example.test/v1",
                None,
                secret_val,
            )
            srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
            res = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "collab_guide", "arguments": {}},
                }
            )
            serialized = json.dumps(res, ensure_ascii=False)
            self.assertNotIn(secret_val, serialized)
            self.assertIn("reasoner-model", serialized)
            self.assertIn("deep-reasoner-v2", serialized)
            self.assertEqual(res["result"]["structuredContent"]["api_models"][0]["key_ref"], "private:reasoner-model")

    def test_end_to_end_mail_call_run_show_review_reply_context(self) -> None:
        # 注册测试 agent 与只读本地 Python runner
        worker_script = self.root / "echo_worker.py"
        worker_script.write_text(
            "import sys\n"
            "print('echo-ok:' + sys.argv[1].strip())\n",
            encoding="utf-8",
        )
        registry.register(
            self.root,
            registry.record("demo-bot", "Db", "Demo Bot", "Agent_Description/collab.md", "none", wake_mode="poll"),
        )
        projects.ensure_default(self.root)
        projects.add_collaborators(self.root, "default", ["demo-bot"])
        adapters.register_runner(
            self.root,
            "echo-cli",
            [sys.executable, str(worker_script), "{prompt}"],
            readonly=True,
            description="MCP test echo runner",
        )

        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")

        # 1. post_call (default sender=agy)
        call_res = srv.call_tool(
            "collab_post_call",
            {
                "to": "demo-bot",
                "cli": "echo-cli",
                "subject": "MCP 端到端测试",
                "prompt": "请输出验收回执",
            },
        )
        self.assertFalse(call_res["isError"], msg=call_res)
        call_id = call_res["structuredContent"]["id"]

        # 2. list_messages
        list_res = srv.call_tool("collab_list_messages", {"to": "demo-bot", "status": "pending"})
        self.assertFalse(list_res["isError"], msg=list_res)
        self.assertEqual(list_res["structuredContent"]["total"], 1)

        # 3. run
        run_res = srv.call_tool("collab_run", {"id": call_id})
        self.assertFalse(run_res["isError"], msg=run_res)
        self.assertEqual(run_res["structuredContent"]["status"], "done")
        preview_text = run_res["structuredContent"]["output_preview"]["text"]
        self.assertIn("echo-ok:", preview_text)
        self.assertIn("请输出验收回执", preview_text)

        # 4. show_message(include_output=True)
        show_res = srv.call_tool("collab_show_message", {"id": call_id, "include_output": True})
        self.assertFalse(show_res["isError"])
        self.assertTrue(show_res["structuredContent"]["output_preview"]["available"])

        # 5. post_review + post_reply + context(load=[...])
        rev_res = srv.call_tool(
            "collab_post_review",
            {
                "to": "demo-bot",
                "target_id": call_id,
                "verdict": "accept",
                "subject": "验收通过",
                "comment": "输出符合预期",
            },
        )
        self.assertFalse(rev_res["isError"], msg=rev_res)
        rev_id = rev_res["structuredContent"]["id"]

        rep_res = srv.call_tool(
            "collab_post_reply",
            {
                "sender": "demo-bot",
                "to": "agy",
                "target_id": rev_id,
                "stance": "accept",
                "subject": "收到评价",
                "comment": "已归档",
            },
        )
        self.assertFalse(rep_res["isError"], msg=rep_res)

        ctx_res = srv.call_tool("collab_context", {"project": "default", "load": [call_id]})
        self.assertFalse(ctx_res["isError"], msg=ctx_res)
        loaded = ctx_res["structuredContent"]["loaded"]
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["id"], call_id)

    def test_cancel_and_error_recovery_in_same_session(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        call_res = srv.call_tool(
            "collab_post_call",
            {
                "to": "codex",
                "cli": "codex",
                "subject": "待中止任务",
                "prompt": "do not run",
            },
        )
        self.assertFalse(call_res["isError"])
        call_id = call_res["structuredContent"]["id"]

        cancel_res = srv.call_tool("collab_cancel", {"id": call_id, "reason": "user cancelled"})
        self.assertFalse(cancel_res["isError"])
        self.assertEqual(cancel_res["structuredContent"]["status"], "cancelled")

        # 未知工具与非法参数返回 isError=True，不破坏后续调用
        bad_tool = srv.call_tool("non_existent_tool", {})
        self.assertTrue(bad_tool["isError"])
        bad_args = srv.call_tool("collab_post_call", {"to": "codex", "cli": "bash", "subject": "x", "prompt": "y"})
        self.assertTrue(bad_args["isError"])

        ping = srv.handle_request({"jsonrpc": "2.0", "id": 99, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_unknown_and_out_of_range_arguments_do_not_execute_tools(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root)
        cases = (
            ("collab_run", {"id": "synthetic-call", "no_fedback": True}, "no_fedback"),
            ("collab_run", {"id": "synthetic-call", "max_output_chars": 199}, "max_output_chars"),
            ("collab_show_message", {"id": "synthetic-call", "max_output_chars": 32001}, "max_output_chars"),
            ("collab_context", {"limit": 0}, "limit"),
            ("collab_context", {"limit": True}, "limit"),
            ("collab_list_messages", {"limit": 101}, "limit"),
            ("collab_list_messages", {"limit": None}, "limit"),
            ("collab_post_call", {"to": "codex", "cli": "codex", "subject": "synthetic", "timeout_sec": 29}, "timeout_sec"),
            ("collab_api_chat", {"model": "synthetic-model", "prompt": "synthetic", "timeout_sec": 601}, "timeout_sec"),
        )
        for name, args, field in cases:
            with self.subTest(name=name, args=args):
                srv._handlers[name] = Mock()
                req = _tool_request(1, name, args)
                res, pong = map(json.loads, self._serve(json.dumps(req).encode() + b"\n" + _PING_FRAME, srv).splitlines())
                self.assertTrue(res["result"]["isError"])
                self.assertIn(field, res["result"]["content"][0]["text"])
                srv._handlers[name].assert_not_called()
                self.assertEqual(pong, _PONG)

    def test_tool_frame_and_redaction_failures_are_contained(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root)
        name = "collab_guide"
        request = json.dumps(_tool_request(1, name, {})).encode() + b"\n"
        secret = "synthetic-key-in-error"
        srv._handlers[name] = Mock(side_effect=KeyError(f'{{"api_key": "{secret}"}}'))
        res, pong = map(json.loads, self._serve(request + _PING_FRAME, srv).splitlines())
        self.assertTrue(res["result"]["isError"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertIn('"api_key": "***"', res["result"]["content"][0]["text"])
        self.assertEqual(pong, _PONG)

        srv._handlers[name] = Mock(return_value=mcp_server._tool_ok("synthetic result"))
        with patch.object(mcp_server, "_redact_obj", side_effect=RuntimeError(secret)):
            res, pong = map(json.loads, self._serve(request + _PING_FRAME, srv).splitlines())
        self.assertTrue(res["result"]["isError"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertEqual(pong, _PONG)

        with patch.object(srv, "handle_request", side_effect=[AttributeError(secret), _PONG]):
            err, pong = map(json.loads, self._serve(request + _PING_FRAME, srv).splitlines())
        self.assertEqual(err["id"], 1)
        self.assertEqual(err["error"]["code"], -32603)
        self.assertNotIn(secret, json.dumps(err))
        self.assertEqual(pong, _PONG)

    def test_same_stdio_session_runs_pings_cancels_and_drains_on_eof(self) -> None:
        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        posted = srv.call_tool("collab_post_call", {
            "to": "codex", "cli": "codex", "subject": "synthetic long task", "prompt": "wait", "force": True,
        })
        self.assertFalse(posted["isError"], msg=posted)
        call_id = posted["structuredContent"]["id"]
        run = _encode_content_length(_tool_request(1, "collab_run", {"id": call_id, "force": True, "no_feedback": True}))
        cancel = json.dumps(_tool_request(2, "collab_cancel", {"id": call_id, "reason": "test"})).encode() + b"\n"
        running = threading.Event()
        eof = threading.Event()
        observed_states = []

        class Input(io.BytesIO):
            def readline(self, *args: Any) -> bytes:
                if self.tell() == len(run) and not running.wait(5):
                    raise TimeoutError("collab_run did not enter execution")
                line = super().readline(*args)
                if not line:
                    eof.set()
                return line

        def execute(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
            observed_states.append(schema.find_message(self.root, call_id)[1]["status"])
            running.set()
            if not eof.wait(5):
                raise TimeoutError("stdio did not reach EOF during collab_run")
            observed_states.append(schema.find_message(self.root, call_id)[1]["status"])
            return 0, "", ""

        out = io.BytesIO()
        with patch.object(runners, "execute_call", side_effect=execute):
            self.assertEqual(srv.serve_stdio(Input(run + _PING_FRAME + cancel), out), 0)
        out.seek(0)
        self.assertEqual(mcp_server.read_message(out), (_PONG, "ndjson"))
        cancelled, cancel_mode = mcp_server.read_message(out)
        finished, run_mode = mcp_server.read_message(out)
        self.assertEqual((cancelled["id"], cancel_mode), (2, "ndjson"))
        self.assertFalse(cancelled["result"]["isError"])
        self.assertEqual(cancelled["result"]["structuredContent"]["status"], "cancelling")
        self.assertEqual((finished["id"], run_mode), (1, "content-length"))
        self.assertFalse(finished["result"]["isError"])
        self.assertEqual(finished["result"]["structuredContent"]["status"], "cancelled")
        self.assertEqual(observed_states, ["running", "cancelling"])
        self.assertIs(mcp_server.read_message(out)[0], mcp_server._EOF)

    def test_output_preview_blocks_symlink_outside_root_and_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as outside_tmp:
            outside_file = Path(outside_tmp) / "secret.txt"
            outside_file.write_text("outside content", encoding="utf-8")

            link_path = self.root / "work" / "link.txt"
            link_path.parent.mkdir(parents=True, exist_ok=True)
            link_path.symlink_to(outside_file)

            sym_preview = mcp_server._read_safe_output(self.root, str(link_path))
            self.assertFalse(sym_preview["available"])
            self.assertEqual(sym_preview["reason"], "symlink_blocked")

            out_preview = mcp_server._read_safe_output(self.root, str(outside_file))
            self.assertFalse(out_preview["available"])
            self.assertEqual(out_preview["reason"], "outside_workspace")

            safe_file = self.root / "work" / "safe.txt"
            safe_file.write_text("line1\nBearer testtoken123456\nline3\n", encoding="utf-8")
            ok_preview = mcp_server._read_safe_output(self.root, str(safe_file))
            self.assertTrue(ok_preview["available"])
            self.assertIn("\n", ok_preview["text"])
            self.assertNotIn("testtoken123456", ok_preview["text"])
            self.assertIn("Bearer ***", ok_preview["text"])

            lookup = self.root / "alias"
            lookup.symlink_to(safe_file.parent, target_is_directory=True)
            blocked = mcp_server._read_safe_output(self.root, lookup.name + "/safe.txt")
            self.assertFalse(blocked["available"])
            self.assertEqual(blocked["reason"], "symlink_blocked")

    def test_preview_uses_open_parent_fd_when_directory_is_swapped(self) -> None:
        parent = self.root / "work"
        parent.mkdir()
        output = parent / "result.txt"
        output.write_text("original synthetic result", encoding="utf-8")
        moved = self.root / "original"
        with tempfile.TemporaryDirectory() as outside:
            outside_path = Path(outside)
            (outside_path / output.name).write_text("outside synthetic result", encoding="utf-8")
            real_open = os.open

            def swap_after_open(path: Any, flags: int, **kwargs: Any) -> int:
                fd = real_open(path, flags, **kwargs)
                if path == parent.name:
                    parent.rename(moved)
                    parent.symlink_to(outside_path, target_is_directory=True)
                return fd

            with patch.object(mcp_server.os, "open", side_effect=swap_after_open):
                result = mcp_server._read_safe_output(self.root, str(output))
        self.assertTrue(result["available"], msg=result)
        self.assertEqual(result["text"], "original synthetic result")

    def test_preview_validates_full_sample_and_discards_only_incomplete_utf8_tail(self) -> None:
        output = self.root / "sample.txt"
        limit = 300
        cap = limit * 4 + 64
        for raw in (b"x" * cap + b"\x00", b"x" * 900 + b"\xfftail", b"x" * cap + b"\xff", b"short\xf0\x9f"):
            with self.subTest(tail=raw[-15:]):
                output.write_bytes(raw)
                result = mcp_server._read_safe_output(self.root, str(output), limit=limit)
                self.assertFalse(result["available"])
                self.assertEqual(result["reason"], "binary_file")

        for prefix_size in (1, 2, 3):
            with self.subTest(prefix_size=prefix_size):
                output.write_bytes(b"x" * (cap - prefix_size) + "🙂".encode() + b"tail")
                result = mcp_server._read_safe_output(self.root, str(output), limit=limit)
                self.assertTrue(result["available"], msg=result)
                self.assertTrue(result["truncated"])
                self.assertEqual(result["text"], "x" * limit + "\n...[truncated]")

        output.write_text("valid 🙂", encoding="utf-8")
        result = mcp_server._read_safe_output(self.root, str(output), limit=limit)
        self.assertEqual(result["text"], "valid 🙂")
        self.assertFalse(result["truncated"])

    def test_json_credentials_redacted_in_run_show_list_context_and_runner_summary(self) -> None:
        samples = {
            "api_key": "synthetic key with a space",
            "token": 'synthetic-token-with-"quotes"',
            "secret": "synthetic-attachment-secret",
            "password": "synthetic historical stderr password",
            "authorization": "Basic synthetic authorization value",
        }
        all_json = json.dumps(samples)
        for redacted in (mcp_server.redact_multiline(all_json)[0], runners._redact_summary(all_json)):
            self.assertEqual(json.loads(redacted), dict.fromkeys(samples, "***"))
        self.assertEqual(mcp_server._redact_obj({"outer": [samples]}), {"outer": [dict.fromkeys(samples, "***")]})

        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        posted = srv.call_tool("collab_post_call", {
            "to": "codex", "cli": "codex", "subject": "synthetic", "force": True,
            "prompt": json.dumps({"secret": samples["secret"]}),
            "body": json.dumps({"api_key": samples["api_key"]}),
        })
        self.assertFalse(posted["isError"], msg=posted)
        call_id = posted["structuredContent"]["id"]
        stderr = json.dumps({"password": "LEAK_REGION_" * 105, "authorization": samples["authorization"]})
        with patch.object(runners, "execute_call", return_value=(1, json.dumps({"token": samples["token"]}), stderr)):
            ran = srv.call_tool("collab_run", {"id": call_id, "force": True, "no_feedback": True})
        self.assertFalse(ran["isError"], msg=ran)
        self.assertIn('"token": "***"', ran["structuredContent"]["output_preview"]["text"])
        self.assertIn('"authorization": "***"', ran["structuredContent"]["stderr_tail"])
        path, historical = schema.find_message(self.root, call_id)
        self.assertNotIn("LEAK_REGION_", historical["stderr_tail"])
        historical["stderr_tail"] = json.dumps({"password": samples["password"]})
        schema.write_message(path, historical)
        self.assertIn(samples["password"], schema.load_message(path)["stderr_tail"])

        shown = srv.call_tool("collab_show_message", {"id": call_id, "include_output": True})
        listed = srv.call_tool("collab_list_messages", {"to": "codex"})
        context = srv.call_tool("collab_context", {"load": [call_id]})
        for res in (ran, shown, listed, context):
            self.assertFalse(res["isError"], msg=res)
            for secret in samples.values():
                for text in (res["content"][0]["text"], json.dumps(res["structuredContent"])):
                    self.assertNotIn(secret, text)
                    self.assertNotIn(json.dumps(secret)[1:-1], text)
        self.assertEqual(shown["structuredContent"]["message"]["stderr_tail"], '{"password": "***"}')
        self.assertEqual(listed["structuredContent"]["messages"][0]["stderr_tail"], '{"password": "***"}')
        loaded, = context["structuredContent"]["loaded"]
        self.assertEqual(loaded["body"], '{"api_key": "***"}')
        self.assertEqual([item["text"].strip() for item in loaded["work"]], ['{"secret": "***"}', '{"token": "***"}'])

    def test_api_chat_rejects_malformed_and_oversized_upstream_responses(self) -> None:
        secret = "synthetic-upstream-credential"
        base_url = "https://api.example.test/v1"
        limit = runners.MAX_API_RESPONSE_BYTES
        request = _tool_request(1, "collab_api_chat", {"model": "test-api", "prompt": "ping"})
        frames = json.dumps(request).encode() + b"\n" + _PING_FRAME
        malformed = (
            (b"[]", "choices"),
            (b'{"choices": {}}', "choices"),
            (b'{"choices": []}', "choices"),
            (b'{"choices": [null]}', "choices"),
            (b'{"choices": [{}]}', "choices"),
            (b'{"choices": [{"message": "unexpected"}]}', "choices"),
            (b'{"choices": [{"message": {"content": NaN}}]}', "JSON"),
            (b"[" * 1500 + b"]" * 1500, "JSON"),
            (b'{"bad": "\xff"}', "JSON"),
            (b'{"bad": ' + secret.encode(), "JSON"),
            (b" " * (limit + 10), "字节"),
        )
        row = {"model_id": "synthetic-model", "base_url": base_url}
        with patch.object(helper_models, "resolve", return_value=(row, secret)), \
             patch.object(runners.api_channel.Upstream, "open") as open_upstream:
            for raw, error in malformed:
                with self.subTest(raw=raw[:60]):
                    body = io.BytesIO(raw)
                    response = Mock(wraps=body)
                    open_upstream.return_value = response, {}
                    rows = {item["id"]: item for item in map(json.loads, self._serve(frames).splitlines())}
                    self.assertTrue(rows[1]["result"]["isError"])
                    self.assertIn(error, rows[1]["result"]["content"][0]["text"])
                    self.assertNotIn(secret, json.dumps(rows))
                    self.assertEqual(rows[99], _PONG)
                    response.read.assert_called_once_with(limit + 1)
                    self.assertTrue(body.closed)

            valid = {"choices": [{"message": {"content": "", "reasoning_content": f"pong {secret}"}}]}
            open_upstream.return_value = io.BytesIO(json.dumps(valid).encode()), {}
            self.assertEqual(runners._complete_api("test-api", "ping", 5, root=self.root), "pong ***")

            error_body = io.BytesIO(secret.encode())
            open_upstream.side_effect = urllib.error.HTTPError(base_url, 403, secret, {}, error_body)
            with self.assertRaisesRegex(RuntimeError, "^API 通道 HTTP 403$"):
                runners._complete_api("test-api", "ping", 5, root=self.root)
            self.assertTrue(error_body.closed)

    def test_api_chat_redacts_secret_over_loopback(self) -> None:
        secret_key = "BearerLoopbackSecretToken98765"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                body = json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "choices": [{"message": {"role": "assistant", "content": f"pong secret={secret_key}"}}],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as priv_tmp:
                priv_resolved = Path(priv_tmp).resolve()
                os.chmod(priv_resolved, 0o700)
                os.environ["COLLAB_PRIVATE_DIR"] = str(priv_resolved)
                os.environ["COLLAB_API_DEBUG_LOOPBACK"] = "1"
                helper_models.add(
                    self.root,
                    "echo-api",
                    "test-chat-v1",
                    f"http://127.0.0.1:{port}/v1",
                    None,
                    secret_key,
                )
                srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
                res = srv.call_tool("collab_api_chat", {"model": "echo-api", "prompt": "ping"})
                self.assertFalse(res["isError"], msg=res)
                self.assertIn("pong secret=***", res["structuredContent"]["text"])
                self.assertNotIn(secret_key, res["structuredContent"]["text"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
