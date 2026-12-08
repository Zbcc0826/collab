"""项目记忆及可从公开收件箱重建的检索索引。"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from collab import mail, projects, registry, schema

DATABASE_FILENAME = "memory.sqlite3"
BRIEF_MAX_CHARS = 24_000
_PREVIEW_CHARS = 240
_MEMORY_ID = re.compile(r"mem_[0-9a-f]{32}")
_MESSAGE_ID = re.compile(r"\d{8}T\d{6}-.+-(?:call|review|reply|report)-[0-9a-f]{8}")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS records (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        status TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        source TEXT,
        source_message_id TEXT,
        supersedes TEXT REFERENCES records(id),
        verdict TEXT,
        resolved_by TEXT,
        resolved_at TEXT,
        superseded_by TEXT REFERENCES records(id)
    )""",
    "CREATE INDEX IF NOT EXISTS records_by_project ON records(project, status, created_at)",
    """CREATE TABLE IF NOT EXISTS message_index (
        project TEXT NOT NULL,
        id TEXT NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project, id)
    )""",
    """CREATE VIEW IF NOT EXISTS visible_records AS
        SELECT r.* FROM records r
        WHERE r.source_message_id IS NULL OR EXISTS (
            SELECT 1 FROM message_index m
            WHERE m.project = r.project AND m.id = r.source_message_id
        )""",
)


def _managed_input(root: Path, project: str, message: dict) -> str:
    call = message.get("call")
    if message["kind"] != "call" or not isinstance(call, dict):
        return ""
    try:
        path = registry.safe_path(root, f"projects/{project}/artifacts/{message['id']}/input.md")
        if call.get("input_path") != str(path.absolute()):
            return ""
        with registry.public_file(path, "rb") as stream:
            content = stream.read(schema.INLINE_PROMPT_MAX * 4 + 1)
    except (OSError, ValueError):
        return ""
    if b"\x00" in content:
        return ""
    return content.decode("utf-8", errors="replace")


def _indexed_message(root: Path, project: str, message: dict) -> tuple[str, ...]:
    kind = message["kind"]
    block = message.get(kind)
    if not isinstance(block, dict):
        block = {}
    body = message.get("body")
    fields = [message.get("subject"), body]
    if kind in ("review", "reply"):
        fields.append(block.get("comment"))
    elif kind == "report":
        fields.append(block.get("summary"))
    else:
        managed_input = _managed_input(root, project, message)
        if managed_input and (not isinstance(body, str) or managed_input.strip() != body.strip()):
            fields.append(managed_input)
    return (
        project, message["id"], kind,
        "\n\n".join(value for value in fields if isinstance(value, str) and value),
        str(message.get("status") or block.get("status") or "published"),
        str(message.get("created_at") or ""),
    )


def _sync_messages(db: sqlite3.Connection, root: Path, project: str) -> set[str]:
    registry.safe_path(root, "inbox")
    files = {}
    duplicates = set()
    for path in schema.iter_message_files(root):
        if path.stem in files:
            duplicates.add(path.stem)
        files[path.stem] = path

    public = {}
    for message_id in files.keys() - duplicates:
        try:
            schema._check_id(message_id)
            path = registry.safe_path(root, files[message_id].relative_to(root))
            message = schema.load_message(path)
        except (OSError, ValueError):
            continue
        if (message.get("id") == message_id and message.get("kind") in schema.KINDS
                and projects.project_of(message) == project
                and schema.effective_visibility(message) == "project"):
            public[message_id] = _indexed_message(root, project, message)

    indexed = db.execute("SELECT id FROM message_index WHERE project = ?", (project,))
    removed = {row["id"] for row in indexed} - public.keys()
    db.executemany("DELETE FROM message_index WHERE project = ? AND id = ?",
                   ((project, message_id) for message_id in removed))
    db.executemany("""
        INSERT INTO message_index (project, id, kind, text, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (project, id) DO UPDATE SET
            kind = excluded.kind, text = excluded.text,
            status = excluded.status, created_at = excluded.created_at
        WHERE (kind, text, status, created_at) <>
              (excluded.kind, excluded.text, excluded.status, excluded.created_at)
    """, public.values())
    return set(files)


def _database_path(root: Path) -> Path:
    path = registry.safe_path(root, DATABASE_FILENAME)
    try:
        info = path.lstat()
    except FileNotFoundError:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("项目记忆数据库必须是独立的普通文件")
    return path


