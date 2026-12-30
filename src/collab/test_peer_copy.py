"""peer_copy 独立副本落盘与统一 diff 的单测（全部在 TemporaryDirectory 内进行）。"""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collab import peer_copy
from collab.peer_copy import DuplicateRunError, PeerCopyError, diff_text, materialize

# 测试用固定运行号。
RUN = "run_" + "0123456789abcdef" * 2
RUN2 = "run_" + "f" * 32


def _mode(path: Path) -> int:
    """返回不跟随符号链接的权限位。"""
    return stat.S_IMODE(os.lstat(path).st_mode)


class MaterializeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base = self.root / ".collab_peers"
        self.base.mkdir(mode=0o700)
        os.chmod(self.base, 0o700)

    def tearDown(self) -> None:
        # 恢复可写权限，确保 TemporaryDirectory 能清理。
        for dirpath, dirnames, _ in os.walk(self.root):
            for d in dirnames:
                p = os.path.join(dirpath, d)
                if not os.path.islink(p):
                    os.chmod(p, 0o700)
        self._tmp.cleanup()

    def test_writes_snapshots_with_private_modes(self) -> None:
        before = {"a.txt": b"one\n", "empty": b""}
        after = {"a.txt": b"one\ntwo\n", "New_file-1.py": "中文\n".encode("utf-8")}
        run_dir = materialize(self.base, RUN, before, after)
        self.assertEqual(run_dir, self.base / "copies" / RUN)
        for d in (self.base / "copies", run_dir, run_dir / "before", run_dir / "after"):
            self.assertTrue(stat.S_ISDIR(os.lstat(d).st_mode))
            self.assertEqual(_mode(d), 0o700, d)
        self.assertEqual(sorted(os.listdir(run_dir)), ["after", "before"])
        for side, files in (("before", before), ("after", after)):
            self.assertEqual(sorted(os.listdir(run_dir / side)), sorted(files))
            for name, data in files.items():
                p = run_dir / side / name
                self.assertTrue(stat.S_ISREG(os.lstat(p).st_mode))
                self.assertEqual(_mode(p), 0o600)
                self.assertEqual(p.read_bytes(), data)

    def test_modes_independent_of_umask(self) -> None:
        for umask in (0o000, 0o077):
            old = os.umask(umask)
            try:
                run_id = "run_" + ("%x" % umask).rjust(32, "0")
                run_dir = materialize(self.base, run_id, {"x": b"1\n"}, {"x": b"2\n"})
            finally:
                os.umask(old)
            self.assertEqual(_mode(run_dir), 0o700)
            self.assertEqual(_mode(run_dir / "after"), 0o700)
            self.assertEqual(_mode(run_dir / "after" / "x"), 0o600)

    def test_accepts_str_base_and_bytearray(self) -> None:
        run_dir = materialize(str(self.base), RUN, {}, {"x": bytearray(b"hi")})
        self.assertEqual((run_dir / "after" / "x").read_bytes(), b"hi")
        self.assertEqual(os.listdir(run_dir / "before"), [])

    def test_duplicate_run_rejected_and_original_untouched(self) -> None:
        run_dir = materialize(self.base, RUN, {"x": b"old\n"}, {"x": b"new\n"})
        with self.assertRaises(DuplicateRunError):
            materialize(self.base, RUN, {"y": b"1\n"}, {"y": b"2\n"})
        self.assertEqual(sorted(os.listdir(run_dir / "after")), ["x"])
        self.assertEqual((run_dir / "after" / "x").read_bytes(), b"new\n")

    def test_existing_run_symlink_is_duplicate_and_not_followed(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        (self.base / "copies").mkdir(mode=0o700)
        os.symlink(elsewhere, self.base / "copies" / RUN)
        with self.assertRaises(DuplicateRunError):
            materialize(self.base, RUN, {}, {"x": b"1\n"})
        self.assertEqual(os.listdir(elsewhere), [])

    def test_copies_symlink_rejected(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        os.symlink(elsewhere, self.base / "copies")
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, {}, {"x": b"1\n"})
        self.assertEqual(os.listdir(elsewhere), [])

    def test_copies_regular_file_rejected(self) -> None:
        (self.base / "copies").write_bytes(b"")
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, {}, {"x": b"1\n"})

    def test_copies_with_loose_mode_rejected(self) -> None:
        (self.base / "copies").mkdir()
        os.chmod(self.base / "copies", 0o755)
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, {}, {"x": b"1\n"})
        self.assertEqual(os.listdir(self.base / "copies"), [])

    def test_base_must_be_private_existing_real_dir(self) -> None:
        # 目录名不对
        other = self.root / "peers"
        other.mkdir(mode=0o700)
        with self.assertRaises(PeerCopyError):
            materialize(other, RUN, {}, {"x": b"1\n"})
        # 不存在
        with self.assertRaises(PeerCopyError):
            materialize(self.root / "missing" / ".collab_peers", RUN, {}, {"x": b"1\n"})
        # 符号链接
        link_parent = self.root / "link"
        link_parent.mkdir(mode=0o700)
        os.symlink(self.base, link_parent / ".collab_peers")
        with self.assertRaises(PeerCopyError):
            materialize(link_parent / ".collab_peers", RUN, {}, {"x": b"1\n"})
        self.assertFalse((self.base / "copies").exists())
        # 普通文件
        file_parent = self.root / "file"
        file_parent.mkdir(mode=0o700)
        (file_parent / ".collab_peers").write_bytes(b"")
        with self.assertRaises(PeerCopyError):
            materialize(file_parent / ".collab_peers", RUN, {}, {"x": b"1\n"})
        # 权限过宽
        os.chmod(self.base, 0o755)
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, {}, {"x": b"1\n"})
        self.assertFalse((self.base / "copies").exists())

    def test_invalid_run_ids_rejected_before_touching_disk(self) -> None:
        bad = [
            "run_" + "a" * 31,
            "run_" + "a" * 33,
            "run_" + "A" * 32,
            "RUN_" + "a" * 32,
            "a" * 32,
            "run_" + "a" * 32 + "\n",
            "../run_" + "a" * 32,
            "run_" + "a" * 32 + "/x",
            "",
            None,
            b"run_" + b"a" * 32,
        ]
        for run_id in bad:
            with self.subTest(run_id=run_id):
                with self.assertRaises(PeerCopyError):
                    materialize(self.base, run_id, {}, {"x": b"1\n"})  # type: ignore[arg-type]
        self.assertFalse((self.base / "copies").exists())

    def test_invalid_names_rejected(self) -> None:
        bad = [
            "",
            ".hidden",
            "..",
            ".",
            "../x",
            "a/b",
            "a\\b",
            "/abs",
            "-x",
            "_x",
            "a b",
            "a\n",
            "x" * 65,
            "中文.txt",
            "manifest.json",
            "MANIFEST.JSON",
            "Manifest.Json",
            1,
            b"x",
        ]
        for name in bad:
            with self.subTest(name=name):
                with self.assertRaises(PeerCopyError):
                    materialize(self.base, RUN, {}, {name: b"1\n"})  # type: ignore[dict-item]
                with self.assertRaises(PeerCopyError):
                    materialize(self.base, RUN, {name: b"1\n"}, {})  # type: ignore[dict-item]
        self.assertFalse((self.base / "copies").exists())
        # 边界：64 字符与点号结尾合法
        materialize(self.base, RUN, {}, {"x" * 64: b"", "a..": b"", "0": b""})

    def test_case_collisions_rejected(self) -> None:
        cases = [
            ({"A.txt": b"1", "a.txt": b"2"}, {}),
            ({}, {"Readme": b"1", "README": b"2"}),
            ({"File": b"1"}, {"file": b"1"}),
        ]
        for before, after in cases:
            with self.subTest(before=before, after=after):
                with self.assertRaises(PeerCopyError):
                    materialize(self.base, RUN, before, after)
        self.assertFalse((self.base / "copies").exists())

    def test_untrusted_content_rejected(self) -> None:
        bad = [
            {"x": "text"},
            {"x": None},
            {"x": memoryview(b"1")},
            {"x": b"\xff\xfe"},
            {"x": b"a\x00b"},
            {"x": b"\xed\xa0\x80"},
        ]
        for files in bad:
            with self.subTest(files=files):
                with self.assertRaises(PeerCopyError):
                    materialize(self.base, RUN, {}, files)  # type: ignore[arg-type]
        for not_map in ([("x", b"1")], None, "x"):
            with self.assertRaises(PeerCopyError):
                materialize(self.base, RUN, not_map, {})  # type: ignore[arg-type]
        self.assertFalse((self.base / "copies").exists())

    def test_size_limits(self) -> None:
        too_many = {"f%d" % i: b"" for i in range(peer_copy.MAX_FILES + 1)}
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, too_many, {})
        with self.assertRaises(PeerCopyError):
            materialize(self.base, RUN, {}, {"big": b"a" * (peer_copy.MAX_FILE_BYTES + 1)})
        with mock.patch.object(peer_copy, "MAX_TOTAL_BYTES", 10):
            with self.assertRaises(PeerCopyError):
                materialize(self.base, RUN, {}, {"a": b"123456", "b": b"123456"})
        self.assertFalse((self.base / "copies").exists())

    def test_failure_cleans_only_own_run_dir(self) -> None:
        sibling = materialize(self.base, RUN2, {"keep": b"1\n"}, {"keep": b"2\n"})
        real_write = peer_copy._write_all
        calls = []

        def flaky(fd: int, data: bytes) -> None:
            calls.append(data)
            if len(calls) == 3:
                raise OSError(28, "No space left on device")
            real_write(fd, data)

        with mock.patch.object(peer_copy, "_write_all", side_effect=flaky):
            with self.assertRaises(PeerCopyError):
                materialize(self.base, RUN, {"a": b"1", "b": b"2"}, {"a": b"3", "b": b"4"})
        self.assertEqual(len(calls), 3)
        self.assertFalse(os.path.lexists(self.base / "copies" / RUN))
        self.assertEqual(os.listdir(self.base / "copies"), [RUN2])
        self.assertEqual((sibling / "after" / "keep").read_bytes(), b"2\n")
        # 清理干净后同一运行号可以重新落盘。
        run_dir = materialize(self.base, RUN, {"a": b"1"}, {"a": b"3"})
        self.assertEqual((run_dir / "after" / "a").read_bytes(), b"3")

    def test_failure_keeps_foreign_content(self) -> None:
        real_write = peer_copy._write_all

        def intrude(fd: int, data: bytes) -> None:
            real_write(fd, data)
            # 模拟写入期间有外来文件出现在运行目录中。
            (self.base / "copies" / RUN / "foreign").write_bytes(b"x")
            raise OSError(5, "I/O error")

        with mock.patch.object(peer_copy, "_write_all", side_effect=intrude):
            with self.assertRaises(PeerCopyError):
                materialize(self.base, RUN, {"a": b"1"}, {})
        run_dir = self.base / "copies" / RUN
        self.assertEqual(os.listdir(run_dir), ["foreign"])
        self.assertEqual((run_dir / "foreign").read_bytes(), b"x")

    def test_input_snapshot_is_copied(self) -> None:
        data = bytearray(b"orig")
        files = {"x": data}
        run_dir = materialize(self.base, RUN, {}, files)
        data[:] = b"changed"
        self.assertEqual((run_dir / "after" / "x").read_bytes(), b"orig")


