"""协作项目。

一个项目是一组已注册智能体共享的往来。邮件仍落在各自 inbox，
用留言上的 project 字段归组。没有该字段的旧留言算默认项目。
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from collab import registry, scenes

# 项目注册表文件名。放在协作目录根下，不另起一套收件箱。
FILENAME = "projects.json"
# 安装后就存在的项目。旧留言没有 project 字段时都归到这里。
DEFAULT_ID = "default"
DEFAULT_NAME = "默认项目"
CALL_ROUTING_MODES = ("warn", "strict")
NAME_MAX = 40
_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")

SUMMARY_FILENAME = "summary.md"
_SUMMARY_VISIBILITY_MARKER = "<!-- collab summary visibility v1 -->"
_SUMMARY_FORMAT_MARKER = "<!-- collab summary format v5 -->"
SUMMARY_DIRTY_FILENAME = ".summary.dirty"
SUMMARY_LOCK_FILENAME = ".summary.lock"
SUMMARY_MAX_BYTES = 16_384


def now_iso() -> str:
    """本机时区的秒级时间戳。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def project_of(message: dict[str, Any]) -> str:
    """留言所属项目。缺字段的历史留言归默认项目。"""
    raw = message.get("project")
    if isinstance(raw, str) and _ID_RE.fullmatch(raw):
        return raw
    return DEFAULT_ID


def _blank() -> dict[str, Any]:
    return {"v": 1, "projects": []}


def _load(root) -> dict[str, Any]:
    path = registry.safe_path(root, FILENAME)
    if not path.exists():
        return _blank()
    with registry.public_file(path) as stream:
        import json

        data = json.load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ValueError("项目表格式无效")
    return data


def _save(root, data: dict[str, Any]) -> None:
    registry.write_json(registry.safe_path(root, FILENAME), data)


def call_routing_mode(root) -> str:
    """迁移期允许旧派单回退；strict 要求每张新工单表明项目。"""
    mode = _load(root).get("call_routing", "warn")
    if mode not in CALL_ROUTING_MODES:
        raise ValueError("项目表 call_routing 必须为 warn 或 strict")
    return mode


def set_call_routing_mode(root, mode: str) -> None:
    if mode not in CALL_ROUTING_MODES:
        raise ValueError("派单路由必须为 warn 或 strict")
    with registry.transaction(root):
        data = _load(root)
        data["call_routing"] = mode
        _save(root, data)


def _enabled_ids(agents: dict[str, Any]) -> list[str]:
    return [agent for agent, row in agents.items() if row.get("enabled")]


def _normalize_members(agents: dict[str, Any], collaborators: list[str] | None) -> list[str]:
    """空列表非法。省略表示当前全部已启用的智能体。"""
    if collaborators is None:
        chosen = _enabled_ids(agents)
    else:
        if not isinstance(collaborators, list):
            raise ValueError("协作者必须是数组")
        chosen = []
        for item in collaborators:
            if not isinstance(item, str) or item not in agents:
                raise ValueError(f"未知协作者 {item}")
            if not agents[item].get("enabled"):
                raise ValueError(f"协作者 {item} 已停用")
            if item not in chosen:
                chosen.append(item)
    if not chosen:
        raise ValueError("至少选择一个协作者")
    return chosen


def _slug(name: str) -> str:
    chars: list[str] = []
    for ch in name.lower():
        if ch.isascii() and ch.isalnum():
            chars.append(ch)
        elif chars and chars[-1] != "-":
            chars.append("-")
    slug = "".join(chars).strip("-")[:32]
    if not slug or not slug[0].isalpha():
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:6]
        slug = f"p-{digest}"
    if not _ID_RE.fullmatch(slug):
        slug = "project"
    return slug


def _unique_id(existing: set[str], name: str) -> str:
    base = _slug(name)
    if base not in existing and base != DEFAULT_ID:
        return base
    for n in range(2, 100):
        candidate = f"{base[:28]}-{n}"
        if candidate not in existing:
            return candidate
    raise ValueError("项目太多，无法分配 id")


def _normalize_cwd(cwd: Any) -> str | None:
    if cwd in (None, ""):
        return None
    if not isinstance(cwd, str):
        raise ValueError("项目 cwd 必须是字符串")
    from collab import schema

    resolved = schema.require_under_home(Path(cwd))
    if not resolved.is_dir():
        raise ValueError(f"项目 cwd 不是已存在的目录：{resolved}")
    return str(resolved)


