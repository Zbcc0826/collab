"""纯标准库本地 stdio MCP 服务（collab mcp）。

通过标准输入/输出提供 JSON-RPC 2.0 MCP 工具，支持 NDJSON 与 Content-Length 两种帧格式：
- 让接入的 Agent 在新会话开箱即用，自动获知协作目录、自身身份（--agent）与团队通道；
- 在服务内部统一执行路径、权限、脱敏与可用性校验，不暴露外部 API 私密凭据。
"""

from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass, field
import errno
import io
import json
import math
import os
import queue
import re
import signal
import stat
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Sequence

from collab import __version__, adapters, availability, helper_models, mail, projects, registry, runners, schema

SERVER_NAME = "collab"
SERVER_VERSION = __version__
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
_VISIBILITY_SCHEMA = {
    "type": "string",
    "enum": list(schema.VISIBILITIES),
    "description": (
        "Read visibility within the project: 'project' (default for new messages, all project collaborators may read) "
        "or 'participants' (from/to only; non-participants see a redacted status placeholder). "
        "Child messages inherit 'participants' and cannot widen it."
    ),
}
DEFAULT_API_TIMEOUT_SEC = 120
MAX_API_TIMEOUT_SEC = 600
DEFAULT_WAIT_SEC = 120.0
MAX_WAIT_SEC = 600.0
_WAIT_POLL_INTERVAL_SEC = 0.05
_WAIT_RESPONSE_MARGIN_SEC = 0.05
_PROGRESS_INTERVAL_SEC = 1.0
_MAX_GUIDE_PENDING_PICKUPS = 5
_MAX_GUIDE_RECENT_DELIVERIES = 5
_DEFAULT_PICKUP_LIST_LIMIT = 20
_MAX_PICKUP_LIST_LIMIT = 100
_MAX_OFFSET_CHARS = 10_000_000
_WRITER_QUEUE_MAX = 64

_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_HEADER_RE = re.compile(rb"^[A-Za-z][A-Za-z0-9-]*[ \t]*:")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_EOF = object()
_WRITER_STOP = object()
_WAIT_TOOLS = ("collab_run", "collab_wait")
_API_TOOLS = ("collab_api_chat",)
_BACKGROUND_TOOLS = _WAIT_TOOLS + _API_TOOLS
CANCEL_WAIT_NOTE = (
    "客户端取消等待 ≠ 中止任务；如需强制中止后台执行请调用 collab_cancel(id, run_id) 或点击浮层「中止」按钮。"
)
PICKUP_NOTE = (
    "先用 collab_pickup(id=...) 读完并核对交付成果（有多轮时指定 run_id）。读取后状态仍为「待查收」。"
    "核对无误后，发起方需在锁定会话显式调用 "
    "collab_pickup(id=..., run_id=..., snapshot_id=..., ack=True)，标记该轮「已查收」。"
)
# MCP context 文本通道中项目记忆摘要的字数上限（structuredContent 仍保留完整 query 结果）
_MEMORY_CONTEXT_TEXT_MAX_CHARS = 4_000


def compose_call_prompt_with_memory(
    root: Path,
    *,
    project: str,
    agent: str,
    prompt: str | None,
    body: str,
    memory_refs: Sequence[str] | None,
    has_external_input: bool,
) -> str | None:
    """把已确认决定快照内联进派单 prompt；与外部 input 文件互斥。

    调用方须先传入 schema.resolve_call_project 得到的实际项目 ID。
    无 memory_refs 时原样返回 prompt（可为 None）。有 refs 时直接 memory.brief
   （不经 query 再解析），在派单当下固化文本到托管 input.md。
    """
    refs = [item.strip() for item in (memory_refs or ()) if isinstance(item, str) and item.strip()]
    if not refs:
        return prompt
    if has_external_input:
        raise ValueError(
            "memory refs 需要随内联正文自动附加决定快照，不能与外部 input 文件同时使用；"
            "请改用内联 prompt / body（CLI: --prompt 或 --body）"
        )
    from collab import memory

    base = prompt if (isinstance(prompt, str) and prompt.strip()) else (body or "")
    if not str(base).strip():
        raise ValueError("携带 memory refs 派单时必须提供内联 prompt 或 body")
    brief = memory.brief(root, project, agent, refs)
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("memory.brief 未返回可用的决定快照文本")
    composed = str(base).rstrip() + "\n\n" + brief.strip()
    return composed if composed.endswith("\n") else composed + "\n"


def format_memory_context_text(memory_payload: Any, *, max_chars: int = _MEMORY_CONTEXT_TEXT_MAX_CHARS) -> str:
    """把 memory.query 结果收成有界可读文本，供只消费 content[].text 的客户端。"""
    if not isinstance(memory_payload, dict):
        return ""
    max_chars = max(256, int(max_chars))

    def _one_line(item: dict[str, Any]) -> str:
        kind = str(item.get("kind") or ("message" if item.get("is_message") else "record"))
        status = str(item.get("status") or "").strip()
        ident = str(item.get("id") or "")
        body = str(item.get("text") or "").replace("\n", " ").strip()
        head = f"- {kind}"
        if status:
            head += f" {status}"
        if ident:
            head += f" {ident}"
        if body:
            head += f": {body}"
        return head

    lines: list[str] = []
    if "items" in memory_payload:
        items = memory_payload.get("items") or []
        if not isinstance(items, list):
            items = []
        total = memory_payload.get("total", len(items))
        project = memory_payload.get("project") or ""
        header = f"[项目记忆] project={project} total={total} showing={len(items)}"
        lines.append(header)
        for item in items:
            if isinstance(item, dict):
                lines.append(_one_line(item))
    else:
        # ref 展开：单条记录
        lines.append("[项目记忆] " + _one_line(memory_payload).lstrip("- ").strip())

    text = "\n".join(lines).strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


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
            lower, upper = rule.get("minimum"), rule.get("maximum")
            if lower is not None and upper is not None:
                if not lower <= value <= upper:
                    raise ValueError(f"{key} 必须在 [{lower}, {upper}] 范围内")
            elif lower is not None and value < lower:
                raise ValueError(f"{key} 不能小于 {lower}")
            elif upper is not None and value > upper:
                raise ValueError(f"{key} 不能大于 {upper}")
        elif kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} 必须是数字")
            num = float(value)
            if not math.isfinite(num):
                raise ValueError(f"{key} 必须是有限数字")
            if not float(rule["minimum"]) <= num <= float(rule["maximum"]):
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


def _tool_err(message: str, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }
    if structured is not None:
        out["structuredContent"] = structured
    return out


def parse_wait_sec_value(raw: Any, label: str) -> float:
    """解析并校验非负有限等待秒数。"""
    if isinstance(raw, bool):
        raise ValueError(f"{label} 必须是数字")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"{label} 不能为空")
        try:
            value = float(cleaned)
        except ValueError:
            raise ValueError(f"{label} 必须是数字") from None
    else:
        raise ValueError(f"{label} 必须是数字")
    if not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数字")
    if value < 0 or value > float(schema.TIMEOUT_MAX):
        raise ValueError(f"{label} 必须在 [0, {schema.TIMEOUT_MAX}] 秒范围内")
    return value


def validate_wait_budget(default_wait_sec: int | float, max_wait_sec: int | float) -> tuple[float, float]:
    """严格校验 default_wait_sec 与 max_wait_sec，非法直接报错，绝不静默裁剪。"""
    default_val = parse_wait_sec_value(default_wait_sec, "default_wait_sec")
    max_val = parse_wait_sec_value(max_wait_sec, "max_wait_sec")
    if default_val > max_val:
        raise ValueError(
            f"default_wait_sec ({default_val:g}) 不能大于 max_wait_sec ({max_val:g})"
        )
    return default_val, max_val


def resolve_wait_budget_from_env(
    *,
    default_wait_sec: Any = None,
    max_wait_sec: Any = None,
) -> tuple[float, float]:
    """按 CLI > 环境变量 > 内置默认解析并校验等待预算。"""
    raw_default = default_wait_sec
    if raw_default is None:
        env_def = os.environ.get("COLLAB_MCP_DEFAULT_WAIT_SEC")
        if env_def is not None and env_def.strip():
            raw_default = env_def.strip()
        elif env_def is not None:
            raise ValueError("COLLAB_MCP_DEFAULT_WAIT_SEC 不能为空")
        else:
            raw_default = DEFAULT_WAIT_SEC

    raw_max = max_wait_sec
    if raw_max is None:
        env_max = os.environ.get("COLLAB_MCP_MAX_WAIT_SEC")
        if env_max is not None and env_max.strip():
            raw_max = env_max.strip()
        elif env_max is not None:
            raise ValueError("COLLAB_MCP_MAX_WAIT_SEC 不能为空")
        else:
            raw_max = MAX_WAIT_SEC

    return validate_wait_budget(
        parse_wait_sec_value(raw_default, "default_wait_sec"),
        parse_wait_sec_value(raw_max, "max_wait_sec"),
    )


