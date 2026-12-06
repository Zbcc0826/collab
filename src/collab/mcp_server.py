"""纯标准库本地 stdio MCP 服务（collab mcp）。

通过标准输入/输出提供 JSON-RPC 2.0 MCP 工具，支持 NDJSON 与 Content-Length 两种帧格式：
- 让接入的 Agent 在新会话开箱即用，自动获知协作目录、自身身份（--agent）与团队通道；
- 在服务内部统一执行路径、权限、脱敏与可用性校验，不暴露外部 API 私密凭据。
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import math
import os
import re
import stat
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from collab import adapters, availability, helper_models, mail, projects, registry, runners, schema

SERVER_NAME = "collab"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_RPC_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_HEADER_BYTES = 8 * 1024
MAX_HEADER_LINES = 32
DEFAULT_OUTPUT_PREVIEW_CHARS = 8_000
MAX_OUTPUT_PREVIEW_CHARS = 32_000
DEFAULT_LIST_LIMIT = 30
MAX_LIST_LIMIT = 100
DEFAULT_API_TIMEOUT_SEC = 120
MAX_API_TIMEOUT_SEC = 600

_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_HEADER_RE = re.compile(rb"^[A-Za-z][A-Za-z0-9-]*[ \t]*:")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_EOF = object()
_BACKGROUND_TOOLS = ("collab_run", "collab_api_chat")


class RpcFrameError(Exception):
    """JSON-RPC 帧解析或协议格式错误。"""

    def __init__(self, code: int, message: str, *, mode: str = "ndjson", fatal: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.mode = mode
        self.fatal = fatal


def redact_multiline(text: str, *, limit: int = DEFAULT_OUTPUT_PREVIEW_CHARS) -> tuple[str, bool]:
    """保留换行并对环境变量密钥与常见 token 模式脱敏。"""
    cleaned = runners._redact_text(text)
    if limit > 0 and len(cleaned) > limit:
        return cleaned[:limit].rstrip() + "\n...[truncated]", True
    return cleaned, False


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_multiline(value, limit=0)[0]
    if isinstance(value, dict):
        return {
            _redact_obj(key): "***" if isinstance(key, str) and runners._SECRET_FIELD_RE.fullmatch(key)
            else _redact_obj(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_obj(item) for item in value]
    return value


def _read_safe_output(root: Path, raw_path: Any, *, limit: int = DEFAULT_OUTPUT_PREVIEW_CHARS) -> dict[str, Any]:
    """安全预览协作目录内的常规文本输出；符号链接、二进制或目录外路径一律拒绝预览。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"available": False, "reason": "missing_path"}
    root = root.absolute()
    path = root / Path(raw_path.strip()).expanduser()
    failure = {"available": False, "path": str(path)}
    if not path.is_relative_to(root) or ".." in path.parts:
        return {**failure, "reason": "outside_workspace"}
    parts = path.relative_to(root).parts
    if not parts:
        return {**failure, "reason": "not_found"}
    private_dir = (os.environ.get("COLLAB_PRIVATE_DIR") or "").strip()
    private = Path(private_dir).expanduser() if private_dir else Path.home() / ".local/share/collab"
    if path.is_relative_to(private.absolute()) or path.is_relative_to(private.resolve()):
        return {**failure, "reason": "private_path"}

    byte_cap = max(1024, limit * 4 + 64)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent_fd = os.open(root, dir_flags)
        try:
            for part in parts[:-1]:
                try:
                    child_fd = os.open(part, dir_flags, dir_fd=parent_fd)
                except OSError as exc:
                    # Some systems report ENOTDIR for O_DIRECTORY on a symlink.
                    if exc.errno == errno.ENOTDIR and stat.S_ISLNK(
                        os.stat(part, dir_fd=parent_fd, follow_symlinks=False).st_mode
                    ):
                        return {**failure, "reason": "symlink_blocked"}
                    raise
                os.close(parent_fd)
                parent_fd = child_fd
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return {**failure, "reason": "not_regular_file"}
                raw = stream.read(byte_cap + 1)
        finally:
            os.close(parent_fd)
    except FileNotFoundError:
        return {**failure, "reason": "not_found"}
    except OSError as exc:
        reason = "symlink_blocked" if exc.errno == errno.ELOOP else "read_error"
        return {**failure, "reason": reason}
    if b"\x00" in raw:
        return {**failure, "reason": "binary_file"}
    truncated = len(raw) > byte_cap
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if not truncated or exc.reason != "unexpected end of data" or exc.end != len(raw):
            return {**failure, "reason": "binary_file"}
        text = raw[:exc.start].decode("utf-8")
    else:
        if truncated:
            # Remove the character that contains the lookahead byte.
            text = text[:-1]
    redacted, text_truncated = redact_multiline(text, limit=limit)
    return {
        "available": True,
        "path": str(path),
        "text": redacted,
        "truncated": text_truncated or truncated,
    }


