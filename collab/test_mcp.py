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
from pathlib import Path
from typing import Any

from collab import adapters, helper_models, mcp_server, projects, registry, schema


def _encode_content_length(payload: dict[str, Any]) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw


def _decode_content_length_stream(data: bytes) -> list[dict[str, Any]]:
    buf = io.BytesIO(data)
    items: list[dict[str, Any]] = []
    while True:
        msg, mode = mcp_server.read_message(buf)
        if msg is None:
            break
        assert mode == "content-length"
        items.append(msg)
    return items


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[1]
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

    def test_subprocess_bin_collab_mcp_roundtrip(self) -> None:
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
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self._repo)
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
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])
        tool_names = [t["name"] for t in rows[1]["result"]["tools"]]
        self.assertIn("collab_post_call", tool_names)
        self.assertIn("collab_api_chat", tool_names)
        self.assertEqual(rows[2]["result"]["structuredContent"]["workspace_root"], str(self.root.resolve()))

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
