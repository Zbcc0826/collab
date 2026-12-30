"""Mac model adapters. The peer never supplies a binary, model, credentials, flags or path."""
from __future__ import annotations

import contextlib
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from collab import projects, registry
from collab.peer_model import AGY, CLAUDE, CODEX, GROK, MAC_TASKS, require

SANDBOX = "/usr/bin/sandbox-exec"
# Local choices. Cursor aliases are two distinct grants even though they use the same installation.
MODELS = {AGY: "gemini-4-hydrogen-high", GROK: "grok-4.7-xhigh-fast", CLAUDE: "claude-opus-5-5-high"}
ACCOUNTS = {CODEX: "codex", AGY: "agy", GROK: "cursor-cli", CLAUDE: "cursor-cli"}


def checked_binary(path, *, executable=True):
    real = path.resolve(strict=True)
    info = real.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid())
            and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID)
            and (not executable or os.access(real, os.X_OK)), "本机程序路径或权限不符")
    return real


def binary(action):
    require(action in MAC_TASKS and sys.platform == "darwin" and os.access(SANDBOX, os.X_OK),
            "需要具备进程隔离的 Mac 执行端")
    base = Path.home()/".local/bin"
    if action == CODEX:
        exe = checked_binary(base/"codex")
        # The desktop app installs a shell shim. Run its native CLI directly without a shell.
        if exe.parent.name == "bin" and exe.parent.parent.name == "codex-cli":
            exe = checked_binary(exe.parent.parent/"CodexCLI.app/Contents/MacOS/codex")
        return exe
    if action == AGY:
        return checked_binary(base/"agy")
    cli = checked_binary(base/"cursor-agent")
    require(cli.parent.parent == (Path.home()/".local/share/cursor-agent/versions").resolve(),
            "需要标准的本机 Cursor CLI 安装")
    checked_binary(cli.parent/"index.js", executable=False)
    return checked_binary(cli.parent/"node")


def check_member(store, action):
    actor = ACCOUNTS[action]
    require(registry.read(store.root).get(actor, {}).get("enabled"), "本机 Agent 已停用")
    projects.require_collaborators(store.root, store.node["project"], actor)


def available(store, action):
    try:
        check_member(store, action)
        binary(action)
        return True
    except (ValueError, PermissionError, OSError, RuntimeError):
        return False


# Different process boundary from the offline test runner. This trusted CLI needs
# inference and its own sign-in, but no general read access to the home directory.
_PROFILE = """(version 1)
(deny default)
(deny file-read* (with errno ENOENT))
(import "dyld-support.sb")
(allow sysctl-read)
(allow process-exec (literal (param "TOOL")))
(allow file-read* file-map-executable
 (subpath "/System/Library") (subpath "/usr/lib") (literal (param "TOOL")))
(allow file-read-metadata (path-ancestors (param "TOOL")) (path-ancestors (param "JOB"))
 (path-ancestors (param "RUNTIME")))
(allow file-read* (subpath (param "JOB")) (subpath "/usr/share/icu") (subpath "/usr/share/zoneinfo")
 (subpath "/private/var/db/timezone") (subpath "/private/etc/ssl") (literal "/private/etc/hosts")
 (literal "/private/etc/resolv.conf") (literal "/private/var/run/resolv.conf")
 (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/null") (literal "/dev/zero"))
(allow file-read* file-write* (subpath (param "RUNTIME")) (literal "/dev/null"))
(allow mach-lookup
 (global-name "com.apple.system.logger") (global-name "com.apple.system.notification_center")
 (global-name "com.apple.SystemConfiguration.configd") (global-name "com.apple.system.opendirectoryd.libinfo")
 (global-name "com.apple.trustd") (global-name "com.apple.trustd.agent")
 (global-name "com.apple.securityd") (global-name "com.apple.securityd.xpc")
 (global-name "com.apple.networkd") (global-name "com.apple.symptomsd") (global-name "com.apple.nehelper"))
(allow mach-lookup (global-name "com.apple.dnssd.service") (global-name "com.apple.system.DirectoryService.libinfo_v1")
 (global-name "com.apple.SystemConfiguration.SCNetworkReachability"))
(allow system-socket (require-all (socket-domain AF_SYSTEM) (socket-protocol 2)) (socket-domain AF_ROUTE))
(allow network-outbound (control-name "com.apple.netsrc") (control-name "com.apple.network.statistics"))
(allow file-read* (literal "/private/var/run/mDNSResponder") (literal "/Library/Preferences/com.apple.networkd.plist")
 (subpath "/private/etc/resolver") (literal "/private/etc/services"))
(allow file-read-metadata (subpath "/private/var/run") (subpath "/private/etc") (literal "/etc") (literal "/var"))
(allow network-outbound (remote tcp "*:443") (remote udp "*:53") (remote tcp "*:53")
 (literal "/private/var/run/mDNSResponder") (literal "/var/run/mDNSResponder"))
"""
_SIGN_IN = """(allow process-fork)
(allow mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.systemkeychain"))
(allow file-read-metadata (subpath (param "KEYSTORE")) (path-ancestors (param "KEYSTORE")))
(allow file-read* (subpath "/Library/Keychains") (literal (param "LOGINCHAIN")))
(allow file-read* file-map-executable (literal "/usr/bin/security"))
(allow process-exec (literal "/usr/bin/security"))
"""
_CURSOR = """(allow file-read* file-map-executable (subpath (param "INSTALL")))
(allow file-read-metadata (path-ancestors (param "INSTALL")))
"""
_CODEX = """(allow file-read* (literal (param "LOGIN")) (subpath "/private/etc/codex"))
(allow file-read-metadata (regex #"/[.]codex(/|$)") (subpath "/private/etc") (subpath "/usr/bin")
 (subpath "/Library/Preferences") (subpath "/bin"))
(allow file-read-metadata (path-ancestors (param "LOGIN")))
"""


