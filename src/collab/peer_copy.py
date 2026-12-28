"""对端任务的独立副本落盘与统一 diff（仅本机，不执行、不合入）。

materialize() 在已存在的私有 ``.collab_peers`` 目录下新建
``copies/run_<32 位十六进制>/before`` 与 ``/after``，分别保存输入快照和处理后的完整文本文件；
diff_text() 为两组快照生成 ``a/<name>``、``b/<name>`` 前缀的统一 diff。
两者都把来件视为不可信输入，只接受平面文件名与 UTF-8 文本，不与其他 peer 模块耦合。
"""

from __future__ import annotations

import difflib
import os
import re
import stat
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

# 平面文件名：ASCII 字母或数字开头，总长 1..64，禁止路径分隔符和前导点。
_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", re.ASCII)
# 运行号：固定 run_ 前缀加 32 位小写十六进制，同时直接用作目录名。
_RUN_RE = re.compile(r"run_[0-9a-f]{32}", re.ASCII)
# 保留名（大小写不敏感），留给上层清单使用，来件不得占用。
RESERVED_NAMES = frozenset({"manifest.json"})
# base 目录必须叫这个名字。
BASE_NAME = ".collab_peers"
COPIES_DIR = "copies"
BEFORE_DIR = "before"
AFTER_DIR = "after"
# 落盘权限：目录仅属主可访问，文件仅属主可读写。
DIR_MODE = 0o700
FILE_MODE = 0o600
# 单侧文件数、单文件字节数、单侧总字节数上限，防止来件耗尽磁盘或内存。
MAX_FILES = 256
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
# diff_text 输出上限（按 UTF-8 字节计，含截断标记）。
MAX_DIFF_BYTES = 96 * 1024
# 统一 diff 的“末尾未换行”标记行。
NO_NEWLINE = "\\ No newline at end of file\n"
# 输出超限时追加的截断标记；截断后的 diff 仅供展示，不可直接应用。
DIFF_TRUNCATED = "... [diff truncated at %d bytes]\n" % MAX_DIFF_BYTES

# 打开标志：不跟随符号链接，子进程不继承。
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


class PeerCopyError(ValueError):
    """输入不合法、目录不安全或落盘失败。"""


class DuplicateRunError(PeerCopyError):
    """同一运行号的副本目录已存在（含被符号链接等占位）。"""


def _require_posix() -> None:
    """确认平台支持 dir_fd 与 O_NOFOLLOW / O_DIRECTORY，否则拒绝落盘。"""
    if not (_O_NOFOLLOW and _O_DIRECTORY):
        raise PeerCopyError("当前平台不支持 O_NOFOLLOW / O_DIRECTORY")
    for func in (os.open, os.mkdir, os.unlink, os.rmdir):
        if func not in os.supports_dir_fd:
            raise PeerCopyError("当前平台不支持 dir_fd")


def _check_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or not _RUN_RE.fullmatch(run_id):
        raise PeerCopyError("run_id 必须是 run_ 加 32 位小写十六进制")
    return run_id


def _check_name(name: object) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise PeerCopyError("文件名不合法：%r" % (name,))
    if name.lower() in RESERVED_NAMES:
        raise PeerCopyError("文件名是保留名：%r" % (name,))
    return name


def _check_files(label: str, files: object) -> Dict[str, bytes]:
    """校验单侧快照并复制为普通 dict，之后调用方再改动原对象也不影响结果。"""
    if not isinstance(files, Mapping):
        raise PeerCopyError("%s 必须是 dict[str, bytes]" % label)
    items = list(files.items())
    if len(items) > MAX_FILES:
        raise PeerCopyError("%s 文件数超过 %d" % (label, MAX_FILES))
    out: Dict[str, bytes] = {}
    total = 0
    for name, data in items:
        _check_name(name)
        if not isinstance(data, (bytes, bytearray)):
            raise PeerCopyError("%s/%s 内容必须是 bytes" % (label, name))
        data = bytes(data)
        if len(data) > MAX_FILE_BYTES:
            raise PeerCopyError("%s/%s 超过单文件上限 %d 字节" % (label, name, MAX_FILE_BYTES))
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise PeerCopyError("%s 总大小超过 %d 字节" % (label, MAX_TOTAL_BYTES))
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PeerCopyError("%s/%s 不是合法 UTF-8 文本" % (label, name)) from exc
        if "\x00" in text:
            raise PeerCopyError("%s/%s 含 NUL，不是文本文件" % (label, name))
        out[name] = data
    return out


