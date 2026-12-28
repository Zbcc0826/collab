"""Collab-owned OS credentials. No secret filenames, command arguments or plaintext fallback."""

from __future__ import annotations

import base64
import ctypes as ct
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path


SERVICE = "io.github.collab.secrets"
LOCK = threading.RLock()


class VaultError(ValueError):
    """Safe for a status badge. Native exceptions may contain a secret, never propagate them."""


def name(kind, *parts):
    if kind not in ("model", "pair", "backup"):
        raise VaultError("用途无效")
    return kind + "." + hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _mac(action, account, value):
    lib = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
    core = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    service, key = SERVICE.encode(), account.encode()
    item, ptr, size = ct.c_void_p(), ct.c_void_p(), ct.c_uint32()
    args = (None, len(service), service, len(key), key)
    previous = ct.c_ubyte()
    # A background reconnect must never trigger interactive unlock or a permission sheet.
    if lib.SecKeychainGetUserInteractionAllowed(ct.byref(previous)) or lib.SecKeychainSetUserInteractionAllowed(0):
        raise VaultError("无法安全访问钥匙串")
    try:
        if action == "store":
            rc = lib.SecKeychainAddGenericPassword(*args, len(value), value, None)
        else:
            rc = lib.SecKeychainFindGenericPassword(*args, ct.byref(size), ct.byref(ptr), ct.byref(item))
            if rc == -25300:  # errSecItemNotFound
                return None
            if not rc and action == "delete":
                rc = lib.SecKeychainItemDelete(item)
            if not rc and action == "lookup":
                return ct.string_at(ptr, size.value)
        if rc:
            raise VaultError("钥匙串不可用或凭据已存在，请在本机核实访问权限")
    finally:
        if ptr:
            lib.SecKeychainItemFreeContent(None, ptr)
        if item:
            core.CFRelease(item)
        lib.SecKeychainSetUserInteractionAllowed(previous.value)


def _linux(action, account, value):
    # An SSH session may have no session-bus address even while the desktop is unlocked.
    bus = Path("/run/user") / str(os.getuid()) / "bus"
    if not bus.is_socket() or bus.stat().st_uid != os.getuid():
        raise VaultError("登录会话不可用，请先登录桌面")
    address = "unix:path=" + str(bus)
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS", address).split(",", 1)[0] != address:
        raise VaultError("仅支持当前用户的系统会话总线")
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = address
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret
    schema = Secret.Schema.new(SERVICE, Secret.SchemaFlags.NONE, {"id": Secret.SchemaAttributeType.STRING})
    attr = {"id": account}
    service = Secret.Service.get_sync(Secret.ServiceFlags.NONE, None)
    collection = Secret.Collection.for_alias_sync(service, "default", Secret.CollectionFlags.NONE, None)
    if not collection or collection.get_locked():
        raise VaultError("桌面密钥环已锁定，请先解锁")
    if action == "lookup":
        found = Secret.password_lookup_sync(schema, attr, None)
        return None if found is None else base64.b64decode(found, validate=True)
    if action == "delete":
        Secret.password_clear_sync(schema, attr, None)
        return
    if not Secret.password_store_sync(schema, attr, Secret.COLLECTION_DEFAULT,
                                      "Collab " + account[:16], base64.b64encode(value).decode("ascii"), None):
        raise VaultError("无法保存到桌面密钥环")


def _system_python(action, account, value):
    # Login Keychain ACLs are bound to an executable signature. All Collab runtimes
    # use the same signed system interpreter, including MCP launched by a venv.
    # No password, account, arbitrary source, environment proxy or shell in argv.
    script = """
import base64, json, runpy, sys
module = runpy.run_path(sys.argv[1])
action, account, value = json.loads(sys.stdin.buffer.read(16384))
backend = module["_mac" if sys.platform == "darwin" else "_linux"]
result = backend(action, account, base64.b64decode(value, validate=True))
if result is not None:
    sys.stdout.buffer.write(result)
"""
    packet = json.dumps([action, account, base64.b64encode(value or b"").decode("ascii")]).encode()
    # Linux uses the distro interpreter for PyGObject, independent of the caller’s venv.
    flags = ["-I", "-B"] + (["-S"] if sys.platform == "darwin" else [])
    result = subprocess.run(["/usr/bin/python3", *flags, "-c", script, str(Path(__file__).resolve())],
                            input=packet, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            cwd="/", env={"PATH":"/usr/bin:/bin"}, timeout=12)
    if result.returncode or len(result.stdout) > 8192:
        raise VaultError("系统凭据库不可用，请核对本机登录状态和访问权限")
    return result.stdout or None


def _backend(action, account, value):
    if sys.platform in ("darwin", "linux"):
        return _system_python(action, account, value)
    raise VaultError("此系统没有受支持的安全存储")


def _call(action, account, value=None):
    if not re.fullmatch(r"(?:pair|model|backup)\.[0-9a-f]{64}", account):
        raise VaultError("凭据标识无效")
    try:
        with LOCK:
            return _backend(action, account, value)
    except VaultError:
        raise
    except Exception:
        raise VaultError("无法访问系统凭据库，请核对本机登录状态和密钥服务") from None


def get(account):
    value = _call("lookup", account)
    if not value:
        raise VaultError("系统凭据缺失，请核实登录账号和设备授权")
    return value


def put(account, value):
    if not isinstance(value, bytes) or not 0 < len(value) <= 8192:
        raise VaultError("凭据格式无效")
    with LOCK:
        existing = _call("lookup", account)
        if existing is None:
            _call("store", account, value)
        if not hmac.compare_digest(get(account), value):
            raise VaultError("系统凭据与当前绑定不一致，未覆盖")


def forget(account):
    with LOCK:
        _call("delete", account)
        if _call("lookup", account) is not None:
            raise VaultError("清除系统凭据失败，请在本机检查")
