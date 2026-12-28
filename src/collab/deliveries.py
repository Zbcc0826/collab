"""本机单轮不可变多文件交付：原子发布、全量校验与安全读取。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any

from collab import projects, runners, schema

# 单轮交付上限：个数、单文件与总量。
MAX_FILES = 32
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
# 清单本身远小于产物上限，单独封顶避免异常大 JSON。
MAX_MANIFEST_BYTES = 256 * 1024
MANIFEST_NAME = "manifest.json"
DELIVERY_DIR_NAME = "delivery"
_TMP_PREFIX = ".dlv-tmp-"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DELIVERY_ID_RE = re.compile(r"^dlv_[0-9a-f]{32}$")
# ASCII 可打印单层名；路径分隔与控制字符一律拒绝。
_FILE_NAME_RE = re.compile(r"^[\x20-\x7e]{1,255}$")
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

_MANIFEST_KEYS = (
    "version",
    "project_id",
    "call_id",
    "run_id",
    "plan_id",
    "delivery_id",
    "files",
    "manifest_digest",
)
_FILE_ENTRY_KEYS = ("name", "bytes", "sha256")


def _fail(message: str) -> None:
    """抛出不含原文的校验错误。"""
    raise ValueError(message)


def _sha256_hex(data: bytes) -> str:
    """计算小写十六进制 SHA-256。"""
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> bytes:
    """规范 JSON：键排序、紧凑分隔、UTF-8。"""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _manifest_digest(manifest: dict[str, Any]) -> str:
    """清单摘要：排除 manifest_digest 自身后的规范 JSON。"""
    payload = {key: manifest[key] for key in manifest if key != "manifest_digest"}
    return _sha256_hex(_canonical_json(payload))


def _unique_fields(pairs: list[tuple[Any, Any]]) -> dict[str, Any]:
    """拒绝 JSON 对象中的重复字段。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("清单含有重复字段")
        result[key] = value
    return result


def _validate_project_id(project_id: Any) -> str:
    """校验项目 id，避免路径穿越。"""
    try:
        return projects._validate_project_id(project_id)
    except ValueError:
        _fail("项目 id 无效")
    raise AssertionError("unreachable")


def _validate_call_id(call_id: Any) -> str:
    """校验工单 id，拒绝 . / .. 与非法字符。"""
    try:
        cleaned = schema._check_id(call_id)
    except ValueError:
        _fail("工单 id 无效")
    if cleaned in (".", ".."):
        _fail("工单 id 无效")
    return cleaned


def _validate_run_id(run_id: Any) -> str:
    """校验轮次 id。"""
    try:
        return schema.validate_run_id(run_id)
    except ValueError:
        _fail("无效的 run_id")
    raise AssertionError("unreachable")


def _validate_plan_id(plan_id: Any) -> str:
    """校验 64 位小写 plan_id。"""
    if not isinstance(plan_id, str) or not _SHA256_RE.fullmatch(plan_id):
        _fail("plan_id 必须是 64 位小写 sha256")
    return plan_id


def _validate_delivery_id(delivery_id: Any) -> str:
    """校验 delivery_id 格式。"""
    if not isinstance(delivery_id, str) or not _DELIVERY_ID_RE.fullmatch(delivery_id):
        _fail("delivery_id 无效")
    return delivery_id


def _validate_filename(name: Any) -> str:
    """校验 ASCII 单层文件名，排除越界与保留名。"""
    if not isinstance(name, str) or not _FILE_NAME_RE.fullmatch(name):
        _fail("文件名必须是 ASCII 单层名")
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        _fail("文件名越界或非法")
    if name == MANIFEST_NAME or name.lower() == MANIFEST_NAME:
        _fail("文件名不能使用保留名")
    if name.startswith(_TMP_PREFIX):
        _fail("文件名非法")
    return name


def _validate_root(root: Any) -> Path:
    """协作根目录必须已存在。"""
    if not isinstance(root, Path):
        _fail("root 必须是 Path")
    if not root.exists() or not root.is_dir():
        _fail("协作根目录不存在")
    return root


def _run_rel_parts(project_id: str, call_id: str, run_id: str) -> tuple[str, ...]:
    """单轮产物目录相对段。"""
    return ("projects", project_id, "artifacts", call_id, "runs", run_id)


