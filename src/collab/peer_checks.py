"""Offline verification for small peer projects. No user-supplied program or arguments.

Every test file runs against a newly materialized, read-only copy. The command
environment, filesystem and network policy are separate from the model's.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from collab import peer_mac, peer_project
from collab.peer_model import require

SECONDS = 10
MAX_LOG = 128 * 1024
MAX_RSS = 384 * 1024 * 1024
_BWRAP = "/usr/bin/bwrap"
_MAC = """(version 1)
(deny default)
(deny file-read* (with errno ENOENT))
(import "dyld-support.sb")
(allow process-exec (literal (param "TOOL")))
(allow sysctl-read)
(allow file-read* file-map-executable (literal (param "TOOL"))
 (subpath "/System/Library") (subpath "/usr/lib") (subpath (param "LIB")))
(allow file-read-metadata (path-ancestors (param "TOOL")) (path-ancestors (param "LIB"))
 (path-ancestors (param "JOB")))
(allow file-read* (subpath (param "JOB")) (subpath "/usr/share/icu") (subpath "/usr/share/zoneinfo")
 (subpath "/private/var/db/timezone") (literal "/dev/urandom") (literal "/dev/null")
 (literal "/dev/random") (literal "/dev/zero"))
"""
# Use a fresh interpreter for limits, never preexec_fn in a threaded overlay.
_LIMIT = """
import os, resource as r, sys
for k,n in [(r.RLIMIT_CORE,0),(r.RLIMIT_FSIZE,0),(r.RLIMIT_CPU,7),(r.RLIMIT_NOFILE,96)]:
    r.setrlimit(k,(n,n))
if sys.platform.startswith('linux'):
    n=(640 if sys.argv[1]=='unittest' else 3072)*1024**2
    r.setrlimit(r.RLIMIT_AS,(n,n))
