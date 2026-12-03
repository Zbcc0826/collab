"""项目往来的压缩上下文。

智能体默认只拿时间线摘要。需要某封邮件的正文或任务摘录时，
显式点名 id。这样上下文不会把整个 inbox 原样塞进下一次调用。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from typing import Any

from collab import availability, projects, schema

# 时间线上每一封只保留这么多字。
DIGEST_CHARS = 120
# 点名加载时，正文和评价各自的上限。
LOAD_CHARS = 4_000
# 点名加载时，工作文件摘录上限。
WORK_EXCERPT_CHARS = 500
# 一次上下文里默认带上的最近往来封数。
DEFAULT_LIMIT = 24
MAX_LIMIT = 80
MAX_LOAD = 20

_LANE_ORDER = {"received": 0, "sent": 1, "other": 2}
_LANE_LABEL = {"received": "收到", "sent": "发出", "other": "其他"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SEARCH_MAX = 100


def _parent_id(message: dict[str, Any]) -> str | None:
    kind = message.get("kind")
    if kind in ("review", "reply", "report"):
        block = message.get(kind)
        if isinstance(block, dict):
            tid = block.get("target_id")
            if isinstance(tid, str) and tid:
                return tid
    relates = message.get("relates_to")
    if isinstance(relates, str) and relates:
        return relates
    return None


def _thread_root(msg_id: str, by_id: dict[str, dict[str, Any]]) -> str:
    cur = msg_id
    seen = {cur}
    for _ in range(32):
        msg = by_id.get(cur)
        if msg is None:
            break
        parent = _parent_id(msg)
        if not parent or parent not in by_id or parent in seen:
            break
        seen.add(parent)
        cur = parent
    return cur


def _parse_since(raw: Any) -> datetime | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise ValueError("since 必须是时间字符串")
    text = raw.strip()
    if not text:
        return None
    local_tz = datetime.now().astimezone().tzinfo
    if _DATE_RE.fullmatch(text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"无效的 since 时间：{raw}") from exc
        return dt.replace(tzinfo=local_tz)
    parsed = availability._parse_iso_dt(text, local_tz)
    if parsed is None:
        raise ValueError(f"无效的 since 时间：{raw}")
    return parsed


def _msg_dt(message: dict[str, Any], default_tz) -> datetime | None:
    raw = message.get("created_at")
    return availability._parse_iso_dt(raw, default_tz)


def _managed_input_text(root: Path, message: dict[str, Any]) -> str:
    """只为 --search 安全读取项目托管附件目录下的 input.md（忽略外部或符号链接路径）。"""
    if message.get("kind") != "call":
        return ""
    call = message.get("call") if isinstance(message.get("call"), dict) else {}
    raw_in = call.get("input_path")
    if not isinstance(raw_in, str) or not raw_in.strip():
        return ""
    path = Path(raw_in)
    if path.name != "input.md" or not path.is_file() or path.is_symlink():
        return ""
    try:
        artifacts_dir = schema.registry.safe_path(root, f"projects/{projects.project_of(message)}/artifacts").resolve()
        resolved = path.resolve()
    except (OSError, ValueError):
        return ""
    if artifacts_dir not in resolved.parents:
        return ""
    try:
        with schema.registry.public_file(resolved, "rb") as stream:
            chunk = stream.read(32_768)
    except OSError:
        return ""
    if b"\x00" in chunk[:256]:
        return ""
    return chunk.decode("utf-8", errors="replace")


def _matches_search(root: Path, message: dict[str, Any], needle_low: str) -> bool:
    fields: list[str] = [
        str(message.get("id") or ""),
        str(message.get("subject") or ""),
        str(message.get("body") or ""),
        str(message.get("from") or ""),
        str(message.get("to") or ""),
    ]
    kind = message.get("kind")
    if kind in ("review", "reply"):
        block = message.get(kind)
        if isinstance(block, dict):
            fields.append(str(block.get("comment") or ""))
    tags = message.get("tags")
    if isinstance(tags, list):
        fields.extend(str(t) for t in tags if isinstance(t, str))
    fields.extend(_work_names(message))
    managed_in = _managed_input_text(root, message)
    if managed_in:
        fields.append(managed_in)
    return any(needle_low in text.lower() for text in fields if text)


def _message_state_tag(message: dict[str, Any]) -> str:
    kind = message.get("kind")
    if kind == "call":
        return str(message.get("status") or "open")
    if kind == "report":
        block = message.get("report") if isinstance(message.get("report"), dict) else {}
        return str(block.get("status") or "done")
    if kind == "review":
        block = message.get("review") if isinstance(message.get("review"), dict) else {}
        return str(block.get("verdict") or "review")
    if kind == "reply":
        block = message.get("reply") if isinstance(message.get("reply"), dict) else {}
        return str(block.get("stance") or "reply")
    return str(kind or "")


def lane_for(message: dict[str, Any], viewer: str) -> str:
    """相对某个智能体，这封邮件是发出、收到，还是项目里其他人的往来。"""
    if message.get("from") == viewer:
        return "sent"
    if message.get("to") == viewer:
        return "received"
    return "other"


def _clip(text: Any, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _note_text(message: dict[str, Any]) -> str:
    if message.get("kind") == "review":
        block = message.get("review") if isinstance(message.get("review"), dict) else {}
        return str(block.get("comment") or "")
    if message.get("kind") == "reply":
        block = message.get("reply") if isinstance(message.get("reply"), dict) else {}
        return str(block.get("comment") or "")
    if message.get("kind") == "report":
        # 摘要可能摘自工作文件。时间线只留标题，点名加载才给正文。
        return ""
    return str(message.get("body") or "")


def _work_names(message: dict[str, Any]) -> list[str]:
    names: list[str] = []
    call = message.get("call") if isinstance(message.get("call"), dict) else {}
    report = message.get("report") if isinstance(message.get("report"), dict) else {}
    for raw in (call.get("input_path"), call.get("output_path"), report.get("output_path")):
        if isinstance(raw, str) and raw.strip():
            names.append(Path(raw).name)
    return names


def _excerpt_file(root: Path, raw_path: Any) -> dict[str, Any] | None:
    """只摘录协作目录内的普通文本。目录外的工作文件不进上下文。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path)
    if not path.is_file() or path.is_symlink():
        return {"name": path.name, "text": "", "note": "文件不在或不是普通文件"}
    resolved_root = root.resolve()
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return {"name": path.name, "text": "", "note": "路径在协作目录外，未收入上下文"}
    try:
        with schema.registry.public_file(resolved, "rb") as stream:
            chunk = stream.read(WORK_EXCERPT_CHARS + 1)
    except OSError:
        return {"name": path.name, "text": "", "note": "读取失败"}
    if b"\x00" in chunk[:256]:
        return {"name": resolved.name, "text": "", "note": "二进制文件不摘录"}
    text = chunk[:WORK_EXCERPT_CHARS].decode("utf-8", errors="replace")
    return {
        "name": resolved.name,
        "text": text,
        "truncated": len(chunk) > WORK_EXCERPT_CHARS,
    }


