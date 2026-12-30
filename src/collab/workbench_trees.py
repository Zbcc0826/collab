"""Owner-only, read-only worktree projection. No registry transactions or writes."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager
from itertools import islice
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from collab import projects, registry, runners, schema, worktrees

REGISTRATION = "workbench-trees.json"
TREE_ID_RE = re.compile(r"wt_[0-9a-f]{32}")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_BUSY = ("starting", "running", "cancelling")
_MAX_READ = 2 * 1024 * 1024
_GIT_SECONDS = 2.0
_TREE_SECONDS = 5.0
_CACHE_SECONDS = 20.0
_MAX_CACHE = 16
_Row = dict[str, Any]


class _Blocked(ValueError):
    """Do not inspect or disclose a path."""


class _Unavailable(RuntimeError):
    """Never forward Git stderr, argv, or exceptions to the HUD."""


def _read(path: Path, limit: int = _MAX_READ, *, registration: bool = False) -> bytes:
    with registry.public_file(path, "rb") as stream:
        st = os.fstat(stream.fileno())
        if st.st_uid != os.geteuid() or (registration and st.st_mode & 0o022):
            raise _Blocked()
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _Blocked()
    return data


def _json(root: Path, rel: str, *, registration: bool = False) -> Any:
    raw = _read(registry.safe_path(root, rel), 8192 if registration else _MAX_READ, registration=registration)
    return json.loads(raw.decode("utf-8"))


def _location(root: Path, raw: Any) -> Path:
    if not isinstance(raw, str) or not raw.isprintable() or len(raw) > 4096:
        raise _Blocked()
    path = Path(raw)
    if not path.is_absolute() or str(path) != raw or ".." in path.parts:
        raise _Blocked()
    # Check the trust boundary before touching a path supplied by a record or Git.
    for base in (root, schema.home_root()):
        if base in path.parents:
            return registry.safe_path(base, path.relative_to(base))
    raise _Blocked()


def _git_link(path: Path, prefix: str = "") -> str:
    raw = _read(path, 8192).decode("utf-8").removesuffix("\n")
    if not raw.startswith(prefix) or not raw.isprintable():
        raise _Blocked()
    return raw[len(prefix):]


def _layout(root: Path, path: Path) -> tuple[Path, Path]:
    """Resolve only ordinary repositories or mutually linked worktrees."""
    dot = registry.safe_path(path, ".git")
    if dot.is_dir():
        if (dot / "commondir").exists() or (dot / "commondir").is_symlink():
            raise _Blocked()
        return dot, dot
    if not dot.is_file():
        raise _Blocked()
    private = _location(root, _git_link(dot, "gitdir: "))
    common = private.parent.parent
    if (private.parent.name != "worktrees" or common.name != ".git"
            or _git_link(private / "commondir") not in ("../..", str(common))
            or _git_link(private / "gitdir") != str(dot)):
        raise _Blocked()
    return private, common


def _git(args: list[str], deadline: float, *, path: Path | None = None, private: Path | None = None,
         limit: int = _MAX_READ, clip: bool = False) -> tuple[bytes, bool]:
    """No inherited Git config/credentials, no shell, bounded stdout and duration."""
    env = {
        "PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
        "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_DIR": str(private) if private else os.devnull,
    }
    if path:
        env["GIT_WORK_TREE"] = str(path)
    command = [
        "git", "--no-pager", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
        "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.untrackedCache=false", "-c", "core.attributesFile=" + os.devnull,
        "-c", "core.excludesFile=" + os.devnull, "-c", "core.quotePath=false",
        "-c", "submodule.recurse=false", "-c", "color.ui=false", *args,
    ]
    end = min(deadline, time.monotonic() + _GIT_SECONDS)
    if end <= time.monotonic():
        raise _Unavailable()
    try:
        with subprocess.Popen(
            command, cwd=path or "/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        ) as proc, selectors.DefaultSelector() as sel:
            try:
                sel.register(proc.stdout, selectors.EVENT_READ)
                data = bytearray()
                while True:
                    left = end - time.monotonic()
                    if left <= 0 or not sel.select(left):
                        raise _Unavailable()
                    chunk = os.read(proc.stdout.fileno(), min(65536, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        if clip:
                            return bytes(data[:limit]), True
                        raise _Unavailable()
                if proc.wait(timeout=max(0.001, end - time.monotonic())):
                    raise _Unavailable()
                return bytes(data), False
            finally:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
    except (OSError, subprocess.SubprocessError):
        raise _Unavailable() from None


def _fingerprint(path: Path) -> tuple[int, ...] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
        raise _Blocked()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class _Repository:
    def __init__(self, root: Path, path: Path, source: Path):
        self.deadline = time.monotonic() + _TREE_SECONDS
        self.path = path
        self.root = root
        self.private, self.common = _layout(root, path)
        if source != path and _layout(root, source)[1] != self.common:
            raise _Blocked()
        # A clean filter may run even with --no-ext-diff. Inspect local keys
        # using Git's parser outside the repository and without includes.
        self.config = {}
        for file in (self.common / "config", self.private / "config.worktree"):
            self.config[file] = _fingerprint(file)
            if self.config[file] is None:
                continue
            _read(file, 256 * 1024)
            keys, _ = _git(["config", "--no-includes", "--file", str(file), "--null", "--name-only", "--list"],
                           self.deadline)
            for key in keys.lower().split(b"\0"):
                if (key.startswith((b"filter.", b"include.", b"includeif."))
                        or key in (b"core.worktree", b"core.alternaterefscommand", b"extensions.partialclone")
                        or key.endswith(b".promisor")):
                    raise _Blocked()
        for base, names in (
            (self.common, ("objects", "objects/info", "objects/pack", "refs", "packed-refs",
                           "shallow", "info", "info/attributes", "info/exclude", "worktrees")),
            (self.private, ("HEAD", "index", "info", "config")),
        ):
            for name in names:
                candidate = registry.safe_path(base, name)
                if candidate.exists() and not (candidate.is_dir() or candidate.is_file()):
                    raise _Blocked()
        for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates", "info/grafts"):
            if registry.safe_path(self.common, name).exists():
                raise _Blocked()

    def query(self, args: list[str], *, limit: int = _MAX_READ, clip: bool = False) -> tuple[bytes, bool]:
        # Git reopens config for each command. If the repository moved or its
        # configuration changed between commands, require a fresh inspection.
        _location(self.root, str(self.path))
        if (_layout(self.root, self.path) != (self.private, self.common)
                or any(_fingerprint(p) != stamp for p, stamp in self.config.items())):
            raise _Blocked()
        return _git(args, self.deadline, path=self.path, private=self.private, limit=limit, clip=clip)

    def read(self, *args: str) -> bytes:
        return self.query(list(args))[0]

    def counts(self, start: str, head: str) -> tuple[int, int]:
        raw = self.read("rev-list", "--left-right", "--count", "--end-of-options", head + "..." + start, "--")
        ahead, behind = raw.split()
        return int(ahead), int(behind)


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def _status(repo: _Repository) -> tuple[str | None, str | None, list[tuple[str, bytes]]]:
    """Use NUL-delimited porcelain. Spaces, newlines and renames are not new rows."""
    raw = repo.read("status", "--porcelain=v2", "--branch", "-z", "--no-ahead-behind",
                    "--untracked-files=all", "--ignore-submodules=all", "--")
    files = []
    parts = iter(raw.split(b"\0"))
    branch = head = None
    for item in parts:
        if item.startswith(b"# branch.oid "):
            head = _decode(item[13:])
        elif item.startswith(b"# branch.head "):
            branch = _decode(item[14:])
        elif item.startswith(b"? "):
            files.append(("??", item[2:]))
        elif item[:1] in (b"1", b"2", b"u"):
            fields = item.split(b" ", {b"1": 8, b"2": 9, b"u": 10}[item[:1]])
            files.append((_decode(fields[1]), fields[-1]))
            if item.startswith(b"2 "):
                next(parts, None)
        elif item and not item.startswith(b"# "):
            raise _Unavailable()
    if head is None or branch is None or (head != "(initial)" and not _OID.fullmatch(head)):
        raise _Unavailable()
    if not branch.isprintable():
        raise _Blocked()
    return None if head == "(initial)" else head, None if branch == "(detached)" else branch, files


def _label(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    summary = runners._redact_summary(raw, max_chars=400)
    return "".join(c if c.isprintable() else "�" for c in summary)


def _tree_id(kind: str, project: str, *parts: str) -> str:
    key = json.dumps(["local", kind, project, *parts], ensure_ascii=True)
    return "wt_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _row(kind: str, project: str, *parts: str) -> _Row:
    row = dict.fromkeys((
        "call_id", "run_id", "subject", "agent", "run_status", "branch", "base_ref", "base_commit",
        "head_commit", "target_ref", "target_commit", "ahead", "behind", "target_ahead", "target_behind",
        "dirty", "changed_files", "untracked_count", "path", "busy", "scanned_at",
    ))
    row.update(id=_tree_id(kind, project, *parts), kind=kind, project=project, origin="local",
               device="local", status="blocked", conflict=False, warnings=[])
    return row


@dataclass(frozen=True)
class _Tree:
    row: _Row
    path: Path | None = None
    source: Path | None = None


@dataclass(frozen=True)
class _Registration:
    path: Path
    target: str | None
    external: bool


def _registration(root: Path, project: str, cwd: Any) -> _Registration | None:
    try:
        info = _json(root, f"projects/{project}/{REGISTRATION}", registration=True)
    except FileNotFoundError:
        return None
    if (not isinstance(info, dict) or set(info) - {"repo_root", "target_ref", "include_external"}
            or info.get("repo_root") != cwd or type(info.get("include_external", True)) is not bool):
        raise _Blocked()
    path = _location(root, cwd)
    target = info.get("target_ref")
    if target is not None:
        if (not isinstance(target, str) or not target or len(target) > 240
                or not target.isprintable() or any(c in target for c in " ~^:?*[\\")
                or target.startswith("-") or target.endswith(".") or "@{" in target or ".." in target
                or any(not p or p.startswith(".") or p.endswith(".lock") for p in target.split("/"))):
            raise _Blocked()
        target = target.removeprefix("refs/heads/")
        if not target or target.startswith(("refs/", "-")) or target == "HEAD":
            raise _Blocked()
    return _Registration(path, target, info.get("include_external", True))


def _managed(root: Path, project: str, msg: _Row, run: _Row, registration: _Registration | None) -> _Tree:
    cid, rid = msg["id"], run["run_id"]
    row = _row("managed", project, cid, rid)
    if isinstance(msg, _OwnerCall):
        row["origin"] = "owner_local"
    status = run.get("status")
    known = _BUSY + tuple(schema.TERMINAL_STATUSES)
    row.update(call_id=cid, run_id=rid, agent=msg.get("to"),
               subject=_label(msg.get("subject")),
               run_status=status if status in known else None, busy=status in _BUSY if status in known else None)
    meta = run.get("worktree")
    try:
        call = msg.get("call")
        if (not isinstance(meta, dict) or not isinstance(call, dict) or call.get("worktree") is not True
                or not isinstance(meta.get("base_commit"), str) or not _OID.fullmatch(meta["base_commit"])):
            raise _Blocked()
        base_ref = worktrees.validate_base_ref(meta.get("base_ref"))
        path = registry.safe_path(root, f"projects/{project}/worktrees/{cid}/{rid}")
        if meta.get("path") != str(path):
            raise _Blocked()
        row.update(base_ref=base_ref, base_commit=meta["base_commit"])
        row["branch"] = _label(meta.get("branch"))
        if meta.get("status") == "removed":
            if path.exists():
                raise _Blocked()
            row["status"] = "removed"
            return _Tree(row)
        if not path.exists():
            row.update(status="missing", warnings=["目录已消失，检查挂载位置后刷新。"])
            return _Tree(row)
        source = _location(root, meta.get("repo_root"))
        cwd = _location(root, call.get("cwd"))
        relative = meta.get("rel_subdir", "")
        if (not isinstance(relative, str) or Path(relative).is_absolute() or source == path or not path.is_dir()
                or cwd != source / relative or not registry.safe_path(path, ".git").is_file()):
            raise _Blocked()
        if registration and source == registration.path:
            row["target_ref"] = registration.target
        return _Tree(row, path, source)
    except (OSError, ValueError):
        row["warnings"].append("工作树与本轮记录不符或路径不安全，已停止读取。")
        return _Tree(row)


def _external(root: Path, project: str, reg: _Registration) -> Iterator[_Tree]:
    try:
        repo = _Repository(root, reg.path, reg.path)
        raw = repo.read("worktree", "list", "--porcelain", "-z")
    except (_Unavailable, OSError, ValueError) as exc:
        row = _row("external", project, str(reg.path))
        if isinstance(exc, _Unavailable):
            row.update(status="stale", warnings=["暂时无法列出工作树，请稍后刷新。"])
        elif not reg.path.exists():
            row.update(status="missing", warnings=["登记目录已消失，请核对项目目录。"])
        else:
            row["warnings"].append("登记目录不是可安全读取的 Git 根，请检查仓库路径和配置。")
        yield _Tree(row)
        return
    for entry in raw.split(b"\0\0"):
        if not entry.startswith(b"worktree "):
            continue
        fields = entry.split(b"\0")
        raw_path = os.fsdecode(fields[0][9:])
        row = _row("external", project, raw_path)
        row["target_ref"] = reg.target
        try:
            path = _location(root, raw_path)
            # Do not expose any managed tree as external, even across projects.
            if path.is_relative_to(root / "projects"):
                parts = path.relative_to(root / "projects").parts
                if len(parts) > 1 and parts[1] == "worktrees":
                    continue
            if not path.exists():
                row.update(status="missing", warnings=["Git 登记的工作树目录已消失。"])
                yield _Tree(row)
                continue
            if any(field.startswith(b"locked") for field in fields):
                row["warnings"].append("Git 已锁定此工作树。")
            yield _Tree(row, path, reg.path)
        except (OSError, ValueError):
            row["warnings"].append("外部工作树超出允许范围或路径不安全。")
            yield _Tree(row)


class _OwnerCall(dict):
    """A discriminator which cannot be supplied by legacy JSON."""


def _calls(root: Path, call_id: str | None, issues: list[str]) -> Iterator[_Row]:
    # registry.read and schema.list_messages may initialize/migrate the workspace.
    # Read only registered inboxes, never create missing ones.
    try:
        agents = _json(root, "agents.json")
    except FileNotFoundError:
        return
    if not isinstance(agents, list):
        raise _Blocked()
    entries: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for agent in agents:
        aid = agent.get("id") if isinstance(agent, dict) else None
        if not isinstance(aid, str) or not registry._AGENT_ID_RE.fullmatch(aid):
            continue
        try:
            folder = registry.safe_path(root, f"inbox/{aid}")
            if call_id is None:
                names = [p.name for p in registry.inbox_entries(folder)]
            else:
                names = [call_id + ext for ext in (".json", ".collab2")
                         if registry.inbox_filename(call_id + ext) and (folder / (call_id + ext)).exists()]
            for name in names:
                entries[Path(name).stem].append((aid, name))
        except FileNotFoundError:
            continue
        except (ValueError, OSError):
            issues.append("部分收件箱不可读。")
    from collab import owner_store
    if owner_store.exists(root):
        from collab import owner_policy, owner_view
        try:
            local = owner_view.worktrees(root, call_id)
            seen = Counter(msg["id"] for msg in local)
            for msg in local:
                if msg["id"] in entries or seen[msg["id"]] > 1:
                    entries.pop(msg["id"], None)
                    issues.append("所有者工单与其他记录编号冲突，已停止读取对应工作树。")
                else:
                    yield _OwnerCall(msg)
        except owner_policy.ERRORS:
            issues.append("所有者工作树记录待核对。")
    for cid in sorted(entries):
        try:
            if cid in (".", "..") or len(entries[cid]) != 1:
                raise _Blocked()
            schema._check_id(cid)
            aid, filename = entries[cid][0]
            msg = _json(root, f"inbox/{aid}/{filename}")
            if not isinstance(msg, dict) or msg.get("id") != cid or msg.get("to") != aid:
                raise _Blocked()
            if msg.get("kind") == "call":
                yield msg
        except (OSError, ValueError, RecursionError):
            issues.append("部分记录损坏、重复或不可读，已跳过。")


def _candidates(root: Path, project: str | None, issues: list[str], *,
                kind: str | None = None, call_id: str | None = None,
                other_paths: dict[str, list[str]] | None = None) -> Iterator[_Tree]:
    try:
        data = _json(root, projects.FILENAME)
    except FileNotFoundError:
        data = {"projects": [{"id": projects.DEFAULT_ID}]}
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise _Blocked()
    registrations: dict[str, _Registration | None] = {}
    known = set()
    for item in data["projects"]:
        pid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(pid, str) or not projects._ID_RE.fullmatch(pid) or pid in known:
            raise _Blocked()
        known.add(pid)
        if project is not None and pid != project:
            continue
        try:
            registrations[pid] = _registration(root, pid, item.get("cwd"))
        except (OSError, ValueError, RecursionError):
            registrations[pid] = None
            issues.append(f"{pid} 的外部工作树登记无效，已停止读取外部目录。")
    if project is not None and project not in registrations:
        issues.append("指定项目未登记。")
        return
    if kind != "external":
        for msg in _calls(root, call_id, issues):
            pid = msg.get("project", projects.DEFAULT_ID)
            if not isinstance(pid, str) or pid not in known:
                continue
            runs = schema.get_call_runs(msg)
            duplicates = Counter(run["run_id"] for run in runs)
            if pid not in registrations:
                # Keep only canonical claims. A project filter must not hide
                # another project's use of this same local branch.
                if other_paths is not None:
                    for run in runs:
                        rid, meta = run["run_id"], run.get("worktree")
                        if (not isinstance(meta, dict) or meta.get("status") == "removed"
                                or duplicates[rid] != 1 or not schema.RUN_ID_RE.fullmatch(rid)):
                            continue
                        expected = root / "projects" / pid / "worktrees" / msg["id"] / rid
                        if meta.get("path") == str(expected) and isinstance(meta.get("repo_root"), str):
                            other_paths[meta["repo_root"]].append(str(expected))
                continue
            if msg.get("worktree") and not any(run.get("worktree") for run in runs):
                issues.append("历史工作树缺少明确的运行轮次，已跳过。")
            for run in runs:
                if "worktree" not in run:
                    continue
                rid = run["run_id"]
                if duplicates[rid] != 1 or not schema.RUN_ID_RE.fullmatch(rid):
                    issues.append("部分工作树的轮次重复或无效，已跳过。")
                    continue
                yield _managed(root, pid, msg, run, registrations[pid])
    if kind != "managed":
        for pid, reg in registrations.items():
            if reg and reg.external:
                yield from _external(root, pid, reg)


def _inspect(root: Path, tree: _Tree) -> tuple[_Repository, list[tuple[str, bytes]]]:
    row = tree.row
    if not tree.path or not tree.source:
        raise _Blocked()
    repo = _Repository(root, tree.path, tree.source)
    head, branch, files = _status(repo)
    if row["branch"] and row["branch"] != branch:
        row["warnings"].append("当前分支与创建时记录不同，已显示实测分支。")
    if (tree.path / ".gitmodules").exists():
        row["warnings"].append("此预览不包含子模块。")
    row.update(status="active", head_commit=head, branch=branch, dirty=bool(files),
               changed_files=len(files), untracked_count=sum(s == "??" for s, _ in files))
    shallow = (repo.common / "shallow").exists()
    if shallow:
        row["warnings"].append("浅克隆的提交历史不完整，无法可靠比较提交数。")
    if row["base_commit"] and not shallow:
        if not head:
            raise _Unavailable()
        row["ahead"], row["behind"] = repo.counts(row["base_commit"], head)
    if row["target_ref"] and head:
        ref = "refs/heads/" + row["target_ref"]
        try:
            oid = _decode(repo.read("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")).strip()
            if not _OID.fullmatch(oid):
                raise _Unavailable()
            row["target_commit"] = oid
            if not shallow:
                row["target_ahead"], row["target_behind"] = repo.counts(oid, head)
        except _Unavailable:
            row["warnings"].append("无法读取目标分支，请确认本地分支是否存在。")
    row["path"] = str(tree.path)
    return repo, files


def _scan(root: Path, project: str | None) -> _Row:
    issues: list[str] = []
    rows = []
    groups = defaultdict(list)
    sources = {}
    other_paths = defaultdict(list)
    for tree in _candidates(root, project, issues, other_paths=other_paths):
        row = tree.row
        if tree.path:
            try:
                repo, _ = _inspect(root, tree)
                if row["branch"]:
                    groups[(repo.common, row["branch"])].append(row)
                    sources[str(tree.source)] = sources[str(repo.common.parent)] = repo.common
            except _Unavailable:
                row.update(status="stale", path=None)
                row["warnings"].append("Git 读取超时、结果过大或提交不可用，请稍后刷新。")
            except (OSError, ValueError):
                row.update(status="blocked", path=None)
                row["warnings"].append("仓库绑定或配置不安全，已停止读取。")
        if row["branch"]:
            row["branch"] = runners._redact_text(row["branch"])
        row["scanned_at"] = time.time()
        rows.append(row)
    occupied = set()
    for source, common in sources.items():
        for raw_path in other_paths.get(source, ()):
            try:
                private, actual = _layout(root, _location(root, raw_path))
                if actual == common and private != actual:
                    occupied.add((common, _git_link(private / "HEAD", "ref: refs/heads/")))
            except (OSError, ValueError):
                continue
    for key, peers in groups.items():
        if key in occupied or len({item["path"] for item in peers}) > 1:
            for row in peers:
                row["conflict"] = True
                row["warnings"].append("同一仓库的多个工作树占用此分支。")
    return dict(trees=rows, pending=False, scanned_at=time.time(), issues=list(dict.fromkeys(issues)))


_cache: OrderedDict[tuple[Path, str | None], tuple[float, _Row]] = OrderedDict()
_pending: set[tuple[Path, str | None]] = set()
# At most one mark per active scan. An invalidated worker must never
# republish a scan started before a worktree transaction committed.
_invalidated: set[tuple[Path, str | None]] = set()
_lock = threading.Lock()
_detail_slots = threading.BoundedSemaphore(2)


def invalidate(root: Path) -> None:
    """Forget per-project and all-project views, including in-flight scans."""
    base = Path(root).resolve()
    with _lock:
        for key in list(_cache):
            if key[0] == base:
                del _cache[key]
        _invalidated.update(key for key in _pending if key[0] == base)


def _background(key: tuple[Path, str | None]) -> None:
    try:
        data = _scan(*key)
    except Exception:
        data = dict(trees=[], pending=False, scanned_at=time.time(), issues=["工作树扫描失败，请检查本地项目和收件箱。"])
    with _lock:
        if key in _invalidated:
            _invalidated.discard(key)
            _pending.discard(key)
            return
        _cache[key] = (time.monotonic(), data)
        _cache.move_to_end(key)
        if len(_cache) > _MAX_CACHE:
            _cache.popitem(last=False)
        _pending.discard(key)


def snapshot(root: Path, project: str | None = None, *, refresh: bool = False) -> _Row:
    """Nonblocking. Poll with refresh=False until pending becomes false."""
    if project is not None:
        projects._validate_project_id(project)
    key = (Path(root).resolve(), project)
    with _lock:
        stamp, data = _cache.get(key, (0.0, None))
        expired = not data or time.monotonic() - stamp > _CACHE_SECONDS
        pending = refresh or expired or key in _pending
        if pending and key not in _pending and len(_pending) < 2:
            _pending.add(key)
            threading.Thread(target=_background, args=(key,), name="collab-wt-scan", daemon=True).start()
    if data is None:
        return dict(trees=[], pending=True, scanned_at=None, issues=[])
    result = copy.deepcopy(data)
    result["pending"] = pending
    if pending:
        for row in result["trees"]:
            if row["status"] == "active":
                row.update(status="stale", path=None)
    return result


_PRIVATE_NAME = re.compile(
    r"^(?:\.env(?:\..*)?|\.netrc|\.git-credentials|\.npmrc|\.pypirc|id_(?:rsa|ed25519|dsa|ecdsa)"
    r"|(?:credentials?|secrets?)(?:\..*)?|.*\.(?:pem|key|p12|pfx|keystore))$", re.I,
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)", re.S)
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=all", "--no-renames")


def _previewable(root: Path, name: bytes) -> bool:
    try:
        rel = Path(name.decode("utf-8"))
        if (rel.is_absolute() or _PRIVATE_NAME.fullmatch(rel.name)
                or any(c.lower() in (".ssh", ".aws", ".gnupg", ".collab_peers") for c in rel.parts)):
            return False
        path = registry.safe_path(root, rel)
        if not path.exists():
            return True  # deletion
        st = path.lstat()
        return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= 8 * 1024 * 1024
    except (ValueError, OSError):
        return False


def _safe_name(raw: bytes) -> str:
    return runners._redact_text(_decode(raw)).replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")


def _preview(repo: _Repository, row: _Row, dirty: list[tuple[str, bytes]], limit: int) -> _Row:
    # Managed diffs include committed changes since this run started. External
    # trees have no recorded start. On unborn branches show staged + unstaged.
    start = row["base_commit"] or row["head_commit"]
    specs = [("--end-of-options", start)] if start else [("--cached",), ()]
    names = {}
    for spec in specs:
        raw = repo.read(*_DIFF, "--name-status", "-z", *spec, "--")
        values = iter(raw.split(b"\0"))
        for status, name in zip(values, values):
            names[name] = _decode(status)
    allowed = []
    total = 0
    omitted = max(0, len(names) - 1000)
    for name in islice(names, 1000):
        if total + len(name) + 1 > 65536 or not _previewable(repo.path, name):
            omitted += 1
            continue
        total += len(name) + 1
        allowed.append(name.decode("utf-8"))
    for status, name in dirty:
        names.setdefault(name, status)
    chunks = []
    clipped = False
    if allowed:
        for spec in specs:
            raw, overflow = repo.query([*_DIFF, *spec, "--", *allowed],
                                       limit=min(_MAX_READ, limit + 65536), clip=True)
            chunks.append(_decode(raw))
            clipped |= overflow
    cleaned = runners._redact_text(_PRIVATE_KEY.sub("***", "".join(chunks)))
    text, cut = runners._truncate_utf8_codepoints(cleaned, limit)
    if omitted:
        row["warnings"].append(f"{omitted} 个文件涉及敏感名称、不安全路径或大小限制，已省略内容。")
    pairs = list(islice(names.items(), 1000))
    # Occupancy conflicts require the complete aggregate, not a single-tree probe.
    row.pop("conflict")
    if row["branch"]:
        row["branch"] = runners._redact_text(row["branch"])
    if row["head_commit"] and _decode(repo.read("rev-parse", "--verify", "HEAD")).strip() != row["head_commit"]:
        raise _Unavailable()
    return dict(
        row, files=[{"path": _safe_name(p), "status": s} for p, s in pairs],
        untracked_files=[_safe_name(p) for p in islice((p for s, p in dirty if s == "??"), 1000)],
        files_truncated=len(names) > 1000, diff=text, truncated=clipped or cut or bool(omitted),
        scope="run" if row["base_commit"] else "head" if start else "unborn", scanned_at=time.time(),
    )


@contextmanager
def _preview_slot():
    if not _detail_slots.acquire(blocking=False):
        raise ValueError("工作树预览繁忙，请稍后重试。")
    try:
        yield
    finally:
        _detail_slots.release()


def _read_detail(root: Path, tree: _Tree, limit: int) -> _Row:
    if tree.row["status"] in ("missing", "removed"):
        raise ValueError("worktree 已移除或不存在")
    try:
        repo, dirty = _inspect(root, tree)
        return _preview(repo, tree.row, dirty, limit)
    except (OSError, ValueError, _Unavailable):
        raise ValueError("无法安全读取工作树差异，请刷新后重试。") from None


def detail(root: Path, project: str, tree_id: str, call_id: str | None = None,
           run_id: str | None = None) -> _Row:
    """Re-authorize against current records. Never accept a path or a caller-provided ref."""
    projects._validate_project_id(project)
    if not isinstance(tree_id, str) or not TREE_ID_RE.fullmatch(tree_id):
        raise ValueError("工作树标识无效。")
    kind = "external"
    if call_id is not None or run_id is not None:
        kind = "managed"
        schema._check_id(call_id)
        schema.validate_run_id(run_id)
        if call_id in (".", "..") or tree_id != _tree_id(kind, project, call_id, run_id):
            raise ValueError("工作树与指定轮次不符。")
    with _preview_slot():
        root = Path(root).resolve()
        try:
            match = next((tree for tree in _candidates(root, project, [], kind=kind, call_id=call_id)
                          if tree.row["id"] == tree_id), None)
        except (OSError, ValueError, RecursionError):
            match = None
        if not match:
            raise ValueError("找不到指定工作树，请刷新后重试。")
        return _read_detail(root, match, worktrees.DEFAULT_DIFF_MAX_BYTES)
