"""新式交付的跨入口回归。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import decisions, deliveries, projects, registry, runners, schema


class RoundTrip(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, COLLAB_ROOT=str(self.root), COLLAB_CODEX_PROBE="0",
                         COLLAB_AGY_LIVE_QUOTA_DISABLE="1", COLLAB_CODEX_SESSIONS_DIR=str(self.root / "empty"))
        env.start()
        self.addCleanup(env.stop)
        registry.read(self.root)
        self.project = projects.create_project(self.root, "pv", scene={
            "preset": "video", "enabled_groups": ["probe", "render", "verify"], "config_rev": 0,
        })["id"]
        self.raw = dict(v=1, kind="call", subject="合成镜头", body="按标准核对",
                        project=self.project, visibility="participants", **{"from": "agy", "to": "codex"})

    def fake_rounds(self):
        msg = schema.post_message(self.root, dict(self.raw, call={}))
        path, msg = schema.find_message(self.root, msg["id"])
        msg["call"].update(cli="@scene", plan={"action": "video.render", "plan_id": "a" * 64})
        msg["runs"] = []
        msg["status"] = "done"
        for i in (1, 2):
            run_id = f"run_test_round_{i}"
            files = {"preview.mp4": bytes([i]), "report.txt": b"same"}
            delivery = deliveries.publish(self.root, self.project, msg["id"], run_id, "a" * 64, files)
            msg["runs"].append(dict(run_id=run_id, managed=True, status="done", delivery=delivery,
                                    acked_at=None if i == 1 else schema.now_iso(), snapshot_id="snap_12345678"))
        schema.write_message(path, msg)
        return msg

    def review(self, msg, i=1, **kwargs):
        d = msg["runs"][i]["delivery"]
        ref = {k: d[k] for k in decisions.REFERENCE_FIELDS}
        ref.update(kwargs)
        return dict(self.raw, kind="review", review={"target_id": msg["id"], "verdict": "accept", "comment": "确认本轮", **ref})

    def test_same_text_different_mp4_accept_r2_only(self):
        msg = self.fake_rounds()
        with patch("collab.plans.check_acceptance", return_value={"checked": True}) as check:
            review = schema.post_message(self.root, self.review(msg), owner_decision=True, played=True)
            check.assert_called_once()
        self.assertEqual(review["accepted_run_ids"], ["run_test_round_2"])
        saved = schema.find_message(self.root, msg["id"])[1]
        self.assertEqual(saved["runs"][0], msg["runs"][0])
        self.assertEqual(saved["runs"][1], msg["runs"][1])
        self.assertEqual(list(decisions.by_run([saved, review])), [(msg["id"], "run_test_round_2")])
        with self.assertRaises(ValueError):
            schema.post_message(self.root, self.review(msg, verdict="revise"), owner_decision=True)

    def test_legacy_refs_mixed_refs_missing_evidence_and_agent_approval_denied(self):
        msg = self.fake_rounds()
        old = self.review(msg)
        for k in decisions.REFERENCE_FIELDS:
            old["review"].pop(k)
        for raw, owner in [(old, True), (self.review(msg, run_id="run_test_round_1"), True),
                           (self.review(msg), False), (self.review(msg), True)]:
            with self.assertRaises(ValueError):
                schema.post_message(self.root, raw, owner_decision=owner)
        self.assertEqual(schema.find_message(self.root, msg["id"])[1]["runs"], msg["runs"])

    def test_preserve_approved_first_after_33(self):
        first = self.fake_rounds()["runs"][0]
        first["acked_at"] = schema.now_iso()
        rows = [first] + [dict(run_id="run_%08d" % i, status="done") for i in range(32)]
        self.assertIn(first, runners._trim_runs(rows))
