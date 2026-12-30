"""按留言里的 call 块拉起 Codex、Antigravity、Cursor CLI 或通用 API 通道。"""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import uuid
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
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
MAX_RUNNER_LOG_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
DEFAULT_STARTING_TTL_SEC = 10.0
DEFAULT_HANDSHAKE_TIMEOUT_SEC = 4.0
MAX_RUN_HISTORY = 32
MAX_IDEMPOTENCY_KEYS = 64
_MAX_TRACKED_WORKERS = 64
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")

Runner = Callable[..., subprocess.CompletedProcess[str]]
Clock = Callable[[], float]
Sleeper = Callable[[float], None]

_DETACHED_LOCK = threading.Lock()
_DETACHED_PROCS: list[subprocess.Popen[Any]] = []


class RunConflict(RuntimeError):
    """运行状态冲突，消息可直接返回给调用者。"""

    def __init__(self, message: str, *, code: str = "run_conflict", run_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.run_id = run_id


class AlreadyRunningError(RunConflict):
    """工单当前已在占位、执行或中止中。"""

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message, code="already_running", run_id=run_id)


class ManualDispatchError(RunConflict):
    """工单标记为 manual，禁止 watch 自动分发。"""

    def __init__(self, message: str = "工单已标记为 manual，跳过自动分发") -> None:
        super().__init__(message, code="manual_dispatch")


class ExpectedRunMismatchError(RunConflict):
    """预期轮次或快照版本不匹配。"""

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message, code="expected_run_mismatch", run_id=run_id)