def _check_case_collisions(*sides: Dict[str, bytes]) -> None:
    """同侧及跨侧都不允许仅大小写不同的文件名，避免大小写不敏感文件系统上互相覆盖或误配对。"""
    seen: Dict[str, str] = {}
    for side in sides:
        for name in side:
            prev = seen.setdefault(name.lower(), name)
            if prev != name:
                raise PeerCopyError("文件名大小写碰撞：%r 与 %r" % (prev, name))


def _check_private_dir(st: os.stat_result, label: str) -> None:
    """目录必须是真实目录、属于当前用户、且组和其他人无任何权限。"""
    if not stat.S_ISDIR(st.st_mode):
        raise PeerCopyError("%s 不是目录" % label)
    if st.st_uid != os.geteuid():
        raise PeerCopyError("%s 不属于当前用户" % label)
    if st.st_mode & 0o077:
        raise PeerCopyError("%s 权限过宽，必须是私有目录" % label)


def _open_child_dir(parent_fd: int, name: str) -> int:
    """以 dir_fd 相对方式打开子目录，拒绝符号链接与非目录。"""
    try:
        fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=parent_fd)
    except OSError as exc:
        raise PeerCopyError("%s 不是可安全打开的真实目录" % name) from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise PeerCopyError("%s 不是目录" % name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_base(base: Path) -> int:
    """打开 base 并确认它是已存在的私有 .collab_peers 真实目录（不跟随末级符号链接）。"""
    if base.name != BASE_NAME:
        raise PeerCopyError("base 目录名必须是 %s" % BASE_NAME)
    try:
        st = os.lstat(base)
    except FileNotFoundError as exc:
        raise PeerCopyError("base 目录不存在") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PeerCopyError("base 不能是符号链接")
    _check_private_dir(st, "base")
    try:
        fd = os.open(base, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        raise PeerCopyError("base 无法安全打开") from exc
    try:
        fst = os.fstat(fd)
        # lstat 与打开之间若被替换，inode 会不一致。
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise PeerCopyError("base 在检查期间被替换")
        _check_private_dir(fst, "base")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_copies(base_fd: int) -> int:
    """打开或新建 copies 容器目录；已存在时必须是私有真实目录。copies 是共享容器，出错也不删除。"""
    created = False
    try:
        os.mkdir(COPIES_DIR, DIR_MODE, dir_fd=base_fd)
        created = True
    except FileExistsError:
        pass
    fd = _open_child_dir(base_fd, COPIES_DIR)
    try:
        if created:
            os.fchmod(fd, DIR_MODE)
        _check_private_dir(os.fstat(fd), COPIES_DIR)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_all(fd: int, data: bytes) -> None:
    """循环写满全部字节，处理 os.write 的部分写入。"""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _quiet(func, *args, **kwargs) -> None:
    """清理阶段忽略 OSError：残留的外来内容宁可保留，也不越权删除。"""
    try:
        func(*args, **kwargs)
    except OSError:
        pass


def _write_file(dir_fd: int, name: str, data: bytes) -> None:
    """O_EXCL 新建文件并写入；本函数创建的文件若写入失败会自行删除。"""
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
        FILE_MODE,
        dir_fd=dir_fd,
    )
    try:
        try:
            # 显式设置，避免 umask 影响最终权限。
            os.fchmod(fd, FILE_MODE)
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        _quiet(os.unlink, name, dir_fd=dir_fd)
        raise


def _cleanup_run(
    copies_fd: int,
    run_id: str,
    run_fd: Optional[int],
    created: List[Tuple[str, List[str]]],
) -> None:
    """只删除本次调用创建的文件和目录；遇到外来内容时 rmdir 失败即保留现场。"""
    if run_fd is not None:
        for sub, names in reversed(created):
            try:
                sub_fd = _open_child_dir(run_fd, sub)
            except PeerCopyError:
                continue
            try:
                for name in names:
                    _quiet(os.unlink, name, dir_fd=sub_fd)
            finally:
                os.close(sub_fd)
            _quiet(os.rmdir, sub, dir_fd=run_fd)
    _quiet(os.rmdir, run_id, dir_fd=copies_fd)


def _write_run(copies_fd: int, run_id: str, before: Dict[str, bytes], after: Dict[str, bytes]) -> None:
    """独占创建运行目录（重复即拒绝），写入 before/after 两侧快照；失败时只回收己方内容。"""
    try:
        os.mkdir(run_id, DIR_MODE, dir_fd=copies_fd)
    except FileExistsError as exc:
        raise DuplicateRunError("运行号已存在：%s" % run_id) from exc
    run_fd: Optional[int] = None
    # 已创建的子目录及其中已完整写入的文件名，用于失败回收。
    created: List[Tuple[str, List[str]]] = []
    try:
        run_fd = _open_child_dir(copies_fd, run_id)
        os.fchmod(run_fd, DIR_MODE)
        _check_private_dir(os.fstat(run_fd), run_id)
        for sub, files in ((BEFORE_DIR, before), (AFTER_DIR, after)):
            os.mkdir(sub, DIR_MODE, dir_fd=run_fd)
            names: List[str] = []
            created.append((sub, names))
            sub_fd = _open_child_dir(run_fd, sub)
            try:
                os.fchmod(sub_fd, DIR_MODE)
                for name in sorted(files):
                    _write_file(sub_fd, name, files[name])
                    names.append(name)
                os.fsync(sub_fd)
            finally:
                os.close(sub_fd)
        os.fsync(run_fd)
        os.fsync(copies_fd)
    except BaseException:
        _cleanup_run(copies_fd, run_id, run_fd, created)
        raise
    finally:
        if run_fd is not None:
            os.close(run_fd)


def materialize(base: Path, run_id: str, before: Dict[str, bytes], after: Dict[str, bytes]) -> Path:
    """在 base/copies/<run_id>/{before,after} 落盘两侧完整文本快照，返回运行目录路径。

    - base 必须是已存在、属于当前用户、权限 0700 级别的 ``.collab_peers`` 真实目录；
    - run_id 形如 ``run_<32 位小写十六进制>``，目录已存在（包括符号链接占位）则抛 DuplicateRunError；
    - 所有校验在触碰文件系统之前完成；落盘中途失败只清理本次创建的内容。
    """
    _check_run_id(run_id)
    snap_before = _check_files("before", before)
    snap_after = _check_files("after", after)
    _check_case_collisions(snap_before, snap_after)
    _require_posix()
    base_path = Path(base)
    try:
        base_fd = _open_base(base_path)
        try:
            copies_fd = _open_copies(base_fd)
            try:
                _write_run(copies_fd, run_id, snap_before, snap_after)
            finally:
                os.close(copies_fd)
        finally:
            os.close(base_fd)
    except PeerCopyError:
        raise
    except OSError as exc:
        raise PeerCopyError("副本落盘失败：%s" % (exc.strerror or exc)) from exc
    return base_path / COPIES_DIR / run_id


def _split_lines(text: str) -> List[str]:
    """只按 \\n 切行并保留行尾，与 diff/patch 的行定义一致（\\r 等不视为换行）。"""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _limit_output(pieces: List[str]) -> str:
    """超过 MAX_DIFF_BYTES 时按行截断并追加标记，保证总长（UTF-8）不超上限。"""
    sizes = [len(piece.encode("utf-8")) for piece in pieces]
    if sum(sizes) <= MAX_DIFF_BYTES:
        return "".join(pieces)
    budget = MAX_DIFF_BYTES - len(DIFF_TRUNCATED.encode("utf-8"))
    out: List[str] = []
    used = 0
    for piece, size in zip(pieces, sizes):
        if used + size > budget:
            break
        out.append(piece)
        used += size
    out.append(DIFF_TRUNCATED)
    return "".join(out)


def diff_text(before: Dict[str, bytes], after: Dict[str, bytes]) -> str:
    """生成两组快照的统一 diff（按文件名排序，未变化的文件省略），只计算不落盘、不应用。

    修改文件用 ``--- a/<name>`` / ``+++ b/<name>``；新增文件的源侧与删除文件的目标侧
    按 git 约定写 ``/dev/null``。缺少末尾换行的行后追加 ``\\ No newline at end of file``。
    输出超过 96 KiB 时按行截断并以 DIFF_TRUNCATED 结尾。
    """
    old_side = _check_files("before", before)
    new_side = _check_files("after", after)
    _check_case_collisions(old_side, new_side)
    pieces: List[str] = []
    for name in sorted(set(old_side) | set(new_side)):
        old = old_side.get(name)
        new = new_side.get(name)
        if old == new:
            continue
        old_lines = _split_lines(old.decode("utf-8")) if old is not None else []
        new_lines = _split_lines(new.decode("utf-8")) if new is not None else []
        fromfile = "a/" + name if old is not None else "/dev/null"
        tofile = "b/" + name if new is not None else "/dev/null"
        if not old_lines and not new_lines:
            # 新增或删除空文件：没有 hunk，只输出文件头。
            pieces.append("--- %s\n+++ %s\n" % (fromfile, tofile))
            continue
        for line in difflib.unified_diff(old_lines, new_lines, fromfile, tofile, lineterm="\n"):
            if line.endswith("\n"):
                pieces.append(line)
            else:
                pieces.append(line + "\n" + NO_NEWLINE)
    return _limit_output(pieces)
