"""Shared wiki CLI and a per-invocation, single-model loopback bridge."""

from __future__ import annotations

import argparse
import base64
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from collab import api_channel, helper_models, registry, runners

CONFIG_NAME = "wiki.json"
DEFAULT_CONFIG = {"engine_path": "", "backend": "api", "model_alias": "", "disable_thinking": False}
MODEL_PATTERNS = {
    "api": re.compile(r"[a-z][a-z0-9_-]{0,63}"),
    "cursor-cli": re.compile(r"[A-Za-z0-9._/:-]{1,160}"),
}
MODEL_HINT = (
    "请使用 collab api add-model 注册模型别名，再用 collab wiki config --model <alias> 设置默认别名。"
)
CURSOR_MODEL_HINT = "请使用 collab wiki config --backend cursor-cli --model <模型名> 设置默认模型。"
ENGINE_HINT = "请使用 collab wiki config --engine <cli.js 路径> 或设置 COLLAB_WIKI_BIN。"
CHAT_PATH = "/v1/chat/completions"
BASE_CHILD_ENV = ("PATH", "HOME", "LANG", "LC_ALL")
CHILD_ENV = (*BASE_CHILD_ENV, "LLM_WIKI_HF_ENDPOINT")
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_ENCODED_IMAGE_BYTES = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
CURSOR_MAX_BODY_BYTES = api_channel.MAX_BODY_BYTES + MAX_IMAGES * MAX_ENCODED_IMAGE_BYTES
IMAGE_DATA_HEADER = re.compile(r"data:image/(png|jpeg|jpg|webp|gif);base64")


def _validate_config(values):
    if not isinstance(values, dict) or values.keys() - DEFAULT_CONFIG.keys():
        raise ValueError("wiki.json 只允许 engine_path、backend、model_alias 和 disable_thinking 字段，禁止保存密钥。")
    config = {**DEFAULT_CONFIG, **values}
    path = config["engine_path"]
    if not isinstance(path, str) or (path and not path.isprintable()):
        raise ValueError("wiki.json 的 engine_path 必须是有效的路径字符串。")
    backend = config["backend"]
    if not isinstance(backend, str) or backend not in MODEL_PATTERNS:
        raise ValueError("wiki.json 的 backend 必须是 api 或 cursor-cli。")
    alias = config["model_alias"]
    if not isinstance(alias, str) or (alias and not MODEL_PATTERNS[backend].fullmatch(alias)):
        raise ValueError("wiki.json 的 model_alias 必须符合所选后端的模型名称格式。")
    if not isinstance(config["disable_thinking"], bool):
        raise ValueError("wiki.json 的 disable_thinking 必须是布尔值。")
    return config


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("wiki.json 含有重复字段。")
    return result


def load_config(root: Path) -> dict[str, str | bool]:
    """Read and validate the stored public configuration."""
    try:
        path = registry.safe_path(root, CONFIG_NAME)
        with registry.directory_fd(root) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=parent), encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("wiki.json 必须是独立的普通文件。")
                return _validate_config(json.load(stream, object_pairs_hook=_unique_fields))
    except FileNotFoundError:
        return DEFAULT_CONFIG.copy()
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("wiki.json 必须是有效的 UTF-8 JSON。") from None
    except OSError:
        raise ValueError("无法读取 wiki.json，请检查工作区权限。") from None