@contextmanager
def _session(root: Path, project: str, agent: str):
    # 同一锁序也适用于已持有工作区锁的派单调用。索引扫描与权限检查共享该锁。
    try:
        with registry.transaction(root) as agents:
            info = projects.get_project(root, project)
            if (not isinstance(agent, str) or agent not in info["collaborators"]
                    or not agents.get(agent, {}).get("enabled")):
                raise PermissionError("仅已启用的项目成员可访问项目记忆")
            with closing(sqlite3.connect(_database_path(root))) as db, db:
                db.row_factory = sqlite3.Row
                db.create_function("casefold", 1, str.casefold, deterministic=True)
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("PRAGMA secure_delete = ON")
                db.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA:
                    db.execute(statement)
                message_ids = _sync_messages(db, root, project)
                db.execute("SAVEPOINT memory_operation")
                try:
                    yield db, message_ids
                except (ValueError, PermissionError):
                    # 拒绝操作时仍提交已刷新索引，移除已撤回或删除的留言。
                    db.execute("ROLLBACK TO memory_operation")
                    db.commit()
                    raise
    except PermissionError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise ValueError(f"无法访问项目记忆：{exc}") from exc


def _get_record(db: sqlite3.Connection, project: str, ref: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM visible_records WHERE project = ? AND id = ?",
                      (project, ref)).fetchone()


def _get_message(db: sqlite3.Connection, project: str, ref: str) -> dict | None:
    row = db.execute("SELECT * FROM message_index WHERE project = ? AND id = ?",
                     (project, ref)).fetchone()
    if row is None:
        return None
    return {**dict(row), "message_id": row["id"]}