def _validate_tool_args(args: dict[str, Any], input_schema: dict[str, Any]) -> None:
    properties = input_schema["properties"]
    for key in input_schema.get("required", []):
        if key not in args:
            raise ValueError(f"缺少必填参数：{key}")
    for key, value in args.items():
        if key not in properties:
            if input_schema.get("additionalProperties") is False:
                raise ValueError(f"未知工具参数：{key}")
            continue
        rule = properties[key]
        kind = rule["type"]
        if kind == "integer":
            if type(value) is not int:
                raise ValueError(f"{key} 必须是整数")
            if not rule["minimum"] <= value <= rule["maximum"]:
                raise ValueError(f"{key} 必须在 [{rule['minimum']}, {rule['maximum']}] 范围内")
        elif kind == "boolean" and not isinstance(value, bool):
            raise ValueError(f"{key} 必须是布尔值")
        elif kind == "string" and not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        elif kind == "array" and not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
            raise ValueError(f"{key} 必须是字符串数组")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"{key} 必须是以下值之一：{', '.join(rule['enum'])}")


def _require_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"缺少或无效的字符串参数：{key}")
    return val.strip()


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{key} 必须是字符串")
    cleaned = val.strip()
    return cleaned or None


def _optional_bool(args: dict[str, Any], key: str, *, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"{key} 必须是布尔值")
    return val


def _optional_str_list(args: dict[str, Any], key: str) -> list[str] | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ValueError(f"{key} 必须是字符串数组")
    return [item.strip() for item in val if item.strip()]


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 数值超出范围")
    return number


def _check_json_depth(value: Any, depth: int = 0) -> None:
    if isinstance(value, (dict, list)):
        if depth >= MAX_JSON_DEPTH:
            raise RpcFrameError(-32600, "JSON 嵌套超过最大深度")
        for child in value.values() if isinstance(value, dict) else value:
            _check_json_depth(child, depth + 1)


def _decode_json(raw: bytes, mode: str) -> Any:
    try:
        value = json.loads(
            raw.decode("utf-8"), parse_constant=runners._reject_json_constant, parse_float=_finite_json_float,
        )
        _check_json_depth(value)
    except RpcFrameError as exc:
        raise RpcFrameError(exc.code, exc.message, mode=mode) from None
    except RecursionError:
        raise RpcFrameError(-32600, "JSON 嵌套超过最大深度", mode=mode) from None
    except ValueError:
        # Includes invalid UTF-8, JSON syntax and Python's integer digit limit.
        raise RpcFrameError(-32700, "无效的 JSON 负载", mode=mode) from None
    return value


def _read_content_length(stream: io.BufferedIOBase, first_line: bytes) -> bytes:
    mode = "content-length"
    raw_len = None
    header_bytes = header_lines = 0
    line = first_line
    while True:
        if not line:
            raise RpcFrameError(-32700, "Content-Length 头部未完整结束", mode=mode, fatal=True)
        header_bytes += len(line)
        if header_bytes > MAX_HEADER_BYTES:
            raise RpcFrameError(-32600, "请求头超过最大字节限制", mode=mode, fatal=True)
        if line in (b"\r\n", b"\n"):
            break
        header_lines += 1
        if header_lines > MAX_HEADER_LINES:
            raise RpcFrameError(-32600, "请求头超过最大行数限制", mode=mode, fatal=True)
        if not _HEADER_RE.match(line):
            raise RpcFrameError(-32600, "无效的 Content-Length 帧头部", mode=mode, fatal=True)
        key, _, value = line.partition(b":")
        if key.rstrip().lower() == b"content-length":
            if raw_len is not None:
                raise RpcFrameError(-32600, "重复的 Content-Length 头", mode=mode, fatal=True)
            raw_len = value.strip()
        line = stream.readline(MAX_HEADER_BYTES - header_bytes + 1)

    if raw_len is None or not raw_len.isdigit():
        raise RpcFrameError(-32600, "缺少合法的 Content-Length 头", mode=mode, fatal=True)
    digits = raw_len.lstrip(b"0")
    ceiling = str(MAX_RPC_BYTES).encode("ascii")
    if not digits or len(digits) > len(ceiling) or len(digits) == len(ceiling) and digits > ceiling:
        raise RpcFrameError(-32600, "Content-Length 超出允许范围", mode=mode, fatal=True)

    length = int(digits)
    body = bytearray()
    while len(body) < length:
        piece = stream.read(length - len(body))
        if not piece:
            raise RpcFrameError(-32700, "消息体提前遇到 EOF", mode=mode, fatal=True)
        body.extend(piece)
    return bytes(body)


def read_message(stream: io.BufferedIOBase) -> tuple[Any, str]:
    """从二进制流读取一帧 JSON-RPC 消息，自动识别 NDJSON 与 Content-Length 帧。"""
    while True:
        first_line = stream.readline(MAX_RPC_BYTES + 2)
        if not first_line:
            return _EOF, "ndjson"
        if _HEADER_RE.match(first_line):
            mode = "content-length"
            return _decode_json(_read_content_length(stream, first_line), mode), mode
        raw = first_line
        if raw.endswith(b"\n"):
            raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
        if len(raw) > MAX_RPC_BYTES:
            while first_line and not first_line.endswith(b"\n"):
                first_line = stream.readline(8192)
            raise RpcFrameError(-32600, "请求帧超过最大字节限制")
        if raw.strip(b" \t\r\n"):
            return _decode_json(raw, "ndjson"), "ndjson"