def _project_dict(row: dict[str, Any]) -> dict[str, Any]:
    raw_cwd = row.get("cwd")
    return {
        "id": row["id"],
        "name": str(row.get("name") or row["id"])[:NAME_MAX],
        "collaborators": [x for x in row.get("collaborators") or [] if isinstance(x, str)],
        "created_at": row.get("created_at") or "",
        "cwd": raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else None,
        "archived": bool(row.get("archived", False)),
        **({"scene": scenes.checked(row["scene"])} if "scene" in row else {}),
    }


def _normalize_title(name: Any) -> str:
    if not isinstance(name, str):
        raise ValueError("项目名称必须是字符串")
    title = " ".join(name.split())
    if not title or len(title) > NAME_MAX or not title.isprintable():
        raise ValueError(f"项目名称需要 1 到 {NAME_MAX} 个可见字符")
    return title


_UNSET = object()


def ensure_default(root) -> dict[str, Any]:
    """保证默认项目存在。已有项目表时不改它的协作者名单。"""
    with registry.transaction(root) as agents:
        data = _load(root)
        rows = [row for row in data["projects"] if isinstance(row, dict)]
        found = next((row for row in rows if row.get("id") == DEFAULT_ID), None)
        if found:
            return _project_dict(found)
        created = {
            "id": DEFAULT_ID,
            "name": DEFAULT_NAME,
            "collaborators": _enabled_ids(agents) or list(agents),
            "created_at": now_iso(),
        }
        data["projects"] = [created, *rows]
        _save(root, data)
        return _project_dict(created)


def list_projects(root, *, include_archived: bool = False) -> list[dict[str, Any]]:
    """列出项目。默认过滤已归档项目；第一次调用会补上默认项目。"""
    ensure_default(root)
    data = _load(root)
    rows = []
    for row in data["projects"]:
        if isinstance(row, dict) and _ID_RE.fullmatch(str(row.get("id") or "")):
            proj = _project_dict(row)
            if include_archived or not proj["archived"]:
                rows.append(proj)
    return rows


def get_project(root, project_id: str) -> dict[str, Any]:
    """按 id 取项目（包含已归档项目以兼容历史读取）。默认项目不存在时会先建出来。"""
    if project_id == DEFAULT_ID:
        ensure_default(root)
    if not isinstance(project_id, str) or not _ID_RE.fullmatch(project_id):
        raise ValueError("项目 id 无效")
    for row in list_projects(root, include_archived=True):
        if row["id"] == project_id:
            return row
    raise ValueError(f"找不到项目 {project_id}")


def create_project(
    root,
    name: str,
    collaborators: list[str] | None = None,
    *,
    cwd: str | None = None,
    scene: Any = _UNSET,
) -> dict[str, Any]:
    """新建项目。collaborators 省略时拉入当前全部已启用智能体。"""
    title = _normalize_title(name)
    cwd_norm = _normalize_cwd(cwd)
    with registry.transaction(root) as agents:
        ensure_default(root)
        members = _normalize_members(agents, collaborators)
        data = _load(root)
        existing = {row.get("id") for row in data["projects"] if isinstance(row, dict)}
        created: dict[str, Any] = {
            "id": _unique_id(existing, title),
            "name": title,
            "collaborators": members,
            "created_at": now_iso(),
        }
        if cwd_norm is not None:
            created["cwd"] = cwd_norm
        if scene is not _UNSET:
            created["scene"] = scenes.change(scene)
        data["projects"].append(created)
        _save(root, data)
        return _project_dict(created)


