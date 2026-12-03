"""协作项目。

一个项目是一组已注册智能体共享的往来。邮件仍落在各自 inbox，
用留言上的 project 字段归组。没有该字段的旧留言算默认项目。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from collab import registry

# 项目注册表文件名。放在协作目录根下，不另起一套收件箱。
FILENAME = "projects.json"
# 安装后就存在的项目。旧留言没有 project 字段时都归到这里。
DEFAULT_ID = "default"
DEFAULT_NAME = "默认项目"
NAME_MAX = 40
_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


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
        data = {"v": 1, "projects": [created, *rows]}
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
        return _project_dict(target)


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
        return _project_dict(target)


def remove_collaborators(root, project_id: str, collaborators: list[str]) -> dict[str, Any]:
    """从已有项目移除协作者，至少保留一名。"""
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
        if not remaining:
            raise ValueError("至少保留一个协作者")
        target["collaborators"] = remaining
        _save(root, data)
        return _project_dict(target)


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
