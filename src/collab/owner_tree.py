"""Pinned local project inputs and an explicitly approved, single-use worktree.

Only the local owner coordinator may call apply, after confirming both the bound
inputs and the delivery. The input digest is a consistency check, not a grant.
"""
from __future__ import annotations

import hmac
import os
import re
import signal
import stat
import subprocess
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from collab import peer_guard, peer_project, projects, registry, runners, schema
from collab import workbench_trees as trees
from collab.peer_model import digest, exact, require

_SENSITIVE = re.compile(
    r"(^|[./_-])(?:pass(?:words?|phrase|wd)|credentials?|tokens?|secrets?|auth|oauth|cookies?|keychain|"
    r"keystore|(?:api|private)[_-]?key|id_(?:rsa|dsa|ecdsa|ed25519)|service[_-]?account)([./_-]|$)", re.I,
)
_TIMEOUT = 30.0
_NOFOLLOW = os.O_NOFOLLOW | os.O_NONBLOCK


def _selection(paths):
    exact(paths, "files writable tests")
    result = {}
    for key, maximum in (("files", peer_project.MAX_FILES), ("writable", peer_project.MAX_WRITE),
                         ("tests", peer_project.MAX_TESTS)):
        names = paths[key]
        require(isinstance(names, list) and len(names) <= maximum and
                all(isinstance(n, str) and len(n) <= 180 for n in names), "项目文件选择格式或数量不符。")
        result[key] = sorted(names)
    all_names = result["files"] + result["tests"] + result["writable"]
    require(len(all_names) == len(set(all_names)), "只读文件、测试与可改路径不能重复或重叠。")
    require(not any(_SENSITIVE.search(n) for n in all_names), "请选择不含敏感信息的路径。")
    # Validate all paths and entry points before asking Git for any content.
    peer_project.build("x", "x", dict.fromkeys(result["files"], ""), result["writable"],
                       dict.fromkeys(result["tests"], "x"))
    return result


def _project(root, project):
    projects._validate_project_id(project)
    path = registry.safe_path(root, projects.FILENAME)
    data = peer_project._load(trees._read(path, registration=True))
    require(isinstance(data, dict) and isinstance(data.get("projects"), list))
    rows = [r for r in data["projects"] if isinstance(r, dict) and r.get("id") == project]
    require(len(rows) == 1 and rows[0].get("archived", False) is False, "项目未登记、重复或已归档。")
    source = trees._location(root, rows[0].get("cwd"))
    storage = root / "projects" / project / "worktrees"
    peer_guard.inspect(str(source) + "/", "项目目录")
    require(source.is_dir() and source.stat().st_uid == os.geteuid()
            and not storage.is_relative_to(source) and not source.is_relative_to(storage),
            "项目目录与协作根或工作树目录冲突。")
    return trees._Repository(root, source, source)


def _head(repo):
    value = repo.read("rev-parse", "--verify", "--end-of-options", "HEAD^{commit}").strip().decode("ascii")
    require(trees._OID.fullmatch(value), "项目缺少有效的 HEAD 提交。")
    return value


def _signature(root, project, repo, base, bundle):
    # Bind repository identity as well as the absolute locations, including
    # relocation/replacement with a second repository at the very same commit.
    identity = []
    for path in (root, repo.path, repo.private, repo.common):
        st = path.stat()
        identity.append([str(path), st.st_dev, st.st_ino])
    return digest(peer_project._json(["local-owner-tree-v1", project, identity, base, bundle]))


def _directory(repo, oid, selected):
    """Read a single tree object. Never open paths in the user's dirty checkout."""
    entries = {}
    for line in repo.read("ls-tree", "-z", "--full-tree", oid, "--").split(b"\0"):
        if not line:
            continue
        attrs, name = line.split(b"\t", 1)
        key = unicodedata.normalize("NFC", os.fsdecode(name)).casefold()
        if key not in selected:
            continue
        mode, kind, child = attrs.decode("ascii").split()
        require(trees._OID.fullmatch(child))
        # Don't interpret a case alias or a colliding entry as a new path.
        entries[key] = None if key in entries else (name, mode, kind, child)
    return entries