def update_project(
    root,
    project_id: str,
    *,
    name: Any = _UNSET,
    collaborators: Any = _UNSET,
    cwd: Any = _UNSET,
    archived: Any = _UNSET,
    scene: Any = _UNSET,
) -> dict[str, Any]:
    """在单次事务内更新项目名称、协作者名单、默认 cwd 或归档状态。"""
    if not isinstance(project_id, str) or not _ID_RE.fullmatch(project_id):
        raise ValueError("项目 id 无效")
    title = _normalize_title(name) if name is not _UNSET else _UNSET
    cwd_norm = _normalize_cwd(cwd) if cwd is not _UNSET else _UNSET
    if archived is not _UNSET:
        if type(archived) is not bool:
            raise ValueError("archived 必须是布尔值")
        if archived and project_id == DEFAULT_ID:
            raise ValueError("默认项目不能归档")
    with registry.transaction(root) as agents:
        ensure_default(root)
        members = _normalize_members(agents, collaborators) if collaborators is not _UNSET else _UNSET
        data = _load(root)
        target = None
        for row in data["projects"]:
            if isinstance(row, dict) and row.get("id") == project_id:
                target = row
                break
        if target is None:
            raise ValueError(f"找不到项目 {project_id}")
        if scene is not _UNSET:
            target["scene"] = scenes.change(scene, target.get("scene"))
        if title is not _UNSET:
            target["name"] = title
        if members is not _UNSET:
            target["collaborators"] = members
        if cwd_norm is not _UNSET:
            if cwd_norm is None:
                target.pop("cwd", None)
            else:
                target["cwd"] = cwd_norm
        if archived is not _UNSET:
            if archived:
                target["archived"] = True
            else:
                target.pop("archived", None)
        _save(root, data)
        result = _project_dict(target)
    _mark_summary_dirty_if_exists(root, project_id)
    return result


def add_collaborators(root, project_id: str, collaborators: list[str]) -> dict[str, Any]:
    """把后来注册的智能体补进已有项目。不会自动发生。"""
    if not isinstance(collaborators, list) or not collaborators:
        raise ValueError("至少选择一个协作者")
    with registry.transaction(root) as agents:
        ensure_default(root)
        extra = _normalize_members(agents, collaborators)
        data = _load(root)
        target = None
        for row in data["projects"]:
            if isinstance(row, dict) and row.get("id") == project_id:
                target = row
                break
        if target is None:
            raise ValueError(f"找不到项目 {project_id}")
        current = [x for x in target.get("collaborators") or [] if isinstance(x, str)]
        for agent in extra:
            if agent not in current:
                current.append(agent)
        target["collaborators"] = current
        _save(root, data)
        result = _project_dict(target)
    _mark_summary_dirty_if_exists(root, project_id)
    return result


def remove_collaborators(root, project_id: str, collaborators: list[str]) -> dict[str, Any]:
    """从已有项目移除协作者，报告已移除和原本不在项目中的成员。"""
    if not isinstance(collaborators, list) or not collaborators:
        raise ValueError("至少选择一个要移除的协作者")
    if not isinstance(project_id, str) or not _ID_RE.fullmatch(project_id):
        raise ValueError("项目 id 无效")
    to_remove = set(collaborators)
    with registry.transaction(root):
        ensure_default(root)
        data = _load(root)
        target = None
        for row in data["projects"]:
            if isinstance(row, dict) and row.get("id") == project_id:
                target = row
                break
        if target is None:
            raise ValueError(f"找不到项目 {project_id}")
        current = [x for x in target.get("collaborators") or [] if isinstance(x, str)]
        remaining = [x for x in current if x not in to_remove]
        removed = list(dict.fromkeys(x for x in current if x in to_remove))
        if removed and not remaining:
            raise ValueError("至少保留一个协作者")
        if removed:
            target["collaborators"] = remaining
            _save(root, data)
        missing = [x for x in dict.fromkeys(collaborators) if x not in current]
        result = dict(_project_dict(target), removed=removed, missing=missing)
    if removed:
        _mark_summary_dirty_if_exists(root, project_id)
    return result


def set_cwd(root, project_id: str, cwd: str | None) -> dict[str, Any]:
    """设置或清除项目的默认工作目录 cwd。"""
    return update_project(root, project_id, cwd=cwd)


def require_collaborators(root, project_id: str, *agents: str, allow_archived: bool = False) -> dict[str, Any]:
    """发件人和收件人都必须是该项目的协作者。归档项目禁止投递新留言。"""
    project = get_project(root, project_id)
    if not allow_archived and project.get("archived"):
        raise ValueError(f"项目 {project['name']} 已归档，不能继续投递新留言")
    members = set(project["collaborators"])
    missing = [agent for agent in agents if agent not in members]
    if missing:
        raise ValueError(f"{'、'.join(missing)} 不是项目 {project['name']} 的协作者")
    return project


