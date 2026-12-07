"""Workspace agent registry and serialized filesystem updates."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_active = ContextVar("registry_transaction", default=None)
# 本机 Cursor 的收件人是 cursor-cli。旧注册名 cursor 在读注册表时迁过来。
LEGACY_CURSOR_ID = "cursor"
CURSOR_CLI_ID = "cursor-cli"
DEFAULTS = {CURSOR_CLI_ID: "Cu", "codex": "Cx", "agy": "Ag", "gemini": "Ge"}
WAKE_MODES = ("poll", "dispatch")
DEFAULT_WAKE_MODE = "poll"
_BASE_KEYS = {"id", "short_name", "display_name", "cli_doc", "quota_provider", "enabled"}
_ALL_KEYS = _BASE_KEYS | {"wake_mode"}


def safe_path(root, name):
    path = root / name
    if not path.is_relative_to(root) or ".." in path.parts or path == root:
        raise ValueError("路径必须位于协作目录内")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        if current.is_symlink():
            raise ValueError("路径不能经过符号链接")
    return path


@contextmanager
def directory_fd(path, create=False):
    """Open directory safely with O_NOFOLLOW; if creating, walk from deepest existing ancestor."""
    path = path.absolute()
    if ".." in path.parts:
        raise ValueError("路径不能包含 ..")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        if not create:
            raise
        missing = []
        cur = path
        while not cur.exists() and cur != cur.parent:
            missing.append(cur.name)
            cur = cur.parent
        fd = os.open(str(cur), flags)
        try:
            for part in reversed(missing):
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def public_file(path, mode="r", **kwargs):
    private_override = (os.environ.get("COLLAB_PRIVATE_DIR") or "").strip()
    private = Path(private_override).expanduser() if private_override else (Path.home() / ".local/share/collab")
    if path.absolute().is_relative_to(private):
        raise OSError("私有目录禁止读取")
    with directory_fd(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, mode, **kwargs) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("需要独立的普通文件")
            yield stream


@contextmanager
def locked(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_json(path, value):
    tmp = f".collab-{uuid.uuid4().hex}.tmp"
    with directory_fd(path.parent) as parent:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink(tmp, dir_fd=parent)
            raise


def record(agent, short, name=None, doc=None, quota="none", wake_mode=DEFAULT_WAKE_MODE):
    if doc is None and agent == CURSOR_CLI_ID:
        doc = "Agent_Description/Cursor_CLI.md"
    return dict(id=agent, short_name=short, display_name=name or agent,
                cli_doc=doc or f"Agent_Description/{agent}.md", quota_provider=quota,
                enabled=True, wake_mode=wake_mode)


def validate(root, row):
    from collab import quota

    if (not isinstance(row, dict) or set(row) not in (_BASE_KEYS, _ALL_KEYS)
            or not all(isinstance(row[k], str) for k in row if k != "enabled")
            or not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", row["id"])
            or not 1 <= len(row["short_name"].strip()) <= 2
            or len(row["short_name"]) > 2 or not row["short_name"].isprintable()
            or not row["display_name"].strip() or not row["display_name"].isprintable()
            or not quota.is_known_provider(root, row["quota_provider"])
            or row.get("wake_mode", DEFAULT_WAKE_MODE) not in WAKE_MODES
            or type(row["enabled"]) is not bool):
        raise ValueError("Agent 注册字段无效")
    doc = safe_path(root, row["cli_doc"])
    if doc.suffix.lower() != ".md" or (doc.exists() and not doc.is_file()):
        raise ValueError("说明文档必须是 Markdown 文件")
    safe_path(root, f"inbox/{row['id']}")


def prepare(root, row):
    validate(root, row)
    with directory_fd(safe_path(root, f"inbox/{row['id']}"), create=True):
        pass
    doc = safe_path(root, row["cli_doc"])
    with directory_fd(doc.parent, create=True) as parent:
        try:
            info = os.stat(doc.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("说明文档必须是普通文件")
            return
        tmp = f".template-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            tmpl_path = root / "Agent_Description" / "TEMPLATE.md"
            if tmpl_path.is_file():
                body = tmpl_path.read_text(encoding="utf-8")
                body = body.replace("<AGENT_ID>", row["id"]).replace("<DISPLAY_NAME>", row["display_name"])
            else:
                body = f"# {row['display_name']}\n\n## 使用说明\n"
            with os.fdopen(fd, "w") as stream:
                stream.write(body)
            os.link(tmp, doc.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            os.unlink(tmp, dir_fd=parent)


def _rewrite_legacy_cursor(value):
    return CURSOR_CLI_ID if value == LEGACY_CURSOR_ID else value


def _migrate_cursor_messages(root):
    """旧留言里的收发人和 cli=cursor 改成 cursor-cli。文件名保持不变。"""
    inbox = root / "inbox"
    if not inbox.is_dir() or inbox.is_symlink():
        return
    for agent_dir in inbox.iterdir():
        if not agent_dir.is_dir() or agent_dir.is_symlink():
            continue
        for path in agent_dir.iterdir():
            if path.suffix != ".json" or path.is_symlink() or not path.is_file():
                continue
            try:
                with public_file(path) as stream:
                    data = json.load(stream)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            changed = False
            for key in ("from", "to"):
                if data.get(key) == LEGACY_CURSOR_ID:
                    data[key] = CURSOR_CLI_ID
                    changed = True
            call = data.get("call")
            if isinstance(call, dict) and call.get("cli") == LEGACY_CURSOR_ID:
                call["cli"] = CURSOR_CLI_ID
                changed = True
            if changed:
                write_json(path, data)


def _migrate_cursor_projects(root):
    path = root / "projects.json"
    if not path.is_file() or path.is_symlink():
        return
    try:
        with public_file(path) as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError, ValueError):
        return
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, list):
        return
    changed = False
    for project in projects:
        if not isinstance(project, dict) or not isinstance(project.get("collaborators"), list):
            continue
        collabs = [_rewrite_legacy_cursor(item) for item in project["collaborators"]]
        if collabs != project["collaborators"]:
            project["collaborators"] = collabs
            changed = True
    if changed:
        write_json(path, data)


def migrate_legacy_cursor(root, rows):
    """把注册表里的 cursor 更新为 cursor-cli。已经是 cursor-cli 时什么都不做。"""
    if not isinstance(rows, list):
        return rows, False
    if not any(isinstance(row, dict) and row.get("id") == LEGACY_CURSOR_ID for row in rows):
        return rows, False
    if any(isinstance(row, dict) and row.get("id") == CURSOR_CLI_ID for row in rows):
        raise ValueError("同时存在 cursor 和 cursor-cli，没有自动改名")
    updated = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") != LEGACY_CURSOR_ID:
            updated.append(row)
            continue
        row = dict(row)
        row["id"] = CURSOR_CLI_ID
        row["display_name"] = CURSOR_CLI_ID
        if row.get("cli_doc") in (None, "", "Agent_Description/cursor.md"):
            row["cli_doc"] = "Agent_Description/Cursor_CLI.md"
        updated.append(row)
    src = root / "inbox" / LEGACY_CURSOR_ID
    dst = root / "inbox" / CURSOR_CLI_ID
    if src.exists() or src.is_symlink():
        if src.is_symlink() or not src.is_dir():
            raise ValueError("inbox/cursor 必须是普通目录才能改名为 cursor-cli")
        if dst.exists() or dst.is_symlink():
            raise ValueError("inbox/cursor-cli 已存在，无法迁入 inbox/cursor")
        src.rename(dst)
    _migrate_cursor_messages(root)
    _migrate_cursor_projects(root)
    return updated, True


@contextmanager
def transaction(root):
    active = _active.get()
    if active and active[0] == root:
        yield active[1]
        return
    with locked(root):
        path = safe_path(root, "agents.json")
        try:
            with public_file(path) as stream:
                rows = json.load(stream)
        except FileNotFoundError:
            rows = [record(k, v, quota=k if k in ("agy", "codex") else "none")
                    for k, v in DEFAULTS.items()]
            for row in rows:
                prepare(root, row)
            write_json(path, rows)
        if not isinstance(rows, list):
            raise ValueError("Agent 注册表格式无效")
        rows, renamed = migrate_legacy_cursor(root, rows)
        if renamed:
            write_json(path, rows)
        agents = {}
        for row in rows:
            validate(root, row)
            if row["id"] in agents:
                raise ValueError("Agent ID 重复")
            row.setdefault("wake_mode", DEFAULT_WAKE_MODE)
            agents[row["id"]] = row
        token = _active.set((root, agents))
        try:
            yield agents
        finally:
            _active.reset(token)


def holds_lock(root):
    """当前调用是否已经持有该协作目录的注册表锁。嵌套写项目文件时不能再加一次锁。"""
    active = _active.get()
    return bool(active and active[0] == root)


def read(root):
    with transaction(root) as agents:
        return agents


def register(root, row):
    with transaction(root) as agents:
        validate(root, row)
        if row["id"] in agents:
            raise ValueError("Agent 已注册")
        prepare(root, row)
        write_json(root / "agents.json", [*agents.values(), row])
        agents[row["id"]] = row


def set_enabled(root, agent, enabled):
    with transaction(root) as agents:
        if agent not in agents:
            raise ValueError("未知 Agent")
        agents[agent]["enabled"] = enabled
        write_json(root / "agents.json", list(agents.values()))


def set_quota_provider(root, agent, provider_id):
    from collab import quota

    with transaction(root) as agents:
        if agent not in agents:
            raise ValueError("未知 Agent")
        quota.ensure_known_provider(root, provider_id)
        updated = dict(agents[agent], quota_provider=provider_id)
        write_json(safe_path(root, "agents.json"), [
            updated if key == agent else row for key, row in agents.items()
        ])
        agents[agent] = updated
        return dict(updated)


def set_wake_mode(root, agent, wake_mode):
    if wake_mode not in WAKE_MODES:
        raise ValueError(f"wake_mode 只能是 {' 或 '.join(WAKE_MODES)}")
    with transaction(root) as agents:
        if agent not in agents:
            raise ValueError("未知 Agent")
        agents[agent]["wake_mode"] = wake_mode
        write_json(root / "agents.json", list(agents.values()))
        return dict(agents[agent])