def _encode_pickup_cursor(key: tuple[str, str, str]) -> str:
    payload = json.dumps({"t": key[0], "i": key[1], "r": key[2]}, ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_pickup_cursor(cursor: str) -> tuple[str, str, str]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValueError("无效的 cursor")
    try:
        raw = base64.urlsafe_b64decode(cursor.strip().encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ValueError("无效的 cursor") from None
    if not isinstance(obj, dict) or not all(isinstance(obj.get(k), str) for k in ("t", "i", "r")):
        raise ValueError("无效的 cursor")
    return (obj["t"], obj["i"], obj["r"])


def format_run_brief(
    message: dict[str, Any],
    run: dict[str, Any] | None,
    *,
    viewer: str | None = None,
    is_locked: bool = False,
    accept_reviews: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """格式化单轮交付摘要记录（兼容受管轮次与历史非受管终态工单）。"""
    proj_id = projects.project_of(message)
    delivery_state = schema.project_delivery_state(message, run, accept_reviews=accept_reviews)
    if run is not None:
        status = str(run.get("status") or message.get("status") or "")
        started_at = run.get("started_at") or message.get("started_at")
        finished_at = run.get("finished_at") or message.get("finished_at")
        exit_code = run.get("exit_code")
        if exit_code is None and status == message.get("status"):
            exit_code = message.get("exit_code")
        run_id = run.get("run_id")
        snapshot_id = run.get("snapshot_id")
        summary = str(run.get("summary") or "")
        artifact_available = bool(run.get("artifact_available"))
        artifact_bytes = int(run.get("artifact_bytes") or 0)
        artifact_path = run.get("artifact_path")
        snapshot_chars = int(run.get("snapshot_chars") or 0)
        report_id = run.get("report_id")
        report_delivery_state = run.get("report_delivery_state")
        runner_log_path = run.get("runner_log_path")
        acked_at = run.get("acked_at")
        acked_by = run.get("acked_by")
        if not acked_at:
            runs = schema.get_call_runs(message)
            if runs and run_id == runs[-1].get("run_id"):
                acked_at = message.get("followup_acked_at")
                acked_by = message.get("followup_acked_by")
    else:
        status = str(message.get("status") or "")
        started_at = message.get("started_at")
        finished_at = message.get("finished_at")
        exit_code = message.get("exit_code")
        run_id = None
        snapshot_id = None
        call_block = message.get("call") if isinstance(message.get("call"), dict) else {}
        summary = ""
        artifact_available = bool(call_block.get("output_path"))
        artifact_bytes = 0
        artifact_path = call_block.get("output_path")
        snapshot_chars = 0
        report_id = None
        report_delivery_state = None
        runner_log_path = None
        acked_at = message.get("followup_acked_at")
        acked_by = message.get("followup_acked_by")

    item: dict[str, Any] = {
        "id": str(message.get("id") or ""),
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "project": proj_id,
        "subject": str(message.get("subject") or ""),
        "from": str(message.get("from") or ""),
        "to": str(message.get("to") or ""),
        "status": status,
        "delivery_state": delivery_state,
        "delivery_label": schema.DELIVERY_STATE_LABELS.get(delivery_state, ""),
        "exit_code": exit_code,
        "duration_sec": runners._calc_duration_sec(started_at, finished_at),
        "started_at": started_at,
        "finished_at": finished_at,
        "summary": runners._redact_summary(summary) if summary else "",
        "artifact_available": artifact_available,
        "artifact_bytes": artifact_bytes,
        "artifact_path": artifact_path,
        "snapshot_chars": snapshot_chars,
        "report_id": report_id,
        "report_delivery_state": report_delivery_state,
        "runner_log_path": runner_log_path,
        "acked_at": acked_at,
        "acked_by": acked_by,
    }
    if viewer is not None:
        if message.get("from") == viewer:
            item["role"] = "initiator"
        elif message.get("to") == viewer:
            item["role"] = "recipient"
        else:
            item["role"] = "observer"
        item["can_ack"] = bool(
            is_locked
            and message.get("from") == viewer
            and delivery_state == "awaiting_pickup"
        )
    return item


def collect_delivery_views(
    root: Path,
    *,
    caller: str | None = None,
    is_locked: bool = False,
    allowed_projects: set[str] | None = None,
    participant_only: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """收集可见范围内的待查收、后台运行中及最近交付轮次。"""
    messages = schema.list_messages(root)
    accept_reviews = schema.initiator_accepts_by_call(messages)
    pending_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    active_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    recent_rows: list[tuple[tuple[str, str, str], dict[str, Any]]] = []

    for msg in messages:
        if msg.get("kind") != "call":
            continue
        proj_id = projects.project_of(msg)
        if allowed_projects is not None and proj_id not in allowed_projects:
            continue
        if participant_only and caller is not None and caller not in (msg.get("from"), msg.get("to")):
            continue
        msg_id = str(msg.get("id") or "")
        runs = schema.get_call_runs(msg)
        managed_runs = [row for row in runs if row.get("managed")]
        if managed_runs:
            for run in managed_runs:
                is_latest = run is managed_runs[-1]
                brief = format_run_brief(
                    msg, run, viewer=caller, is_locked=is_locked, accept_reviews=accept_reviews.get(msg_id, ()),
                )
                state = brief["delivery_state"]
                if state in ("awaiting_pickup", "picked_up"):
                    key = (
                        str(run.get("finished_at") or msg.get("finished_at") or msg.get("created_at") or ""),
                        msg_id,
                        str(run.get("run_id") or ""),
                    )
                    if (is_latest or "plan" in (msg.get("call") or {})) and state == "awaiting_pickup":
                        pending_rows.append((key, brief))
                    recent_rows.append((key, brief))
                elif is_latest and state == "running_async":
                    key = (
                        str(run.get("started_at") or run.get("created_at") or msg.get("created_at") or ""),
                        msg_id,
                        str(run.get("run_id") or ""),
                    )
                    active_rows.append((key, brief))
                elif run.get("status") in schema.TERMINAL_STATUSES:
                    key = (
                        str(run.get("finished_at") or msg.get("finished_at") or msg.get("created_at") or ""),
                        msg_id,
                        str(run.get("run_id") or ""),
                    )
                    recent_rows.append((key, brief))
        elif msg.get("status") in schema.TERMINAL_STATUSES:
            brief = format_run_brief(msg, None, viewer=caller, is_locked=is_locked)
            key = (
                str(msg.get("finished_at") or msg.get("created_at") or ""),
                msg_id,
                "",
            )
            recent_rows.append((key, brief))

    pending_rows.sort(key=lambda pair: pair[0], reverse=True)
    active_rows.sort(key=lambda pair: pair[0], reverse=True)
    recent_rows.sort(key=lambda pair: pair[0], reverse=True)
    return {
        "pending_pickups": [item for _, item in pending_rows],
        "active_runs": [item for _, item in active_rows],
        "recent_deliveries": [item for _, item in recent_rows],
    }


def _pickup_key(item: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(item.get("finished_at") or ""),
        str(item.get("id") or ""),
        str(item.get("run_id") or ""),
    )


def paginate_pending_pickups(
    items: list[dict[str, Any]],
    *,
    cursor: str | None = None,
    limit: int = _DEFAULT_PICKUP_LIST_LIMIT,
) -> dict[str, Any]:
    """按 (finished_at, id, run_id) 降序键集游标分页，避免翻页中确认前页导致漂移。"""
    if cursor is not None:
        after_key = _decode_pickup_cursor(cursor)
        remaining = [row for row in items if _pickup_key(row) < after_key]
    else:
        remaining = list(items)
    page = remaining[:limit]
    has_more = len(remaining) > limit
    next_cursor = _encode_pickup_cursor(_pickup_key(page[-1])) if has_more and page else None
    return {
        "items": page,
        "total": len(items),
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def _collect_related_feedback(
    root: Path,
    message: dict[str, Any],
    run_id: str | None,
    run_rec: dict[str, Any] | None,
    *,
    viewer: str | None,
) -> tuple[str, list[dict[str, Any]], int, list[dict[str, Any]]]:
    """提取关联回执摘要、可见评价与交付状态所需的发起方验收。"""
    msg_id = message["id"]
    proj_id = projects.project_of(message)
    report_summary = str((run_rec or {}).get("summary") or "")
    report_id = (run_rec or {}).get("report_id")
    reports = schema.list_messages(root, kind="report", project=proj_id)
    matched_reports = []
    for rep in reports:
        if viewer is not None and not schema.can_read_message(rep, viewer):
            continue
        blk = rep.get("report") if isinstance(rep.get("report"), dict) else {}
        if blk.get("target_id") != msg_id:
            continue
        if "plan" in (message.get("call") or {}) and (rep.get("id") != report_id or blk.get("run_id") != run_id):
            continue
        if run_id is not None and blk.get("run_id") not in (None, run_id) and rep.get("id") != report_id:
            continue
        matched_reports.append(rep)
    if matched_reports:
        preferred = [r for r in matched_reports if (r.get("report") or {}).get("run_id") == run_id or r.get("id") == report_id]
        chosen = preferred[-1] if preferred else matched_reports[-1]
        chosen_blk = chosen.get("report") if isinstance(chosen.get("report"), dict) else {}
        if isinstance(chosen_blk.get("summary"), str) and chosen_blk["summary"].strip():
            report_summary = chosen_blk["summary"]
    redacted_report_summary, _ = redact_multiline(report_summary, limit=1_000)

    reviews_all = [
        rev
        for rev in schema.list_messages(root, kind="review", project=proj_id)
        if isinstance(rev.get("review"), dict) and rev["review"].get("target_id") == msg_id
    ]
    accepts = schema.initiator_accepts_by_call([message, *reviews_all]).get(msg_id, [])
    reviews_visible = [rev for rev in reviews_all if viewer is None or schema.can_read_message(rev, viewer)]
    if "plan" in (message.get("call") or {}):
        from collab import decisions
        selected = decisions.by_run([message, *reviews_visible]).get((msg_id, run_id))
        reviews_visible = [selected] if selected else []
    compact_reviews: list[dict[str, Any]] = []
    for rev in reviews_visible[-5:]:
        rblk = rev.get("review") or {}
        comment_text, _ = redact_multiline(str(rblk.get("comment") or ""), limit=300)
        compact_reviews.append(
            {
                "id": rev.get("id"),
                "from": rev.get("from"),
                "to": rev.get("to"),
                "verdict": rblk.get("verdict"),
                "created_at": rev.get("created_at"),
                "subject": rev.get("subject"),
                "comment": comment_text,
            }
        )
    return redacted_report_summary, compact_reviews, len(reviews_visible), accepts


def format_pickup_detail_text(detail: dict[str, Any]) -> str:
    """将 build_pickup_detail 结果格式化为清晰文本（也是预算测算的文本视图）。"""
    status = detail.get("status") or "-"
    run_id = detail.get("run_id") or "-"
    snap_id = detail.get("snapshot_id") or "-"
    exit_code = detail.get("exit_code")
    lines = [
        f"[{detail.get('delivery_label') or detail.get('delivery_state') or status}] {detail.get('id')} (run={run_id}, snapshot={snap_id})",
        f"主题: {detail.get('subject') or ''} | {detail.get('from')} -> {detail.get('to')} | status={status} exit={exit_code}",
    ]
    if detail.get("report_summary"):
        lines.append(f"摘要: {detail['report_summary']}")
    if detail.get("delivery"):
        d = detail["delivery"]
        lines.append(f"交付 {d['delivery_id']} · {len(d['files'])} 个文件 · 清单 {d['manifest_digest']}")
        lines.append("本轮已独立留存。查收只标记已读，正式裁决由发起方在本机确认。")
    preview = detail.get("output_preview")
    if isinstance(preview, dict):
        if preview.get("available"):
            lines.append(
                f"产出片段: chars=[{preview.get('offset_chars', 0)}..{preview.get('next_offset', 0)}]/{preview.get('total_chars', 0)}"
                f" has_more={bool(preview.get('has_more'))}"
            )
            if preview.get("text"):
                lines.append("")
                lines.append(str(preview["text"]))
        elif preview.get("reason"):
            lines.append(f"产出不可预览: {preview['reason']}")
    if detail.get("runner_log_excerpt"):
        lines.append("")
        lines.append("runner.log:")
        lines.append(str(detail["runner_log_excerpt"]))
    if detail.get("can_ack"):
        lines.append("")
        lines.append(
            f"提示: 确认无误后请显式调用 collab_pickup(id={detail['id']!r}, run_id={run_id!r}, snapshot_id={snap_id!r}, ack=True) 标记已查收。"
        )
    lines.append(CANCEL_WAIT_NOTE)
    return "\n".join(lines)


def build_pickup_detail(
    root: Path,
    message: dict[str, Any],
    *,
    run_id: str | None = None,
    snapshot_id: str | None = None,
    include_output: bool = True,
    offset_chars: int = 0,
    max_output_chars: int = DEFAULT_OUTPUT_PREVIEW_CHARS,
    viewer: str | None = None,
    is_locked: bool = False,
    enforce_visibility: bool = False,
    max_response_bytes: int = MAX_RESPONSE_BYTES - 8192,
) -> dict[str, Any]:
    """读取并组装单轮只读交付详情，按编码字节数预留 JSON 响应预算，绝不截断结构化元字段。"""
    if type(offset_chars) is not int or offset_chars < 0:
        raise ValueError("offset_chars 必须是非负整数")
    if type(max_output_chars) is not int or max_output_chars < 1:
        raise ValueError("max_output_chars 必须是正整数")
    if run_id is not None:
        run_id = schema.validate_run_id(run_id)
    if snapshot_id is not None:
        snapshot_id = schema.validate_snapshot_id(snapshot_id)
    if offset_chars > 0 and (run_id is None or snapshot_id is None):
        raise ValueError("续页读取（offset_chars > 0）必须同时提供 run_id 与 snapshot_id")

    target_run = schema.get_run_record(message, run_id)
    if run_id is not None and target_run is None:
        raise ValueError(f"找不到轮次 {run_id}")

    actual_run_id = str(target_run["run_id"]) if target_run is not None else None
    actual_snap_id = target_run.get("snapshot_id") if target_run is not None else None
    if not include_output and snapshot_id is not None:
        if target_run is None or actual_snap_id != snapshot_id:
            raise runners.ExpectedRunMismatchError(
                "快照版本已过期或不匹配，请重新拉取当前轮次",
                run_id=actual_run_id,
            )

    call_block = message.get("call") if isinstance(message.get("call"), dict) else {}

    input_res = _read_safe_output(root, call_block.get("input_path"), limit=1_000)
    input_excerpt = str(input_res.get("text") or "") if input_res.get("available") else ""
    report_summary, compact_reviews, reviews_total, accept_reviews = _collect_related_feedback(
        root, message, actual_run_id, target_run,
        viewer=viewer if enforce_visibility else None,
    )
    brief = format_run_brief(message, target_run, viewer=viewer, is_locked=is_locked, accept_reviews=accept_reviews)

    runner_log_excerpt = ""
    if target_run is not None and target_run.get("runner_log_path") and target_run.get("status") != "done":
        try:
            raw_log = runners.read_runner_log(root, str(target_run["runner_log_path"]), max_bytes=8192)
            runner_log_excerpt, _ = redact_multiline(raw_log, limit=2_000)
        except (OSError, ValueError):
            runner_log_excerpt = ""

    output_preview: dict[str, Any] | None = None
    full_slice_text = ""
    if include_output:
        if target_run is not None:
            slc = runners.read_run_snapshot_slice(
                root,
                message,
                run_id=actual_run_id,
                snapshot_id=snapshot_id,
                offset_chars=offset_chars,
                max_chars=max_output_chars,
            )
            full_slice_text = str(slc.get("text") or "")
            output_preview = {
                "available": bool(slc["available"]),
                "run_id": slc["run_id"],
                "snapshot_id": slc["snapshot_id"],
                "path": target_run.get("snapshot_path") or target_run.get("artifact_path"),
                "text": full_slice_text,
                "total_chars": int(slc["total_chars"]),
                "offset_chars": int(slc["offset_chars"]),
                "next_offset": int(slc["next_offset"]),
                "has_more": bool(slc["has_more"]),
                "truncated": bool(slc["has_more"]),
            }
            if not slc["available"]:
                output_preview["reason"] = "artifact_unavailable"
        else:
            if offset_chars > 0:
                raise ValueError("历史未托管轮次不支持按 snapshot_id 续页切片")
            legacy = _read_safe_output(root, call_block.get("output_path"), limit=max_output_chars)
            full_slice_text = str(legacy.get("text") or "")
            output_preview = {
                **legacy,
                "run_id": None,
                "snapshot_id": None,
                "total_chars": len(full_slice_text),
                "offset_chars": 0,
                "next_offset": len(full_slice_text),
                "has_more": False,
            }

    detail: dict[str, Any] = {
        **brief,
        **({"plan": (target_run or {}).get("plan") or call_block["plan"]} if "plan" in call_block else {}),
        **({"delivery": target_run["delivery"]} if target_run and target_run.get("delivery") else {}),
        "acked": bool(brief.get("acked_at")) or brief["delivery_state"] == "picked_up",
        "input_excerpt": input_excerpt,
        "report_summary": report_summary,
        "reviews": compact_reviews,
        "reviews_total": reviews_total,
        "runner_log_excerpt": runner_log_excerpt,
        "output_preview": output_preview,
        "cancel_wait_note": CANCEL_WAIT_NOTE,
    }

    def _encoded_size(cand: dict[str, Any]) -> int:
        probe_text = format_pickup_detail_text(cand)
        return len(_encode_response(_rpc_result("probe", _tool_ok(probe_text, cand))))

    if _encoded_size(detail) > max_response_bytes:
        # 先按编码字节数对 output_preview 做码点二分收缩，保持 next_offset / has_more / snapshot_id 严格一致。
        if isinstance(output_preview, dict) and output_preview.get("available") and full_slice_text:
            orig_total = int(output_preview.get("total_chars") or len(full_slice_text))
            lo, hi = 0, len(full_slice_text)
            best = 0
            while lo <= hi:
                mid = (lo + hi) // 2
                cand_text = full_slice_text[:mid]
                output_preview["text"] = cand_text
                output_preview["next_offset"] = offset_chars + mid
                output_preview["has_more"] = (offset_chars + mid) < orig_total
                output_preview["truncated"] = output_preview["has_more"]
                if _encoded_size(detail) <= max_response_bytes:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            cand_text = full_slice_text[:best]
            output_preview["text"] = cand_text
            output_preview["next_offset"] = offset_chars + best
            output_preview["has_more"] = (offset_chars + best) < orig_total
            output_preview["truncated"] = output_preview["has_more"]
            if best < len(full_slice_text):
                output_preview["budget_clamped"] = True

        for shrink_key in ("runner_log_excerpt", "input_excerpt", "report_summary"):
            if _encoded_size(detail) <= max_response_bytes:
                break
            if isinstance(detail.get(shrink_key), str) and detail[shrink_key]:
                detail[shrink_key] = detail[shrink_key][:200]
                if _encoded_size(detail) > max_response_bytes:
                    detail[shrink_key] = ""

    return detail


def format_pickup_list_text(payload: dict[str, Any]) -> str:
    pending = payload.get("pending_pickups") or []
    active = payload.get("active_runs") or []
    lines = [
        f"待查收 ({payload.get('total_pending', len(pending))}):"
        + (f"（当前页 {len(pending)} 条，has_more={bool(payload.get('has_more'))}）" if pending else " 无")
    ]
    if payload.get("pickup_note"):
        lines.append(payload["pickup_note"])
    for item in pending:
        lines.append(
            f"  - {item['id']} run={item['run_id']} snap={item.get('snapshot_id') or '-'} "
            f"[{item['status']}] {item['from']}->{item['to']} {item['subject']}"
        )
    if active:
        lines.append(f"后台运行中 ({payload.get('total_active', len(active))}):")
        for item in active:
            lines.append(f"  - {item['id']} run={item['run_id']} [{item['status']}] {item['from']}->{item['to']} {item['subject']}")
    lines.append(CANCEL_WAIT_NOTE)
    return "\n".join(lines)


@dataclass
class _WaitHandle:
    """连接内存态等待句柄（绝不落盘），仅用于单次 MCP RPC 等待唤醒与静默取消。"""

    request_id: Any
    started_mono: float
    event: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    admitted: bool = False
    response_committed: bool = False
    msg_id: str | None = None
    run_id: str | None = None
    progress_token: str | int | None = None
    send_progress: Callable[[str | int, float, float | None, str], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def cancel(self) -> None:
        with self._lock:
            if not self.response_committed:
                self.cancelled = True
        self.event.set()

    def is_cancelled(self) -> bool:
        with self._lock:
            return self.cancelled

    def try_admit(self, msg_id: str) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self.admitted = True
            self.msg_id = msg_id
            return True

    def set_run_id(self, run_id: str) -> None:
        with self._lock:
            self.run_id = run_id

    def try_commit_response(self) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self.response_committed = True
            return True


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
    """管理单个 Collab 协作根目录的本地 JSON-RPC 工具分发器（支持有界同步等待与并发取消）。"""

    def __init__(
        self,
        root: Path,
        *,
        default_agent: str | None = None,
        default_wait_sec: float = DEFAULT_WAIT_SEC,
        max_wait_sec: float = MAX_WAIT_SEC,
    ):
        self.root = Path(root).expanduser().resolve()
        if default_agent is not None:
            cleaned = default_agent.strip()
            if not _AGENT_ID_RE.fullmatch(cleaned):
                raise ValueError(f"无效的默认代理名：{default_agent}")
            self.default_agent: str | None = cleaned
        else:
            self.default_agent = None

        self.default_wait_sec, self.max_wait_sec = validate_wait_budget(default_wait_sec, max_wait_sec)
        self._tls = threading.local()
        self._tools = self._build_tool_definitions(
            default_wait_sec=self.default_wait_sec, max_wait_sec=self.max_wait_sec,
        )
        from collab import peer_agents
        peer_agents.extend(self._tools)
        self._input_schemas = {tool["name"]: tool["inputSchema"] for tool in self._tools}
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "collab_guide": self._tool_guide,
            "collab_context": self._tool_context,
            "collab_owner_read": self._tool_owner_read,
            "collab_list_messages": self._tool_list_messages,
            "collab_show_message": self._tool_show_message,
            "collab_post_call": self._tool_post_call,
            "collab_post_review": self._tool_post_review,
            "collab_post_reply": self._tool_post_reply,
            "collab_run": self._tool_run,
            "collab_wait": self._tool_wait,
            "collab_pickup": self._tool_pickup,
            "collab_cancel": self._tool_cancel,
            "collab_api_chat": self._tool_api_chat,
            "collab_memory_record": self._tool_memory_record,
            "collab_memory_resolve": self._tool_memory_resolve,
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
                "trusted local collaborators; scoped to project 'default'; force-rerun, collab_cancel, and pickup ack=true are disabled). "
            )
        return (
            f"Collab local multi-agent mailbox MCP server for workspace '{self.root}' "
            f"(wait_budget default={self.default_wait_sec:g}s, max={self.max_wait_sec:g}s). "
            f"{identity}"
            f"{MCP_TOOL_COUNT}-tool unified workflow: dispatch via collab_post_call -> start and bounded-wait via collab_run; "
            "Pass project for new tasks or relates_to to inherit the project of an existing message. "
            "Use project='default' when you intend the default project. "
            "if it returns delivery_mode='async_escalated' with run_id, follow up with read-only collab_wait; "
            "read and verify the full deliverable with collab_pickup (read-only, paginate with run_id+snapshot_id+offset_chars). "
            "Reading leaves delivery awaiting pickup. After verification, explicitly mark it picked up with "
            "collab_pickup(id, run_id, snapshot_id, ack=true) in a locked initiator session. "
            "Specify dispatch_mode='manual' on collab_post_call when human pre-approval is required before execution "
            "(background watch --dispatch skips 'manual' calls). "
            "Omit cli to deliver an inbox-only task for the recipient to handle. "
            "For authorized devices use collab_guide.remote, then collab_post_call(device, remote, project, to, subject). "
            "The locked initiator runs, picks up and reviews that exact round. Never confirm a human permission prompt. "
            "At safe checkpoints, locked executors can use collab_owner_read(project, source, id) for one entry "
            "from collab_context.owner_unread. This marks it read without granting permissions or changing the active run. "
            "For local scene projects check collab_guide(include_scenes=true).scene_projects first. "
            "Check scenes.groups readiness. Only a locked agent may propose one enabled action "
            "with collab_post_call(project, to, subject, prompt, intent). "
            "Only a local owner can approve its execution or issue a formal verdict. Pickup is a receipt only. "
            "Project memory: query via collab_context include_memory/memory_search/memory_ref; "
            "locked-only writes via collab_memory_record / collab_memory_resolve; "
            "pass memory_refs on collab_post_call to snapshot decisions into managed input. "
            f"{CANCEL_WAIT_NOTE}"
        )

    @staticmethod
    def _build_tool_definitions(
        *, default_wait_sec: float = DEFAULT_WAIT_SEC, max_wait_sec: float = MAX_WAIT_SEC,
    ) -> list[dict[str, Any]]:
        wait_max = float(max_wait_sec)
        return [
            {
                "name": "collab_guide",
                "description": (
                    "Inspect the local Collab workspace: registered agents and live availability, "
                    "runnable CLIs, active projects, default identity, wait budget, pending_pickups, recent_deliveries, and API model aliases."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_models": {
                            "type": "boolean",
                            "description": "Include configured public API helper model aliases (secrets never included).",
                            "default": True,
                        },
                        "include_scenes": {
                            "type": "boolean", "default": False,
                            "description": (
                                "Return the built-in catalog and readiness in scenes, and active visible project "
                                "presets in scene_projects (empty when none are configured for this session)."
                            ),
                        },
                        "agent": {
                            "type": "string",
                            "description": "Optional caller agent id (must match --agent in locked mode; pass registered id in shared mode to include visible pending_pickups).",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_owner_read",
                "description": (
                    "Locked execution identity only. At a safe checkpoint, explicitly read one pending owner note "
                    "or queued supplement by source + id from collab_context.owner_unread. Marks this one message "
                    "read. It does not authorize changes, grant access, or inject anything into a running task."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"project": {"type": "string"}, "source": {"type": "string"},
                                   "id": {"type": "string"}},
                    "required": ["project", "source", "id"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_context",
                "description": (
                    "Read a compressed, thread-folded project timeline and bounded pending_pickups/recent_deliveries from an agent's perspective "
                    "(locked to --agent when bound; shared mode requires explicit agent and allows project 'default' only); "
                    "pass load=[message_ids] for readable messages to expand full bodies and safe workspace excerpts. "
                    "Optional memory_* / include_memory params query project memory without changing the legacy timeline when omitted."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "default": projects.DEFAULT_ID},
                        "agent": {"type": "string", "description": "Caller/viewer agent id (must match --agent in locked mode; required in shared mode)."},
                        "load": {"type": "array", "items": {"type": "string"}, "description": "Readable message IDs to expand."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": mail.MAX_LIMIT},
                        "thread": {"type": "string", "description": "Filter by root call or any message id in thread."},
                        "kind": {"type": "string", "enum": list(schema.KINDS)},
                        "since": {"type": "string", "description": "YYYY-MM-DD or ISO8601 timestamp."},
                        "search": {"type": "string", "description": "Keyword filter across subject/body/tags/inputs."},
                        "include_memory": {
                            "type": "boolean",
                            "description": "When true, attach memory.query overview (active decisions/candidates) under structuredContent.memory.",
                        },
                        "memory_search": {
                            "type": "string",
                            "description": "Optional project-memory keyword search (Chinese bigrams supported by memory module).",
                        },
                        "memory_ref": {
                            "type": "string",
                            "description": "Optional memory record id to expand via memory.query(ref=...).",
                        },
                        "memory_limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 80,
                            "description": "Optional limit for memory.query (default 12).",
                        },
                    },
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_list_messages",
                "description": "List readable inbox messages in allowed projects, filtered by recipient/sender/kind/status.",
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
                "description": "Inspect full envelope metadata for a readable message ID, optionally previewing workspace-local output safely.",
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
                    "Set project for a new task, or relates_to to inherit an accessible existing message's project. "
                    "If both are provided they must agree. Use project='default' explicitly for default tasks. "
                    "Strict workspaces reject requests missing both. During migration, warn mode returns a warning and uses default. "
                    "The result includes the resolved project. "
                    "Locked sessions default to and enforce --agent; shared mode requires an explicit registered & enabled sender in project 'default'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "cli": {"type": "string", "description": "Runnable channel. Omit cli or pass 'none' for inbox-only delivery."},
                        "intent": {
                            "type": "object", "additionalProperties": False, "required": ["action"],
                            "description": (
                                "One local scene action. Include a nonempty prompt or body. No paths, shell, "
                                "model or automatic dispatch. Owner confirms execution on the host."
                            ),
                            "properties": {
                                "action": {"type": "string", "enum": ["media.probe", "video.render", "video.verify"]},
                                "shot": {"type": "string", "enum": ["subject", "camera"]},
                                "source": {"type": "object", "additionalProperties": False,
                                           "properties": {k: {"type": "string"} for k in ("call_id", "run_id", "delivery_id", "manifest_digest")},
                                           "required": ["call_id", "run_id", "delivery_id", "manifest_digest"]},
                            },
                        },
                        "subject": {"type": "string"},
                        "prompt": {"type": "string", "description": "Primary task instructions written to managed input.md."},
                        "body": {"type": "string", "description": "Optional supplementary notes."},
                        "sender": {"type": "string", "description": "Sender agent id (must match --agent in locked mode; required in shared mode)."},
                        "project": {"type": "string", "description": "Project ID from collab_guide. Set explicitly unless inheriting via relates_to."},
                        "visibility": _VISIBILITY_SCHEMA,
                        "cwd": {"type": "string", "description": "Optional execution directory (defaults to project cwd). Does not select the project."},
                        "worktree": {"type": "boolean", "default": False, "description": "Run in an isolated Git worktree branch under the project directory."},
                        "worktree_base": {"type": "string", "description": "Optional base Git ref for --worktree (defaults to HEAD)."},
                        "sandbox": {"type": "string", "enum": list(schema.SANDBOXES)},
                        "mode": {"type": "string"},
                        "model": {"type": "string"},
                        "max_tokens": {"type": "integer", "minimum": 1},
                        "timeout_sec": {"type": "integer", "minimum": schema.TIMEOUT_MIN, "maximum": schema.TIMEOUT_MAX},
                        "dispatch_mode": {
                            "type": "string",
                            "enum": ["auto", "manual", "sync", "async"],
                            "description": "Defaults to 'auto' with a runner. Inbox-only calls use 'manual' for recipient handling.",
                        },
                        "relates_to": {
                            "type": "string",
                            "description": "ID of an accessible existing message. Inherits its project when project is omitted. Unknown IDs and project conflicts are rejected.",
                        },
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "overwrite": {"type": "boolean", "default": False},
                        "force": {"type": "boolean", "default": False},
                        "memory_refs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional confirmed decision ids; snapshots via memory.brief into managed input at post time. "
                                "Incompatible with external input files — use inline prompt/body."
                            ),
                        },
                    },
                    "required": ["to", "subject"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_post_review",
                "description": "Post a review verdict on a legacy call. Final scene reviews require explicit local owner confirmation.",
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
                        "visibility": _VISIBILITY_SCHEMA,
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
                        "visibility": _VISIBILITY_SCHEMA,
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
                "description": (
                    "Pre-claim and run a call via an isolated Detached Worker, then bounded-wait up to wait_sec. "
                    "Returns delivery_mode='sync' on completion or delivery_mode='async_escalated' with run_id if still running. "
                    "Duplicate calls when active return typed 'already_running'. Force rerun requires locked initiator + expected_run_id."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "force": {"type": "boolean", "default": False},
                        "no_feedback": {"type": "boolean", "default": False},
                        "wait_sec": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": wait_max,
                            "description": f"Bounded RPC wait budget in seconds (0..{wait_max:g}; defaults to server --default-wait-sec={default_wait_sec:g}).",
                        },
                        "expected_run_id": {
                            "type": "string",
                            "description": "Current run_id required for CAS --force rerun when previous managed runs exist.",
                        },
                        "idempotency_key": {
                            "type": "string",
                            "description": "Optional retry idempotency key (returns the already-admitted run_id on retry).",
                        },
                        "max_output_chars": {"type": "integer", "minimum": 200, "maximum": MAX_OUTPUT_PREVIEW_CHARS},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(open_world=True),
            },
            {
                "name": "collab_wait",
                "description": (
                    "Pure read-only bounded wait or status snapshot on an active/completed call run (never spawns and never acks). "
                    "Pass wait_sec=0 for an immediate non-blocking status snapshot."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "run_id": {"type": "string", "description": "Optional specific run_id (defaults to active or latest run)."},
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "wait_sec": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": wait_max,
                            "description": f"Bounded RPC wait budget in seconds (0..{wait_max:g}; defaults to {default_wait_sec:g}).",
                        },
                        "max_output_chars": {"type": "integer", "minimum": 200, "maximum": MAX_OUTPUT_PREVIEW_CHARS},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "annotations": _ro_hint(),
            },
            {
                "name": "collab_pickup",
                "description": (
                    "Omit id to list awaiting_pickup/running_async deliveries. Read and verify the full immutable redacted snapshot "
                    "(ack=false, paginated by Unicode codepoints). Reading leaves delivery awaiting pickup. "
                    "After verification, explicitly mark it picked up with ack=true and id+run_id+snapshot_id in a locked initiator session."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Optional call id; omit to list pending_pickups and active_runs."},
                        "run_id": {"type": "string", "description": "Specific run_id (required for offset_chars > 0 and ack=true)."},
                        "snapshot_id": {"type": "string", "description": "Immutable snapshot_id (required for offset_chars > 0 and ack=true)."},
                        "agent": {"type": "string", "description": "Caller agent id (optional and must match --agent in locked mode; required in shared mode)."},
                        "project": {"type": "string", "description": "Optional project filter when listing."},
                        "cursor": {"type": "string", "description": "Opaque keyset pagination cursor from a previous list call."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_PICKUP_LIST_LIMIT, "default": _DEFAULT_PICKUP_LIST_LIMIT},
                        "include_output": {"type": "boolean", "default": True},
                        "offset_chars": {"type": "integer", "minimum": 0, "maximum": _MAX_OFFSET_CHARS, "default": 0},
                        "max_output_chars": {"type": "integer", "minimum": 200, "maximum": MAX_OUTPUT_PREVIEW_CHARS, "default": DEFAULT_OUTPUT_PREVIEW_CHARS},
                        "ack": {"type": "boolean", "default": False, "description": "Explicitly mark delivery acked_at/acked_by (locked initiator only)."},
                    },
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_cancel",
                "description": "Cancel a pending, starting, or running call message safely (requires locked participant session).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "run_id": {"type": "string", "description": "Optional target run_id guard to prevent cancelling a different round."},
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
                "description": (
                    "Send a direct read-only chat prompt to a configured OpenAI-compatible helper model alias. "
                    "If timeout_sec exceeds server max_wait_sec, use collab_post_call(cli='api') + collab_run instead."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "model": {"type": "string", "description": "Helper model alias registered in collab api (e.g. from collab_guide)."},
                        "max_tokens": {"type": "integer", "minimum": 1},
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
            {
                "name": "collab_memory_record",
                "description": (
                    "Write a project memory source or candidate record (locked --agent sessions only). "
                    "Uses the same collab.memory.record implementation as CLI `collab memory record`."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "default": projects.DEFAULT_ID},
                        "kind": {"type": "string", "enum": ["source", "candidate"]},
                        "text": {"type": "string", "description": "Source quote or candidate decision text."},
                        "source": {
                            "type": "string",
                            "description": "Required for candidate: same-project source record id or public message id.",
                        },
                        "supersedes": {
                            "type": "string",
                            "description": "Optional current active decision id this candidate intends to replace.",
                        },
                        "agent": {
                            "type": "string",
                            "description": "Must match locked --agent when provided; shared mode cannot write memory.",
                        },
                    },
                    "required": ["kind", "text"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
            {
                "name": "collab_memory_resolve",
                "description": (
                    "Confirm or reject a candidate memory record (locked --agent sessions only; typically the candidate author). "
                    "Uses collab.memory.resolve."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "default": projects.DEFAULT_ID},
                        "ref": {"type": "string", "description": "Candidate memory record id."},
                        "verdict": {"type": "string", "enum": ["confirm", "reject"]},
                        "agent": {
                            "type": "string",
                            "description": "Must match locked --agent when provided; shared mode cannot write memory.",
                        },
                    },
                    "required": ["ref", "verdict"],
                    "additionalProperties": False,
                },
                "annotations": _write_hint(),
            },
        ]

    def tool_definitions(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._tools]

    @staticmethod
    def _is_participant(message: dict[str, Any], agent: str) -> bool:
        return message.get("from") == agent or message.get("to") == agent

    def _current_wait_handle(self) -> _WaitHandle | None:
        return getattr(self._tls, "wait_handle", None)

    def _resolve_wait_sec(self, raw: Any) -> float:
        if raw is None:
            return float(self.default_wait_sec)
        val = parse_wait_sec_value(raw, "wait_sec")
        if val > self.max_wait_sec:
            raise ValueError(
                f"wait_sec ({val:g}s) 超过当前 MCP 服务允许上限 max_wait_sec={self.max_wait_sec:g}s（不静默裁剪，请缩小 wait_sec 或等待异步升级）"
            )
        return val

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
        allow_project_read: bool = False,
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
        elif allow_project_read:
            if not schema.can_read_message(message, caller):
                raise PermissionError(f"无权{action}该留言（仅参与双方可见）")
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
        explicit_agent = _optional_str(args, "agent")
        guide = adapters.build_guide(self.root)
        guide["default_agent"] = self.default_agent
        guide["identity_mode"] = "locked" if self.default_agent else "shared"
        guide["wait_budget"] = {
            "default_wait_sec": self.default_wait_sec,
            "max_wait_sec": self.max_wait_sec,
        }
        guide["cancel_wait_note"] = CANCEL_WAIT_NOTE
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
        pickup_viewer: str | None = None
        pickup_locked = False
        allowed_projects: set[str] | None = None
        pickup_scope = "omitted_shared_no_agent"

        if self.default_agent:
            if explicit_agent is not None and explicit_agent != self.default_agent:
                raise PermissionError(
                    f"身份不匹配：当前 MCP 会话已锁定为 {self.default_agent}，"
                    f"不能以 {explicit_agent} 身份查看指引（请省略 agent 或使用 {self.default_agent}）"
                )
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
                pickup_scope = "identity_unregistered"
            elif not enabled:
                lines.insert(0, f"警告：当前绑定身份 {self.default_agent} 已停用，请先启用后再操作")
                pickup_scope = "identity_disabled"
            else:
                pickup_viewer = self.default_agent
                pickup_locked = True
                allowed_projects = self._agent_project_memberships(self.default_agent)
                pickup_scope = "locked"
            lines.insert(0, f"当前 MCP 会话身份已锁定: {self.default_agent}（禁止跨身份覆盖）")
        else:
            if explicit_agent is not None:
                self._require_registered_agent(explicit_agent, require_enabled=True)
                projects.require_collaborators(self.root, projects.DEFAULT_ID, explicit_agent, allow_archived=True)
                pickup_viewer = explicit_agent
                pickup_locked = False
                allowed_projects = {projects.DEFAULT_ID}
                pickup_scope = "shared_explicit_agent"
            lines.insert(
                0,
                "当前 MCP 会话处于共享（未锁定）模式：无默认身份，写操作须显式传已注册且启用的 sender/agent"
                "（依赖本机可信协作者；范围限默认项目 default，禁止 force 重跑、collab_cancel 与 pickup ack=true）",
            )

        # The public project directory and the optional scene index must agree on visibility.
        visible = allowed_projects or set()
        for row in guide["projects"]:
            if row["id"] not in visible:
                row.pop("scene", None)
        if _optional_bool(args, "include_scenes", default=False):
            from collab import scenes

            guide["scenes"] = scenes.catalog()
            configured = {row["id"]: row["scene"] for row in guide["projects"] if "scene" in row}
            guide["scene_projects"] = configured
            if configured:
                lines.append("当前可见的场景项目与预设")
                for pid, scene in configured.items():
                    groups = ", ".join(scene["enabled_groups"]) or "未启用工具组"
                    lines.append(f"  - {pid} → {scene['preset']}（{groups}）")
            else:
                lines.append("当前无已配置场景预设（仅统计当前会话可见的活跃项目）。")
            lines.append(
                "锁定身份后，先核对工具组状态。用 intent 和非空的 prompt 或 body 提议一个场景动作。"
                "执行和正式裁决均由本机用户核对。"
            )
        if pickup_viewer is not None:
            views = collect_delivery_views(
                self.root,
                caller=pickup_viewer,
                is_locked=pickup_locked,
                allowed_projects=allowed_projects,
                participant_only=True,
            )
            pending = views["pending_pickups"]
            active = views["active_runs"]
            recent = views["recent_deliveries"]
            guide["pickup_scope"] = pickup_scope
            guide["pending_pickups"] = pending[:_MAX_GUIDE_PENDING_PICKUPS]
            guide["pending_pickups_total"] = len(pending)
            guide["pending_pickups_has_more"] = len(pending) > _MAX_GUIDE_PENDING_PICKUPS
            guide["awaiting_my_ack_count"] = sum(1 for item in pending if item.get("from") == pickup_viewer)
            guide["active_runs_count"] = len(active)
            guide["recent_deliveries"] = recent[:_MAX_GUIDE_RECENT_DELIVERIES]
            guide["recent_deliveries_total"] = len(recent)
            guide["recent_deliveries_has_more"] = len(recent) > _MAX_GUIDE_RECENT_DELIVERIES
            if pending:
                guide["pickup_note"] = PICKUP_NOTE
                banner = [
                    f"待查收交付 ({len(pending)}，你发起的有 {guide['awaiting_my_ack_count']} 条)",
                    PICKUP_NOTE,
                ]
                for item in pending[:3]:
                    banner.append(
                        f"  * {item['id']} (run={item['run_id']}, snap={item.get('snapshot_id') or '-'}) "
                        f"[{item['status']}] {item['subject']}"
                    )
                lines = banner + [""] + lines
        else:
            guide["pickup_scope"] = pickup_scope
            guide["pending_pickups"] = []
            guide["pending_pickups_total"] = 0
            guide["pending_pickups_has_more"] = False
            guide["awaiting_my_ack_count"] = 0
            guide["active_runs_count"] = 0
            guide["recent_deliveries"] = []
            guide["recent_deliveries_total"] = 0
            guide["recent_deliveries_has_more"] = False

        if models_public:
            lines.append("")
            lines.append("已配置外部 API 模型别名 (api_models):")
            for row in models_public:
                lines.append(f"  - {row['alias']} -> {row['model_id']} ({row['base_url']}, key={row['key_ref']})")
        from collab import peer_agents
        view = peer_agents.overview(self)
        if view is not None:
            guide["remote"] = view
            lines.extend(["", peer_agents.describe(view)])
        return _tool_ok("\n".join(lines), guide)

    def _want_memory_query(self, args: dict[str, Any]) -> bool:
        """未带任何 memory 参数时保持旧 context 行为。"""
        if _optional_str(args, "memory_search") or _optional_str(args, "memory_ref"):
            return True
        if "memory_limit" in args:
            return True
        if "include_memory" in args:
            return _optional_bool(args, "include_memory", default=False)
        return False

    def _tool_owner_read(self, args: dict[str, Any]) -> dict[str, Any]:
        from collab import owner_mail
        if not self.default_agent or set(args) != {"project", "source", "id"}:
            raise PermissionError("读取所有者留言需要锁定执行者身份和准确的消息编号。")
        caller, locked = self._resolve_caller(args, "agent")
        self._require_project_scope(args["project"], caller, locked)
        result = owner_mail.read(self.root, args["project"], caller, args["source"], args["id"])
        return _tool_ok("所有者留言，不包含额外授权。请在对应任务的安全节点核对。\n" +
                        json.dumps(result, ensure_ascii=False), result)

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
                if existing is not None and not schema.can_read_message(existing, agent):
                    raise PermissionError(f"无权加载仅双方可见的留言：{ident}")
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
            enforce_visibility=True,
        )
        views = collect_delivery_views(
            self.root,
            caller=agent,
            is_locked=is_locked,
            allowed_projects={project},
            participant_only=True,
        )
        pending = views["pending_pickups"]
        recent = views["recent_deliveries"]
        payload["pending_pickups"] = pending[:_MAX_GUIDE_PENDING_PICKUPS]
        payload["pending_pickups_total"] = len(pending)
        payload["pending_pickups_has_more"] = len(pending) > _MAX_GUIDE_PENDING_PICKUPS
        payload["awaiting_my_ack_count"] = sum(1 for item in pending if item.get("from") == agent)
        payload["active_runs_count"] = len(views["active_runs"])
        payload["recent_deliveries"] = recent[:_MAX_GUIDE_RECENT_DELIVERIES]
        payload["recent_deliveries_total"] = len(recent)
        payload["recent_deliveries_has_more"] = len(recent) > _MAX_GUIDE_RECENT_DELIVERIES
        payload["cancel_wait_note"] = CANCEL_WAIT_NOTE
        memory_text = ""
        if self._want_memory_query(args):
            from collab import memory

            mem_limit = args.get("memory_limit", 12)
            if mem_limit is not None and (not isinstance(mem_limit, int) or isinstance(mem_limit, bool)):
                raise ValueError("memory_limit 必须是整数")
            payload["memory"] = memory.query(
                self.root,
                project,
                agent,
                search=_optional_str(args, "memory_search"),
                ref=_optional_str(args, "memory_ref"),
                limit=int(mem_limit) if mem_limit is not None else 12,
            )
            memory_text = format_memory_context_text(payload["memory"])
        if pending:
            payload["pickup_note"] = PICKUP_NOTE
            top = [
                f"[待查收 {len(pending)} 条] " + "；".join(f"{it['id']}({it['run_id']})" for it in pending[:3]),
                PICKUP_NOTE,
                "",
            ]
            payload["digest"] = "\n".join(top) + payload["digest"]
        text_out = payload["digest"]
        if memory_text:
            # digest 保持时间线原样；text 通道追加有界记忆，供无 structuredContent 的客户端
            text_out = f"{text_out.rstrip()}\n\n{memory_text}\n"
        from collab import peer_agents
        view = peer_agents.overview(self, project)
        if view is not None:
            payload["remote"] = view
            text_out += "\n" + peer_agents.describe(view)
        if is_locked:
            from collab import owner_store
            if owner_store.exists(self.root):
                from collab import owner_mail, owner_policy
                try:
                    notes = owner_mail.list_for(self.root, project, agent)
                except (PermissionError, *owner_policy.ERRORS):
                    text_out += "\n所有者收件箱暂不可用。"
                else:
                    if notes:
                        payload["owner_unread"] = notes
                        text_out += ("\n所有者留言待明确读取。请在对应任务的安全节点逐条使用 collab_owner_read，"
                                     "不会实时注入，不授予权限。\n" + json.dumps(notes, ensure_ascii=False))
        return _tool_ok(text_out, payload)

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
            if projects.project_of(m) in allowed_projects and schema.can_read_message(m, caller)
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
        self._require_message_access(message, caller, is_locked, allow_project_read=True, action="查看")
        data: dict[str, Any] = {"path": str(path), "message": message}
        if include_output:
            out_path = None
            if message.get("kind") == "call" and isinstance(message.get("call"), dict):
                out_path = schema.output_for_run(self.root, message)
            elif message.get("kind") == "report" and isinstance(message.get("report"), dict):
                out_path = message["report"].get("output_path")
            if out_path is not None:
                data["output_preview"] = _read_safe_output(self.root, out_path, limit=max_chars)
        return _tool_ok(json.dumps(_redact_obj(data), ensure_ascii=False, allow_nan=False, indent=2), data)

    def _require_locked_memory_writer(self, args: dict[str, Any]) -> str:
        """记忆写入仅允许锁定身份会话，禁止共享模式代写。"""
        if not self.default_agent:
            raise PermissionError(
                "共享 MCP 会话禁止写入项目记忆；请使用绑定 --agent 的独占会话调用 "
                "collab_memory_record / collab_memory_resolve，或改用本机 CLI `collab memory`"
            )
        agent, is_locked = self._resolve_caller(args, "agent")
        if not is_locked:
            raise PermissionError("仅锁定身份 MCP 会话可写入项目记忆")
        return agent

    def _tool_memory_record(self, args: dict[str, Any]) -> dict[str, Any]:
        from collab import memory

        agent = self._require_locked_memory_writer(args)
        project = _optional_str(args, "project") or projects.DEFAULT_ID
        self._require_project_scope(project, agent, True)
        kind = _require_str(args, "kind")
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text 必须是非空字符串")
        result = memory.record(
            self.root,
            project,
            agent,
            kind=kind,
            text=text,
            source=_optional_str(args, "source"),
            supersedes=_optional_str(args, "supersedes"),
        )
        rec_id = result.get("id") if isinstance(result, dict) else None
        return _tool_ok(f"memory recorded {rec_id or ''}".strip(), result if isinstance(result, dict) else {"result": result})

    def _tool_memory_resolve(self, args: dict[str, Any]) -> dict[str, Any]:
        from collab import memory

        agent = self._require_locked_memory_writer(args)
        project = _optional_str(args, "project") or projects.DEFAULT_ID
        self._require_project_scope(project, agent, True)
        result = memory.resolve(
            self.root,
            project,
            agent,
            ref=_require_str(args, "ref"),
            verdict=_require_str(args, "verdict"),
        )
        return _tool_ok(
            f"memory resolve {args.get('ref')} -> {args.get('verdict')}",
            result if isinstance(result, dict) else {"result": result},
        )

    def _tool_post_call(self, args: dict[str, Any]) -> dict[str, Any]:
        sender, is_locked = self._resolve_caller(args, "sender")
        to = _require_str(args, "to")
        cli = _optional_str(args, "cli")
        subject = _require_str(args, "subject")
        project = args.get("project")

        prompt = args.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("prompt 必须是字符串")
        body = _optional_str(args, "body") or ""
        memory_refs = _optional_str_list(args, "memory_refs")
        relates_to = args.get("relates_to")
        resolved_project = schema.resolve_call_project(
            self.root, project, relates_to, sender=sender, recipient=to, default_only=not is_locked,
        )
        prompt = compose_call_prompt_with_memory(
            self.root,
            project=resolved_project["id"],
            agent=sender,
            prompt=prompt,
            body=body,
            memory_refs=memory_refs,
            has_external_input=False,
        )
        force = _optional_bool(args, "force", default=False)
        timeout_sec = args.get("timeout_sec", schema.DEFAULT_TIMEOUT)
        call_block: dict[str, Any] = {
            "cli": cli,
            "timeout_sec": timeout_sec,
            "overwrite": _optional_bool(args, "overwrite", default=False),
        }
        if "intent" in args:
            if not is_locked:
                raise PermissionError("申请场景动作需要锁定身份")
            if "timeout_sec" not in args:
                call_block.pop("timeout_sec")
            call_block["intent"] = args["intent"]
        if _optional_bool(args, "worktree", default=False):
            call_block["worktree"] = True
        if "worktree_base" in args:
            call_block["worktree_base"] = args["worktree_base"]
        if prompt is not None and prompt.strip():
            call_block["prompt"] = prompt
        if "max_tokens" in args:
            call_block["max_tokens"] = args["max_tokens"]
        for opt_key in ("cwd", "sandbox", "mode", "model", "dispatch_mode"):
            val = _optional_str(args, opt_key)
            if args.get(opt_key) is not None:
                call_block[opt_key] = val or ""

        raw: dict[str, Any] = {
            "v": 1,
            "kind": "call",
            "from": sender,
            "to": to,
            "subject": subject,
            "body": body,
            "call": call_block,
        }
        if relates_to is not None:
            raw["relates_to"] = relates_to
        if "visibility" in args:
            raw["visibility"] = args["visibility"]
        tags = _optional_str_list(args, "tags")
        if tags is not None:
            raw["tags"] = tags
        if project is not None:
            raw["project"] = project

        if "scene" not in resolved_project and "intent" not in args:
            self._ensure_recipient_available(to, force=force)
        message = schema.post_message(self.root, raw)
        msg_path = str(schema.message_path(self.root, message))
        result = {
            "id": message["id"],
            "path": msg_path,
            "status": message.get("status"),
            "project": message.get("project"),
            "visibility": message.get("visibility"),
            "call": message.get("call"),
            "worktree": bool(message["call"].get("worktree")),
        }
        cli_label = message["call"]["cli"] or "none"
        detail = f"posted call {message['id']} ({sender} -> {to}, cli={cli_label}, project={message['project']})\n{msg_path}"
        if project is None and relates_to is None:
            result["warning"] = schema.CALL_PROJECT_WARNING
            detail += f"\n警告：{schema.CALL_PROJECT_WARNING}"
        return _tool_ok(detail, result)

    def _post_review_or_reply(self, args: dict[str, Any], *, kind: str) -> dict[str, Any]:
        sender, is_locked = self._resolve_caller(args, "sender")
        to = _require_str(args, "to")
        target_id = _require_str(args, "target_id")
        subject = _require_str(args, "subject")
        comment = _require_str(args, "comment")
        force = _optional_bool(args, "force", default=False)
        project = _optional_str(args, "project")
        if not is_locked and project is not None and project != projects.DEFAULT_ID:
            raise PermissionError("共享 MCP 会话未锁定身份，仅允许在默认共享项目 default 投递")
        try:
            _, target_msg = schema.find_message(self.root, target_id)
        except (ValueError, FileNotFoundError):
            target_msg = None
        if target_msg is not None:
            if not is_locked and projects.project_of(target_msg) != projects.DEFAULT_ID:
                raise PermissionError("共享 MCP 会话未锁定身份，禁止跨项目评价或回应非 default 项目留言")
            self._require_message_access(
                target_msg, sender, is_locked, allow_project_read=True, action="评价" if kind == "review" else "回应",
            )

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
        if "visibility" in args:
            raw["visibility"] = args["visibility"]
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
            "visibility": message.get("visibility"),
        }
        return _tool_ok(f"posted {kind} {message['id']} ({sender} -> {to}, target={target_id})\n{msg_path}", result)

    def _tool_post_review(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._post_review_or_reply(args, kind="review")

    def _tool_post_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._post_review_or_reply(args, kind="reply")

    def _format_sync_result(
        self,
        message: dict[str, Any],
        run_rec: dict[str, Any] | None,
        *,
        caller: str,
        is_locked: bool,
        max_chars: int,
        reused: bool = False,
    ) -> dict[str, Any]:
        detail = build_pickup_detail(
            self.root,
            message,
            run_id=run_rec["run_id"] if run_rec else None,
            include_output=True,
            offset_chars=0,
            max_output_chars=max_chars,
            viewer=caller,
            is_locked=is_locked,
            enforce_visibility=True,
        )
        call_block = message.get("call") if isinstance(message.get("call"), dict) else {}
        stderr_tail = ""
        if message.get("stderr_tail") and detail.get("status") != "done":
            stderr_tail, _ = redact_multiline(str(message["stderr_tail"]), limit=2_000)

        out_path = (schema.output_for_run(self.root, message, detail.get("run_id")) if "plan" in call_block
                    else call_block.get("output_path") or detail.get("artifact_path"))
        preview = detail.get("output_preview")
        next_action = "pickup" if detail.get("delivery_state") == "awaiting_pickup" else "none"
        data = {
            **detail,
            "delivery_mode": "sync",
            "output_path": out_path,
            "stderr_tail": stderr_tail,
            "reused": reused,
            "next_action": next_action,
        }
        lines = [
            f"{detail.get('status')} exit={detail.get('exit_code')} run={detail.get('run_id') or '-'} {out_path or ''}",
            f"delivery_mode=sync | delivery_state={detail.get('delivery_state')} | snapshot_id={detail.get('snapshot_id') or '-'}",
        ]
        if isinstance(preview, dict) and preview.get("available") and preview.get("text"):
            lines.append("")
            lines.append(str(preview["text"]))
        elif stderr_tail:
            lines.append("")
            lines.append(stderr_tail)
        elif detail.get("runner_log_excerpt"):
            lines.append("")
            lines.append(str(detail["runner_log_excerpt"]))
        if detail.get("can_ack"):
            lines.append("")
            lines.append(
                f"提示: 该轮尚待确认查收；核对无误后请调用 collab_pickup(id={detail['id']!r}, run_id={detail['run_id']!r}, snapshot_id={detail['snapshot_id']!r}, ack=True)。"
            )
        lines.append(CANCEL_WAIT_NOTE)
        return _tool_ok("\n".join(lines), data)

    def _format_escalated_result(
        self,
        message: dict[str, Any],
        run_rec: dict[str, Any] | None,
        *,
        wait_sec: float,
        runner_log_path: str | None = None,
        reused: bool = False,
    ) -> dict[str, Any]:
        actual_run_id = run_rec.get("run_id") if run_rec else message.get("active_run_id")
        actual_status = str((run_rec or {}).get("status") or message.get("status") or "starting")
        delivery_state = schema.project_delivery_state(message, run_rec)
        exec_timeout = int((message.get("call") or {}).get("timeout_sec") or schema.DEFAULT_TIMEOUT)
        log_path = (run_rec or {}).get("runner_log_path") or runner_log_path
        next_action = "pickup" if delivery_state == "awaiting_pickup" else (
            "none" if actual_status in schema.TERMINAL_STATUSES else "wait"
        )
        hint = (
            f"任务仍在后台执行（status={actual_status}，wait_sec={wait_sec:g}s 到期已安全转异步）；"
            f"请调用 collab_wait(id={message['id']!r}"
            + (f", run_id={actual_run_id!r}" if actual_run_id else "")
            + ") 继续等待或稍后用 collab_pickup 查看交付。"
        )
        data = {
            "delivery_mode": "async_escalated",
            "id": message["id"],
            "run_id": actual_run_id,
            "status": actual_status,
            "delivery_state": delivery_state,
            "wait_sec": wait_sec,
            "execution_timeout_sec": exec_timeout,
            "runner_log_path": log_path,
            "reused": reused,
            "next_action": next_action,
            "hint": hint,
            "cancel_wait_note": CANCEL_WAIT_NOTE,
        }
        lines = [
            f"async_escalated: {message['id']} run={actual_run_id or '-'} status={actual_status} wait={wait_sec:g}s exec_timeout={exec_timeout}s",
            hint,
            CANCEL_WAIT_NOTE,
        ]
        return _tool_ok("\n".join(lines), data)

    def _await_run(
        self,
        *,
        msg_path: Path,
        message_id: str,
        run_id: str | None,
        wait_sec: float,
        started_mono: float,
        caller: str,
        is_locked: bool,
        max_chars: int,
        runner_log_path: str | None = None,
        reused: bool = False,
        wait_handle: _WaitHandle | None = None,
    ) -> dict[str, Any]:
        """在连接内存中按单调时钟有界等待指定轮次进入终态；绝不中止 worker，绝不写 acked_at。"""
        local_event = wait_handle.event if wait_handle is not None else threading.Event()
        deadline = started_mono + wait_sec
        last_prog = started_mono

        def _read_snapshot() -> tuple[dict[str, Any], dict[str, Any] | None]:
            try:
                cur_msg = schema.load_message(msg_path)
            except (OSError, ValueError, json.JSONDecodeError):
                _, cur_msg = schema.find_message(self.root, message_id)
            cur_run = schema.get_run_record(cur_msg, run_id)
            return cur_msg, cur_run

        if wait_handle is not None and wait_handle.is_cancelled():
            return _tool_ok("等待已取消", {"delivery_mode": "cancelled_wait", "id": message_id, "run_id": run_id})

        cur_msg, cur_run = _read_snapshot()
        cur_status = str((cur_run or {}).get("status") or cur_msg.get("status") or "")
        if cur_status in schema.TERMINAL_STATUSES:
            return self._format_sync_result(
                cur_msg, cur_run, caller=caller, is_locked=is_locked, max_chars=max_chars, reused=reused,
            )

        if wait_sec > 0:
            while True:
                if wait_handle is not None and wait_handle.is_cancelled():
                    return _tool_ok("等待已取消", {"delivery_mode": "cancelled_wait", "id": message_id, "run_id": run_id})
                now_mono = time.monotonic()
                remaining = (deadline - _WAIT_RESPONSE_MARGIN_SEC) - now_mono
                if remaining <= 0:
                    break
                if (
                    wait_handle is not None
                    and wait_handle.progress_token is not None
                    and wait_handle.send_progress is not None
                    and now_mono - last_prog >= _PROGRESS_INTERVAL_SEC
                ):
                    elapsed = max(0.0, round(now_mono - started_mono, 2))
                    wait_handle.send_progress(
                        wait_handle.progress_token,
                        elapsed,
                        wait_sec,
                        f"waiting {message_id} ({cur_status})",
                    )
                    last_prog = now_mono
                local_event.wait(timeout=min(_WAIT_POLL_INTERVAL_SEC, remaining))
                if wait_handle is not None and wait_handle.is_cancelled():
                    return _tool_ok("等待已取消", {"delivery_mode": "cancelled_wait", "id": message_id, "run_id": run_id})
                cur_msg, cur_run = _read_snapshot()
                cur_status = str((cur_run or {}).get("status") or cur_msg.get("status") or "")
                if cur_status in schema.TERMINAL_STATUSES:
                    return self._format_sync_result(
                        cur_msg, cur_run, caller=caller, is_locked=is_locked, max_chars=max_chars, reused=reused,
                    )

        if wait_handle is not None and wait_handle.is_cancelled():
            return _tool_ok("等待已取消", {"delivery_mode": "cancelled_wait", "id": message_id, "run_id": run_id})

        cur_msg, cur_run = _read_snapshot()
        cur_status = str((cur_run or {}).get("status") or cur_msg.get("status") or "")
        if cur_status in schema.TERMINAL_STATUSES:
            return self._format_sync_result(
                cur_msg, cur_run, caller=caller, is_locked=is_locked, max_chars=max_chars, reused=reused,
            )
        return self._format_escalated_result(
            cur_msg,
            cur_run,
            wait_sec=wait_sec,
            runner_log_path=runner_log_path,
            reused=reused,
        )

    def _tool_run(self, args: dict[str, Any]) -> dict[str, Any]:
        wait_handle = self._current_wait_handle()
        started_mono = wait_handle.started_mono if wait_handle is not None else time.monotonic()

        msg_id = _require_str(args, "id")
        force = _optional_bool(args, "force", default=False)
        no_feedback = _optional_bool(args, "no_feedback", default=False)
        max_chars = args.get("max_output_chars", DEFAULT_OUTPUT_PREVIEW_CHARS)
        wait_sec = self._resolve_wait_sec(args.get("wait_sec"))
        raw_expected = _optional_str(args, "expected_run_id")
        expected_run_id = schema.validate_run_id(raw_expected) if raw_expected is not None else None
        idempotency_key = _optional_str(args, "idempotency_key")

        if self.default_agent is None and force:
            raise PermissionError("共享 MCP 会话未锁定身份，禁止执行 force 重跑；请使用绑定 --agent 的独占会话或本机 CLI collab run --force")
        caller, is_locked = self._resolve_caller(args, "agent")
        msg_path, target_msg = schema.find_message(self.root, msg_id)
        self._require_message_access(
            target_msg,
            caller,
            is_locked,
            initiator_only=force,
            action="重跑" if force else "执行",
        )
        if target_msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以执行")
        if not is_locked and target_msg.get("status") not in (None, "", "open", "pending"):
            raise PermissionError("共享 MCP 会话仅允许触发默认项目中的首次待执行工单")

        if wait_handle is not None and not wait_handle.try_admit(msg_id):
            return _tool_ok("启动前等待已取消", {"delivery_mode": "cancelled_before_start", "id": msg_id})

        started = runners.start_detached_run(
            self.root,
            msg_id,
            force=force,
            expected_run_id=expected_run_id,
            idempotency_key=idempotency_key,
            no_feedback=no_feedback,
            require_expected_run_id=force,
        )
        run_id = str(started["run_id"])
        if wait_handle is not None:
            wait_handle.set_run_id(run_id)
        return self._await_run(
            msg_path=msg_path,
            message_id=msg_id,
            run_id=run_id,
            wait_sec=wait_sec,
            started_mono=started_mono,
            caller=caller,
            is_locked=is_locked,
            max_chars=max_chars,
            runner_log_path=started.get("runner_log_path"),
            reused=bool(started.get("reused")),
            wait_handle=wait_handle,
        )

    def _tool_wait(self, args: dict[str, Any]) -> dict[str, Any]:
        wait_handle = self._current_wait_handle()
        started_mono = wait_handle.started_mono if wait_handle is not None else time.monotonic()

        msg_id = _require_str(args, "id")
        raw_run_id = _optional_str(args, "run_id")
        run_id = schema.validate_run_id(raw_run_id) if raw_run_id is not None else None
        wait_sec = self._resolve_wait_sec(args.get("wait_sec"))
        max_chars = args.get("max_output_chars", DEFAULT_OUTPUT_PREVIEW_CHARS)

        caller, is_locked = self._resolve_caller(args, "agent")
        msg_path, target_msg = schema.find_message(self.root, msg_id)
        self._require_message_access(target_msg, caller, is_locked, allow_project_read=True, action="查看")
        if target_msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言支持 collab_wait")

        runs = schema.get_call_runs(target_msg)
        if run_id is not None:
            matched = schema.get_run_record(target_msg, run_id)
            if matched is None:
                raise ValueError(f"找不到轮次 {run_id}")
            target_run_id: str | None = run_id
            runner_log_path = matched.get("runner_log_path")
        elif runs:
            latest = schema.get_run_record(target_msg)
            target_run_id = latest["run_id"] if latest else None
            runner_log_path = latest.get("runner_log_path") if latest else None
        else:
            target_run_id = None
            runner_log_path = None

        if wait_handle is not None and not wait_handle.try_admit(msg_id):
            return _tool_ok("等待已取消", {"delivery_mode": "cancelled_wait", "id": msg_id, "run_id": target_run_id})
        if wait_handle is not None and target_run_id is not None:
            wait_handle.set_run_id(target_run_id)

        return self._await_run(
            msg_path=msg_path,
            message_id=msg_id,
            run_id=target_run_id,
            wait_sec=wait_sec,
            started_mono=started_mono,
            caller=caller,
            is_locked=is_locked,
            max_chars=max_chars,
            runner_log_path=runner_log_path,
            reused=False,
            wait_handle=wait_handle,
        )

    def _tool_pickup(self, args: dict[str, Any]) -> dict[str, Any]:
        ack = _optional_bool(args, "ack", default=False)
        if ack and self.default_agent is None:
            raise PermissionError(
                "共享 MCP 会话未锁定身份，严禁执行 pickup ack=true；请使用绑定 --agent 的锁定发起方会话、Overlay「标记已跟进」或本机 CLI collab followup"
            )
        caller, is_locked = self._resolve_caller(args, "agent")
        msg_id = _optional_str(args, "id")
        raw_run_id = _optional_str(args, "run_id")
        raw_snap_id = _optional_str(args, "snapshot_id")
        project = _optional_str(args, "project")
        cursor = _optional_str(args, "cursor")
        limit = args.get("limit", _DEFAULT_PICKUP_LIST_LIMIT)
        include_output = _optional_bool(args, "include_output", default=True)
        offset_chars = args.get("offset_chars", 0)
        max_chars = args.get("max_output_chars", DEFAULT_OUTPUT_PREVIEW_CHARS)

        if msg_id is None:
            if ack:
                raise ValueError("列表模式未指定 id 时不能传入 ack=true")
            if raw_run_id is not None or raw_snap_id is not None or offset_chars > 0:
                raise ValueError("指定 run_id / snapshot_id / offset_chars 时必须同时提供 id")
            if not is_locked:
                if project is not None and project != projects.DEFAULT_ID:
                    raise PermissionError("共享 MCP 会话未锁定身份，仅允许查看默认共享项目 default 的待查收清单")
                projects.require_collaborators(self.root, projects.DEFAULT_ID, caller, allow_archived=True)
                allowed_projects = {projects.DEFAULT_ID}
            elif project is not None:
                self._require_project_scope(project, caller, True)
                allowed_projects = {project}
            else:
                allowed_projects = self._agent_project_memberships(caller)

            views = collect_delivery_views(
                self.root,
                caller=caller,
                is_locked=is_locked,
                allowed_projects=allowed_projects,
                participant_only=True,
            )
            paged = paginate_pending_pickups(views["pending_pickups"], cursor=cursor, limit=limit)
            active = views["active_runs"][:limit]
            payload = {
                "mode": "list",
                "caller": caller,
                "identity_mode": "locked" if is_locked else "shared",
                "pending_pickups": paged["items"],
                "total_pending": paged["total"],
                "has_more": paged["has_more"],
                "next_cursor": paged["next_cursor"],
                "active_runs": active,
                "total_active": len(views["active_runs"]),
                "cancel_wait_note": CANCEL_WAIT_NOTE,
            }
            if paged["total"]:
                payload["pickup_note"] = PICKUP_NOTE
            return _tool_ok(format_pickup_list_text(payload), payload)

        if cursor is not None:
            raise ValueError("指定 id 读取单个交付时不能传入列表 cursor")
        if project is not None:
            raise ValueError("指定 id 读取单个交付时不支持 project 过滤参数")

        _, message = schema.find_message(self.root, msg_id)
        self._require_message_access(
            message,
            caller,
            is_locked,
            initiator_only=ack,
            allow_project_read=not ack,
            action="确认查收" if ack else "查看",
        )
        if message.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言支持 collab_pickup")

        if ack:
            if not raw_run_id or not raw_snap_id:
                raise ValueError("显式确认查收（ack=true）必须同时提供 id、run_id 与 snapshot_id")
            acked = runners.ack_delivery(
                self.root,
                msg_id,
                run_id=raw_run_id,
                snapshot_id=raw_snap_id,
                acked_by=caller,
            )
            run_rec = acked["run"]
            result = {
                "mode": "ack",
                "acked": True,
                "already_acked": bool(acked["already_acked"]),
                "id": acked["id"],
                "run_id": acked["run_id"],
                "snapshot_id": run_rec.get("snapshot_id"),
                "status": run_rec.get("status"),
                "delivery_state": "picked_up",
                "acked_at": run_rec.get("acked_at"),
                "acked_by": run_rec.get("acked_by"),
            }
            verb = "已确认（幂等）" if acked["already_acked"] else "已确认查收"
            return _tool_ok(
                f"{verb}: {acked['id']} run={acked['run_id']} snapshot={run_rec.get('snapshot_id')}",
                result,
            )

        detail = build_pickup_detail(
            self.root,
            message,
            run_id=raw_run_id,
            snapshot_id=raw_snap_id,
            include_output=include_output,
            offset_chars=offset_chars,
            max_output_chars=max_chars,
            viewer=caller,
            is_locked=is_locked,
            enforce_visibility=True,
        )
        detail["mode"] = "read"
        return _tool_ok(format_pickup_detail_text(detail), detail)

    def _tool_cancel(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.default_agent is None:
            raise PermissionError("共享 MCP 会话未锁定身份，禁止中止任务；请使用绑定 --agent 的独占会话、浮层「中止」按钮或本机 CLI collab cancel")
        msg_id = _require_str(args, "id")
        raw_run_id = _optional_str(args, "run_id")
        run_id = schema.validate_run_id(raw_run_id) if raw_run_id is not None else None
        caller, is_locked = self._resolve_caller(args, "agent")
        _, target_msg = schema.find_message(self.root, msg_id)
        self._require_message_access(target_msg, caller, is_locked, action="中止")
        reason = _optional_str(args, "reason") or ""
        message = runners.cancel_call(self.root, msg_id, reason, run_id=run_id)
        data = {
            "id": message["id"],
            "run_id": message.get("active_run_id") or message.get("canceled_run_id") or run_id,
            "status": message.get("status"),
        }
        return _tool_ok(f"{message.get('status')} {message['id']}", data)

    def _tool_api_chat(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.default_agent is not None:
            self._require_registered_agent(self.default_agent, require_enabled=True)
        model = _require_str(args, "model")
        prompt = _require_str(args, "prompt")
        timeout_sec = args.get("timeout_sec", DEFAULT_API_TIMEOUT_SEC)
        if float(timeout_sec) > self.max_wait_sec:
            raise ValueError(
                f"collab_api_chat 的 timeout_sec={timeout_sec}s 超过当前 MCP 服务允许上限 max_wait_sec={self.max_wait_sec:g}s；"
                f"请改用 collab_post_call(cli='api', model={model!r}, ...) + collab_run 在独立后台 Worker 执行并在需要时通过 collab_pickup 取回结果"
            )
        reply = runners._complete_api(model, prompt, timeout_sec, root=self.root, max_tokens=args.get("max_tokens"))
        redacted, _ = redact_multiline(reply, limit=MAX_OUTPUT_PREVIEW_CHARS)
        return _tool_ok(redacted, {"model": model, "text": redacted})

    def _format_exception_result(self, exc: Exception) -> dict[str, Any]:
        if isinstance(exc, runners.RunConflict):
            structured: dict[str, Any] = {
                "error_code": exc.code,
                "run_id": exc.run_id,
                "cancel_wait_note": CANCEL_WAIT_NOTE,
            }
            msg = str(exc) or "任务执行冲突"
            if isinstance(exc, runners.AlreadyRunningError):
                structured["next_action"] = "wait"
                hint = (
                    f"；请改用 collab_wait(id=..., run_id={exc.run_id!r}) 观察或续等，勿重复拉起"
                    if exc.run_id
                    else "；请改用 collab_wait 观察或续等，勿重复拉起"
                )
                msg = f"{msg}{hint}"
            elif isinstance(exc, runners.ExpectedRunMismatchError):
                structured["next_action"] = "refresh"
            elif isinstance(exc, runners.StartUnconfirmedError):
                structured["next_action"] = "wait"
            return _redact_obj(_tool_err(msg, structured))
        return _redact_obj(_tool_err(str(exc) or "MCP 工具执行失败"))

    def call_tool(
        self,
        name: str,
        arguments: Any,
        *,
        wait_handle: _WaitHandle | None = None,
    ) -> dict[str, Any]:
        prev_handle = getattr(self._tls, "wait_handle", None)
        self._tls.wait_handle = wait_handle
        try:
            handler = self._handlers.get(name)
            if handler is None:
                raise ValueError(f"未知 MCP 工具：{name}")
            if not isinstance(arguments, dict):
                raise ValueError("tools/call 的 arguments 必须是 JSON 对象")
            _validate_tool_args(arguments, self._input_schemas[name])
            from collab import peer_agents
            if peer_agents.routed(name, arguments):
                data = peer_agents.execute(self, name, arguments)
                return _redact_obj(_tool_ok(json.dumps(data, ensure_ascii=False), data))
            if ({"request_export","revision"} & set(arguments)
                    or name == "collab_post_review" and {"run_id","snapshot_id"} & set(arguments)
                    or name == "collab_show_message" and "run_id" in arguments):
                raise ValueError("跨机字段不能用于本机留言")
            return _redact_obj(handler(arguments))
        except Exception as exc:
            try:
                return self._format_exception_result(exc)
            except Exception:
                return _tool_err("MCP 工具执行失败")
        finally:
            self._tls.wait_handle = prev_handle

    def handle_request(
        self,
        msg: Any,
        *,
        wait_handle: _WaitHandle | None = None,
    ) -> dict[str, Any] | None:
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
            return _rpc_result(
                req_id,
                self.call_tool(tool_name.strip(), params_dict.get("arguments", {}), wait_handle=wait_handle),
            )

        return _rpc_error(req_id, -32601, "不支持的 JSON-RPC 方法")

    def serve_stdio(self, stdin: io.BufferedIOBase | None = None, stdout: io.BufferedIOBase | None = None) -> int:
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer

        waiters_lock = threading.Lock()
        waiters: dict[tuple[str, Any], _WaitHandle] = {}
        bg_futures: dict[tuple[str, Any], Future[Any]] = {}
        closing = threading.Event()
        write_failed = threading.Event()
        write_q: queue.Queue[Any] = queue.Queue(maxsize=_WRITER_QUEUE_MAX)

        def _req_key(req_id: Any) -> tuple[str, Any] | None:
            if req_id is None or isinstance(req_id, bool) or not _valid_id(req_id):
                return None
            return (type(req_id).__name__, req_id)

        def _cleanup_waiter(key: tuple[str, Any] | None, handle: _WaitHandle | None) -> None:
            if key is None:
                return
            with waiters_lock:
                if handle is None or waiters.get(key) is handle:
                    waiters.pop(key, None)
                bg_futures.pop(key, None)

        def _abort_all_waiters() -> None:
            closing.set()
            with waiters_lock:
                handles = list(waiters.values())
                futures = list(bg_futures.values())
            for fut in futures:
                fut.cancel()
            for wh in handles:
                wh.cancel()

        def _writer_loop() -> None:
            while True:
                item = write_q.get()
                if item is _WRITER_STOP:
                    break
                payload, mode, wh, done_ev, key = item
                try:
                    if write_failed.is_set():
                        continue
                    if wh is not None and not wh.try_commit_response():
                        continue
                    write_message(out_stream, payload, mode=mode)
                except (OSError, ValueError):
                    write_failed.set()
                    _abort_all_waiters()
                finally:
                    _cleanup_waiter(key, wh)
                    if done_ev is not None:
                        done_ev.set()

        writer_thread = threading.Thread(target=_writer_loop, name="collab-mcp-writer", daemon=True)
        writer_thread.start()

        def send_sync(response: dict[str, Any], mode: str) -> None:
            if write_failed.is_set():
                return
            done_ev = threading.Event()
            write_q.put((response, mode, None, done_ev, None))
            while not done_ev.wait(timeout=0.1):
                if write_failed.is_set() or not writer_thread.is_alive():
                    break

        def send_async(response: dict[str, Any], mode: str, wh: _WaitHandle | None, key: tuple[str, Any] | None) -> None:
            if closing.is_set() or write_failed.is_set() or (wh is not None and wh.is_cancelled()):
                _cleanup_waiter(key, wh)
                return
            try:
                write_q.put((response, mode, wh, None, key), timeout=0.5)
            except queue.Full:
                write_failed.set()
                _abort_all_waiters()
                _cleanup_waiter(key, wh)

        def send_progress(token: str | int, progress: float, total: float | None, message: str, mode: str) -> None:
            if closing.is_set() or write_failed.is_set():
                return
            params: dict[str, Any] = {"progressToken": token, "progress": progress, "message": message}
            if total is not None:
                params["total"] = total
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": params}
            with contextlib.suppress(queue.Full):
                write_q.put_nowait((note, mode, None, None, None))

        def _handle_cancel_notification(msg: Any) -> None:
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "id" in msg:
                return
            if msg.get("method") != "notifications/cancelled":
                return
            params = msg.get("params")
            if not isinstance(params, dict):
                return
            target_id = params.get("requestId")
            key = _req_key(target_id)
            if key is None:
                return
            with waiters_lock:
                wh = waiters.get(key)
                fut = bg_futures.get(key)
            if wh is not None:
                wh.cancel()
            if fut is not None:
                fut.cancel()

        def respond(
            msg: Any,
            mode: str,
            *,
            wh: _WaitHandle | None = None,
            key: tuple[str, Any] | None = None,
            async_mode: bool = False,
        ) -> None:
            if async_mode and (closing.is_set() or write_failed.is_set() or (wh is not None and wh.is_cancelled())):
                _cleanup_waiter(key, wh)
                return
            try:
                response = self.handle_request(msg, wait_handle=wh)
            except Exception:
                if isinstance(msg, dict) and "id" not in msg:
                    _cleanup_waiter(key, wh)
                    return
                req_id = msg.get("id") if isinstance(msg, dict) else None
                response = _rpc_error(req_id if _valid_id(req_id) else None, -32603, "JSON-RPC 请求处理失败")
            if response is None:
                _cleanup_waiter(key, wh)
                return
            if async_mode:
                send_async(response, mode, wh, key)
            else:
                send_sync(response, mode)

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
                if threading.current_thread() is threading.main_thread():
                    prev_sigterm = signal.getsignal(signal.SIGTERM)

                    def _on_sigterm(_signum: int, _frame: Any) -> None:
                        _abort_all_waiters()

                    with contextlib.suppress(ValueError, OSError):
                        signal.signal(signal.SIGTERM, _on_sigterm)
                        session.callback(signal.signal, signal.SIGTERM, prev_sigterm)
            # Per-call stdout redirects would race between workers.
            session.enter_context(contextlib.redirect_stdout(sys.stderr))
            run_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="collab-mcp-wait")
            api_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="collab-mcp-api")
            try:
                while not closing.is_set() and not write_failed.is_set():
                    try:
                        msg, mode = read_message(in_stream)
                    except RpcFrameError as exc:
                        send_sync(_rpc_error(None, exc.code, exc.message), exc.mode)
                        if exc.fatal:
                            break
                        continue
                    if msg is _EOF:
                        break
                    if isinstance(msg, dict) and "id" not in msg and msg.get("method") == "notifications/cancelled":
                        _handle_cancel_notification(msg)
                        continue
                    params = msg.get("params") if isinstance(msg, dict) else None
                    name = params.get("name") if isinstance(params, dict) else None
                    tool_name = name.strip() if isinstance(name, str) else ""
                    tool_args = params.get("arguments", {}) if isinstance(params, dict) else None
                    is_bg_candidate = (
                        tool_name in _BACKGROUND_TOOLS
                        and isinstance(msg, dict)
                        and msg.get("method") == "tools/call"
                        and "id" in msg
                    )
                    if is_bg_candidate:
                        try:
                            if not isinstance(tool_args, dict):
                                raise ValueError("arguments invalid")
                            _validate_tool_args(tool_args, self._input_schemas[tool_name])
                        except (KeyError, ValueError):
                            is_bg_candidate = False
                    if is_bg_candidate:
                        req_id = msg.get("id")
                        key = _req_key(req_id)
                        if key is None:
                            respond(msg, mode)
                            continue
                        meta = params.get("_meta") if isinstance(params, dict) else None
                        raw_token = meta.get("progressToken") if isinstance(meta, dict) else None
                        prog_token = (
                            raw_token
                            if (isinstance(raw_token, str) and raw_token)
                            or (type(raw_token) is int)
                            else None
                        )
                        wh = _WaitHandle(
                            request_id=req_id,
                            started_mono=time.monotonic(),
                            progress_token=prog_token,
                            send_progress=(lambda tk, p, tot, m, _mode=mode: send_progress(tk, p, tot, m, _mode)),
                        )
                        pool = api_executor if tool_name in _API_TOOLS else run_executor
                        with waiters_lock:
                            # 先登记 wait_handle 再 submit，避免紧邻 notifications/cancelled 竞态丢失。
                            waiters[key] = wh
                        fut = pool.submit(respond, msg, mode, wh=wh, key=key, async_mode=True)
                        with waiters_lock:
                            if wh.is_cancelled():
                                fut.cancel()
                            else:
                                bg_futures[key] = fut
                    else:
                        respond(msg, mode)
            finally:
                _abort_all_waiters()
                run_executor.shutdown(wait=False, cancel_futures=True)
                api_executor.shutdown(wait=False, cancel_futures=True)
                with contextlib.suppress(queue.Full):
                    write_q.put(_WRITER_STOP, timeout=0.5)
                writer_thread.join(timeout=1.0)
        return 0


# The managed Skill and MCP initialization share the same catalog, without starting a session.
MCP_TOOL_NAMES = tuple(tool["name"] for tool in CollabMCPServer._build_tool_definitions())
MCP_TOOL_COUNT = len(MCP_TOOL_NAMES)
