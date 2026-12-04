"""纯标准库本地 stdio MCP 服务（collab mcp）。

通过标准输入/输出提供 JSON-RPC 2.0 MCP 工具，支持 NDJSON 与 Content-Length 两种帧格式：
- 让接入的 Agent 在新会话开箱即用，自动获知协作目录、自身身份（--agent）与团队通道；
- 在服务内部统一执行路径、权限、脱敏与可用性校验，不暴露外部 API 私密凭据。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

from collab import adapters, availability, helper_models, mail, projects, registry, runners, schema

SERVER_NAME = "collab"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_RPC_BYTES = 2 * 1024 * 1024
DEFAULT_OUTPUT_PREVIEW_CHARS = 8_000
MAX_OUTPUT_PREVIEW_CHARS = 32_000
DEFAULT_LIST_LIMIT = 30
MAX_LIST_LIMIT = 100
DEFAULT_API_TIMEOUT_SEC = 120
MAX_API_TIMEOUT_SEC = 600

_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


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
    cleaned = text or ""
    for env_k, env_v in os.environ.items():
        if env_k.upper().endswith(runners._SECRET_ENV_SUFFIXES) and isinstance(env_v, str) and len(env_v) >= 8:
            if env_v in cleaned:
                cleaned = cleaned.replace(env_v, "***")
    cleaned = runners._URL_AUTH_RE.sub(r"\1***:***@", cleaned)
    cleaned = runners._BEARER_RE.sub(r"\1***", cleaned)
    cleaned = runners._KV_SECRET_RE.sub(r"\1***", cleaned)
    cleaned = runners._OPENAI_KEY_RE.sub("sk-***", cleaned)
    cleaned = runners._GOOGLE_KEY_RE.sub("AIza***", cleaned)
    cleaned = runners._GH_TOKEN_RE.sub("gh_***", cleaned)
    cleaned = runners._AWS_KEY_RE.sub("AKIA***", cleaned)
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    if limit > 0 and len(cleaned) > limit:
        return cleaned[:limit].rstrip() + "\n...[truncated]", True
    return cleaned, False


def _read_safe_output(root: Path, raw_path: Any, *, limit: int = DEFAULT_OUTPUT_PREVIEW_CHARS) -> dict[str, Any]:
    """安全预览协作目录内的常规文本输出；符号链接、二进制或目录外路径一律拒绝预览。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"available": False, "reason": "missing_path"}
    path = Path(raw_path.strip()).expanduser()
    if path.is_symlink():
        return {"available": False, "path": str(path), "reason": "symlink_blocked"}
    if not path.is_file():
        return {"available": False, "path": str(path), "reason": "not_found"}
    resolved_root = root.resolve()
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return {"available": False, "path": str(path), "reason": "outside_workspace"}

    byte_cap = max(1024, limit * 4 + 64)
    try:
        with registry.public_file(resolved, "rb") as stream:
            raw = stream.read(byte_cap + 1)
    except OSError as exc:
        return {"available": False, "path": str(path), "reason": f"read_error:{exc}"}
    if b"\x00" in raw[:512]:
        return {"available": False, "path": str(path), "reason": "binary_file"}
    text = raw[:byte_cap].decode("utf-8", errors="replace")
    redacted, text_truncated = redact_multiline(text, limit=limit)
    return {
        "available": True,
        "path": str(path),
        "text": redacted,
        "truncated": bool(text_truncated or len(raw) > byte_cap),
    }