def _blob(repo, base, name, *, optional, cache, selected):
    oid = base
    parts = name.split("/")
    for i, part in enumerate(parts):
        if oid not in cache:
            cache[oid] = _directory(repo, oid, selected)
        children = cache[oid]
        key = part.casefold()
        if key not in children:
            require(optional, "只读源文件或测试在 HEAD 中不存在。")
            return None
        entry = children[key]
        require(entry and entry[0] == part.encode(), "所选路径存在大小写、规范化或同名冲突。")
        _, mode, kind, oid = entry
        if i + 1 < len(parts):
            require((mode, kind) == ("040000", "tree"), "路径上有文件、链接或子模块。")
        else:
            require(mode in ("100644", "100755") and kind == "blob", "只允许普通文本文件。")
    raw, _ = repo.query(["cat-file", "blob", oid], limit=peer_project.FILE_BYTES)
    return raw.decode("utf-8")


def prepare(root: Path, project: str, paths: dict) -> dict:
    """Select exactly the approved UTF-8 blobs from the registered project's HEAD."""
    try:
        root = Path(root).resolve(strict=True)
        selection = _selection(paths)
        repo = _project(root, project)
        base = _head(repo)
        files, tests, cache = {}, {}, {}
        selected = {part.casefold() for names in selection.values() for name in names for part in name.split("/")}
        for group in ("files", "writable", "tests"):
            for name in selection[group]:
                text = _blob(repo, base, name, optional=group == "writable", cache=cache, selected=selected)
                if text is not None:
                    (tests if group == "tests" else files)[name] = text
        bundle = dict(files=files, writable=selection["writable"], tests=tests)
        # The caller must call build again with its real prompt and criteria.
        peer_project.build("x", "x", **bundle)
        require(_head(repo) == base, "项目 HEAD 已变化，请重新确认。")
        return dict(bundle=bundle, base=base, signature=_signature(root, project, repo, base, bundle))
    except peer_guard.SensitiveContent:
        raise ValueError("项目路径或内容可能包含凭据，请移除后再确认。") from None
    except (OSError, ValueError, RuntimeError, TypeError):
        raise ValueError("无法准备项目，请检查登记目录、HEAD、路径、文本大小、敏感内容及 Git 配置。") from None


class _InputChanged(ValueError):
    """The selected payload no longer matches the approval."""


class _Reserved(ValueError):
    """A previous attempt owns this run. It is never safe to replay automatically."""


def _branch(project, call_id, run_id):
    value = peer_project._json([project, call_id, run_id])
    return "collab/owner-" + digest(value)[:24]


def _check_admin(repo, branch):
    # Ref or reflog directories must not redirect a new branch outside Git.
    require(not registry.safe_path(repo.common, "reftable").exists())
    for prefix in ("refs/heads", "logs/refs/heads"):
        target = registry.safe_path(repo.common, prefix + "/" + branch)
        if target.exists() or registry.safe_path(repo.common, prefix + "/" + branch + ".lock").exists():
            raise _Reserved("该轮次的分支已存在，请核对后再决定下一步。")
    for location in ("refs", "refs/heads", "refs/heads/collab", "logs", "logs/refs", "logs/refs/heads",
                     "logs/refs/heads/collab", "worktrees"):
        folder = registry.safe_path(repo.common, location)
        if folder.exists():
            st = folder.stat()
            require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid())