class DiffTextTests(unittest.TestCase):
    def test_modification(self) -> None:
        out = diff_text({"a.txt": b"one\ntwo\n"}, {"a.txt": b"one\nTWO\n"})
        self.assertEqual(out, "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n")

    def test_added_and_deleted_files(self) -> None:
        out = diff_text({"d": b"z\n"}, {"n.txt": b"x\ny\n"})
        self.assertEqual(
            out,
            "--- a/d\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n"
            "--- /dev/null\n+++ b/n.txt\n@@ -0,0 +1,2 @@\n+x\n+y\n",
        )

    def test_added_empty_file_emits_header(self) -> None:
        self.assertEqual(diff_text({}, {"e": b""}), "--- /dev/null\n+++ b/e\n")

    def test_no_newline_at_end(self) -> None:
        out = diff_text({"f": b"a\nb"}, {"f": b"a\nc"})
        self.assertEqual(
            out,
            "--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n a\n"
            "-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file\n",
        )
        out = diff_text({"f": b"a"}, {"f": b"a\n"})
        self.assertEqual(out, "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+a\n")
        out = diff_text({}, {"f": b"x"})
        self.assertEqual(out, "--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+x\n\\ No newline at end of file\n")

    def test_unchanged_and_sorted(self) -> None:
        self.assertEqual(diff_text({"x": b"1\n"}, {"x": b"1\n"}), "")
        self.assertEqual(diff_text({}, {}), "")
        out = diff_text({"b": b"1\n", "same": b"s\n"}, {"a": b"1\n", "b": b"2\n", "same": b"s\n"})
        self.assertLess(out.index("+++ b/a"), out.index("+++ b/b"))
        self.assertNotIn("same", out)

    def test_utf8_and_crlf_preserved(self) -> None:
        out = diff_text({"c": "旧\r\n同\r\n".encode("utf-8")}, {"c": "新\r\n同\r\n".encode("utf-8")})
        self.assertEqual(out, "--- a/c\n+++ b/c\n@@ -1,2 +1,2 @@\n-旧\r\n+新\r\n 同\r\n")
        # \r 与 \u2028 等不视为换行
        out = diff_text({"c": "a\u2028b\rc\n".encode("utf-8")}, {"c": b"x\n"})
        self.assertIn("-a\u2028b\rc\n", out)

    def test_output_limited_to_96_kib(self) -> None:
        line = "中" * 40 + "\n"
        big = (line * 3000).encode("utf-8")
        out = diff_text({}, {"big": big})
        size = len(out.encode("utf-8"))
        self.assertLessEqual(size, peer_copy.MAX_DIFF_BYTES)
        self.assertGreater(size, peer_copy.MAX_DIFF_BYTES - 200)
        self.assertTrue(out.endswith(peer_copy.DIFF_TRUNCATED))
        body = out[: -len(peer_copy.DIFF_TRUNCATED)]
        self.assertTrue(body.startswith("--- /dev/null\n+++ b/big\n"))
        self.assertTrue(body.endswith("\n"))
        # 恰好等于上限时不截断
        small = diff_text({}, {"s": b"x\n"})
        with mock.patch.object(peer_copy, "MAX_DIFF_BYTES", len(small.encode("utf-8"))):
            self.assertEqual(diff_text({}, {"s": b"x\n"}), small)

    def test_invalid_inputs_rejected(self) -> None:
        cases = [
            ({"../x": b""}, {}),
            ({}, {"manifest.json": b""}),
            ({"A": b""}, {"a": b""}),
            ({}, {"x": b"\xff"}),
            ({}, {"x": b"\x00"}),
            ({}, {"x": "str"}),
            (None, {}),
        ]
        for before, after in cases:
            with self.subTest(before=before, after=after):
                with self.assertRaises(PeerCopyError):
                    diff_text(before, after)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
