"""本地媒体进程边界。固定程序、绝对路径、最小环境、匿名管道与有限资源。"""

from __future__ import annotations

import hashlib
import os
import selectors
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from functools import lru_cache
from pathlib import Path

from collab import scenes

_SANDBOX = "/usr/bin/sandbox-exec"
_DYLD = "/System/Library/Sandbox/Profiles/dyld-support.sb"
_BWRAP = "/usr/bin/bwrap"
_MAC_PROFILE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-exec (literal (param "TOOL")))
(allow sysctl-read)
(allow file-read* file-map-executable
 (subpath "/System/Library") (subpath "/usr/lib") (literal (param "TOOL"))
 (require-all (subpath (param "LIB")) (regex #"[.]dylib$")))
(allow file-read-metadata (path-ancestors (param "TOOL")) (path-ancestors (param "LIB")))
(allow file-read* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
"""
# 在独立解释器中收紧资源，避免在多线程 HUD 中使用 preexec_fn。
_LIMITS = """
import os, resource, sys
for key, limit in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_NOFILE, 64),
                   (resource.RLIMIT_CPU, 25), (resource.RLIMIT_FSIZE, 0)):
    resource.setrlimit(key, (limit, limit))
if sys.platform.startswith("linux"):
    resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
os.execv(sys.argv[1], sys.argv[1:])
"""


def _tools(action: str) -> list[str]:
    if action not in scenes.STEPS:
        raise ValueError("未登记的媒体动作")
    return ["ffprobe"] if action == "media.probe" else ["ffprobe", "ffmpeg"]


def _binary(name: str) -> Path:
    directory = os.environ.get("COLLAB_MEDIA_BIN")
    location = str(Path(directory) / name) if directory else shutil.which(name)
    if not location or not Path(location).is_absolute() or not os.access(location, os.X_OK):
        raise FileNotFoundError(f"请本机所有者配置可执行的 {name}（PATH 或 COLLAB_MEDIA_BIN）")
    binary = Path(location).resolve(strict=True)
    info = binary.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()}
            or info.st_mode & (stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID)):
        raise ValueError(f"{name} 来源或权限不合适，请本机所有者检查")
    return binary


def _linux_alternatives() -> list[str]:
    """Restore only the Debian runtime links that point back inside the read-only library tree."""
    arch = sysconfig.get_config_var("MULTIARCH")
    if not isinstance(arch, str) or not arch or "/" in arch or arch in (".", ".."):
        return []
    lib = Path("/usr/lib")
    args = []
    for name in ("libGL.so.1", "libblas.so.3", "liblapack.so.3"):
        link = lib / arch / name
        if not link.is_symlink():
            continue
        via = Path(os.readlink(link))
        if via.parent != Path("/etc/alternatives") or not via.is_symlink():
            continue
        try:
            target = via.resolve(strict=True)
            info = target.stat()
        except (OSError, RuntimeError):
            continue
        if (lib in target.parents and info.st_uid == 0 and stat.S_ISREG(info.st_mode)
                and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            args.extend(["--symlink", str(target), str(via)])
    return args


def _command(binary: Path) -> list[str]:
    tool = str(binary)
    if sys.platform == "darwin" and os.access(_SANDBOX, os.X_OK) and Path(_DYLD).is_file():
        lib = binary.parent.parent / "lib"
        if not lib.is_dir():
            lib = binary.parent
        return [_SANDBOX, "-D", f"TOOL={tool}", "-D", f"LIB={lib.resolve()}", "-p", _MAC_PROFILE, tool]
    if sys.platform.startswith("linux") and os.access(_BWRAP, os.X_OK):
        # Linux 首批仅接受系统包。可执行文件、动态库只读，不挂载宿主家目录、配置、工作区或网络。
        if binary.parent != Path("/usr/bin"):
            raise ValueError("Linux 受限模式需要系统 /usr/bin 内的媒体工具")
        args = [_BWRAP, "--die-with-parent", "--unshare-all", "--cap-drop", "ALL",
                "--ro-bind", tool, tool, "--dev", "/dev"]
        for dirname in ("/usr/lib", "/usr/lib64", "/lib", "/lib64", "/etc/ld.so.cache"):
            if Path(dirname).exists():
                args.extend(["--ro-bind", dirname, dirname])
        return [*args, *_linux_alternatives(), "--remount-ro", "/", "--", tool]
    raise ValueError("没有可验证的进程隔离，请本机所有者检查 macOS 系统规则或 Linux bubblewrap")


@lru_cache(maxsize=24)
def _fingerprint(path: Path, signature: tuple) -> str:
    with path.open("rb") as file:
        h = hashlib.sha256()
        for chunk in iter(lambda: file.read(262144), b""):
            h.update(chunk)
        return h.hexdigest()


def _file_digest(path: Path) -> str:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("媒体工具或运行库不是普通文件")
    return _fingerprint(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def _lock(path: Path) -> str:
    """除程序本身，macOS 同一发行包中的主要编解码库也参与版本锁。"""
    fingerprint = _file_digest(path)
    lib = path.parent.parent / "lib"
    if sys.platform != "darwin" or not lib.is_dir():
        return fingerprint
    parts = [fingerprint]
    for name in ("libavformat", "libavcodec", "libavutil", "libavfilter", "libswscale", "libswresample", "libx264"):
        matches = {p.resolve(strict=True) for p in lib.glob(name + ".*dylib")}
        for dep in sorted(matches):
            if dep.parent != lib.resolve():
                raise ValueError("主要运行库不在媒体工具包内，请本机所有者检查")
            parts.append(f"{dep.name}={_file_digest(dep)}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest() if len(parts) > 1 else fingerprint


def tool_lock(action: str) -> dict:
    result = {}
    for name in _tools(action):
        binary = _binary(name)
        _command(binary)
        result[name] = _lock(binary)
    return result


def _pipe(binary: Path, args: list[str], chunks, limit: int, active, timeout: float) -> bytes:
    """非阻塞双向传输，收齐输出或停止子进程。错误不回显媒体元数据或系统路径。"""
    deadline = time.monotonic() + timeout
    cmd = [sys.executable, "-I", "-S", "-B", "-c", _LIMITS, *_command(binary), *args]
    if not active():
        raise ValueError("操作已取消")
    with subprocess.Popen(cmd, cwd="/", env={"LC_ALL": "C"}, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                          close_fds=True, start_new_session=True) as proc, selectors.DefaultSelector() as sel:
        try:
            source = iter(chunks)
            pending = memoryview(b"")
            result = bytearray()
            for stream, event in ((proc.stdout, selectors.EVENT_READ), (proc.stdin, selectors.EVENT_WRITE)):
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, event)
            poll_at = time.monotonic()
            while sel.get_map():
                now = time.monotonic()
                if now >= deadline:
                    raise ValueError("媒体检查超时，请确认文件与工具版本")
                if now >= poll_at:
                    if not active():
                        raise ValueError("操作已取消")
                    poll_at = now + 0.15
                for key, _ in sel.select(0.15):
                    if key.fileobj is proc.stdin:
                        if not pending:
                            pending = memoryview(next(source, b""))
                        if pending:
                            try:
                                pending = pending[os.write(key.fd, pending[:65536]):]
                                continue
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                pass
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
                    else:
                        try:
                            data = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if not data:
                            sel.unregister(proc.stdout)
                        elif len(result) + len(data) > limit:
                            raise ValueError("媒体输出超过本轮上限")
                        else:
                            result.extend(data)
            try:
                code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ValueError("媒体处理未在时限内结束") from None
            if code:
                raise ValueError(f"{binary.name} 受限运行失败（{code}），请检查隔离环境、版本及输入格式")
            return bytes(result)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@lru_cache(maxsize=16)
def _check_version(binary: Path, sha: str, name: str, window: int) -> str:
    result = _pipe(binary, ["-version"], [], 131072, lambda: True, 8)
    fields = result.decode("utf-8", "replace").split()
    if len(fields) < 3 or fields[:2] != [name, "version"]:
        raise ValueError(f"{name} 版本检查失败")
    if name == "ffmpeg" and b" libx264 " not in _pipe(binary, ["-hide_banner", "-encoders"], [], 262144, lambda: True, 8):
        raise ValueError("缺少 CPU 编码器 libx264，请本机所有者检查 FFmpeg 构建")
    return fields[2][:64]


def check_available(action: str) -> dict:
    return {name: _check_version(_binary(name), sha, name, int(time.monotonic() // 60))
            for name, sha in tool_lock(action).items()}


def invoke(plan: dict, name: str, args: list[str], chunks, limit: int, active) -> bytes:
    if name not in _tools(plan["action"]):
        raise ValueError("媒体工具未授权")
    binary = _binary(name)
    if _lock(binary) != plan["tools"].get(name):
        raise ValueError("媒体工具未授权或版本已变化")
    return _pipe(binary, args, chunks, limit, active, 35)