def _record_dict(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    result = dict(row)
    del result["source_message_id"]
    for field in ("supersedes", "superseded_by"):
        ref = result[field]
        if ref is not None and _get_record(db, row["project"], ref) is None:
            result[field] = None
    return result


def _preview(text: str, needle: str | None) -> str:
    if len(text) <= _PREVIEW_CHARS:
        return text
    offset = 0
    if needle:
        folded = text.casefold()
        offset = folded.find(needle)
        if offset > 0 and len(folded) != len(text):
            # Case folding can expand a character, as in ß → ss.
            remaining = offset
            for offset, char in enumerate(text):
                remaining -= len(char.casefold())
                if remaining < 0:
                    break
    start = max(0, offset - _PREVIEW_CHARS // 3)
    end = start + _PREVIEW_CHARS
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def query(root: Path, project: str, agent: str, *, search=None, ref=None, limit=12) -> dict:
    """查看项目决定和候选概览、展开记录，或搜索公开内容。"""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= mail.MAX_LIMIT:
        raise ValueError(f"limit 必须在 1 到 {mail.MAX_LIMIT} 之间")
    needle = schema._require_text(search, "search", mail.SEARCH_MAX).casefold() if search is not None else None
    if ref is not None:
        ref = schema._check_id(ref)
        if needle is not None:
            raise ValueError("search 和 ref 只能指定一个")
    with _session(root, project, agent) as (db, _):
        if ref is not None:
            row = _get_record(db, project, ref)
            if row is not None:
                return _record_dict(db, row)
            message = _get_message(db, project, ref)
            if message is not None:
                return message
            raise ValueError(f"项目中没有可见的记录 {ref}")

        if needle is None:
            matches = db.execute("""
                SELECT id, 0 AS is_message, count(*) OVER () AS total
                FROM visible_records WHERE project = ? AND status IN ('active', 'pending')
                ORDER BY status, created_at DESC, id DESC LIMIT ?
            """, (project, limit)).fetchall()
        else:
            matches = db.execute("""
                WITH hits AS (
                    SELECT id, 0 AS is_message, created_at FROM visible_records
                    WHERE project = ? AND (instr(casefold(text), ?) OR instr(casefold(id), ?))
                    UNION ALL
                    SELECT id, 1 AS is_message, created_at FROM message_index
                    WHERE project = ? AND (instr(casefold(text), ?) OR instr(casefold(id), ?))
                )
                SELECT id, is_message, count(*) OVER () AS total FROM hits
                ORDER BY created_at DESC, id DESC LIMIT ?
            """, (project, needle, needle, project, needle, needle, limit)).fetchall()
        items = []
        for match in matches:
            ident = match["id"]
            if match["is_message"]:
                item = _get_message(db, project, ident)
            else:
                item = _record_dict(db, _get_record(db, project, ident))
            item["text"] = _preview(item["text"], needle)
            items.append(item)
        return {"project": project, "items": items, "total": matches[0]["total"] if matches else 0}


def _source_message(db, project, kind, source, message_ids) -> str | None:
    if source is None:
        if kind == "candidate":
            raise ValueError("候选必须指定项目原文或公开留言作为来源")
        return None
    row = _get_record(db, project, source)
    if row is not None and row["kind"] == "source":
        return row["source_message_id"]
    if source in message_ids:
        if _get_message(db, project, source) is None:
            raise ValueError(f"项目中没有可引用的公开来源 {source}")
        return source
    if kind == "candidate" or _MEMORY_ID.fullmatch(source) or _MESSAGE_ID.fullmatch(source):
        raise ValueError(f"项目中没有可引用的公开来源 {source}")
    # 文件、提交和会话位置等外部来源只作为文本标识保存。
    return None


def _require_active(db: sqlite3.Connection, project: str, ref: str) -> sqlite3.Row:
    row = _get_record(db, project, ref)
    if row is None or row["status"] != "active":
        raise ValueError(f"项目中没有可用的有效决定 {ref}")
    return row


def record(root: Path, project: str, agent: str, *, kind, text, source=None, supersedes=None) -> dict:
    """发布一条项目原文或提出候选决定。"""
    if kind not in ("source", "candidate"):
        raise ValueError("kind 只能是 source 或 candidate")
    schema._require_text(text, "text", schema.BODY_MAX)
    if len(text) > schema.BODY_MAX:
        raise ValueError(f"text 最长 {schema.BODY_MAX} 字")
    if source is not None:
        source = schema._require_text(source, "source", schema.COMMENT_MAX)
    if supersedes is not None:
        if kind != "candidate":
            raise ValueError("只有候选可以指定 supersedes")
        supersedes = schema._check_id(supersedes)

    with _session(root, project, agent) as (db, message_ids):
        source_message = _source_message(db, project, kind, source, message_ids)
        if supersedes is not None:
            _require_active(db, project, supersedes)
        ref = f"mem_{uuid4().hex}"
        db.execute("""
            INSERT INTO records (id, project, kind, text, status, created_by, created_at,
                                 source, source_message_id, supersedes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ref, project, kind, text, "recorded" if kind == "source" else "pending",
              agent, datetime.now().astimezone().isoformat(timespec="microseconds"),
              source, source_message, supersedes))
        return _record_dict(db, _get_record(db, project, ref))


def resolve(root: Path, project: str, agent: str, *, ref, verdict) -> dict:
    """由候选创建者确认或驳回。确认时同时更新被替代的决定。"""
    ref = schema._check_id(ref)
    if verdict not in ("confirm", "reject"):
        raise ValueError("verdict 只能是 confirm 或 reject")
    with _session(root, project, agent) as (db, _):
        row = _get_record(db, project, ref)
        if row is None or row["kind"] == "source":
            raise ValueError(f"项目中没有可见的候选 {ref}")
        if row["created_by"] != agent:
            raise PermissionError("仅候选创建者可以确认或驳回")
        if row["verdict"] == verdict:
            return _record_dict(db, row)
        if row["verdict"] is not None:
            raise ValueError(f"候选 {ref} 已经执行 {row['verdict']}")

        if verdict == "confirm" and row["supersedes"] is not None:
            previous = row["supersedes"]
            try:
                _require_active(db, project, previous)
            except ValueError as exc:
                raise ValueError(f"替代冲突：决定 {previous} 已失效或不可见") from exc
            db.execute("UPDATE records SET status = 'superseded', superseded_by = ? WHERE id = ?",
                       (ref, previous))
        kind, status = ("decision", "active") if verdict == "confirm" else ("candidate", "rejected")
        db.execute("""
            UPDATE records SET kind = ?, status = ?, verdict = ?, resolved_by = ?, resolved_at = ?
            WHERE id = ?
        """, (kind, status, verdict, agent, datetime.now().astimezone().isoformat(timespec="microseconds"), ref))
        return _record_dict(db, _get_record(db, project, ref))


def brief(root: Path, project: str, agent: str, refs) -> str:
    """按指定顺序生成含决定 ID 和全文的一次性派单快照。"""
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes, bytearray)):
        raise ValueError("refs 必须是决定 ID 的序列")
    refs = dict.fromkeys(schema._check_id(ref) for ref in refs)
    with _session(root, project, agent) as (db, _):
        parts = []
        size = 0
        for ref in refs:
            row = _require_active(db, project, ref)
            part = f"[{ref}]\n{row['text']}"
            size += len(part) + (2 if parts else 0)
            if size > BRIEF_MAX_CHARS:
                raise ValueError(f"决定快照最长 {BRIEF_MAX_CHARS} 字，请减少决定数量或篇幅")
            parts.append(part)
        return "\n\n".join(parts)