def _loopback_port(properties):
    # No URL, command, credentials or remote host from the job or environment.
    if properties.get("HTTPSEnable") != "1" or properties.get("HTTPSProxy") not in ("127.0.0.1", "localhost"):
        return None
    port = properties.get("HTTPSPort", "")
    if port.isascii() and port.isdigit() and len(port) <= 5 and 1024 <= int(port) <= 65535:
        return int(port)
    return None


def _codex_network(env):
    # The CLI cannot use all system keychain APIs in this profile. Give its TLS
    # implementation the verified system CA bundle without disabling validation.
    ca = Path("/private/etc/ssl/cert.pem")
    if ca.is_file():
        info = ca.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "系统 CA 文件权限不符")
        env["SSL_CERT_FILE"] = str(ca)
    try:
        raw = subprocess.check_output(["/usr/sbin/scutil", "--proxy"], timeout=3,
                                      env={"PATH":"/usr/bin:/bin", "LANG":"C"}, stdin=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    props = {}
    for line in raw.splitlines():
        key, _, value = line.strip().partition(" : ")
        if key in ("HTTPSEnable", "HTTPSProxy", "HTTPSPort"):
            props[key] = value
    port = _loopback_port(props)
    if port is None:
        return ""
    env["HTTPS_PROXY"] = env["https_proxy"] = f"http://127.0.0.1:{port}"
    return f'(allow network-outbound (remote tcp "localhost:{port}"))\n'


@contextlib.contextmanager
def invocation(action):
    tool = binary(action)
    # Keep private paths short enough for Cursor's local IPC filenames. Long
    # macOS TMPDIR paths make the CLI fall back to a shared /tmp/.cursor.
    with tempfile.TemporaryDirectory(prefix="collab-mac-", dir="/private/tmp") as runtime, \
            tempfile.TemporaryDirectory(prefix="collab-input-", dir="/private/tmp") as work:
        home, job = Path(runtime).resolve(), Path(work).resolve()
        profile = _PROFILE
        args = [SANDBOX, "-D", f"TOOL={tool}", "-D", f"JOB={job}", "-D", f"RUNTIME={home}"]
        user = pwd.getpwuid(os.getuid()).pw_name
        env = dict(HOME=str(home), TMPDIR=str(home), PATH="/usr/bin:/bin", LANG="en_US.UTF-8",
                   USER=user, LOGNAME=user, XDG_CONFIG_HOME=str(home/".config"),
                   XDG_CACHE_HOME=str(home/".cache"), NO_OPEN_BROWSER="1")
        prefix = []
        if action != CODEX:
            keychain = Path.home()/"Library/Keychains"
            args.extend(["-D", f"KEYSTORE={keychain}", "-D", f"LOGINCHAIN={keychain/'login.keychain-db'}"])
            (home/"Library").mkdir(mode=0o700)
            (home/"Library/Keychains").symlink_to(keychain)
        if action == CODEX:
            login = Path.home()/".codex/auth.json"
            info = login.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and info.st_nlink == 1, "Codex 登录权限不符")
            location = home/".codex"
            location.mkdir(mode=0o700)
            (location/"auth.json").symlink_to(login.resolve(strict=True))
            env["CODEX_HOME"] = str(location)
            args.extend(["-D", f"LOGIN={login.resolve(strict=True)}"])
            profile += _CODEX + _codex_network(env)
            flags = ["--ask-for-approval", "never", "exec", "--ephemeral", "--ignore-user-config",
                     "--no-subagents", "--no-read-memories", "--web-search", "disabled",
                     "--sandbox", "read-only", "--skip-git-repo-check", "--json", "-"]
        elif action == AGY:
            # agy starts its own ephemeral loopback listener even with --no-server.
            # Do not give this permission to any CLI other than agy, or to tests.
            profile += _SIGN_IN + ('(allow network-bind (local tcp "localhost:*"))\n'
                                   '(allow network-inbound (local tcp "localhost:*"))\n')
            account = Path("Library/Application Support/Antigravity/credential-user-scope")
            if (Path.home()/account).is_file():
                (home/account).parent.mkdir(parents=True, mode=0o700)
                (home/account).symlink_to(Path.home()/account)
                args.extend(["-D", f"ACCOUNT={Path.home()/account}"])
                profile += '(allow file-read* (literal (param "ACCOUNT"))) (allow file-read-metadata (path-ancestors (param "ACCOUNT")))\n'
            flags = ["--no-server", "--disable-slash-commands", "--mode", "plan", "--model", MODELS[action],
                     "--input-format", "stream-json", "--output-format", "stream-json", "--print-timeout", "160s"]
        else:
            args.extend(["-D", f"INSTALL={tool.parent}"])
            profile += _CURSOR + _SIGN_IN
            prefix = ["--disable-sigusr1", "--use-system-ca", str(tool.parent/"index.js")]
            env["CURSOR_INVOKED_AS"] = "cursor-agent"
            config = home/".cursor"
            config.mkdir(mode=0o700, parents=True)
            policy = dict(allow=[], deny=["Read(**)", "Write(**)", "Shell(*)", "WebFetch(*)", "WebSearch(*)", "Mcp(*)"])
            (config/"cli-config.json").write_text(json.dumps(dict(version=1, permissions=policy)))
            flags = ["--mode", "ask", "--print", "--output-format", "stream-json", "--workspace", str(job),
                     "--trust", "--model", MODELS[action]]
        job.chmod(0o500)
        try:
            yield [*args, "-p", profile, str(tool), *prefix], flags, env, job
            require(not any(job.iterdir()), "只读目录发生改变")
        finally:
            job.chmod(0o700)