def _timeline_row(message: dict[str, Any], viewer: str, *, thread_id: str) -> dict[str, Any]:
    lane = lane_for(message, viewer)
    names = _work_names(message)
    return {
        "id": message.get("id"),
        "thread_id": thread_id,
        "at": message.get("created_at") or "",
        "lane": lane,
        "lane_label": _LANE_LABEL[lane],
        "kind": message.get("kind"),
        "from": message.get("from"),
        "to": message.get("to"),
        "subject": _clip(message.get("subject"), 80),
        "one_line": _clip(_note_text(message), DIGEST_CHARS),
        "work_files": names,
        "relates_to": message.get("relates_to"),
    }


def _loaded_row(root: Path, message: dict[str, Any], *, thread_id: str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": message.get("id"),
        "thread_id": thread_id,
        "project": projects.project_of(message),
        "kind": message.get("kind"),
        "from": message.get("from"),
        "to": message.get("to"),
        "created_at": message.get("created_at") or "",
        "subject": message.get("subject") or "",
        "body": _clip(message.get("body"), LOAD_CHARS),
        "relates_to": message.get("relates_to"),
    }
    kind = message.get("kind")
    if kind == "call":
        call = message.get("call") if isinstance(message.get("call"), dict) else {}
        row["status"] = message.get("status")
        row["cli"] = call.get("cli")
        row["work"] = [
            item
            for item in (
                _excerpt_file(root, call.get("input_path")),
                _excerpt_file(root, call.get("output_path")),
            )
            if item is not None
        ]
    elif kind == "review":
        block = message.get("review") if isinstance(message.get("review"), dict) else {}
        row["verdict"] = block.get("verdict")
        row["comment"] = _clip(block.get("comment"), LOAD_CHARS)
        row["target_id"] = block.get("target_id")
    elif kind == "reply":
        block = message.get("reply") if isinstance(message.get("reply"), dict) else {}
        row["stance"] = block.get("stance")
        row["comment"] = _clip(block.get("comment"), LOAD_CHARS)
        row["target_id"] = block.get("target_id")
    elif kind == "report":
        block = message.get("report") if isinstance(message.get("report"), dict) else {}
        row["status"] = block.get("status")
        row["summary"] = _clip(block.get("summary"), LOAD_CHARS)
        row["target_id"] = block.get("target_id")
        excerpt = _excerpt_file(root, block.get("output_path"))
        if excerpt is not None:
            row["work"] = [excerpt]
    return row