def _delivery_rel_parts(project_id: str, call_id: str, run_id: str) -> tuple[str, ...]:
    """已发布交付目录相对段。"""
    return _run_rel_parts(project_id, call_id, run_id) + (DELIVERY_DIR_NAME,)


def _normalize_files(files: Any) -> list[tuple[str, bytes]]:
    """校验输入文件表：类型、重名、个数与大小上限，并按名称排序。"""
    if not isinstance(files, dict):
        _fail("files 必须是字典")
    if len(files) > MAX_FILES:
        _fail("交付文件个数超出上限")
    seen_exact: set[str] = set()
    seen_fold: set[str] = set()
    total = 0
    items: list[tuple[str, bytes]] = []
    for raw_name, raw_data in files.items():
        name = _validate_filename(raw_name)
        folded = name.lower()
        if name in seen_exact or folded in seen_fold:
            _fail("交付文件名重复")
        seen_exact.add(name)
        seen_fold.add(folded)
        if not isinstance(raw_data, bytes):
            _fail("文件内容必须是 bytes")
        size = len(raw_data)
        if size > MAX_FILE_BYTES:
            _fail("单个交付文件超出大小上限")
        total += size
        if total > MAX_TOTAL_BYTES:
            _fail("交付文件总量超出上限")
        items.append((name, raw_data))
    items.sort(key=lambda item: item[0])
    return items


def _file_entries(items: list[tuple[str, bytes]]) -> list[dict[str, Any]]:
    """生成按名称排序的清单文件条目。"""
    entries: list[dict[str, Any]] = []
    for name, data in items:
        entries.append({"name": name, "bytes": len(data), "sha256": _sha256_hex(data)})
    return entries


def _validate_file_entry(entry: Any) -> dict[str, Any]:
    """校验清单中的单个文件元数据。"""
    if not isinstance(entry, dict):
        _fail("清单文件条目无效")
    if set(entry.keys()) != set(_FILE_ENTRY_KEYS):
        _fail("清单文件条目字段无效")
    name = _validate_filename(entry.get("name"))
    size = entry.get("bytes")
    digest = entry.get("sha256")
    if type(size) is not int or size < 0 or size > MAX_FILE_BYTES:
        _fail("清单文件大小无效")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        _fail("清单文件摘要无效")
    return {"name": name, "bytes": size, "sha256": digest}


def _validate_manifest(
    manifest: Any,
    *,
    project_id: str,
    call_id: str,
    run_id: str,
    require_digest: bool = True,
) -> dict[str, Any]:
    """全量校验交付清单元数据，不读取文件原文。"""
    if not isinstance(manifest, dict):
        _fail("交付清单必须是字典")
    keys = set(manifest.keys())
    expected = set(_MANIFEST_KEYS)
    if require_digest:
        if keys != expected:
            _fail("交付清单字段无效")
    else:
        if keys != (expected - {"manifest_digest"}):
            _fail("交付清单字段无效")
    version = manifest.get("version")
    if type(version) is not int or version != 1:
        _fail("交付清单 version 必须为 1")
    got_project = _validate_project_id(manifest.get("project_id"))
    got_call = _validate_call_id(manifest.get("call_id"))
    got_run = _validate_run_id(manifest.get("run_id"))
    got_plan = _validate_plan_id(manifest.get("plan_id"))
    got_delivery = _validate_delivery_id(manifest.get("delivery_id"))
    if got_project != project_id or got_call != call_id or got_run != run_id:
        _fail("交付清单与请求标识不一致")
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        _fail("交付清单 files 必须是数组")
    if len(raw_files) > MAX_FILES:
        _fail("交付文件个数超出上限")
    entries: list[dict[str, Any]] = []
    seen_exact: set[str] = set()
    seen_fold: set[str] = set()
    total = 0
    last_name: str | None = None
    for raw_entry in raw_files:
        entry = _validate_file_entry(raw_entry)
        name = entry["name"]
        folded = name.lower()
        if name in seen_exact or folded in seen_fold:
            _fail("交付文件名重复")
        if last_name is not None and name < last_name:
            _fail("交付清单文件必须按名称排序")
        seen_exact.add(name)
        seen_fold.add(folded)
        last_name = name
        total += entry["bytes"]
        if total > MAX_TOTAL_BYTES:
            _fail("交付文件总量超出上限")
        entries.append(entry)
    cleaned = {
        "version": 1,
        "project_id": got_project,
        "call_id": got_call,
        "run_id": got_run,
        "plan_id": got_plan,
        "delivery_id": got_delivery,
        "files": entries,
    }
    if require_digest:
        digest = manifest.get("manifest_digest")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            _fail("manifest_digest 必须是 64 位小写 sha256")
        expected_digest = _manifest_digest(cleaned)
        if digest != expected_digest:
            _fail("交付清单摘要校验失败")
        cleaned["manifest_digest"] = digest
    return cleaned