def save_config(root: Path, **changes: str | bool) -> dict[str, str | bool]:
    """Atomically update public fields, preserving concurrent updates to other fields."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        with registry.locked(root):
            config = _validate_config({**load_config(root), **changes})
            registry.write_json(registry.safe_path(root, CONFIG_NAME), config)
    except OSError:
        raise ValueError("无法保存 wiki.json，请检查工作区权限。") from None
    return config


def _redact_json(value, secret: str):
    if isinstance(value, str):
        return api_channel.redact(value, secret)
    if isinstance(value, list):
        return [_redact_json(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            api_channel.redact(key, secret): _redact_json(item, secret)
            for key, item in value.items()
        }
    return value


def _cursor_executable() -> str:
    explicit = os.environ.get("COLLAB_CURSOR", "").strip()
    if explicit:
        executable = shutil.which(os.path.expanduser(explicit))
        if executable:
            return os.path.abspath(executable)
        raise ValueError("未找到 cursor-cli 可执行文件，请安装 Cursor CLI 或设置 COLLAB_CURSOR。")
    cursor_env = os.environ.get("CURSOR_AGENT", "").strip()
    candidates = (
        *((cursor_env,) if cursor_env and cursor_env.lower() not in ("0", "1", "true", "false") else ()),
        "agent",
        "cursor-agent",
        runners.CURSOR_BIN,
    )
    for candidate in candidates:
        executable = shutil.which(os.path.expanduser(candidate))
        if executable:
            return os.path.abspath(executable)
    raise ValueError("未找到 cursor-cli 可执行文件，请安装 Cursor CLI 或设置 COLLAB_CURSOR。")


def _cursor_image(part, workspace: Path, index: int) -> str:
    if index > MAX_IMAGES:
        raise ValueError("cursor-cli 每次请求最多接收 4 张图片。")
    image = part.get("image_url")
    url = image.get("url") if isinstance(image, dict) else None
    header, _, encoded = url.partition(",") if isinstance(url, str) else ("", "", "")
    mime = IMAGE_DATA_HEADER.fullmatch(header)
    if not mime or not encoded:
        raise ValueError("图片必须是 PNG、JPEG、JPG、WebP 或 GIF 的 Base64 data URL。")
    if len(encoded) > MAX_ENCODED_IMAGE_BYTES:
        raise ValueError("单张图片不能超过 5 MiB。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError("图片的 Base64 编码无效。") from None
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("图片不能为空，且单张不能超过 5 MiB。")
    path = workspace / f"img_{index}.{mime[1]}"
    path.write_bytes(data)
    path.chmod(0o400)
    return path.name


def _cursor_prompt(messages, workspace: Path) -> str:
    if not isinstance(messages, list) or not messages:
        raise ValueError("cursor-cli 请求必须包含非空的 messages 列表。")
    sections = []
    images = []
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else None
        if role not in ("system", "user", "assistant"):
            raise ValueError("cursor-cli 消息角色必须是 system、user 或 assistant。")
        content = message.get("content")
        if isinstance(content, str):
            sections.extend((f"[{role}]", content))
            continue
        if not isinstance(content, list):
            raise ValueError("cursor-cli 消息内容必须是字符串或内容列表。")
        sections.append(f"[{role}]")
        for part in content:
            kind = part.get("type") if isinstance(part, dict) else None
            if kind == "text" and isinstance(part.get("text"), str):
                sections.append(part["text"])
            elif kind == "image_url":
                filename = _cursor_image(part, workspace, len(images) + 1)
                images.append(filename)
                sections.append(f"[图片：{filename}]")
            else:
                raise ValueError("cursor-cli 仅支持文本和 image_url 内容。")
    if images:
        rule = f"仅可读取当前 workspace 目录中的这些图片文件：{', '.join(images)}。严禁执行 shell 命令或修改任何文件。"
    else:
        rule = "严禁调用任何工具、执行 shell 命令或修改任何文件。"
    prompt = "\n".join((rule, "最终只输出消息要求的正文或 JSON。", "", *sections))
    if "\0" in prompt:
        raise ValueError("cursor-cli 消息不能包含空字符。")
    return prompt


def _cursor_content(output: str) -> str:
    output = output.strip()
    try:
        payload = json.loads(output)
    except ValueError:
        return output
    if isinstance(payload, dict):
        for field in ("result", "text", "message"):
            content = payload.get(field)
            if isinstance(content, dict):
                content = content.get("content")
            if isinstance(content, str):
                return content
    return output


def _kill_cursor(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class EphemeralModelBridge:
    """Expose just one authenticated chat endpoint for one child process."""

    def __init__(
        self, root: Path, alias: str, *, max_requests: int = 32,
        timeout: float = api_channel.UPSTREAM_TIMEOUT_SEC,
        backend: str = "api", disable_thinking: bool = False,
    ):
        if max_requests < 1 or not 0 < timeout < float("inf"):
            raise ValueError("回环桥的请求次数与时限必须为正数。")
        _validate_config({"backend": backend, "model_alias": alias, "disable_thinking": disable_thinking})
        if not alias:
            raise ValueError(CURSOR_MODEL_HINT if backend == "cursor-cli" else MODEL_HINT)
        self._backend = backend
        self._disable_thinking = disable_thinking
        self._model_id = alias
        if backend == "cursor-cli":
            self._cursor_bin = _cursor_executable()
        else:
            self._init_api(root, alias)
        self.token = secrets.token_urlsafe(32)
        self._timeout = timeout
        self._requests_left = max_requests
        self._lock = threading.Lock()
        self._cursor_idle = threading.Condition(self._lock)
        self._cursor_requests = 0
        self._cursor_processes = set()
        self._closed = threading.Event()
        self._used = False

    def _init_api(self, root: Path, alias: str):
        try:
            resolved = helper_models.resolve(root, alias)
            if resolved is None:
                raise ValueError
            row, self._key = resolved
            self._model_id = row["model_id"]
            self._upstream = api_channel.Upstream(
                self._key, base=row["base_url"], model_id=self._model_id,
            )
        except (ValueError, OSError, KeyError, TypeError):
            raise ValueError(f"无法加载 Wiki 模型或凭据。{MODEL_HINT}") from None

    def __enter__(self):
        with self._lock:
            if self._used:
                raise RuntimeError("回环桥只能启动一次。")
            self._used = True
        self._deadline = time.monotonic() + self._timeout
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_class())
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        try:
            self._thread.start()
        except BaseException:
            self._server.server_close()
            raise
        return self

    def __exit__(self, *_exc):
        with self._cursor_idle:
            self._closed.set()
            # Request handlers are daemon threads. Wait for their image directories before exiting.
            for process in self._cursor_processes:
                _kill_cursor(process)
            self._cursor_idle.wait_for(lambda: self._cursor_requests == 0)
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
        self._thread.join()

    def remaining(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def _reserve(self) -> int:
        with self._lock:
            if self._closed.is_set() or self.remaining() <= 0:
                return 504
            if not self._requests_left:
                return 429
            self._requests_left -= 1
            return 200

    def _cursor_completion(self, body):
        with self._cursor_idle:
            if self._closed.is_set() or self.remaining() <= 0:
                raise TimeoutError
            self._cursor_requests += 1
        try:
            with tempfile.TemporaryDirectory(prefix="collab-wiki-img-") as tmp:
                workspace = Path(tmp)
                workspace.chmod(0o700)
                prompt = _cursor_prompt(body.get("messages"), workspace)
                content = self._run_cursor(workspace, prompt)
        finally:
            with self._cursor_idle:
                self._cursor_requests -= 1
                self._cursor_idle.notify_all()
        return {
            "id": f"chatcmpl-{secrets.token_hex(16)}",
            "object": "chat.completion",
            "model": self._model_id,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
        }

    def _run_cursor(self, workspace: Path, prompt: str) -> str:
        # Keep model names beginning with "-" from being parsed as options.
        model_args = [f"--model={self._model_id}"] if self._model_id.startswith("-") else ["--model", self._model_id]
        argv = [
            self._cursor_bin, "--print", "--output-format", "json", "--mode", "ask",
            "--workspace", str(workspace), *model_args, prompt,
        ]
        with self._lock:
            if self._closed.is_set() or self.remaining() <= 0:
                raise TimeoutError
            process = subprocess.Popen(
                argv, cwd=workspace, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                env={key: os.environ[key] for key in BASE_CHILD_ENV if key in os.environ},
            )
            self._cursor_processes.add(process)
        try:
            with process:
                try:
                    output, _ = process.communicate(timeout=self.remaining())
                except subprocess.TimeoutExpired:
                    _kill_cursor(process)
                    raise
        finally:
            with self._lock:
                self._cursor_processes.remove(process)
        if self._closed.is_set():
            raise TimeoutError
        if process.returncode:
            raise OSError
        return _cursor_content(output)

    def _handler_class(self):
        bridge = self
        authorization = f"Bearer {self.token}".encode()

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(max(0.001, min(5.0, bridge.remaining())))
                super().setup()

            def log_message(self, *_args):
                pass

            def handle(self):
                try:
                    super().handle()
                except (ConnectionError, TimeoutError):
                    pass

            def _error(self, status, message):
                api_channel._send_json(self, status, {"error": {"message": message}})

            def do_GET(self):
                self._error(404, "未知路径")

            def do_POST(self):
                # BaseHTTPRequestHandler normalizes leading slashes in self.path.
                if self.requestline.split()[1] != CHAT_PATH:
                    self._error(404, "未知路径")
                    return
                headers = self.headers.get_all("Authorization", [])
                if len(headers) != 1 or not hmac.compare_digest(headers[0].encode(), authorization):
                    self._error(401, "本地令牌不正确")
                    return
                status = bridge._reserve()
                if status != 200:
                    self._error(status, "请求次数已用尽" if status == 429 else "回环桥已超时")
                    return
                lengths = self.headers.get_all("Content-Length", [])
                try:
                    if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
                        raise ValueError
                    if not lengths[0].isascii() or not lengths[0].isdecimal():
                        raise ValueError
                    length = int(lengths[0])
                    if length <= 0:
                        raise ValueError
                except ValueError:
                    self._error(400, "无效的请求体长度")
                    return
                max_body_bytes = CURSOR_MAX_BODY_BYTES if bridge._backend == "cursor-cli" else api_channel.MAX_BODY_BYTES
                if length > max_body_bytes:
                    self._error(413, "请求体过大")
                    return
                try:
                    raw = self.rfile.read(length)
                    body = json.loads(raw.decode("utf-8"))
                    if len(raw) != length or not isinstance(body, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    self._error(400, "请求体必须是合法的 JSON 对象")
                    return
                self._forward(body)

            def _forward(self, body):
                remaining = bridge.remaining()
                if bridge._closed.is_set() or remaining <= 0:
                    self._error(504, "回环桥已超时")
                    return
                if bridge._backend == "cursor-cli":
                    self._forward_cursor(body)
                    return
                body.update(model=bridge._model_id, stream=False)
                if bridge._disable_thinking:
                    body.setdefault("thinking", {"type": "disabled"})
                try:
                    response, _ = bridge._upstream.open("/chat/completions", body, timeout=remaining)
                    with response:
                        status = response.status
                        payload = json.loads(response.read().decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ValueError
                        payload = _redact_json(payload, bridge._key)
                except urllib.error.HTTPError as exc:
                    exc.close()
                    self._error(exc.code, "上游请求失败")
                    return
                except TimeoutError:
                    self._error(504, "上游请求超时")
                    return
                except (OSError, ValueError, http.client.HTTPException, RecursionError):
                    self._error(502, "上游请求失败")
                    return
                if bridge._closed.is_set() or bridge.remaining() <= 0:
                    self._error(504, "回环桥已超时")
                    return
                try:
                    api_channel._send_json(self, status, payload)
                except UnicodeEncodeError:
                    self._error(502, "上游返回的 JSON 编码无效")

            def _forward_cursor(self, body):
                try:
                    payload = bridge._cursor_completion(body)
                    if bridge._closed.is_set() or bridge.remaining() <= 0:
                        raise TimeoutError
                except (subprocess.TimeoutExpired, TimeoutError):
                    self._error(504, "cursor-cli 请求超时")
                except UnicodeError:
                    self._error(400, "cursor-cli 消息编码无效")
                except ValueError as exc:
                    self._error(400, str(exc))
                except (OSError, RecursionError):
                    self._error(502, "cursor-cli 请求失败，请检查本机登录状态及模型配置。")
                else:
                    api_channel._send_json(self, 200, payload)

        return Handler


def add_commands(parser):
    sub = parser.add_subparsers(dest="wiki_command", required=True)
    config = sub.add_parser("config", help="查看或设置 Wiki 引擎与模型后端", allow_abbrev=False)
    config.add_argument("--engine")
    config.add_argument("--backend", choices=MODEL_PATTERNS)
    thinking = config.add_mutually_exclusive_group()
    thinking.add_argument("--disable-thinking", action="store_true", default=None)
    thinking.add_argument("--allow-thinking", dest="disable_thinking", action="store_false")
    model = config.add_mutually_exclusive_group()
    model.add_argument("--model")
    model.add_argument("--clear-model", action="store_true")
    config.add_argument("--json", action="store_true")

    for name, help_text in (
        ("init", "初始化 Wiki"), ("status", "查看 Wiki 状态"),
        ("parsers", "查看可用解析器"), ("lint", "只读检查 Wiki"),
    ):
        sub.add_parser(name, help=help_text, allow_abbrev=False)
    sub.add_parser("read", help="读取页面", allow_abbrev=False).add_argument("slug")
    graph = sub.add_parser("graph", help="查看页面关系", allow_abbrev=False)
    graph.add_argument("start")
    graph.add_argument("--hops", type=int)
    graph.add_argument("--predicate")
    retrieve = sub.add_parser("retrieve", help="检索相关页面", allow_abbrev=False)
    retrieve.add_argument("question")
    retrieve.add_argument("--no-embed", action="store_true")
    retrieve.add_argument("--k", type=int)
    query = sub.add_parser("query", help="回答问题并给出引用", allow_abbrev=False)
    query.add_argument("question")
    query.add_argument("--model")
    query.add_argument("--no-embed", action="store_true")
    ingest = sub.add_parser("ingest", help="获准后将材料写入 Wiki", allow_abbrev=False)
    source = ingest.add_mutually_exclusive_group(required=True)
    source.add_argument("--path")
    source.add_argument("--text")
    ingest.add_argument("--title")
    ingest.add_argument("--media-type")
    ingest.add_argument("--model")
    ingest.add_argument("--yes", action="store_true")


def _engine_args(args):
    command = args.wiki_command
    argv = [command]
    for field in ("slug", "start", "hops", "predicate", "question", "k", "path", "text", "title", "media_type"):
        value = getattr(args, field, None)
        if value is not None:
            argv.extend(("--" + field.replace("_", "-"), str(value)))
    for flag in ("no_embed", "yes"):
        if getattr(args, flag, False):
            argv.append("--" + flag.replace("_", "-"))
    return argv


def _config_command(root, args):
    changes = {}
    if args.engine is not None:
        _validate_config({"engine_path": args.engine})
        changes["engine_path"] = str(Path(args.engine).expanduser().absolute()) if args.engine else ""
    if args.clear_model or args.model is not None:
        changes["model_alias"] = "" if args.clear_model else args.model
    if args.backend is not None:
        changes["backend"] = args.backend
    if args.disable_thinking is not None:
        changes["disable_thinking"] = args.disable_thinking
    config = save_config(root, **changes) if changes else load_config(root)
    if args.json:
        print(json.dumps(config, ensure_ascii=False))
    else:
        engine = os.environ.get("COLLAB_WIKI_BIN") or config["engine_path"]
        print(f"Wiki 引擎：{engine or '未配置'}")
        print(f"Wiki 后端：{config['backend']}")
        print(f"Wiki 模型：{config['model_alias'] or '未配置'}")
        print(f"Wiki 禁用 API 模型思考：{'是' if config['disable_thinking'] else '否'}")
    return 0


def _error(command, code, message, *, as_json=False):
    if as_json:
        print(json.dumps(
            {"ok": False, "command": command, "code": code, "message": message}, ensure_ascii=False,
        ))
    else:
        print(message, file=sys.stderr)


def dispatch(root: Path, args: argparse.Namespace) -> int:
    command = args.wiki_command
    if command == "ingest" and not args.yes:
        _error(command, "NOT_APPROVED", "写入 Wiki 需要授权，获准后请加上 --yes。", as_json=True)
        return 3
    try:
        if command == "config":
            return _config_command(root, args)
        config = load_config(root)
        needs_llm = command in ("query", "ingest")
        alias = getattr(args, "model", None)
        if alias is None:
            alias = config["model_alias"]
        backend = config["backend"]
        if needs_llm and not MODEL_PATTERNS[backend].fullmatch(alias):
            hint = CURSOR_MODEL_HINT if backend == "cursor-cli" else MODEL_HINT
            raise ValueError(f"Wiki 缺少有效的模型名称。{hint}")
        engine = os.environ.get("COLLAB_WIKI_BIN") or config["engine_path"]
        if not engine or not Path(engine).expanduser().is_file():
            raise ValueError(f"未找到 Wiki 引擎。{ENGINE_HINT}")
        node = shutil.which("node")
        if node is None:
            raise ValueError("未找到 Node.js，请安装 Node.js 并将 node 加入 PATH。")
        argv = [node, str(Path(engine).expanduser().absolute()), *_engine_args(args)]
        env = {key: os.environ[key] for key in CHILD_ENV if key in os.environ}
        env["LLM_WIKI_ROOT"] = str(registry.safe_path(root, "wiki"))
        if not needs_llm:
            return subprocess.run(argv, env=env).returncode
        with EphemeralModelBridge(root, alias, backend=backend, disable_thinking=config["disable_thinking"]) as bridge:
            env.update(
                WIKI_OPENAI_BASE_URL=bridge.base_url,
                WIKI_OPENAI_MODEL=alias,
                WIKI_OPENAI_API_KEY=bridge.token,
            )
            return subprocess.run(argv, env=env, timeout=bridge.remaining()).returncode
    except subprocess.TimeoutExpired:
        _error(command, "TIMEOUT", "Wiki 命令执行超时，回环桥已关闭。")
        return 1
    except ValueError as exc:
        _error(command, "CONFIG_ERROR", str(exc), as_json=getattr(args, "json", False))
        return 2
    except (OSError, RuntimeError):
        _error(command, "START_FAILED", "无法启动 Wiki 命令或回环桥，请检查 Node.js、引擎和工作区配置。")
        return 2