class StartUnconfirmedError(RunConflict):
    """握手窗口内无法最终确认是否已被 worker 认领。"""

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message, code="start_unconfirmed", run_id=run_id)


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
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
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
def _walk_dir_fd(
    root: Path,
    rel_parts: tuple[str, ...],
    *,
    create: bool = False,
    mode: int = 0o700,
):
    """从可信 root 逐级按目录 fd 打开，全程 O_NOFOLLOW 并校验目录与 UID 归属。"""
    trusted_root = Path(root).resolve()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(trusted_root, dir_flags)
    try:
        st = os.fstat(cur_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise PermissionError("协作根目录权限或归属不安全")
        for part in rel_parts:
            if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
                raise ValueError(f"非法相对目录段：{part!r}")
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, mode, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
            st = os.fstat(cur_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
                raise PermissionError(f"目录权限或归属不安全：{part}")
        yield cur_fd
    finally:
        os.close(cur_fd)


def _relative_from_root(path: Path, root: Path | None) -> tuple[Path, Path]:
    base_raw = root if root is not None else path.parent.parent.parent
    trusted_root = base_raw.resolve()
    try:
        rel = path.relative_to(base_raw)
    except ValueError:
        rel = path.relative_to(trusted_root)
    return trusted_root, rel


def _open_lock_file_raw(
    path: Path,
    suffix: str,
    *,
    root: Path | None = None,
) -> int:
    """经逐级 O_NOFOLLOW 目录 fd 链打开锁文件并返回已校验的 fd（不包裹 yield 以免吞掉业务异常）。"""
    lock_path = path.with_suffix(suffix)
    try:
        trusted_root, rel = _relative_from_root(lock_path, root)
        parts = rel.parent.parts
        name = rel.name
        if not name or name in (".", "..") or "\x00" in name:
            raise RunConflict("锁文件名无效", code="unsafe_lock_file")
        with _walk_dir_fd(trusted_root, parts, create=False) as dir_fd:
            file_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(name, file_flags, 0o600, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                    raise RunConflict("锁文件安全校验失败（非独立普通文件或归属异常）", code="unsafe_lock_file")
            except BaseException:
                os.close(fd)
                raise
            return fd
    except RunConflict:
        raise
    except (OSError, ValueError, PermissionError) as exc:
        raise RunConflict("锁文件安全校验失败（检测到符号链接或非法路径）", code="unsafe_lock_file") from exc


@contextmanager
def _open_lock_file(
    path: Path,
    suffix: str,
    *,
    root: Path | None = None,
    mode: str = "a+b",
):
    """经逐级 O_NOFOLLOW 目录 fd 链打开锁文件，拦截符号链接、硬链接与非本人文件。"""
    fd = _open_lock_file_raw(path, suffix, root=root)
    with os.fdopen(fd, mode, encoding=None if "b" in mode else "utf-8") as fh:
        yield fh


def _atomic_write_rel_bytes(
    root: Path,
    rel_parts: tuple[str, ...],
    filename: str,
    data: bytes,
    *,
    dir_mode: int = 0o700,
    file_mode: int = 0o600,
) -> Path:
    """基于逐级 O_NOFOLLOW 目录 fd 链原子写入文件。"""
    if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or "\x00" in filename:
        raise ValueError(f"非法文件名：{filename!r}")
    trusted_root = root.resolve()
    with _walk_dir_fd(trusted_root, rel_parts, create=True, mode=dir_mode) as dir_fd:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        try:
            existing_st = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            existing_st = None
        if existing_st is not None:
            if (
                stat.S_ISLNK(existing_st.st_mode)
                or not stat.S_ISREG(existing_st.st_mode)
                or existing_st.st_nlink != 1
                or existing_st.st_uid != os.geteuid()
            ):
                raise RunConflict(f"目标文件安全校验失败：{filename}", code="unsafe_artifact_file")
        tmp_name = f".collab-{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | no_follow, file_mode, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
    return trusted_root.joinpath(*rel_parts, filename)


def _read_rel_bytes(root: Path, rel_path: str, *, max_bytes: int) -> bytes:
    """经 O_NOFOLLOW fd 链安全读取协作根目录内相对路径文件。"""
    if not isinstance(rel_path, str) or not rel_path.strip() or rel_path.startswith("/") or "\x00" in rel_path:
        raise ValueError("非法相对路径")
    rel = Path(rel_path)
    if any(part in ("", ".", "..") for part in rel.parts) or len(rel.parts) < 2:
        raise ValueError("非法相对路径")
    trusted_root = root.resolve()
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    with _walk_dir_fd(trusted_root, rel.parent.parts, create=False) as dir_fd:
        fd = os.open(rel.name, os.O_RDONLY | no_follow, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                raise PermissionError("目标不是当前用户拥有的独立普通文件")
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("文件超出读取大小上限")
    return raw


def _run_rel_dir(project_id: str, message_id: str, run_id: str) -> tuple[str, ...]:
    return ("projects", project_id, "artifacts", message_id, "runs", run_id)


def _append_runner_log(
    root: Path,
    rel_dir: tuple[str, ...],
    event: str,
    *,
    code: str = "",
    stage: str = "",
    detail: str = "",
) -> None:
    """以严格 O_NOFOLLOW 与 64 KiB 上限追加结构化脱敏运行日志。"""
    entry = {
        "ts": schema.now_iso(),
        "event": str(event)[:48],
        "code": str(code)[:48],
        "stage": str(stage)[:32],
        "detail": _redact_text(str(detail))[:512],
    }
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        trusted_root = root.resolve()
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        with _walk_dir_fd(trusted_root, rel_dir, create=True, mode=0o700) as dir_fd:
            fd = os.open("runner.log", os.O_RDWR | os.O_CREAT | no_follow, 0o600, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                    raise PermissionError("runner.log 安全校验失败")
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "a+b") as fh:
                fh.seek(0, os.SEEK_END)
                cur_size = fh.tell()
                if cur_size >= MAX_RUNNER_LOG_BYTES:
                    return
                if cur_size + len(line) <= MAX_RUNNER_LOG_BYTES:
                    fh.write(line)
                    fh.flush()
                    return
                marker = (
                    json.dumps({"ts": schema.now_iso(), "event": "log_truncated", "code": "size_cap"}) + "\n"
                ).encode("utf-8")
                if cur_size + len(marker) <= MAX_RUNNER_LOG_BYTES:
                    fh.seek(0)
                    existing = fh.read(MAX_RUNNER_LOG_BYTES)
                    if b'"log_truncated"' not in existing:
                        fh.seek(0, os.SEEK_END)
                        fh.write(marker)
                        fh.flush()
    except Exception:
        return


def read_runner_log(root: Path, rel_path: str, *, max_bytes: int = MAX_RUNNER_LOG_BYTES) -> str:
    """安全读取并再次脱敏指定轮次的 runner.log。"""
    raw = _read_rel_bytes(root, rel_path, max_bytes=max(1, min(int(max_bytes), MAX_RUNNER_LOG_BYTES)))
    if b"\x00" in raw:
        raise ValueError("runner.log 包含非法空字节")
    text = raw.decode("utf-8")
    return _redact_text(text)


@contextmanager
def _locked_message(path: Path, token: str | None = None, *, root: Path | None = None):
    # 保留锁文件，所有进程必须锁住同一个 inode；通过 dir_fd + O_NOFOLLOW 打开防符号链接劫持。
    with _open_lock_file(path, ".state.lock", root=root, mode="a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        msg = schema.load_message(path)
        if token is not None and msg.get("run_token") != token:
            raise RunConflict("调用已由另一轮执行接管")
        yield msg


class _Run:
    def __init__(self, path: Path, token: str, *, root: Path | None = None):
        self.path = path
        self.token = token
        self.root = root

    def locked(self):
        return _locked_message(self.path, self.token, root=self.root)

    def active(self):
        with self.locked() as msg:
            return msg["status"] == "running"


def _job_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise RunConflict("无法确认停止：relay 作业句柄无效")
    return value


def _cancelled(msg):
    msg.update(status="cancelled", finished_at=schema.now_iso())


def _owner_status(path: Path, token: str | None, *, root: Path | None = None) -> _OwnerStatus:
    # 调用方持有状态锁，run_saved 无法在检查期间发布新的 owner。
    with _open_lock_file(path, ".owner.lock", root=root, mode="a+b") as owner:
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


def _sync_run_record(
    msg: dict[str, Any],
    run_id: str | None,
    **updates: Any,
) -> dict[str, Any] | None:
    if not run_id:
        return None
    runs = msg.get("runs")
    if not isinstance(runs, list):
        return None
    for row in runs:
        if isinstance(row, dict) and row.get("run_id") == run_id:
            for key, value in updates.items():
                if value is not None or key in (
                    "started_at", "finished_at", "exit_code", "artifact_path",
                    "snapshot_id", "snapshot_path", "report_id", "acked_at", "acked_by", "worktree",
                ):
                    row[key] = value
            return row
    return None


def _sync_run_worktree(msg: dict[str, Any], run_id: str, meta: dict[str, Any]) -> None:
    record = schema.get_run_record(msg, run_id)
    current = record.get("worktree") if record is not None else None
    # A cancelled run may have been cleaned up before its worker finalizes.
    if isinstance(current, dict) and current.get("status") == "removed":
        return
    _sync_run_record(msg, run_id, worktree=meta)
    msg["worktree"] = meta


def _empty_snapshot_id(run_id: str, tag: str) -> str:
    return "snap_" + hashlib.sha256(f"{run_id}:{tag}".encode("utf-8")).hexdigest()[:16]


def cancel_call(
    root: Path,
    message_id: str,
    reason: str = "",
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(reason, str) or len(reason) > schema.CANCEL_REASON_MAX:
        raise ValueError(f"reason 必须是不超过 {schema.CANCEL_REASON_MAX} 字的字符串")
    if run_id is not None:
        run_id = schema.validate_run_id(run_id)
    path, observed = schema.find_message(root, message_id)
    proj_id = projects.project_of(observed)
    changed = False
    result_msg: dict[str, Any]
    with _locked_message(path, observed.get("run_token"), root=root) as msg:
        proj_id = projects.project_of(msg)
        if msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以中止")
        active_id = msg.get("active_run_id")
        if run_id is not None and active_id != run_id:
            latest_rec = schema.get_run_record(msg)
            latest_id = latest_rec.get("run_id") if latest_rec else None
            if latest_id != run_id:
                raise ExpectedRunMismatchError(
                    f"轮次不匹配：预期 {run_id}，当前 {active_id or latest_id or 'none'}",
                    run_id=active_id or latest_id,
                )
        state = msg.get("status")
        if state == "cancelled":
            return msg
        if state in (None, "", "open", "pending"):
            _cancelled(msg)
            changed = True
        elif state == "starting":
            owner = _owner_status(path, msg.get("run_token"), root=root)
            if owner is _OwnerStatus.ACTIVE:
                msg["status"] = "cancelling"
                _sync_run_record(msg, active_id, status="cancelling")
            else:
                _cancelled(msg)
                msg.pop("starting_expires_at", None)
                if active_id:
                    msg["canceled_run_id"] = active_id
                    _sync_run_record(
                        msg,
                        active_id,
                        status="cancelled",
                        finished_at=msg["finished_at"],
                        artifact_available=False,
                        artifact_path=None,
                        artifact_bytes=0,
                        snapshot_id=_empty_snapshot_id(active_id, "cancelled"),
                        snapshot_path=None,
                        snapshot_chars=0,
                        snapshot_truncated=False,
                        summary=_redact_summary(f"已中止：{reason}" if reason else "任务已中止"),
                    )
            changed = True
        elif state in ("running", "cancelling"):
            owner = _owner_status(path, msg.get("run_token"), root=root)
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
            if msg["status"] == "cancelling" and active_id:
                _sync_run_record(msg, active_id, status="cancelling")
            elif msg["status"] == "cancelled" and active_id:
                msg["canceled_run_id"] = active_id
                _sync_run_record(
                    msg,
                    active_id,
                    status="cancelled",
                    finished_at=msg.get("finished_at"),
                    artifact_available=False,
                    artifact_path=None,
                    artifact_bytes=0,
                    snapshot_id=_empty_snapshot_id(active_id, "cancelled"),
                    snapshot_path=None,
                    snapshot_chars=0,
                    snapshot_truncated=False,
                    summary=_redact_summary(f"已中止：{reason}" if reason else "任务已中止"),
                )
            changed = state != "cancelling" or msg["status"] == "cancelled"
        elif state in ("done", "error"):
            raise RunConflict(f"当前状态 {state} 不可中止")
        else:
            raise RunConflict("当前状态不可中止")
        if state != "cancelling":
            msg.update(cancel_requested_at=schema.now_iso(), cancel_reason=reason)
        elif msg["status"] == "cancelled":
            msg.setdefault("cancel_requested_at", schema.now_iso())
            msg.setdefault("cancel_reason", reason)
        if state == "cancelling" and msg["status"] == "cancelled" and active_id:
            eff_reason = str(msg.get("cancel_reason") or "").strip()
            _sync_run_record(
                msg,
                active_id,
                summary=_redact_summary(f"已中止：{eff_reason}" if eff_reason else "任务已中止"),
            )
        schema.write_message(path, msg)
        result_msg = dict(msg)
    if changed:
        schema.mark_summary_dirty(root, proj_id)
    return result_msg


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


def _agy_denied_error(stdout: str) -> str | None:
    """将 agy 无头模式权限被拒且无正文的假成功识别为显式失败。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    denied = data.get("denied_actions")
    if not isinstance(denied, list) or not denied:
        return None
    response = data.get("response")
    if isinstance(response, str) and response.strip():
        return None
    labels: list[str] = []
    for item in denied:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()
        display = str(item.get("display_name") or "").strip()
        if action and display and display != action:
            labels.append(f"{action} ({display})")
        elif action or display:
            labels.append(action or display)
    unique_labels = list(dict.fromkeys(labels)) or ["未知动作"]
    return (
        "agy 无头模式权限被拒（无正文输出）："
        + ", ".join(unique_labels)
        + "；请调整 settings.json 白名单或改用交互式会话"
    )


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


def _complete_api(model: str | None, prompt: str, timeout: int, *, root: Path | None = None, max_tokens: int | None = None) -> str:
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
                "max_tokens": max_tokens,
                "stream": False,
            },
            timeout=timeout,
        )
        with closing(response):
            raw = response.read(MAX_API_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = api_channel.http_error_detail(exc, api_key, prompt)
        raise RuntimeError(f"API 通道 {detail}") from None
    except api_channel.TokenLimitError:
        raise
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


_NO_RUNNER_ERROR = "该工单未绑定可执行 CLI（纯收件箱/manual 留言），请由收件人人工或轮询处理，无需执行 collab run"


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
    from collab import scenes
    if "plan" in call or "intent" in call or call.get("cli") == scenes.SCENE_CLI:
        raise ValueError("受限动作不可通过通用执行器运行")
    cli = call.get("cli")
    if cli is None:
        raise ValueError(_NO_RUNNER_ERROR)
    timeout = int(call["timeout_sec"])
    if cli == "codex":
        prompt = prompt_from_input(Path(call["input_path"]))
        return _run_process(codex_argv(call, prompt), call["cwd"], timeout, runner, run_state)
    if cli == "agy":
        relay_dir = resolve_agy_relay_dir()
        if relay_dir is not None:
            return run_agy_via_relay(call, relay_dir, clock=clock, sleeper=sleeper, run=run_state)
        code, stdout, stderr = _run_process(agy_argv(call), call["cwd"], timeout, runner, run_state)
        if code == 0:
            denied_err = _agy_denied_error(stdout)
            if denied_err:
                merged_err = f"{denied_err}\n{stderr}".strip() if (stderr or "").strip() else denied_err
                return 1, stdout, merged_err
        return code, stdout, stderr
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
                text = _complete_api(call.get("model"), prompt, timeout, root=root, max_tokens=call.get("max_tokens"))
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


def _redact_summary(text: str, *, keep_tail: bool = False, max_chars: int = _REPORT_SUMMARY_CHARS) -> str:
    cleaned = _redact_text(text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    limit = max(1, min(max_chars, schema.REPORT_SUMMARY_MAX))
    if len(cleaned) > limit:
        if keep_tail:
            cleaned = "..." + cleaned[-(limit - 3):] if limit > 3 else cleaned[-limit:]
        else:
            cleaned = cleaned[: limit - 3] + "..." if limit > 3 else cleaned[:limit]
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
    summary = _extract_report_text(root, final_msg, stdout=stdout, stderr=stderr)
    meta = final_msg.get("worktree")
    if isinstance(meta, dict) and meta.get("branch"):
        suffix = _redact_summary(
            f"[worktree: {meta['branch']}, changed={meta.get('changed_files', 0)}, ahead={meta.get('commits_ahead', 0)}]"
        )
        limit = schema.REPORT_SUMMARY_MAX - len(suffix) - 1
        return f"{summary[:limit]} {suffix}"
    return summary


def _extract_report_text(root: Path, final_msg: dict[str, Any], *, stdout: str, stderr: str) -> str:
    status = final_msg.get("status")
    out_path = (final_msg.get("call") or {}).get("output_path")
    outside_output = isinstance(out_path, str) and bool(out_path.strip()) and not _is_within_workspace(root, out_path)

    if status == "cancelled":
        reason = str(final_msg.get("cancel_reason") or "").strip()
        raw = f"已中止：{reason}" if reason else "任务已中止"
        return _redact_summary(raw)

    if status == "error":
        code = final_msg.get("exit_code")
        is_timeout = schema.is_timeout_error(status, code)
        tail = str(final_msg.get("stderr_tail") or "").strip() or (stderr or "").strip()
        if not tail and stdout and not outside_output:
            tail = _extract_json_text(stdout, error_mode=True) or stdout.strip()
        if is_timeout:
            dur = _calc_duration_sec(final_msg.get("started_at"), final_msg.get("finished_at"))
            if dur is None:
                dur = (final_msg.get("call") or {}).get("timeout_sec")
            prefix = (
                f"执行超时 ({dur}s, exit_code=124)"
                if isinstance(dur, int) and not isinstance(dur, bool)
                else "执行超时 (exit_code=124)"
            )
            if tail and tail.strip() != "执行超时":
                budget = _REPORT_SUMMARY_CHARS - len(prefix) - 1
                if budget >= 16:
                    return f"{prefix}：{_redact_summary(tail, keep_tail=True, max_chars=budget)}"[: schema.REPORT_SUMMARY_MAX]
            return prefix[: schema.REPORT_SUMMARY_MAX]
        if tail:
            return _redact_summary(tail, keep_tail=True)
        return f"执行失败 (exit_code={code})" if code is not None else "执行失败"

    if outside_output:
        return "已完成（产出位于协作目录外，不摘录正文）"

    raw_out = stdout or ""
    if not raw_out.strip():
        raw_out = _read_workspace_output(root, out_path)
    extracted = _extract_json_text(raw_out, error_mode=False) if raw_out.strip() else None
    candidate = extracted if extracted is not None else raw_out
    summary = _redact_summary(candidate)
    return summary or "已完成（无文本输出）"


def _truncate_utf8_codepoints(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    # 按 UTF-8 码点二分截断，确保字节不超限且绝不劈裂多字节字符。
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(text[:mid].encode("utf-8")) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo], True


def _publish_run_artifacts(
    root: Path,
    project_id: str,
    message_id: str,
    run_id: str,
    *,
    status: str,
    text: str | None = None,
    outside_output: bool = False,
) -> dict[str, Any]:
    """先原子落盘每轮不可变产物与脱敏快照，返回待写入清单的字段字典。"""
    if text is None or outside_output:
        tag = "outside" if outside_output else status
        return {
            "artifact_available": False,
            "artifact_path": None,
            "artifact_bytes": 0,
            "snapshot_id": _empty_snapshot_id(run_id, tag),
            "snapshot_path": None,
            "snapshot_chars": 0,
            "snapshot_truncated": False,
        }
    rel_dir = _run_rel_dir(project_id, message_id, run_id)
    raw_bytes = text.encode("utf-8")
    rel_output = "/".join((*rel_dir, "output.txt"))
    _atomic_write_rel_bytes(root, rel_dir, "output.txt", raw_bytes)
    if "\x00" in text:
        return {
            "artifact_available": False,
            "artifact_path": rel_output,
            "artifact_bytes": len(raw_bytes),
            "snapshot_id": _empty_snapshot_id(run_id, "binary_nul"),
            "snapshot_path": None,
            "snapshot_chars": 0,
            "snapshot_truncated": False,
        }
    redacted = _redact_text(text)
    snap_text, truncated = _truncate_utf8_codepoints(redacted, MAX_SNAPSHOT_BYTES)
    snap_bytes = snap_text.encode("utf-8")
    snap_id = "snap_" + hashlib.sha256(snap_bytes).hexdigest()[:16]
    rel_snapshot = "/".join((*rel_dir, "snapshot.txt"))
    _atomic_write_rel_bytes(root, rel_dir, "snapshot.txt", snap_bytes)
    return {
        "artifact_available": True,
        "artifact_path": rel_output,
        "artifact_bytes": len(raw_bytes),
        "snapshot_id": snap_id,
        "snapshot_path": rel_snapshot,
        "snapshot_chars": len(snap_text),
        "snapshot_truncated": truncated,
    }


def read_run_snapshot_slice(
    root: Path,
    message: dict[str, Any],
    *,
    run_id: str | None = None,
    snapshot_id: str | None = None,
    offset_chars: int = 0,
    max_chars: int = 8_000,
) -> dict[str, Any]:
    """按 Unicode 码点安全分页读取指定轮次的不可变脱敏快照。"""
    if type(offset_chars) is not int or offset_chars < 0:
        raise ValueError("offset_chars 必须是非负整数")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars 必须是正整数")
    run_rec = schema.get_run_record(message, run_id)
    if run_rec is None:
        raise ValueError("找不到指定轮次的交付清单")
    actual_run_id = str(run_rec["run_id"])
    actual_snap_id = run_rec.get("snapshot_id")
    if snapshot_id is not None:
        cleaned_snap = schema.validate_snapshot_id(snapshot_id)
        if cleaned_snap != actual_snap_id:
            raise ExpectedRunMismatchError("快照版本已过期或不匹配，请重新拉取当前轮次", run_id=actual_run_id)
    if offset_chars > 0 and snapshot_id is None:
        raise ValueError("续页读取必须提供 snapshot_id")

    snap_rel = run_rec.get("snapshot_path")
    if not snap_rel:
        if offset_chars > 0:
            raise ValueError("offset_chars 越界")
        return {
            "available": False,
            "run_id": actual_run_id,
            "snapshot_id": actual_snap_id,
            "text": "",
            "total_chars": 0,
            "offset_chars": 0,
            "next_offset": 0,
            "has_more": False,
        }
    raw = _read_rel_bytes(root, str(snap_rel), max_bytes=MAX_SNAPSHOT_BYTES)
    if b"\x00" in raw:
        raise ValueError("快照包含非法空字节")
    content = raw.decode("utf-8")
    total_chars = len(content)
    if offset_chars > total_chars:
        raise ValueError(f"offset_chars 越界（total_chars={total_chars}）")
    chunk = content[offset_chars : offset_chars + max_chars]
    next_offset = offset_chars + len(chunk)
    return {
        "available": True,
        "run_id": actual_run_id,
        "snapshot_id": actual_snap_id,
        "text": chunk,
        "total_chars": total_chars,
        "offset_chars": offset_chars,
        "next_offset": next_offset,
        "has_more": next_offset < total_chars,
    }


def _deliver_report_safe(
    root: Path,
    final_msg: dict[str, Any],
    *,
    stdout: str = "",
    stderr: str = "",
    run_id: str | None = None,
) -> tuple[str | None, str]:
    """向原 call 发起方按轮次幂等投递 kind=report 回执；任何失败均不影响原 call 终态。"""
    if final_msg.get("kind") != "call":
        return None, "skipped"
    status = final_msg.get("status")
    if status not in schema.REPORT_STATUSES:
        return None, "skipped"
    try:
        proj_id = projects.project_of(final_msg)
        if run_id is not None:
            existing_reports = schema.list_messages(
                root,
                to=final_msg["from"],
                kind="report",
                project=proj_id,
            )
            for row in existing_reports:
                rep = row.get("report")
                if (
                    isinstance(rep, dict)
                    and rep.get("target_id") == final_msg["id"]
                    and rep.get("run_id") == run_id
                ):
                    return str(row["id"]), "delivered"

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
        report_payload: dict[str, Any] = {
            "target_id": final_msg["id"],
            "status": status,
            "exit_code": exit_code,
            "duration_sec": duration_sec,
            "output_path": str(call_block.get("output_path") or ""),
            "summary": summary,
        }
        if run_id is not None:
            report_payload["run_id"] = run_id
        raw_report = {
            "v": 1,
            "kind": "report",
            "from": final_msg["to"],
            "to": final_msg["from"],
            "subject": subj,
            "body": "",
            "relates_to": final_msg["id"],
            "tags": [],
            "project": proj_id,
            "report": report_payload,
        }
        if "plan" in call_block:
            report_payload["output_path"] = ""
            posted = schema.post_message(root, raw_report, runner_report=True)
        else:
            posted = schema.post_message(root, raw_report)
        return str(posted["id"]), "delivered"
    except Exception:
        return None, "failed"


def _trim_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保留未确认受管终态、进行中轮次及关联 worktree 的轮次。"""
    if len(runs) <= MAX_RUN_HISTORY:
        return runs
    excess = len(runs) - MAX_RUN_HISTORY
    kept: list[dict[str, Any]] = []
    for row in runs:
        if excess > 0 and not (
            row.get("status") in ("starting", "running", "cancelling")
            or isinstance(row.get("worktree"), dict)
            or isinstance(row.get("delivery"), dict)
            or (
                row.get("managed")
                and row.get("status") in schema.TERMINAL_STATUSES
                and not row.get("acked_at")
            )
        ):
            excess -= 1
            continue
        kept.append(row)
    return kept


def _expire_stale_starting(
    path: Path,
    msg: dict[str, Any],
    *,
    root: Path,
    now_dt: datetime,
) -> bool:
    """父进程在预占位后 Popen 前崩溃遗留的过期未认领占位，允许安全回收。"""
    if msg.get("status") != "starting":
        return False
    raw_exp = msg.get("starting_expires_at")
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return False
    try:
        exp_dt = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.astimezone()
    if now_dt <= exp_dt.astimezone(timezone.utc):
        return False
    if _owner_status(path, msg.get("run_token"), root=root) is _OwnerStatus.ACTIVE:
        return False
    stale_id = msg.get("active_run_id")
    now_str = schema.now_iso()
    if isinstance(stale_id, str):
        _sync_run_record(
            msg,
            stale_id,
            status="error",
            finished_at=now_str,
            artifact_available=False,
            artifact_path=None,
            artifact_bytes=0,
            snapshot_id=_empty_snapshot_id(stale_id, "starting_expired"),
            snapshot_path=None,
            snapshot_chars=0,
            snapshot_truncated=False,
            summary="启动占位已过期（未获 worker 认领）",
            report_delivery_state="skipped",
        )
    for field in schema.TRANSIENT_RUN_FIELDS:
        msg.pop(field, None)
    msg["status"] = "error"
    msg["finished_at"] = now_str
    return True


def preclaim_run(
    root: Path,
    message_id: str,
    *,
    force: bool = False,
    expected_run_id: str | None = None,
    idempotency_key: str | None = None,
    managed: bool = True,
    reject_manual: bool = False,
    starting_ttl_sec: float = DEFAULT_STARTING_TTL_SEC,
    mode: str = "detached_worker",
    require_expected_run_id: bool = False,
    approve_plan: str | None = None,
) -> dict[str, Any]:
    """在 .state.lock 内为本轮写入带期限的 starting 占位；registry/availability 检查严格在锁外完成。"""
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key.strip()) > 128:
            raise ValueError("idempotency_key 必须是 1 到 128 字的非空字符串")
        idempotency_key = idempotency_key.strip()
    if expected_run_id is not None:
        expected_run_id = schema.validate_run_id(expected_run_id)

    path, observed = schema.find_message(root, message_id)
    scene_call = "plan" in (observed.get("call") or {})
    if scene_call:
        from collab import plans
        managed = True
        require_expected_run_id = True
        replay = observed.get("idempotency_keys") or {}
        if not (idempotency_key and isinstance(replay, dict) and isinstance(replay.get(idempotency_key), str)):
            plans.preflight(root, observed, approve_plan)
    elif approve_plan is not None:
        raise ValueError("不能用场景计划授权其他工单")
    if observed.get("kind") == "call" and isinstance(observed.get("call"), dict):
        obs_call = observed["call"]
        if obs_call.get("cli") is None:
            raise ValueError(_NO_RUNNER_ERROR)
        schema.require_under_home(Path(obs_call["input_path"]))
        schema.require_under_home(Path(obs_call["output_path"]))
        schema.require_under_home(Path(obs_call["cwd"]))

    avail: dict[str, Any] | None = None
    if (
        not force
        and not scene_call
        and observed.get("kind") == "call"
        and observed.get("status") not in ("starting", "running", "cancelling", "cancelled")
    ):
        avail = availability.check_agent(root, observed["to"])

    proj_id = projects.project_of(observed)
    with _locked_message(path, root=root) as msg:
        proj_id = projects.project_of(msg)
        if msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以执行")
        call = msg["call"]
        if call.get("cli") is None:
            raise ValueError(_NO_RUNNER_ERROR)

        if idempotency_key is not None:
            idem_map = msg.get("idempotency_keys")
            if isinstance(idem_map, dict) and isinstance(idem_map.get(idempotency_key), str):
                reused_id = idem_map[idempotency_key]
                return {
                    "reused": True,
                    "run_id": reused_id,
                    "path": path,
                    "project": proj_id,
                    "message": dict(msg),
                }

        if scene_call and (not approve_plan or approve_plan != call.get("plan", {}).get("plan_id")):
            raise RunConflict("执行计划已变更，请重新核对")
        if reject_manual and schema.normalize_dispatch_mode(call.get("dispatch_mode")) == "manual":
            raise ManualDispatchError()
        if call != observed.get("call") or proj_id != projects.project_of(observed):
            raise RunConflict("工单已变更，请重新核对")
        if scene_call and msg.get("runs") and (not force or not expected_run_id):
            raise RunConflict("场景重跑需显式确认并指定上一轮 expected_run_id")

        schema.require_under_home(Path(call["input_path"]))
        output = schema.require_under_home(Path(call["output_path"]))
        schema.require_under_home(Path(call["cwd"]))

        _expire_stale_starting(path, msg, root=root, now_dt=datetime.now(timezone.utc))
        status = msg.get("status")
        if status in ("starting", "running", "cancelling"):
            raise AlreadyRunningError(
                f"当前状态 {status}，这条调用正在执行",
                run_id=msg.get("active_run_id") if isinstance(msg.get("active_run_id"), str) else None,
            )
        if status == "cancelled":
            raise RunConflict("当前状态 cancelled 不可执行")
        if status == "done" and not force:
            raise RunConflict("这条调用已经完成。要重跑请加 --force")

        if force:
            latest_rec = schema.get_run_record(msg)
            current_run_id = (
                msg.get("active_run_id")
                if isinstance(msg.get("active_run_id"), str)
                else (latest_rec.get("run_id") if latest_rec else None)
            )
            if expected_run_id is not None:
                if current_run_id != expected_run_id:
                    raise ExpectedRunMismatchError(
                        f"轮次不匹配：预期 {expected_run_id}，当前 {current_run_id or 'none'}",
                        run_id=current_run_id,
                    )
            elif require_expected_run_id and current_run_id is not None:
                raise ExpectedRunMismatchError(
                    f"重跑必须提供当前 expected_run_id ({current_run_id})",
                    run_id=current_run_id,
                )

        if output.exists() and not call.get("overwrite") and not force:
            raise RunConflict(f"产出已存在，未覆盖：{output}")
        if not force and avail is not None and not avail["available"]:
            raise RunConflict(availability.format_unavailable_message(msg["to"], avail), code="agent_unavailable")

        now_utc = datetime.now(timezone.utc)
        run_id = f"run_{now_utc.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        run_token = uuid.uuid4().hex
        expires_at = (now_utc + timedelta(seconds=max(1.0, float(starting_ttl_sec)))).astimezone().isoformat(timespec="seconds")
        now_local = schema.now_iso()
        rel_log = "/".join((*_run_rel_dir(proj_id, msg["id"], run_id), "runner.log"))

        for field in schema.TRANSIENT_RUN_FIELDS | {"finished_at", "exit_code", "stderr_tail"}:
            msg.pop(field, None)

        runs = schema.get_call_runs(msg)
        previous_worktree = msg.get("worktree")
        if isinstance(previous_worktree, dict) and any(row.get("worktree") == previous_worktree for row in runs):
            msg.pop("worktree")
        runs.append(
            {
                "run_id": run_id,
                "mode": mode,
                "managed": bool(managed),
                **({"approved_plan": approve_plan, "approved_at": now_local, "plan": call["plan"]} if scene_call else {}),
                "status": "starting",
                "created_at": now_local,
                "started_at": None,
                "finished_at": None,
                "exit_code": None,
                "runner_log_path": rel_log,
                "artifact_available": False,
                "artifact_path": None,
                "artifact_bytes": 0,
                "snapshot_id": None,
                "snapshot_path": None,
                "snapshot_chars": 0,
                "snapshot_truncated": False,
                "summary": "",
                "report_id": None,
                "report_delivery_state": "pending",
                "acked_at": None,
                "acked_by": None,
            }
        )
        msg["runs"] = _trim_runs(runs)
        msg.update(
            status="starting",
            active_run_id=run_id,
            run_token=run_token,
            starting_expires_at=expires_at,
        )
        if idempotency_key is not None:
            raw_idem = msg.get("idempotency_keys")
            idem_map = dict(raw_idem) if isinstance(raw_idem, dict) else {}
            idem_map[idempotency_key] = run_id
            while not scene_call and len(idem_map) > MAX_IDEMPOTENCY_KEYS:
                oldest_key = next(iter(idem_map))
                idem_map.pop(oldest_key, None)
            msg["idempotency_keys"] = idem_map
        schema.write_message(path, msg)
        saved = dict(msg)

    schema.mark_summary_dirty(root, proj_id)
    return {
        "reused": False,
        "run_id": run_id,
        "path": path,
        "project": proj_id,
        "message": saved,
    }


def revoke_starting_slot(
    root: Path,
    message_id: str,
    run_id: str,
    *,
    reason: str = "",
    path: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """在 .state.lock 内撤销尚未被 worker 认领的 starting 占位。"""
    clean_run_id = schema.validate_run_id(run_id)
    msg_path = path if path is not None else schema.find_message(root, message_id)[0]
    revoked = False
    proj_id = projects.DEFAULT_ID
    with _locked_message(msg_path, root=root) as msg:
        proj_id = projects.project_of(msg)
        if (
            msg.get("status") == "starting"
            and msg.get("active_run_id") == clean_run_id
            and _owner_status(msg_path, msg.get("run_token"), root=root) is not _OwnerStatus.ACTIVE
        ):
            now_str = schema.now_iso()
            _sync_run_record(
                msg,
                clean_run_id,
                status="error",
                finished_at=now_str,
                artifact_available=False,
                artifact_path=None,
                artifact_bytes=0,
                snapshot_id=_empty_snapshot_id(clean_run_id, "revoked"),
                snapshot_path=None,
                snapshot_chars=0,
                snapshot_truncated=False,
                summary=_redact_summary(reason or "启动占位已撤销"),
                report_delivery_state="skipped",
            )
            for field in schema.TRANSIENT_RUN_FIELDS:
                msg.pop(field, None)
            msg["status"] = "error"
            msg["finished_at"] = now_str
            schema.write_message(msg_path, msg)
            revoked = True
        snapshot = dict(msg)
    if revoked:
        schema.mark_summary_dirty(root, proj_id)
    return revoked, snapshot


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
    expected_run_id: str | None = None,
    idempotency_key: str | None = None,
    claim_run_id: str | None = None,
    managed: bool = False,
    reject_manual: bool = False,
    require_expected_run_id: bool = False,
    approve_plan: str | None = None,
) -> dict[str, Any]:
    """执行一条已投递的 call（统一预占位 -> 认领 -> 不可变产物与终态提交），并回写状态。"""
    from collab import worktrees

    if claim_run_id is None:
        claimed = preclaim_run(
            root,
            message_id,
            force=force,
            expected_run_id=expected_run_id,
            idempotency_key=idempotency_key,
            managed=managed,
            reject_manual=reject_manual,
            mode="foreground",
            require_expected_run_id=require_expected_run_id,
            approve_plan=approve_plan,
        )
        if claimed["reused"]:
            return claimed["message"]
        path = claimed["path"]
        claim_run_id = claimed["run_id"]
    else:
        claim_run_id = schema.validate_run_id(claim_run_id)
        path, _ = schema.find_message(root, message_id)

    proj_id = projects.DEFAULT_ID
    rel_dir: tuple[str, ...] = ("projects", projects.DEFAULT_ID, "artifacts", message_id, "runs", claim_run_id)
    with _open_lock_file(path, ".owner.lock", root=root, mode="a+b") as owner:
        with _locked_message(path, root=root) as msg:
            proj_id = projects.project_of(msg)
            rel_dir = _run_rel_dir(proj_id, msg["id"], claim_run_id)
            if msg.get("kind") != "call":
                raise ValueError("只有 kind=call 的留言可以执行")
            if msg.get("status") != "starting" or msg.get("active_run_id") != claim_run_id:
                raise RunConflict("启动占位已失效或已被撤销", code="claim_lost", run_id=claim_run_id)
            call = msg["call"]
            schema.require_under_home(Path(call["input_path"]))
            output = schema.require_under_home(Path(call["output_path"]))
            schema.require_under_home(Path(call["cwd"]))
            try:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AlreadyRunningError("这条调用正在执行", run_id=claim_run_id) from exc
            run_token = str(msg.get("run_token") or uuid.uuid4().hex)
            owner.truncate(0)
            owner.write(run_token.encode("ascii"))
            owner.flush()
            msg.pop("starting_expires_at", None)
            started_at = schema.now_iso()
            msg.update(status="running", run_token=run_token, started_at=started_at)
            _sync_run_record(msg, claim_run_id, status="running", started_at=started_at)
            schema.write_message(path, msg)
        schema.mark_summary_dirty(root, proj_id)
        run = _Run(path, run_token, root=root)
        _append_runner_log(root, rel_dir, "claimed", stage="running", detail=f"cli={call.get('cli')}")
        wt_meta = None
        try:
            exec_call = call
            scene_files = None
            if "plan" in call and call.get("worktree"):
                raise ValueError("场景计划不允许创建工作树")
            if call.get("worktree"):
                wt_meta = worktrees.create_worktree(
                    root, proj_id, message_id, claim_run_id, Path(call["cwd"]), base_ref=call.get("worktree_base"),
                )
                with run.locked() as msg:
                    _sync_run_worktree(msg, claim_run_id, wt_meta)
                    schema.write_message(path, msg)
                _append_runner_log(
                    root, rel_dir, "worktree_created", stage="running",
                    detail=f"branch={wt_meta['branch']} path={wt_meta['path']}",
                )
                exec_call = dict(call, cwd=wt_meta["effective_cwd"])
            if "plan" in call:
                from collab import plans
                stdout, scene_files = plans.execute(root, msg, claim_run_id, run.active)
                code, stderr = 0, ""
            else:
                code, stdout, stderr = execute_call(
                    exec_call, root=root, runner=runner, api_complete=api_complete, plan_complete=plan_complete,
                    clock=clock, sleeper=sleeper, run_state=run,
                )
            if wt_meta is not None:
                with suppress(Exception):
                    wt_meta = worktrees.inspect_worktree(wt_meta)
            text = clip_output(stdout)
            if text and not text.endswith("\n"):
                text += "\n"
            stderr_tail = _redact_text(stderr)[-1200:]
            outside_output = not _is_within_workspace(root, str(output))
            candidate_status = "done" if code == 0 else "error"
            artifact_info = _publish_run_artifacts(
                root,
                proj_id,
                message_id,
                claim_run_id,
                status=candidate_status,
                text=text,
                outside_output=outside_output,
            )

            final_msg: dict[str, Any] | None = None
            while True:
                with run.locked() as msg:
                    if wt_meta is not None:
                        _sync_run_worktree(msg, claim_run_id, wt_meta)
                    if msg["status"] == "running":
                        if scene_files is None:
                            output.write_text(text, encoding="utf-8")
                        else:
                            from collab import deliveries
                            # 先在状态锁内确认本轮仍有效，再发布。中止或迟到的结果不能进入交付。
                            artifact_info["delivery"] = deliveries.publish(
                                root, proj_id, message_id, claim_run_id, call["plan"]["plan_id"], scene_files,
                            )
                            _atomic_write_rel_bytes(root, rel_dir[:-2], "output.txt", text.encode())
                        finished_at = schema.now_iso()
                        msg.update(
                            status=candidate_status,
                            exit_code=code,
                            finished_at=finished_at,
                            stderr_tail=stderr_tail,
                        )
                        summary = _extract_report_summary(root, msg, stdout=stdout or "", stderr=stderr or "")
                        _sync_run_record(
                            msg,
                            claim_run_id,
                            status=candidate_status,
                            exit_code=code,
                            finished_at=finished_at,
                            summary=summary,
                            report_delivery_state="skipped" if no_feedback else "pending",
                            **artifact_info,
                        )
                    elif msg["status"] == "cancelling" or (wt_meta is not None and msg["status"] == "cancelled"):
                        if (
                            msg["status"] == "cancelled"
                            or "relay_job_id" not in msg
                            or _relay_finished(Path(msg["relay_dir"]), msg["relay_job_id"])
                        ):
                            if msg["status"] == "cancelling":
                                _cancelled(msg)
                            msg["canceled_run_id"] = claim_run_id
                            summary = _extract_report_summary(root, msg, stdout=stdout or "", stderr=stderr or "")
                            _sync_run_record(
                                msg,
                                claim_run_id,
                                status="cancelled",
                                finished_at=msg.get("finished_at"),
                                artifact_available=False,
                                artifact_path=None,
                                artifact_bytes=0,
                                snapshot_id=_empty_snapshot_id(claim_run_id, "cancelled"),
                                snapshot_path=None,
                                snapshot_chars=0,
                                snapshot_truncated=False,
                                summary=summary,
                                report_delivery_state="skipped" if no_feedback else "pending",
                            )
                    if msg["status"] != "cancelling":
                        schema.write_message(path, msg)
                        final_msg = dict(msg)
                        break
                # A local timeout cannot confirm that a claimed relay job stopped.
                sleeper(RELAY_POLL_INTERVAL_SEC)

            final_status = final_msg.get("status") if final_msg is not None else ""
            _append_runner_log(
                root,
                rel_dir,
                "finished",
                stage=str(final_status),
                code=str(code),
                detail=stderr_tail if final_status == "error" else "",
            )
            if final_msg is not None and final_status == "error" and code != 0:
                availability.record_quota_error_if_detected(
                    root, final_msg["to"], stderr=stderr or "", stdout=stdout or ""
                )
            if not no_feedback and final_msg is not None:
                report_id, delivery_state = _deliver_report_safe(
                    root, final_msg, stdout=stdout or "", stderr=stderr or "", run_id=claim_run_id
                )
                with _locked_message(path, root=root) as msg_post:
                    if _sync_run_record(
                        msg_post,
                        claim_run_id,
                        report_id=report_id,
                        report_delivery_state=delivery_state,
                    ) is not None:
                        schema.write_message(path, msg_post)
                        final_msg = dict(msg_post)
            schema.mark_summary_dirty(root, proj_id)
            return final_msg
        except Exception as exc:
            if wt_meta is not None:
                with suppress(Exception):
                    wt_meta = worktrees.inspect_worktree(wt_meta)
            target_agent = None
            final_status = None
            final_err_msg: dict[str, Any] | None = None
            with run.locked() as msg:
                if wt_meta is not None:
                    _sync_run_worktree(msg, claim_run_id, wt_meta)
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
                final_status = msg.get("status")
                if final_status in schema.TERMINAL_STATUSES:
                    summary = _extract_report_summary(root, msg, stderr=str(exc))
                    _sync_run_record(
                        msg,
                        claim_run_id,
                        status=final_status,
                        finished_at=msg.get("finished_at"),
                        artifact_available=False,
                        artifact_path=None,
                        artifact_bytes=0,
                        snapshot_id=_empty_snapshot_id(claim_run_id, str(final_status)),
                        snapshot_path=None,
                        snapshot_chars=0,
                        snapshot_truncated=False,
                        summary=summary,
                        report_delivery_state="skipped" if no_feedback else "pending",
                    )
                elif final_status == "cancelling":
                    _sync_run_record(msg, claim_run_id, status="cancelling")
                schema.write_message(path, msg)
                target_agent = msg.get("to")
                final_err_msg = dict(msg)
            _append_runner_log(
                root,
                rel_dir,
                "failed",
                stage=str(final_status or "error"),
                code=type(exc).__name__,
                detail=str(exc),
            )
            if final_status == "error" and target_agent and "plan" not in call:
                availability.record_quota_error_if_detected(root, target_agent, stderr=str(exc))
            if not no_feedback and final_err_msg is not None and final_status in schema.REPORT_STATUSES:
                report_id, delivery_state = _deliver_report_safe(
                    root, final_err_msg, stderr=str(exc), run_id=claim_run_id
                )
                with _locked_message(path, root=root) as msg_post:
                    if _sync_run_record(
                        msg_post,
                        claim_run_id,
                        report_id=report_id,
                        report_delivery_state=delivery_state,
                    ) is not None:
                        schema.write_message(path, msg_post)
            schema.mark_summary_dirty(root, proj_id)
            raise


def _reap_detached_workers() -> None:
    """父进程存活期间有界收割已退出的 Detached Worker 子进程，防止僵尸进程堆积。"""
    with _DETACHED_LOCK:
        alive: list[subprocess.Popen[Any]] = []
        for proc in _DETACHED_PROCS:
            try:
                if proc.poll() is None:
                    alive.append(proc)
            except Exception:
                continue
        if len(alive) > _MAX_TRACKED_WORKERS:
            alive = alive[-_MAX_TRACKED_WORKERS:]
        _DETACHED_PROCS[:] = alive


_WORKER_ALLOW_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TMPDIR", "TERM", "SSL_CERT_FILE", "SSL_CERT_DIR", "PYTHONDONTWRITEBYTECODE",
)


def _build_worker_command(
    root: Path,
    message_id: str,
    run_id: str,
    *,
    force: bool = False,
    no_feedback: bool = False,
) -> tuple[list[str], dict[str, str], str]:
    """构造同版本受控绝对内部 Worker 入口，禁止经 PATH / setup_client 查找。"""
    py_exe = str(Path(sys.executable).resolve())
    argv = [py_exe, "-m", "collab", "run", "--worker", "--run-id", run_id]
    if force:
        argv.append("--force")
    if no_feedback:
        argv.append("--no-feedback")
    argv.append(message_id)

    env: dict[str, str] = {}
    for key in _WORKER_ALLOW_ENV:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    for key, val in os.environ.items():
        if key.startswith("COLLAB_"):
            env[key] = val
    resolved_root = str(root.resolve())
    env["COLLAB_ROOT"] = resolved_root
    # 固定指向当前运行包所在的 src/ 或 site-packages，保证严格同版本加载。
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return argv, env, resolved_root


def start_detached_run(
    root: Path,
    message_id: str,
    *,
    force: bool = False,
    expected_run_id: str | None = None,
    idempotency_key: str | None = None,
    no_feedback: bool = False,
    require_expected_run_id: bool = False,
    approve_plan: str | None = None,
    handshake_timeout_sec: float = DEFAULT_HANDSHAKE_TIMEOUT_SEC,
    starting_ttl_sec: float = DEFAULT_STARTING_TTL_SEC,
    clock: Clock = time.monotonic,
    sleeper: Sleeper = time.sleep,
    popen: Callable[..., Any] = subprocess.Popen,
) -> dict[str, Any]:
    """预占位并拉起独立会话 Detached Worker，完成本轮 run_id 握手校验。"""
    _reap_detached_workers()
    claimed = preclaim_run(
        root,
        message_id,
        force=force,
        expected_run_id=expected_run_id,
        idempotency_key=idempotency_key,
        managed=True,
        starting_ttl_sec=starting_ttl_sec,
        mode="detached_worker",
        require_expected_run_id=require_expected_run_id,
        approve_plan=approve_plan,
    )
    run_id = str(claimed["run_id"])
    path: Path = claimed["path"]
    proj_id = str(claimed["project"])
    rel_dir = _run_rel_dir(proj_id, message_id, run_id)
    rel_log = "/".join((*rel_dir, "runner.log"))
    if claimed["reused"]:
        cur_msg = schema.load_message(path)
        run_rec = schema.get_run_record(cur_msg, run_id)
        state = str(run_rec.get("status") if run_rec else cur_msg.get("status") or "starting")
        if state in schema.TERMINAL_STATUSES:
            state = "terminal"
        return {
            "state": state,
            "reused": True,
            "run_id": run_id,
            "runner_log_path": rel_log,
            "message": cur_msg,
            "run": run_rec,
        }

    # 先验证产物日志目录可经 O_NOFOLLOW 链创建，拒写时精准诊断并撤占位。
    try:
        with _walk_dir_fd(root, rel_dir, create=True, mode=0o700):
            pass
    except (OSError, ValueError, PermissionError) as exc:
        revoke_starting_slot(root, message_id, run_id, reason="artifact_dir_denied", path=path)
        raise RunConflict(
            "artifact_dir_denied: 无法创建或写入产物日志目录",
            code="artifact_dir_denied",
            run_id=run_id,
        ) from exc

    argv, env, cwd = _build_worker_command(
        root,
        message_id,
        run_id,
        force=force,
        no_feedback=no_feedback,
    )
    try:
        proc = popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        _append_runner_log(root, rel_dir, "spawn_error", code="exec_failed", detail=str(exc))
        revoke_starting_slot(root, message_id, run_id, reason="exec_failed", path=path)
        raise RunConflict("exec_failed: 找不到内部 worker 可执行入口", code="exec_failed", run_id=run_id) from exc
    except PermissionError as exc:
        _append_runner_log(root, rel_dir, "spawn_error", code="spawn_denied", detail=str(exc))
        revoke_starting_slot(root, message_id, run_id, reason="spawn_denied", path=path)
        raise RunConflict("spawn_denied: 无权启动独立 worker 进程", code="spawn_denied", run_id=run_id) from exc
    except OSError as exc:
        _append_runner_log(root, rel_dir, "spawn_error", code="spawn_failed", detail=str(exc))
        revoke_starting_slot(root, message_id, run_id, reason="spawn_failed", path=path)
        raise RunConflict("spawn_failed: 启动独立 worker 失败", code="spawn_failed", run_id=run_id) from exc

    with _DETACHED_LOCK:
        _DETACHED_PROCS.append(proc)
        if len(_DETACHED_PROCS) > _MAX_TRACKED_WORKERS:
            _DETACHED_PROCS[:] = _DETACHED_PROCS[-_MAX_TRACKED_WORKERS:]

    start_ts = clock()
    budget = max(0.05, float(handshake_timeout_sec))
    deadline = start_ts + budget
    soft_deadline = start_ts + min(0.5, budget * 0.5)

    while True:
        try:
            cur_msg = schema.load_message(path)
        except (OSError, ValueError, json.JSONDecodeError):
            cur_msg = None
        if cur_msg is not None:
            run_rec = schema.get_run_record(cur_msg, run_id)
            if run_rec is not None:
                run_st = run_rec.get("status")
                if run_st in schema.TERMINAL_STATUSES:
                    return {
                        "state": "terminal",
                        "reused": False,
                        "run_id": run_id,
                        "runner_log_path": rel_log,
                        "message": cur_msg,
                        "run": run_rec,
                    }
                if run_st in ("running", "cancelling"):
                    call_cli = (cur_msg.get("call") or {}).get("cli")
                    stage = cur_msg.get("runner_stage")
                    if (
                        stage in ("spawning", "spawned")
                        or call_cli == "api"
                        or "relay_job_id" in cur_msg
                        or clock() >= soft_deadline
                    ):
                        return {
                            "state": str(run_st),
                            "reused": False,
                            "run_id": run_id,
                            "runner_log_path": rel_log,
                            "message": cur_msg,
                            "run": run_rec,
                        }

        exit_code = proc.poll()
        if exit_code is not None:
            try:
                cur_msg = schema.load_message(path)
            except (OSError, ValueError, json.JSONDecodeError):
                cur_msg = None
            if cur_msg is not None:
                run_rec = schema.get_run_record(cur_msg, run_id)
                if run_rec is not None and run_rec.get("status") in schema.TERMINAL_STATUSES:
                    return {
                        "state": "terminal",
                        "reused": False,
                        "run_id": run_id,
                        "runner_log_path": rel_log,
                        "message": cur_msg,
                        "run": run_rec,
                    }
            revoke_starting_slot(root, message_id, run_id, reason=f"worker_exited_{exit_code}", path=path)
            detail = ""
            try:
                log_txt = read_runner_log(root, rel_log).strip()
                if log_txt:
                    detail = "：" + log_txt.splitlines()[-1][:240]
            except Exception:
                detail = ""
            raise RunConflict(
                f"exec_failed: worker 认领前退出 (exit={exit_code}){detail}",
                code="exec_failed",
                run_id=run_id,
            )

        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleeper(min(0.05, remaining))

    try:
        revoked, latest_msg = revoke_starting_slot(
            root, message_id, run_id, reason="handshake_timeout", path=path
        )
    except Exception as exc:
        raise StartUnconfirmedError(
            f"start_unconfirmed: 暂无法确认轮次 {run_id} 是否已被接纳，请稍后查询",
            run_id=run_id,
        ) from exc
    if revoked:
        raise RunConflict(
            f"start_timeout: worker 未能在握手窗口内认领占位，已撤销 ({run_id})",
            code="start_timeout",
            run_id=run_id,
        )
    latest_run = schema.get_run_record(latest_msg, run_id)
    if latest_run is not None:
        latest_st = latest_run.get("status")
        if latest_st in schema.TERMINAL_STATUSES:
            return {
                "state": "terminal",
                "reused": False,
                "run_id": run_id,
                "runner_log_path": rel_log,
                "message": latest_msg,
                "run": latest_run,
            }
        if latest_st in ("running", "cancelling"):
            return {
                "state": str(latest_st),
                "reused": False,
                "run_id": run_id,
                "runner_log_path": rel_log,
                "message": latest_msg,
                "run": latest_run,
            }
    raise StartUnconfirmedError(
        f"start_unconfirmed: 暂无法确认轮次 {run_id} 是否已被接纳，请稍后查询",
        run_id=run_id,
    )


def ack_delivery(
    root: Path,
    message_id: str,
    *,
    run_id: str | None = None,
    snapshot_id: str | None = None,
    acked_by: str,
) -> dict[str, Any]:
    """按 (id, run_id, snapshot_id) 显式确认已查收，写入单一真源 acked_at / acked_by。"""
    if not isinstance(acked_by, str) or not acked_by.strip() or len(acked_by.strip()) > 64:
        raise ValueError("acked_by 必须是 1 到 64 字的非空字符串")
    actor = acked_by.strip()
    if run_id is not None:
        run_id = schema.validate_run_id(run_id)
    if snapshot_id is not None:
        snapshot_id = schema.validate_snapshot_id(snapshot_id)

    path, observed = schema.find_message(root, message_id)
    proj_id = projects.project_of(observed)
    with _locked_message(path, root=root) as msg:
        proj_id = projects.project_of(msg)
        if msg.get("kind") != "call":
            raise ValueError("只有 kind=call 的留言可以确认查收")
        runs = schema.get_call_runs(msg)
        if run_id is not None:
            target_run = next((row for row in runs if row.get("run_id") == run_id), None)
            if target_run is None:
                raise ValueError(f"找不到轮次 {run_id}")
        else:
            managed_terminal = [
                row for row in runs
                if row.get("managed") and row.get("status") in schema.TERMINAL_STATUSES
            ]
            target_run = managed_terminal[-1] if managed_terminal else (runs[-1] if runs else None)
            if target_run is None:
                raise ValueError("该调用尚无受管交付轮次")

        target_run_id = str(target_run["run_id"])
        if target_run.get("status") not in schema.TERMINAL_STATUSES:
            raise RunConflict(
                "只有已到达终态的轮次可以确认查收",
                code="not_terminal",
                run_id=target_run_id,
            )
        if snapshot_id is not None and target_run.get("snapshot_id") != snapshot_id:
            raise ExpectedRunMismatchError(
                "快照版本不匹配，禁止确认过期交付",
                run_id=target_run_id,
            )
        if target_run.get("acked_at"):
            return {
                "already_acked": True,
                "id": msg["id"],
                "run_id": target_run_id,
                "run": dict(target_run),
                "message": dict(msg),
            }
        target_run["acked_at"] = schema.now_iso()
        target_run["acked_by"] = actor
        schema.write_message(path, msg)
        out_run = dict(target_run)
        out_msg = dict(msg)

    schema.mark_summary_dirty(root, proj_id)
    return {
        "already_acked": False,
        "id": out_msg["id"],
        "run_id": target_run_id,
        "run": out_run,
        "message": out_msg,
    }