def _clamp_int(value: Any, *, default: int, minimum: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是整数")
    return max(minimum, min(maximum, value))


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


def read_message(stream: io.BufferedIOBase) -> tuple[Any, str]:
    """从二进制流读取一帧 JSON-RPC 消息，自动识别 NDJSON 与 Content-Length 帧。"""
    while True:
        first_line = stream.readline(MAX_RPC_BYTES + 1)
        if not first_line:
            return None, "ndjson"
        if len(first_line) > MAX_RPC_BYTES:
            raise RpcFrameError(-32600, "请求帧超过最大字节限制")
        stripped = first_line.strip()
        if stripped:
            break

    if stripped.startswith((b"{", b"[")) or b":" not in stripped:
        try:
            return json.loads(stripped.decode("utf-8")), "ndjson"
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RpcFrameError(-32700, f"无效的 JSON 负载：{exc}") from None

    headers: dict[str, str] = {}
    line = first_line
    while True:
        decoded = line.decode("ascii", errors="replace").strip()
        if not decoded:
            break
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        line = stream.readline(4096)
        if not line:
            raise RpcFrameError(-32700, "Content-Length 头部未完整结束", mode="content-length", fatal=True)
        if line in (b"\r\n", b"\n"):
            break

    raw_len = headers.get("content-length")
    if raw_len is None or not raw_len.isdigit():
        raise RpcFrameError(-32600, "缺少合法的 Content-Length 头", mode="content-length", fatal=True)
    length = int(raw_len)
    if length <= 0 or length > MAX_RPC_BYTES:
        raise RpcFrameError(-32600, "Content-Length 超出允许范围", mode="content-length", fatal=True)

    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            raise RpcFrameError(-32700, "消息体提前遇到 EOF", mode="content-length", fatal=True)
        chunks.append(piece)
        remaining -= len(piece)
    try:
        return json.loads(b"".join(chunks).decode("utf-8")), "content-length"
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RpcFrameError(-32700, f"无效的 JSON 负载：{exc}", mode="content-length") from None


def write_message(stream: io.BufferedIOBase, payload: dict[str, Any], *, mode: str = "ndjson") -> None:
    """按匹配的帧格式向二进制输出流写入单条 JSON-RPC 响应并立即 flush。"""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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
        identity = (
            f"Your registered Collab agent identity in this session is '{self.default_agent}' "
            f"(used automatically as default sender/viewer when omitted). "
            if self.default_agent
            else "Pass your agent id or call collab_guide first to inspect registered collaborators. "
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
                    "Read a compressed, thread-folded project timeline from an agent's perspective; "
                    "pass load=[message_ids] to expand full bodies and safe workspace excerpts."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "default": projects.DEFAULT_ID},
                        "agent": {"type": "string", "description": "Viewer agent id (defaults to configured --agent)."},
                        "load": {"type": "array", "items": {"type": "string"}, "description": "Message IDs to expand."},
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
                "description": "List inbox messages across or within a project, filtered by recipient/sender/kind/status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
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
                "description": "Inspect full envelope metadata for a message ID, optionally previewing workspace-local output safely.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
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
                    "Inline prompt/body is written to a managed project artifact automatically."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "cli": {"type": "string", "description": "Runnable CLI/channel (e.g. codex, cursor-cli, agy, api, or custom runner)."},
                        "subject": {"type": "string"},
                        "prompt": {"type": "string", "description": "Primary task instructions written to managed input.md."},
                        "body": {"type": "string", "description": "Optional supplementary notes."},
                        "sender": {"type": "string", "description": "Sender agent id (defaults to configured --agent)."},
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
                        "sender": {"type": "string"},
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
                        "sender": {"type": "string"},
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
                "description": "Execute a saved call message safely (single concurrency per message) and return redacted output preview.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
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
                "description": "Cancel a pending or running call message safely.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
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

    def _resolve_sender(self, args: dict[str, Any], key: str = "sender") -> str:
        sender = _optional_str(args, key) or self.default_agent
        if not sender:
            raise ValueError(f"缺少 {key}（请在参数中指定，或在启动 collab mcp 时传入 --agent）")
        return sender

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
            lines.insert(0, f"当前 MCP 会话默认身份: {self.default_agent}")
        if models_public:
            lines.append("")
            lines.append("已配置外部 API 模型别名 (api_models):")
            for row in models_public:
                lines.append(f"  - {row['alias']} -> {row['model_id']} ({row['base_url']}, key={row['key_ref']})")
        return _tool_ok("\n".join(lines), guide)

    def _tool_context(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _optional_str(args, "project") or projects.DEFAULT_ID
        agent = self._resolve_sender(args, "agent")
        load_ids = _optional_str_list(args, "load")
        limit = _clamp_int(
            args.get("limit"),
            default=mail.DEFAULT_LIMIT,
            minimum=1,
            maximum=mail.MAX_LIMIT,
            label="limit",
        )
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
        limit = _clamp_int(
            args.get("limit"),
            default=DEFAULT_LIST_LIMIT,
            minimum=1,
            maximum=MAX_LIST_LIMIT,
            label="limit",
        )
        rows = schema.list_messages(
            self.root,
            to=_optional_str(args, "to"),
            sender=_optional_str(args, "sender"),
            kind=_optional_str(args, "kind"),
            status=_optional_str(args, "status"),
            project=_optional_str(args, "project"),
        )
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
        include_output = _optional_bool(args, "include_output", default=False)
        max_chars = _clamp_int(
            args.get("max_output_chars"),
            default=DEFAULT_OUTPUT_PREVIEW_CHARS,
            minimum=200,
            maximum=MAX_OUTPUT_PREVIEW_CHARS,
            label="max_output_chars",
        )
        path, message = schema.find_message(self.root, msg_id)
        data: dict[str, Any] = {"path": str(path), "message": message}
        if include_output:
            out_path = None
            if message.get("kind") == "call" and isinstance(message.get("call"), dict):
                out_path = message["call"].get("output_path")
            elif message.get("kind") == "report" and isinstance(message.get("report"), dict):
                out_path = message["report"].get("output_path")
            if out_path is not None:
                data["output_preview"] = _read_safe_output(self.root, out_path, limit=max_chars)
        return _tool_ok(json.dumps(data, ensure_ascii=False, indent=2), data)

    def _tool_post_call(self, args: dict[str, Any]) -> dict[str, Any]:
        sender = self._resolve_sender(args)
        to = _require_str(args, "to")
        cli = _require_str(args, "cli")
        subject = _require_str(args, "subject")
        valid_clis = adapters.all_runnable_clis(self.root)
        if cli not in valid_clis:
            raise ValueError(f"不支持的 cli：{cli}；可用：{', '.join(valid_clis)}")

        prompt = args.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("prompt 必须是字符串")
        body = _optional_str(args, "body") or ""
        force = _optional_bool(args, "force", default=False)
        timeout_sec = _clamp_int(
            args.get("timeout_sec"),
            default=schema.DEFAULT_TIMEOUT,
            minimum=schema.TIMEOUT_MIN,
            maximum=schema.TIMEOUT_MAX,
            label="timeout_sec",
        )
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
        project = _optional_str(args, "project")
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
        sender = self._resolve_sender(args)
        to = _require_str(args, "to")
        target_id = _require_str(args, "target_id")
        subject = _require_str(args, "subject")
        comment = _require_str(args, "comment")
        force = _optional_bool(args, "force", default=False)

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
        project = _optional_str(args, "project")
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
        max_chars = _clamp_int(
            args.get("max_output_chars"),
            default=DEFAULT_OUTPUT_PREVIEW_CHARS,
            minimum=200,
            maximum=MAX_OUTPUT_PREVIEW_CHARS,
            label="max_output_chars",
        )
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
        msg_id = _require_str(args, "id")
        reason = _optional_str(args, "reason") or ""
        message = runners.cancel_call(self.root, msg_id, reason)
        data = {"id": message["id"], "status": message.get("status")}
        return _tool_ok(f"{message.get('status')} {message['id']}", data)

    def _tool_api_chat(self, args: dict[str, Any]) -> dict[str, Any]:
        model = _require_str(args, "model")
        prompt = _require_str(args, "prompt")
        timeout_sec = _clamp_int(
            args.get("timeout_sec"),
            default=DEFAULT_API_TIMEOUT_SEC,
            minimum=5,
            maximum=MAX_API_TIMEOUT_SEC,
            label="timeout_sec",
        )
        reply = runners._complete_api(model, prompt, timeout_sec, root=self.root)
        redacted, _ = redact_multiline(reply, limit=MAX_OUTPUT_PREVIEW_CHARS)
        return _tool_ok(redacted, {"model": model, "text": redacted})

    def call_tool(self, name: str, arguments: Any) -> dict[str, Any]:
        handler = self._handlers.get(name)
        if handler is None:
            return _tool_err(f"未知 MCP 工具：{name}")
        if arguments is None:
            args: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            return _tool_err("tools/call 的 arguments 必须是 JSON 对象")

        try:
            with contextlib.redirect_stdout(sys.stderr):
                return handler(args)
        except (ValueError, RuntimeError, OSError, FileNotFoundError) as exc:
            return _tool_err(str(exc))

    def handle_request(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return _rpc_error(req_id, -32600, "请求必须是合法的 JSON-RPC 2.0 对象")

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _rpc_error(msg.get("id"), -32600, "缺少 method 字段")

        # 通知没有 id：静默处理且绝不返回响应
        if "id" not in msg:
            return None

        req_id = msg["id"]
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "params 必须是 JSON 对象")
        params_dict = params or {}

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
            return _rpc_result(req_id, self.call_tool(tool_name.strip(), params_dict.get("arguments")))

        return _rpc_error(req_id, -32601, f"不支持的方法：{method}")

    def serve_stdio(self, stdin: io.BufferedIOBase | None = None, stdout: io.BufferedIOBase | None = None) -> int:
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer
        last_mode = "ndjson"
        while True:
            try:
                msg, mode = read_message(in_stream)
                if mode:
                    last_mode = mode
            except RpcFrameError as exc:
                last_mode = exc.mode or last_mode
                write_message(out_stream, _rpc_error(None, exc.code, exc.message), mode=last_mode)
                if exc.fatal:
                    return 0
                continue
            if msg is None:
                return 0
            response = self.handle_request(msg)
            if response is not None:
                write_message(out_stream, response, mode=last_mode)
