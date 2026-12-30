#!/usr/bin/env python3
"""collab 的通用 API 通道：供没有本地 CLI harness 的模型通过 OpenAI 兼容 HTTP 接口调用。

每个模型别名（alias）都独立绑定：
- key：环境变量名（--key-env）或仓库外私有凭据目录（--key-stdin，~/.local/share/collab）
- base_url：独立上游 HTTPS 端点（--base-url）
- model_id：上游真实模型 ID（--model）

同一服务商的多个模型可通过同一个 --key-env 共享同一个 Key；不同服务商各自独立。
也可通过环境变量 COLLAB_API_BASE_URL / COLLAB_API_KEY（或 OPENAI_BASE_URL / OPENAI_API_KEY）直接调用。
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from collab import helper_models, schema

DEFAULT_MAX_TOKENS = 2048
ASTRA_MAX_TOKENS = 128_000
UPSTREAM_TIMEOUT_SEC = 600
MODELS_TIMEOUT_SEC = 30
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
MODEL_LIST_CACHE_SEC = 300
MAX_BODY_BYTES = 1_048_576
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

Opener = Callable[..., Any]


def load_default_api_config(*, environ: dict[str, str] | None = None) -> tuple[str, str, str | None]:
    """从环境变量加载默认 (base_url, api_key, default_model)。不做任何私盘路径回退，且禁止跨变量族混用。"""
    env = dict(os.environ) if environ is None else environ
    collab_base = (env.get("COLLAB_API_BASE_URL") or "").strip()
    collab_key = (env.get("COLLAB_API_KEY") or "").strip()
    collab_model = (env.get("COLLAB_API_MODEL") or "").strip() or None
    openai_base = (env.get("OPENAI_BASE_URL") or "").strip()
    openai_key = (env.get("OPENAI_API_KEY") or "").strip()
    openai_model = (env.get("OPENAI_MODEL") or "").strip() or None

    if collab_base or collab_key or collab_model:
        base, key, model = collab_base, collab_key, collab_model
        base_hint, key_hint = "COLLAB_API_BASE_URL", "COLLAB_API_KEY"
    else:
        base, key, model = openai_base, openai_key, openai_model
        base_hint, key_hint = "OPENAI_BASE_URL", "OPENAI_API_KEY"

    if not base:
        raise RuntimeError(
            f"未配置默认 API 端点；请设置 {base_hint}（不要与另一套环境变量混用），"
            "或先使用 collab api add-model 绑定独立模型别名"
        )
    if not key:
        raise RuntimeError(
            f"未配置默认 API Key；请设置 {key_hint}（不要与另一套环境变量混用），"
            "或先使用 collab api add-model 绑定凭据"
        )
    helper_models.origin(base)
    helper_models.valid_key(key)
    return base.rstrip("/"), key, model


def resolve_model(name: str) -> str:
    """规范化模型名称。"""
    key = (name or "").strip()
    if not key:
        raise ValueError("缺少模型名")
    return key


class TokenLimitError(ValueError):
    """可安全展示给调用方的输出上限错误。"""


def prepare_body(body: dict[str, Any]) -> dict[str, Any]:
    """整理发往 OpenAI 兼容接口的请求体。"""
    out = json.loads(json.dumps(body))
    out["model"] = resolve_model(str(out.get("model") or ""))
    astra = out["model"] == "gpt-6.3-astra" or out["model"].startswith("gpt-6.3-astra-")
    legacy = out.pop("max_tokens", None)
    modern = out.pop("max_completion_tokens", None)
    if legacy is not None and modern is not None:
        raise TokenLimitError("不能同时指定 max_tokens 和 max_completion_tokens")
    limit = modern if modern is not None else legacy
    if limit is None:
        limit = ASTRA_MAX_TOKENS if astra else DEFAULT_MAX_TOKENS
    if type(limit) is not int or limit < 1:
        raise TokenLimitError("max_tokens 必须为正整数")
    if astra and limit > ASTRA_MAX_TOKENS:
        raise TokenLimitError(f"Astra 输出上限不能超过 {ASTRA_MAX_TOKENS}")
    out["max_completion_tokens" if astra or modern is not None else "max_tokens"] = limit
    return out


def filter_chat_models(models: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """整理上游 /models 返回列表，按 created 倒序排列。"""
    rows: list[dict[str, Any]] = []
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        rows.append(
            {
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "owned_by": str(item.get("owned_by") or item.get("domain") or ""),
                "status": str(item.get("status") or ""),
                "created": int(item.get("created") or 0),
            }
        )
    rows.sort(key=lambda row: row["created"], reverse=True)
    return rows


def redact(text: str, secret: str) -> str:
    """错误与输出文本里如果夹带了 Key，替换掉再展示。"""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class SafeStream:
    """Retain partial matches across adjacent streaming chunks."""

    def __init__(self, stream, secret):
        self.stream = stream
        self.secret = secret
        self.pending = secret[:0]

    def write(self, text):
        mask = b"***" if isinstance(text, bytes) else "***"
        value = (self.pending + text).replace(self.secret, mask)
        length = max(0, min(len(self.secret) - 1, len(value)))
        while length and not value.endswith(self.secret[:length]):
            length -= 1
        split = len(value) - length
        self.stream.write(value[:split])
        self.stream.flush()
        self.pending = value[split:]

    def finish(self):
        self.stream.write(self.pending)
        self.pending = self.secret[:0]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Upstream:
    """OpenAI 兼容 HTTP 客户端。opener 可替换，便于单测。"""

    def __init__(
        self,
        api_key: str,
        *,
        base: str,
        opener: Opener | None = None,
        model_id: str | None = None,
        timeout: float = UPSTREAM_TIMEOUT_SEC,
    ) -> None:
        helper_models.origin(base)
        self.api_key = helper_models.valid_key(api_key)
        self.model_id = model_id
        self.base = base.rstrip("/")
        self.opener = opener or urllib.request.build_opener(NoRedirect()).open
        self.timeout = timeout

    def open(self, path: str, body: dict[str, Any], *, timeout: float | None = None) -> tuple[Any, dict[str, Any]]:
        """POST JSON。返回 (响应, 实际发出的请求体)。HTTP 错误原样抛出。"""
        prepared = prepare_body({**body, "model": self.model_id} if self.model_id else body)
        data = json.dumps(prepared, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        response = self.opener(req, timeout=self.timeout if timeout is None else timeout)
        return response, prepared

    def list_models(self) -> list[dict[str, Any]]:
        """拉取上游 /models 列表。"""
        req = urllib.request.Request(
            self.base + "/models",
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        with self.opener(req, timeout=MODELS_TIMEOUT_SEC) as response:
            payload = json.loads(response.read().decode("utf-8"))
        rows = filter_chat_models(payload.get("data") or [])
        return [{k: redact(v, self.api_key) if isinstance(v, str) else v for k, v in row.items()} for row in rows]


def iter_sse(response: Any) -> Iterator[dict[str, Any]]:
    """逐条解析上游 SSE 的 data JSON，忽略 [DONE] 与空行。"""
    pending = b""
    while True:
        chunk = response.read(4096)
        if not chunk:
            break
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            event = _parse_sse_line(line)
            if event is not None:
                yield event
    tail = _parse_sse_line(pending)
    if tail is not None:
        yield tail


def _parse_sse_line(line: bytes) -> dict[str, Any] | None:
    text = line.strip()
    if not text.startswith(b"data:"):
        return None
    data = text[5:].strip()
    if not data or data == b"[DONE]":
        return None
    return json.loads(data.decode("utf-8"))


def message_text(message: dict[str, Any]) -> str:
    """提取助手消息正文；正文为空时退回 reasoning_content。"""
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str):
        return reasoning
    return content if isinstance(content, str) else ""


def print_model_table(rows: list[dict[str, Any]]) -> None:
    """人类可读的模型表。"""
    if not rows:
        print("上游未返回可用模型。")
        return
    print(f"{'id':<36} {'name':<28} {'owned_by':<14} status")
    for row in rows:
        print(f"{row['id']:<36} {row['name']:<28} {row.get('owned_by', ''):<14} {row.get('status', '')}")


def run_models(upstream: Upstream, *, as_json: bool) -> int:
    """列出上游端点提供的模型。"""
    try:
        rows = upstream.list_models()
    except urllib.error.HTTPError as exc:
        print(f"拉取模型失败 HTTP {exc.code}", file=sys.stderr)
        return 1
    except OSError:
        print("拉取模型失败: 网络错误", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({"base_url": upstream.base, "models": rows}, ensure_ascii=False, indent=2))
    else:
        print_model_table(rows)
    return 0


def http_error_detail(exc: urllib.error.HTTPError, key: str, prompt: str = "") -> str:
    """只保留有界的结构化诊断，丢弃原始响应和请求内容。"""
    from collab.runners import _redact_text

    parts = [f"HTTP {exc.code}"]
    request_id = (exc.headers or {}).get("x-request-id")
    if request_id:
        parts.append(f"request_id={request_id}")
    try:
        with exc:
            raw = exc.read(16385)
        if len(raw) <= 16384:
            data = json.loads(raw.decode("utf-8"))
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):
                for field in ("type", "code", "param", "message"):
                    value = error.get(field)
                    if isinstance(value, (str, int)) and value != "":
                        parts.append(f"{field}={value}")
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        pass
    detail = redact(" ".join(parts), key)
    if prompt:
        detail = detail.replace(prompt, "[prompt]")
        task = prompt.partition("\n\n")[2].strip()
        if task:
            detail = detail.replace(task, "[prompt]")
    return " ".join(_redact_text(detail).split())[:512]


def run_chat(
    upstream: Upstream,
    *,
    model: str,
    prompt: str,
    system: str | None,
    max_tokens: int | None,
    temperature: float | None,
    stream: bool,
    show_thinking: bool,
) -> int:
    """发送单轮对话请求。"""
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if temperature is not None:
        body["temperature"] = temperature
    try:
        response, prepared = upstream.open("/chat/completions", body)
    except urllib.error.HTTPError as exc:
        print("调用失败", http_error_detail(exc, upstream.api_key, prompt), file=sys.stderr)
        return 1
    except OSError:
        print("调用失败: 网络错误", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(redact(str(exc), upstream.api_key) if isinstance(exc, TokenLimitError) else "模型请求格式无效", file=sys.stderr)
        return 2

    print("# model", redact(prepared["model"], upstream.api_key), file=sys.stderr)
    try:
        if not stream:
            payload = json.loads(response.read().decode("utf-8"))
            message = ((payload.get("choices") or [{}])[0].get("message") or {})
            sys.stdout.write(redact(message_text(message), upstream.api_key))
            if not str(message.get("content") or "").endswith("\n"):
                sys.stdout.write("\n")
            return 0
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        out = SafeStream(sys.stdout, upstream.api_key)
        err = SafeStream(sys.stderr, upstream.api_key)
        for event in iter_sse(response):
            delta = ((event.get("choices") or [{}])[0].get("delta") or {})
            piece = delta.get("content")
            thought = delta.get("reasoning_content")
            if isinstance(piece, str) and piece:
                content_parts.append(piece)
                out.write(piece)
            if isinstance(thought, str) and thought:
                reasoning_parts.append(thought)
                if show_thinking:
                    err.write(thought)
        out.finish()
        err.finish()
        if not content_parts and reasoning_parts and not show_thinking:
            sys.stdout.write(redact("".join(reasoning_parts), upstream.api_key))
        sys.stdout.write("\n")
        return 0
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _models_payload(model_ids: Iterable[str]) -> dict[str, Any]:
    data = []
    seen: set[str] = set()
    for model_id in model_ids:
        if model_id in seen:
            continue
        seen.add(model_id)
        data.append({"id": model_id, "object": "model", "owned_by": "collab-api"})
    return {"object": "list", "data": data}


class BridgeServer:
    """本机 OpenAI 兼容转发桥。支持多个独立 (key, base_url, model) 别名与默认上游。"""

    def __init__(
        self,
        upstream: Upstream | None,
        host: str,
        port: int,
        local_token: str | None = None,
        *,
        root: Path | None = None,
    ) -> None:
        token = (local_token or os.environ.get("COLLAB_API_LOCAL_TOKEN") or "").strip() or None
        if host not in LOOPBACK_HOSTS and not token:
            raise ValueError("监听非回环地址时必须设置 --local-token 或环境变量 COLLAB_API_LOCAL_TOKEN")
        self.upstream = upstream
        self.host = host
        self.port = port
        self.local_token = token
        self.root = root
        self._model_cache: list[str] = []
        self._model_cached_at = 0.0
        self._model_lock = threading.Lock()

    def cached_upstream_ids(self) -> list[str]:
        """缓存上游 /models 返回列表 5 分钟；未配置默认上游时只列出已注册别名。"""
        aliases = list(helper_models.metadata(self.root).keys()) if self.root is not None else []
        if self.upstream is None:
            return aliases
        now = time.monotonic()
        with self._model_lock:
            if self._model_cache and now - self._model_cached_at < MODEL_LIST_CACHE_SEC:
                return list(dict.fromkeys(aliases + self._model_cache))
            try:
                rows = self.upstream.list_models()
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, OSError):
                return list(dict.fromkeys(aliases + self._model_cache))
            self._model_cache = [row["id"] for row in rows]
            self._model_cached_at = now
            return list(dict.fromkeys(aliases + self._model_cache))

    def _resolve_upstream(self, model_name: Any) -> tuple[Upstream, str]:
        if isinstance(model_name, str) and model_name.strip() and self.root is not None:
            resolved = helper_models.resolve(self.root, model_name.strip().lower())
            if resolved is not None:
                row, key = resolved
                return Upstream(key, base=row["base_url"], model_id=row["model_id"]), key
        if self.upstream is None:
            raise ValueError("未知模型别名，且未配置默认 API 端点")
        return self.upstream, self.upstream.api_key

    def authorized(self, header: str | None) -> bool:
        """未设置本地令牌时仅限本机回环；设置后使用恒定时间比对要求 Bearer 一致。"""
        if not self.local_token:
            return True
        prefix = "Bearer "
        value = header or ""
        return value.startswith(prefix) and hmac.compare_digest(
            value[len(prefix) :].strip(), self.local_token
        )

    def handler_class(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                if not server.authorized(self.headers.get("Authorization")):
                    _send_json(self, 401, {"error": {"message": "本地令牌不正确", "type": "auth_error"}})
                    return
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path in ("/health", "/"):
                    _send_json(
                        self,
                        200,
                        {
                            "ok": True,
                            "upstream": server.upstream.base if server.upstream else None,
                            "aliases": list(helper_models.metadata(server.root).keys()) if server.root else [],
                            "key_hint": "凭据已按独立模型绑定加载，不回显",
                        },
                    )
                    return
                if path in ("/v1/models", "/models"):
                    _send_json(self, 200, _models_payload(server.cached_upstream_ids()))
                    return
                _send_json(self, 404, {"error": {"message": "未知路径", "type": "not_found"}})

            def do_POST(self) -> None:  # noqa: N802
                if not server.authorized(self.headers.get("Authorization")):
                    _send_json(self, 401, {"error": {"message": "本地令牌不正确", "type": "auth_error"}})
                    return
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path not in ("/v1/chat/completions", "/chat/completions"):
                    _send_json(self, 404, {"error": {"message": "未知路径", "type": "not_found"}})
                    return
                raw_len = self.headers.get("Content-Length") or "0"
                try:
                    length = int(raw_len)
                except ValueError:
                    _send_json(self, 400, {"error": {"message": "无效的 Content-Length", "type": "bad_request"}})
                    return
                if length < 0 or length > MAX_BODY_BYTES:
                    _send_json(self, 413, {"error": {"message": "请求体过大", "type": "payload_too_large"}})
                    return
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except (UnicodeDecodeError, json.JSONDecodeError):
                    _send_json(self, 400, {"error": {"message": "请求体不是合法 JSON", "type": "bad_request"}})
                    return
                if not isinstance(body, dict):
                    _send_json(self, 400, {"error": {"message": "请求体必须是 JSON 对象", "type": "bad_request"}})
                    return
                try:
                    upstream, active_key = server._resolve_upstream(body.get("model"))
                    upstream_resp, prepared = upstream.open("/chat/completions", body)
                except ValueError:
                    _send_json(self, 400, {"error": {"message": "模型请求格式无效", "type": "bad_request"}})
                    return
                except urllib.error.HTTPError as exc:
                    _send_json(self, exc.code, {"error": {"message": "上游请求失败"}})
                    return
                except OSError:
                    _send_json(
                        self,
                        502,
                        {"error": {"message": "上游不可达: 网络错误", "type": "upstream_error"}},
                    )
                    return
                try:
                    self._relay(upstream_resp, bool(prepared.get("stream")), active_key)
                finally:
                    close = getattr(upstream_resp, "close", None)
                    if callable(close):
                        close()

            def _relay(self, upstream_resp: Any, stream: bool, active_key: str) -> None:
                status = int(getattr(upstream_resp, "status", 200) or 200)
                self.send_response(status)
                if stream:
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    output = SafeStream(self.wfile, active_key.encode())
                    while True:
                        chunk = upstream_resp.read(4096)
                        if not chunk:
                            break
                        output.write(chunk)
                    output.finish()
                    return
                raw = upstream_resp.read().replace(active_key.encode(), b"***")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return Handler

    def serve_forever(self) -> None:
        """阻塞监听本地 OpenAI 兼容转发桥。"""
        httpd = ThreadingHTTPServer((self.host, self.port), self.handler_class())
        print(f"collab API 桥已监听 http://{self.host}:{self.port}/v1")
        print("Ctrl+C 停止。")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。")
        finally:
            httpd.server_close()


_CHAT_FLAGS = {"--no-stream", "--thinking"}
_CHAT_FLAGS_WITH_VALUE = {"--max-tokens", "--temperature", "--system"}


def hoist_chat_options(argv: list[str]) -> list[str]:
    """把 chat 的可选参数挪到模型名之前。"""
    if "chat" not in argv:
        return list(argv)
    idx = argv.index("chat")
    head = list(argv[: idx + 1])
    tail = argv[idx + 1 :]
    flags: list[str] = []
    words: list[str] = []
    i = 0
    while i < len(tail):
        token = tail[i]
        if token == "--":
            words.extend(tail[i + 1 :])
            break
        if token in _CHAT_FLAGS:
            flags.append(token)
            i += 1
            continue
        if token in _CHAT_FLAGS_WITH_VALUE:
            flags.append(token)
            i += 1
            if i < len(tail):
                flags.append(tail[i])
                i += 1
            continue
        words.append(token)
        i += 1
    if any(word.startswith("-") for word in words):
        return head + flags + ["--", *words]
    return head + flags + words


def build_parser() -> argparse.ArgumentParser:
    """命令行参数。"""
    parser = argparse.ArgumentParser(
        prog="collab api",
        description="通用 OpenAI 兼容 HTTP API 通道：为无本地 CLI harness 的模型独立绑定 key、base_url 与模型名。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add-model", help="独立绑定一个模型的 key、base_url 与真实 model_id")
    add.add_argument("alias", help="调用短别名（小写字母/数字/_/-）")
    add.add_argument("--model", required=True, help="上游真实 model_id")
    add.add_argument("--base-url", required=True, help="上游 HTTPS 根路径（如 https://api.example.com/v1）")
    keys = add.add_mutually_exclusive_group(required=True)
    keys.add_argument("--key-env", help="读取该环境变量名（可多个模型共享同一环境变量）")
    keys.add_argument("--key-stdin", action="store_true", help="从标准输入读取密钥并存入仓库外 0600 私有目录")

    ls_cmd = sub.add_parser("list-models", help="列出已绑定的模型别名、端点与凭据来源")
    ls_cmd.add_argument("--json", action="store_true", help="输出 JSON")

    sub.add_parser("remove-model", help="移除模型绑定及其私有凭据").add_argument("alias")

    models = sub.add_parser("models", help="向指定别名或默认上游拉取 /models")
    models.add_argument("--alias", help="可选：使用指定已绑定别名的 base_url 与 key")
    models.add_argument("--json", action="store_true", help="输出 JSON")

    chat = sub.add_parser("chat", help="用已绑定别名或默认配置发送一条提示词")
    chat.add_argument("model", help="已绑定的 alias 或上游模型 id")
    chat.add_argument("prompt", nargs="*", help="提示词；省略则从标准输入读")
    chat.add_argument("--system", help="系统提示")
    chat.add_argument("--max-tokens", type=int, help="输出上限，Astra 默认 128000，其他模型默认 2048")
    chat.add_argument("--temperature", type=float)
    chat.add_argument("--no-stream", action="store_true", help="等整段结果再输出")
    chat.add_argument("--thinking", action="store_true", help="把推理过程打到标准错误")

    serve = sub.add_parser("serve", help="启动本机 OpenAI 兼容转发桥")
    serve.add_argument("--alias", help="可选：默认转发到的已绑定模型别名")
    serve.add_argument("--host", default=DEFAULT_HOST)
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--local-token", help="设置 Bearer 鉴权令牌（也可设为 COLLAB_API_LOCAL_TOKEN）")
    return parser


def main(argv: list[str] | None = None) -> int:
    """入口。密钥/参数错误返回 2，上游失败返回 1。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    if any(arg.split("=", 1)[0] in ("--api-key", "--key-file", "--env-file") for arg in raw):
        print("请使用 add-model --key-env / --key-stdin 或环境变量 COLLAB_API_KEY", file=sys.stderr)
        return 2
    args = build_parser().parse_args(hoist_chat_options(raw) if raw[:1] == ["chat"] else raw)
    try:
        return dispatch(args)
    except (ValueError, OSError, RuntimeError, TypeError, AttributeError, KeyError) as exc:
        print(f"API 通道配置或请求失败：{exc}", file=sys.stderr)
        return 2


