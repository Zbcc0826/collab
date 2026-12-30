"""Process boundary for one approved Cursor Ask request. Custom inputs go through stdin."""

from __future__ import annotations

import contextlib
import os
import stat
import sys
import sysconfig
import tempfile
from pathlib import Path

from collab.peer_model import require

BWRAP = "/usr/bin/bwrap"
GUEST = Path("/home") / "agent"


def _linux(program, folder, scratch, *, task=False):
    """Expose only the installed CLI and its existing sign-in, never the user's real workspace.

    Cursor's internal command sandbox is not available on every Linux kernel. Here the entire
    CLI, including its descendants, runs inside a separate mount and PID namespace. It needs
    the network for model inference. HOME and /tmp are ephemeral, the job is a read-only mount.
    """
    require(os.access(BWRAP, os.X_OK), "缺少 Bubblewrap，不能运行 Linux 只读样题")
    binary = Path(program).resolve(strict=True)
    versions = (Path.home()/".local/share/cursor-agent/versions").resolve()
    require(binary.name == "cursor-agent" and binary.parent.parent == versions
            and (binary.parent/"node").is_file(), "Linux 只支持本机的标准 Cursor CLI 安装")
    auth = Path.home()/".config/cursor/auth.json"
    info = auth.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "Cursor 登录文件不符合私有只读挂载条件")
    # NSS / node's os.userInfo() only need this process identity.
    passwd = scratch/"passwd"
    passwd.write_text(f"agent:x:{os.getuid()}:{os.getgid()}:agent:{GUEST}:/bin/sh\n")
    args = [BWRAP, "--die-with-parent", "--unshare-all", "--share-net", "--cap-drop", "ALL",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home",
            "--dir", str(GUEST), "--ro-bind", str(passwd), "/etc/passwd"]
    # A fresh home otherwise triggers CLI marketplace fetches. The job needs no Git, SSH,
    # package manager, shell profile, plugin cache or user-supplied program.
    for name in ("env", "bash", "realpath", "basename", "dirname", "readlink"):
        path = "/usr/bin/"+name
        args.extend(["--ro-bind", path, path])
    args.extend(["--symlink", "bash", "/usr/bin/sh"])
    arch = sysconfig.get_config_var("MULTIARCH")
    require(isinstance(arch, str) and arch and "/" not in arch, "无法确定系统运行库目录")
    for directory in ("/usr/lib/"+arch, "/usr/lib64", "/usr/lib/locale", "/usr/share/ca-certificates",
                      "/usr/share/zoneinfo", "/etc/ssl/certs", "/etc/resolv.conf", "/etc/hosts",
                      "/etc/nsswitch.conf", "/etc/ld.so.cache", "/etc/os-release"):
        if os.path.exists(directory):
            args.extend(["--ro-bind", directory, directory])
    for name in ("/bin", "/lib", "/lib64"):
        args.extend(["--symlink", "usr"+name, name])
    if task:
        # A fresh CLI profile, no MCP registrations or project config from either peer.
        # Keep the explicit deny list in addition to the external, read-only process boundary.
        policy = scratch / "cli-config.json"
        policy.write_text('{"version":1,"permissions":{"allow":[],"deny":'
                          '["Read(**)","Write(**)","Shell(*)","WebFetch(*)","WebSearch(*)","Mcp(*)"]}}')
        args.extend(["--ro-bind", str(policy), str(GUEST/".config/cursor/cli-config.json")])
    args.extend(["--ro-bind", str(auth), str(GUEST/".config/cursor/auth.json"),
                 "--ro-bind", str(binary.parent), "/opt/agent",
                 "--ro-bind", str(folder), "/job", "--chdir", "/job", "--remount-ro", "/",
                 "--", "/opt/agent/cursor-agent"])
    env = dict(HOME=str(GUEST), USER="agent", LOGNAME="agent", LANG="C.UTF-8", TMPDIR="/tmp",
               PATH="/usr/bin:/bin", AGENT_CLI_CREDENTIAL_STORE="file")
    return args, env, "/job"


@contextlib.contextmanager
def invocation(program, prompt):
    task = prompt is None
    require(not task or sys.platform.startswith("linux"), "自定义 Cursor 单需要已隔离的 Linux 执行端")
    with tempfile.TemporaryDirectory(prefix="collab-readonly-") as workspace, \
            tempfile.TemporaryDirectory(prefix="collab-runtime-") as runtime:
        folder = Path(workspace)
        os.chmod(folder, 0o500)
        try:
            # --trust applies only to the newly created empty directory. It is required even for Ask.
            info = folder.lstat()
            require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o500
                    and info.st_uid == os.getuid() and not any(folder.iterdir()), "只读工作目录不符合要求")
            if sys.platform.startswith("linux"):
                args, env, path = _linux(program, folder, Path(runtime), task=task)
            else:
                require(sys.platform == "darwin", "当前平台未配置只读执行环境")
                env = {k:v for k,v in os.environ.items() if k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL")}
                env["PATH"] = os.pathsep.join((str(Path(program).parent), "/usr/local/bin", "/usr/bin", "/bin"))
                args, path = [program, "--sandbox", "enabled"], workspace
            args.extend(["--mode", "ask", "--print", "--output-format", "stream-json" if task else "json",
                         "--workspace", path, "--trust"])
            if not task:
                args.append(prompt)
            yield args, env, workspace
            require(not any(folder.iterdir()), "只读工作目录有变化")
        finally:
            os.chmod(folder, 0o700)
