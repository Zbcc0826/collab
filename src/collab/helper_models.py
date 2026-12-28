"""Public model descriptions and user-owned credential bindings."""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit

from collab import peer_vault, registry, schema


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


def _account(path, binding):
    token = binding.get("vault")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("模型绑定缺少有效的系统凭据引用")
    return peer_vault.name("model", path.stem, json.dumps(binding["origin"]), token)


def _store(path, binding, secret):
    updated = {k: binding[k] for k in ("origin", "key_ref")}
    updated["vault"] = secrets.token_hex(16)
    account = _account(path, updated)
    peer_vault.put(account, valid_key(secret).encode("ascii"))
    try:
        registry.write_json(path, updated)
    except BaseException:
        peer_vault.forget(account)
        raise
    return updated


def _binding(path, row):
    check_existing(path)
    with registry.directory_fd(path.parent) as parent:
        check_permissions(os.fstat(parent), directory=True)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent)) as stream:
            check_permissions(os.fstat(stream.fileno()))
            binding = json.load(stream)
    if (not isinstance(binding, dict) or binding.get("key_ref") != row["key_ref"]
            or binding.get("origin") != origin(row["base_url"])):
        raise ValueError("凭据与获准端点不匹配")
    return binding


def _prior_path(root, alias, old_root):
    """An explicitly specified former path must now be this owner's alias for the same workspace."""
    prior = Path(old_root).expanduser()
    if (not prior.is_absolute() or ".." in prior.parts or not prior.is_symlink()
            or prior.lstat().st_uid != os.getuid() or prior.resolve(strict=True) != root.resolve(strict=True)):
        raise ValueError("原路径必须是当前账号指向同一工作区的绝对符号链接")
    token = hashlib.sha256(f"{prior}\0{alias}".encode()).hexdigest()
    return credential_path(root, alias).with_name(token + ".json")


def binding_status(root, old_root=None):
    """Check only names derived from registered aliases. Never enumerate or open external bindings."""
    counts = dict(current=0, previous=0, missing=0, env=0)
    for alias, row in metadata(root).items():
        if not row["key_ref"].startswith("private:"):
            counts["env"] += 1
        elif credential_path(root, alias).exists():
            counts["current"] += 1
        elif old_root and _prior_path(root, alias, old_root).exists():
            counts["previous"] += 1
        else:
            counts["missing"] += 1
    return counts


def _source(root, alias, old_root):
    target = credential_path(root, alias)
    if target.exists():
        return target, target
    if old_root:
        previous = _prior_path(root, alias, old_root)
        if previous.exists():
            return previous, target
    return None, target


def checkpoint(root, backup_id, old_root=None):
    """Create vault-backed references for an upgrade backup, never a second plaintext binding."""
    saved = {}
    with registry.locked(root):
        for alias, row in metadata(root).items():
            if not row["key_ref"].startswith("private:"):
                continue
            path, _ = _source(root, alias, old_root)
            if path is None:
                continue
            binding = _binding(path, row)
            value = (valid_key(binding["secret"]).encode("ascii") if "secret" in binding
                     else peer_vault.get(_account(path, binding)))
            account = peer_vault.name("backup", backup_id, "model", path.stem)
            peer_vault.put(account, value)
            saved[path.name] = dict(origin=binding["origin"], key_ref=binding["key_ref"], account=account)
    return saved


def secure(root, old_root=None):
    """Only matching private bindings of this workspace. Environment references stay references."""
    count = 0
    with registry.locked(root):
        for alias, row in metadata(root).items():
            if not row["key_ref"].startswith("private:"):
                continue
            source, path = _source(root, alias, old_root)
            if source is None:
                continue
            binding = _binding(source, row)
            key = (valid_key(binding["secret"]) if "secret" in binding
                   else valid_key(peer_vault.get(_account(source, binding)).decode("ascii")))
            if source != path or "secret" in binding:
                _store(path, binding, key)
                count += 1
            if old_root:
                previous = _prior_path(root, alias, old_root)
                if previous.exists():
                    prior = _binding(previous, row)
                    if prior.get("migrated") == path.stem and "secret" not in prior:
                        continue
                    before = (valid_key(prior["secret"]) if "secret" in prior
                              else valid_key(peer_vault.get(_account(previous, prior)).decode("ascii")))
                    if not secrets.compare_digest(before, key):
                        raise ValueError("新旧模型绑定不一致，保留原路径的绑定")
                    # Verify the new binding and credential before retiring the previous plaintext.
                    verified = _binding(path, row)
                    if not secrets.compare_digest(peer_vault.get(_account(path, verified)), key.encode("ascii")):
                        raise ValueError("新绑定回读不符，保留原路径的绑定")
                    registry.write_json(previous, dict(origin=prior["origin"], key_ref=prior["key_ref"],
                                                       migrated=path.stem))
    return count


def add(root, alias, model, base, env, secret):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", alias) or not re.fullmatch(r"[A-Za-z0-9._/:-]{1,160}", model):
        raise ValueError("模型别名或模型 ID 无效")
    endpoint = origin(base)
    if env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ValueError("环境变量名无效")
    ref = f"env:{env}" if env is not None else "private:" + alias
    binding = dict(origin=endpoint, key_ref=ref)
    with registry.locked(root):
        rows = metadata(root)
        if alias in rows:
            raise ValueError("模型别名已存在")
        path = credential_path(root, alias)
        check_existing(path)
        if env is None:
            _store(path, binding, secret)
        else:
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
        if path.exists():
            binding = _binding(path, rows[alias])
            if "vault" in binding:
                peer_vault.forget(_account(path, binding))
        path.unlink(missing_ok=True)
        del rows[alias]
        registry.write_json(root / "helper_models.json", list(rows.values()))


def resolve(root, alias):
    with registry.locked(root):
        row = metadata(root).get(alias)
        if row is None:
            return None
        path = credential_path(root, alias)
        binding = _binding(path, row)
        ref = row["key_ref"]
        if ref.startswith("env:"):
            key = os.environ.get(ref[4:])
        else:
            if "secret" in binding:
                binding = _store(path, binding, binding["secret"])
            key = peer_vault.get(_account(path, binding)).decode("ascii")
        return row, valid_key(key)
