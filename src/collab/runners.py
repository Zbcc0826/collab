"""按留言里的 call 块拉起 Codex、Antigravity、Cursor CLI 或通用 API 通道。"""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from collab import adapters, api_channel, availability, helper_models, projects, schema

# CLI 入口优先读取环境变量，再按 PATH 或标准位置查找。
_IMPORT_CODEX_BIN = "codex"
_IMPORT_AGY_PRINT = "agy-print.sh"
CODEX_BIN = _IMPORT_CODEX_BIN
AGY_PRINT = _IMPORT_AGY_PRINT
CURSOR_BIN = str(Path.home() / ".local/bin/agent")
DEFAULT_AGY_RELAY_DIR = str(Path.home() / ".local/share/collab/agy-relay/queue")
AGY_MODEL = "gemini-4-hydrogen-high"

# 直接塞进参数的提示词上限；更长的任务改为让 CLI 自己读文件。
MAX_PROMPT_CHARS = 100_000
MAX_OUTPUT_CHARS = 2_000_000
MAX_API_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_API_JSON_DEPTH = 64
RELAY_MAX_PROMPT_CHARS = 200_000
RELAY_POLL_INTERVAL_SEC = 0.25
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")

Runner = Callable[..., subprocess.CompletedProcess[str]]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]


class RunConflict(RuntimeError):
    """运行状态冲突，消息可直接返回给调用者。"""


class _OwnerStatus(Enum):
    ACTIVE = "active"
    EXITED = "exited"
    UNKNOWN = "unknown"


def _find_standard_bin(name: str, fallback: str) -> str:
    """优先从 PATH 查找可执行文件，再检查本机标准用户与 Homebrew 目录。"""
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        Path.home() / ".local/bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return fallback


def codex_bin() -> str:
    """Codex 可执行文件。"""
    override = (os.environ.get("COLLAB_CODEX") or "").strip()
    if override:
        return override
    if CODEX_BIN != _IMPORT_CODEX_BIN:
        return CODEX_BIN.strip()
    return _find_standard_bin("codex", CODEX_BIN)


def agy_print() -> str:
    """agy-print.sh。"""
    override = (os.environ.get("COLLAB_AGY") or "").strip()
    if override:
        return override
    if AGY_PRINT != _IMPORT_AGY_PRINT:
        return AGY_PRINT.strip()
    return _find_standard_bin("agy-print.sh", AGY_PRINT)


def cursor_bin() -> str:
    """Cursor CLI（agent）可执行文件。测试可用 COLLAB_CURSOR 替换。"""
    override = (os.environ.get("COLLAB_CURSOR") or "").strip()
    if override:
        return override
    return (shutil.which("agent") or CURSOR_BIN).strip()


def resolve_agy_relay_dir() -> Path | None:
    """按约定优先级决定 agy 是否走文件队列：

    - COLLAB_AGY_VIA_RELAY=0：强制直调 agy-print.sh
    - COLLAB_AGY_VIA_RELAY=1：强制走队列（优先 COLLAB_AGY_RELAY_DIR，否则默认队列目录）
    - 未设置时：仅当 COLLAB_AGY_RELAY_DIR 非空才走队列，否则直调
    - 其他值：抛出 ValueError 报配置错误
    """
    flag = (os.environ.get("COLLAB_AGY_VIA_RELAY") or "").strip()
    custom_dir = (os.environ.get("COLLAB_AGY_RELAY_DIR") or "").strip()
    if flag == "0":
        return None
    if flag == "1":
        return Path(custom_dir or DEFAULT_AGY_RELAY_DIR).expanduser()
    if flag == "":
        return Path(custom_dir).expanduser() if custom_dir else None
    raise ValueError(f"COLLAB_AGY_VIA_RELAY 只能为 0 或 1，当前为：{flag}")


def _validate_relay_agy_model(raw_model: str | None) -> str:
    model = (raw_model or AGY_MODEL).strip()
    if not _MODEL_RE.fullmatch(model):
        raise ValueError(f"agy 模型名不合法：{model}")
    return model


def _validate_relay_agy_mode(raw_mode: str | None) -> str:
    mode = (raw_mode or "").strip()
    if mode and mode not in schema.AGY_MODES:
        raise ValueError(f"agy 的 mode 只能省略、plan 或 accept-edits，当前为：{mode}")
    return mode