def _validate_project_id(project_id: str) -> str:
    if not isinstance(project_id, str) or not _ID_RE.fullmatch(project_id):
        raise ValueError("项目 id 无效")
    return project_id


def _check_workspace_rows(data: Any, agent_ids: set[str] | None, errors: list[str]) -> int:
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        errors.append(f"{FILENAME}：项目表必须包含 projects 数组")
        return 0
    version = data.get("v", 1)
    if type(version) is not int or version != 1:
        errors.append(f"{FILENAME}：v 必须为 1")

    seen = set()
    for index, row in enumerate(data["projects"], 1):
        label = f"{FILENAME} 第 {index} 项"
        try:
            if not isinstance(row, dict):
                raise ValueError("项目记录必须是对象")
            pid = _validate_project_id(row.get("id"))
            label = f"{FILENAME} 项目 {pid}"
            if pid in seen:
                raise ValueError("项目 id 重复")
            seen.add(pid)
            if "name" in row:
                _normalize_title(row["name"])
            if "created_at" in row and not isinstance(row["created_at"], str):
                raise ValueError("created_at 必须是字符串")
            if row.get("cwd") is not None and not isinstance(row["cwd"], str):
                raise ValueError("cwd 必须是字符串")
            if "archived" in row and type(row["archived"]) is not bool:
                raise ValueError("archived 必须是布尔值")
            if pid == DEFAULT_ID and row.get("archived"):
                raise ValueError("默认项目不能归档")
            if "scene" in row:
                scenes.checked(row["scene"])
            members = row.get("collaborators")
            if not isinstance(members, list) or any(not isinstance(member, str) for member in members):
                raise ValueError("collaborators 必须是字符串数组")
            if not members and not (pid == DEFAULT_ID and agent_ids == set()):
                raise ValueError("至少保留一个协作者")
            if agent_ids is not None:
                for member in sorted(set(members) - agent_ids):
                    errors.append(f"{label}：引用未知协作者 {member!r}")
        except ValueError as exc:
            errors.append(f"{label}：{exc}")
    return len(data["projects"])


def _mark_summary_dirty_if_exists(root: Any, project_id: str) -> None:
    """仅当 projects/<id>/summary.md 已存在时在业务锁外标记脏状态。"""
    from collab import runners, schema

    base = Path(root).resolve()
    try:
        with runners._walk_dir_fd(base, ("projects", project_id), create=False) as dir_fd:
            os.lstat(SUMMARY_FILENAME, dir_fd=dir_fd)
    except OSError:
        return
    schema.mark_summary_dirty(base, project_id)


