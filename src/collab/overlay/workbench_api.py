"""Owner workbench read model. No shell, filesystem paths or credentials from the client."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from collab import peer_model, peer_store, projects, registry, workbench_tasks, workbench_trees

ASSETS = {
    "/workbench": ("workbench.html", "text/html"),
    "/workbench.css": ("workbench.css", "text/css"),
    "/workbench.js": ("workbench.js", "text/javascript"),
    "/workbench-messages.js": ("workbench-messages.js", "text/javascript"),
    "/workbench-messages.css": ("workbench-messages.css", "text/css"),
}
PREFIX = "/api/workbench/"
_CATALOG_ERRORS = (ValueError, KeyError, TypeError, OSError, RecursionError, AttributeError, OverflowError)
_PAGE = 160


def _catalog(root, issues):
    """Small, public fields only. Do not invoke migrating registry transactions on a read."""
    people, spaces = [], []
    try:
        rows = workbench_tasks._json(workbench_tasks._read(root, ("agents.json",)))
        seen = set()
        for row in rows:
            agent = row["id"]
            if agent in seen or not registry._AGENT_ID_RE.fullmatch(agent):
                raise ValueError
            seen.add(agent)
            people.append(dict(id=agent, name=workbench_tasks._text(row.get("display_name"), 60) or agent,
                               short=workbench_tasks._text(row.get("short_name"), 2) or agent[:2],
                               enabled=row.get("enabled") is True))
    except FileNotFoundError:
        pass
    except _CATALOG_ERRORS:
        people.clear()
        issues.append("执行者名册暂不可用，请检查注册表后刷新。")
    try:
        rows = workbench_tasks._json(workbench_tasks._read(root, (projects.FILENAME,)))["projects"]
        known = {row["id"] for row in people if row["enabled"]}
        for row in rows:
            pid = projects._validate_project_id(row["id"])
            if row.get("archived"):
                continue
            members = [a for a in row.get("collaborators", []) if a in known]
            spaces.append(dict(id=pid, name=workbench_tasks._text(row["name"], 70) or pid, members=members))
    except FileNotFoundError:
        spaces.append(dict(id="default", name="默认项目", members=[]))
    except _CATALOG_ERRORS:
        spaces.clear()
        issues.append("项目列表不可读，请检查项目设置后刷新。")
    return spaces, people


def _nodes(root, issues, access=None):
    devices = [dict(id="local", label="本机", status="本机", project=None)]
    folder = root / peer_store.FOLDER
    path = folder / peer_store.DATABASE
    try:
        peer_store._safe(folder, True)
        peer_store._safe(path, False)
        with peer_store.connection_guard(path), contextlib.closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", timeout=.25, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            node = db.execute("SELECT project,label,id,uid FROM node").fetchone()
            if access is not None:
                access.append(tuple(node))
                # Read only authorization and current connection state. Never
                # key the whole task scan on per-packet counters or timestamps.
                for link in db.execute("SELECT id,enabled,inbound,outbound FROM links ORDER BY id"):
                    access.append(tuple(link))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='direct_routes'").fetchone():
                    for route in db.execute("SELECT peer,supported,session!='',seen FROM direct_routes ORDER BY peer"):
                        access.append((*tuple(route)[:3], 0 <= time.time()-route["seen"] < peer_store.FRESH))
            pid = projects._validate_project_id(node["project"])
            devices[0]["name"] = workbench_tasks._text(node["label"], 48)
            for row in db.execute("SELECT id,label,enabled,last_seen,error FROM links ORDER BY label,id"):
                uid = peer_model.identifier(row["id"])
                label = workbench_tasks._text(row["label"], 48) or "未命名设备"
                status = "已撤权" if not row["enabled"] else ("在线" if peer_store.online(row) else "离线")
                devices.append(dict(id=uid, label=label, status=status, project=pid))
    except FileNotFoundError:
        pass
    except (sqlite3.Error, *_CATALOG_ERRORS):
        issues.append("设备列表暂不可读，跨设备状态待核对。")
    return devices


def _rounds(row):
    return [{k: r.get(k) for k in ("run_id", "execution", "delivery", "review", "created",
                                    "finished", "delivery_id", "snapshot_id", "risk", "stage", "reason",
                                    "started", "duration", "evidence_count")} for r in row["runs"]]


def _summary(row):
    return dict(row, runs=_rounds(row))


def _only(args, required, optional=()):
    if (not set(required).issubset(args) or set(args) - set(required) - set(optional)
            or any(len(v) != 1 or not v[0] or len(v[0]) > 240 for v in args.values())):
        raise ValueError("选择信息不完整，请从列表重新打开。")
    return {k: v[0] for k, v in args.items()}


def _token(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()[:24]


def _scope_revision(root, devices, issues, access):
    from collab import owner_store
    stamps = []
    for path in (root / projects.FILENAME, root / "agents.json", owner_store.location(root) / owner_store.NAME):
        try:
            info = path.lstat()
            stamps.append((info.st_ino, info.st_mtime_ns, info.st_size))
        except OSError:
            stamps.append(None)
    return _token((devices, issues, access, stamps, owner_store.generation()))


class Workbench:
    """A per-overlay lazy snapshot. Cached values are summaries, never diff or task bodies."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._lock = threading.Lock()
        self._expires = self._manual = self._last_tree = 0.
        self._projection = None
        self._scope = None

    def _load(self, force):
        with self._lock:
            now = time.monotonic()
            from collab import owner_store
            access, issues = [], []
            devices = _nodes(self.root, issues, access)
            revision = _scope_revision(self.root, devices, issues, access)
            if (revision == self._scope and now < self._expires
                    and (not force or now < self._manual)):
                return self._projection
            rows = workbench_tasks.snapshot(self.root)
            if owner_store.exists(self.root):
                from collab import owner_view
                owner_view.extend(self.root, rows)
            rows["tasks"] = [_summary(t) for t in rows["tasks"]]
            rows["projects"], rows["agents"] = _catalog(self.root, rows["issues"])
            rows["issues"].extend(issues)
            rows["devices"] = devices
            rows["revision"] = _token(rows)
            rows["as_of"] = time.time()
            self._expires, self._manual = now + 3., now + .4
            self._scope = revision
            self._projection = rows
            return rows

    def snapshot(self, args):
        query = _only(args, (), ("refresh", "offset", "revision"))
        if query.get("refresh", "0") not in ("0", "1"):
            raise ValueError
        force = query.get("refresh") == "1"
        offset = query.get("offset", "0")
        if not re.fullmatch(r"0|[1-9][0-9]{0,5}", offset):
            raise ValueError
        offset = int(offset)
        if offset and ("revision" not in query or force):
            raise ValueError
        rows = self._load(force)
        if offset and query["revision"] != rows["revision"]:
            return dict(ok=True, restart=True)
        total = len(rows["tasks"])
        if offset > total:
            raise ValueError
        subset = rows["tasks"][offset:offset+_PAGE]
        result = dict(ok=True, revision=rows["revision"], tasks=subset, total=total, as_of=rows["as_of"],
                      next=offset+_PAGE if offset+_PAGE < total else None)
        if not offset:
            with self._lock:
                refresh = force and self._last_tree < time.monotonic()
                if refresh:
                    self._last_tree = time.monotonic() + 2
            scan = workbench_trees.snapshot(self.root, refresh=refresh)
            for key in ("devices", "projects", "agents", "groups"):
                result[key] = rows[key]
            # Absolute paths only go to the re-authorized single-tree request.
            trees = [{k: v for k, v in tree.items() if k != "path"} for tree in scan["trees"]]
            result.update(trees=trees, scanned_at=scan["scanned_at"], pending=scan["pending"],
                          issues=rows["issues"] + scan["issues"])
        return result

    def read(self, endpoint, args):
        if endpoint == "snapshot":
            return self.snapshot(args)
        if endpoint == "task":
            ids = _only(args, ("project", "origin", "call_id"), ("run_id",))
            if ids["origin"].startswith("owner_"):
                from collab import owner_view
                return dict(ok=True, task=owner_view.task_detail(self.root, **ids))
            return dict(ok=True, task=workbench_tasks.detail(self.root, **ids))
        if endpoint == "tree":
            ids = _only(args, ("project", "tree_id"), ("call_id", "run_id"))
            return dict(ok=True, tree=workbench_trees.detail(self.root, **ids))
        raise LookupError


def serve(handler, service, parsed):
    from urllib.parse import parse_qs
    try:
        if (len(handler.headers.get_all("Host", ())) != 1
                or len(handler.headers.get_all("Origin", ())) > 1
                or handler.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")
                or handler.headers.get("X-Collab-View") != "workbench"):
            raise PermissionError
        if parsed.params or parsed.scheme or parsed.netloc or parsed.fragment:
            raise ValueError
        # Python 3.9 rejects the empty string in strict mode. Bare snapshot is the default.
        args = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12) if parsed.query else {}
        payload = service().read(parsed.path[len(PREFIX):], args)
        handler._send_json(200, payload)
    except PermissionError:
        handler._send_json(403, dict(ok=False, error="请从本机 Collab 工作台重新打开。"))
    except LookupError:
        handler._send_json(404, dict(ok=False, error="找不到这项记录或指定轮次，请刷新列表。"))
    except (ValueError, TypeError, RecursionError):
        handler._send_json(400, dict(ok=False, error="无法核对所选记录，请检查项目和轮次后刷新。"))
    except (OSError, sqlite3.Error, RuntimeError):
        handler._send_json(503, dict(ok=False, error="本机数据暂时不可用，请稍后刷新。"))
