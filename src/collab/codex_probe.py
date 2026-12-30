"""到刷新时间后读取一次 Codex 额度。

进度条以前只看 ~/.codex/sessions 里上一轮会话写下的 rate_limits。
窗口到点之后那条记录仍是旧百分比，所以条不会自己回来。
这里在窗口过期或还没有读过实时额度时，调用本机
`codex app-server` 的 account/rateLimits/read。这不是一次对话，不消耗生成额度。
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from collab import availability, registry

# 额度快照里只留百分比和刷新时间，不写账号标识。
CACHE_NAME = ".collab_codex_quota.json"
LOCK_NAME = ".collab_codex_quota.lock"
# 读取失败后至少隔这么久再试，避免浮层每 3 秒拉起一次进程。
FAIL_BACKOFF_SEC = 60
PROBE_TIMEOUT_SEC = 20

_process_lock = threading.Lock()
_bg_lock = threading.Lock()
_bg_threads: dict[Path, threading.Thread] = {}
# 进程内的尝试时间。None 表示还没读过。缓存写失败时也不能每 3 秒再拉起一次 Codex。
_last_attempt_mono: float | None = None
_last_attempt_by_root: dict[Path, float] = {}
Probe = Callable[[], Optional[dict]]


def reset_runtime_state() -> None:
    """重置进程内探测退避与后台线程登记（主要供单测隔离使用）。"""
    global _last_attempt_mono
    _last_attempt_mono = None
    _last_attempt_by_root.clear()
    with _bg_lock:
        for key, th in list(_bg_threads.items()):
            if not th.is_alive():
                _bg_threads.pop(key, None)


def _parse(raw: Any, default_tz) -> datetime | None:
    return availability._parse_iso_dt(raw, default_tz)


def _stamp(item: dict[str, Any] | None) -> datetime:
    if not isinstance(item, dict):
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = _parse(item.get("updated_at"), datetime.now().astimezone().tzinfo)
    if parsed is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed


def window_expired(live: dict[str, Any] | None, now: datetime) -> bool:
    """任一已记录的刷新时间到点，这条读数就不能再拿来画进度条。"""
    if not isinstance(live, dict) or not live.get("available"):
        return False
    for key in ("reset_5h_at", "reset_week_at"):
        moment = _parse(live.get(key), now.tzinfo)
        if moment is not None and moment <= now:
            return True
    return False


def _window_valid(live: dict[str, Any], pct_key: str, reset_key: str, now: datetime) -> bool:
    pct = live.get(pct_key)
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return False
    moment = _parse(live.get(reset_key), now.tzinfo)
    return moment is not None and moment > now


def fresh(live: dict[str, Any] | None, now: datetime) -> bool:
    """5 小时与周两个适用窗口均有有效余额且重置时间仍在未来，才视为完整新鲜。"""
    if not isinstance(live, dict) or not live.get("available"):
        return False
    if window_expired(live, now):
        return False
    return (
        _window_valid(live, "quota_5h_remaining_pct", "reset_5h_at", now)
        and _window_valid(live, "quota_week_remaining_pct", "reset_week_at", now)
    )


def blank_expired(live: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """过点的百分比改成未知，避免进度条停在 0。"""
    if not isinstance(live, dict):
        return {"available": False}
    out = dict(live)
    reset_5h = _parse(out.get("reset_5h_at"), now.tzinfo)
    if reset_5h is not None and reset_5h <= now:
        out["quota_5h_remaining_pct"] = None
        out["reset_5h_at"] = None
    reset_wk = _parse(out.get("reset_week_at"), now.tzinfo)
    if reset_wk is not None and reset_wk <= now:
        out["quota_week_remaining_pct"] = None
        out["reset_week_at"] = None
    out["quota_note"] = "额度窗口已到点，等待下一次自动读取"
    return out


def select_reading(
    session: dict[str, Any] | None,
    cache: dict[str, Any] | None,
    now: datetime,
) -> tuple[dict[str, Any], bool]:
    """在会话记录和上次读取之间选更新的一条。返回 (读数, 是否需要再读一次)。"""
    session_ok = fresh(session, now)
    cache_ok = fresh(cache, now)
    if session_ok and cache_ok:
        newer = session if _stamp(session) >= _stamp(cache) else cache
        return newer, False
    if cache_ok:
        return cache, False
    if session_ok and cache is None:
        # 还没向接口确认过。会话里的百分比可能是上一窗留下的。
        return session, True
    if session_ok and cache is not None and _stamp(session) > _stamp(cache):
        return session, False
    candidates = [item for item in (session, cache) if isinstance(item, dict) and item.get("available")]
    if candidates:
        base = max(candidates, key=_stamp)
    else:
        base = {"available": False}
    return blank_expired(base, now), True


def current_reading(
    root: Path,
    *,
    sessions_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """只读读取当前最合适的 Codex 额度读数（不拉起探测子进程）。"""
    moment = now.astimezone() if isinstance(now, datetime) else datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    session = availability.load_codex_live_quota(sessions_dir)
    cache = read_cache(root)
    chosen, _ = select_reading(session, cache, moment)
    return chosen


def _cache_path(root: Path) -> Path:
    return root / CACHE_NAME


def read_cache(root: Path) -> dict[str, Any] | None:
    path = _cache_path(root)
    if not path.is_file():
        return None
    try:
        with registry.public_file(path) as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    reading = data.get("reading")
    return reading if isinstance(reading, dict) else None


def _read_state(root: Path) -> dict[str, Any]:
    path = _cache_path(root)
    if not path.is_file():
        return {}
    try:
        with registry.public_file(path) as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(root: Path, state: dict[str, Any]) -> None:
    registry.write_json(_cache_path(root), state)


def _attempt_blocked(root: Path, now: datetime) -> bool:
    if _last_attempt_mono is not None:
        root_key = root.resolve()
        last_mono = _last_attempt_by_root.get(root_key)
        if last_mono is not None and time.monotonic() - last_mono < FAIL_BACKOFF_SEC:
            return True
    raw = _read_state(root).get("last_attempt_at")
    moment = _parse(raw, now.tzinfo)
    if moment is None:
        return False
    elapsed = (now - moment).total_seconds()
    return 0 <= elapsed < FAIL_BACKOFF_SEC


def _mark_attempt(root: Path, now: datetime, reading: dict[str, Any] | None) -> None:
    state = _read_state(root)
    state["v"] = 1
    state["last_attempt_at"] = now.isoformat(timespec="seconds")
    if reading is not None:
        state["reading"] = reading
    _write_state(root, state)


def codex_binary() -> str | None:
    """本机 Codex 可执行文件。测试或自定义位置可设 COLLAB_CODEX。"""
    override = (os.environ.get("COLLAB_CODEX") or "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (
        Path.home() / ".local/bin/codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _window_to_remaining(window: Any) -> tuple[float | None, str | None]:
    if not isinstance(window, dict) or isinstance(window.get("usedPercent"), bool):
        return None, None
    used = window.get("usedPercent")
    if not isinstance(used, (int, float)):
        return None, None
    remaining = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
    resets = window.get("resetsAt")
    return remaining, availability._epoch_to_local_iso(resets)


def _from_rpc(result: dict[str, Any], fetched_at: str) -> dict[str, Any] | None:
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        return None
    # A weekly-only account reports the week in primary. Prefer explicit
    # durations, retaining positional defaults for older CLI responses.
    windows = {}
    for key, default in (("primary", 300), ("secondary", 10080)):
        window = limits.get(key)
        if isinstance(window, dict):
            minutes = window.get("windowDurationMins")
            if minutes is None:
                windows.setdefault(default, window)
            elif minutes in (300, 10080):
                windows[minutes] = window
    rem_5h, reset_5h = _window_to_remaining(windows.get(300))
    rem_wk, reset_wk = _window_to_remaining(windows.get(10080))
    if rem_5h is None and rem_wk is None:
        return None
    plan_type = limits.get("planType") if isinstance(limits.get("planType"), str) else None
    return {
        "available": True,
        "quota_5h_remaining_pct": rem_5h,
        "quota_week_remaining_pct": rem_wk,
        "reset_5h_at": reset_5h,
        "reset_week_at": reset_wk,
        "plan_type": plan_type,
        "updated_at": fetched_at,
        "source": "probe",
    }


def probe_codex(binary: str | None = None, timeout: int = PROBE_TIMEOUT_SEC) -> dict[str, Any] | None:
    """向本机 app-server 读一次额度快照。失败返回 None，不抛给浮层。"""
    program = binary or codex_binary()
    if not program:
        return None
    proc = subprocess.Popen(
        [program, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    # readline 不会自己看截止时间；到点杀掉进程，读才会返回。
    timer = threading.Timer(timeout, proc.kill)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "collab", "version": "1"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "account/rateLimits/read",
                "params": {"excludeResetCreditDetails": True},
            },
        ]
        proc.stdin.write("\n".join(json.dumps(item) for item in requests) + "\n")
        proc.stdin.flush()
        deadline = datetime.now().timestamp() + timeout
        result = None
        while datetime.now().timestamp() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") != 2:
                continue
            if isinstance(obj.get("result"), dict):
                result = obj["result"]
            break
        if result is None:
            return None
        return _from_rpc(result, datetime.now().astimezone().isoformat(timespec="seconds"))
    except (OSError, ValueError):
        return None
    finally:
        timer.cancel()
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _probe_once_locked(
    root: Path,
    *,
    sessions_dir: Path | None,
    moment: datetime,
    runner: Probe | None,
) -> dict[str, Any]:
    """在跨进程非阻塞文件锁保护下执行至多一次 Codex 额度探测。"""
    session = availability.load_codex_live_quota(sessions_dir)
    cache = read_cache(root)
    chosen, should = select_reading(session, cache, moment)
    if not should or _attempt_blocked(root, moment):
        return chosen
    if not _process_lock.acquire(blocking=False):
        return chosen
    try:
        lock_path = registry.safe_path(root, LOCK_NAME)
        root.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return chosen
            try:
                # 拿到锁后再重读一次，避免双进程/双线程重复探测。
                session = availability.load_codex_live_quota(sessions_dir)
                cache = read_cache(root)
                chosen, should = select_reading(session, cache, moment)
                if not should or _attempt_blocked(root, moment):
                    return chosen
                global _last_attempt_mono
                now_mono = time.monotonic()
                _last_attempt_mono = now_mono
                _last_attempt_by_root[root.resolve()] = now_mono
                probe_started_at = moment.isoformat(timespec="seconds")
                try:
                    reading = (runner or probe_codex)()
                except Exception:
                    reading = None
                if isinstance(reading, dict) and reading.get("available"):
                    result = dict(reading)
                    result.setdefault("probe_started_at", probe_started_at)
                    result.setdefault("source", "probe")
                    if window_expired(result, moment):
                        result = blank_expired(result, moment)
                    try:
                        _mark_attempt(root, moment, result)
                    except OSError:
                        pass
                    return result
                try:
                    _mark_attempt(root, moment, None)
                except OSError:
                    pass
                return chosen
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    finally:
        _process_lock.release()


def wait_background(root: Path, timeout: float = 5.0) -> bool:
    """等待指定协作目录的后台探测线程结束（供单测与优雅退出使用）。"""
    with _bg_lock:
        thread = _bg_threads.get(root.resolve())
    if thread is None:
        return True
    thread.join(timeout=timeout)
    return not thread.is_alive()


def refresh_if_due(
    root: Path,
    *,
    sessions_dir: Path | None = None,
    now: datetime | None = None,
    runner: Probe | None = None,
    blocking: bool = True,
) -> dict[str, Any]:
    """需要时读一次额度，否则返回已有读数；blocking=False 时立即返缓存并在后台探测。"""
    moment = now.astimezone() if isinstance(now, datetime) else datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    session = availability.load_codex_live_quota(sessions_dir)
    cache = read_cache(root)
    chosen, should = select_reading(session, cache, moment)
    if not should or _attempt_blocked(root, moment):
        return chosen
    if blocking:
        return _probe_once_locked(root, sessions_dir=sessions_dir, moment=moment, runner=runner)

    root_key = root.resolve()
    with _bg_lock:
        existing = _bg_threads.get(root_key)
        if existing is None or not existing.is_alive():
            def _bg_worker() -> None:
                try:
                    _probe_once_locked(root, sessions_dir=sessions_dir, moment=moment, runner=runner)
                finally:
                    with _bg_lock:
                        if _bg_threads.get(root_key) is threading.current_thread():
                            _bg_threads.pop(root_key, None)

            th = threading.Thread(target=_bg_worker, name="collab-codex-probe", daemon=True)
            _bg_threads[root_key] = th
            th.start()
    return {**chosen, "probing": True}
