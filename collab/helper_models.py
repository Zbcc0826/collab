"""Public model descriptions and user-owned credential bindings."""
import hashlib
import ipaddress
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from collab import registry, schema


def origin(url):
    invalid = ValueError("无效的模型端点")
    if not isinstance(url, str) or not url.isascii() or not re.fullmatch(r"[!-~]+", url) or any(c in url for c in "\\?#@"):
        raise invalid
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise invalid from None
    if not host or not re.fullmatch(r"(?:\[[0-9a-fA-F:]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", parsed.netloc) or port == 0:
        raise invalid
    if parsed.scheme == "http" and (
        os.environ.get("COLLAB_API_DEBUG_LOOPBACK") == "1"
        or os.environ.get("COLLAB_PLAN_DEBUG_LOOPBACK") == "1"
    ):
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host == "localhost"
        if local:
            return ["http", host, port or 80]
    if parsed.scheme != "https":
        raise ValueError("模型端点需要 HTTPS")
    return ["https", host, port or 443]


def metadata(root):
    path = registry.safe_path(root, "helper_models.json")
    if not path.exists():
        return {}
    with registry.public_file(path) as stream:
        rows = json.load(stream)
    result = {}
    if not isinstance(rows, list):
        raise ValueError("模型元数据损坏")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"alias", "model_id", "base_url", "key_ref", "protocol"}
                or not all(isinstance(v, str) for v in row.values())
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", row["alias"])
                or row["alias"] in result or row["protocol"] != "openai"
                or not re.fullmatch(r"[A-Za-z0-9._/:-]{1,160}", row["model_id"])):
            raise ValueError("模型元数据损坏")
        result[row["alias"]] = row
    return result


def private_dir():
    override = (os.environ.get("COLLAB_PRIVATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local/share/collab"


def credential_path(root, alias):
    folder = private_dir()
    if (folder.is_relative_to(root.resolve()) or folder.is_relative_to(schema.DEFAULT_WORKSPACE)
            or any(p.is_symlink() or (p / ".git").exists() for p in (folder, *folder.parents))):
        raise ValueError("凭据目录必须位于协作目录和仓库外，且不能经过符号链接")
    with registry.directory_fd(folder, create=True) as parent:
        check_permissions(os.fstat(parent), directory=True)
    token = hashlib.sha256(f"{root.resolve()}\0{alias}".encode()).hexdigest()
    return folder / (token + ".json")


def check_permissions(info, *, directory=False):
    valid = (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
        raise ValueError("私有凭据所有者或权限无效")


def check_existing(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    check_permissions(info)


def valid_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,8192}", value):
        raise ValueError("密钥缺失或格式无效")
    return value


def add(root, alias, model, base, env, secret):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", alias) or not re.fullmatch(r"[A-Za-z0-9._/:-]{1,160}", model):
        raise ValueError("模型别名或模型 ID 无效")
    endpoint = origin(base)
    if env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ValueError("环境变量名无效")
    ref = f"env:{env}" if env is not None else "private:" + alias
    binding = dict(origin=endpoint, key_ref=ref)
    if env is None:
        binding["secret"] = valid_key(secret)
    with registry.locked(root):
        rows = metadata(root)
        if alias in rows:
            raise ValueError("模型别名已存在")
        path = credential_path(root, alias)
        check_existing(path)
        registry.write_json(path, binding)
        rows[alias] = dict(alias=alias, model_id=model, base_url=base, key_ref=ref, protocol="openai")
        registry.write_json(root / "helper_models.json", list(rows.values()))


def remove(root, alias):
    with registry.locked(root):
        rows = metadata(root)
        if alias not in rows:
            raise ValueError("模型别名不存在")
        path = credential_path(root, alias)
        check_existing(path)
        path.unlink(missing_ok=True)
        del rows[alias]
        registry.write_json(root / "helper_models.json", list(rows.values()))


def resolve(root, alias):
    with registry.locked(root):
        row = metadata(root).get(alias)
        if row is None:
            return None
        endpoint = origin(row["base_url"])
        path = credential_path(root, alias)
        check_existing(path)
        with registry.directory_fd(path.parent) as parent:
            check_permissions(os.fstat(parent), directory=True)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=parent)) as stream:
                check_permissions(os.fstat(stream.fileno()))
                binding = json.load(stream)
        ref = row["key_ref"]
        if not isinstance(binding, dict) or binding.get("key_ref") != ref or binding.get("origin") != endpoint:
            raise ValueError("凭据与获准端点不匹配")
        key = os.environ.get(ref[4:]) if ref.startswith("env:") else binding.get("secret")
        return row, valid_key(key)
