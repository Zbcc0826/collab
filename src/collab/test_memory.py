"""SQLite 项目记忆及公开收件箱索引的行为测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from collab import memory, projects, registry, schema


class MemoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = projects.create_project(self.root, "memory", ["codex", "cursor-cli", "agy"])["id"]

    def _query(self, agent="agy", **kwargs):
        result = memory.query(self.root, self.project, agent, **kwargs)
        json.dumps(result, ensure_ascii=False)
        return result

    def _record(self, kind, text, agent="codex", **kwargs):
        return memory.record(self.root, self.project, agent, kind=kind, text=text, **kwargs)

    def _resolve(self, record, verdict="confirm", agent="codex"):
        return memory.resolve(self.root, self.project, agent, ref=record["id"], verdict=verdict)

    def _call(self, *, project=None, visibility="project", body="初始工单", **call):
        return schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "codex", "to": "cursor-cli",
            "project": project or self.project, "visibility": visibility,
            "subject": "核对项目记忆", "body": body, "call": call,
        })

    def _brief(self, *records):
        return memory.brief(self.root, self.project, "cursor-cli", [row["id"] for row in records])

    def test_handoff_and_historical_decision_snapshot(self):
        source = self._record("source", "  原话：派单时保留决定。\n", source="chat:用户原话/第一轮")
        self.assertEqual(self._query(ref=source["id"]), source)
        self.assertEqual(source["text"], "  原话：派单时保留决定。\n")
        candidate = self._record("candidate", "保留 SQLite 决定快照。", source=source["id"])
        self.assertEqual(self._query()["items"], [candidate])
        with self.assertRaises(PermissionError):
            self._resolve(candidate, agent="cursor-cli")
        with self.assertRaises(ValueError):
            self._brief(candidate)

        original = self._resolve(candidate)
        self.assertEqual(self._resolve(candidate), original)
        self.assertEqual((original["kind"], original["status"], original["resolved_by"]),
                         ("decision", "active", "codex"))
        self.assertEqual(self._query()["items"], [original])
        snapshot = self._brief(original)
        self.assertIsInstance(snapshot, str)
        self.assertIn(original["id"], snapshot)
        self.assertIn(original["text"], snapshot)
        task = self._call(prompt=f"按确认决定执行。\n\n{snapshot}")
        original_input = Path(task["call"]["input_path"]).read_bytes()
        hits = self._query("cursor-cli", search="快照")
        self.assertEqual({item["id"] for item in hits["items"]}, {original["id"], task["id"]})
        expanded = self._query("cursor-cli", ref=task["id"])
        self.assertEqual(expanded["message_id"], task["id"])
        self.assertIn(snapshot, expanded["text"])

        proposed = self._record("candidate", "更新随后派单的决定。", source=source["id"], supersedes=original["id"])
        self.assertIn(original, self._query()["items"])
        replacement = self._resolve(proposed)
        history = self._query(ref=original["id"])
        self.assertEqual(history["text"], original["text"])
        self.assertEqual(history["source"], source["id"])
        self.assertEqual((history["status"], history["superseded_by"]), ("superseded", replacement["id"]))
        self.assertEqual(self._resolve(candidate), history)
        self.assertEqual(self._query()["items"], [replacement])
        with self.assertRaises(ValueError):
            self._brief(original)
        self.assertEqual(Path(task["call"]["input_path"]).read_bytes(), original_input)

    def test_message_index_updates_deletes_and_rebuilds_without_losing_records(self):
        task = self._call(body="甲" * 400 + "旧词")
        source = self._record("source", "独立原文", source="git:038248f")
        original = self._resolve(self._record("candidate", "第一版决定", source=source["id"]))
        decided = self._resolve(self._record("candidate", "第二版决定", source=source["id"], supersedes=original["id"]))
        rejected = self._resolve(self._record("candidate", "驳回的建议", source=source["id"]), "reject")
        linked = self._resolve(self._record("candidate", "工单关联决定", source=task["id"]))
        expected = self._query(search="旧词")
        self.assertEqual(expected["total"], 1)
        self.assertEqual(expected["items"][0]["message_id"], task["id"])
        self.assertIn("旧词", expected["items"][0]["text"])
        self.assertEqual(self._query(search="旧词"), expected)

        path = schema.message_path(self.root, task)
        task["body"] = "更新词"
        # 原内联任务文件仍可被检索，因此同时更新收件箱和自己的托管输入。
        Path(task["call"]["input_path"]).write_text("更新词", encoding="utf-8")
        schema.write_message(path, task)
        self.assertEqual(self._query(search="旧词")["total"], 0)
        self.assertEqual(self._query(search="更新词")["total"], 1)

        with closing(sqlite3.connect(self.root / memory.DATABASE_FILENAME)) as db, db:
            db.execute("DROP TABLE message_index")
        self.assertEqual(self._query(search="更新词")["total"], 1)
        for row in (source, decided, rejected, linked):
            self.assertEqual(self._query(ref=row["id"]), row)
        self.assertEqual(self._query(ref=original["id"])["status"], "superseded")

        path.unlink()
        self.assertEqual(self._query(search="更新词")["total"], 0)
        with self.assertRaises(ValueError):
            self._query(ref=linked["id"])
        with closing(sqlite3.connect(self.root / memory.DATABASE_FILENAME)) as db:
            stored = db.execute("SELECT text FROM records WHERE id = ?", (linked["id"],)).fetchone()
        self.assertEqual(stored, (linked["text"],))

    def test_revoked_source_disappears_from_every_view_and_can_be_restored(self):
        task = self._call(body="贮存公开留言")
        source = self._record("source", "贮存原话", source=task["id"])
        excerpt = self._record("source", "贮存摘录", source=source["id"])
        pending = self._record("candidate", "贮存候选", source=excerpt["id"])
        decided = self._resolve(self._record("candidate", "贮存决定", source=task["id"]))
        self.assertEqual(self._query(search="贮存", limit=1)["total"], 5)
        self.assertEqual(self._query()["total"], 2)
        path = schema.message_path(self.root, task)
        task["visibility"] = "participants"
        schema.write_message(path, task)
        with self.assertRaises(ValueError):
            self._query(ref=task["id"])
        with closing(sqlite3.connect(self.root / memory.DATABASE_FILENAME)) as db:
            cached = db.execute("SELECT id FROM message_index WHERE id = ?", (task["id"],)).fetchone()
            self.assertIsNone(cached)
        for agent in ("agy", "codex"):
            self.assertEqual(self._query(agent, search="贮存", limit=1)["total"], 0)
            self.assertEqual(self._query(agent)["items"], [])
            for row in (task, source, excerpt, pending, decided):
                with self.assertRaises(ValueError):
                    self._query(agent, ref=row["id"])
        for hidden in (task, source):
            with self.assertRaises(ValueError):
                self._record("candidate", "引用已撤回的来源", source=hidden["id"])
        with self.assertRaises(ValueError):
            self._resolve(pending)
        with self.assertRaises(ValueError):
            self._resolve(decided)
        with self.assertRaises(ValueError):
            self._brief(decided)

        task["visibility"] = "project"
        schema.write_message(path, task)
        self.assertEqual(self._query(ref=decided["id"]), decided)
        self.assertIn(decided["text"], self._brief(decided))
        self.assertEqual(self._resolve(pending)["status"], "active")

    def test_historical_replacement_link_follows_current_source_visibility(self):
        standalone = self._record("source", "独立来源")
        task = self._call(body="替代决定的工单来源")
        original = self._resolve(self._record("candidate", "原始决定", source=standalone["id"]))
        replacement = self._resolve(self._record("candidate", "替代决定", source=task["id"], supersedes=original["id"]))

        task["visibility"] = "participants"
        path = schema.message_path(self.root, task)
        schema.write_message(path, task)
        history = self._query(ref=original["id"])
        self.assertEqual(history["status"], "superseded")
        self.assertIsNone(history["superseded_by"])
        self.assertEqual(self._query()["items"], [])
        with self.assertRaises(ValueError):
            self._brief(original)

        task["visibility"] = "project"
        schema.write_message(path, task)
        self.assertEqual(self._query(ref=original["id"])["superseded_by"], replacement["id"])

    def test_membership_and_project_visibility_apply_to_references(self):
        private = self._call(visibility="participants", body="秘密原话")
        other = projects.create_project(self.root, "other", ["codex", "cursor-cli"])["id"]
        foreign = self._call(project=other, body="秘密原话")
        foreign_source = memory.record(self.root, other, "codex", kind="source", text="秘密原话")
        public = self._call(body="可见工单")
        legacy_path = schema.message_path(self.root, public)
        del public["visibility"]
        schema.write_message(legacy_path, public)

        self.assertEqual(self._query("codex", search="秘密")["total"], 0)
        self.assertEqual(self._query("codex", search="可见工单")["total"], 0)
        for unavailable in (private, foreign, foreign_source, public):
            for kind in ("source", "candidate"):
                with self.assertRaises(ValueError):
                    self._record(kind, "无权引用", source=unavailable["id"])
        with self.assertRaises(PermissionError):
            self._query("gemini")
        with self.assertRaises(PermissionError):
            self._record("source", "外部成员原话", agent="gemini")
        with self.assertRaises(ValueError):
            self._record("candidate", "缺少来源")
        registry.set_enabled(self.root, "agy", False)
        with self.assertRaises(PermissionError):
            self._query()

    def test_index_reads_only_each_public_messages_own_managed_input(self):
        external = self.root / "external.md"
        external.write_text("外部文件暗号", encoding="utf-8")
        self._record("source", "外部标识", source=str(external))
        self._call(input_path=str(external))
        private = self._call(visibility="participants", prompt="私密输入暗号")
        self._call(input_path=private["call"]["input_path"])
        public = self._call(prompt="公开管理输入")
        self.assertEqual(self._query(search="暗号")["total"], 0)
        self.assertEqual(self._query(search="公开管理")["items"][0]["message_id"], public["id"])

        path = Path(public["call"]["input_path"])
        path.unlink()
        path.symlink_to(external)
        self.assertEqual(self._query(search="暗号")["total"], 0)
        self.assertEqual(self._query(search="公开管理")["total"], 0)

    def test_concurrent_confirms_have_one_winner_and_retry_is_idempotent(self):
        source = self._record("source", "确认冲突的来源")
        original = self._resolve(self._record("candidate", "首个决定", source=source["id"]))
        candidates = [
            self._record("candidate", "竞争决定甲", source=source["id"], supersedes=original["id"]),
            self._record("candidate", "竞争决定乙", source=source["id"], supersedes=original["id"]),
        ]
        barrier = threading.Barrier(3, timeout=10)

        def confirm(candidate):
            barrier.wait()
            return self._resolve(candidate)

        with ThreadPoolExecutor(max_workers=3) as pool:
            first, second, retry = [pool.submit(confirm, candidate) for candidate in (*candidates, candidates[0])]
            results = []
            for job in (first, second, retry):
                try:
                    results.append(job.result(timeout=10))
                except ValueError as exc:
                    self.assertIn("替代冲突", str(exc))
        self.assertTrue(results)
        winner = results[0]
        self.assertTrue(all(result == winner for result in results))
        self.assertEqual(len(results), 2 if winner["id"] == candidates[0]["id"] else 1)
        loser = next(item for item in candidates if item["id"] != winner["id"])
        self.assertEqual(self._query(ref=original["id"])["superseded_by"], winner["id"])
        self.assertEqual(self._query(ref=loser["id"])["status"], "pending")
        rejected = self._resolve(loser, "reject")
        self.assertEqual(self._resolve(loser, "reject"), rejected)
        with self.assertRaises(ValueError):
            self._resolve(winner, "reject")
        self.assertEqual(self._query()["items"], [winner])

    def test_brief_is_bounded_and_preserves_reference_order(self):
        source = self._record("source", "内容长度测试")
        first = self._resolve(self._record("candidate", "甲" * 13_000, source=source["id"]))
        second = self._resolve(self._record("candidate", "乙" * 13_000, source=source["id"]))
        third = self._resolve(self._record("candidate", "补充决定", source=source["id"]))
        with self.assertRaises(ValueError):
            self._brief(first, second)
        snapshot = self._brief(third, first, third)
        self.assertLessEqual(len(snapshot), memory.BRIEF_MAX_CHARS)
        self.assertLess(snapshot.index(third["id"]), snapshot.index(first["id"]))
        self.assertEqual(snapshot.count(third["id"]), 1)
        self.assertIn(first["text"], snapshot)


if __name__ == "__main__":
    unittest.main()
