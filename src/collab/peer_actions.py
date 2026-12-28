"""本机与异机互发测试文件的确定性检查动作。

只根据输入字节生成 report.json 与 report.txt，不处理路径、命令行、网络或其它动作。
输出不含原文与路径，便于对端按同一规则独立复算并逐字节比对。
"""

from __future__ import annotations

import hashlib
import json

# 最大输入 512 KiB（按 1024 进制），允许空文件。
MAX_BYTES = 512 * 1024

# 固定交付文件名，对端按此集合验收，缺少或额外文件均拒绝。
REPORT_JSON = "report.json"
REPORT_TXT = "report.txt"
_EXPECTED_NAMES = frozenset((REPORT_JSON, REPORT_TXT))

# 文本允许的控制字节：TAB(9)、LF(10)、CR(13)。其余 C0 与 DEL 视为二进制。
_TEXT_CONTROL_BYTES = frozenset((9, 10, 13))


def _require_bytes(data: object, *, label: str) -> bytes:
    """校验输入必须是 bytes，且长度不超过上限。"""
    if not isinstance(data, bytes):
        raise ValueError("%s必须是字节内容" % label)
    if len(data) > MAX_BYTES:
        raise ValueError("输入超过 512 KiB 上限")
    return data


def _sha256_hex(data: bytes) -> str:
    """计算小写十六进制 SHA-256，跨 Python 与系统结果一致。"""
    return hashlib.sha256(data).hexdigest()


def _is_utf8(data: bytes) -> bool:
    """严格按 UTF-8 解码；中文须为 UTF-8，GBK 等其它编码视为非 UTF-8。"""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_binary(data: bytes) -> bool:
    """判定二进制：含 NUL、含非法控制字节，或不是合法 UTF-8。"""
    if b"\x00" in data:
        return True
    for byte in data:
        if byte < 32 and byte not in _TEXT_CONTROL_BYTES:
            return True
        if byte == 127:
            return True
    return not _is_utf8(data)


def _count_lines(data: bytes) -> int | None:
    """统计文本行数。

    规则：二进制返回 None；空文件为 0；仅把 CR、LF、CRLF 当作换行；
    末行没有换行符时仍计 1 行。U+2028 等 Unicode 分隔符不当作换行。
    """
    if _is_binary(data):
        return None
    if not data:
        return 0
    text = data.decode("utf-8")
    # 先折叠 CRLF，再把剩余 CR 规范成 LF，避免 Windows/旧 Mac 换行造成跨系统差异。
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.count("\n") + (0 if normalized.endswith("\n") else 1)


def _canonical_json(payload: dict) -> bytes:
    """规范 JSON：键排序、紧凑分隔、ASCII 转义、禁止 NaN，末尾一个 LF。"""
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8") + b"\n"


def _build_report_object(data: bytes) -> dict:
    """根据原始字节构造报告对象，字段全部由内容本身决定。"""
    return {
        "binary": _is_binary(data),
        "bytes": len(data),
        "lines": _count_lines(data),
        "sha256": _sha256_hex(data),
        "utf8": _is_utf8(data),
        "version": 1,
    }


def _build_report_text(report: dict) -> bytes:
    """生成可读的中文报告，只写摘要字段，不回写原文或路径。"""
    utf8_label = "是" if report["utf8"] else "否"
    kind_label = "二进制" if report["binary"] else "文本"
    lines_label = "不适用" if report["lines"] is None else str(report["lines"])
    text = (
        "文件检查报告\n"
        "版本: %s\n"
        "字节数: %s\n"
        "SHA-256: %s\n"
        "UTF-8: %s\n"
        "类型: %s\n"
        "行数: %s\n"
    ) % (
        report["version"],
        report["bytes"],
        report["sha256"],
        utf8_label,
        kind_label,
        lines_label,
    )
    return text.encode("utf-8")


def inspect_file(data: bytes) -> dict[str, bytes]:
    """检查测试文件字节，返回 report.json 与 report.txt 的确定性内容。"""
    payload = _require_bytes(data, label="输入")
    report = _build_report_object(payload)
    return {
        REPORT_JSON: _canonical_json(report),
        REPORT_TXT: _build_report_text(report),
    }


def verify_inspection(data: bytes, files: dict[str, bytes]) -> None:
    """按原始字节独立复算报告，并与交付文件逐字节比对。不一致则抛出 ValueError。"""
    expected = inspect_file(data)
    if not isinstance(files, dict):
        raise ValueError("交付文件必须是字典")
    if set(files) != _EXPECTED_NAMES:
        raise ValueError("交付文件缺少、多余或名称不符")
    for name in (REPORT_JSON, REPORT_TXT):
        content = files[name]
        if not isinstance(content, bytes):
            raise ValueError("交付内容必须是字节")
        if content != expected[name]:
            raise ValueError("交付内容与独立复算结果不一致")