def _upstream_for_alias(root: Path, alias: str) -> tuple[Upstream, str]:
    resolved = helper_models.resolve(root, alias.lower())
    if resolved is None:
        raise ValueError(f"未找到已绑定的模型别名：{alias}")
    row, key = resolved
    return Upstream(key, base=row["base_url"], model_id=row["model_id"]), row["model_id"]


def dispatch(args: argparse.Namespace) -> int:
    root = schema.workspace_root()
    if args.command == "list-models":
        rows = list(helper_models.metadata(root).values())
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("尚未绑定模型。用 `collab api add-model <alias> --base-url ... --model ... --key-env ...` 添加。")
            return 0
        for row in rows:
            source = f"env:{row['key_ref'][4:]}" if row["key_ref"].startswith("env:") else "private-file"
            print(f"{row['alias']}\t{row['model_id']}\t{source}\t{row['base_url']}")
        return 0
    if args.command == "add-model":
        secret = sys.stdin.read(8194).rstrip("\r\n") if args.key_stdin else None
        helper_models.add(root, args.alias, args.model, args.base_url, args.key_env, secret)
        return 0
    if args.command == "remove-model":
        helper_models.remove(root, args.alias)
        return 0

    if args.command == "models":
        if getattr(args, "alias", None):
            upstream, _ = _upstream_for_alias(root, args.alias)
        else:
            base, key, _ = load_default_api_config()
            upstream = Upstream(key, base=base)
        return run_models(upstream, as_json=args.json)

    if args.command == "chat":
        config = helper_models.resolve(root, args.model.lower())
        if config is not None:
            row, key = config
            upstream = Upstream(key, base=row["base_url"], model_id=row["model_id"])
            target_model = row["model_id"]
        else:
            base, key, env_model = load_default_api_config()
            target_model = env_model or args.model
            upstream = Upstream(key, base=base)
        prompt = " ".join(args.prompt).strip()
        if not prompt:
            if sys.stdin.isatty():
                print("请在参数里写提示词，或用管道传入。", file=sys.stderr)
                return 2
            prompt = sys.stdin.read().strip()
        if not prompt:
            print("提示词为空。", file=sys.stderr)
            return 2
        return run_chat(
            upstream,
            model=target_model,
            prompt=prompt,
            system=args.system,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
            stream=not args.no_stream,
            show_thinking=args.thinking,
        )

    if args.command == "serve":
        if not (1 <= args.port <= 65535):
            print("端口必须在 1 到 65535 之间。", file=sys.stderr)
            return 2
        upstream = None
        if getattr(args, "alias", None):
            upstream, _ = _upstream_for_alias(root, args.alias)
        else:
            try:
                base, key, _ = load_default_api_config()
                upstream = Upstream(key, base=base)
            except RuntimeError:
                if not helper_models.metadata(root):
                    raise
        BridgeServer(upstream, args.host, args.port, args.local_token, root=root).serve_forever()
        return 0

    print(f"未知命令 {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