def _encode_response(payload: dict[str, Any]) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # Any lone surrogates in tool data are inside JSON strings. Escape them on the wire.
    return text.encode("utf-8", errors="backslashreplace")


def _truncate_tool_result(payload: dict[str, Any]) -> bytes | None:
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("isError"), bool):
        return None
    text = result["content"][0]["text"]
    preview = text[:DEFAULT_OUTPUT_PREVIEW_CHARS] + "\n...[truncated]"
    reduced = _tool_err(preview) if result["isError"] else _tool_ok(preview)
    if "structuredContent" in result:
        reduced["structuredContent"] = result["structuredContent"]
        encoded = _encode_response(_rpc_result(payload["id"], reduced))
        if len(encoded) <= MAX_RESPONSE_BYTES:
            return encoded
        reduced["structuredContent"] = {"truncated": True}
    return _encode_response(_rpc_result(payload["id"], reduced))


def write_message(stream: io.BufferedIOBase, payload: dict[str, Any], *, mode: str = "ndjson") -> None:
    """按匹配的帧格式向二进制输出流写入单条 JSON-RPC 响应并立即 flush。"""
    try:
        encoded = _encode_response(payload)
        if len(encoded) > MAX_RESPONSE_BYTES:
            encoded = _truncate_tool_result(payload) or b""
    except (TypeError, ValueError, RecursionError, KeyError, IndexError):
        encoded = b""
    if not encoded or len(encoded) > MAX_RESPONSE_BYTES:
        error = _rpc_error(payload.get("id"), -32603, "无法在允许范围内编码响应")
        try:
            encoded = _encode_response(error)
        except (TypeError, ValueError, RecursionError):
            encoded = b""
        if not encoded or len(encoded) > MAX_RESPONSE_BYTES:
            encoded = _encode_response(_rpc_error(None, -32603, "无法在允许范围内编码响应"))
    if mode == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _valid_id(value: Any) -> bool:
    return value is None or type(value) is int or isinstance(value, str) and not _SURROGATE_RE.search(value)


def _tool_ok(text: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }
    if structured is not None:
        out["structuredContent"] = structured
    return out


def _tool_err(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


def _ro_hint() -> dict[str, bool]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }


def _write_hint(*, open_world: bool = False) -> dict[str, bool]:
    return {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": open_world,
    }