def _git_write(repo, *args):
    """Only three fixed local operations. Checkout never targets the source directory."""
    # Verify that config and Git admin links have not changed since preflight.
    repo.read("rev-parse", "--git-dir")
    env = {
        "PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
        "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(repo.path.parent),
    }
    settings = (
        "core.hooksPath=" + os.devnull, "core.fsmonitor=false", "core.untrackedCache=false",
        "core.attributesFile=" + os.devnull, "core.excludesFile=" + os.devnull, "core.autocrlf=false",
        "core.protectHFS=true", "core.protectNTFS=true", "core.sparseCheckout=false", "core.splitIndex=false",
        "index.sparse=false", "submodule.recurse=false", "checkout.workers=1", "branch.autoSetupMerge=false",
        "worktree.useRelativePaths=false", "gc.auto=0", "maintenance.auto=false",
    )
    command = ["git", "--no-replace-objects", "--literal-pathspecs", "--no-pager"]
    for setting in settings:
        command.extend(("-c", setting))
    with subprocess.Popen(
        [*command, *args], cwd=repo.path, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    ) as process:
        try:
            require(process.wait(timeout=_TIMEOUT) == 0)
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


@contextmanager
def _claim(root, parts, evidence):
    """An exclusive marker survives interrupted writes, even if Git failed before linking."""
    rid = parts[-1]
    with runners._walk_dir_fd(root, parts[:-1], create=True) as parent:
        try:
            os.lstat(rid, dir_fd=parent)
        except FileNotFoundError:
            pass
        else:
            raise _Reserved("该轮次的目标已存在，未覆盖任何文件。请核对已有工作树。")
        try:
            marker = os.open(f".owner-{rid}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                             0o600, dir_fd=parent)
        except FileExistsError:
            raise _Reserved("该轮次已有创建记录，请先核对，禁止重复写入。") from None
        with os.fdopen(marker, "wb") as log:
            def record(stage, **extra):
                log.write(peer_project._json(dict(stage=stage, at=schema.now_iso(), **extra)) + b"\n")
                log.flush()
                os.fsync(log.fileno())

            try:
                record("reserved", **evidence)
                os.mkdir(rid, 0o700, dir_fd=parent)
                fd = os.open(rid, os.O_DIRECTORY | os.O_RDONLY | _NOFOLLOW, dir_fd=parent)
                try:
                    yield fd, record
                    record("complete")
                finally:
                    os.close(fd)
            except Exception:
                try:
                    record("failed")
                except OSError:
                    pass
                raise _Reserved("本轮创建或写入未完成，已保留记录。请检查工作树和分支，勿重复执行。") from None


@contextmanager
def _parent(tree_fd, name, *, create=False):
    # Work only beneath the exact fresh directory, even if its pathname moves.
    fd = os.dup(tree_fd)
    try:
        *dirs, leaf = name.split("/")
        for part in dirs:
            try:
                child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | _NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            require(os.fstat(fd).st_uid == os.geteuid())
        yield fd, leaf
    finally:
        os.close(fd)


def _match(folder, leaf, expected):
    if expected is None:
        try:
            os.lstat(leaf, dir_fd=folder)
        except FileNotFoundError:
            return None
        raise ValueError("新增文件位置已被占用。")
    fd = os.open(leaf, os.O_RDONLY | _NOFOLLOW, dir_fd=folder)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1)
        require(stream.read(peer_project.FILE_BYTES + 1) == expected.encode("utf-8"))
        return st


def _verify_files(tree_fd, task, files):
    expected = {**dict.fromkeys(task["writable"]), **files, **task["tests"]}
    for name, body in expected.items():
        try:
            with _parent(tree_fd, name) as (folder, leaf):
                _match(folder, leaf, body)
        except FileNotFoundError:
            if body is not None:
                raise


def _write(tree_fd, name, before, after):
    with _parent(tree_fd, name, create=before is None) as (folder, leaf):
        st = _match(folder, leaf, before)
        if after is None:
            require(st and os.path.samestat(os.lstat(leaf, dir_fd=folder), st))
            os.unlink(leaf, dir_fd=folder)
            return
        # An addition must never replace any object. An update first writes
        # an independent complete file, then replaces the checked original.
        tmp = ".collab-owner-" + os.urandom(16).hex() if st else leaf
        mode = 0o700 if st and st.st_mode & 0o111 else 0o600
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, mode, dir_fd=folder)
        with os.fdopen(fd, "wb") as stream:
            stream.write(after.encode("utf-8"))
            stream.flush()
            os.fsync(fd)
        if st:
            require(os.path.samestat(os.lstat(leaf, dir_fd=folder), st))
            os.replace(tmp, leaf, src_dir_fd=folder, dst_dir_fd=folder)


