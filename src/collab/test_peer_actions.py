"""互发测试文件检查动作的单测。不访问路径、网络、收件箱或命令行。"""

from __future__ import annotations

import hashlib
import json
import unittest

from collab.peer_actions import inspect_file, verify_inspection

# 与实现约定一致：最大 512 KiB，允许空文件。
MAX_BYTES = 512 * 1024
REPORT_JSON = "report.json"
REPORT_TXT = "report.txt"
EXPECTED_NAMES = {REPORT_JSON, REPORT_TXT}

# 空文件的 SHA-256，用于独立核对，不依赖被测实现。
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _sha256_hex(data: bytes) -> str:
    """独立计算小写十六进制 SHA-256。"""
    return hashlib.sha256(data).hexdigest()


def _is_utf8(data: bytes) -> bool:
    """严格按 UTF-8 解码，失败即为非 UTF-8。"""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_binary(data: bytes) -> bool:
    """二进制：含 NUL、含除 TAB/LF/CR 外的 C0 控制符或 DEL，或不是合法 UTF-8。"""
    if b"\x00" in data:
        return True
    for byte in data:
        if byte < 32 and byte not in (9, 10, 13):
            return True
        if byte == 127:
            return True
    return not _is_utf8(data)


def _count_lines(data: bytes) -> int | None:
    """文本行数：空文件为 0；仅 CR/LF/CRLF 算换行；末行无换行仍计 1 行。二进制返回 None。"""
    if _is_binary(data):
        return None
    if not data:
        return 0
    text = data.decode("utf-8")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.count("\n") + (0 if normalized.endswith("\n") else 1)


def _canonical_json_bytes(payload: dict) -> bytes:
    """规范 JSON：键排序、紧凑分隔、ASCII 转义、末尾换行。"""
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8") + b"\n"


def _expected_report(data: bytes) -> dict:
    """按公开规则独立构造期望的 report.json 对象。"""
    binary = _is_binary(data)
    return {
        "binary": binary,
        "bytes": len(data),
        "lines": _count_lines(data),
        "sha256": _sha256_hex(data),
        "utf8": _is_utf8(data),
        "version": 1,
    }