os.execv(sys.argv[2],sys.argv[2:])
"""
_UNIT = """
import sys, os, importlib.util, unittest, json
path = sys.argv[1]
sys.path.insert(0,os.getcwd())
spec=importlib.util.spec_from_file_location('_collab_test',path)
m=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=m
spec.loader.exec_module(m)
r=unittest.TestResult()
unittest.defaultTestLoader.loadTestsFromModule(m).run(r)
skipped=len(r.skipped)
failed=len(r.errors)+len(r.failures)+len(r.unexpectedSuccesses)+len(r.expectedFailures)
total=max(r.testsRun,failed+skipped)
print('\\nCOLLAB-TEST '+json.dumps([total,total-failed-skipped,failed,skipped]),flush=True)
raise SystemExit(1 if failed or skipped else 0)
"""


# Node counts a file without any test() calls as a passing file-level test.
# Inspect the event stream to distinguish that placeholder from actual cases.
_NODE = r"""
const {run}=require('node:test');
const file=process.cwd()+'/'+process.argv[1];
const write=process.stdout.write.bind(process.stdout);
let actual=false;
const stream=run({files:[file], isolation:'none'});
stream.on('data', ({type, data})=>{
  if (type==='test:pass' && data.details.type==='test' && data.name!==file) actual=true;
  if (type!=='test:summary' || data.file!==undefined) return;
  const c=data.counts;
  const failed=c.failed+c.cancelled, skipped=c.skipped+c.todo;
  const counts=actual || failed || skipped ? [c.tests,c.passed,failed,skipped] : [0,0,0,0];
  write('\nCOLLAB-TEST ['+counts.join(', ')+']\n');
  if (!data.success || failed || skipped) process.exitCode=1;
});
"""


def _runtime(framework):
    if framework == "unittest":
        if sys.platform == "darwin":
            lib = Path(sys.base_prefix).resolve()
            # Never expose a shared installation prefix or home directory to the test.
            require(lib not in (Path("/"), Path("/usr"), Path("/usr/local"), Path("/opt/homebrew"), Path.home())
                    and (lib/"lib"/("python%d.%d" % sys.version_info[:2])/"unittest").is_dir(),
                    "需要独立的 Python 标准库目录")
            framework_exe = lib/"Resources/Python.app/Contents/MacOS/Python"
            return peer_mac.checked_binary(framework_exe if framework_exe.is_file() else Path(sys.executable)), lib
        return peer_mac.checked_binary(Path("/usr/bin/python3")), Path("/usr/lib")
    require(framework == "node", "未知测试入口")
    candidates = [Path("/usr/bin/node"), Path("/usr/local/bin/node"), Path("/opt/homebrew/bin/node"),
                  Path.home()/".local/bin/node"]
    cli = Path.home()/".local/bin/cursor-agent"
    if cli.is_file():
        candidates.append(cli.resolve().parent/"node")
    for exe in candidates:
        if exe.is_file() and os.access(exe, os.X_OK):
            candidate = peer_mac.checked_binary(exe)
            if _node_supported(candidate):
                return candidate, Path("/usr/lib")
    raise ValueError("执行端需要本机 Node 24 或更高版本")


def _node_supported(tool):
    # run({isolation:'none'}) and the Node permission flags must be available.
    try:
        process = subprocess.run([str(tool), "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=3, cwd="/", env={"PATH":"/usr/bin:/bin"})
    except (OSError, subprocess.SubprocessError):
        return False
    version = re.fullmatch(rb"v([0-9]+)\.[0-9]+\.[0-9]+", process.stdout.strip())
    return bool(process.returncode == 0 and version and int(version[1]) >= 24)


def _filter(file):
    """Compile for this host. Bubblewrap applies the filter after creating its namespaces.

    Use libseccomp's rule_add_array ABI (include/seccomp.h.in). Do not cap the
    owner's global process count: V8 needs threads, but neither suite needs a subprocess.
    """
    class Comparison(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("mask", ctypes.c_uint64), ("value", ctypes.c_uint64)]

    require(os.uname().machine in ("x86_64", "aarch64"), "此系统暂不支持受限的测试进程")
    lib = ctypes.CDLL("libseccomp.so.2")
    ptr, uint, sint = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    lib.seccomp_init.argtypes = [uint]
    lib.seccomp_init.restype = ptr
    lib.seccomp_release.argtypes = [ptr]
    lib.seccomp_release.restype = None
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [ptr, uint, sint, uint, ctypes.POINTER(Comparison)]
    lib.seccomp_export_bpf.argtypes = [ptr, sint]
    ctx = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    require(ctx, "无法创建测试进程限制")
    try:
        for name in ("fork", "vfork", "clone3", "clone", "unshare", "setns", "mount", "ptrace",
                     "socket", "connect", "bind", "listen", "io_uring_setup"):
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number < 0 and name in ("fork", "vfork") and os.uname().machine == "aarch64":
                continue
            require(number >= 0, "此系统缺少对应的测试隔离能力")
            # libc can retry thread creation with the original clone API. Allow
            # CLONE_THREAD only. No operation is permitted to start a new process.
            cmp = Comparison(0, 7, 0x10000, 0) if name == "clone" else None
            error = errno.ENOSYS if name == "clone3" else errno.EPERM
            require(lib.seccomp_rule_add_array(ctx, 0x00050000 | error, number, int(cmp is not None),
                                                ctypes.byref(cmp) if cmp is not None else None) == 0)
        require(lib.seccomp_export_bpf(ctx, file.fileno()) == 0)
        file.seek(0)
    finally:
        lib.seccomp_release(ctx)


@contextlib.contextmanager
def _stdin():
    if sys.platform.startswith("linux"):
        with tempfile.TemporaryFile() as rules:
            _filter(rules)
            yield rules
    else:
        yield subprocess.DEVNULL


def _linux(tool, framework, folder):
    require(os.access(_BWRAP, os.X_OK), "执行端缺少 Linux 隔离环境")
    arch = sysconfig.get_config_var("MULTIARCH")
    require(arch and re.fullmatch("[a-z0-9_-]+", arch), "不支持的 Linux 运行库")
    args = [_BWRAP, "--die-with-parent", "--unshare-all", "--cap-drop", "ALL", "--seccomp", "0",
            "--dev", "/dev", "--ro-bind", str(folder), "/job", "--chdir", "/job",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"]
    libs = ["/usr/lib/"+arch, "/usr/lib64", "/etc/ld.so.cache", "/usr/share/zoneinfo"]
    if framework == "unittest":
        require(re.fullmatch(r"python3\.[0-9]+", tool.name), "需要发行版 Python 3")
        libs.append("/usr/lib/"+tool.name)
    for lib in libs:
        if Path(lib).exists():
            args += ["--ro-bind", lib, lib]
    dest = "/usr/bin/"+tool.name
    args += ["--ro-bind", str(tool), dest, "--remount-ro", "/", "--", dest]
    return args, "/job"


def _command(framework, name, folder):
    tool, lib = _runtime(framework)
    if sys.platform == "darwin":
        require(os.access(peer_mac.SANDBOX, os.X_OK), "执行端没有可用的 Mac 隔离环境")
        cwd = str(folder)
        args = [peer_mac.SANDBOX, "-D", "TOOL="+str(tool), "-D", "LIB="+str(lib),
                "-D", "JOB="+cwd, "-p", _MAC, str(tool)]
    elif sys.platform.startswith("linux"):
        args, cwd = _linux(tool, framework, folder)
    else:
        raise ValueError("无测试隔离环境")
    if framework == "unittest":
        args += ["-I", "-B", "-S", "-c", _UNIT, name]
    else:
        args += ["--jitless", "--no-warnings", "--no-addons", "--disable-sigusr1",
                 "--max-old-space-size=128", "--permission", "--allow-fs-read="+cwd,
                 "--eval", _NODE, name]
    return [sys.executable, "-I", "-B", "-S", "-c", _LIMIT, framework, *args]


def _summarize(code, raw):
    found = re.findall(rb"^COLLAB-TEST (\[\d+, \d+, \d+, \d+\])$", raw, re.M)
    require(len(found) == 1)
    total, passed, failed, skipped = json.loads(found[0])
    require(total == passed+failed+skipped and total <= 100000)
    if not total:
        return "empty", (0, 0, 0, 0)
    if failed or skipped:
        return "failed", (total, passed, failed, skipped)
    require(code == 0 and passed == total)
    return "passed", (total, passed, failed, skipped)


def _rss_probe():
    """On macOS poll actual resident bytes of the single sandboxed test process.

    A hard address-space limit would count the shared cache and V8 reservations.
    Linux applies its own RLIMIT_AS in the launcher before entering the namespace.
    """
    if sys.platform != "darwin":
        return None
    info = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    info.restype = ctypes.c_int
    # <sys/proc_info.h> PROC_PIDTASKINFO (4): pti_virtual_size then pti_resident_size.
    buf = (ctypes.c_uint64 * 32)()

    def resident(pid):
        if info(pid, 4, 0, buf, ctypes.sizeof(buf)) >= 16:
            return buf[1]
        return None

    require(resident(os.getpid()) is not None, "无法限制测试进程的内存")
    return resident


def _run(cmd, cwd, cancelled):
    env = dict(HOME="/nonexistent", LANG="en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8",
               PATH="/usr/bin:/bin", TZ="UTC")
    empty = (0, 0, 0, 0)
    raw = bytearray()
    resident = _rss_probe()
    start = time.monotonic()
    with _stdin() as stream:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=stream, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    try:
        with selectors.DefaultSelector() as events:
            events.register(proc.stdout, selectors.EVENT_READ)
            while events.get_map() or proc.poll() is None:
                if cancelled():
                    raise InterruptedError("任务已取消")
                if time.monotonic()-start >= SECONDS:
                    return "timeout", empty
                if resident and proc.poll() is None:
                    used = resident(proc.pid)
                    if used is None and proc.poll() is None:
                        # A task can disappear from proc_pidinfo just before
                        # waitpid observes exit. Reap or sample the same child
                        # once more within a fraction of the 50 ms poll period.
                        try:
                            proc.wait(timeout=.01)
                        except subprocess.TimeoutExpired:
                            used = resident(proc.pid)
                            if used is None and proc.poll() is None:
                                return "error", empty
                    if used is not None and used > MAX_RSS:
                        return "limit", empty
                for key, _ in events.select(.05):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        events.unregister(key.fileobj)
                    raw.extend(chunk)
                    if len(raw) > MAX_LOG:
                        return "limit", empty
        try:
            return _summarize(proc.returncode, bytes(raw))
        except (ValueError, TypeError, OverflowError):
            return "error", empty
    finally:
        _close_test(proc)


def _close_test(proc):
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # A process group can already be gone while the child is
                # exiting. Wait for that child, then signal only it if live.
                try:
                    proc.wait(timeout=.05)
                except subprocess.TimeoutExpired:
                    proc.kill()
        proc.wait(timeout=3)
    finally:
        proc.stdout.close()


def run(data, changes, cancelled):
    """Re-check every byte before running. Never pass raw subprocess output back to the peer."""
    task = peer_project.parse(data)
    tree = {**peer_project.updated(task, changes), **task["tests"]}
    results = []
    for name in sorted(task["tests"]):
        if cancelled():
            raise InterruptedError("任务已取消")
        with tempfile.TemporaryDirectory(prefix="collab-check-") as temp:
            folder = Path(temp).resolve()
            for path, content in tree.items():
                target = folder/path
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open("xb") as output:
                    output.write(content.encode())
                target.chmod(0o400)
            framework = peer_project.framework(name)
            state, counts = _run(_command(framework, name, folder), folder, cancelled)
            for path, content in tree.items():
                require((folder/path).read_bytes() == content.encode(), "测试副本被改写")
            results.append(dict(file=name, runner=framework, state=state, total=counts[0], passed=counts[1],
                                failed=counts[2], skipped=counts[3]))
    return results