class CollabMCPServer:
    """管理单个 Collab 协作根目录的无状态 JSON-RPC 工具分发器。"""

    def __init__(self, root: Path, *, default_agent: str | None = None):
        self.root = Path(root).expanduser().resolve()
        if default_agent is not None:
            cleaned = default_agent.strip()
            if not _AGENT_ID_RE.fullmatch(cleaned):
                raise ValueError(f"无效的默认代理名：{default_agent}")
            self.default_agent: str | None = cleaned
        else:
            self.default_agent = None

        self._tools: list[dict[str, Any]] = self._build_tool_definitions()
        self._input_schemas = {tool["name"]: tool["inputSchema"] for tool in self._tools}
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "collab_guide": self._tool_guide,
            "collab_context": self._tool_context,
            "collab_list_messages": self._tool_list_messages,
            "collab_show_message": self._tool_show_message,
            "collab_post_call": self._tool_post_call,
            "collab_post_review": self._tool_post_review,
            "collab_post_reply": self._tool_post_reply,
            "collab_run": self._tool_run,
            "collab_cancel": self._tool_cancel,
            "collab_api_chat": self._tool_api_chat,
        }

    def _instructions(self) -> str:
        if self.default_agent:
            identity = (
                f"Your Collab agent identity in this session is LOCKED to '{self.default_agent}' "
                "(cross-identity sender/agent overrides are rejected). "
            )
        else:
            identity = (
                "This session is running in SHARED (unlocked) mode with no default identity "
                "(call collab_guide first to inspect registered collaborators): "
                "pass an explicit registered and enabled 'sender'/'agent' on calls (self-declared posting relies on "
                "trusted local collaborators; scoped to project 'default'; force-rerun and collab_cancel are disabled). "
            )
        return (
            f"Collab local multi-agent mailbox MCP server for workspace '{self.root}'. "
            f"{identity}"
            "Use collab_* tools directly to inspect team context, dispatch tasks (collab_post_call + collab_run), "
            "post reviews/replies, or query external helper models via collab_api_chat without re-scanning README docs."
        )

    def _build_tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "collab_guide",
                "description": (
                    "Inspect the local Collab workspace: registered agents and live availability, "
                    "runnable CLIs, active projects, default identity, and configured public API model aliases."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_models": {
                            "type": "boolean",
                            "description": "Include configured public API helper model aliases (secrets never included).",
                            "default": True,
                        }
                    },
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_context",
                "description": (
                    "Read a compressed, thread-folded project timeline from an agent's perspective "
                    "(locked to --agent when bound; shared mode requires explicit agent and allows project 'default' only); "
                    "pass load=[message_ids] for participant messages to expand full bodies and safe workspace excerpts."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "default": projects.DEFAULT_ID},
                        "agent": {"type": "string", "description": "Caller/viewer agent id (must match --agent in locked mode; required in shared mode)."},
                        "load": {"type": "array", "items": {"type": "string"}, "description": "Participant message IDs to expand."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": mail.MAX_LIMIT},
                        "thread": {"type": "string", "description": "Filter by root call or any message id in thread."},
                        "kind": {"type": "string", "enum": list(schema.KINDS)},
                        "since": {"type": "string", "description": "YYYY-MM-DD or ISO8601 timestamp."},
                        "search": {"type": "string", "description": "Keyword filter across subject/body/tags/inputs."},
                    },
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_list_messages",
                "description": "List inbox messages in allowed projects where the caller participates, filtered by recipient/sender/kind/status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "to": {"type": "string"},
                        "sender": {"type": "string"},
                        "kind": {"type": "string", "enum": list(schema.KINDS)},
                        "status": {"type": "string", "enum": list(schema.STATUS_FILTERS)},
                        "project": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_LIMIT, "default": DEFAULT_LIST_LIMIT},
                    },
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_show_message",
                "description": "Inspect full envelope metadata for a participant message ID, optionally previewing workspace-local output safely.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "include_output": {"type": "boolean", "default": False},
                        "max_output_chars": {"type": "integer", "minimum": 200, "maximum": MAX_OUTPUT_PREVIEW_CHARS},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_post_call",
                "description": (
                    "Post a task call envelope to another agent's inbox. "
                    "Locked sessions default to and enforce --agent; shared mode requires an explicit registered & enabled sender in project 'default'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "cli": {"type": "string", "description": "Runnable CLI/channel (e.g. codex, cursor-cli, agy, api, or custom runner)."},
                        "subject": {"type": "string"},
                        "prompt": {"type": "string", "description": "Primary task instructions written to managed input.md."},
                        "body": {"type": "string", "description": "Optional supplementary notes."},
                        "sender": {"type": "string", "description": "Sender agent id (must match --agent in locked mode; required in shared mode)."},
                        "project": {"type": "string"},
                        "cwd": {"type": "string", "description": "Optional working directory (defaults to project cwd)."},
                        "sandbox": {"type": "string", "enum": list(schema.SANDBOXES)},
                        "mode": {"type": "string"},
                        "model": {"type": "string"},
                        "timeout_sec": {"type": "integer", "minimum": schema.TIMEOUT_MIN, "maximum": schema.TIMEOUT_MAX},
                        "relates_to": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "overwrite": {"type": "boolean", "default": False},
                        "force": {"type": "boolean", "default": False},
                    },
                    "required": ["to", "cli", "subject"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_post_review",
                "description": "Post a review verdict (accept, revise, or reject) targeting a completed/existing call ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "target_id": {"type": "string"},
                        "verdict": {"type": "string", "enum": list(schema.VERDICTS)},
                        "subject": {"type": "string"},
                        "comment": {"type": "string"},
                        "sender": {"type": "string", "description": "Sender agent id (must match --agent in locked mode; required in shared mode)."},
                        "body": {"type": "string"},
                        "project": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "force": {"type": "boolean", "default": False},
                    },
                    "required": ["to", "target_id", "verdict", "subject", "comment"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_post_reply",
                "description": "Post a reply (accept, clarify, or disagree) responding to a review ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "target_id": {"type": "string"},
                        "stance": {"type": "string", "enum": list(schema.STANCES)},
                        "subject": {"type": "string"},
                        "comment": {"type": "string"},
                        "sender": {"type": "string", "description": "Sender agent id (must match --agent in locked mode; required in shared mode)."},
                        "body": {"type": "string"},
                        "project": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "force": {"type": "boolean", "default": False},
                    },
                    "required": ["to", "target_id", "stance", "subject", "comment"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_run",
                "description": "Execute a saved call message safely (single concurrency per message; force rerun requires locked initiator).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "force": {"type": "boolean", "default": False},
                        "no_feedback": {"type": "boolean", "default": False},
                        "max_output_chars": {"type": "integer", "minimum": 200, "maximum": MAX_OUTPUT_PREVIEW_CHARS},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(open_world=True),
            },
            {
                "name": "collab_cancel",
                "description": "Cancel a pending or running call message safely (requires locked participant session).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "agent": {"type": "string", "description": "Caller agent id (must match --agent in locked mode)."},
                        "reason": {"type": "string"},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_api_chat",
                "description": "Send a direct read-only chat prompt to a configured OpenAI-compatible helper model alias or default API channel.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "model": {"type": "string", "description": "Helper model alias registered in collab api (e.g. from collab_guide)."},
                        "prompt": {"type": "string"},
                        "timeout_sec": {"type": "integer", "minimum": 5, "maximum": MAX_API_TIMEOUT_SEC},
                    },
                    "required": ["model", "prompt"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                },
            },
        ]

    def tool_definitions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._tools]

    @staticmethod
    def _is_participant(message: dict[str, Any], agent: str) -> bool:
        return message.get("from") == agent or message.get("to") == agent

    def _require_registered_agent(self, agent_id: str, *, require_enabled: bool = True) -> dict[str, Any]:
        agents = registry.read(self.root)
        if agent_id not in agents:
            raise ValueError(f"未注册的 Agent 身份：{agent_id}（请先通过 collab agent register 注册）")
        row = agents[agent_id]
        if require_enabled and not row.get("enabled"):
            raise ValueError(f"Agent 身份已停用：{agent_id}")
        return row

    def _resolve_caller(
        self,
        args: dict[str, Any],
        key: str = "sender",
        *,
        require_enabled: bool = True,
    ) -> tuple[str, bool]:
        explicit = _optional_str(args, key)
        if self.default_agent is not None:
            self._require_registered_agent(self.default_agent, require_enabled=require_enabled)
            if explicit is not None and explicit != self.default_agent:
                raise PermissionError(
                    f"身份不匹配：当前 MCP 会话已锁定为 {self.default_agent}，"
                    f"不能以 {explicit} 身份操作（请省略 {key} 或使用 {self.default_agent}）"
                )
            return self.default_agent, True
        if not explicit:
            raise ValueError(f"共享 MCP 会话未绑定默认身份：请显式传入 {key}（或在独占客户端配置中通过 --agent 锁定身份）")
        self._require_registered_agent(explicit, require_enabled=require_enabled)
        return explicit, False

    def _resolve_sender(self, args: dict[str, Any], key: str = "sender") -> str:
        caller, _ = self._resolve_caller(args, key)
        return caller

    def _agent_project_memberships(self, agent: str) -> set[str]:
        rows = projects.list_projects(self.root, include_archived=True)
        return {str(row["id"]) for row in rows if agent in row.get("collaborators", [])}

    def _require_project_scope(self, project_id: str, caller: str, is_locked: bool) -> None:
        if not is_locked and project_id != projects.DEFAULT_ID:
            raise PermissionError(
                "共享 MCP 会话未锁定身份，仅允许访问默认共享项目 default；访问其他项目请使用绑定 --agent 的独占会话"
            )
        projects.require_collaborators(self.root, project_id, caller, allow_archived=True)

    def _require_message_access(
        self,
        message: dict[str, Any],
        caller: str,
        is_locked: bool,
        *,
        initiator_only: bool = False,
        action: str = "查看",
    ) -> None:
        proj_id = projects.project_of(message)
        if not is_locked and proj_id != projects.DEFAULT_ID:
            raise PermissionError(f"无权{action}该留言：共享 MCP 会话仅允许访问默认共享项目 default")
        try:
            projects.require_collaborators(self.root, proj_id, caller, allow_archived=True)
        except ValueError as exc:
            raise PermissionError(f"无权{action}该留言（非本人参与或非项目协作者）") from exc
        if initiator_only:
            if message.get("from") != caller:
                raise PermissionError(f"无权{action}该留言：仅发起方可执行此操作")
        elif not self._is_participant(message, caller):
            raise PermissionError(f"无权{action}该留言（非本人参与或非项目协作者）")

    def _ensure_recipient_available(self, recipient: str, *, force: bool) -> None:
        if force:
            return
        statuses = availability.check_all(self.root)
        avail = statuses.get(recipient)
        if avail is not None and not avail["available"]:
            raise RuntimeError(availability.format_unavailable_message(recipient, avail))

    def _tool_guide(self, args: dict[str, Any]) -> dict[str, Any]:
        include_models = _optional_bool(args, "include_models", default=True)
        guide = adapters.build_guide(self.root)
        guide["default_agent"] = self.default_agent
        guide["identity_mode"] = "locked" if self.default_agent else "shared"
        models_public: list[dict[str, str]] = []
        if include_models:
            for row in helper_models.metadata(self.root).values():
                models_public.append(
                    {
                        "alias": row["alias"],
                        "model_id": row["model_id"],
                        "base_url": row["base_url"],
                        "key_ref": row["key_ref"],
                        "protocol": row["protocol"],
                    }
                )
        guide["api_models"] = models_public

        lines = [adapters.format_guide_text(guide)]
        if self.default_agent:
            agents_map = registry.read(self.root)
            row = agents_map.get(self.default_agent)
            registered = row is not None
            enabled = bool(row.get("enabled")) if row is not None else False
            guide["identity_registered"] = registered
            guide["identity_enabled"] = enabled
            if not registered:
                lines.insert(
                    0,
                    f"警告：当前绑定身份 {self.default_agent} 尚未在 agents.json 注册，请先执行 collab agent register {self.default_agent}",
                )
            elif not enabled:
                lines.insert(0, f"警告：当前绑定身份 {self.default_agent} 已停用，请先启用后再操作")
            lines.insert(0, f"当前 MCP 会话身份已锁定: {self.default_agent}（禁止跨身份覆盖）")
        else:
            lines.insert(
                0,
                "当前 MCP 会话处于共享（未锁定）模式：无默认身份，写操作须显式传已注册且启用的 sender/agent"
                "（依赖本机可信协作者；范围限默认项目 default，禁止 force 重跑与 collab_cancel）",
            )
        if models_public:
            lines.append("")
            lines.append("已配置外部 API 模型别名 (api_models):")
            for row in models_public:
                lines.append(f"  - {row['alias']} -> {row['model_id']} ({row['base_url']}, key={row['key_ref']})")
        return _tool_ok("\n".join(lines), guide)

    def _tool_context(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _optional_str(args, "project") or projects.DEFAULT_ID
        agent, is_locked = self._resolve_caller(args, "agent")
        self._require_project_scope(project, agent, is_locked)
        load_ids = _optional_str_list(args, "load")
        if load_ids:
            project_by_id = {
                str(item.get("id")): item
                for item in schema.list_messages(self.root)
                if projects.project_of(item) == project
            }
            for ident in load_ids:
                schema._check_id(ident)
                existing = project_by_id.get(ident)
                if existing is not None and not self._is_participant(existing, agent):
                    raise PermissionError(f"无权加载非本人参与的留言：{ident}")
        limit = args.get("limit", mail.DEFAULT_LIMIT)
        payload = mail.build_context(
            self.root,
            project,
            agent,
            load_ids=load_ids,
            limit=limit,
            thread_id=_optional_str(args, "thread"),
            kind=_optional_str(args, "kind"),
            since=_optional_str(args, "since"),
            search=_optional_str(args, "search"),
        )
        return _tool_ok(payload["digest"], payload)

    def _tool_list_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        caller, is_locked = self._resolve_caller(args, "agent")
        filter_to = _optional_str(args, "to")
        filter_sender = _optional_str(args, "sender")
        project = _optional_str(args, "project")
        if not is_locked:
            if project is not None and project != projects.DEFAULT_ID:
                raise PermissionError("共享 MCP 会话未锁定身份，仅允许查询默认共享项目 default")
            project = projects.DEFAULT_ID
            projects.require_collaborators(self.root, projects.DEFAULT_ID, caller, allow_archived=True)
            allowed_projects = {projects.DEFAULT_ID}
        elif project is not None:
            self._require_project_scope(project, caller, True)
            allowed_projects = {project}
        else:
            allowed_projects = self._agent_project_memberships(caller)

        if filter_sender is not None and filter_to is not None and caller not in (filter_sender, filter_to):
            raise PermissionError("无权查询非本人参与的留言")

        limit = args.get("limit", DEFAULT_LIST_LIMIT)
        rows = schema.list_messages(
            self.root,
            to=filter_to,
            sender=filter_sender,
            kind=_optional_str(args, "kind"),
            status=_optional_str(args, "status"),
            project=project,
        )
        rows = [
            m for m in rows
            if projects.project_of(m) in allowed_projects and self._is_participant(m, caller)
        ]
        selected = rows[-limit:] if len(rows) > limit else rows
        if not selected:
            return _tool_ok("没有留言。", {"total": len(rows), "messages": []})
        lines = [
            f"{m.get('created_at', '')} {m.get('kind', '')} {m.get('from', '')}->{m.get('to', '')} "
            f"[{m.get('status') or '-'}] {m.get('id', '')} {m.get('subject', '')}"
            for m in selected
        ]
        return _tool_ok("\n".join(lines), {"total": len(rows), "messages": selected})

    def _tool_show_message(self, args: dict[str, Any]) -> dict[str, Any]:
        msg_id = _require_str(args, "id")
        caller, is_locked = self._resolve_caller(args, "agent")
        include_output = _optional_bool(args, "include_output", default=False)
        max_chars = args.get("max_output_chars", DEFAULT_OUTPUT_PREVIEW_CHARS)
        path, message = schema.find_message(self.root, msg_id)
        self._require_message_access(message, caller, is_locked, action="查看")
        data: dict[str, Any] = {"path": str(path), "message": message}
        if include_output:
            out_path = None
            if message.get("kind") == "call" and isinstance(message.get("call"), dict):
                out_path = message["call"].get("output_path")
            elif message.get("kind") == "report" and isinstance(message.get("report"), dict):
                out_path = message["report"].get("output_path")
            if out_path is not None:
                data["output_preview"] = _read_safe_output(self.root, out_path, limit=max_chars)
        return _tool_ok(json.dumps(_redact_obj(data), ensure_ascii=False, allow_nan=False, indent=2), data)

    def _tool_post_call(self, args: dict[str, Any]) -> dict[str, Any]:
        sender, is_locked = self._resolve_caller(args, "sender")
        to = _require_str(args, "to")
        cli = _require_str(args, "cli")
        subject = _require_str(args, "subject")
        project = _optional_str(args, "project")
        if not is_locked and project is not None and project != projects.DEFAULT_ID:
            raise PermissionError("共享 MCP 会话未锁定身份，仅允许在默认共享项目 default 投递")
        valid_clis = adapters.all_runnable_clis(self.root)
        if cli not in valid_clis:
            raise ValueError(f"不支持的 cli：{cli}；可用：{', '.join(valid_clis)}")

        prompt = args.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("prompt 必须是字符串")
        body = _optional_str(args, "body") or ""
        force = _optional_bool(args, "force", default=False)
        timeout_sec = args.get("timeout_sec", schema.DEFAULT_TIMEOUT)
        call_block: dict[str, Any] = {
            "cli": cli,
            "timeout_sec": timeout_sec,
            "overwrite": _optional_bool(args, "overwrite", default=False),
        }
        if prompt is not None and prompt.strip():
            call_block["prompt"] = prompt
        for opt_key in ("cwd", "sandbox", "mode", "model"):
            val = _optional_str(args, opt_key)
            if val is not None:
                call_block[opt_key] = val

        raw: dict[str, Any] = {
            "v": 1,
            "kind": "call",
            "from": sender,
            "to": to,
            "subject": subject,
            "body": body,
            "call": call_block,
        }
        relates_to = _optional_str(args, "relates_to")
        if relates_to is not None:
            raw["relates_to"] = relates_to
        tags = _optional_str_list(args, "tags")
        if tags is not None:
            raw["tags"] = tags
        if project is not None:
            raw["project"] = project

        self._ensure_recipient_available(to, force=force)
        message = schema.post_message(self.root, raw)
        msg_path = str(schema.message_path(self.root, message))
        result = {
            "id": message["id"],
            "path": msg_path,
            "status": message.get("status"),
            "project": message.get("project"),
            "call": message.get("call"),
        }
        return _tool_ok(f"posted call {message['id']} ({sender} -> {to}, cli={cli})\n{msg_path}", result)

    def _post_review_or_reply(self, args: dict[str, Any], *, kind: str) -> dict[str, Any]:
        sender, is_locked = self._resolve_caller(args, "sender")
        to = _require_str(args, "to")
        target_id = _require_str(args, "target_id")
        subject = _require_str(args, "subject")
        comment = _require_str(args, "comment")
        force = _optional_bool(args, "force", default=False)
        project = _optional_str(args, "project")
        if not is_locked:
            if project is not None and project != projects.DEFAULT_ID:
                raise PermissionError("共享 MCP 会话未锁定身份，仅允许在默认共享项目 default 投递")
            try:
                _, target_msg = schema.find_message(self.root, target_id)
            except FileNotFoundError:
                target_msg = None
            if target_msg is not None and projects.project_of(target_msg) != projects.DEFAULT_ID:
                raise PermissionError("共享 MCP 会话未锁定身份，禁止跨项目评价或回应非 default 项目留言")

        block: dict[str, Any] = {"target_id": target_id, "comment": comment}
        if kind == "review":
            block["verdict"] = _require_str(args, "verdict")
        else:
            block["stance"] = _require_str(args, "stance")

        raw: dict[str, Any] = {
            "v": 1,
            "kind": kind,
            "from": sender,
            "to": to,
            "subject": subject,
            "body": _optional_str(args, "body") or "",
            kind: block,
        }
        tags = _optional_str_list(args, "tags")
        if tags is not None:
            raw["tags"] = tags
        if project is not None:
            raw["project"] = project

        self._ensure_recipient_available(to, force=force)
        message = schema.post_message(self.root, raw)
        msg_path = str(schema.message_path(self.root, message))
        result = {
            "id": message["id"],
            "kind": kind,
            "path": msg_path,
            "project": message.get("project"),
        }
        return _tool_ok(f"posted {kind} {message['id']} ({sender} -> {to}, target={target_id})\n{msg_path}", result)

    def _tool_post_review(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._post_review_or_reply(args, kind="review")

    def _tool_post_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._post_review_or_reply(args, kind="reply")

    def _tool_run(self, args: dict[str, Any]) -> dict[str, Any]:
        msg_id = _require_str(args, "id")
        force = _optional_bool(args, "force", default=False)
        no_feedback = _optional_bool(args, "no_feedback", default=False)
        max_chars = args.get("max_output_chars", DEFAULT_OUTPUT_PREVIEW_CHARS)
        if self.default_agent is None and force:
            raise PermissionError("共享 MCP 会话未锁定身份，禁止执行 force 重跑；请使用绑定 --agent 的独占会话或本机 CLI collab run --force")
        caller, is_locked = self._resolve_caller(args, "agent")
        _, target_msg = schema.find_message(self.root, msg_id)
        if target_msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以执行")
        self._require_message_access(
            target_msg,
            caller,
            is_locked,
            initiator_only=force,
            action="重跑" if force else "执行",
        )
        if not is_locked and target_msg.get("status") not in (None, "", "open", "pending"):
            raise PermissionError("共享 MCP 会话仅允许触发默认项目中的首次待执行工单")
        message = runners.run_saved(self.root, msg_id, force=force, no_feedback=no_feedback)
        out_path = message.get("call", {}).get("output_path")
        preview = _read_safe_output(self.root, out_path, limit=max_chars)
        stderr_tail = ""
        if message.get("stderr_tail") and message.get("status") != "done":
            stderr_tail, _ = redact_multiline(str(message["stderr_tail"]), limit=2_000)
        data = {
            "id": message["id"],
            "status": message.get("status"),
            "exit_code": message.get("exit_code"),
            "output_path": out_path,
            "stderr_tail": stderr_tail,
            "output_preview": preview,
        }
        lines = [f"{message.get('status')} exit={message.get('exit_code')} {out_path or ''}"]
        if preview.get("available") and preview.get("text"):
            lines.append("")
            lines.append(str(preview["text"]))
        elif stderr_tail:
            lines.append("")
            lines.append(stderr_tail)
        return _tool_ok("\n".join(lines), data)

    def _tool_cancel(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.default_agent is None:
            raise PermissionError("共享 MCP 会话未锁定身份，禁止中止任务；请使用绑定 --agent 的独占会话、浮层「中止」按钮或本机 CLI collab cancel")
        msg_id = _require_str(args, "id")
        caller, is_locked = self._resolve_caller(args, "agent")
        _, target_msg = schema.find_message(self.root, msg_id)
        self._require_message_access(target_msg, caller, is_locked, action="中止")
        reason = _optional_str(args, "reason") or ""
        message = runners.cancel_call(self.root, msg_id, reason)
        data = {"id": message["id"], "status": message.get("status")}
        return _tool_ok(f"{message.get('status')} {message['id']}", data)

    def _tool_api_chat(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.default_agent is not None:
            self._require_registered_agent(self.default_agent, require_enabled=True)
        model = _require_str(args, "model")
        prompt = _require_str(args, "prompt")
        timeout_sec = args.get("timeout_sec", DEFAULT_API_TIMEOUT_SEC)
        reply = runners._complete_api(model, prompt, timeout_sec, root=self.root)
        redacted, _ = redact_multiline(reply, limit=MAX_OUTPUT_PREVIEW_CHARS)
        return _tool_ok(redacted, {"model": model, "text": redacted})

    def call_tool(self, name: str, arguments: Any) -> dict[str, Any]:
        try:
            handler = self._handlers.get(name)
            if handler is None:
                raise ValueError(f"未知 MCP 工具：{name}")
            if not isinstance(arguments, dict):
                raise ValueError("tools/call 的 arguments 必须是 JSON 对象")
            _validate_tool_args(arguments, self._input_schemas[name])
            return _redact_obj(handler(arguments))
        except Exception as exc:
            try:
                return _redact_obj(_tool_err(str(exc) or "MCP 工具执行失败"))
            except Exception:
                return _tool_err("MCP 工具执行失败")

    def handle_request(self, msg: Any) -> dict[str, Any] | None:
        req_id = msg.get("id") if isinstance(msg, dict) else None
        if not _valid_id(req_id):
            return _rpc_error(None, -32600, "无效的 JSON-RPC id")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(req_id, -32600, "请求必须是合法的 JSON-RPC 2.0 对象")

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(req_id, -32600, "缺少 method 字段")

        # 通知没有 id：静默处理且绝不返回响应
        if "id" not in msg:
            return None

        params_dict = msg.get("params", {})
        if not isinstance(params_dict, dict):
            return _rpc_error(req_id, -32602, "params 必须是 JSON 对象")

        if method == "initialize":
            client_proto = params_dict.get("protocolVersion")
            negotiated = (
                client_proto
                if isinstance(client_proto, str) and client_proto in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": self._instructions(),
                },
            )
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": self.tool_definitions()})
        if method == "tools/call":
            tool_name = params_dict.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _rpc_error(req_id, -32602, "tools/call 缺少 name 参数")
            return _rpc_result(req_id, self.call_tool(tool_name.strip(), params_dict.get("arguments", {})))

        return _rpc_error(req_id, -32601, "不支持的 JSON-RPC 方法")

    def serve_stdio(self, stdin: io.BufferedIOBase | None = None, stdout: io.BufferedIOBase | None = None) -> int:
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer
        write_lock = threading.Lock()

        def send(response: dict[str, Any], mode: str) -> None:
            with write_lock:
                write_message(out_stream, response, mode=mode)

        def respond(msg: Any, mode: str) -> None:
            try:
                response = self.handle_request(msg)
            except Exception:
                if isinstance(msg, dict) and "id" not in msg:
                    return
                req_id = msg.get("id") if isinstance(msg, dict) else None
                response = _rpc_error(req_id if _valid_id(req_id) else None, -32603, "JSON-RPC 请求处理失败")
            if response is not None:
                send(response, mode)

        with contextlib.ExitStack() as session:
            # The CLI owns this process. Keep downstream schema path checks and
            # child runners on the explicit workspace throughout the session.
            if stdin is None and stdout is None:
                prior_root = os.environ.get("COLLAB_ROOT")
                if prior_root is None:
                    session.callback(os.environ.pop, "COLLAB_ROOT", None)
                else:
                    session.callback(os.environ.__setitem__, "COLLAB_ROOT", prior_root)
                os.environ["COLLAB_ROOT"] = str(self.root)
            # Per-call stdout redirects would race between workers.
            session.enter_context(contextlib.redirect_stdout(sys.stderr))
            executor = ThreadPoolExecutor(max_workers=4)
            try:
                while True:
                    try:
                        msg, mode = read_message(in_stream)
                    except RpcFrameError as exc:
                        send(_rpc_error(None, exc.code, exc.message), exc.mode)
                        if exc.fatal:
                            break
                        continue
                    if msg is _EOF:
                        break
                    params = msg.get("params") if isinstance(msg, dict) else None
                    name = params.get("name") if isinstance(params, dict) else None
                    if (isinstance(name, str) and name.strip() in _BACKGROUND_TOOLS
                            and msg.get("method") == "tools/call" and "id" in msg):
                        executor.submit(respond, msg, mode)
                    else:
                        respond(msg, mode)
            finally:
                executor.shutdown(wait=True)
        return 0
