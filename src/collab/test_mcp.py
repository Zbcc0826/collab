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
import time
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from collab import __version__, adapters, cli, helper_models, mail, mcp_server, projects, registry, runners, schema
from collab._test_http import loopback_http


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
        from collab._test_vault import mock_vault
        mock_vault(self)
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
        with runners._DETACHED_LOCK:
            procs = list(runners._DETACHED_PROCS)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.wait(timeout=5.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        runners._reap_detached_workers()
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
        self.assertEqual(init_res["result"]["serverInfo"]["version"], __version__)
        self.assertIn("agy", init_res["result"]["instructions"])
        self.assertIn(str(self.root.resolve()), init_res["result"]["instructions"])
        instructions = init_res["result"]["instructions"]
        self.assertIn(f"{len(srv_with_agent.tool_definitions())}-tool", instructions)
        self.assertIn("collab_owner_read", instructions)
        self.assertIn("owner_unread", instructions)
        self.assertIn("intent", instructions)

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
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertEqual(len(tool_names), mcp_server.MCP_TOOL_COUNT)
        self.assertIn("collab_wait", tool_names)
        self.assertIn("collab_pickup", tool_names)
        self.assertIn("collab_memory_record", tool_names)
        self.assertIn("collab_memory_resolve", tool_names)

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

    def test_guide_scene_empty_state_only_when_requested(self) -> None:
        from collab import scenes

        server = mcp_server.CollabMCPServer(self.root, default_agent="codex")
        with patch.object(scenes, "catalog", side_effect=AssertionError("unexpected tool probe")):
            for args in ({}, {"include_scenes": False}):
                guide = server.call_tool("collab_guide", args)
                self.assertFalse(guide.get("isError"))
                self.assertNotIn("scenes", guide["structuredContent"])
                self.assertNotIn("scene_projects", guide["structuredContent"])
                self.assertNotIn("场景预设", guide["content"][0]["text"])
        with patch("collab.media.check_available", return_value={}):
            guide = server.call_tool("collab_guide", {"include_scenes": True})
        self.assertEqual(guide["structuredContent"]["scene_projects"], {})
        self.assertEqual({p["id"] for p in guide["structuredContent"]["scenes"]["presets"]},
                         {"blank", "video"})
        self.assertIn("当前无已配置场景预设", guide["content"][0]["text"])

    def test_guide_scene_presets_respect_visibility_and_blank_is_configured(self) -> None:
        from collab import media

        registry.read(self.root)
        video = dict(preset="video", enabled_groups=["render"], config_rev=0)
        other = projects.create_project(self.root, "other", collaborators=["agy"], scene=video)
        archived = projects.create_project(self.root, "archived", scene=video)
        projects.update_project(self.root, archived["id"], archived=True)

        def read(bound_agent, **extra):
            server = mcp_server.CollabMCPServer(self.root, default_agent=bound_agent)
            with patch.object(media, "check_available", return_value={}):
                result = server.call_tool("collab_guide", dict(include_scenes=True, **extra))
            self.assertFalse(result.get("isError"), result.get("content"))
            return result["structuredContent"], result["content"][0]["text"]

        hidden, note = read("codex")
        self.assertIn("当前无已配置场景预设", note)
        self.assertEqual(hidden["scene_projects"], {})
        self.assertFalse(any("scene" in row for row in hidden["projects"]))
        blank = projects.create_project(self.root, "plain", collaborators=["codex"],
                                        scene=dict(preset="blank", enabled_groups=[], config_rev=0))
        for actor, project in (("codex", blank), ("agy", other)):
            info, note = read(actor)
            self.assertNotIn("当前无已配置场景预设", note)
            self.assertEqual(info["scene_projects"], {project["id"]: project["scene"]})
            self.assertIn(project["id"] + " → " + project["scene"]["preset"], note)
            self.assertIn("intent", note)
        for extra in ({}, {"agent": "agy"}):
            info, note = read(None, **extra)
            self.assertFalse(info["scene_projects"])
            self.assertFalse(any("scene" in row for row in info["projects"]))
            self.assertIn("当前无已配置场景预设", note)
        projects.update_project(self.root, "default", scene=video)
        info, note = read(None, agent="agy")
        self.assertEqual(list(info["scene_projects"]), ["default"])
        self.assertIn("default → video", note)
        self.assertNotIn("当前无已配置场景预设", note)
        self.assertIn("锁定", note)
        registry.set_enabled(self.root, "agy", False)
        for actor in ("agy", "unregistered"):
            info, note = read(actor)
            self.assertFalse(info["scene_projects"])
            self.assertFalse(any("scene" in row for row in info["projects"]))
            self.assertIn("当前无已配置场景预设", note)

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

        blocked_rep = srv.call_tool(
            "collab_post_reply",
            {
                "sender": "demo-bot",
                "to": "agy",
                "target_id": rev_id,
                "stance": "accept",
                "subject": "越权回应",
                "comment": "应被拦截",
            },
        )
        self.assertTrue(blocked_rep["isError"], msg=blocked_rep)
        self.assertIn("身份不匹配", blocked_rep["content"][0]["text"])

        demo_srv = mcp_server.CollabMCPServer(self.root, default_agent="demo-bot")
        rep_res = demo_srv.call_tool(
            "collab_post_reply",
            {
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

    def test_same_stdio_session_runs_pings_cancels_and_exits_promptly_on_eof(self) -> None:
        ready_file = self.root / "slow_ready.flag"
        slow_script = self.root / "slow_runner.py"
        slow_script.write_text(
            "from pathlib import Path\n"
            "import signal, sys, time\n"
            f"Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "for _ in range(200):\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        adapters.register_runner(
            self.root,
            "slow-cli",
            [sys.executable, str(slow_script), "{prompt}"],
            readonly=True,
            description="MCP slow test runner",
        )

        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        posted = srv.call_tool("collab_post_call", {
            "to": "codex", "cli": "slow-cli", "subject": "synthetic long task", "prompt": "wait", "force": True,
        })
        self.assertFalse(posted["isError"], msg=posted)
        call_id = posted["structuredContent"]["id"]
        run = _encode_content_length(
            _tool_request(1, "collab_run", {"id": call_id, "force": True, "no_feedback": True, "wait_sec": 30})
        )

        class Input(io.BytesIO):
            def readline(self, *args: Any) -> bytes:
                if self.tell() == len(run):
                    deadline = time.monotonic() + 8.0
                    while not ready_file.exists():
                        if time.monotonic() >= deadline:
                            raise TimeoutError("collab_run did not launch worker")
                        time.sleep(0.02)
                return super().readline(*args)

        ping_and_cancel = _PING_FRAME + json.dumps(
            _tool_request(2, "collab_cancel", {"id": call_id, "reason": "test"})
        ).encode() + b"\n"
        out = io.BytesIO()
        start = time.monotonic()
        self.assertEqual(srv.serve_stdio(Input(run + ping_and_cancel), out), 0)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 8.0)

        out.seek(0)
        self.assertEqual(mcp_server.read_message(out), (_PONG, "ndjson"))
        cancelled, cancel_mode = mcp_server.read_message(out)
        self.assertEqual((cancelled["id"], cancel_mode), (2, "ndjson"))
        self.assertFalse(cancelled["result"]["isError"])
        self.assertEqual(cancelled["result"]["structuredContent"]["status"], "cancelling")
        # EOF 已关闭 stdio 会话，晚到的 collab_run 响应不再写出。
        self.assertIs(mcp_server.read_message(out)[0], mcp_server._EOF)

        # Detached Worker 仍在后台收敛为 cancelled，不被 EOF 丢弃。
        deadline = time.monotonic() + 8.0
        final_status = None
        while time.monotonic() < deadline:
            _, latest = schema.find_message(self.root, call_id)
            if latest.get("status") == "cancelled":
                final_status = "cancelled"
                break
            time.sleep(0.05)
        self.assertEqual(final_status, "cancelled")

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

        err_script = self.root / "fail_secret_runner.py"
        err_script.write_text(
            "import json, sys\n"
            f"print(json.dumps({{'token': {samples['token']!r}}}))\n"
            f"print(json.dumps({{'password': 'LEAK_REGION_' * 105, 'authorization': {samples['authorization']!r}}}), file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        adapters.register_runner(
            self.root,
            "fail-secret-cli",
            [sys.executable, str(err_script), "{prompt}"],
            readonly=True,
            description="MCP secret redaction fail test runner",
        )

        srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        posted = srv.call_tool("collab_post_call", {
            "to": "codex", "cli": "fail-secret-cli", "subject": "synthetic", "force": True,
            "prompt": json.dumps({"secret": samples["secret"]}),
            "body": json.dumps({"api_key": samples["api_key"]}),
        })
        self.assertFalse(posted["isError"], msg=posted)
        call_id = posted["structuredContent"]["id"]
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
                    r_fd, w_fd = os.pipe()
                    in_stream = os.fdopen(r_fd, "rb", buffering=0)
                    out_buf = io.BytesIO()
                    srv_inst = mcp_server.CollabMCPServer(self.root, default_agent="agy")
                    t = threading.Thread(target=lambda: srv_inst.serve_stdio(in_stream, out_buf), daemon=True)
                    t.start()
                    try:
                        os.write(w_fd, json.dumps(request).encode() + b"\n" + _PING_FRAME)
                        deadline = time.monotonic() + 5.0
                        parsed: list[dict[str, Any]] = []
                        while time.monotonic() < deadline:
                            lines = [ln for ln in out_buf.getvalue().splitlines() if ln.strip()]
                            if len(lines) >= 2:
                                parsed = [json.loads(ln) for ln in lines]
                                break
                            time.sleep(0.01)
                    finally:
                        os.close(w_fd)
                        t.join(timeout=3.0)
                        in_stream.close()
                    rows = {item["id"]: item for item in parsed}
                    self.assertTrue(rows[1]["result"]["isError"], msg=rows)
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

        with loopback_http(Handler) as port:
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
    def test_locked_mode_allows_project_reads_and_restricts_controls(self) -> None:
        projects.ensure_default(self.root)
        private_proj = projects.create_project(self.root, "私密项目", ["codex", "cursor-cli"])["id"]
        codex_srv = mcp_server.CollabMCPServer(self.root, default_agent="codex")
        cursor_srv = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        agy_srv = mcp_server.CollabMCPServer(self.root, default_agent="agy")

        # 1) Locked agy rejects sender/agent overrides across post/read/exec/cancel
        for tool, args in (
            ("collab_post_call", {"sender": "codex", "to": "cursor-cli", "cli": "codex", "subject": "spoof", "force": True}),
            ("collab_context", {"agent": "codex"}),
            ("collab_list_messages", {"agent": "codex"}),
            ("collab_show_message", {"id": "synthetic-id", "agent": "codex"}),
            ("collab_run", {"id": "synthetic-id", "agent": "codex"}),
            ("collab_cancel", {"id": "synthetic-id", "agent": "codex"}),
        ):
            with self.subTest(tool=tool):
                res = agy_srv.call_tool(tool, args)
                self.assertTrue(res["isError"], msg=res)
                self.assertIn("身份不匹配", res["content"][0]["text"])

        echo_script = self.root / "locked_echo.py"
        echo_script.write_text(
            "import sys\nprint('ok:' + sys.argv[1])\n",
            encoding="utf-8",
        )
        adapters.register_runner(
            self.root,
            "locked-echo",
            [sys.executable, str(echo_script), "{prompt}"],
            readonly=True,
            description="MCP auth matrix test runner",
        )

        # 2) codex -> cursor-cli call in default and another in private_proj
        c_def = codex_srv.call_tool("collab_post_call", {
            "to": "cursor-cli", "cli": "locked-echo", "subject": "默认项目单", "prompt": "hi", "force": True,
            "body": "项目内可读正文",
        })
        self.assertFalse(c_def["isError"], msg=c_def)
        self.assertEqual(c_def["structuredContent"]["visibility"], "project")
        def_id = c_def["structuredContent"]["id"]

        rev_def = cursor_srv.call_tool("collab_post_review", {
            "to": "codex", "target_id": def_id, "verdict": "accept", "subject": "评",
            "comment": "restricted-feedback-example", "visibility": "participants", "force": True,
        })
        self.assertFalse(rev_def["isError"], msg=rev_def)
        self.assertEqual(rev_def["structuredContent"]["visibility"], "participants")
        for bad_tool, bad_args in (
            ("collab_post_review", {
                "sender": "codex", "to": "cursor-cli", "target_id": def_id,
                "verdict": "accept", "subject": "冒用", "comment": "no", "force": True,
            }),
            ("collab_post_reply", {
                "sender": "codex", "to": "cursor-cli", "target_id": rev_def["structuredContent"]["id"],
                "stance": "accept", "subject": "冒用", "comment": "no", "force": True,
            }),
        ):
            res = agy_srv.call_tool(bad_tool, bad_args)
            self.assertTrue(res["isError"], msg=res)
            self.assertIn("身份不匹配", res["content"][0]["text"])

        c_priv = codex_srv.call_tool("collab_post_call", {
            "to": "cursor-cli", "cli": "codex", "subject": "私密单", "prompt": "secret",
            "project": private_proj, "force": True,
        })
        self.assertFalse(c_priv["isError"], msg=c_priv)
        priv_id = c_priv["structuredContent"]["id"]

        # 3) 同项目协作者可读取公开工单，控制权限和项目隔离仍生效。
        for filters in ({}, {"sender": "codex", "to": "cursor-cli"}):
            listed = agy_srv.call_tool("collab_list_messages", filters)
            self.assertFalse(listed["isError"], msg=listed)
            self.assertEqual([m["id"] for m in listed["structuredContent"]["messages"]], [def_id])
        shown = agy_srv.call_tool("collab_show_message", {"id": def_id})
        self.assertEqual(shown["structuredContent"]["message"]["body"], "项目内可读正文")
        context = agy_srv.call_tool("collab_context", {"load": [def_id]})["structuredContent"]
        self.assertEqual(context["loaded"][0]["body"], "项目内可读正文")
        self.assertIn("call [pending] 默认项目单", context["digest"])
        self.assertNotIn("restricted-feedback-example", json.dumps(context, ensure_ascii=False))
        self.assertEqual(context["threads"][0]["visibility"], "participants")
        self.assertFalse(context["threads"][0]["redacted"])
        for tool, args in (
            ("collab_run", {"id": def_id}),
            ("collab_run", {"id": def_id, "force": True}),
            ("collab_cancel", {"id": def_id}),
            ("collab_context", {"project": private_proj}),
            ("collab_context", {"project": private_proj, "load": [priv_id]}),
            ("collab_list_messages", {"project": private_proj}),
            ("collab_show_message", {"id": priv_id}),
            ("collab_wait", {"id": priv_id, "wait_sec": 0}),
            ("collab_pickup", {"id": priv_id}),
            ("collab_run", {"id": priv_id}),
            ("collab_cancel", {"id": priv_id}),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertTrue(agy_srv.call_tool(tool, args)["isError"])

        # 4) Recipient cursor-cli CAN read, list, run(force=False), cancel, but CANNOT run(force=True)
        self.assertFalse(cursor_srv.call_tool("collab_show_message", {"id": def_id})["isError"])
        self.assertEqual(
            {m["id"] for m in cursor_srv.call_tool("collab_list_messages", {})["structuredContent"]["messages"]},
            {priv_id, rev_def["structuredContent"]["id"], def_id},
        )
        run_ok = cursor_srv.call_tool("collab_run", {"id": def_id, "no_feedback": True})
        self.assertFalse(run_ok["isError"], msg=run_ok)
        self.assertEqual(run_ok["structuredContent"]["status"], "done")
        first_run_id = run_ok["structuredContent"]["run_id"]
        private_report = schema.post_message(self.root, {
            "v": 1, "kind": "report", "from": "cursor-cli", "to": "codex",
            "subject": "示例私密回执", "visibility": "participants",
            "report": {
                "target_id": def_id, "run_id": first_run_id, "status": "done",
                "output_path": "", "summary": "restricted-report-example",
            },
        })
        self.assertEqual(private_report["visibility"], "participants")

        delivery_args = {"id": def_id, "run_id": first_run_id}
        for tool, extra in (("collab_wait", {"wait_sec": 0}), ("collab_pickup", {"ack": False})):
            observed = agy_srv.call_tool(tool, {**delivery_args, **extra})
            self.assertFalse(observed["isError"], msg=observed)
            detail = observed["structuredContent"]
            self.assertEqual(detail["role"], "observer")
            self.assertFalse(detail["can_ack"])
            self.assertFalse(detail["acked"])
            self.assertEqual(detail["delivery_state"], "awaiting_pickup")
            self.assertEqual(detail["output_preview"]["text"], run_ok["structuredContent"]["output_preview"]["text"])
            self.assertTrue(detail["output_preview"]["text"].strip().endswith("hi"))
            self.assertEqual(detail["reviews"], [])
            self.assertNotIn("restricted-report-example", detail["report_summary"])
        self.assertTrue(agy_srv.call_tool("collab_pickup", {
            **delivery_args, "snapshot_id": detail["snapshot_id"], "ack": True,
        })["isError"])
        self.assertEqual(agy_srv.call_tool("collab_pickup", {})["structuredContent"]["pending_pickups"], [])
        observed_context = agy_srv.call_tool("collab_context", {})["structuredContent"]
        self.assertEqual(observed_context["pending_pickups"], [])
        self.assertEqual(observed_context["recent_deliveries"], [])

        rerun_denied = cursor_srv.call_tool("collab_run", {"id": def_id, "force": True, "no_feedback": True})
        self.assertTrue(rerun_denied["isError"], msg=rerun_denied)
        self.assertIn("仅发起方", rerun_denied["content"][0]["text"])

        # CAS: initiator force rerun without expected_run_id fails, with expected_run_id succeeds
        rerun_missing_cas = codex_srv.call_tool("collab_run", {"id": def_id, "force": True, "no_feedback": True})
        self.assertTrue(rerun_missing_cas["isError"], msg=rerun_missing_cas)
        self.assertEqual(rerun_missing_cas["structuredContent"]["error_code"], "expected_run_mismatch")

        rerun_ok = codex_srv.call_tool("collab_run", {
            "id": def_id, "force": True, "expected_run_id": first_run_id, "no_feedback": True,
        })
        self.assertFalse(rerun_ok["isError"], msg=rerun_ok)
        self.assertEqual(rerun_ok["structuredContent"]["status"], "done")
        self.assertFalse(cursor_srv.call_tool("collab_cancel", {"id": priv_id})["isError"])

        # 5) Unregistered / disabled locked default_agent: guide succeeds with status, others rejected
        ghost_srv = mcp_server.CollabMCPServer(self.root, default_agent="ghost-agent")
        g_res = ghost_srv.call_tool("collab_guide", {"include_models": False})
        self.assertFalse(g_res["isError"], msg=g_res)
        self.assertFalse(g_res["structuredContent"]["identity_registered"])
        self.assertFalse(g_res["structuredContent"]["identity_enabled"])
        self.assertTrue(ghost_srv.call_tool("collab_list_messages", {})["isError"])
        self.assertTrue(ghost_srv.call_tool("collab_api_chat", {"model": "m", "prompt": "p"})["isError"])

        registry.set_enabled(self.root, "agy", False)
        g_dis = agy_srv.call_tool("collab_guide", {"include_models": False})
        self.assertFalse(g_dis["isError"], msg=g_dis)
        self.assertTrue(g_dis["structuredContent"]["identity_registered"])
        self.assertFalse(g_dis["structuredContent"]["identity_enabled"])
        for tool, args in (
            ("collab_context", {}),
            ("collab_list_messages", {}),
            ("collab_post_call", {"to": "codex", "cli": "codex", "subject": "disabled"}),
            ("collab_api_chat", {"model": "m", "prompt": "p"}),
        ):
            self.assertTrue(agy_srv.call_tool(tool, args)["isError"])

    def test_private_and_legacy_messages_expose_only_context_placeholders(self) -> None:
        initiator = mcp_server.CollabMCPServer(self.root, default_agent="codex")
        recipient = mcp_server.CollabMCPServer(self.root, default_agent="cursor-cli")
        observer = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        shared = mcp_server.CollabMCPServer(self.root)
        post_args = {
            "to": "cursor-cli", "cli": "codex", "subject": "restricted-title-example",
            "body": "restricted-body-example", "prompt": "restricted-input-example",
            "tags": ["restricted-tag-example"], "visibility": "participants", "force": True,
        }
        review_args = {
            "to": "codex", "subject": "restricted-review-example", "verdict": "accept",
            "comment": "restricted-comment-example", "force": True,
        }
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                posted = initiator.call_tool("collab_post_call", post_args)
                self.assertFalse(posted["isError"], msg=posted)
                self.assertEqual(posted["structuredContent"]["visibility"], "participants")
                ident = posted["structuredContent"]["id"]
                path, call = schema.find_message(self.root, ident)
                call["status"] = "running"
                call["call"]["output_path"] = str(Path(call["call"]["output_path"]).with_name("restricted-work-example.txt"))
                if legacy:
                    del call["visibility"]
                schema.write_message(path, call)

                reviewed = recipient.call_tool("collab_post_review", {**review_args, "target_id": ident})
                self.assertFalse(reviewed["isError"], msg=reviewed)
                self.assertEqual(reviewed["structuredContent"]["visibility"], "participants")
                review_id = reviewed["structuredContent"]["id"]
                reply_args = {
                    "to": "cursor-cli", "target_id": review_id, "subject": "restricted-reply-example",
                    "stance": "clarify", "comment": "restricted-reply-comment", "force": True,
                }
                replied = initiator.call_tool("collab_post_reply", reply_args)
                self.assertFalse(replied["isError"], msg=replied)
                self.assertEqual(replied["structuredContent"]["visibility"], "participants")

                context = observer.call_tool("collab_context", {"thread": ident})
                self.assertFalse(context["isError"], msg=context)
                payload = context["structuredContent"]
                self.assertEqual(payload["matched"], 3)
                self.assertIn(f"call [running] {mail.REDACTED_SUBJECT} ({ident})", payload["digest"])
                self.assertIn("[其他·私密]", payload["digest"])
                self.assertEqual(payload["my_active_runs_count"], 0)
                self.assertEqual(payload["active_runs_count"], 0)
                self.assertGreaterEqual(payload["project_active_runs_count"], 1)
                for row in [*payload["timeline"], *payload["threads"]]:
                    self.assertEqual(row["subject"], mail.REDACTED_SUBJECT)
                    self.assertEqual(row["visibility"], "participants")
                    self.assertTrue(row["redacted"])
                    self.assertEqual(row["work_files"], [])
                self.assertTrue(all(row["one_line"] == "" for row in payload["timeline"]))
                self.assertEqual({row["status_label"] for row in payload["timeline"]}, {"running", "accept", "clarify"})
                self.assertNotIn("restricted-", json.dumps(context, ensure_ascii=False))

                with patch.object(mail, "_managed_input_text", wraps=mail._managed_input_text) as read_input:
                    for needle in ("title", "body", "input", "work", "tag", "comment", "review", "reply"):
                        found = observer.call_tool("collab_context", {"search": f"restricted-{needle}"})
                        self.assertEqual(found["structuredContent"]["matched"], 0, msg=found)
                    read_input.assert_not_called()
                found = observer.call_tool("collab_context", {"search": ident})
                self.assertEqual([row["id"] for row in found["structuredContent"]["timeline"]], [ident])
                found = observer.call_tool("collab_context", {"search": "running", "thread": ident})
                self.assertEqual([row["id"] for row in found["structuredContent"]["timeline"]], [ident])
                listed = observer.call_tool("collab_list_messages", {"sender": "codex", "to": "cursor-cli"})
                self.assertEqual(listed["structuredContent"], {"total": 0, "messages": []})

                for tool, args in (
                    ("collab_show_message", {"id": ident}),
                    ("collab_context", {"load": [ident]}),
                    ("collab_wait", {"id": ident, "wait_sec": 0}),
                    ("collab_pickup", {"id": ident}),
                    ("collab_run", {"id": ident, "wait_sec": 0}),
                    ("collab_cancel", {"id": ident}),
                    ("collab_post_review", {**review_args, "target_id": ident}),
                    ("collab_post_reply", reply_args),
                    ("collab_post_call", {**post_args, "relates_to": ident}),
                ):
                    with self.subTest(tool=tool):
                        locked = observer.call_tool(tool, args)
                        self.assertTrue(locked["isError"], msg=locked)
                        self.assertIn("无权", locked["content"][0]["text"])
                        if tool not in ("collab_run", "collab_cancel"):
                            identity_key = "sender" if tool.startswith("collab_post_") else "agent"
                            result = shared.call_tool(tool, {**args, identity_key: "agy"})
                            self.assertTrue(result["isError"], msg=result)
                            self.assertIn("无权", result["content"][0]["text"])

                for srv, tool, args in (
                    (recipient, "collab_post_review", {**review_args, "target_id": ident}),
                    (initiator, "collab_post_reply", reply_args),
                    (initiator, "collab_post_call", {**post_args, "relates_to": ident}),
                ):
                    widened = srv.call_tool(tool, {**args, "visibility": "project"})
                    self.assertTrue(widened["isError"], msg=widened)
                    self.assertIn("不能放宽", widened["content"][0]["text"])
                third_party = recipient.call_tool("collab_post_review", {
                    **review_args, "target_id": ident, "to": "agy",
                })
                self.assertTrue(third_party["isError"], msg=third_party)
                self.assertIn("原参与双方", third_party["content"][0]["text"])

    def test_shared_mode_enforces_explicit_identity_and_restricted_matrix(self) -> None:
        projects.ensure_default(self.root)
        private_proj = projects.create_project(self.root, "受限项目", ["codex", "agy"])["id"]
        shared = mcp_server.CollabMCPServer(self.root)
        self.assertIsNone(shared.default_agent)

        guide = shared.call_tool("collab_guide", {"include_models": False})
        self.assertFalse(guide["isError"], msg=guide)
        self.assertEqual(guide["structuredContent"]["identity_mode"], "shared")
        self.assertIsNone(guide["structuredContent"]["default_agent"])

        # Missing explicit sender/agent rejected
        for tool, args in (
            ("collab_post_call", {"to": "codex", "cli": "codex", "subject": "missing sender", "force": True}),
            ("collab_post_review", {"to": "codex", "target_id": "x", "verdict": "accept", "subject": "s", "comment": "c"}),
            ("collab_post_reply", {"to": "codex", "target_id": "x", "stance": "accept", "subject": "s", "comment": "c"}),
            ("collab_context", {}),
            ("collab_list_messages", {}),
            ("collab_show_message", {"id": "synthetic-id"}),
            ("collab_run", {"id": "synthetic-id"}),
            ("collab_wait", {"id": "synthetic-id"}),
            ("collab_pickup", {}),
        ):
            with self.subTest(missing_identity=tool):
                res = shared.call_tool(tool, args)
                self.assertTrue(res["isError"], msg=res)
                self.assertIn("共享 MCP 会话", res["content"][0]["text"])

        shared_echo = self.root / "shared_echo.py"
        shared_echo.write_text("import sys\nprint('shared-ok:' + sys.argv[1])\n", encoding="utf-8")
        adapters.register_runner(
            self.root,
            "shared-echo",
            [sys.executable, str(shared_echo), "{prompt}"],
            readonly=True,
            description="MCP shared mode echo runner",
        )

        # Unregistered / disabled self-declared agent rejected
        registry.set_enabled(self.root, "gemini", False)
        for bad_id in ("unregistered-bot", "gemini"):
            self.assertTrue(
                shared.call_tool(
                    "collab_post_call",
                    {"sender": bad_id, "to": "codex", "cli": "codex", "subject": "bad", "force": True},
                )["isError"]
            )
            self.assertTrue(shared.call_tool("collab_list_messages", {"agent": bad_id})["isError"])

        # Create call in default and private project
        c_def = shared.call_tool("collab_post_call", {
            "sender": "agy", "to": "codex", "cli": "shared-echo", "subject": "共享首跑", "prompt": "ok", "force": True,
        })
        self.assertFalse(c_def["isError"], msg=c_def)
        def_id = c_def["structuredContent"]["id"]

        codex_locked = mcp_server.CollabMCPServer(self.root, default_agent="codex")
        c_priv = codex_locked.call_tool("collab_post_call", {
            "to": "agy", "cli": "codex", "subject": "私密工单", "prompt": "no", "project": private_proj, "force": True,
        })
        priv_id = c_priv["structuredContent"]["id"]

        # Shared mode restricts to project 'default'
        self.assertTrue(
            shared.call_tool(
                "collab_post_call",
                {"sender": "agy", "to": "codex", "cli": "codex", "subject": "x", "project": private_proj, "force": True},
            )["isError"]
        )
        # Even omitting project, targeting a non-default message is blocked
        self.assertTrue(
            shared.call_tool(
                "collab_post_review",
                {"sender": "agy", "to": "codex", "target_id": priv_id, "verdict": "accept", "subject": "x", "comment": "y", "force": True},
            )["isError"]
        )
        self.assertTrue(
            shared.call_tool(
                "collab_post_call",
                {"sender": "agy", "to": "codex", "cli": "codex", "subject": "x", "relates_to": priv_id, "force": True},
            )["isError"]
        )
        self.assertTrue(shared.call_tool("collab_context", {"agent": "agy", "project": private_proj})["isError"])
        self.assertTrue(shared.call_tool("collab_list_messages", {"agent": "agy", "project": private_proj})["isError"])
        self.assertTrue(shared.call_tool("collab_show_message", {"agent": "agy", "id": priv_id})["isError"])
        self.assertTrue(shared.call_tool("collab_run", {"agent": "agy", "id": priv_id})["isError"])

        # Shared cancel, pickup(ack=true) & force-rerun are unconditionally disabled (even before existence check)
        for bad_call in (
            shared.call_tool("collab_cancel", {"agent": "agy", "id": "non-existent-id"}),
            shared.call_tool("collab_cancel", {"agent": "agy", "id": def_id}),
            shared.call_tool("collab_pickup", {"agent": "agy", "id": def_id, "run_id": "run_12345678", "snapshot_id": "snap_12345678", "ack": True}),
            shared.call_tool("collab_run", {"agent": "agy", "id": "non-existent-id", "force": True}),
            shared.call_tool("collab_run", {"agent": "agy", "id": def_id, "force": True}),
        ):
            self.assertTrue(bad_call["isError"], msg=bad_call)
            self.assertIn("共享 MCP 会话", bad_call["content"][0]["text"])

        # Shared first run succeeds in default for declared participant, and cannot re-run once done
        ran = shared.call_tool("collab_run", {"agent": "agy", "id": def_id, "no_feedback": True})
        self.assertFalse(ran["isError"], msg=ran)
        self.assertEqual(ran["structuredContent"]["status"], "done")
        self.assertTrue(shared.call_tool("collab_run", {"agent": "agy", "id": def_id, "no_feedback": True})["isError"])

    def test_cli_mcp_agent_flag_precedence_and_empty_rejection(self) -> None:
        import contextlib

        captured: list[tuple[str | None, float, float]] = []

        class StubServer:
            def __init__(
                self,
                root: Path,
                *,
                default_agent: str | None = None,
                default_wait_sec: float = mcp_server.DEFAULT_WAIT_SEC,
                max_wait_sec: float = mcp_server.MAX_WAIT_SEC,
            ) -> None:
                captured.append((default_agent, default_wait_sec, max_wait_sec))

            def serve_stdio(self) -> int:
                return 0

        with patch.object(mcp_server, "CollabMCPServer", StubServer):
            with patch.dict(
                os.environ,
                {
                    "COLLAB_ROOT": str(self.root),
                    "COLLAB_AGENT": "agy",
                    "COLLAB_MCP_DEFAULT_WAIT_SEC": "20",
                    "COLLAB_MCP_MAX_WAIT_SEC": "40",
                },
            ):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_empty = cli.main(["mcp", "--agent", "  "])
                self.assertEqual(rc_empty, 2)
                self.assertIn("--agent 不能为空", err_buf.getvalue())
                self.assertEqual(captured, [])
                self.assertEqual(cli.main(["mcp"]), 0)
                self.assertEqual(cli.main(["mcp", "--agent", "codex", "--default-wait-sec", "15", "--max-wait-sec", "30"]), 0)
                # 仅传 --max-wait-sec 10 与 env default=20 冲突，绝不静默裁剪
                err_bad_budget = io.StringIO()
                with contextlib.redirect_stderr(err_bad_budget):
                    self.assertEqual(cli.main(["mcp", "--max-wait-sec", "10"]), 2)
            with patch.dict(os.environ, {"COLLAB_ROOT": str(self.root), "COLLAB_AGENT": ""}):
                self.assertEqual(cli.main(["mcp"]), 0)
        self.assertEqual(
            captured,
            [
                ("agy", 20.0, 40.0),
                ("codex", 15.0, 30.0),
                (None, mcp_server.DEFAULT_WAIT_SEC, mcp_server.MAX_WAIT_SEC),
            ],
        )


if __name__ == "__main__":
    unittest.main()