def _name_exists(dir_fd: int, name: str) -> bool:
    """不跟随链接检查目录项是否存在。"""
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _list_names(dir_fd: int) -> list[str]:
    """列出目录项名称，不跟随符号链接。"""
    names: list[str] = []
    with os.scandir(dir_fd) as iterator:
        for entry in iterator:
            names.append(entry.name)
    names.sort()
    return names


def _assert_safe_dir_fd(dir_fd: int, label: str) -> None:
    """确认 fd 指向当前用户拥有的目录。"""
    info = os.fstat(dir_fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        _fail(f"{label}权限或归属不安全")


def _write_exclusive(dir_fd: int, name: str, data: bytes) -> None:
    """在目录 fd 下以 O_NOFOLLOW|O_EXCL 写入普通文件并 fsync。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            _fail("临时交付文件安全校验失败")
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                _fail("写入交付文件失败")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_regular_file(dir_fd: int, name: str, *, max_bytes: int) -> bytes:
    """以 O_NOFOLLOW|O_NONBLOCK 读取独立普通文件，避免 FIFO 挂起。"""
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        _fail("交付文件缺失")
    except OSError:
        _fail("交付文件无法安全打开")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            _fail("交付路径包含特殊文件或目录")
        if info.st_nlink != 1:
            _fail("交付文件不能是硬链接")
        if info.st_uid != os.geteuid():
            _fail("交付文件归属不安全")
        if info.st_size > max_bytes:
            _fail("交付文件超出大小上限")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        _fail("交付文件超出大小上限")
    return data


def _remove_tree_at(parent_fd: int, name: str) -> None:
    """删除临时目录树；遇到链接只解除目录项，不跟随。"""
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            pass
        return
    try:
        child_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        return
    try:
        for child in _list_names(child_fd):
            _remove_tree_at(child_fd, child)
    finally:
        os.close(child_fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError:
        pass


def _load_disk_manifest(delivery_fd: int) -> dict[str, Any]:
    """安全读取并解析磁盘上的 manifest.json。"""
    raw = _read_regular_file(delivery_fd, MANIFEST_NAME, max_bytes=MAX_MANIFEST_BYTES)
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(text, object_pairs_hook=_unique_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        _fail("交付清单无法解析")
    if not isinstance(parsed, dict):
        _fail("交付清单必须是字典")
    return parsed


def _verify_delivery_dir(
    delivery_fd: int,
    manifest: dict[str, Any],
) -> dict[str, bytes]:
    """核对目录成员、文件类型、大小与摘要，返回文件内容。"""
    _assert_safe_dir_fd(delivery_fd, "交付目录")
    expected_names = {MANIFEST_NAME}
    for entry in manifest["files"]:
        expected_names.add(entry["name"])
    actual_names = set(_list_names(delivery_fd))
    if actual_names != expected_names:
        if expected_names - actual_names:
            _fail("交付文件缺失")
        _fail("交付目录包含未登记文件")
    disk_manifest = _load_disk_manifest(delivery_fd)
    cleaned_disk = _validate_manifest(
        disk_manifest,
        project_id=manifest["project_id"],
        call_id=manifest["call_id"],
        run_id=manifest["run_id"],
    )
    if cleaned_disk != manifest:
        _fail("磁盘清单与交付元数据不一致")
    result: dict[str, bytes] = {}
    total = 0
    for entry in manifest["files"]:
        data = _read_regular_file(delivery_fd, entry["name"], max_bytes=MAX_FILE_BYTES)
        if len(data) != entry["bytes"]:
            _fail("交付文件大小与清单不符")
        if _sha256_hex(data) != entry["sha256"]:
            _fail("交付文件摘要校验失败")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            _fail("交付文件总量超出上限")
        result[entry["name"]] = data
    return result


def publish(
    root: Path,
    project_id: str,
    call_id: str,
    run_id: str,
    plan_id: str,
    files: dict[str, bytes],
    *, verified_manifest: dict | None = None,
) -> dict:
    """将本轮多文件写入临时目录后原子发布；同一 run 禁止二次发布。"""
    trusted_root = _validate_root(root)
    clean_project = _validate_project_id(project_id)
    clean_call = _validate_call_id(call_id)
    clean_run = _validate_run_id(run_id)
    clean_plan = _validate_plan_id(plan_id)
    items = _normalize_files(files)
    unsigned = {
        "version": 1,
        "project_id": clean_project,
        "call_id": clean_call,
        "run_id": clean_run,
        "plan_id": clean_plan,
        "delivery_id": ("dlv_" + uuid.uuid4().hex if verified_manifest is None
                        else verified_manifest.get("delivery_id")),
        "files": _file_entries(items),
    }
    manifest = dict(unsigned)
    manifest["manifest_digest"] = _manifest_digest(unsigned)
    manifest = _validate_manifest(
        manifest,
        project_id=clean_project,
        call_id=clean_call,
        run_id=clean_run,
    )
    if verified_manifest is not None and manifest != verified_manifest:
        _fail("交付内容或授权摘要已改变")
    manifest_bytes = _canonical_json(manifest) + b"\n"
    rel_run = _run_rel_parts(clean_project, clean_call, clean_run)
    tmp_name: str | None = None
    try:
        with runners._walk_dir_fd(trusted_root, rel_run, create=True, mode=0o700) as run_fd:
            _assert_safe_dir_fd(run_fd, "轮次目录")
            if _name_exists(run_fd, DELIVERY_DIR_NAME):
                _fail("该轮次已发布交付，禁止覆盖")
            tmp_name = _TMP_PREFIX + uuid.uuid4().hex
            os.mkdir(tmp_name, 0o700, dir_fd=run_fd)
            tmp_fd = os.open(tmp_name, _DIR_FLAGS, dir_fd=run_fd)
            try:
                _assert_safe_dir_fd(tmp_fd, "临时交付目录")
                for name, data in items:
                    _write_exclusive(tmp_fd, name, data)
                _write_exclusive(tmp_fd, MANIFEST_NAME, manifest_bytes)
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            try:
                os.rename(tmp_name, DELIVERY_DIR_NAME, src_dir_fd=run_fd, dst_dir_fd=run_fd)
            except OSError:
                if _name_exists(run_fd, DELIVERY_DIR_NAME):
                    _fail("该轮次已发布交付，禁止覆盖")
                _fail("交付原子发布失败")
            tmp_name = None
            os.fsync(run_fd)
    except ValueError:
        raise
    except FileNotFoundError:
        _fail("无法创建交付目录")
    except PermissionError:
        _fail("交付目录权限或归属不安全")
    except OSError:
        _fail("交付发布失败")
    finally:
        if tmp_name is not None:
            try:
                with runners._walk_dir_fd(trusted_root, rel_run, create=False, mode=0o700) as run_fd:
                    _remove_tree_at(run_fd, tmp_name)
            except (OSError, ValueError, PermissionError):
                pass
    return manifest


def read_files(
    root: Path,
    project_id: str,
    call_id: str,
    run_id: str,
    delivery: dict,
) -> dict[str, bytes]:
    """按清单元数据全量校验并读取已发布文件，失败不暴露原文。"""
    trusted_root = _validate_root(root)
    clean_project = _validate_project_id(project_id)
    clean_call = _validate_call_id(call_id)
    clean_run = _validate_run_id(run_id)
    manifest = _validate_manifest(
        delivery,
        project_id=clean_project,
        call_id=clean_call,
        run_id=clean_run,
    )
    rel_delivery = _delivery_rel_parts(clean_project, clean_call, clean_run)
    try:
        with runners._walk_dir_fd(trusted_root, rel_delivery, create=False) as delivery_fd:
            return _verify_delivery_dir(delivery_fd, manifest)
    except ValueError:
        raise
    except FileNotFoundError:
        _fail("交付不存在或无法读取")
    except PermissionError:
        _fail("交付目录权限或归属不安全")
    except OSError:
        _fail("交付读取失败")
    raise AssertionError("unreachable")