def _read_rel_bytes_optional(root: Path, rel_parts: tuple[str, ...], *, max_bytes: int = 2 * 1024 * 1024) -> bytes | None:
    """经逐级 O_NOFOLLOW fd 链安全读取可选小文件；缺失或异常返回 None。"""
    from collab import runners

    if len(rel_parts) < 1:
        return None
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        with runners._walk_dir_fd(root, rel_parts[:-1], create=False) as dir_fd:
            fd = os.open(rel_parts[-1], os.O_RDONLY | no_follow, dir_fd=dir_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                    os.close(fd)
                    return None
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read(max_bytes + 1)
    except (FileNotFoundError, OSError, ValueError, PermissionError):
        return None
    if len(raw) > max_bytes:
        return None
    return raw


def _read_json_rel_lockfree(root: Path, rel_parts: tuple[str, ...], *, max_bytes: int = 2 * 1024 * 1024) -> Any | None:
    raw = _read_rel_bytes_optional(root, rel_parts, max_bytes=max_bytes)
    if raw is None or b"\x00" in raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _open_summary_lock_raw(root: Path, project_id: str) -> int:
    from collab import runners

    _validate_project_id(project_id)
    with runners._walk_dir_fd(root.resolve(), ("projects", project_id), create=True, mode=0o700) as dir_fd:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(SUMMARY_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | no_follow, 0o600, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
                raise PermissionError("摘要锁文件安全校验失败")
        except BaseException:
            os.close(fd)
            raise
        return fd


@contextmanager
def _open_summary_lock(root: Path, project_id: str):
    """按项目串行持有独立 .summary.lock；绝不反向申请 registry 或 .state 锁。"""
    fd = _open_summary_lock_raw(root, project_id)
    with os.fdopen(fd, "a+b") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield fh


def _read_dirty_nonce(root: Path, project_id: str) -> tuple[bool, str | None]:
    raw = _read_rel_bytes_optional(root, ("projects", project_id, SUMMARY_DIRTY_FILENAME), max_bytes=4096)
    if raw is None:
        return False, None
    try:
        obj = json.loads(raw.decode("utf-8"))
        nonce = obj.get("nonce") if isinstance(obj, dict) else None
        return True, str(nonce) if isinstance(nonce, str) and nonce else "__empty__"
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return True, "__corrupt__"


def _unlink_dirty_if_nonce(root: Path, project_id: str, expected_nonce: str | None) -> None:
    from collab import runners

    has_dirty, cur_nonce = _read_dirty_nonce(root, project_id)
    if not has_dirty:
        return
    if expected_nonce is not None and cur_nonce != expected_nonce:
        return
    try:
        with runners._walk_dir_fd(root.resolve(), ("projects", project_id), create=False) as dir_fd:
            os.unlink(SUMMARY_DIRTY_FILENAME, dir_fd=dir_fd)
    except OSError:
        pass


def _load_project_meta_lockfree(root: Path, project_id: str) -> dict[str, Any]:
    """严格无锁读取 projects.json 中的目标项目元数据（避免触碰 registry.transaction）。"""
    _validate_project_id(project_id)
    data = _read_json_rel_lockfree(root, (FILENAME,))
    if isinstance(data, dict) and isinstance(data.get("projects"), list):
        for row in data["projects"]:
            if isinstance(row, dict) and row.get("id") == project_id:
                return _project_dict(row)
    if project_id == DEFAULT_ID:
        agents_data = _read_json_rel_lockfree(root, ("agents.json",))
        members: list[str] = []
        if isinstance(agents_data, dict) and isinstance(agents_data.get("agents"), list):
            for row in agents_data["agents"]:
                if isinstance(row, dict) and row.get("enabled", True) and isinstance(row.get("id"), str):
                    members.append(row["id"])
        return {
            "id": DEFAULT_ID,
            "name": DEFAULT_NAME,
            "collaborators": members,
            "created_at": "",
            "cwd": None,
            "archived": False,
        }
    raise ValueError(f"找不到项目 {project_id}")


def _scan_project_messages_lockfree(root: Path, project_id: str) -> list[dict[str, Any]]:
    """无锁通过 O_NOFOLLOW 目录 fd 链扫描两代收件箱文件，过滤并排序属于目标项目的留言。"""
    from collab import runners, schema

    no_follow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | no_follow
    trusted_root = root.resolve()
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    try:
        with runners._walk_dir_fd(trusted_root, ("inbox",), create=False) as in_fd:
            agent_names = sorted(name for name in os.listdir(in_fd) if not name.startswith("."))
            for agent_name in agent_names:
                try:
                    sub_fd = os.open(agent_name, dir_flags, dir_fd=in_fd)
                except OSError:
                    continue
                try:
                    msg_names = sorted(
                        name for name in os.listdir(sub_fd) if registry.inbox_filename(name)
                    )
                    for fname in msg_names:
                        try:
                            fd = os.open(fname, os.O_RDONLY | no_follow, dir_fd=sub_fd)
                        except OSError:
                            continue
                        try:
                            st = os.fstat(fd)
                            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 2 * 1024 * 1024:
                                os.close(fd)
                                continue
                        except BaseException:
                            os.close(fd)
                            raise
                        with os.fdopen(fd, "rb") as fh:
                            raw = fh.read()
                        if b"\x00" in raw:
                            continue
                        try:
                            item = json.loads(raw.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                            continue
                        if not isinstance(item, dict):
                            continue
                        msg_id = item.get("id")
                        if not isinstance(msg_id, str) or not msg_id or item.get("kind") not in schema.KINDS:
                            continue
                        if project_of(item) != project_id or msg_id in seen_ids:
                            continue
                        seen_ids.add(msg_id)
                        rows.append(item)
                finally:
                    os.close(sub_fd)
    except (FileNotFoundError, OSError, ValueError, PermissionError):
        return []

    rows.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return rows


def _worktree_tag(wt: Any, *, private: bool, enabled: bool = False) -> str:
    if private:
        return ""
    if isinstance(wt, dict) and wt.get("branch"):
        if wt.get("status") == "removed":
            return f" [wt={wt['branch']}·已清理]"
        if wt.get("status") == "missing":
            return f" [wt={wt['branch']}·缺失]"
        return f" [wt={wt['branch']}, changed={int(wt.get('changed_files') or 0)}, ahead={int(wt.get('commits_ahead') or 0)}]"
    return " [worktree]" if enabled else ""


def render_project_summary_md(
    project: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    generated_at: str,
) -> str:
    """规则驱动压缩生成 projects/<id>/summary.md（全量脱敏，总上限 <= 16 KiB）。"""
    from collab import adapters, mail, runners, schema

    by_id = {str(m["id"]): m for m in messages if m.get("id")}
    accept_reviews = schema.initiator_accepts_by_call(messages)
    from collab import decisions
    by_round = decisions.by_run(messages)
    reviews_by_call: dict[str, list[dict[str, Any]]] = {}
    replies_by_review: dict[str, list[dict[str, Any]]] = {}
    for m in messages:
        kind = m.get("kind")
        if kind == "review" and isinstance(m.get("review"), dict):
            tid = str(m["review"].get("target_id") or "")
            if tid:
                reviews_by_call.setdefault(tid, []).append(m)
        elif kind == "reply" and isinstance(m.get("reply"), dict):
            tid = str(m["reply"].get("target_id") or "")
            if tid:
                replies_by_review.setdefault(tid, []).append(m)

    awaiting_lines: list[str] = []
    running_lines: list[str] = []
    manual_lines: list[str] = []
    review_action_lines: list[str] = []
    recent_deliveries: list[tuple[tuple[str, str, str], str]] = []

    calls = [m for m in messages if m.get("kind") == "call"]
    for m in calls:
        cid = str(m.get("id") or "")
        private = schema.effective_visibility(m) == "participants"
        subj = mail.REDACTED_SUBJECT if private else runners._redact_summary(str(m.get("subject") or cid))
        privacy_label = "私密 · " if private else ""
        frm = str(m.get("from") or "?")
        to = str(m.get("to") or "?")
        call_blk = m.get("call") if isinstance(m.get("call"), dict) else {}
        wt_enabled = bool(call_blk.get("worktree"))
        dmode = schema.normalize_dispatch_mode(call_blk.get("dispatch_mode"))
        st = str(m.get("status") or "pending")
        runs = schema.get_call_runs(m)
        managed_runs = [r for r in runs if r.get("managed")]

        revs = reviews_by_call.get(cid, [])
        if "plan" in call_blk:
            latest_review = by_round.get((cid, (schema.get_run_record(m) or {}).get("run_id")))
            revs = [latest_review] if latest_review else []
        revs.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
        latest_verdict = str((revs[-1].get("review") or {}).get("verdict") or "") if revs else None
        rep_cnt = sum(len(replies_by_review.get(str(rv.get("id") or ""), [])) for rv in revs)
        activity = f" [reviews={len(revs)}, replies={rep_cnt}]" if (revs or rep_cnt) else ""

        def _tag(st_val: str, exit_val: Any) -> str:
            base = "timeout" if schema.is_timeout_error(st_val, exit_val) else st_val
            return f"{base}·部分完成" if schema.project_completion_state(st_val, latest_verdict) == "partial" else base

        if st in (None, "", "open", "pending") and dmode == "manual":
            action = f"运行：`collab run {cid}`" if call_blk.get("cli") else "由收件人处理"
            if "plan" in call_blk:
                action = f"本机确认：`collab scene inspect {cid}`"
            wt_tag = _worktree_tag(m.get("worktree"), private=private, enabled=wt_enabled)
            manual_lines.append(f"- `[{privacy_label}手动·待推进]` `{cid}` ({frm} -> {to}) {subj}{wt_tag} | {action}")

        if managed_runs:
            for run in managed_runs:
                rid = str(run.get("run_id") or "")
                is_latest = run is managed_runs[-1]
                dstate = schema.project_delivery_state(m, run, accept_reviews=accept_reviews.get(cid, ()))
                rst = str(run.get("status") or st)
                if "plan" in call_blk:
                    decision = by_round.get((cid, rid))
                    status_tag = rst + (" · " + decision["review"]["verdict"] if decision else "")
                else:
                    status_tag = _tag(rst, run.get("exit_code"))
                snap = str(run.get("snapshot_id") or "-")
                rsummary = "" if private else runners._redact_summary(str(run.get("summary") or ""))
                fin = str(run.get("finished_at") or m.get("finished_at") or m.get("created_at") or "")
                wt_tag = _worktree_tag(run.get("worktree") or m.get("worktree"), private=private, enabled=wt_enabled)
                if is_latest and dstate == "awaiting_pickup":
                    awaiting_lines.append(
                        f"- `[{privacy_label}待 {frm} 查收 · {status_tag}]` `{cid}` (run=`{rid}`, snap=`{snap}`) {frm} -> {to}: {subj}{wt_tag}"
                        + (f" — {rsummary}" if rsummary else "")
                    )
                elif is_latest and dstate == "running_async":
                    running_lines.append(
                        f"- `[{privacy_label}后台异步运行中 · {rst}]` `{cid}` (run=`{rid}`) {frm} -> {to}: {subj}{wt_tag}"
                    )
                if rst in schema.TERMINAL_STATUSES:
                    tag = (
                        "已查收"
                        if dstate == "picked_up"
                        else ("待查收" if (is_latest and dstate == "awaiting_pickup") else "历史")
                    )
                    line = (
                        f"- `[{privacy_label}{tag} · {status_tag}]` `{cid}` (run=`{rid}`, snap=`{snap}`) {frm} -> {to}: {subj}{wt_tag}"
                        + activity
                        + (f" — {rsummary}" if rsummary else "")
                    )
                    recent_deliveries.append(((fin, cid, rid), line))
        elif st in schema.TERMINAL_STATUSES:
            fin = str(m.get("finished_at") or m.get("created_at") or "")
            status_tag = _tag(st, m.get("exit_code"))
            wt_tag = _worktree_tag(m.get("worktree"), private=private, enabled=wt_enabled)
            recent_deliveries.append(
                ((fin, cid, ""), f"- `[{privacy_label}历史 · {status_tag}]` `{cid}` {frm} -> {to}: {subj}{wt_tag}{activity}")
            )

        if st == "done" and not revs:
            review_action_lines.append(f"- `[{privacy_label}待审阅]` `{cid}` ({frm} <- {to}) {subj}")
        elif revs:
            latest_rev = revs[-1]
            rev_id = str(latest_rev.get("id") or "")
            if latest_verdict in ("revise", "reject") and not replies_by_review.get(rev_id):
                review_action_lines.append(
                    f"- `[{privacy_label}需修订 · {latest_verdict}]` `{cid}` 审阅 `{rev_id}` ({latest_rev.get('from')} -> {latest_rev.get('to')}): {subj}"
                )

    recent_deliveries.sort(key=lambda pair: pair[0], reverse=True)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for m in messages:
        tid = mail._thread_root(str(m.get("id") or ""), by_id)
        grouped.setdefault(tid, []).append(m)
    thread_rows: list[tuple[str, str]] = []
    for tid, items in grouped.items():
        latest = items[-1]
        root_m = by_id.get(tid, items[0])
        if schema.effective_visibility(root_m) == "participants" or all(
            schema.effective_visibility(item) == "participants" for item in items
        ):
            subj = f"[私密] {mail.REDACTED_SUBJECT}"
        else:
            fallback = latest.get("subject") if schema.effective_visibility(latest) == "project" else None
            subj = runners._redact_summary(str(root_m.get("subject") or fallback or tid))
        kinds = "/".join(dict.fromkeys(str(x.get("kind") or "") for x in items))
        latest_at = str(latest.get("created_at") or "")
        latest_st = str(latest.get("status") or latest.get("kind") or "-")
        thread_rows.append(
            (latest_at, f"- `{tid}` {subj} ({len(items)} 封, {kinds}, 最新={latest_st}, {latest_at})")
        )
    thread_rows.sort(key=lambda pair: pair[0], reverse=True)

    title = runners._redact_summary(str(project.get("name") or project["id"]))
    collabs = ", ".join(project.get("collaborators") or []) or "无"
    arch = " | 状态：已归档" if project.get("archived") else ""
    parts = [
        _SUMMARY_VISIBILITY_MARKER,
        _SUMMARY_FORMAT_MARKER,
        f"# 项目摘要：{title} (`{project['id']}`)",
        "",
        f"- 协作者：{collabs}{arch}",
        f"- 更新时间：{generated_at} | 留言总数：{len(messages)}",
        "",
        "## Action Required",
    ]
    action_lines = awaiting_lines + running_lines + manual_lines + review_action_lines
    if action_lines:
        if awaiting_lines:
            parts.append(f"- {adapters.CLI_PICKUP_NOTE}")
        parts.extend(action_lines[:30])
        if len(action_lines) > 30:
            parts.append(f"- ...（另有 {len(action_lines) - 30} 条待办）")
    else:
        parts.append("- 当前无待查收、运行中或待处理线程。")

    parts.extend(["", "## Recent Deliveries"])
    if recent_deliveries:
        parts.extend(line for _, line in recent_deliveries[:10])
    else:
        parts.append("- 暂无已到达终态的交付记录。")

    parts.extend(["", "## Active Threads"])
    if thread_rows:
        parts.extend(line for _, line in thread_rows[:15])
    else:
        parts.append("- 暂无历史会话线程。")

    raw_md = runners._redact_text("\n".join(parts) + "\n")
    clipped, truncated = runners._truncate_utf8_codepoints(raw_md, SUMMARY_MAX_BYTES - 64)
    if truncated:
        clipped = clipped.rstrip() + "\n\n...[truncated to 16 KiB]\n"
        clipped, _ = runners._truncate_utf8_codepoints(clipped, SUMMARY_MAX_BYTES)
    return clipped


def rebuild_project_summary(root: Path | str, project_id: str) -> dict[str, Any]:
    """持独立 .summary.lock 从当前磁盘快照无锁重算并原子写入 projects/<id>/summary.md。"""
    from collab import runners

    base = Path(root).resolve()
    _validate_project_id(project_id)
    _load_project_meta_lockfree(base, project_id)

    with _open_summary_lock(base, project_id):
        _has_dirty, expected_nonce = _read_dirty_nonce(base, project_id)
        project = _load_project_meta_lockfree(base, project_id)
        messages = _scan_project_messages_lockfree(base, project_id)
        generated_at = now_iso()
        text = render_project_summary_md(project, messages, generated_at=generated_at)
        raw_bytes = text.encode("utf-8")
        out_path = runners._atomic_write_rel_bytes(
            base,
            ("projects", project_id),
            SUMMARY_FILENAME,
            raw_bytes,
            dir_mode=0o700,
            file_mode=0o600,
        )
        _unlink_dirty_if_nonce(base, project_id, expected_nonce)

    return {
        "project_id": project_id,
        "path": str(out_path),
        "rebuilt": True,
        "bytes": len(raw_bytes),
        "text": text,
    }


def read_project_summary(root: Path | str, project_id: str, *, refresh: bool = False) -> dict[str, Any]:
    """读取项目摘要；若显式 refresh、不存在或存在 .summary.dirty 脏标记则自动重建兜底。"""
    from collab import runners

    base = Path(root).resolve()
    _validate_project_id(project_id)
    has_dirty, _nonce = _read_dirty_nonce(base, project_id)
    rel_path = f"projects/{project_id}/{SUMMARY_FILENAME}"
    if not refresh and not has_dirty:
        try:
            raw = runners._read_rel_bytes(base, rel_path, max_bytes=SUMMARY_MAX_BYTES)
        except FileNotFoundError:
            raw = None
        except (OSError, PermissionError, ValueError) as exc:
            if getattr(exc, "errno", None) == errno.ELOOP:
                raise PermissionError("summary.md 检测到符号链接，拒绝读取") from exc
            if isinstance(exc, PermissionError) or "非法" in str(exc) or "上限" in str(exc):
                raise
            raw = None
        if raw is not None:
            if b"\x00" in raw:
                raise ValueError("summary.md 包含非法空字节")
            text = raw.decode("utf-8")
            # 旧缓存可能包含历史留言的标题和摘要，或缺少新版状态标签。
            if text.startswith(f"{_SUMMARY_VISIBILITY_MARKER}\n{_SUMMARY_FORMAT_MARKER}\n"):
                return {
                    "project_id": project_id,
                    "path": str((base / rel_path).resolve()),
                    "rebuilt": False,
                    "bytes": len(raw),
                    "text": runners._redact_text(text),
                }
    return rebuild_project_summary(base, project_id)
