"""Create, inspect, and remove the Git worktrees owned by call runs."""

from __future__ import annotations

import re
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from collab import projects, registry, schema

WORKTREE_REF_RE = re.compile(r"^[A-Za-z0-9._/@^~-]+$")
GIT_TIMEOUT_SEC = 15.0
DEFAULT_DIFF_MAX_BYTES = 65536


def validate_base_ref(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        ref = value.strip()
        if (
            1 <= len(ref) <= 120
            and WORKTREE_REF_RE.fullmatch(ref)
            and not ref.startswith("-")
            and not ref.endswith((".lock", "/"))
            and all(part not in ref for part in ("..", "//", "@{"))
        ):
            return ref
    raise ValueError("无效的 worktree_base Git 引用")


def _run_git(cwd: Path, args: list[str], *, timeout: float = GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Git 操作超时（{timeout:g}s）") from None


def _git_output(result: subprocess.CompletedProcess[str], action: str) -> str:
    if result.returncode:
        from collab.runners import _redact_text

        detail = _redact_text(result.stderr).strip()
        raise RuntimeError(f"{action}失败：{detail or result.returncode}")
    return result.stdout


def resolve_git_context(cwd: Path, *, base_ref: str | None = None) -> dict[str, Any]:
    target_ref = validate_base_ref(base_ref) or "HEAD"
    result = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if result.returncode:
        raise ValueError("启用 --worktree 时，cwd 必须位于 Git 仓库内")
    repo_root = Path(result.stdout.rstrip("\n")).resolve()
    try:
        rel_subdir = cwd.resolve().relative_to(repo_root)
    except ValueError:
        raise ValueError("启用 --worktree 时，cwd 必须位于 Git 仓库内") from None
    result = _run_git(repo_root, ["rev-parse", "--verify", "--end-of-options", f"{target_ref}^{{commit}}"])
    if result.returncode:
        raise ValueError(f"无法解析 Git 基准提交：{target_ref}（请先至少完成一次 commit 或指定有效的 --worktree-base）")
    return {
        "repo_root": str(repo_root),
        "rel_subdir": "" if rel_subdir == Path(".") else str(rel_subdir),
        "base_ref": target_ref,
        "base_commit": result.stdout.strip(),
    }


def worktree_base_dir(root: Path, project_id: str) -> Path:
    return registry.safe_path(root, f"projects/{project_id}/worktrees")


def create_worktree(
    root: Path, project_id: str, message_id: str, run_id: str, source_cwd: Path, *, base_ref: str | None = None,
) -> dict[str, Any]:
    info = resolve_git_context(source_cwd, base_ref=base_ref)
    wt_path = registry.safe_path(root, f"projects/{project_id}/worktrees/{message_id}/{run_id}").absolute()
    if wt_path.exists():
        raise ValueError("worktree 目标路径已存在")
    with registry.directory_fd(wt_path.parent, create=True):
        pass

    msg_short = re.sub(r"[^a-z0-9]", "", message_id.lower())[-8:] or "call"
    run_short = re.sub(r"[^a-z0-9]", "", run_id.lower())[-8:] or "run"
    branch = f"collab/{msg_short}-{run_short}"
    try:
        _git_output(
            _run_git(Path(info["repo_root"]), ["worktree", "add", "-b", branch, "--", str(wt_path), info["base_commit"]]),
            "创建 worktree",
        )
    except (OSError, RuntimeError):
        with suppress(OSError):
            wt_path.rmdir()
        raise

    wt_path = wt_path.resolve()
    effective_cwd = wt_path / info["rel_subdir"]
    if effective_cwd.is_dir():
        effective_cwd = effective_cwd.resolve()
    if not effective_cwd.is_dir() or not effective_cwd.is_relative_to(wt_path):
        effective_cwd = wt_path
    return {
        **info,
        "path": str(wt_path),
        "effective_cwd": str(effective_cwd),
        "branch": branch,
        "head_commit": info["base_commit"],
        "dirty": False,
        "changed_files": 0,
        "commits_ahead": 0,
        "status": "active",
    }


def inspect_worktree(meta: dict[str, Any]) -> dict[str, Any]:
    wt_path = Path(meta["path"])
    if not wt_path.is_dir():
        return dict(meta, status="removed" if meta.get("status") == "removed" else "missing")

    status = _git_output(_run_git(wt_path, ["--no-optional-locks", "status", "--porcelain=v1", "--"]), "读取 worktree 状态")
    head = _git_output(_run_git(wt_path, ["rev-parse", "--verify", "--end-of-options", "HEAD"]), "读取 worktree HEAD")
    rev_range = f"{meta['base_commit']}..HEAD"
    ahead = _git_output(_run_git(wt_path, ["rev-list", "--count", "--end-of-options", rev_range, "--"]), "计算未合并提交数")
    changed_files = sum(bool(line) for line in status.splitlines())
    return dict(
        meta, head_commit=head.strip(), dirty=changed_files > 0, changed_files=changed_files,
        commits_ahead=int(ahead), status="active",
    )


def _target_worktree(
    message: dict[str, Any], run_id: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if message.get("kind") != "call":
        raise ValueError("只有工单可以关联 worktree")
    runs = schema.get_call_runs(message)
    if run_id is None:
        for run in reversed(runs):
            if isinstance(run.get("worktree"), dict):
                return run, run["worktree"]
    else:
        run = schema.get_run_record(message, run_id)
        if run is not None and isinstance(run.get("worktree"), dict):
            return run, run["worktree"]

    latest = schema.get_run_record(message)
    latest_id = latest["run_id"] if latest is not None else message.get("active_run_id")
    meta = message.get("worktree")
    if isinstance(meta, dict) and (run_id is None or run_id == latest_id):
        if not any(isinstance(run.get("worktree"), dict) and run["worktree"].get("path") == meta.get("path") for run in runs):
            return latest, meta
    raise ValueError("找不到指定轮次的 worktree")


def _checked_path(directory: Path, meta: dict[str, Any]) -> Path:
    path = Path(meta["path"])
    if not path.is_relative_to(directory) or path == directory:
        raise ValueError("worktree 路径必须位于指定的项目目录内")
    path = registry.safe_path(directory, path.relative_to(directory))
    if directory not in path.resolve().parents:
        raise ValueError("worktree 路径必须位于指定的项目目录内")
    return path


def _worktree_summary(message: dict[str, Any], run: dict[str, Any] | None, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "call_id": message["id"],
        "run_id": run["run_id"] if run is not None else message.get("active_run_id"),
        "branch": meta["branch"],
        "path": meta["path"],
    }


def diff_worktree(
    root: Path, message_id: str, *, run_id: str | None = None, max_bytes: int = DEFAULT_DIFF_MAX_BYTES,
) -> dict[str, Any]:
    from collab import workbench_trees

    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
        raise ValueError("max_bytes 必须是非负整数")
    _, message = schema.find_message(root, message_id)
    run, meta = _target_worktree(message, run_id)
    if (run is None or run.get("worktree") != meta or message.get("id") != message_id
            or not isinstance(meta.get("path"), str) or not isinstance(meta.get("branch"), str)
            or sum(r["run_id"] == run["run_id"] for r in schema.get_call_runs(message)) != 1):
        raise ValueError("worktree 与指定轮次不符")
    schema.validate_run_id(run["run_id"])
    project = projects._validate_project_id(message.get("project", projects.DEFAULT_ID))
    _checked_path(worktree_base_dir(root.resolve(), project), meta)
    # Share the read-only policy with the workbench. In particular, a path
    # inside projects/ is insufficient to prove ownership by this exact run.
    tree = workbench_trees._managed(root.resolve(), project, message, run, None)
    with workbench_trees._preview_slot():
        info = workbench_trees._read_detail(root.resolve(), tree, max_bytes)
    return {
        **_worktree_summary(message, run, meta),
        **{key: info[key] for key in ("branch", "base_ref", "base_commit", "head_commit", "dirty", "changed_files",
                                      "untracked_files", "diff", "truncated")},
        "commits_ahead": info["ahead"],
    }


def list_worktrees(root: Path, *, project: str | None = None) -> list[dict[str, Any]]:
    result = []
    for message in schema.list_messages(root, kind="call", project=project):
        project_id = projects.project_of(message)
        for row in schema.get_call_runs(message) or [message]:
            meta = row.get("worktree")
            if not isinstance(meta, dict):
                continue
            _checked_path(worktree_base_dir(root.resolve(), project_id), meta)
            meta = inspect_worktree(meta)
            result.append({
                **_worktree_summary(message, row if row is not message else None, meta),
                "project": project_id,
                "subject": message["subject"],
                "call_status": message.get("status"),
                **{key: meta[key] for key in ("base_ref", "status", "dirty", "changed_files", "commits_ahead")},
            })
    return result


def _branch_exists(repo_root: Path, branch: str) -> bool:
    result = _run_git(repo_root, ["show-ref", "--verify", "--quiet", "--", f"refs/heads/{branch}"])
    if result.returncode == 1:
        return False
    _git_output(result, "查找 worktree 分支")
    return True


def cleanup_worktree(
    root: Path, message_id: str, *, run_id: str | None = None, delete_branch: bool = False, force: bool = False,
) -> dict[str, Any]:
    from collab import runners

    path, _ = schema.find_message(root, message_id)
    with runners._locked_message(path, root=root) as message:
        run, meta = _target_worktree(message, run_id)
        if (run if run is not None else message).get("status") in ("starting", "running", "cancelling"):
            raise ValueError("运行中的工单不能清理 worktree")
        wt_path = _checked_path(worktree_base_dir(root.resolve(), projects.project_of(message)), meta)
        meta = inspect_worktree(meta)
        repo_root = Path(meta["repo_root"])
        branch = meta["branch"]
        if meta["status"] == "active" and not force and meta["dirty"]:
            raise ValueError("worktree 存在未提交改动，请先检查/提交或加 --force 强制清理")
        if delete_branch and not force and meta["commits_ahead"] > 0 and _branch_exists(repo_root, branch):
            merged = _run_git(repo_root, ["merge-base", "--is-ancestor", "--", meta["head_commit"], "HEAD"])
            if merged.returncode:
                raise ValueError("分支仍有未合并提交，请先合并或加 --force 强制删除分支")
        if wt_path.exists():
            flags = ["--force"] if force else []
            result = _run_git(repo_root, ["worktree", "remove", *flags, "--", str(wt_path)])
        else:
            result = _run_git(repo_root, ["worktree", "prune"])
        _git_output(result, "清理 worktree")

        branch_deleted = False
        try:
            if delete_branch:
                result = _run_git(repo_root, ["branch", "-D" if force else "-d", "--", branch])
                if result.returncode == 0:
                    branch_deleted = True
                elif _branch_exists(repo_root, branch):
                    _git_output(result, "删除 worktree 分支")
        finally:
            meta.update(status="removed", dirty=False)
            meta.setdefault("removed_at", schema.now_iso())
            if run is not None:
                run["worktree"] = meta
            current = message.get("worktree")
            if isinstance(current, dict) and current.get("path") == meta["path"]:
                message["worktree"] = meta
            schema.write_message(path, message)
    return {**_worktree_summary(message, run, meta), "status": "removed", "branch_deleted": branch_deleted}
