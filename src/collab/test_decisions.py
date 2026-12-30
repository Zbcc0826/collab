"""decisions 模块的纯函数测试：多轮、错配、同文本快照、ACK 与裁决分离、证据边界。"""

from __future__ import annotations

import builtins
import copy
import os
import unittest
from unittest import mock

from collab import decisions

# 测试用的固定交付标识：每轮 delivery_id / manifest_digest 各不相同。
DLV1 = "dlv_" + "1" * 32
DLV2 = "dlv_" + "2" * 32
DIG1 = "a" * 64
DIG2 = "b" * 64
RUN1 = "run_round0001"
RUN2 = "run_round0002"
# 两轮文本快照相同，用来证明定位不依赖 snapshot_id。
SAME_SNAP = "snap_" + "c" * 16


def make_run(run_id, delivery_id, digest, *, status="done", managed=True, **extra):
    run = {
        "run_id": run_id,
        "status": status,
        "managed": managed,
        "snapshot_id": SAME_SNAP,
        "delivery": {
            "delivery_id": delivery_id,
            "manifest_digest": digest,
            "files": [{"path": "/nonexistent/evidence/out.txt", "sha256": digest}],
        },
    }
    run.update(extra)
    return run


def make_call(call_id="c-1", *, runs=None, plan=True, project="proj-a"):
    block = {"cli": "codex", "input_path": "/x/in.md", "output_path": "/x/out.txt"}
    if plan:
        block["plan"] = {"steps": ["implement"]}
    message = {
        "v": 1, "id": call_id, "kind": "call", "from": "codex", "to": "claude",
        "created_at": "2026-12-21T10:00:00+08:00", "subject": "任务", "body": "",
        "call": block, "status": "done",
        "runs": runs if runs is not None else [
            make_run(RUN1, DLV1, DIG1), make_run(RUN2, DLV2, DIG2),
        ],
    }
    if project is not None:
        message["project"] = project
    return message


def make_review(review_id="r-1", *, target="c-1", verdict="accept", run_id=RUN1,
                delivery_id=DLV1, digest=DIG1, sender="codex", to="claude",
                created_at="2026-12-21T11:00:00+08:00", project="proj-a", **extra_block):
    block = {"target_id": target, "verdict": verdict, "comment": "ok",
             "request_path": "/x/in.md", "output_path": "/x/out.txt"}
    if run_id is not None:
        block["run_id"] = run_id
    if delivery_id is not None:
        block["delivery_id"] = delivery_id
    if digest is not None:
        block["manifest_digest"] = digest
    block.update(extra_block)
    message = {
        "v": 1, "id": review_id, "kind": "review", "from": sender, "to": to,
        "created_at": created_at, "subject": "验收", "body": "", "review": block,
    }
    if project is not None:
        message["project"] = project
    return message


