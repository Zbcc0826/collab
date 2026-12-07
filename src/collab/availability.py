"""Agent 额度可用性状态、运行时撞限冷却与自动恢复。

综合两类信号计算每个已注册 Agent 的可用状态：
1. 实时额度（agy 本机 Hub / codex 本地会话 rate_limits）；
2. 运行时撞限冷却文件 `<workspace_root>/.collab_availability.json`（跨进程短锁 + 原子写）。
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from collab import registry, schema

STATE_FILENAME = ".collab_availability.json"
LOCK_FILENAME = ".collab_availability.lock"
REASON_QUOTA_EXHAUSTED = "quota_exhausted"
DEFAULT_COOLDOWN_MINUTES = 15

_IMPORT_CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"
DEFAULT_CODEX_SESSIONS_DIR = _IMPORT_CODEX_SESSIONS_DIR
FALLBACK_CODEX_SESSIONS_DIR = _IMPORT_CODEX_SESSIONS_DIR
_IMPORT_AGY_DAEMON_DIRS = (
    Path.home() / ".gemini" / "antigravity" / "daemon",
)
DEFAULT_AGY_DAEMON_DIRS = _IMPORT_AGY_DAEMON_DIRS
_AGY_LIVE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}

QUOTA_ERROR_RE = re.compile(
    r"(?:"
    r"hit\s+your\s+usage\s+limit"
    r"|usage\s+limit\s*(?:reached|exceeded)?"
    r"|rate[\s_-]*limit(?:ed|s|\s+exceeded|\s+reached)?"
    r"|quota[\s_-]*exceeded"
    r"|insufficient[\s_-]*quota"
    r"|quota\s+(?:has\s+been\s+)?exhausted"
    r"|too\s+many\s+requests"
    r"|\bhttp\s*429\b"
    r"|额度(?:已)?耗尽|超出配额|达到用量上限|请求过于频繁"
    r")",
    re.IGNORECASE,
)

_ISO_IN_TEXT_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)
_TIME_12H_RE = re.compile(
    r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)\b(?:\s*(UTC|GMT))?",
    re.IGNORECASE,
)
_TIME_24H_CTX_RE = re.compile(
    r"(?:at|after|until|reset(?:\s+at)?|恢复|在|到)\s*[:：]?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(UTC|GMT))?\b",
    re.IGNORECASE,
)
_REL_DURATION_RE = re.compile(
    r"(?:in|after|retry[-_\s]+after)\s*[:：]?\s*"
    r"(?:(\d+)\s*(?:h|hr|hrs|hour|hours|小时)\s*)?"
    r"(?:(\d+)\s*(?:m|min|mins|minute|minutes|分钟?)\s*)?"
    r"(?:(\d+)\s*(?:s|sec|secs|second|seconds|秒)\b)?",
    re.IGNORECASE,
)
_REL_SECONDS_BARE_RE = re.compile(r"retry[-_\s]*after\s*[:=]\s*(\d+)\b", re.IGNORECASE)


def invalidate_agy_live_cache() -> None:
    """清空 agy 本机 Hub 实时额度内存缓存。"""
    _AGY_LIVE_CACHE["ts"] = 0.0
    _AGY_LIVE_CACHE["data"] = None


def _now_local(now_dt: datetime | None = None) -> datetime:
    if now_dt is None:
        return datetime.now().astimezone()
    if now_dt.tzinfo is None:
        return now_dt.astimezone()
    return now_dt


def _parse_iso_dt(raw: Any, default_tz: tzinfo | None = None) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz) if default_tz is not None else dt.astimezone()
    return dt


def _epoch_to_local_iso(epoch_sec: Any) -> str | None:
    try:
        val = float(epoch_sec)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return datetime.fromtimestamp(val).astimezone().isoformat(timespec="seconds")


def _pid_alive(pid: Any) -> bool:
    try:
        n = int(pid)
    except (TypeError, ValueError):
        return False
    if n <= 0:
        return False
    try:
        os.kill(n, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def load_codex_live_quota(sessions_dir: Path | None = None) -> dict[str, Any]:
    """只读扫描 ~/.codex/sessions/ 最近会话日志中的 token_count / rate_limits（不碰 auth.json）。"""
    if sessions_dir is None:
        override = (os.environ.get("COLLAB_CODEX_SESSIONS_DIR") or "").strip()
        if override:
            sessions_dir = Path(override).expanduser()
        elif DEFAULT_CODEX_SESSIONS_DIR != _IMPORT_CODEX_SESSIONS_DIR:
            sessions_dir = DEFAULT_CODEX_SESSIONS_DIR
        else:
            dynamic_default = Path.home() / ".codex" / "sessions"
            if dynamic_default.is_dir() or FALLBACK_CODEX_SESSIONS_DIR == _IMPORT_CODEX_SESSIONS_DIR:
                sessions_dir = dynamic_default
            else:
                sessions_dir = FALLBACK_CODEX_SESSIONS_DIR
    if not sessions_dir.is_dir():
        return {"available": False}

    try:
        files = sorted(
            (p for p in sessions_dir.rglob("*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:12]
    except OSError:
        return {"available": False}

    best_rate: dict[str, Any] | None = None
    best_ts: str | None = None
    today_str = datetime.now().astimezone().date().isoformat()
    today_tokens = 0

    for fp in files:
        session_max_tot = 0
        is_today_file = False
        try:
            st = fp.stat()
            if datetime.fromtimestamp(st.st_mtime).astimezone().date().isoformat() == today_str:
                is_today_file = True
            with registry.public_file(fp, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "token_count" not in line and "rate_limits" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    info = payload.get("info")
                    if is_today_file and isinstance(info, dict):
                        tot_usage = info.get("total_token_usage")
                        if isinstance(tot_usage, dict):
                            t = int(tot_usage.get("total_tokens") or 0)
                            if t > session_max_tot:
                                session_max_tot = t
                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                        ts = obj.get("timestamp")
                        if best_rate is None or (isinstance(ts, str) and (best_ts is None or ts > best_ts)):
                            best_rate = rl
                            best_ts = ts if isinstance(ts, str) else best_ts
        except OSError:
            continue
        if is_today_file:
            today_tokens += session_max_tot

    if not best_rate:
        return {"available": False, "today_tokens": today_tokens if today_tokens > 0 else None}

    def _extract_bucket(raw_b: Any) -> tuple[float | None, str | None]:
        if not isinstance(raw_b, dict):
            return None, None
        used = raw_b.get("used_percent")
        rem: float | None = None
        if isinstance(used, (int, float)):
            rem = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
        return rem, _epoch_to_local_iso(raw_b.get("resets_at"))

    rem_5h, reset_5h = _extract_bucket(best_rate.get("primary"))
    rem_wk, reset_wk = _extract_bucket(best_rate.get("secondary"))
    plan_type = best_rate.get("plan_type") if isinstance(best_rate.get("plan_type"), str) else None
    return {
        "available": True,
        "quota_5h_remaining_pct": rem_5h,
        "quota_week_remaining_pct": rem_wk,
        "reset_5h_at": reset_5h,
        "reset_week_at": reset_wk,
        "plan_type": plan_type,
        "updated_at": best_ts,
        "today_tokens": today_tokens if today_tokens > 0 else None,
    }


def _post_local_hub(hub: dict[str, Any], method: str) -> dict[str, Any] | None:
    """仅向本机 127.0.0.1 Antigravity Language Server Hub 请求只读额度摘要。"""
    http_port = hub.get("httpPort")
    https_port = hub.get("httpsPort")
    csrf = hub.get("csrfToken")
    if not csrf or (not http_port and not https_port):
        return None
    use_https = not http_port and bool(https_port)
    port = int(http_port or https_port)
    scheme = "https" if use_https else "http"
    url = f"{scheme}://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-codeium-csrf-token": str(csrf),
        },
    )
    ctx = ssl._create_unverified_context() if use_https else None
    try:
        with urllib.request.urlopen(req, timeout=1.5, context=ctx) as resp:
            if resp.status < 200 or resp.status >= 300:
                return None
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else None
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
        return None


def load_agy_live_quota(daemon_dirs: tuple[Path, ...] | None = None) -> dict[str, Any]:
    """从本机运行中的 Antigravity Hub 读取 agy 实时剩余额度（不泄露任何凭据）。"""
    if (os.environ.get("COLLAB_AGY_LIVE_QUOTA_DISABLE") or "").strip().lower() in ("1", "true", "yes"):
        return {"available": False}

    now = time.monotonic()
    if daemon_dirs is None and _AGY_LIVE_CACHE["data"] is not None and (now - _AGY_LIVE_CACHE["ts"]) < 15.0:
        return _AGY_LIVE_CACHE["data"]

    if daemon_dirs is not None:
        dirs = daemon_dirs
    elif DEFAULT_AGY_DAEMON_DIRS != _IMPORT_AGY_DAEMON_DIRS:
        dirs = DEFAULT_AGY_DAEMON_DIRS
    else:
        custom_daemon = (os.environ.get("COLLAB_AGY_DAEMON_DIR") or "").strip()
        extra = (Path(custom_daemon).expanduser(),) if custom_daemon else ()
        dirs = extra + (Path.home() / ".gemini" / "antigravity" / "daemon",)
    hubs: list[tuple[float, dict[str, Any]]] = []
    for d in dirs:
        try:
            if not d.is_dir():
                continue
        except OSError:
            continue
        try:
            for fp in d.glob("hub_*.json"):
                try:
                    with registry.public_file(fp) as stream:
                        info = json.load(stream)
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(info, dict) and info.get("csrfToken") and _pid_alive(info.get("pid")):
                    hubs.append((fp.stat().st_mtime, info))
        except OSError:
            continue
    hubs.sort(key=lambda item: item[0], reverse=True)

    result: dict[str, Any] = {"available": False}
    for _mtime, hub in hubs:
        raw = _post_local_hub(hub, "RetrieveUserQuotaSummary")
        groups_out: list[dict[str, Any]] = []
        parsed_groups: list[dict[str, Any]] = []
        rem_5h: float | None = None
        rem_wk: float | None = None
        reset_at: str | None = None
        reset_5h_at: str | None = None
        reset_week_at: str | None = None
        selected_pool: str | None = None

        if isinstance(raw, dict):
            root_obj = raw.get("response") if isinstance(raw.get("response"), dict) else raw
            raw_groups = root_obj.get("groups") if isinstance(root_obj.get("groups"), list) else []
            for g in raw_groups:
                if not isinstance(g, dict):
                    continue
                g_label = str(g.get("displayName") or g.get("description") or "Gemini").strip()
                g_id = str(g.get("groupId") or g.get("id") or "").strip()
                is_gemini = "gemini" in f"{g_label} {g_id}".lower()
                buckets_out: list[dict[str, Any]] = []
                g_rem_5h: float | None = None
                g_rem_wk: float | None = None
                g_reset_5h: str | None = None
                g_reset_wk: str | None = None
                for b in g.get("buckets") or []:
                    if not isinstance(b, dict):
                        continue
                    frac = b.get("remainingFraction")
                    if not isinstance(frac, (int, float)):
                        continue
                    pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
                    win = str(b.get("window") or b.get("displayName") or b.get("bucketId") or "").strip()
                    rt = str(b.get("resetTime") or "").strip() or None
                    buckets_out.append({
                        "window_label": win or "额度窗口",
                        "remaining_pct": pct,
                        "reset_at": rt,
                    })
                    low = (win + " " + str(b.get("bucketId") or "")).lower()
                    if any(k in low for k in ("5h", "5-h", "five", "18000")):
                        if g_rem_5h is None or pct < g_rem_5h:
                            g_rem_5h = pct
                            g_reset_5h = rt
                        elif rt and not g_reset_5h:
                            g_reset_5h = rt
                    elif any(k in low for k in ("week", "7d", "168h", "604800")):
                        if g_rem_wk is None or pct < g_rem_wk:
                            g_rem_wk = pct
                            g_reset_wk = rt
                        elif rt and not g_reset_wk:
                            g_reset_wk = rt
                if buckets_out:
                    groups_out.append({"label": g_label, "buckets": buckets_out})
                    parsed_groups.append({
                        "label": g_label,
                        "is_gemini": is_gemini,
                        "rem_5h": g_rem_5h,
                        "rem_wk": g_rem_wk,
                        "reset_5h": g_reset_5h,
                        "reset_wk": g_reset_wk,
                    })

        if parsed_groups:
            gemini_groups = [entry for entry in parsed_groups if entry["is_gemini"]]
            selected_groups = gemini_groups or parsed_groups
            if gemini_groups:
                selected_pool = gemini_groups[0]["label"]
            for entry in selected_groups:
                g_5h = entry["rem_5h"]
                g_r5 = entry["reset_5h"]
                if g_5h is not None and (rem_5h is None or g_5h < rem_5h):
                    rem_5h = g_5h
                    reset_5h_at = g_r5
                    if g_r5:
                        reset_at = g_r5
                elif g_r5 and not reset_5h_at:
                    reset_5h_at = g_r5
                    if not reset_at:
                        reset_at = g_r5

                g_wk = entry["rem_wk"]
                g_rwk = entry["reset_wk"]
                if g_wk is not None and (rem_wk is None or g_wk < rem_wk):
                    rem_wk = g_wk
                    reset_week_at = g_rwk
                elif g_rwk and not reset_week_at:
                    reset_week_at = g_rwk

        if not groups_out:
            cfg = _post_local_hub(hub, "GetCascadeModelConfigData")
            if isinstance(cfg, dict) and isinstance(cfg.get("clientModelConfigs"), list):
                model_entries: list[dict[str, Any]] = []
                seen_labels: set[str] = set()
                for mc in cfg["clientModelConfigs"]:
                    if not isinstance(mc, dict) or mc.get("disabled"):
                        continue
                    qi = mc.get("quotaInfo")
                    if not isinstance(qi, dict):
                        continue
                    lbl = str(mc.get("label") or "").strip()
                    if not lbl or lbl in seen_labels:
                        continue
                    seen_labels.add(lbl)
                    frac = qi.get("remainingFraction")
                    pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1) if isinstance(frac, (int, float)) else 0.0
                    rt = str(qi.get("resetTime") or "").strip() or None
                    model_entries.append({
                        "bucket": {"window_label": lbl, "remaining_pct": pct, "reset_at": rt},
                        "is_gemini": "gemini" in lbl.lower(),
                        "pct": pct,
                        "rt": rt,
                    })
                if model_entries:
                    gemini_entries = [entry for entry in model_entries if entry["is_gemini"]]
                    selected_entries = gemini_entries or model_entries
                    if gemini_entries:
                        selected_pool = "Gemini Models"
                    for entry in selected_entries:
                        if rem_5h is None or entry["pct"] < rem_5h:
                            rem_5h = entry["pct"]
                            if entry["rt"]:
                                reset_at = entry["rt"]
                                reset_5h_at = entry["rt"]
                    groups_out.append({
                        "label": "Antigravity 模型额度",
                        "buckets": [entry["bucket"] for entry in model_entries[:12]],
                    })

        if groups_out:
            result = {
                "available": True,
                "selected_pool": selected_pool,
                "quota_5h_remaining_pct": rem_5h,
                "quota_week_remaining_pct": rem_wk,
                "reset_at": reset_at or reset_week_at,
                "reset_5h_at": reset_5h_at,
                "reset_week_at": reset_week_at,
                "groups": groups_out,
            }
            break

    if daemon_dirs is None:
        _AGY_LIVE_CACHE["ts"] = now
        _AGY_LIVE_CACHE["data"] = result
    return result


def detect_quota_error(stderr: str = "", stdout: str = "") -> str | None:
    """识别报错输出中的明确用量/限流错误，返回匹配片段；未命中返回 None。"""
    for chunk in (stderr or "", (stdout or "")[:16_384]):
        if not chunk:
            continue
        match = QUOTA_ERROR_RE.search(chunk)
        if match:
            start = max(0, match.start() - 40)
            end = min(len(chunk), match.end() + 120)
            return chunk[start:end].strip()
    return None


def _resolve_clock_time(
    now: datetime,
    hour24: int,
    minute: int,
    second: int,
    tz_label: str | None,
) -> datetime:
    target_tz = timezone.utc if (tz_label or "").upper() in ("UTC", "GMT") else now.tzinfo
    now_in_tz = now.astimezone(target_tz) if target_tz is not None else now
    candidate = now_in_tz.replace(hour=hour24, minute=minute, second=second, microsecond=0)
    if candidate <= now_in_tz:
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone(now.tzinfo)


def parse_reset_at(text: str, *, now: datetime | None = None) -> datetime:
    """从限流报错文本中解析重置时刻；无法解析时默认保守冷却 15 分钟。"""
    base = _now_local(now)
    src = text or ""

    for m in _ISO_IN_TEXT_RE.finditer(src):
        dt = _parse_iso_dt(m.group(1), base.tzinfo)
        if dt is not None and dt > base:
            return dt.astimezone(base.tzinfo).replace(microsecond=0)

    for m in _TIME_12H_RE.finditer(src):
        hr = int(m.group(1))
        mn = int(m.group(2))
        sc = int(m.group(3) or 0)
        ampm = m.group(4).upper()
        if not (1 <= hr <= 12 and 0 <= mn <= 59 and 0 <= sc <= 59):
            continue
        hr24 = (0 if hr == 12 else hr) if ampm == "AM" else (12 if hr == 12 else hr + 12)
        return _resolve_clock_time(base, hr24, mn, sc, m.group(5))

    for m in _TIME_24H_CTX_RE.finditer(src):
        hr = int(m.group(1))
        mn = int(m.group(2))
        sc = int(m.group(3) or 0)
        if not (0 <= hr <= 23 and 0 <= mn <= 59 and 0 <= sc <= 59):
            continue
        return _resolve_clock_time(base, hr, mn, sc, m.group(4))

    for m in _REL_DURATION_RE.finditer(src):
        hrs = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        secs = int(m.group(3) or 0)
        total = hrs * 3600 + mins * 60 + secs
        if total > 0:
            return (base + timedelta(seconds=total)).replace(microsecond=0)

    m_sec = _REL_SECONDS_BARE_RE.search(src)
    if m_sec:
        secs = int(m_sec.group(1))
        if secs > 0:
            return (base + timedelta(seconds=secs)).replace(microsecond=0)

    return (base + timedelta(minutes=DEFAULT_COOLDOWN_MINUTES)).replace(microsecond=0)


def _state_path(root: Path) -> Path:
    return registry.safe_path(root, STATE_FILENAME)


def _lock_path(root: Path) -> Path:
    return registry.safe_path(root, LOCK_FILENAME)


def _load_state_unlocked(root: Path) -> dict[str, Any]:
    path = _state_path(root)
    if not path.exists():
        return {"v": 1, "cooldowns": {}}
    try:
        with registry.public_file(path) as stream:
            data = json.load(stream)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"v": 1, "cooldowns": {}}
    if not isinstance(data, dict) or not isinstance(data.get("cooldowns"), dict):
        return {"v": 1, "cooldowns": {}}
    return data


def _write_state_locked(root: Path, state: dict[str, Any]) -> None:
    registry.write_json(_state_path(root), state)


def _live_for_provider(
    provider: str,
    *,
    root: Path | None = None,
    now: datetime | None = None,
    live_quotas: dict[str, dict[str, Any]] | None = None,
    codex_sessions_dir: Path | None = None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
) -> dict[str, Any] | None:
    if provider not in ("agy", "codex"):
        return None
    if live_quotas is not None and provider in live_quotas:
        return live_quotas[provider]
    if provider == "agy":
        return load_agy_live_quota(agy_daemon_dirs)
    session = load_codex_live_quota(codex_sessions_dir)
    if root is None:
        return session
    from collab import codex_probe

    cache = codex_probe.read_cache(root)
    if cache is None:
        return session
    chosen, _ = codex_probe.select_reading(session, cache, _now_local(now))
    return chosen


def _snapshot_live(live: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(live, dict) or not live.get("available"):
        return None
    snap = {
        "available": True,
        "quota_5h_remaining_pct": live.get("quota_5h_remaining_pct"),
        "quota_week_remaining_pct": live.get("quota_week_remaining_pct"),
        "updated_at": live.get("updated_at"),
    }
    if isinstance(live.get("plan_type"), str) and live.get("plan_type"):
        snap["plan_type"] = live["plan_type"]
    return snap


def record_cooldown(
    root: Path,
    agent: str,
    *,
    available_at: datetime | str | None = None,
    detail: str = "",
    now_dt: datetime | None = None,
    live_quota: dict[str, Any] | None = None,
    codex_sessions_dir: Path | None = None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """写入指定 Agent 的运行时撞限冷却记录（跨进程短锁 + 原子写）。"""
    agents = registry.read(root)
    if agent not in agents:
        raise ValueError(f"未知 Agent：{agent}")
    now = _now_local(now_dt)
    if available_at is None:
        avail_dt = (now + timedelta(minutes=DEFAULT_COOLDOWN_MINUTES)).replace(microsecond=0)
    elif isinstance(available_at, datetime):
        avail_dt = (available_at.astimezone(now.tzinfo) if available_at.tzinfo else available_at.replace(tzinfo=now.tzinfo)).replace(microsecond=0)
    else:
        parsed = _parse_iso_dt(available_at, now.tzinfo)
        if parsed is None:
            raise ValueError(f"无效的 available_at：{available_at}")
        avail_dt = parsed.astimezone(now.tzinfo).replace(microsecond=0)

    provider = agents[agent]["quota_provider"]
    if live_quota is None and provider == "agy":
        invalidate_agy_live_cache()
    live = live_quota if live_quota is not None else _live_for_provider(
        provider,
        root=root,
        now=now,
        codex_sessions_dir=codex_sessions_dir,
        agy_daemon_dirs=agy_daemon_dirs,
    )
    entry: dict[str, Any] = {
        "reason": REASON_QUOTA_EXHAUSTED,
        "available_at": avail_dt.isoformat(timespec="seconds"),
        "recorded_at": now.isoformat(timespec="seconds"),
    }
    if detail:
        entry["detail"] = detail[:300]
    snap = _snapshot_live(live)
    if snap is not None:
        entry["live_snapshot"] = snap

    root.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(root), "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state_unlocked(root)
            cooldowns = dict(state.get("cooldowns") or {})
            cooldowns[agent] = entry
            _write_state_locked(root, {"v": 1, "cooldowns": cooldowns})
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    return entry


def record_quota_error_if_detected(
    root: Path,
    agent: str,
    *,
    stderr: str = "",
    stdout: str = "",
    now_dt: datetime | None = None,
    codex_sessions_dir: Path | None = None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
) -> dict[str, Any] | None:
    """若输出包含明确限流/用量错误，则解析重置时刻并写入冷却记录。"""
    matched = detect_quota_error(stderr, stdout)
    if matched is None:
        return None
    now = _now_local(now_dt)
    # 优先从 stderr 解析时间，其次 stdout，避免被任务输入回显干扰
    parse_src = stderr if (stderr and QUOTA_ERROR_RE.search(stderr)) else ((stderr or "") + "\n" + (stdout or "")[:16_384])
    reset_dt = parse_reset_at(parse_src, now=now)
    return record_cooldown(
        root,
        agent,
        available_at=reset_dt,
        detail=matched,
        now_dt=now,
        codex_sessions_dir=codex_sessions_dir,
        agy_daemon_dirs=agy_daemon_dirs,
    )


def clear_cooldown(root: Path, agent: str) -> bool:
    """清理指定 Agent 的冷却记录。"""
    if not _state_path(root).exists():
        return False
    with open(_lock_path(root), "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state_unlocked(root)
            cooldowns = dict(state.get("cooldowns") or {})
            if agent not in cooldowns:
                return False
            cooldowns.pop(agent, None)
            _write_state_locked(root, {"v": 1, "cooldowns": cooldowns})
            return True
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _is_valid_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float))


def _live_is_all_positive(
    live: dict[str, Any] | None,
    *,
    require_both_windows: bool = False,
    now: datetime | None = None,
) -> bool:
    if not isinstance(live, dict) or not live.get("available"):
        return False
    if now is not None:
        for r_key in ("reset_5h_at", "reset_week_at"):
            r_dt = _parse_iso_dt(live.get(r_key), now.tzinfo)
            if r_dt is not None and r_dt <= now:
                return False
    rem_5h = live.get("quota_5h_remaining_pct")
    rem_wk = live.get("quota_week_remaining_pct")
    if require_both_windows:
        return (
            _is_valid_number(rem_5h)
            and _is_valid_number(rem_wk)
            and float(rem_5h) > 0
            and float(rem_wk) > 0
        )
    buckets = [float(v) for v in (rem_5h, rem_wk) if _is_valid_number(v)]
    return bool(buckets) and all(v > 0 for v in buckets)


def _live_recovered_since_cooldown(
    cd: dict[str, Any],
    live: dict[str, Any] | None,
    *,
    provider: str = "none",
    now: datetime | None = None,
) -> bool:
    """判断实时额度是否重新 > 0（避免用过期、半空或旧快照误清刚写入的冷却）。"""
    if not _live_is_all_positive(
        live,
        require_both_windows=(provider == "codex"),
        now=now,
    ):
        return False
    assert live is not None
    snap = cd.get("live_snapshot")
    tz = now.tzinfo if now is not None else None
    if isinstance(snap, dict):
        snap_plan = str(snap.get("plan_type") or "").strip()
        live_plan = str(live.get("plan_type") or "").strip()
        if snap_plan and live_plan and snap_plan != live_plan:
            return False

    if live.get("source") == "probe":
        if provider == "codex":
            from collab import codex_probe

            if not codex_probe.fresh(live, _now_local(now)):
                return False
        snap_plan = str(snap.get("plan_type") or "").strip() if isinstance(snap, dict) else ""
        live_plan = str(live.get("plan_type") or "").strip()
        if snap_plan and (not live_plan or snap_plan != live_plan):
            return False
        sample_dt = _parse_iso_dt(live.get("probe_started_at") or live.get("updated_at"), tz)
        rec_dt = _parse_iso_dt(cd.get("recorded_at"), tz)
        if rec_dt is not None and (sample_dt is None or sample_dt <= rec_dt):
            return False
        if isinstance(snap, dict):
            snap_dt = _parse_iso_dt(snap.get("updated_at"), tz)
            if snap_dt is not None and (sample_dt is None or sample_dt <= snap_dt):
                return False

    if not isinstance(snap, dict) or not snap.get("available"):
        return True
    snap_buckets = [
        float(v)
        for v in (snap.get("quota_5h_remaining_pct"), snap.get("quota_week_remaining_pct"))
        if _is_valid_number(v)
    ]
    if not snap_buckets or any(v <= 0 for v in snap_buckets):
        return True
    # 记录冷却当时实时读数就已是正数（常见于会话日志尚未刷新），仅当实时读数发生更新时才视为已恢复
    cur_sig = (
        live.get("quota_5h_remaining_pct"),
        live.get("quota_week_remaining_pct"),
        live.get("updated_at"),
    )
    snap_sig = (
        snap.get("quota_5h_remaining_pct"),
        snap.get("quota_week_remaining_pct"),
        snap.get("updated_at"),
    )
    return cur_sig != snap_sig


def _live_exhausted_until(live: dict[str, Any] | None, now: datetime) -> datetime | None:
    if not isinstance(live, dict) or not live.get("available"):
        return None
    candidates: list[datetime] = []
    checks = (
        (live.get("quota_5h_remaining_pct"), live.get("reset_5h_at") or live.get("reset_at")),
        (live.get("quota_week_remaining_pct"), live.get("reset_week_at") or live.get("reset_at")),
    )
    for rem, raw_reset in checks:
        if isinstance(rem, (int, float)) and float(rem) <= 0:
            reset_dt = _parse_iso_dt(raw_reset, now.tzinfo)
            if reset_dt is not None and reset_dt > now:
                candidates.append(reset_dt.astimezone(now.tzinfo))
    return max(candidates) if candidates else None


def _custom_quota_signals(tracks: dict[str, Any], now: datetime) -> tuple[datetime | None, bool]:
    if tracks.get("available") is not True or tracks.get("stale") is not False:
        return None, False
    candidates = []
    readings = []
    fallback = now + timedelta(minutes=DEFAULT_COOLDOWN_MINUTES)
    for track in ("cycles", "budget"):
        for item in tracks.get(track) or []:
            if item.get("blocking") is not True:
                continue
            reset_at = item.get("reset_at")
            reset = _parse_iso_dt(reset_at, now.tzinfo)
            if track == "cycles":
                remaining = item.get("remaining_pct")
            elif item.get("kind") == "spend":
                limit, used = item.get("limit"), item.get("used")
                remaining = float(limit) - float(used) if (
                    _is_valid_number(limit) and limit > 0 and _is_valid_number(used)
                ) else None
            else:
                remaining = item.get("remaining")
            readings.append(_is_valid_number(remaining) and float(remaining) > 0)
            if _is_valid_number(remaining) and float(remaining) <= 0:
                if reset is not None and reset > now:
                    candidates.append(reset)
                elif track == "budget" or not reset_at:
                    candidates.append(fallback)
    return max(candidates, default=None), bool(readings) and all(readings)


def _custom_quota_tracks(root, agent, provider, now, live_quotas, *, background_command: bool = False):
    from collab import quota

    override = None if live_quotas is None else live_quotas.get(agent, live_quotas.get(provider))
    if override is None:
        return quota.resolve_agent_quota(
            root, agent, provider, now=now, allow_command=True, background_command=background_command,
        )
    if "stale" in override:
        return override
    spec = quota.ensure_known_provider(root, provider)
    return quota._quota_tracks(spec, quota.normalize_snapshot(spec, override, now=now), now=now)


def _cleanup_cooldowns(root: Path, to_clear: dict[str, str]) -> None:
    if not to_clear or not _state_path(root).exists():
        return
    with open(_lock_path(root), "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state_unlocked(root)
            cooldowns = dict(state.get("cooldowns") or {})
            changed = False
            for agent, expected_rec in to_clear.items():
                cur = cooldowns.get(agent)
                if isinstance(cur, dict) and cur.get("recorded_at", "") == expected_rec:
                    cooldowns.pop(agent, None)
                    changed = True
            if changed:
                _write_state_locked(root, {"v": 1, "cooldowns": cooldowns})
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def check_all(
    root: Path,
    *,
    live_quotas: dict[str, dict[str, Any]] | None = None,
    now_dt: datetime | None = None,
    codex_sessions_dir: Path | None = None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
    background_command: bool = False,
) -> dict[str, dict[str, Any]]:
    """计算所有已注册 Agent 的可用状态，并自动清理已到期或已恢复的冷却记录。"""
    agents = registry.read(root)
    now = _now_local(now_dt)
    state = _load_state_unlocked(root)
    cooldowns: dict[str, Any] = state.get("cooldowns") or {}

    needed_providers = {row["quota_provider"] for row in agents.values() if row["quota_provider"] in ("agy", "codex")}
    resolved_live: dict[str, dict[str, Any] | None] = {}
    for prov in needed_providers:
        resolved_live[prov] = _live_for_provider(
            prov,
            root=root,
            now=now,
            live_quotas=live_quotas,
            codex_sessions_dir=codex_sessions_dir,
            agy_daemon_dirs=agy_daemon_dirs,
        )

    statuses: dict[str, dict[str, Any]] = {}
    to_clear: dict[str, str] = {}

    for agent, row in agents.items():
        provider = row["quota_provider"]
        live = resolved_live.get(provider)
        tracks = None
        all_blocking_positive = False
        if provider in ("none", "agy", "codex"):
            exhausted_until = _live_exhausted_until(live, now)
        else:
            tracks = _custom_quota_tracks(
                root, agent, provider, now, live_quotas, background_command=background_command,
            )
            exhausted_until, all_blocking_positive = _custom_quota_signals(tracks, now)

        cd_until: datetime | None = None
        cd = cooldowns.get(agent)
        if isinstance(cd, dict):
            cd_dt = _parse_iso_dt(cd.get("available_at"), now.tzinfo)
            if cd_dt is None or now >= cd_dt:
                to_clear[agent] = str(cd.get("recorded_at") or "")
            else:
                if tracks is None:
                    recovered = exhausted_until is None and _live_recovered_since_cooldown(
                        cd,
                        live,
                        provider=provider,
                        now=now,
                    )
                else:
                    updated = _parse_iso_dt(tracks.get("updated_at"), now.tzinfo)
                    recorded = _parse_iso_dt(cd.get("recorded_at"), now.tzinfo)
                    recovered = all_blocking_positive and updated is not None and recorded is not None and updated > recorded
                if recovered:
                    to_clear[agent] = str(cd.get("recorded_at") or "")
                else:
                    cd_until = cd_dt.astimezone(now.tzinfo)

        block_candidates = [dt for dt in (exhausted_until, cd_until) if dt is not None]
        if block_candidates:
            avail_at = max(block_candidates).astimezone(now.tzinfo).isoformat(timespec="seconds")
            statuses[agent] = {
                "available": False,
                "unavailable_reason": REASON_QUOTA_EXHAUSTED,
                "available_at": avail_at,
            }
        else:
            statuses[agent] = {
                "available": True,
                "unavailable_reason": None,
                "available_at": None,
            }

    if to_clear:
        _cleanup_cooldowns(root, to_clear)
    return statuses


def check_agent(
    root: Path,
    agent: str,
    *,
    live_quotas: dict[str, dict[str, Any]] | None = None,
    now_dt: datetime | None = None,
    codex_sessions_dir: Path | None = None,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """查询单个已注册 Agent 的可用状态。"""
    statuses = check_all(
        root,
        live_quotas=live_quotas,
        now_dt=now_dt,
        codex_sessions_dir=codex_sessions_dir,
        agy_daemon_dirs=agy_daemon_dirs,
    )
    if agent not in statuses:
        raise ValueError(f"未知 Agent：{agent}")
    return statuses[agent]


def format_unavailable_message(agent: str, status: dict[str, Any]) -> str:
    """格式化拒单提示文本（含原因、预计恢复时间与 --force 提示）。"""
    reason = status.get("unavailable_reason") or REASON_QUOTA_EXHAUSTED
    avail_at = status.get("available_at") or "未知"
    return (
        f"Agent '{agent}' 当前不可用（原因：{reason}，预计恢复时间：{avail_at}）。"
        "如需强制执行或投递，请加 --force。"
    )