def _linked(root, source, parts, tree_fd, branch, base):
    path = registry.safe_path(root, Path(*parts))
    require(os.path.samestat(path.lstat(), os.fstat(tree_fd)))
    repo = trees._Repository(root, path, source.path)
    require(repo.common == source.common and repo.private != repo.common)
    require(trees._git_link(repo.private / "HEAD") == "ref: refs/heads/" + branch and _head(repo) == base)
    return repo


def apply(root: Path, project: str, call_id: str, run_id: str, paths: dict, signature: str, changes: dict) -> dict:
    """Publish an authorized local delivery into a new WT. Never check out, merge or clean the original."""
    try:
        root = Path(root).resolve(strict=True)
        schema._check_id(call_id)
        schema.validate_run_id(run_id)
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", call_id) and ".." not in call_id)
        require(isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature))
        require(isinstance(changes, dict) and 1 <= len(changes) <= peer_project.MAX_WRITE)
        changes = changes.copy()
        prepared = prepare(root, project, paths)
        if not hmac.compare_digest(signature, prepared["signature"]):
            raise _InputChanged("项目目录、HEAD 或所选内容已变化，未写入。请重新确认。")
        task, base = prepared["bundle"], prepared["base"]
        updated = peer_project.updated(task, changes)
        require(all(task["files"].get(name) != content for name, content in changes.items()))
        source = _project(root, project)
        require(_head(source) == base and hmac.compare_digest(
            _signature(root, project, source, base, task), signature))
        parts = ("projects", project, "worktrees", call_id, run_id)
        path = registry.safe_path(root, Path(*parts))
        branch = _branch(project, call_id, run_id)
        _check_admin(source, branch)
        evidence = dict(v=1, project=project, call_id=call_id, run_id=run_id, base=base, branch=branch,
                        signature=signature, changes=digest(peer_project._json(changes)))
        with _claim(root, parts, evidence) as (tree_fd, record):
            require(os.path.samestat(path.lstat(), os.fstat(tree_fd)) and not os.listdir(tree_fd))
            source = _project(root, project)
            require(_head(source) == base and hmac.compare_digest(
                _signature(root, project, source, base, task), signature))
            _check_admin(source, branch)
            # Link first and verify the new admin directory. Do not allow Git
            # to reset or checkout either an existing destination or the source.
            _git_write(source, "worktree", "add", "--no-checkout", "-b", branch, "--", str(path), base)
            record("linked")
            repo = _linked(root, source, parts, tree_fd, branch, base)
            require(os.listdir(tree_fd) == [".git"])
            _git_write(repo, "read-tree", base)
            repo = _linked(root, source, parts, tree_fd, branch, base)
            _git_write(repo, "checkout-index", "--all", "--index")
            record("checked_out")
            repo = _linked(root, source, parts, tree_fd, branch, base)
            _verify_files(tree_fd, task, task["files"])
            require(not trees._status(repo)[2])
            record("writing")
            for name in sorted(changes):
                _write(tree_fd, name, task["files"].get(name), changes[name])
            _verify_files(tree_fd, task, updated)
            repo = _linked(root, source, parts, tree_fd, branch, base)
            head, actual_branch, files = trees._status(repo)
            require(head == base and actual_branch == branch)
            require({n.decode("utf-8") for _, n in files} == set(changes))
            return dict(repo_root=str(source.path), rel_subdir="", base_ref="HEAD", base_commit=base,
                        path=str(path), effective_cwd=str(path), branch=branch, head_commit=head, dirty=True,
                        changed_files=len(files), commits_ahead=0, status="active")
    except (_Reserved, _InputChanged):
        raise
    except (OSError, ValueError, RuntimeError, TypeError):
        raise ValueError("未通过项目、基线或改动校验。请核对本轮授权和项目状态。") from None