def _build_threads(
    rows: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    viewer: str,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        tid = str(row.get("thread_id") or row.get("id") or "")
        grouped.setdefault(tid, []).append(row)

    threads: list[dict[str, Any]] = []
    for tid, members in grouped.items():
        msgs = [by_id[str(m["id"])] for m in members if str(m["id"]) in by_id]
        msgs.sort(key=lambda m: (str(m.get("created_at") or ""), str(m.get("id") or "")))
        best_lane = min(
            (lane_for(m, viewer) for m in msgs),
            key=lambda ln: _LANE_ORDER[ln],
            default="other",
        )
        root_msg = by_id.get(tid) or (msgs[0] if msgs else {})
        latest_msg = msgs[-1] if msgs else {}
        participants: list[str] = []
        kinds: list[str] = []
        work_files: list[str] = []
        for m in msgs:
            for person in (m.get("from"), m.get("to")):
                if isinstance(person, str) and person and person not in participants:
                    participants.append(person)
            k = m.get("kind")
            if isinstance(k, str) and k and k not in kinds:
                kinds.append(k)
            for fn in _work_names(m):
                if fn not in work_files:
                    work_files.append(fn)
        subject = _clip(root_msg.get("subject") or latest_msg.get("subject") or tid, 80)
        latest_status = _message_state_tag(latest_msg) if latest_msg else ""
        msg_ids = [str(m.get("id")) for m in msgs]
        threads.append(
            {
                "thread_id": tid,
                "lane": best_lane,
                "lane_label": _LANE_LABEL[best_lane],
                "subject": subject,
                "latest_at": str(latest_msg.get("created_at") or ""),
                "count": len(msgs),
                "participants": participants,
                "kinds": kinds,
                "latest_status": latest_status,
                "message_ids": msg_ids,
                "work_files": work_files,
                "summary_line": (
                    f"[{_LANE_LABEL[best_lane]}] {subject} · {'/'.join(kinds)} ({len(msgs)}封, {latest_status})"
                ),
            }
        )
    threads.sort(key=lambda t: (_LANE_ORDER[t["lane"]], t["latest_at"], t["thread_id"]))
    return threads


def _digest(
    project: dict[str, Any],
    viewer: str,
    rows: list[dict[str, Any]],
    total: int,
    *,
    matched: int | None = None,
    threads: list[dict[str, Any]] | None = None,
    filtered: bool = False,
) -> str:
    counts = {agent: {"sent": 0, "received": 0} for agent in project["collaborators"]}
    for row in rows:
        sender = row["from"]
        recipient = row["to"]
        if sender in counts:
            counts[sender]["sent"] += 1
        if recipient in counts:
            counts[recipient]["received"] += 1
    parts = [
        f"项目 {project['name']}。协作者：{'、'.join(project['collaborators']) or '无'}。",
    ]
    if filtered and matched is not None:
        parts.append(f"共 {total} 封往来（命中 {matched} 封），下面是压缩后的 {len(rows)} 封。")
    else:
        parts.append(f"共 {total} 封往来，下面是压缩后的 {len(rows)} 封。")
    parts.append(f"以 {viewer} 来看，自己的收到和发出排在前面，其他人的往来在后面。")
    mine = counts.get(viewer)
    if mine:
        parts.append(f"{viewer} 发出 {mine['sent']} 封，收到 {mine['received']} 封。")
    if threads:
        multi = [t for t in threads if t["count"] > 1]
        if multi:
            parts.append(f"已按引用链折叠为 {len(threads)} 个线程：")
            for t in multi:
                parts.append(f"  * {t['summary_line']} -> {', '.join(t['message_ids'])}")
    for row in rows:
        work = f" 附件 {'、'.join(row['work_files'])}" if row["work_files"] else ""
        line = row["one_line"]
        extra = f"：{line}" if line else ""
        parts.append(
            f"- [{row['lane_label']}] {row['from']}→{row['to']} {row['kind']} {row['subject']}{extra}{work} ({row['id']})"
        )
    parts.append("需要某封的正文时，用 collab context --load <id>。不要把未点名的正文当成已经读过。")
    return "\n".join(parts)


def build_context(
    root: Path,
    project_id: str,
    agent: str,
    *,
    load_ids: list[str] | None = None,
    limit: int = DEFAULT_LIMIT,
    thread_id: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """给项目内某个智能体一份压缩往来。支持按线程/类型/时间/关键词过滤后截断。"""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit 必须在 1 到 {MAX_LIMIT} 之间")
    agents = schema.registry.read(root)
    if agent not in agents:
        raise ValueError(f"未知代理 {agent}")
    project = projects.require_collaborators(root, project_id, agent, allow_archived=True)
    wanted = load_ids or []
    if len(wanted) > MAX_LOAD:
        raise ValueError(f"一次最多加载 {MAX_LOAD} 封")
    for item in wanted:
        schema._check_id(item)

    norm_thread = None
    if thread_id not in (None, ""):
        norm_thread = schema._check_id(thread_id)
    norm_kind = None
    if kind not in (None, ""):
        if kind not in schema.KINDS:
            raise ValueError(f"kind 只能是 {'、'.join(schema.KINDS)}")
        norm_kind = kind
    since_dt = _parse_since(since)
    norm_search = None
    if search not in (None, ""):
        if not isinstance(search, str):
            raise ValueError("search 必须是字符串")
        cleaned = search.strip()
        if len(cleaned) > SEARCH_MAX:
            raise ValueError(f"search 最长 {SEARCH_MAX} 字")
        norm_search = cleaned.lower() if cleaned else None

    project_msgs = [
        item
        for item in schema.list_messages(root)
        if projects.project_of(item) == project["id"]
    ]
    by_id = {str(item.get("id")): item for item in project_msgs}
    thread_map = {mid: _thread_root(mid, by_id) for mid in by_id}
    target_thread = thread_map.get(norm_thread, norm_thread) if norm_thread else None

    default_tz = since_dt.tzinfo if since_dt is not None else datetime.now().astimezone().tzinfo
    matched: list[dict[str, Any]] = []
    for item in project_msgs:
        mid = str(item.get("id"))
        if target_thread is not None and thread_map.get(mid) != target_thread:
            continue
        if norm_kind is not None and item.get("kind") != norm_kind:
            continue
        if since_dt is not None:
            dt = _msg_dt(item, default_tz)
            if dt is None or dt < since_dt:
                continue
        if norm_search is not None and not _matches_search(root, item, norm_search):
            continue
        matched.append(item)

    matched.sort(
        key=lambda item: (
            _LANE_ORDER[lane_for(item, agent)],
            str(item.get("created_at") or ""),
            str(item.get("id") or ""),
        )
    )
    # 先过滤、再按格子配额截断，确保筛选结果不会被无关历史淹没。
    pools = {name: [] for name in _LANE_ORDER}
    for item in matched:
        pools[lane_for(item, agent)].append(item)
    chosen_ids: list[str] = []
    per_lane = max(1, limit // 3)
    for name in ("received", "sent", "other"):
        pool = pools[name][-per_lane:]
        chosen_ids.extend(str(item.get("id")) for item in pool)
    if len(chosen_ids) < limit:
        seen = set(chosen_ids)
        for item in reversed(matched):
            ident = str(item.get("id"))
            if ident in seen:
                continue
            chosen_ids.append(ident)
            seen.add(ident)
            if len(chosen_ids) >= limit:
                break

    rows = [
        _timeline_row(by_id[ident], agent, thread_id=thread_map.get(ident, ident))
        for ident in sorted(chosen_ids, key=lambda ident: (
            _LANE_ORDER[lane_for(by_id[ident], agent)],
            str(by_id[ident].get("created_at") or ""),
            ident,
        ))
        if ident in by_id
    ][:limit]
    threads = _build_threads(rows, by_id, agent)

    loaded = []
    missing = []
    for ident in wanted:
        item = by_id.get(ident)
        if item is None:
            missing.append(ident)
            continue
        loaded.append(_loaded_row(root, item, thread_id=thread_map.get(ident, ident)))

    has_filter = bool(target_thread or norm_kind or since_dt or norm_search)
    return {
        "ok": True,
        "project": project,
        "agent": agent,
        "total": len(project_msgs),
        "matched": len(matched),
        "truncated": len(matched) > len(rows),
        "filters": {
            "thread": target_thread,
            "kind": norm_kind,
            "since": since if since not in (None, "") else None,
            "search": norm_search,
        },
        "threads": threads,
        "timeline": rows,
        "loaded": loaded,
        "missing": missing,
        "digest": _digest(
            project,
            agent,
            rows,
            len(project_msgs),
            matched=len(matched),
            threads=threads,
            filtered=has_filter,
        ),
    }