class PeerActionsTests(unittest.TestCase):
    def _inspect(self, data: bytes) -> dict[str, bytes]:
        files = inspect_file(data)
        self.assertIsInstance(files, dict)
        self.assertEqual(set(files), EXPECTED_NAMES)
        for name, content in files.items():
            self.assertIsInstance(name, str)
            self.assertIsInstance(content, bytes)
            self.assertGreater(len(content), 0)
        return files

    def _load_json(self, files: dict[str, bytes]) -> dict:
        raw = files[REPORT_JSON]
        self.assertTrue(raw.endswith(b"\n"))
        self.assertNotIn(b"\r", raw)
        parsed = json.loads(raw.decode("utf-8"))
        self.assertIsInstance(parsed, dict)
        return parsed

    def _assert_reports_match_rules(self, data: bytes) -> dict[str, bytes]:
        files = self._inspect(data)
        expected = _expected_report(data)
        parsed = self._load_json(files)
        self.assertEqual(parsed, expected)
        self.assertEqual(files[REPORT_JSON], _canonical_json_bytes(expected))
        self.assertEqual(parsed["version"], 1)
        self.assertIsInstance(parsed["utf8"], bool)
        self.assertIsInstance(parsed["binary"], bool)
        self.assertEqual(parsed["bytes"], len(data))
        self.assertEqual(parsed["sha256"], _sha256_hex(data))
        self.assertRegex(parsed["sha256"], r"^[0-9a-f]{64}$")
        if expected["binary"]:
            self.assertIsNone(parsed["lines"])
        else:
            self.assertIsInstance(parsed["lines"], int)
            self.assertGreaterEqual(parsed["lines"], 0)
        text = files[REPORT_TXT].decode("utf-8")
        self.assertTrue(files[REPORT_TXT].endswith(b"\n"))
        self.assertNotIn(b"\r", files[REPORT_TXT])
        self.assertIn("文件检查报告", text)
        self.assertIn("版本", text)
        self.assertIn("字节数", text)
        self.assertIn("SHA-256", text)
        self.assertIn(parsed["sha256"], text)
        self.assertIn(str(parsed["bytes"]), text)
        self.assertIn("UTF-8", text)
        if parsed["utf8"]:
            self.assertIn("是", text)
        else:
            self.assertIn("否", text)
        if parsed["binary"]:
            self.assertIn("二进制", text)
            self.assertIn("不适用", text)
        else:
            self.assertIn("文本", text)
            self.assertIn(str(parsed["lines"]), text)
        verify_inspection(data, files)
        return files

    def _assert_no_payload_or_path(self, data: bytes, files: dict[str, bytes], marker: bytes) -> None:
        blob = files[REPORT_JSON] + files[REPORT_TXT]
        self.assertNotIn(marker, blob)
        if data:
            self.assertNotIn(data, blob)
        for forbidden in (b"/tmp/", b"C:\\", b"\\Users\\", b"file://", b"src/collab"):
            self.assertNotIn(forbidden, blob)

    def test_empty_file_is_utf8_text_with_zero_lines(self) -> None:
        files = self._assert_reports_match_rules(b"")
        parsed = self._load_json(files)
        self.assertEqual(parsed["bytes"], 0)
        self.assertEqual(parsed["sha256"], EMPTY_SHA256)
        self.assertTrue(parsed["utf8"])
        self.assertFalse(parsed["binary"])
        self.assertEqual(parsed["lines"], 0)

    def test_ascii_lf_text_counts_lines(self) -> None:
        data = b"alpha\nbeta\n"
        files = self._assert_reports_match_rules(data)
        self.assertEqual(self._load_json(files)["lines"], 2)

    def test_text_without_trailing_newline_counts_last_line(self) -> None:
        data = b"alpha\nbeta"
        files = self._assert_reports_match_rules(data)
        self.assertEqual(self._load_json(files)["lines"], 2)

    def test_single_newline_is_one_line(self) -> None:
        files = self._assert_reports_match_rules(b"\n")
        self.assertEqual(self._load_json(files)["lines"], 1)

    def test_crlf_and_cr_are_normalized_as_line_breaks(self) -> None:
        crlf = self._assert_reports_match_rules(b"alpha\r\nbeta\r\n")
        cr_only = self._assert_reports_match_rules(b"alpha\rbeta\r")
        mixed = self._assert_reports_match_rules(b"alpha\r\nbeta\rgamma\n")
        self.assertEqual(self._load_json(crlf)["lines"], 2)
        self.assertEqual(self._load_json(cr_only)["lines"], 2)
        self.assertEqual(self._load_json(mixed)["lines"], 3)

    def test_unicode_line_separators_are_not_counted_as_breaks(self) -> None:
        data = "alpha\u2028beta\u2029gamma".encode("utf-8")
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertFalse(parsed["binary"])
        self.assertEqual(parsed["lines"], 1)

    def test_utf8_chinese_text_is_readable_and_counted(self) -> None:
        data = "第一行\n第二行：协作互通\n".encode("utf-8")
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertTrue(parsed["utf8"])
        self.assertFalse(parsed["binary"])
        self.assertEqual(parsed["lines"], 2)
        self._assert_no_payload_or_path(data, files, "协作互通".encode("utf-8"))

    def test_utf8_bom_is_text_and_does_not_add_a_line(self) -> None:
        data = b"\xef\xbb\xbfhello\n"
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertTrue(parsed["utf8"])
        self.assertFalse(parsed["binary"])
        self.assertEqual(parsed["lines"], 1)

    def test_gbk_chinese_is_binary_because_not_utf8(self) -> None:
        data = "中文编码".encode("gbk")
        self.assertFalse(_is_utf8(data))
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertFalse(parsed["utf8"])
        self.assertTrue(parsed["binary"])
        self.assertIsNone(parsed["lines"])
        self._assert_no_payload_or_path(data, files, data)

    def test_nul_byte_is_binary_even_if_utf8(self) -> None:
        data = b"hello\x00world\n"
        self.assertTrue(_is_utf8(data))
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertTrue(parsed["utf8"])
        self.assertTrue(parsed["binary"])
        self.assertIsNone(parsed["lines"])

    def test_invalid_utf8_is_binary(self) -> None:
        data = b"\xff\xfe\xfd"
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertFalse(parsed["utf8"])
        self.assertTrue(parsed["binary"])
        self.assertIsNone(parsed["lines"])

    def test_c0_control_and_del_are_binary(self) -> None:
        for data in (b"a\x01b", b"a\x0bb", b"a\x0cb", b"a\x7fb"):
            files = self._assert_reports_match_rules(data)
            parsed = self._load_json(files)
            self.assertTrue(parsed["binary"])
            self.assertIsNone(parsed["lines"])

    def test_tab_is_allowed_in_text(self) -> None:
        data = b"a\tb\n"
        files = self._assert_reports_match_rules(data)
        parsed = self._load_json(files)
        self.assertFalse(parsed["binary"])
        self.assertEqual(parsed["lines"], 1)

    def test_max_size_is_accepted_and_oversize_is_rejected(self) -> None:
        accepted = b"a" * MAX_BYTES
        files = self._assert_reports_match_rules(accepted)
        self.assertEqual(self._load_json(files)["bytes"], MAX_BYTES)
        with self.assertRaises(ValueError):
            inspect_file(b"a" * (MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            verify_inspection(b"a" * (MAX_BYTES + 1), files)

    def test_inspect_is_deterministic(self) -> None:
        data = "确定性\r\n检查\n".encode("utf-8")
        first = inspect_file(data)
        second = inspect_file(data)
        self.assertEqual(first, second)
        self.assertEqual(first[REPORT_JSON], second[REPORT_JSON])
        self.assertEqual(first[REPORT_TXT], second[REPORT_TXT])

    def test_reports_omit_original_content_and_paths(self) -> None:
        marker = "原文不应出现XYZ".encode("utf-8")
        data = b"prefix-" + marker + b"-suffix\n"
        files = self._assert_reports_match_rules(data)
        self._assert_no_payload_or_path(data, files, marker)

    def test_json_is_canonical_and_sorted(self) -> None:
        files = self._inspect(b"canon\n")
        raw = files[REPORT_JSON]
        parsed = json.loads(raw.decode("ascii"))
        self.assertEqual(list(parsed), sorted(parsed))
        self.assertEqual(raw, _canonical_json_bytes(parsed))
        self.assertNotIn(b" ", raw.replace(b"\n", b""))

    def test_verify_accepts_matching_files(self) -> None:
        data = b"ok\n"
        files = inspect_file(data)
        self.assertIsNone(verify_inspection(data, files))

    def test_verify_rejects_missing_files(self) -> None:
        data = b"missing\n"
        files = inspect_file(data)
        with self.assertRaises(ValueError):
            verify_inspection(data, {REPORT_JSON: files[REPORT_JSON]})
        with self.assertRaises(ValueError):
            verify_inspection(data, {REPORT_TXT: files[REPORT_TXT]})
        with self.assertRaises(ValueError):
            verify_inspection(data, {})

    def test_verify_rejects_extra_files(self) -> None:
        data = b"extra\n"
        files = dict(inspect_file(data))
        files["extra.bin"] = b"nope"
        with self.assertRaises(ValueError):
            verify_inspection(data, files)

    def test_verify_rejects_tampered_json_or_txt(self) -> None:
        data = b"tamper\n"
        files = inspect_file(data)
        bad_json = dict(files)
        bad_json[REPORT_JSON] = files[REPORT_JSON].replace(b'"bytes":7', b'"bytes":8')
        self.assertNotEqual(bad_json[REPORT_JSON], files[REPORT_JSON])
        with self.assertRaises(ValueError):
            verify_inspection(data, bad_json)
        bad_txt = dict(files)
        bad_txt[REPORT_TXT] = files[REPORT_TXT] + "篡改\n".encode("utf-8")
        with self.assertRaises(ValueError):
            verify_inspection(data, bad_txt)

    def test_verify_rejects_noncanonical_but_equivalent_json(self) -> None:
        data = b"pretty\n"
        files = inspect_file(data)
        parsed = json.loads(files[REPORT_JSON].decode("ascii"))
        pretty = dict(files)
        pretty[REPORT_JSON] = (json.dumps(parsed, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.assertNotEqual(pretty[REPORT_JSON], files[REPORT_JSON])
        with self.assertRaises(ValueError):
            verify_inspection(data, pretty)

    def test_verify_rejects_internally_consistent_but_wrong_payload(self) -> None:
        original = b"original-payload\n"
        other = b"other-payload\n"
        forged = inspect_file(other)
        with self.assertRaises(ValueError):
            verify_inspection(original, forged)

    def test_verify_rejects_wrong_types(self) -> None:
        data = b"types\n"
        files = inspect_file(data)
        with self.assertRaises(ValueError):
            inspect_file("types\n")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            verify_inspection("types\n", files)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            verify_inspection(data, [("report.json", files[REPORT_JSON])])  # type: ignore[arg-type]
        bad_value = dict(files)
        bad_value[REPORT_JSON] = files[REPORT_JSON].decode("ascii")  # type: ignore[assignment]
        with self.assertRaises(ValueError):
            verify_inspection(data, bad_value)

    def test_verify_is_independent_of_caller_supplied_digest(self) -> None:
        data = b"independent\n"
        files = inspect_file(data)
        parsed = json.loads(files[REPORT_JSON].decode("ascii"))
        parsed["sha256"] = "0" * 64
        forged_txt_lines = files[REPORT_TXT].decode("utf-8").replace(
            _sha256_hex(data), "0" * 64
        )
        forged = {
            REPORT_JSON: _canonical_json_bytes(parsed),
            REPORT_TXT: forged_txt_lines.encode("utf-8"),
        }
        with self.assertRaises(ValueError):
            verify_inspection(data, forged)


if __name__ == "__main__":
    unittest.main()