def _serialize_relay_json_bounded(payload: dict[str, Any], limit: int = MAX_OUTPUT_CHARS - 2) -> str:
    """将 relay 回包序列化为合法 JSON，并在超长前先裁剪长文本字段以防截断破坏 JSON。"""
    data = dict(payload)
    encoded = json.dumps(data, ensure_ascii=False)
    if len(encoded) <= limit:
        return encoded
    for key in ("text", "stderr_tail", "error"):
        val = data.get(key)
        if not isinstance(val, str) or not val:
            continue
        excess = len(encoded) - limit
        if excess <= 0:
            break
        suffix = "...[已截断]"
        keep = max(0, len(val) - excess - len(suffix) - 64)
        data[key] = val[:keep] + suffix
        data["truncated"] = True
        encoded = json.dumps(data, ensure_ascii=False)
    if len(encoded) <= limit:
        return encoded
    # 极端兜底：仅保留精简可解析信封
    minimal = {
        "id": data.get("id"),
        "ok": bool(data.get("ok")),
        "status": data.get("status"),
        "conversation_id": data.get("conversation_id"),
        "truncated": True,
    }
    if isinstance(data.get("error"), str):
        minimal["error"] = data["error"][:512]
    return json.dumps(minimal, ensure_ascii=False)


@contextmanager
def _locked_message(path: Path, token: str | None = None):
    # 保留锁文件，所有进程必须锁住同一个 inode。
    with path.with_suffix(".state.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        msg = schema.load_message(path)
        if token is not None and msg.get("run_token") != token:
            raise RunConflict("调用已由另一轮执行接管")
        yield msg


class _Run:
    def __init__(self, path: Path, token: str):
        self.path = path
        self.token = token

    def locked(self):
        return _locked_message(self.path, self.token)

    def active(self):
        with self.locked() as msg:
            return msg["status"] == "running"


def _job_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise RunConflict("无法确认停止：relay 作业句柄无效")
    return value


def _cancelled(msg):
    msg.update(status="cancelled", finished_at=schema.now_iso())


def _owner_status(path: Path, token: str | None) -> _OwnerStatus:
    # 调用方持有状态锁，run_saved 无法在检查期间发布新的 owner。
    with path.with_suffix(".owner.lock").open("a+b") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            status = _OwnerStatus.ACTIVE
        else:
            status = _OwnerStatus.EXITED
        owner.seek(0)
        if not isinstance(token, str) or not token or not token.isascii():
            return _OwnerStatus.UNKNOWN
        if owner.read(len(token) + 1) != token.encode("ascii"):
            return _OwnerStatus.UNKNOWN
        return status


def _confirm_local_exit(msg: dict[str, Any]) -> None:
    call = msg.get("call")
    if not isinstance(call, dict) or call.get("cli") in (None, "", "api") or "relay_dir" in msg:
        raise RunConflict("无法确认停止：缺少可核实的本地运行句柄，请人工核查")
    stage = msg.get("runner_stage")
    if stage == "pre_spawn" and "runner_pid" not in msg:
        return
    if stage == "spawning":
        raise RunConflict("无法确认停止：子进程可能已启动，缺少可核实的进程组，请人工核查")
    pgid = msg.get("runner_pid")
    if stage != "spawned" or type(pgid) is not int or not 0 < pgid < 2**31:
        raise RunConflict("无法确认停止：缺少可核实的本地运行句柄，请人工核查")
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return
    except PermissionError as exc:
        raise RunConflict("无法确认停止：无权探测目标进程组，请人工核查") from exc
    except OSError as exc:
        raise RunConflict("无法确认停止：进程组探测失败，请人工核查") from exc
    raise RunConflict("无法确认停止：目标进程组仍存活，请人工核查")


def _relay_finished(queue, job):
    try:
        reply = json.loads((queue / "outbox" / f"{job}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return False
    return isinstance(reply, dict) and reply.get("id") == job and isinstance(reply.get("ok"), bool)


def cancel_call(root: Path, message_id: str, reason: str = "") -> dict[str, Any]:
    if not isinstance(reason, str) or len(reason) > schema.CANCEL_REASON_MAX:
        raise ValueError(f"reason 必须是不超过 {schema.CANCEL_REASON_MAX} 字的字符串")
    path, observed = schema.find_message(root, message_id)
    with _locked_message(path, observed.get("run_token")) as msg:
        if msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以中止")
        state = msg.get("status")
        if state == "cancelled":
            return msg
        if state in (None, "", "open", "pending"):
            _cancelled(msg)
        elif state in ("running", "cancelling"):
            owner = _owner_status(path, msg.get("run_token"))
            if owner is _OwnerStatus.UNKNOWN:
                raise RunConflict("无法确认停止：无法核实运行宿主归属，请人工核查")
            if "relay_job_id" in msg:
                job = _job_id(msg["relay_job_id"])
                if not msg.get("relay_dir"):
                    raise RunConflict("无法确认停止：缺少 relay 归属信息，请人工核查")
                queue = Path(msg["relay_dir"])
                try:
                    (queue / "inbox" / f"{job}.json").unlink()
                except FileNotFoundError:
                    if _relay_finished(queue, job):
                        _cancelled(msg)
                    else:
                        flags = queue / "cancel"
                        flags.mkdir(exist_ok=True)
                        (flags / f"{job}.flag").touch()
                        msg["status"] = "cancelling"
                else:
                    _cancelled(msg)
            elif owner is _OwnerStatus.ACTIVE:
                msg["status"] = "cancelling"
            else:
                _confirm_local_exit(msg)
                _cancelled(msg)
        elif state in ("done", "error"):
            raise RunConflict(f"当前状态 {state} 不可中止")
        else:
            raise RunConflict("当前状态不可中止")
        if state != "cancelling":
            msg.update(cancel_requested_at=schema.now_iso(), cancel_reason=reason)
        elif msg["status"] == "cancelled":
            msg.setdefault("cancel_requested_at", schema.now_iso())
            msg.setdefault("cancel_reason", reason)
        schema.write_message(path, msg)
        return msg


def run_agy_via_relay(
    call: dict[str, Any],
    relay_dir: Path,
    *,
    clock: Clock = time.monotonic,
    sleeper: Sleeper = time.sleep,
    run: _Run | None = None,
    poll_interval: float = RELAY_POLL_INTERVAL_SEC,
) -> tuple[int, str, str]:
    """通过 agy-relay 文件队列（inbox -> outbox）执行 agy 调用。"""
    mode = _validate_relay_agy_mode(call.get("mode"))
    model = _validate_relay_agy_model(call.get("model"))
    inbox = relay_dir / "inbox"
    outbox = relay_dir / "outbox"
    if not inbox.is_dir():
        return 1, "", f"agy-relay inbox 目录不存在或不可访问：{inbox}"
    if not outbox.is_dir():
        return 1, "", f"agy-relay outbox 目录不存在或不可访问：{outbox}"

    prompt_text = Path(call["input_path"]).read_text(encoding="utf-8")
    if not prompt_text.strip():
        return 1, "", f"任务文件为空：{call['input_path']}"
    if len(prompt_text) > RELAY_MAX_PROMPT_CHARS:
        return 1, "", f"任务文件超过 relay 上限（{RELAY_MAX_PROMPT_CHARS} 字符）：{len(prompt_text)}"

    timeout_sec = int(call["timeout_sec"])
    job_id = _job_id(uuid.uuid4().hex)
    request_obj: dict[str, Any] = {
        "model": model,
        "prompt": prompt_text,
        "cwd": call["cwd"],
        "timeout_sec": timeout_sec,
    }
    if mode:
        request_obj["mode"] = mode

    # 同目录写非 .json 临时文件再原子 os.replace 发布，避免消费者读到半成品
    tmp_path = inbox / f".{job_id}.tmp"
    final_path = inbox / f"{job_id}.json"
    out_path = outbox / f"{job_id}.json"
    started = clock()
    try:
        tmp_path.write_text(json.dumps(request_obj, ensure_ascii=False), encoding="utf-8")
        if run:
            with run.locked() as msg:
                if msg["status"] != "running":
                    tmp_path.unlink()
                    return 1, "", "已请求中止"
                msg.update(relay_job_id=job_id, relay_dir=str(relay_dir.resolve()))
                schema.write_message(run.path, msg)
                os.replace(tmp_path, final_path)
        else:
            os.replace(tmp_path, final_path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return 1, "", f"写入 agy-relay inbox 失败（{inbox}）：{exc}"

    deadline = started + timeout_sec
    while True:
        if run:
            with run.locked() as msg:
                if msg["status"] == "cancelled":
                    return 1, "", "已中止"
        if out_path.is_file():
            try:
                raw_text = out_path.read_text(encoding="utf-8")
            except OSError as exc:
                return 1, "", f"读取 agy-relay outbox 失败（{out_path}）：{exc}"
            if raw_text.strip():
                try:
                    payload = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    if clock() < deadline:
                        sleeper(min(poll_interval, max(0.0, deadline - clock())))
                        continue
                    return 1, "", f"agy-relay 回包 JSON 损坏（job_id={job_id}）：{exc}"
                if not isinstance(payload, dict):
                    return 1, "", f"agy-relay 回包不是 JSON 对象（job_id={job_id}）"
                if payload.get("id") != job_id:
                    return 1, "", f"agy-relay 回包 id 不匹配：期望 {job_id}，实际 {payload.get('id')!r}"
                ok_val = payload.get("ok")
                if not isinstance(ok_val, bool):
                    return 1, "", f"agy-relay 回包 ok 字段必须为布尔值（job_id={job_id}），实际 {ok_val!r}"
                serialized = _serialize_relay_json_bounded(payload)
                if ok_val:
                    return 0, serialized, ""
                diag = (
                    (payload.get("stderr_tail") or "").strip()
                    or (payload.get("error") or "").strip()
                    or f"agy-relay 执行失败（status={payload.get('status') or 'ERROR'}, job_id={job_id}）"
                )
                return 1, serialized, diag
        now = clock()
        if now >= deadline:
            return 124, "", f"agy-relay 等待结果超时（{timeout_sec}s，job_id={job_id}）"
        sleeper(min(poll_interval, deadline - now))


def prompt_from_input(path: Path) -> str:
    """读取任务文件。过长时只把路径交给对方，避免撑破命令行。"""
    text = path.read_text(encoding="utf-8")
    if len(text) > MAX_PROMPT_CHARS:
        return f"请阅读并完成任务文件，把最终答复打印到标准输出。\n任务文件：{path}\n"
    return "请完成下面的任务，并把最终答复打印到标准输出。\n\n" + text


def clip_output(text: str) -> str:
    """截断过长的标准输出。"""
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n...[输出过长，已截断]\n"


def codex_argv(call: dict[str, Any], prompt: str) -> list[str]:
    """Codex 非交互执行参数。不使用 shell。"""
    return [
        codex_bin(),
        "--ask-for-approval",
        "never",
        "exec",
        "--sandbox",
        call.get("sandbox") or "read-only",
        "--skip-git-repo-check",
        prompt,
    ]


def agy_argv(call: dict[str, Any]) -> list[str]:
    """Antigravity 封装脚本参数。禁止跳过权限确认。"""
    argv = [
        agy_print(),
        "--cwd",
        call["cwd"],
        "--model",
        call.get("model") or AGY_MODEL,
        "--format",
        "json",
        "--timeout",
        f"{int(call['timeout_sec'])}s",
    ]
    if call.get("mode"):
        argv.extend(["--mode", call["mode"]])
    argv.extend(["--prompt-file", call["input_path"]])
    if "--dangerously-skip-permissions" in argv:
        raise RuntimeError("不允许跳过 agy 的权限确认")
    return argv


def cursor_argv(call: dict[str, Any], prompt: str) -> list[str]:
    """cursor-cli 非交互参数。默认 --mode plan 只读，执行期复核 sandbox 契约，绝不放行 --force / --yolo。"""
    mode = (call.get("mode") or "plan").strip()
    sandbox = (call.get("sandbox") or "read-only").strip()
    if mode not in schema.CURSOR_MODES:
        raise ValueError(f"cursor-cli 的 mode 只能是 {'、'.join(schema.CURSOR_MODES)}：{mode}")
    if mode == "edit" and sandbox != "workspace-write":
        raise ValueError("cursor-cli 要改文件时，mode 用 edit，并且 sandbox 用 workspace-write")
    if mode != "edit" and sandbox != "read-only":
        raise ValueError("cursor-cli 的 plan 和 ask 只能使用 read-only")
    argv = [
        cursor_bin(),
        "--print",
        "--output-format",
        "json",
        "--trust",
        "--workspace",
        call["cwd"],
    ]
    if mode in ("plan", "ask"):
        argv.extend(["--mode", mode])
    if call.get("model"):
        argv.extend(["--model", str(call["model"])])
    argv.append(prompt)
    if "--force" in argv or "--yolo" in argv:
        raise RuntimeError("不允许给 cursor-cli 添加 --force 或 --yolo")
    return argv


def cursor_login_error(bin_path: str) -> str | None:
    """执行前确认本机 agent 已登录。未登录时立刻返回，不启动任务。"""
    try:
        completed = subprocess.run(
            [bin_path, "status", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "确认 cursor-cli 登录状态超时。请在本机执行 agent status。"
    except OSError as exc:
        return f"无法启动 cursor-cli 检查登录：{exc}"
    if completed.returncode != 0:
        return "cursor-cli 未登录。请在本机执行 agent login 后再跑这条调用。"
    try:
        data = json.loads(completed.stdout or "")
    except json.JSONDecodeError:
        return "cursor-cli 登录状态无法解析。请在本机执行 agent status。"
    if not isinstance(data, dict) or not data.get("isAuthenticated"):
        return "cursor-cli 未登录。请在本机执行 agent login 后再跑这条调用。"
    return None


def _stop_group(proc):
    # 在升级信号前保留进程句柄和未回收的组长，防止 PID 复用。
    if proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            time.sleep(2)
            os.killpg(proc.pid, signal.SIGKILL)
        except PermissionError:
            # macOS can deny signalling a group containing only a zombie.
            if proc.poll() is None:
                raise
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise
        except ProcessLookupError:
            pass
    return proc.communicate()


def _owned_process(argv, cwd, timeout, run):
    with run.locked() as msg:
        if msg["status"] != "running":
            return 1, "", "已请求中止"
        msg["runner_stage"] = "pre_spawn"
        schema.write_message(run.path, msg)
    deadline = time.monotonic() + timeout
    with run.locked() as msg:
        if msg["status"] != "running":
            return 1, "", "已请求中止"
        # Popen 可能已经创建子进程，但宿主来不及登记进程组。
        msg["runner_stage"] = "spawning"
        schema.write_message(run.path, msg)
    with subprocess.Popen(argv, cwd=cwd, start_new_session=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            with run.locked() as msg:
                msg.update(runner_stage="spawned", runner_pid=proc.pid)
                schema.write_message(run.path, msg)
            while run.active():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    out, err = _stop_group(proc)
                    return 124, out, err or "执行超时"
                try:
                    out, err = proc.communicate(timeout=min(0.2, remaining))
                    return proc.returncode, out, err
                except subprocess.TimeoutExpired:
                    continue
            _stop_group(proc)
            return 1, "", "已请求中止"
        except BaseException:
            _stop_group(proc)
            raise


def _run_process(argv: list[str], cwd: str, timeout: int, runner: Runner | None, run_state: _Run | None) -> tuple[int, str, str]:
    if run_state and runner is None:
        return _owned_process(argv, cwd, timeout, run_state)
    run = runner or subprocess.run
    try:
        completed = run(
            argv,
            cwd=cwd,
            timeout=timeout,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return 124, out, err or "执行超时"
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量：{value}")


def _check_api_json_depth(raw: bytes) -> None:
    # Bound nesting before the version-dependent JSON decoder sees it.
    in_string = False
    escaped = -1
    depth = 0
    for token in re.finditer(rb'["\\{}\[\]]', raw):
        char = token[0]
        if token.start() == escaped:
            continue
        if char == b'"':
            in_string = not in_string
        elif in_string:
            if char == b"\\":
                escaped = token.end()
        elif char in (b"{", b"["):
            depth += 1
            if depth > MAX_API_JSON_DEPTH:
                raise ValueError("JSON 嵌套超过最大深度")
        else:
            depth -= 1


def _complete_api(model: str | None, prompt: str, timeout: int, *, root: Path | None = None) -> str:
    """按独立绑定的 (key, base_url, model) 或默认 API 环境变量调用 OpenAI 兼容接口，只返回正文。"""
    ws_root = root or schema.workspace_root()
    target_model = (model or "").strip()
    config = helper_models.resolve(ws_root, target_model.lower()) if target_model else None
    if config is not None:
        row, api_key = config
        target_model = row["model_id"]
        upstream = api_channel.Upstream(api_key, base=row["base_url"], model_id=target_model, timeout=timeout)
    else:
        base_url, api_key, env_model = api_channel.load_default_api_config()
        target_model = target_model or (env_model or "")
        if not target_model:
            raise ValueError("cli=api 必须指定 --model（已绑定 alias 或设置 COLLAB_API_MODEL）")
        upstream = api_channel.Upstream(api_key, base=base_url, model_id=target_model, timeout=timeout)
    try:
        response, _prepared = upstream.open(
            "/chat/completions",
            {
                "model": target_model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": api_channel.DEFAULT_MAX_TOKENS,
                "stream": False,
            },
            timeout=timeout,
        )
        with closing(response):
            raw = response.read(MAX_API_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(f"API 通道 HTTP {exc.code}") from None
    except (ValueError, OSError, http.client.HTTPException):
        raise RuntimeError("API 通道请求失败") from None

    if len(raw) > MAX_API_RESPONSE_BYTES:
        raise RuntimeError("API 通道响应超过最大字节限制")
    try:
        _check_api_json_depth(raw)
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise RuntimeError("API 通道响应不是有效的 JSON") from None
    choices = payload.get("choices") if isinstance(payload, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict):
        raise RuntimeError("API 通道响应缺少有效的 choices[0].message 对象")
    return api_channel.redact(api_channel.message_text(message), api_key)


def cursor_result_text(stdout: str) -> tuple[str, bool]:
    """从 agent --output-format json 取出最终答复。认不出结果对象时保留原输出。"""
    text = stdout or ""
    parsed = None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ("result" in obj or "is_error" in obj):
            parsed = obj
            break
    if parsed is None:
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return text, False
        if not isinstance(obj, dict):
            return text, False
        parsed = obj
    is_error = bool(parsed.get("is_error"))
    result = parsed.get("result")
    if isinstance(result, str) and result.strip():
        return result, is_error
    if is_error:
        err = parsed.get("error") or parsed.get("message") or text
        return err if isinstance(err, str) else text, True
    return text, is_error


def execute_call(
    call: dict[str, Any],
    *,
    root: Path | None = None,
    run_state: _Run | None = None,
    runner: Runner | None = None,
    api_complete: Callable[[str, str, int], str] | None = None,
    plan_complete: Callable[[str, str, int], str] | None = None,
    clock: Clock = time.monotonic,
    sleeper: Sleeper = time.sleep,
) -> tuple[int, str, str]:
    """执行 call，返回退出码、标准输出和标准错误。"""
    cli = call["cli"]
    timeout = int(call["timeout_sec"])
    if cli == "codex":
        prompt = prompt_from_input(Path(call["input_path"]))
        return _run_process(codex_argv(call, prompt), call["cwd"], timeout, runner, run_state)
    if cli == "agy":
        relay_dir = resolve_agy_relay_dir()
        if relay_dir is not None:
            return run_agy_via_relay(call, relay_dir, clock=clock, sleeper=sleeper, run=run_state)
        return _run_process(agy_argv(call), call["cwd"], timeout, runner, run_state)
    if cli == "cursor-cli":
        # 测试注入 runner 时不访问本机登录。正式执行先确认 agent 已登录。
        if runner is None:
            login_error = cursor_login_error(cursor_bin())
            if login_error:
                return 1, "", login_error
        prompt = prompt_from_input(Path(call["input_path"]))
        code, stdout, stderr = _run_process(cursor_argv(call, prompt), call["cwd"], timeout, runner, run_state)
        text, is_error = cursor_result_text(stdout)
        if code == 0 and is_error:
            return 1, text, stderr or text
        return code, text, stderr
    if cli == "api":
        try:
            prompt = prompt_from_input(Path(call["input_path"]))
            hook = api_complete or plan_complete
            if hook is not None:
                text = hook(call.get("model") or "", prompt, timeout)
            else:
                text = _complete_api(call.get("model"), prompt, timeout, root=root)
        except (OSError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            return 1, "", str(exc)
        return 0, text, ""
    adapter = adapters.get_runner(root or schema.workspace_root(), str(cli))
    if adapter is not None:
        prompt = prompt_from_input(Path(call["input_path"]))
        argv = adapters.render_argv(adapter, call, prompt)
        code, stdout, stderr = _run_process(argv, call["cwd"], timeout, runner, run_state)
        text, is_error = adapters.extract_result_text(adapter, stdout)
        if code == 0 and is_error:
            return 1, text, stderr or text
        return code, text, stderr
    raise ValueError(f"不能执行的 cli：{cli}")


_REPORT_SUMMARY_CHARS = 300
_SECRET_ENV_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_SECRET_FIELD = r"authorization|x-api-key|api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password"
_SECRET_FIELD_RE = re.compile(_SECRET_FIELD, re.IGNORECASE)
_BEARER_RE = re.compile(r"(\bBearer[ \t]+)[A-Za-z0-9._\-/+=]+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    rf"((?<![\w-])(?P<quote>['\"]?)(?:{_SECRET_FIELD})(?P=quote)\s*[:=]\s*(?:Bearer[ \t]+|Basic[ \t]+)?)"
    r"(\"(?:[^\"\\\r\n]|\\[^\r\n])*\\?|'(?:[^'\\\r\n]|\\[^\r\n])*\\?"
    r"|[^\s,;\"'\]}]+)",
    re.IGNORECASE,
)
_URL_AUTH_RE = re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_GH_TOKEN_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")


def _calc_duration_sec(started_at: Any, finished_at: Any) -> int | None:
    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return None
    try:
        start_dt = datetime.fromisoformat(started_at.strip().replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(finished_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if start_dt.tzinfo is None:
        start_dt = start_dt.astimezone()
    if end_dt.tzinfo is None:
        end_dt = end_dt.astimezone()
    return max(0, int(round((end_dt - start_dt).total_seconds())))


def _redact_text(text: str) -> str:
    """Mask credentials before callers truncate or format the text."""
    cleaned = text or ""
    for env_k, env_v in os.environ.items():
        if env_k.upper().endswith(_SECRET_ENV_SUFFIXES) and isinstance(env_v, str) and len(env_v) >= 8:
            if env_v in cleaned:
                cleaned = cleaned.replace(env_v, "***")
    cleaned = _URL_AUTH_RE.sub(r"\1***:***@", cleaned)
    # Keep the opening quote. The pattern also covers excerpts cut before the closing quote.
    cleaned = _KV_SECRET_RE.sub(
        lambda match: match[1] + (match[3][0] if match[3][0] in "\"'" else "") + "***",
        cleaned,
    )
    cleaned = _BEARER_RE.sub(r"\1***", cleaned)
    cleaned = _OPENAI_KEY_RE.sub("sk-***", cleaned)
    cleaned = _GOOGLE_KEY_RE.sub("AIza***", cleaned)
    cleaned = _GH_TOKEN_RE.sub("gh_***", cleaned)
    cleaned = _AWS_KEY_RE.sub("AKIA***", cleaned)
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", cleaned)


def _redact_summary(text: str) -> str:
    cleaned = _redact_text(text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > _REPORT_SUMMARY_CHARS:
        cleaned = cleaned[: _REPORT_SUMMARY_CHARS - 3] + "..."
    return cleaned[: schema.REPORT_SUMMARY_MAX]


def _extract_json_text(raw: str, *, error_mode: bool = False) -> str | None:
    stripped = raw.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    keys = ("stderr_tail", "error", "result", "text") if error_mode else ("text", "result", "error")
    for key in keys:
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _is_within_workspace(root: Path, raw_path: Any) -> bool:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    path = Path(raw_path)
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve()
        base = root.resolve()
    except OSError:
        return False
    return resolved == base or base in resolved.parents


def _read_workspace_output(root: Path, raw_path: Any) -> str:
    """回执摘要只读协作目录里的产出。目录外的文件留在磁盘上，不抄进邮件。"""
    if not _is_within_workspace(root, raw_path):
        return ""
    path = Path(raw_path)
    if not path.is_file():
        return ""
    try:
        return path.resolve().read_text(encoding="utf-8", errors="replace")[:32_768]
    except OSError:
        return ""


def _extract_report_summary(root: Path, final_msg: dict[str, Any], *, stdout: str = "", stderr: str = "") -> str:
    status = final_msg.get("status")
    out_path = (final_msg.get("call") or {}).get("output_path")
    outside_output = isinstance(out_path, str) and bool(out_path.strip()) and not _is_within_workspace(root, out_path)

    if status == "cancelled":
        reason = str(final_msg.get("cancel_reason") or "").strip()
        raw = f"已中止：{reason}" if reason else "任务已中止"
        return _redact_summary(raw)

    if status == "error":
        tail = str(final_msg.get("stderr_tail") or "").strip() or (stderr or "").strip()
        if not tail and stdout and not outside_output:
            tail = _extract_json_text(stdout, error_mode=True) or stdout.strip()
        if not tail:
            code = final_msg.get("exit_code")
            tail = f"执行失败 (exit_code={code})" if code is not None else "执行失败"
        return _redact_summary(tail)

    if outside_output:
        return "已完成（产出位于协作目录外，不摘录正文）"

    raw_out = stdout or ""
    if not raw_out.strip():
        raw_out = _read_workspace_output(root, out_path)
    extracted = _extract_json_text(raw_out, error_mode=False) if raw_out.strip() else None
    candidate = extracted if extracted is not None else raw_out
    summary = _redact_summary(candidate)
    return summary or "已完成（无文本输出）"


def _deliver_report_safe(
    root: Path,
    final_msg: dict[str, Any],
    *,
    stdout: str = "",
    stderr: str = "",
) -> None:
    """向原 call 发起方自动投递 kind=report 回执；任何失败均不影响原 call 终态。"""
    if final_msg.get("kind") != "call":
        return
    status = final_msg.get("status")
    if status not in schema.REPORT_STATUSES:
        return
    try:
        call_block = final_msg.get("call") if isinstance(final_msg.get("call"), dict) else {}
        orig_subject = str(final_msg.get("subject") or final_msg.get("id") or "call").strip()
        prefix = "回执："
        max_orig = schema.SUBJECT_MAX - len(prefix)
        subj = prefix + (orig_subject[: max_orig - 3] + "..." if len(orig_subject) > max_orig else orig_subject)
        exit_code = final_msg.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            exit_code = None
        duration_sec = _calc_duration_sec(final_msg.get("started_at"), final_msg.get("finished_at"))
        summary = _extract_report_summary(root, final_msg, stdout=stdout, stderr=stderr)
        raw_report = {
            "v": 1,
            "kind": "report",
            "from": final_msg["to"],
            "to": final_msg["from"],
            "subject": subj,
            "body": "",
            "relates_to": final_msg["id"],
            "tags": [],
            "project": projects.project_of(final_msg),
            "report": {
                "target_id": final_msg["id"],
                "status": status,
                "exit_code": exit_code,
                "duration_sec": duration_sec,
                "output_path": str(call_block.get("output_path") or ""),
                "summary": summary,
            },
        }
        schema.post_message(root, raw_report)
    except Exception:
        return


def run_saved(
    root: Path,
    message_id: str,
    *,
    force: bool = False,
    no_feedback: bool = False,
    runner: Runner | None = None,
    api_complete: Callable[[str, str, int], str] | None = None,
    plan_complete: Callable[[str, str, int], str] | None = None,
    clock: Clock = time.monotonic,
    sleeper: Sleeper = time.sleep,
) -> dict[str, Any]:
    """执行一条已投递的 call，把标准输出写入 output_path，并回写状态。"""
    path, _ = schema.find_message(root, message_id)
    run = _Run(path, uuid.uuid4().hex)
    with path.with_suffix(".owner.lock").open("a+") as owner:
        with _locked_message(path) as msg:
            if msg.get("kind") != "call":
                raise ValueError("只有 kind=call 的留言可以执行")
            status = msg.get("status")
            if status in ("running", "cancelling", "cancelled"):
                raise RuntimeError(f"当前状态 {status} 不可执行")
            if status == "done" and not force:
                raise RuntimeError("这条调用已经完成。要重跑请加 --force")
            call = msg["call"]
            schema.require_under_home(Path(call["input_path"]))
            output = schema.require_under_home(Path(call["output_path"]))
            schema.require_under_home(Path(call["cwd"]))
            if output.exists() and not call.get("overwrite") and not force:
                raise RuntimeError(f"产出已存在，未覆盖：{output}")
            if not force:
                avail = availability.check_agent(root, msg["to"])
                if not avail["available"]:
                    raise RuntimeError(availability.format_unavailable_message(msg["to"], avail))
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("这条调用正在执行") from exc
            owner.truncate(0)
            owner.write(run.token)
            owner.flush()
            for field in schema.RUN_FIELDS | {"finished_at", "exit_code", "stderr_tail"}:
                msg.pop(field, None)
            msg.update(status="running", run_token=run.token, started_at=schema.now_iso())
            schema.write_message(path, msg)
        try:
            code, stdout, stderr = execute_call(call, root=root, runner=runner, api_complete=api_complete,
                                                plan_complete=plan_complete, clock=clock, sleeper=sleeper,
                                                run_state=run)
            text = clip_output(stdout)
            if text and not text.endswith("\n"):
                text += "\n"
            stderr_tail = _redact_text(stderr)[-1200:]
            final_msg: dict[str, Any] | None = None
            while True:
                with run.locked() as msg:
                    if msg["status"] == "running":
                        output.write_text(text, encoding="utf-8")
                        msg.update(status="done" if code == 0 else "error", exit_code=code,
                                   finished_at=schema.now_iso(), stderr_tail=stderr_tail)
                    elif msg["status"] == "cancelling":
                        if "relay_job_id" not in msg or _relay_finished(Path(msg["relay_dir"]), msg["relay_job_id"]):
                            _cancelled(msg)
                    if msg["status"] != "cancelling":
                        schema.write_message(path, msg)
                        final_msg = msg
                        break
                # A local timeout cannot confirm that a claimed relay job stopped.
                sleeper(RELAY_POLL_INTERVAL_SEC)
            if final_msg is not None and final_msg.get("status") == "error" and code != 0:
                availability.record_quota_error_if_detected(
                    root, final_msg["to"], stderr=stderr or "", stdout=stdout or ""
                )
            if not no_feedback and final_msg is not None:
                _deliver_report_safe(root, final_msg, stdout=stdout or "", stderr=stderr or "")
            return final_msg
        except Exception as exc:
            target_agent = None
            final_status = None
            final_err_msg: dict[str, Any] | None = None
            with run.locked() as msg:
                if msg["status"] == "running":
                    msg.update(status="error", finished_at=schema.now_iso())
                elif msg["status"] == "cancelling" and "relay_job_id" not in msg:
                    if msg.get("runner_stage") in ("spawning", "spawned"):
                        try:
                            _confirm_local_exit(msg)
                        except RunConflict:
                            pass
                        else:
                            _cancelled(msg)
                    else:
                        _cancelled(msg)
                schema.write_message(path, msg)
                target_agent = msg.get("to")
                final_status = msg.get("status")
                final_err_msg = dict(msg)
            if final_status == "error" and target_agent:
                availability.record_quota_error_if_detected(root, target_agent, stderr=str(exc))
            if not no_feedback and final_err_msg is not None and final_status in schema.REPORT_STATUSES:
                _deliver_report_safe(root, final_err_msg, stderr=str(exc))
            raise
