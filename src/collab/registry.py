"""Workspace agent registry and serialized filesystem updates."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

_active = ContextVar("registry_transaction", default=None)
# 本机 Cursor 的收件人是 cursor-cli。旧注册名 cursor 在读注册表时迁过来。
LEGACY_CURSOR_ID = "cursor"
CURSOR_CLI_ID = "cursor-cli"
DEFAULTS = {CURSOR_CLI_ID: "Cu", "codex": "Cx", "agy": "Ag", "gemini": "Ge"}
WAKE_MODES = ("poll", "dispatch")
DEFAULT_WAKE_MODE = "poll"
_AGENT_ID_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")
_BASE_KEYS = {"id", "short_name", "display_name", "cli_doc", "quota_provider", "enabled"}
_ALL_KEYS = _BASE_KEYS | {"wake_mode", "skill_copy"}
_TEMPLATE_FIELD_RE = re.compile(r"<(AGENT_ID|DISPLAY_NAME|WAKE_MODE|QUOTA_PROVIDER)>")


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


def record(agent, short, name=None, doc=None, quota="none", wake_mode=DEFAULT_WAKE_MODE, *, skill_copy=None):
    if doc is None and agent == CURSOR_CLI_ID:
        doc = "Agent_Description/Cursor_CLI.md"
    row = dict(id=agent, short_name=short, display_name=agent if name is None else name,
               cli_doc=f"Agent_Description/{agent}.md" if doc is None else doc, quota_provider=quota,
               enabled=True, wake_mode=wake_mode)
    if skill_copy is not None:
        row["skill_copy"] = skill_copy
    return row


def _visible_text(value):
    return (isinstance(value, str) and value.isprintable()
            and any(not char.isspace() and not unicodedata.category(char).startswith("M") for char in value))


def _validate_skill_copy(value):
    if not isinstance(value, str) or any(char in value for char in "\x00\r\n") or not Path(value).is_absolute():
        raise ValueError("skill_copy 必须是绝对文件路径且不能包含换行或空字节")


def validate(root, row, *, existing=False):
    from collab import quota

    if not isinstance(row, dict):
        raise ValueError("Agent 注册记录必须是对象")
    unknown = set(row) - _ALL_KEYS
    missing = _BASE_KEYS - set(row)
    if unknown or missing:
        problems = []
        if unknown:
            problems.append(f"未知字段：{'、'.join(sorted(map(str, unknown)))}")
        if missing:
            problems.append(f"缺失字段：{'、'.join(sorted(missing))}")
        raise ValueError(f"Agent 注册记录{'；'.join(problems)}")
    if not isinstance(row["id"], str) or not _AGENT_ID_RE.fullmatch(row["id"]):
        raise ValueError("id 必须以小写英文字母开头，共 2–32 个字符，仅允许小写英文字母、数字、下划线和连字符")
    if not _visible_text(row["short_name"]) or len(row["short_name"]) > 2:
        raise ValueError("short_name 必须为 1–2 个可见字符")
    if not _visible_text(row["display_name"]):
        raise ValueError("display_name 不能为空或不可见")
    if not isinstance(row["quota_provider"], str) or not quota.is_known_provider(root, row["quota_provider"]):
        raise ValueError(f"quota_provider 未知：{row['quota_provider']!r}")
    if row.get("wake_mode", DEFAULT_WAKE_MODE) not in WAKE_MODES:
        raise ValueError("wake_mode 只能是 poll 或 dispatch")
    if type(row["enabled"]) is not bool:
        raise ValueError("enabled 必须为布尔值")
    if "skill_copy" in row:
        _validate_skill_copy(row["skill_copy"])
    if not isinstance(row["cli_doc"], str) or not row["cli_doc"].strip() or "\x00" in row["cli_doc"]:
        raise ValueError("cli_doc 必须是非空的 Markdown 文档路径")
    default_doc = f"Agent_Description/{row['id']}.md"
    try:
        if existing and row["cli_doc"] == default_doc:
            # 已注册的默认说明路径只是元数据。迁移时单独检查实际文件。
            safe_path(root, "Agent_Description")
        else:
            doc = safe_path(root, row["cli_doc"])
            if doc.suffix.lower() != ".md" or (doc.exists() and not doc.is_file()):
                raise ValueError("说明文档必须是 Markdown 文件")
    except ValueError as exc:
        raise ValueError(f"cli_doc：{exc}") from exc
    safe_path(root, f"inbox/{row['id']}")


def prepare(root, row) -> bool:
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
            return False
        tmpl_path = root / "Agent_Description" / "TEMPLATE.md"
        if tmpl_path.is_file():
            fields = {
                "AGENT_ID": row["id"],
                "DISPLAY_NAME": row["display_name"],
                "WAKE_MODE": row.get("wake_mode", DEFAULT_WAKE_MODE),
                "QUOTA_PROVIDER": row["quota_provider"],
            }
            template = tmpl_path.read_text(encoding="utf-8")
            body = _TEMPLATE_FIELD_RE.sub(lambda match: fields[match[1]], template)
        else:
            body = f"# {row['display_name']}\n\n## 使用说明\n"
        tmp = f".template-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(body)
            os.link(tmp, doc.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            os.unlink(tmp, dir_fd=parent)
    return True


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
            validate(root, row, existing=True)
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


def read_skill_copies(root):
    """读取已登记的副本路径，保留注册表原样。"""
    with public_file(safe_path(root, "agents.json"), encoding="utf-8") as stream:
        rows = json.load(stream)
    if not isinstance(rows, list):
        raise ValueError("agents.json 必须是数组")
    copies = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Agent 注册记录必须是对象")
        if "skill_copy" in row:
            aid = row.get("id")
            if not isinstance(aid, str) or not _AGENT_ID_RE.fullmatch(aid) or aid in copies:
                raise ValueError(f"副本登记的 Agent ID 无效或重复：{aid!r}")
            _validate_skill_copy(row["skill_copy"])
            copies[aid] = Path(row["skill_copy"])
    return copies


def check_workspace(root):
    """检查磁盘上的注册表与目录，保留现场以便定位问题。"""
    from collab import projects

    errors = []
    warnings = []
    agents_count = projects_count = 0
    unreadable = object()

    def describe(exc):
        if isinstance(exc, OSError) and exc.strerror:
            return exc.strerror
        return str(exc)

    def load(name):
        try:
            with public_file(safe_path(root, name), encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            errors.append(f"{name}：文件不存在")
        except (OSError, ValueError, RecursionError) as exc:
            errors.append(f"{name}：{describe(exc)}")
        return unreadable

    def check_agent_files(row):
        inbox = f"inbox/{row['id']}"
        if not safe_path(root, inbox).is_dir():
            errors.append(f"缺少收件箱目录：{inbox}")
        doc = safe_path(root, row["cli_doc"])
        if not doc.is_file():
            errors.append(f"缺少 cli_doc 文件：{doc.relative_to(root)}")

    try:
        with (nullcontext() if holds_lock(root) else locked(root)):
            agent_rows = load("agents.json")
            agent_ids = None
            if isinstance(agent_rows, list):
                agent_ids = set()
                agents_count = len(agent_rows)
                for index, row in enumerate(agent_rows, 1):
                    aid = row.get("id") if isinstance(row, dict) else None
                    try:
                        if isinstance(aid, str) and _AGENT_ID_RE.fullmatch(aid):
                            if aid in agent_ids:
                                raise ValueError(f"重复的 id：{aid}")
                            agent_ids.add(aid)
                        validate(root, row, existing=True)
                        check_agent_files(row)
                    except (ValueError, OSError) as exc:
                        errors.append(f"agents.json 第 {index} 项：{describe(exc)}")
            elif agent_rows is not unreadable:
                errors.append("agents.json 必须是数组")

            project_data = load(projects.FILENAME)
            if project_data is not unreadable:
                projects_count = projects._check_workspace_rows(project_data, agent_ids, errors)

            if agent_ids is not None:
                inbox = safe_path(root, "inbox")
                if stat.S_ISDIR(_path_mode(inbox)):
                    for path in sorted(inbox.iterdir()):
                        if path.name not in agent_ids and stat.S_ISDIR(_path_mode(path)):
                            warnings.append(f"孤儿收件箱目录：inbox/{path.name}")
    except (ValueError, OSError) as exc:
        errors.append(f"工作区检查失败：{describe(exc)}")

    return dict(ok=not errors, agents_count=agents_count, projects_count=projects_count,
                errors=errors, warnings=warnings)


def register(root, row) -> bool:
    with transaction(root) as agents:
        validate(root, row)
        if row["id"] in agents:
            raise ValueError("Agent 已注册")
        doc_created = prepare(root, row)
        write_json(root / "agents.json", [*agents.values(), row])
        agents[row["id"]] = row
        return doc_created


def set_enabled(root, agent, enabled):
    with transaction(root) as agents:
        if agent not in agents:
            raise ValueError("未知 Agent")
        agents[agent]["enabled"] = enabled
        write_json(root / "agents.json", list(agents.values()))


def set_skill_copy(root, agent, path):
    if path is not None:
        _validate_skill_copy(path)
    with transaction(root) as agents:
        if agent not in agents:
            raise ValueError(f"未知 Agent：{agent}")
        row = agents[agent]
        if row.get("skill_copy") == path:
            return
        if path is None:
            del row["skill_copy"]
        else:
            row["skill_copy"] = path
        write_json(root / "agents.json", list(agents.values()))


def _agent_assets(root, agent_id, *, include_doc):
    from collab import quota

    doc = f"Agent_Description/{agent_id}.md"
    names = [
        f"avatars/{agent_id}.png",
        f"avatars/{agent_id}.webp",
        f"{quota.SNAPSHOT_DIRNAME}/{agent_id}.json",
    ]
    if include_doc:
        names.insert(0, doc)
    for name in names:
        relative = Path(name)
        yield safe_path(root, relative.parent) / relative.name


def _path_mode(path):
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0


def inbox_filename(name: str) -> bool:
    """新式交付仍编码为 JSON，独立扩展名让只认识按单验收的旧客户端跳过整条线程。"""
    return name.endswith((".json", ".collab2")) and not name.endswith(".tmp.json")


def inbox_entries(folder: Path):
    return (path for path in folder.iterdir() if inbox_filename(path.name))


def _inbox_json_files(root):
    inbox = safe_path(root, "inbox")
    if not inbox.exists():
        return
    for folder in sorted(inbox.iterdir()):
        if stat.S_ISDIR(_path_mode(folder)):
            yield from sorted(inbox_entries(folder))


def _cooldown_update(root, agent_id, new_id=None):
    from collab import availability

    path = availability._state_path(root)
    try:
        with public_file(path, encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return {}
    cooldowns = state.get("cooldowns") if isinstance(state, dict) else None
    if not isinstance(cooldowns, dict):
        raise ValueError("Agent 冷却记录格式无效")
    if agent_id not in cooldowns:
        return {}
    entry = cooldowns.pop(agent_id)
    if new_id is not None:
        cooldowns[new_id] = entry
    return {path: state}


def _apply_agent_changes(root, updates, *, moves=(), removals=(), replace_targets=()):
    """发布已校验的变更，发生写入或移动错误时按相反顺序恢复。"""
    with tempfile.TemporaryDirectory(prefix=".collab-agent-", dir=root) as tmp, ExitStack() as rollback:
        scratch = Path(tmp)
        for index, (path, content) in enumerate(updates.items()):
            if path.exists():
                original = scratch / str(index)
                shutil.copy2(path, original)
                write_json(path, content)
                rollback.callback(os.replace, original, path)
            else:
                write_json(path, content)
                rollback.callback(path.unlink)
        for index, (source, target) in enumerate(moves):
            target_mode = _path_mode(target)
            if target_mode:
                if target not in replace_targets or not stat.S_ISREG(target_mode):
                    raise ValueError(f"迁移目标已存在：{target}")
                original = scratch / f"target-{index}"
                shutil.copy2(target, original)
                source.replace(target)
                rollback.callback(os.replace, original, target)
            else:
                source.rename(target)
            rollback.callback(target.rename, source)
        for index, path in enumerate(removals):
            stashed = scratch / f"removed-{index}"
            path.rename(stashed)
            rollback.callback(stashed.rename, path)
        rollback.pop_all()


def _rename_message(message, old_id, new_id):
    changed = False
    for key in ("from", "to", "acked_by", "followup_acked_by"):
        if message.get(key) == old_id:
            message[key] = new_id
            changed = True
    runs = message.get("runs")
    if isinstance(runs, list):
        for run in runs:
            if isinstance(run, dict) and run.get("acked_by") == old_id:
                run["acked_by"] = new_id
                changed = True
    return changed


def _stored_agent(agents_path, agent_id):
    with public_file(agents_path, encoding="utf-8") as stream:
        return next(row for row in json.load(stream) if row["id"] == agent_id)


def rename_agent(root, old_id, new_id, *, short_name=None, display_name=None):
    from collab import availability, projects, quota, runners, schema

    with transaction(root) as agents, ExitStack() as locks:
        if old_id not in agents:
            raise ValueError(f"未知 Agent：{old_id}")
        if not isinstance(new_id, str) or not _AGENT_ID_RE.fullmatch(new_id):
            raise ValueError(f"Agent ID 无效：{new_id}")
        if new_id == old_id:
            raise ValueError("新 Agent ID 必须与原 ID 不同")
        if new_id == LEGACY_CURSOR_ID:
            raise ValueError(f"Agent ID {new_id} 保留用于旧版 {CURSOR_CLI_ID} 身份迁移")
        if new_id in agents:
            raise ValueError(f"Agent 已注册：{new_id}")
        inbox = safe_path(root, "inbox")
        source_inbox, target_inbox = inbox / old_id, inbox / new_id
        if _path_mode(target_inbox):
            raise ValueError(f"inbox/{new_id} 已存在，无法迁入")
        inbox_mode = _path_mode(source_inbox)
        if inbox_mode and not stat.S_ISDIR(inbox_mode):
            raise ValueError(f"inbox/{old_id} 必须是普通目录")

        row = agents[old_id]
        updated = dict(row, id=new_id)
        if short_name is not None:
            updated["short_name"] = short_name
        if display_name is not None:
            updated["display_name"] = display_name
        default_doc = row["cli_doc"] == f"Agent_Description/{old_id}.md"
        if default_doc:
            updated["cli_doc"] = f"Agent_Description/{new_id}.md"
        validate(root, updated, existing=True)

        moves = [(source_inbox, target_inbox)] if inbox_mode else []
        quota_target = root / quota.SNAPSHOT_DIRNAME / f"{new_id}.json"
        for source, target in zip(
            _agent_assets(root, old_id, include_doc=default_doc),
            _agent_assets(root, new_id, include_doc=default_doc),
        ):
            if stat.S_ISREG(_path_mode(source)) and (target == quota_target or not _path_mode(target)):
                moves.append((source, target))

        migrated_messages = []
        message_updates = {}
        affected = set()
        for path in _inbox_json_files(root):
            message = schema.load_message(path)
            changed = _rename_message(message, old_id, new_id)
            if message.get("kind") == "call" and (changed or path.parent == source_inbox):
                message = locks.enter_context(runners._locked_message(path, root=root))
                token = message.get("run_token")
                if token:
                    in_progress = message.get("status") in ("starting", "running", "cancelling")
                    if in_progress or runners._owner_status(path, token, root=root) is runners._OwnerStatus.ACTIVE:
                        raise ValueError(f"留言 {path.stem} 正在执行，请在运行结束后改名")
                changed = _rename_message(message, old_id, new_id)
            if changed:
                message_updates[path] = message
                migrated_messages.append(message.get("id") or path.stem)
            if changed or path.parent == source_inbox:
                affected.add(projects.project_of(message))

        data = projects._load(root)
        original_projects = {}
        for project in data["projects"]:
            if not isinstance(project, dict) or old_id not in (project.get("collaborators") or []):
                continue
            pid = project["id"]
            original_projects[pid] = dict(project)
            project["collaborators"] = list(dict.fromkeys(
                new_id if member == old_id else member for member in project["collaborators"]
            ))
            affected.add(pid)
        affected_projects = [
            original_projects.get(project["id"], project) for project in data["projects"]
            if isinstance(project, dict) and project.get("id") in affected
        ]

        agents_path = safe_path(root, "agents.json")
        original_agent = _stored_agent(agents_path, old_id)
        migrations = safe_path(root, ".collab_migrations")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        manifest = migrations / f"{stamp}-rename-{old_id}-to-{new_id}.json"
        moved_files = {str(source.relative_to(root)): str(target.relative_to(root)) for source, target in moves}
        result = {
            "old_id": old_id,
            "new_id": new_id,
            "migrated_messages": migrated_messages,
            "updated_projects": list(original_projects),
            "moved_files": moved_files,
            "backup_manifest": str(manifest),
        }
        with availability._state_lock(root):
            cooldown = _cooldown_update(root, old_id, new_id)
            with directory_fd(migrations, create=True):
                pass
            updates = {
                manifest: dict(result, agent_before=original_agent, affected_projects=affected_projects),
                agents_path: [updated if aid == old_id else agent for aid, agent in agents.items()],
            }
            if original_projects:
                updates[safe_path(root, projects.FILENAME)] = data
            _apply_agent_changes(
                root, {**updates, **message_updates, **cooldown},
                moves=moves, replace_targets=(quota_target,),
            )
        agents.clear()
        agents.update((agent["id"], agent) for agent in updates[agents_path])
    for pid in sorted(affected):
        schema.mark_summary_dirty(root, pid)
    return result


def remove_agent(root, agent_id):
    from collab import availability, projects, schema

    with transaction(root) as agents:
        if agent_id not in agents:
            raise ValueError(f"未知 Agent：{agent_id}")
        folder = safe_path(root, f"inbox/{agent_id}")
        folder_mode = _path_mode(folder)
        if folder_mode and not stat.S_ISDIR(folder_mode):
            raise ValueError(f"inbox/{agent_id} 必须是普通目录")
        for path in _inbox_json_files(root):
            if path.parent != folder:
                message = schema.load_message(path)
                if agent_id not in (message.get("from"), message.get("to")):
                    continue
            raise ValueError(
                f"Agent {agent_id} 存在历史留言，禁止删除。请改用 collab agent disable {agent_id} "
                f"或 collab agent rename {agent_id} <new_id>"
            )

        data = projects._load(root)
        project_collaborators_before = {
            project["id"]: project["collaborators"] for project in data["projects"]
            if isinstance(project, dict) and isinstance(project.get("id"), str)
            and isinstance(project.get("collaborators"), list)
        }
        updated_projects = []
        for project in data["projects"]:
            if not isinstance(project, dict) or agent_id not in (project.get("collaborators") or []):
                continue
            pid = project["id"]
            remaining = [member for member in project["collaborators"] if member != agent_id]
            if not remaining:
                raise ValueError(f"删除 Agent {agent_id} 会使项目 {pid} 没有协作者，请先添加其他成员")
            project["collaborators"] = remaining
            updated_projects.append(pid)

        default_doc = agents[agent_id]["cli_doc"] == f"Agent_Description/{agent_id}.md"
        removed_files = [
            path for path in _agent_assets(root, agent_id, include_doc=default_doc)
            if stat.S_IFMT(_path_mode(path)) in (stat.S_IFREG, stat.S_IFLNK)
        ]
        if folder.is_dir() and not any(folder.iterdir()):
            removed_files.insert(0, folder)
        agents_path = safe_path(root, "agents.json")
        original_agent = _stored_agent(agents_path, agent_id)
        migrations = safe_path(root, ".collab_migrations")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        manifest = migrations / f"{stamp}-remove-{agent_id}.json"
        with availability._state_lock(root):
            cooldown = _cooldown_update(root, agent_id)
            result = {
                "id": agent_id,
                "updated_projects": updated_projects,
                "removed_files": [str(path.relative_to(root)) for path in removed_files],
                "removed_cooldown": bool(cooldown),
                "backup_manifest": str(manifest),
            }
            with directory_fd(migrations, create=True):
                pass
            updates = {
                manifest: dict(result, agent_before=original_agent,
                               project_collaborators_before=project_collaborators_before),
                agents_path: [row for aid, row in agents.items() if aid != agent_id],
            }
            if updated_projects:
                updates[safe_path(root, projects.FILENAME)] = data
            _apply_agent_changes(root, {**updates, **cooldown}, removals=removed_files)
        del agents[agent_id]
    for pid in updated_projects:
        schema.mark_summary_dirty(root, pid)
    return result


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
