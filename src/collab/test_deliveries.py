"""本机单轮不可变多文件交付的独立单测。"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import tempfile
import unittest
from pathlib import Path

from collab import deliveries


# 测试用固定 64 位 plan_id。
PLAN_ID = hashlib.sha256(b"plan-v1").hexdigest()
PROJECT_ID = "default"
CALL_ID = "20261221T112700-agy-call-abcd1234"
RUN_ID = "run_20261221T112700Z_ab12cd34"


class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo = Path(__file__).resolve().parents[2]
        self._tmp = tempfile.TemporaryDirectory(dir=self._repo)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish(self, files: dict[str, bytes], **overrides) -> dict:
        payload = {
            "root": self.root,
            "project_id": PROJECT_ID,
            "call_id": CALL_ID,
            "run_id": RUN_ID,
            "plan_id": PLAN_ID,
            "files": files,
        }
        payload.update(overrides)
        return deliveries.publish(**payload)

    def _read(self, delivery: dict, **overrides) -> dict[str, bytes]:
        payload = {
            "root": self.root,
            "project_id": PROJECT_ID,
            "call_id": CALL_ID,
            "run_id": RUN_ID,
            "delivery": delivery,
        }
        payload.update(overrides)
        return deliveries.read_files(**payload)

    def _delivery_dir(self, run_id: str = RUN_ID) -> Path:
        return (
            self.root
            / "projects"
            / PROJECT_ID
            / "artifacts"
            / CALL_ID
            / "runs"
            / run_id
            / "delivery"
        )

    def test_publish_and_read_distinct_binaries(self) -> None:
        files = {
            "zeta.bin": b"\x00\xff\xfe binary-b",
            "alpha.bin": b"\x89PNG\r\n\x1a\n\x00binary-a",
            "empty.bin": b"",
        }
        manifest = self._publish(files)
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["project_id"], PROJECT_ID)
        self.assertEqual(manifest["call_id"], CALL_ID)
        self.assertEqual(manifest["run_id"], RUN_ID)
        self.assertEqual(manifest["plan_id"], PLAN_ID)
        self.assertRegex(manifest["delivery_id"], r"^dlv_[0-9a-f]{32}$")
        self.assertRegex(manifest["manifest_digest"], r"^[0-9a-f]{64}$")
        names = [entry["name"] for entry in manifest["files"]]
        self.assertEqual(names, ["alpha.bin", "empty.bin", "zeta.bin"])
        for entry in manifest["files"]:
            data = files[entry["name"]]
            self.assertEqual(entry["bytes"], len(data))
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
        unsigned = {key: manifest[key] for key in manifest if key != "manifest_digest"}
        digest = hashlib.sha256(
            json.dumps(unsigned, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.assertEqual(manifest["manifest_digest"], digest)
        loaded = self._read(manifest)
        self.assertEqual(loaded, files)
        disk = self._delivery_dir()
        self.assertTrue((disk / "manifest.json").is_file())
        self.assertEqual((disk / "alpha.bin").read_bytes(), files["alpha.bin"])

    def test_tampered_file_or_manifest_is_rejected(self) -> None:
        files = {"payload.bin": b"original-bytes-xyz"}
        manifest = self._publish(files)
        target = self._delivery_dir() / "payload.bin"
        target.write_bytes(b"tampered-bytes-xyz")
        with self.assertRaises(ValueError) as ctx:
            self._read(manifest)
        self.assertNotIn("original-bytes-xyz", str(ctx.exception))
        self.assertNotIn("tampered-bytes-xyz", str(ctx.exception))
        target.write_bytes(files["payload.bin"])
        broken = dict(manifest)
        broken["manifest_digest"] = "0" * 64
        with self.assertRaises(ValueError):
            self._read(broken)
        manifest_path = self._delivery_dir() / "manifest.json"
        disk_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
        disk_obj["plan_id"] = "a" * 64
        manifest_path.write_text(json.dumps(disk_obj), encoding="utf-8")
        with self.assertRaises(ValueError):
            self._read(manifest)

    def test_missing_file_or_manifest_is_rejected(self) -> None:
        files = {"keep.bin": b"keep-me", "gone.bin": b"gone-soon"}
        manifest = self._publish(files)
        (self._delivery_dir() / "gone.bin").unlink()
        with self.assertRaises(ValueError):
            self._read(manifest)
        other_run = "run_20261221T112700Z_missing1"
        manifest2 = self._publish({"only.bin": b"abc"}, run_id=other_run)
        (self._delivery_dir(other_run) / "manifest.json").unlink()
        with self.assertRaises(ValueError):
            self._read(manifest2, run_id=other_run)
        with self.assertRaises(ValueError):
            deliveries.read_files(
                self.root,
                PROJECT_ID,
                CALL_ID,
                "run_20261221T112700Z_absent99",
                manifest2,
            )

    def test_out_of_bounds_names_and_limits_are_rejected(self) -> None:
        bad_names = [
            "../escape.bin",
            "a/b.bin",
            "a\\b.bin",
            "..",
            ".",
            "清单.bin",
            "manifest.json",
            "/abs.bin",
        ]
        for name in bad_names:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self._publish({name: b"x"})
        with self.assertRaises(ValueError):
            self._publish({"ok.bin": b"x"}, project_id="../etc")
        with self.assertRaises(ValueError):
            self._publish({"ok.bin": b"x"}, call_id="..")
        with self.assertRaises(ValueError):
            self._publish({"ok.bin": b"x"}, plan_id="xyz")
        too_many = {f"f{i:02d}.bin": b"x" for i in range(deliveries.MAX_FILES + 1)}
        with self.assertRaises(ValueError):
            self._publish(too_many)
        with self.assertRaises(ValueError):
            self._publish({"huge.bin": b"a" * (deliveries.MAX_FILE_BYTES + 1)})
        half = b"b" * deliveries.MAX_FILE_BYTES
        with self.assertRaises(ValueError):
            self._publish({"a.bin": half, "b.bin": half, "c.bin": b"c"})
        self.assertFalse(self._delivery_dir().exists())

    def test_second_publish_does_not_overwrite(self) -> None:
        first = {"data.bin": b"first-publish-bytes"}
        manifest = self._publish(first)
        before = (self._delivery_dir() / "data.bin").read_bytes()
        with self.assertRaises(ValueError) as ctx:
            self._publish({"data.bin": b"second-publish-bytes"})
        self.assertNotIn("second-publish-bytes", str(ctx.exception))
        self.assertEqual((self._delivery_dir() / "data.bin").read_bytes(), before)
        self.assertEqual(self._read(manifest), first)
        disk_manifest = json.loads((self._delivery_dir() / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(disk_manifest["delivery_id"], manifest["delivery_id"])

    def test_symlink_hardlink_fifo_and_special_files_are_rejected(self) -> None:
        files = {"safe.bin": b"safe-bytes"}
        manifest = self._publish(files)
        delivery_dir = self._delivery_dir()
        outside = self.root / "outside.bin"
        outside.write_bytes(b"outside-secret")

        target = delivery_dir / "safe.bin"
        target.unlink()
        target.symlink_to(outside)
        with self.assertRaises(ValueError) as ctx:
            self._read(manifest)
        self.assertNotIn("outside-secret", str(ctx.exception))
        self.assertEqual(outside.read_bytes(), b"outside-secret")

        target.unlink()
        target.write_bytes(files["safe.bin"])
        hard = delivery_dir / "alias.bin"
        os.link(target, hard)
        with self.assertRaises(ValueError):
            self._read(manifest)
        hard.unlink()

        target.unlink()
        os.mkfifo(target)
        timed_out = {"flag": False}

        def _on_alarm(signum, frame) -> None:  # noqa: ARG001
            timed_out["flag"] = True
            raise TimeoutError("fifo hang")

        old = signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(2)
        try:
            with self.assertRaises(ValueError):
                self._read(manifest)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertFalse(timed_out["flag"])
        self.assertTrue(stat.S_ISFIFO(target.lstat().st_mode))

    def test_case_duplicate_and_non_bytes_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._publish({"Readme.txt": b"a", "readme.txt": b"b"})
        with self.assertRaises(ValueError):
            self._publish({"note.txt": "not-bytes"})  # type: ignore[dict-item]


if __name__ == "__main__":
    unittest.main()