class ReferenceTests(unittest.TestCase):
    def test_legacy_review_without_locator_returns_empty(self):
        self.assertEqual(decisions.reference({"target_id": "c-1", "verdict": "accept", "comment": "x"}), {})
        self.assertEqual(decisions.reference({"target_id": "c-1", "run_id": None,
                                              "delivery_id": None, "manifest_digest": None}), {})

    def test_full_locator_is_normalized_to_exactly_three_fields(self):
        raw = make_review(evidence="ignored", acked_at="x")["review"]
        self.assertEqual(decisions.reference(raw),
                         {"run_id": RUN1, "delivery_id": DLV1, "manifest_digest": DIG1})

    def test_partial_locator_is_rejected(self):
        for drop in decisions.REFERENCE_FIELDS:
            raw = make_review()["review"]
            del raw[drop]
            with self.subTest(drop=drop), self.assertRaises(ValueError):
                decisions.reference(raw)

    def test_illegal_values_are_rejected(self):
        bad = {
            "run_id": ["", "run_short", "RUN_round0001", " run_round0001", 1, True],
            "delivery_id": ["dlv_" + "A" * 32, "dlv_" + "1" * 31, "dlx_" + "1" * 32, "1" * 32, DLV1 + "\n", 0],
            "manifest_digest": ["A" * 64, "a" * 63, "g" * 64, "a" * 64 + " ", False],
        }
        for field, values in bad.items():
            for value in values:
                raw = make_review()["review"]
                raw[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    decisions.reference(raw)

    def test_non_dict_rejected(self):
        with self.assertRaises(ValueError):
            decisions.reference(None)  # type: ignore[arg-type]

    def test_patterns_match_schema(self):
        from collab import schema

        self.assertEqual(decisions.RUN_ID_RE.pattern, schema.RUN_ID_RE.pattern)
        self.assertEqual(decisions.VERDICTS, schema.VERDICTS)


class ResolveTests(unittest.TestCase):
    def test_returns_exact_target_run_object(self):
        call = make_call()
        self.assertIs(decisions.resolve(call, make_review()), call["runs"][0])
        second = make_review(run_id=RUN2, delivery_id=DLV2, digest=DIG2)
        self.assertIs(decisions.resolve(call, second), call["runs"][1])

    def test_legacy_project_defaults_still_compare_equal(self):
        call = make_call(project=None)
        self.assertEqual(decisions.resolve(call, make_review(project=None))["run_id"], RUN1)
        self.assertEqual(decisions.resolve(call, make_review(project="default"))["run_id"], RUN1)

    def assert_rejected(self, call, review):
        with self.assertRaises(ValueError):
            decisions.resolve(call, review)

    def test_call_shape_rejections(self):
        self.assert_rejected(make_call(plan=False), make_review())
        call = make_call()
        call["call"]["plan"] = ["not", "dict"]
        self.assert_rejected(call, make_review())
        call = make_call()
        call["kind"] = "report"
        self.assert_rejected(call, make_review())
        self.assert_rejected(None, make_review())  # type: ignore[arg-type]

    def test_review_shape_rejections(self):
        call = make_call()
        self.assert_rejected(call, make_review(run_id=None, delivery_id=None, digest=None))
        self.assert_rejected(call, make_review(digest=None))
        self.assert_rejected(call, make_review(target="c-other"))
        self.assert_rejected(call, make_review(verdict="ack"))
        reply = make_review()
        reply["kind"] = "reply"
        self.assert_rejected(call, reply)
        nameless = make_review()
        nameless["id"] = ""
        self.assert_rejected(call, nameless)

    def test_only_initiator_to_recipient_may_decide(self):
        call = make_call()
        self.assert_rejected(call, make_review(sender="gemini"))
        self.assert_rejected(call, make_review(sender="claude", to="codex"))
        self.assert_rejected(call, make_review(to="gemini"))
        self.assert_rejected(call, make_review(project="proj-b"))

    def test_run_eligibility(self):
        for kwargs in ({"status": "error"}, {"status": "running"}, {"status": "cancelled"},
                       {"managed": False}, {"managed": "true"}, {"managed": None}):
            call = make_call(runs=[make_run(RUN1, DLV1, DIG1, **kwargs)])
            with self.subTest(kwargs=kwargs):
                self.assert_rejected(call, make_review())
        self.assert_rejected(make_call(), make_review(run_id="run_notexist01"))
        dup = make_call(runs=[make_run(RUN1, DLV1, DIG1), make_run(RUN1, DLV1, DIG1)])
        self.assert_rejected(dup, make_review())

    def test_delivery_must_be_complete_and_identical(self):
        for mutate in (
            lambda d: d.pop("files"),
            lambda d: d.__setitem__("files", "a.txt"),
            lambda d: d.pop("manifest_digest"),
            lambda d: d.__setitem__("delivery_id", "dlv_" + "F" * 32),
        ):
            run = make_run(RUN1, DLV1, DIG1)
            mutate(run["delivery"])
            with self.subTest(mutate=mutate):
                self.assert_rejected(make_call(runs=[run]), make_review())
        no_delivery = make_run(RUN1, DLV1, DIG1)
        del no_delivery["delivery"]
        self.assert_rejected(make_call(runs=[no_delivery]), make_review())

    def test_cross_round_mismatch_with_same_snapshot_text(self):
        call = make_call()
        self.assertEqual(call["runs"][0]["snapshot_id"], call["runs"][1]["snapshot_id"])
        # 第二轮 run_id 配第一轮交付，或交付与摘要跨轮拼接，都必须拒绝。
        self.assert_rejected(call, make_review(run_id=RUN2, delivery_id=DLV1, digest=DIG1))
        self.assert_rejected(call, make_review(run_id=RUN1, delivery_id=DLV1, digest=DIG2))
        self.assert_rejected(call, make_review(run_id=RUN2, delivery_id=DLV2, digest=DIG1))


class ByRunTests(unittest.TestCase):
    def test_multi_round_decisions_are_independent(self):
        call = make_call()
        r1 = make_review("r-1", verdict="revise", created_at="2026-12-21T11:00:00+08:00")
        r2 = make_review("r-2", verdict="accept", run_id=RUN2, delivery_id=DLV2, digest=DIG2,
                         created_at="2026-12-21T12:00:00+08:00")
        result = decisions.by_run([call, r2, r1])
        self.assertEqual(list(result), [("c-1", RUN1), ("c-1", RUN2)])
        self.assertIs(result[("c-1", RUN1)], r1)
        self.assertIs(result[("c-1", RUN2)], r2)

    def test_ignores_legacy_partial_mismatched_and_old_calls(self):
        legacy = make_review("r-legacy", run_id=None, delivery_id=None, digest=None)
        legacy["accepted_run_ids"] = [RUN1, RUN2]
        partial = make_review("r-partial", digest=None)
        crossed = make_review("r-cross", run_id=RUN2)
        old_call = make_call("c-old", plan=False)
        old_review = make_review("r-old", target="c-old")
        orphan = make_review("r-orphan", target="c-missing")
        result = decisions.by_run([make_call(), old_call, legacy, partial, crossed, old_review, orphan,
                                   "junk", None, {"kind": "review", "review": "x"}])
        self.assertEqual(result, {})

    def test_unauthorized_or_later_speech_cannot_change_conclusion(self):
        accept = make_review("r-1", verdict="accept", created_at="2026-12-21T11:00:00+08:00")
        third = make_review("r-2", verdict="reject", sender="gemini", created_at="2026-12-21T11:00:01+08:00")
        self_review = make_review("r-3", verdict="reject", sender="claude", to="codex",
                                  created_at="2026-12-21T11:00:02+08:00")
        second = make_review("r-4", verdict="reject", created_at="2026-12-21T11:00:03+08:00")
        result = decisions.by_run([make_call(), second, self_review, third, accept])
        self.assertEqual(result, {("c-1", RUN1): accept})

    def test_same_second_keeps_input_order_and_real_time_beats_string_order(self):
        first = make_review("r-zzz", verdict="revise", created_at="2026-12-21T11:00:00+08:00")
        later = make_review("r-aaa", verdict="accept", created_at="2026-12-21T11:00:00+08:00")
        self.assertIs(decisions.by_run([make_call(), first, later])[("c-1", RUN1)], first)
        self.assertIs(decisions.by_run([make_call(), later, first])[("c-1", RUN1)], later)
        # 字符串更大但真实时间更早：+10:00 的 12:00 是 UTC 02:00，早于 +08:00 的 11:00（UTC 03:00）。
        utc_early = make_review("r-utc", verdict="reject", created_at="2026-12-21T12:00:00+10:00")
        local_late = make_review("r-local", verdict="accept", created_at="2026-12-21T11:00:00+08:00")
        self.assertIs(decisions.by_run([make_call(), local_late, utc_early])[("c-1", RUN1)], utc_early)

    def test_unparseable_or_naive_created_at_ignored(self):
        for created in ("", None, "yesterday", "2026-12-21T11:00:00"):
            with self.subTest(created=created):
                self.assertEqual(decisions.by_run([make_call(), make_review(created_at=created)]), {})

    def test_duplicate_inputs(self):
        call = make_call()
        review = make_review()
        self.assertEqual(decisions.by_run([call, copy.deepcopy(call), review, review]),
                         {("c-1", RUN1): review})
        conflicting = make_call()
        conflicting["to"] = "gemini"
        self.assertEqual(decisions.by_run([call, conflicting, review]), {})

    def test_review_before_call_in_history_still_matches(self):
        review = make_review()
        self.assertEqual(decisions.by_run([review, make_call()]), {("c-1", RUN1): review})

    def test_ack_is_not_a_decision(self):
        acked = make_run(RUN1, DLV1, DIG1, acked_at="2026-12-21T10:30:00+08:00", acked_by="codex")
        call = make_call(runs=[acked])
        call["followup_acked_at"] = "2026-12-21T10:30:00+08:00"
        self.assertEqual(decisions.by_run([call]), {})
        revise = make_review(verdict="revise")
        self.assertEqual(decisions.by_run([call, revise])[("c-1", RUN1)]["review"]["verdict"], "revise")
        unacked = make_call()
        accept = make_review()
        self.assertIs(decisions.by_run([unacked, accept])[("c-1", RUN1)], accept)
        self.assertNotIn("acked_at", unacked["runs"][0])


class EvidenceBoundaryTests(unittest.TestCase):
    def test_no_io_and_no_mutation(self):
        call = make_call()
        reviews = [make_review("r-1"), make_review("r-2", run_id=RUN2, delivery_id=DLV2, digest=DIG2,
                                                   evidence={"path": "/nonexistent"}, approval="none")]
        before = copy.deepcopy([call, *reviews])

        def forbidden(*_args, **_kwargs):
            raise AssertionError("decisions 不允许访问文件系统")

        with mock.patch.object(builtins, "open", forbidden), \
                mock.patch.object(os, "stat", forbidden), \
                mock.patch.object(os, "lstat", forbidden), \
                mock.patch.object(os, "listdir", forbidden), \
                mock.patch.object(os, "scandir", forbidden):
            self.assertEqual(decisions.resolve(call, reviews[0])["run_id"], RUN1)
            self.assertEqual(len(decisions.by_run([call, *reviews])), 2)
        self.assertEqual([call, *reviews], before)

    def test_missing_evidence_files_do_not_block_projection(self):
        call = make_call()
        self.assertFalse(os.path.exists(call["runs"][0]["delivery"]["files"][0]["path"]))
        call["runs"][0]["delivery"]["files"] = []
        self.assertEqual(decisions.resolve(call, make_review())["run_id"], RUN1)


if __name__ == "__main__":
    unittest.main()
