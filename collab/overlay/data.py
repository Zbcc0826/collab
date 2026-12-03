"""协作台浮层的只读数据聚合层：群聊消息、安全文本预览与无凭据模型额度汇总。"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from collab import availability, helper_models, mail, projects, schema
from collab import codex_probe

PREVIEW_MAX_BYTES = 16_384
TOKENS_USED_RE = re.compile(r"tokens\s+used\s*[\r\n:]+\s*([\d,]+)", re.IGNORECASE)
DEFAULT_DAILY_TOKENS_CACHE: Path | None = None

CALL_STATE_LABELS = {
    "pending": "等待执行",
    "running": "执行中",
    "done": "已完成",
    "error": "执行失败",
    "unknown": "状态未知",
    "cancelling": "已请求中止",
    "cancelled": "已中止",
}


def _parse_iso_epoch(raw: Any) -> float | None:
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
        dt = dt.astimezone()
    return dt.timestamp()


def normalize_call_state(raw_status: Any) -> str:
    """将 call 的原始 status 规范化为浮层状态。"""
    if raw_status in (None, "", "open", "pending"):
        return "pending"
    if raw_status in schema.STATUS_FILTERS:
        return str(raw_status)
    return "unknown"


def _parse_codex_tokens(stderr_tail: Any) -> int | None:
    if not isinstance(stderr_tail, str) or not stderr_tail:
        return None
    matches = TOKENS_USED_RE.findall(stderr_tail)
    if not matches:
        return None
    try:
        return int(matches[-1].replace(",", ""))
    except ValueError:
        return None


def _load_all_messages_checked(root: Path) -> list[dict[str, Any]]:
    """读取全部 inbox 中满足基本信封字段的有效留言，并按带时区时刻 + 完整 ID 稳定排序。"""
    agents = schema.registry.read(root)
    rows: list[tuple[int, float, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for path in schema.iter_message_files(root):
        try:
            item = schema.load_message(path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        msg_id = item.get("id")
        kind = item.get("kind")
        sender = item.get("from")
        recipient = item.get("to")
        if (
            not isinstance(msg_id, str)
            or not msg_id.strip()
            or kind not in schema.KINDS
            or sender not in agents
            or recipient not in agents
        ):
            continue
        if msg_id in seen_ids:
            continue
        seen_ids.add(msg_id)
        epoch = _parse_iso_epoch(item.get("created_at"))
        # 无效时间戳排到有效时间戳之后，仍按完整 ID 稳定排序
        order_flag = 0 if epoch is not None else 1
        rows.append((order_flag, epoch if epoch is not None else 0.0, msg_id, item))
    rows.sort(key=lambda tup: (tup[0], tup[1], tup[2]))
    return [tup[3] for tup in rows]


def build_messages_payload(
    root: Path,
    *,
    to: str | None = None,
    sender: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    project: str | None = None,
    viewer: str | None = None,
) -> dict[str, Any]:
    """聚合群聊式交互记录。支持按项目、收件人、发件人、kind 和 call 状态筛选。

    viewer 是「以谁的收发来整理」：收到、发出排在前面，项目里其他人的往来仍保留。
    """
    agents = schema.registry.read(root)
    if to is not None and to not in agents:
        raise ValueError(f"to 只能是 {'、'.join(agents)}")
    if sender is not None and sender not in agents:
        raise ValueError(f"from 只能是 {'、'.join(agents)}")
    if viewer is not None and viewer not in agents:
        raise ValueError(f"viewer 只能是 {'、'.join(agents)}")
    if kind is not None and kind not in schema.KINDS:
        raise ValueError(f"kind 只能是 {'、'.join(schema.KINDS)}")
    if status is not None and status not in schema.STATUS_FILTERS:
        raise ValueError(f"status 只能是 {'、'.join(schema.STATUS_FILTERS)}")
    if project is not None:
        projects.get_project(root, project)

    all_msgs = _load_all_messages_checked(root)
    if project is not None:
        all_msgs = [item for item in all_msgs if projects.project_of(item) == project]
    by_id = {m["id"]: m for m in all_msgs}

    counts = {"total": len(all_msgs), **dict.fromkeys(schema.STATUS_FILTERS, 0), "unknown": 0}
    for m in all_msgs:
        if m.get("kind") == "call":
            st = normalize_call_state(m.get("status"))
            counts[st] = counts.get(st, 0) + 1

    rendered: list[dict[str, Any]] = []
    for item in all_msgs:
        if to and item.get("to") != to:
            continue
        if sender and item.get("from") != sender:
            continue
        if kind and item.get("kind") != kind:
            continue
        if status:
            if item.get("kind") != "call":
                continue
            if normalize_call_state(item.get("status")) != status:
                continue

        msg_kind = item["kind"]
        entry: dict[str, Any] = {
            "id": item["id"],
            "short_id": item["id"][-8:],
            "kind": msg_kind,
            "from": item["from"],
            "to": item["to"],
            "mention": f"@{item['to']}",
            "created_at": item.get("created_at") or "",
            "subject": item.get("subject") or "",
            "body": item.get("body") or "",
            "tags": item.get("tags") if isinstance(item.get("tags"), list) else [],
            "relates_to": item.get("relates_to"),
            "project": projects.project_of(item),
            "lane": mail.lane_for(item, viewer) if viewer else None,
        }

        if msg_kind == "call":
            call_block = item.get("call") if isinstance(item.get("call"), dict) else {}
            state = normalize_call_state(item.get("status"))
            started_epoch = _parse_iso_epoch(item.get("started_at"))
            finished_epoch = _parse_iso_epoch(item.get("finished_at"))
            duration_sec: int | None = None
            if started_epoch is not None and finished_epoch is not None and finished_epoch >= started_epoch:
                duration_sec = int(round(finished_epoch - started_epoch))
            entry["state"] = state
            entry["state_label"] = CALL_STATE_LABELS[state]
            entry["raw_status"] = item.get("status")
            entry["cli"] = call_block.get("cli") or ""
            entry["model"] = call_block.get("model")
            entry["mode"] = call_block.get("mode")
            entry["sandbox"] = call_block.get("sandbox")
            entry["started_at"] = item.get("started_at") or None
            entry["finished_at"] = item.get("finished_at") or None
            entry["duration_sec"] = duration_sec
            entry["exit_code"] = item.get("exit_code") if isinstance(item.get("exit_code"), int) else None
            entry["has_input"] = bool(call_block.get("input_path"))
            entry["has_output"] = bool(call_block.get("output_path"))
            entry["output_exists"] = bool(
                call_block.get("output_path") and Path(str(call_block["output_path"])).is_file()
            )
            entry["has_error_tail"] = bool(item.get("stderr_tail"))
            entry["tokens_used"] = _parse_codex_tokens(item.get("stderr_tail"))
        elif msg_kind == "review":
            rev = item.get("review") if isinstance(item.get("review"), dict) else {}
            tid = rev.get("target_id") or ""
            target = by_id.get(tid)
            entry["verdict"] = rev.get("verdict") or ""
            entry["comment"] = rev.get("comment") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None
        elif msg_kind == "reply":
            rep = item.get("reply") if isinstance(item.get("reply"), dict) else {}
            tid = rep.get("target_id") or ""
            target = by_id.get(tid)
            entry["stance"] = rep.get("stance") or ""
            entry["comment"] = rep.get("comment") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None
        elif msg_kind == "report":
            rep = item.get("report") if isinstance(item.get("report"), dict) else {}
            tid = rep.get("target_id") or ""
            target = by_id.get(tid)
            rep_status = rep.get("status") or "done"
            if rep_status not in schema.REPORT_STATUSES:
                rep_status = "unknown"
            entry["status"] = rep_status
            entry["state"] = rep_status
            entry["state_label"] = CALL_STATE_LABELS.get(rep_status, "状态未知")
            exit_val = rep.get("exit_code")
            entry["exit_code"] = exit_val if isinstance(exit_val, int) and not isinstance(exit_val, bool) else None
            dur_val = rep.get("duration_sec")
            entry["duration_sec"] = dur_val if isinstance(dur_val, int) and not isinstance(dur_val, bool) else None
            entry["output_path"] = rep.get("output_path") or ""
            entry["summary"] = rep.get("summary") or ""
            entry["target_id"] = tid
            entry["target_short_id"] = tid[-8:] if tid else ""
            entry["target_available"] = target is not None
            entry["target_subject"] = target.get("subject") if target else None

        rendered.append(entry)

    if viewer:
        lane_rank = {"received": 0, "sent": 1, "other": 2}
        rendered.sort(key=lambda entry: (lane_rank.get(entry.get("lane"), 9), entry.get("created_at") or "", entry["id"]))

    return {
        "ok": True,
        "workspace": str(root),
        "agents": list(agents),
        "project": project,
        "viewer": viewer,
        "counts": counts,
        "messages": rendered,
    }


def read_safe_preview(root: Path, message_id: str, slot: str) -> dict[str, Any]:
    """仅允许按 (message_id, input|output) 安全读取位于 workspace_root 内的普通文本文件。"""
    if slot not in ("input", "output"):
        raise ValueError("slot 只能是 input 或 output")
    _msg_path, message = schema.find_message(root, message_id)
    if message.get("kind") != "call":
        raise ValueError("仅支持预览 call 留言的任务或产出文件")
    call_block = message.get("call") if isinstance(message.get("call"), dict) else {}
    raw_path = call_block.get("input_path" if slot == "input" else "output_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "available": False, "reason": "路径未记录", "text": ""}

    p = Path(raw_path)
    if not p.exists():
        return {"ok": False, "available": False, "reason": "文件尚未生成", "text": ""}
    if p.is_symlink():
        return {"ok": False, "available": False, "reason": "拒绝读取符号链接", "text": ""}

    resolved_root = root.resolve()
    resolved_target = p.resolve()
    if resolved_target != resolved_root and resolved_root not in resolved_target.parents:
        return {"ok": False, "available": False, "reason": "路径超出当前协作目录，摘要不可用", "text": ""}
    if not resolved_target.is_file():
        return {"ok": False, "available": False, "reason": "不是普通文件", "text": ""}

    try:
        with schema.registry.public_file(resolved_target, "rb") as fh:
            chunk = fh.read(PREVIEW_MAX_BYTES + 1)
    except OSError:
        return {"ok": False, "available": False, "reason": "读取失败", "text": ""}

    if b"\x00" in chunk[:2048]:
        return {"ok": False, "available": False, "reason": "二进制文件不支持文本预览", "text": ""}

    truncated = len(chunk) > PREVIEW_MAX_BYTES
    text = chunk[:PREVIEW_MAX_BYTES].decode("utf-8", errors="replace")
    return {
        "ok": True,
        "available": True,
        "slot": slot,
        "message_id": message_id,
        "filename": resolved_target.name,
        "truncated": truncated,
        "text": text,
    }


def _load_daily_tokens_cache(cache_path: Path | None) -> dict[str, Any]:
    """只读读取无凭据的 daily_tokens_cache.json（需显式参数或 COLLAB_DAILY_TOKENS_CACHE）。"""
    path = cache_path
    if path is None:
        override = (os.environ.get("COLLAB_DAILY_TOKENS_CACHE") or "").strip()
        if override:
            path = Path(override).expanduser()
        elif DEFAULT_DAILY_TOKENS_CACHE is not None:
            path = DEFAULT_DAILY_TOKENS_CACHE
    if path is None or not path.is_file():
        return {"available": False, "reason": "来源未提供", "updated_at": None, "today_tokens": None, "days_7": []}
    try:
        with schema.registry.public_file(path) as stream:
            raw = json.load(stream)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"available": False, "reason": "缓存损坏", "updated_at": None, "today_tokens": None, "days_7": []}
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
        return {"available": False, "reason": "格式不兼容", "updated_at": None, "today_tokens": None, "days_7": []}

    by_date: dict[str, dict[str, Any]] = {}
    for entry in raw["entries"].values():
        if not isinstance(entry, dict):
            continue
        daily = entry.get("dailyUsage")
        if not isinstance(daily, dict):
            continue
        for date_key, bucket in daily.items():
            if not isinstance(bucket, dict) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date_key)):
                continue
            in_tok = int(bucket.get("inTok") or 0)
            cache_tok = int(bucket.get("cacheTok") or 0)
            out_tok = int(bucket.get("outTok") or 0)
            tot = in_tok + cache_tok + out_tok
            agg = by_date.setdefault(date_key, {"total": 0, "in": 0, "cache": 0, "out": 0, "models": {}})
            agg["total"] += tot
            agg["in"] += in_tok
            agg["cache"] += cache_tok
            agg["out"] += out_tok
            models = bucket.get("models")
            if isinstance(models, dict):
                for m_name, m_tok in models.items():
                    if isinstance(m_name, str) and isinstance(m_tok, (int, float)) and m_tok > 0:
                        agg["models"][m_name] = agg["models"].get(m_name, 0) + int(m_tok)

    today = datetime.now().astimezone().date()
    days_7: list[dict[str, Any]] = []
    for i in range(7):
        dk = (today - timedelta(days=i)).isoformat()
        agg = by_date.get(dk)
        days_7.append({
            "date": dk,
            "total_tokens": agg["total"] if agg else 0,
            "input_tokens": agg["in"] if agg else 0,
            "cache_tokens": agg["cache"] if agg else 0,
            "output_tokens": agg["out"] if agg else 0,
            "models": agg["models"] if agg else {},
        })
    saved_at = raw.get("savedAt")
    updated_at: str | None = None
    if isinstance(saved_at, (int, float)) and saved_at > 0:
        updated_at = datetime.fromtimestamp(saved_at / 1000.0).astimezone().isoformat(timespec="seconds")
    return {
        "available": True,
        "reason": "",
        "updated_at": updated_at,
        "today_tokens": days_7[0]["total_tokens"],
        "days_7": days_7,
    }


DEFAULT_CODEX_SESSIONS_DIR = availability.DEFAULT_CODEX_SESSIONS_DIR
FALLBACK_CODEX_SESSIONS_DIR = availability.FALLBACK_CODEX_SESSIONS_DIR
DEFAULT_AGY_DAEMON_DIRS = availability.DEFAULT_AGY_DAEMON_DIRS
_AGY_LIVE_CACHE = availability._AGY_LIVE_CACHE
_epoch_to_local_iso = availability._epoch_to_local_iso
_pid_alive = availability._pid_alive
_load_codex_live_quota = availability.load_codex_live_quota
_post_local_hub = availability._post_local_hub
_load_agy_live_quota = availability.load_agy_live_quota


def _load_helper_models_summary(root: Path, api_model_calls: dict[str, int]) -> list[dict[str, Any]]:
    """无凭据地汇总已接入的 Helper API 模型列表（不返回 key_ref 或任何密钥）。"""
    try:
        rows = helper_models.metadata(root)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    items: list[dict[str, Any]] = []
    for alias in sorted(rows):
        row = rows[alias]
        host = urlsplit(row.get("base_url") or "").hostname or ""
        items.append(
            {
                "alias": alias,
                "model_id": str(row.get("model_id") or ""),
                "host": host,
                "calls": int(api_model_calls.get(alias, 0)),
            }
        )
    return items


def build_quota_payload(
    root: Path,
    *,
    daily_cache_path: Path | None = None,
    codex_sessions_dir: Path | None = None,
    probe_codex: bool = False,
    agy_daemon_dirs: tuple[Path, ...] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """聚合常驻简易额度条与详细用量面板数据（支持 agy 本机 Hub 与 Codex 本地会话实时额度，不泄露任何凭据）。"""
    all_msgs = _load_all_messages_checked(root)
    moment = now.astimezone() if isinstance(now, datetime) else datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
    today = moment.date()
    seven_days_ago = today - timedelta(days=6)

    cli_stats: dict[str, dict[str, Any]] = {
        "agy": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "codex": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "cursor-cli": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        "api": {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
    }
    agents = schema.registry.read(root)
    by_sender: dict[str, int] = {ag: 0 for ag in agents}
    by_recipient: dict[str, int] = {ag: 0 for ag in agents}
    by_recipient_7d: dict[str, int] = {ag: 0 for ag in agents}

    for item in all_msgs:
        if item.get("kind") != "call":
            continue
        call_block = item.get("call") if isinstance(item.get("call"), dict) else {}
        cli_name = str(call_block.get("cli") or "")
        if cli_name == "cursor":
            cli_name = "cursor-cli"
        elif cli_name == "plan":
            cli_name = "api"
        if not cli_name:
            continue
        st = cli_stats.setdefault(
            cli_name,
            {"calls_total": 0, "calls_7d": 0, "done_calls": 0, "tokens_known_calls": 0, "known_tokens": 0, "models": {}},
        )
        st["calls_total"] += 1
        by_sender[item["from"]] = by_sender.get(item["from"], 0) + 1
        by_recipient[item["to"]] = by_recipient.get(item["to"], 0) + 1

        state = normalize_call_state(item.get("status"))
        if state == "done":
            st["done_calls"] += 1

        ts_epoch = _parse_iso_epoch(item.get("finished_at")) or _parse_iso_epoch(item.get("created_at"))
        if ts_epoch is not None:
            dt_date = datetime.fromtimestamp(ts_epoch).astimezone().date()
            if seven_days_ago <= dt_date <= today:
                st["calls_7d"] += 1
                by_recipient_7d[item["to"]] = by_recipient_7d.get(item["to"], 0) + 1

        model_key = str(call_block.get("model") or ("codex-local" if cli_name == "codex" else "unknown"))
        st["models"][model_key] = st["models"].get(model_key, 0) + 1

        tok = _parse_codex_tokens(item.get("stderr_tail"))
        if tok is not None:
            st["tokens_known_calls"] += 1
            st["known_tokens"] += tok

    agy_cache = _load_daily_tokens_cache(daily_cache_path)
    agy_live = _load_agy_live_quota(agy_daemon_dirs)
    if probe_codex:
        # 窗口到点或还没确认过时，在后台向 Codex 读一次。HTTP 请求立即返回，不阻塞浮层。
        codex_live = codex_probe.refresh_if_due(
            root,
            sessions_dir=codex_sessions_dir,
            now=moment,
            blocking=False,
        )
    else:
        session_live = _load_codex_live_quota(codex_sessions_dir)
        cache_live = codex_probe.read_cache(root)
        codex_live, _ = codex_probe.select_reading(session_live, cache_live, moment)
    avail_map = availability.check_all(
        root,
        live_quotas={"agy": agy_live, "codex": codex_live},
        now_dt=moment,
    )

    helper_list = _load_helper_models_summary(root, cli_stats["api"]["models"])
    api_status = (
        f"已接入 {len(helper_list)} 个 Helper 模型（直调 collab api 不计入 inbox）"
        if helper_list
        else "按本地调用留言统计（直调 collab api 不计入 inbox）"
    )
    channels = [
        {
            "id": "agy",
            "label": "Antigravity / Gemini",
            "quota_5h_remaining_pct": agy_live.get("quota_5h_remaining_pct") if agy_live.get("available") else None,
            "quota_week_remaining_pct": agy_live.get("quota_week_remaining_pct") if agy_live.get("available") else None,
            "reset_at": agy_live.get("reset_at") if agy_live.get("available") else None,
            "quota_groups": agy_live.get("groups", []) if agy_live.get("available") else [],
            "quota_status": (
                f"实时连接本机 Antigravity Hub（{agy_live['selected_pool']}）"
                if agy_live.get("available") and agy_live.get("selected_pool")
                else ("实时连接本机 Antigravity Hub" if agy_live.get("available") else "Antigravity Hub 未运行或未提供实时额度")
            ),
            "today_tokens": agy_cache["today_tokens"],
            "cache_updated_at": agy_cache["updated_at"],
            "cache_available": agy_cache["available"],
            "cache_note": agy_cache["reason"] or "本地历史缓存",
            "inbox_calls_total": cli_stats["agy"]["calls_total"],
            "inbox_calls_7d": cli_stats["agy"]["calls_7d"],
            "models": cli_stats["agy"]["models"],
        },
        {
            "id": "codex",
            "label": "Codex CLI",
            "quota_5h_remaining_pct": codex_live.get("quota_5h_remaining_pct") if codex_live.get("available") else None,
            "quota_week_remaining_pct": codex_live.get("quota_week_remaining_pct") if codex_live.get("available") else None,
            "reset_at": codex_live.get("reset_5h_at") if codex_live.get("available") else None,
            "reset_week_at": codex_live.get("reset_week_at") if codex_live.get("available") else None,
            "plan_type": codex_live.get("plan_type") if codex_live.get("available") else None,
            "today_tokens": codex_live.get("today_tokens"),
            "probing": bool(codex_live.get("probing")),
            "quota_status": (
                (
                    codex_live.get("quota_note")
                    or (
                        "已按刷新时间向 Codex 读取额度"
                        if codex_live.get("source") == "probe"
                        else f"实时读取 Codex 本地会话（{codex_live.get('plan_type') or 'local'}）"
                    )
                )
                if codex_live.get("available")
                else "按本地调用留言统计"
            ),
            "inbox_calls_total": cli_stats["codex"]["calls_total"],
            "inbox_calls_7d": cli_stats["codex"]["calls_7d"],
            "tokens_known_calls": cli_stats["codex"]["tokens_known_calls"],
            "known_tokens": cli_stats["codex"]["known_tokens"] if cli_stats["codex"]["tokens_known_calls"] > 0 else None,
            "models": cli_stats["codex"]["models"],
        },
        {
            "id": "api",
            "label": "API 通道 (OpenAI-compatible)",
            "quota_5h_remaining_pct": None,
            "quota_week_remaining_pct": None,
            "reset_at": None,
            "quota_status": api_status,
            "inbox_calls_total": cli_stats["api"]["calls_total"],
            "inbox_calls_7d": cli_stats["api"]["calls_7d"],
            "models": cli_stats["api"]["models"],
            "helper_models": helper_list,
            "helper_models_count": len(helper_list),
        },
    ]

    providers = {ch["id"]: ch for ch in channels}
    channels = []
    for agent, row in agents.items():
        provider = row["quota_provider"]
        if provider in providers:
            channel = dict(providers[provider])
        else:
            channel = {
                "quota_5h_remaining_pct": None,
                "quota_week_remaining_pct": None,
                "reset_at": None,
                "quota_status": "无实时额度接口，按本地留言统计",
                "inbox_calls_total": by_recipient.get(agent, 0),
                "inbox_calls_7d": by_recipient_7d.get(agent, 0),
            }
        if agent != provider:
            channel["inbox_calls_total"] = by_recipient.get(agent, 0)
            channel["inbox_calls_7d"] = by_recipient_7d.get(agent, 0)
        avail = avail_map.get(
            agent,
            {"available": True, "unavailable_reason": None, "available_at": None},
        )
        channel.update(
            id=agent,
            label=row["display_name"],
            short_name=row["short_name"],
            quota_provider=provider,
            enabled=row["enabled"],
            available=avail["available"],
            unavailable_reason=avail["unavailable_reason"],
            available_at=avail["available_at"],
        )
        channels.append(channel)
    if "api" not in agents:
        api_ch = dict(providers["api"])
        api_ch.update(available=True, unavailable_reason=None, available_at=None)
        channels.append(api_ch)

    return {
        "ok": True,
        "generated_at": schema.now_iso(),
        "timezone": datetime.now().astimezone().tzname() or "LOCAL",
        "channels": channels,
        "agy_daily_7d": agy_cache["days_7"],
        "distribution": {
            "by_from": by_sender,
            "by_to": by_recipient,
        },
    }
