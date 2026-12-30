"""M1 projection with isolated mailboxes, fake runners and directly exchanged peer envelopes."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import (deliveries, peer_actions, peer_model, peer_store, plans, projects, registry,
                    runners, schema, test_peers, watch, workbench_tasks as tasks)
from collab._test_vault import install


def _ref(mid, origin="local"):
    return {"origin": origin, "call_id": mid}


def _stamp(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "collab"
        self.root.mkdir()
        env = patch.dict(os.environ, HOME=str(self.home), COLLAB_ROOT=str(self.root),
                         COLLAB_PRIVATE_DIR=str(self.home / "private"),
                         COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1",
                         COLLAB_CODEX_SESSIONS_DIR=str(self.home / "no-sessions"))
        env.start()
        self.addCleanup(env.stop)
        registry.read(self.root)
        projects.ensure_default(self.root)
        projects.create_project(self.root, "studio")
        self.raw = dict(v=1, kind="call", subject="校验库存", body="按 SKU 合计", project="default",
                        **{"from": "agy", "to": "codex"})

    def post(self, **extra):
        raw = dict(self.raw, call={"cli": "codex"})
        raw.update(extra)
        return schema.post_message(self.root, raw)

    def save(self, msg):
        schema.write_message(schema.message_path(self.root, msg), msg)

    def read(self, msg, rid=None):
        return tasks.detail(self.root, msg["project"], "local", msg["id"], rid)

    def fake(self, msg, text="库存合计 21", code=0, stderr=""):
        def runner(argv, **kw):
            return subprocess.CompletedProcess(argv, code, text, stderr)

        with patch.object(runners, "codex_bin", return_value="fake"):
            return runners.run_saved(self.root, msg["id"], force=True, managed=True, runner=runner)

    def accept(self, msg):
        return schema.post_message(self.root, dict(self.raw, kind="review",
                                   review=dict(target_id=msg["id"], verdict="accept", comment="发起方独立核对")))

    def group_file(self, members):
        path = self.root / "projects/default/task-groups.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(version=1, groups=[
            dict(id="release", title="库存流程", goal="核对差额", acceptance="无缺项", tasks=members)])))
        return path


class Local(Workspace):
    def test_read_only_and_old_call_without_runner(self):
        old = self.post(call={})
        old.pop("project")
        self.save(old)
        before = _stamp(self.root)
        with patch.object(registry, "transaction", side_effect=AssertionError), \
                patch.object(peer_store.Store, "__init__", side_effect=AssertionError):
            row, = tasks.snapshot(self.root)["tasks"]
            self.assertEqual((row["project"], row["run_count"], row["runs"]), ("default", 0, []))
            self.assertEqual(row["execution"], "待派")
            self.assertIsNone(row["run_id"])
            self.assertEqual(tasks.detail(self.root, "default", "local", old["id"])["description"], "按 SKU 合计")
        self.assertEqual(_stamp(self.root), before)
        report = dict(target_id=old["id"], status="done", summary="执行者自述已通过", output_path="")
        schema.post_message(self.root, dict(self.raw, kind="report", report=report,
                                           **{"from": "codex", "to": "agy"}))
        done = tasks.detail(self.root, "default", "local", old["id"])
        self.assertEqual((done["execution"], done["review"], done["stage"]), ("已结束", "未验证", "verify"))
        self.assertEqual(done["feedback"][0]["kind"], "report")
        self.accept(old)
        self.assertEqual(tasks.snapshot(self.root)["tasks"][0]["review"], "通过")

    def test_ack_accept_reply_and_retry_never_cross_rounds(self):
        first = self.fake(self.post(), stderr="tokens used:\n1,203")
        rid = first["active_run_id"]
        one = self.read(first)
        self.assertEqual((one["delivery"], one["review"], one["usage_tokens"]), ("待查收", "未验证", 1203))
        runners.ack_delivery(self.root, first["id"], run_id=rid, snapshot_id=one["snapshot_id"], acked_by="agy")
        acked = self.read(first)
        self.assertEqual((acked["delivery"], acked["review"], acked["stage"]), ("已查收", "未验证", "verify"))
        review = self.accept(first)
        schema.post_message(self.root, dict(self.raw, kind="reply",
                            reply=dict(target_id=review["id"], stance="accept", comment="收到"),
                            **{"from": "codex", "to": "agy"}))
        second = self.fake(first, "重算 23")
        latest, = tasks.snapshot(self.root)["tasks"]
        self.assertEqual([r["run_id"] for r in latest["runs"]], [rid, second["active_run_id"]])
        self.assertEqual((latest["run_count"], latest["delivery"], latest["review"]), (2, "待查收", "未验证"))
        self.assertNotIn("feedback", latest)
        self.assertNotIn("output", latest)
        self.assertNotIn("发起方独立核对", json.dumps(latest, ensure_ascii=False))
        previous = self.read(second, rid)
        self.assertEqual(previous["output"], "库存合计 21")
        self.assertEqual(previous["stage"], "done")
        self.assertIsNone(previous["usage_tokens"])
        self.assertEqual({m["kind"] for m in previous["feedback"]}, {"report", "review", "reply"})
        self.assertEqual(previous["evidence_count"], len(previous["evidence"]))
        self.assertIn("agy", previous["review_source"])
        new = self.read(second)
        self.assertEqual(new["output"], "重算 23")
        self.assertNotIn("发起方独立核对", json.dumps(new, ensure_ascii=False))
        with self.assertRaises(LookupError):
            self.read(second, "run_00000000")

    def test_ignored_forged_and_unscoped_acceptance(self):
        call = self.fake(self.post())
        for i, extra in enumerate([{"from": "codex", "to": "agy"}, {"from": "gemini"}, {"to": "gemini"},
                                   {"project": "studio"}, {"accepted_run_ids": ["run_different"]},
                                   {"accepted_run_ids": None}]):
            forged = dict(self.raw, kind="review", id=f"forged{i}", created_at=schema.now_iso(),
                          accepted_run_ids=[call["active_run_id"]],
                          review=dict(target_id=call["id"], verdict="accept", comment="无权评价"))
            forged.update(extra)
            self.save(forged)
        result = self.read(call)
        self.assertEqual((result["review"], result["stage"]), ("未验证", "verify"))
        self.assertNotIn("无权评价", json.dumps(result, ensure_ascii=False))
        with self.assertRaises(LookupError):
            tasks.detail(self.root, "studio", "local", call["id"])
        with self.assertRaises(ValueError):
            tasks.detail(self.root, "../default", "local", call["id"])

    def test_failure_timeout_cancellation_stale_start_and_resource(self):
        msg = self.post()
        for state, code, note, label, risk in (
                ("error", 124, "", "超时", "error"), ("error", 1, "quota exhausted", "错误", "resource"),
                ("cancelling", None, "", "中止请求", "waiting"), ("cancelled", None, "", "已中止", "blocked"),
                ("starting", None, "", "未知", "unknown"), ("unknown", None, "", "未知", "unknown"),
                ("running", None, "", "运行中", "active")):
            with self.subTest(state=state, code=code):
                msg.update(status=state, active_run_id="run_12345678", starting_expires_at="2020-01-01T00:00:00Z",
                           runs=[dict(status=state, run_id="run_12345678", managed=True,
                                      summary=note, exit_code=code)])
                self.save(msg)
                row = self.read(msg)
                self.assertEqual((row["execution"], row["risk"]), (label, risk))
                self.assertNotIn("progress", row)
                self.assertNotEqual(row["stage"], "done")
                self.assertIsNone(row["finished"])

    def test_redaction_short_preview_and_wrong_round_path(self):
        secret = "synthetic-secret-value"
        hidden = "hidden-account"
        msg = self.fake(self.post(subject=f"/Users/{hidden}/sub dir", body=f"password={secret}"),
                        "足" * 9500 + f"\n/home/{hidden}/notes")
        row = self.read(msg)
        self.assertTrue(row["output_truncated"])
        self.assertEqual(len(row["output"]), 8000)
        self.assertTrue(row["log"])
        for needle in (secret, hidden, str(self.root)):
            self.assertNotIn(needle, json.dumps(row, ensure_ascii=False))
        other = self.fake(self.post(), "他人任务输出")
        for key in ("snapshot_path", "snapshot_id", "runner_log_path"):
            msg["runs"][0][key] = other["runs"][0][key]
        self.save(msg)
        row = self.read(msg)
        self.assertFalse(row["output"] or row["log"])
        self.assertNotIn("他人任务输出", str(row))
        self.assertEqual(len(row["preview_issues"]), 2)
        for value in ("auth_token=synthetic_value", "Bearer synthetic_token", str(Path("/Volumes") / self.home.name / "name"),
                      r"C:\Users\hidden-account\notes", "file%3A%2F%2F%2FUsers%2Fhidden-account"):
            self.assertIn("隐藏", tasks._text(value))

    def test_symlink_hardlink_fifo_bad_record_and_changed_snapshot(self):
        msg = self.fake(self.post())
        artifact = self.root / msg["runs"][0]["snapshot_path"]
        artifact.write_text("替换快照")
        self.assertFalse(self.read(msg)["output"])
        sentinel = self.home / "protected"
        sentinel.write_text("不允许读取")
        folder = self.root / "inbox/codex"
        (folder / "invalid.json").write_bytes(b"{")
        (folder / "shortcut.json").symlink_to(sentinel)
        os.link(sentinel, folder / "linked.json")
        os.mkfifo(folder / "pipe.json")
        msg["runs"].append(msg["runs"][0])
        self.save(msg)
        before = _stamp(self.root)
        result = tasks.snapshot(self.root)
        self.assertFalse(result["tasks"])
        self.assertTrue(result["issues"])
        self.assertNotIn("不允许读取", str(result))
        self.assertEqual(before, _stamp(self.root))
        with self.assertRaises(LookupError):
            self.read(msg)

    def test_project_scope_and_group_validation_without_watch_changes(self):
        first = self.post(id="one")
        second = self.post(id="two", relates_to=first["id"])
        other = self.post(id="separate", project="studio")
        self.assertEqual(self.read(second)["dependencies"], [])
        self.assertIsNone(self.read(second)["parent"])
        watch.watch_once(self.root)
        child = dict(_ref("two"), parent=_ref("one"), dependencies=[_ref("one")])
        path = self.group_file([_ref("one"), child])
        self.assertFalse(watch.watch_once(self.root)["notifications"])
        self.assertNotIn(path, schema.iter_message_files(self.root))
        result = tasks.snapshot(self.root)
        self.assertFalse(result["issues"])
        self.assertEqual(result["groups"][0]["tasks"][1], child)
        self.assertEqual(len(tasks.snapshot(self.root, "studio")["tasks"]), 1)
        self.assertIsNone(self.read(other)["group_id"])
        row = self.read(second)
        self.assertEqual((row["parent"], row["group_id"], row["risk"]), (_ref("one"), "release", "blocked"))
        self.accept(self.fake(first))
        self.assertEqual(self.read(second)["risk"], "idle")
        for members, reason in (
                ([_ref("one"), _ref("one")], "重复"),
                ([dict(_ref("one"), parent=_ref("two")), child], "循环"),
                ([dict(_ref("one"), dependencies=[_ref("two")]), child], "循环"),
                ([dict(_ref("one"), dependencies=[_ref("one")])], "循环"),
                ([dict(_ref("one"), dependencies=[_ref("separate")])], "未知"),
                ([dict(_ref("one"), dependencies=[_ref("two"), _ref("two")])], "重复"),
                ([_ref("one"), _ref("ghost")], "未知")):
            with self.subTest(reason=reason, members=members):
                self.group_file(members)
                result = tasks.snapshot(self.root)
                self.assertIn(reason, str(result["issues"]))
                self.assertFalse(result["groups"])
                self.assertTrue(all(t["group_id"] is None for t in result["tasks"]))
        path.write_text('{"version":1,"version":1,"groups":[]}')
        self.assertTrue(tasks.snapshot(self.root)["issues"])
        path.unlink()
        path.symlink_to(self.home / "anything")
        self.assertTrue(tasks.snapshot(self.root)["issues"])

    def test_scene_binding_and_owner_evidence(self):
        msg = self.post(id="scene", call={})
        schema.message_path(self.root, msg).unlink()
        plan = dict(project_id="default", call_id=msg["id"], action="media.probe",
                    request_sha256=hashlib.sha256((msg["body"] + "\n").encode()).hexdigest())
        plan["plan_id"] = plans.digest(plan)
        msg.update(v=2, runs=[])
        msg["call"].update(cli="@scene", plan=plan)
        self.save(msg)
        self.assertEqual(self.read(msg)["stage"], "approve")
        for i in range(2):
            rid = "run_%08d" % i
            manifest = deliveries.publish(self.root, "default", "scene", rid, plan["plan_id"], {"file.txt": b"ok"})
            msg["runs"].append(dict(managed=True, run_id=rid, plan=plan, status="done",
                                    acked_at=schema.now_iso(), delivery=manifest))
        msg["status"] = "done"
        self.save(msg)
        ref = plans.reference(msg["runs"][0]["delivery"])
        ref["target_id"] = ref.pop("call_id")
        with patch.object(plans, "check_acceptance", return_value={"checked": True}):
            review = schema.post_message(self.root, dict(self.raw, kind="review",
                                         review=dict(**ref, verdict="accept", comment="只验收第一轮")), owner_decision=True)
        old = self.read(msg, ref["run_id"])
        self.assertEqual((old["kind"], old["review"], old["delivery_id"]), ("scene", "通过", ref["delivery_id"]))
        self.assertEqual(self.read(msg)["review"], "未验证")
        review["review"]["evidence"] = {}
        self.save(review)
        self.assertEqual(self.read(msg, ref["run_id"])["risk"], "unknown")
        review["review"]["evidence"] = {"checked": True}
        review["review"]["delivery_id"] = msg["runs"][1]["delivery"]["delivery_id"]
        self.save(review)
        self.assertEqual(self.read(msg, ref["run_id"])["review"], "未验证")
        msg["call"]["plan"] = dict(plan, revision=2)
        self.save(msg)
        pending = self.read(msg)
        self.assertEqual((pending["run_count"], pending["run_id"], pending["stage"]), (2, None, "approve"))
        self.assertEqual(self.read(msg, ref["run_id"])["delivery_id"], ref["delivery_id"])


    def test_later_retry_and_call_level_ack_cannot_rewrite_earlier_decision(self):
        first = self.fake(self.post())
        original = self.accept(first)
        second = self.fake(first, "重算 28")
        second["followup_acked_at"] = original["created_at"]
        self.save(second)
        self.assertEqual(self.read(second)["delivery"], "待查收")
        later = self.accept(second)
        later["created_at"] = "2090-10-10T12:00:00+00:00"
        self.save(later)
        historic = self.read(second, first["active_run_id"])
        self.assertIn(original["id"], [e["value"] for e in historic["evidence"]])
        self.assertEqual(self.read(second)["review"], "通过")

    def test_conflicting_execution_claim_and_missing_review_time(self):
        call = self.fake(self.post())
        accepted = self.accept(call)
        self.assertEqual(self.read(call)["review"], "通过")
        record = schema.find_message(self.root, call["id"])[1]
        record["runs"][0]["exit_code"] = 1
        self.save(record)
        self.assertEqual(self.read(call)["risk"], "unknown")
        record["runs"][0]["exit_code"] = 0
        record["status"] = "running"
        self.save(record)
        self.assertEqual(self.read(call)["review"], "未验证")
        record["status"] = "done"
        self.save(record)
        accepted["created_at"] = "invalid"
        self.save(accepted)
        self.assertEqual(self.read(call)["review"], "未验证")

    def test_randomized_mixed_rounds_replay_seed_20261230(self):
        """Exercise repeated timestamps and round permutations without any scheduler."""
        rand = random.Random(20261230)
        for trial in range(24):
            msg = self.post(id="trial-%02d" % trial)
            ids = ["run_%04d%04d" % (trial, i) for i in range(rand.randint(2, 6))]
            rand.shuffle(ids)
            states = [rand.choice(("cancelled", "done", "done", "running", "error")) for _ in ids]
            accepted = set(rand.sample(ids, rand.randint(0, len(ids))))
            msg.update(active_run_id=ids[-1], status=states[-1], runs=[
                dict(managed=True, run_id=rid, status=state, started_at=msg["created_at"])
                for rid, state in zip(ids, states)])
            self.save(msg)
            review = dict(self.raw, kind="review", id="rv-%02d" % trial, created_at=schema.now_iso(),
                          accepted_run_ids=sorted(accepted),
                          review=dict(target_id=msg["id"], verdict="accept", comment="合成验收"))
            self.save(review)
            row = self.read(msg)
            self.assertEqual([r["run_id"] for r in row["runs"]], ids)
            expected = [rid in accepted and state == "done" for rid, state in zip(ids, states)]
            self.assertEqual([r["stage"] == "done" for r in row["runs"]], expected, f"trial={trial}")
            self.assertEqual(row["review"] == "通过", expected[-1], f"trial={trial}")

    def test_snapshot_does_not_read_artifact_and_handles_private_paths(self):
        msg = self.fake(self.post())
        original = tasks._read

        def guarded(root, parts, *args):
            self.assertNotIn("artifacts", parts)
            return original(root, parts, *args)

        with patch.object(tasks, "_read", side_effect=guarded):
            self.assertEqual(tasks.snapshot(self.root)["tasks"][0]["execution"], "已结束")
        with patch.dict(os.environ, COLLAB_PRIVATE_DIR=str(self.root / "projects/default/artifacts")):
            row = self.read(msg)
            self.assertFalse(row["output"] or row["log"])
        self.assertEqual(tasks._text("查收/验收"), "查收/验收")

    def test_scene_video_review_needs_the_exact_verification_delivery(self):
        def scene(mid, action, source=None):
            msg = self.post(id=mid, call={})
            schema.message_path(self.root, msg).unlink()
            plan = dict(project_id="default", call_id=mid, action=action, source=source)
            plan["plan_id"] = plans.digest(plan)
            rid = "run_" + mid + "_12345678"
            manifest = deliveries.publish(self.root, "default", mid, rid, plan["plan_id"], {"file.txt": b"ok"})
            msg.update(v=2, status="done", runs=[dict(managed=True, run_id=rid, status="done", plan=plan,
                                                       delivery=manifest, acked_at=schema.now_iso())])
            msg["call"].update(cli="@scene", plan=plan)
            self.save(msg)
            return msg, plans.reference(manifest)

        msg, ref = scene("render", "video.render")
        _, check = scene("verify", "video.verify", source=ref)
        proof = {"played": True, "checked": True, "verification": check}
        block = dict(ref, comment="逐帧复核", verdict="accept")
        block["target_id"] = block.pop("call_id")
        with patch.object(plans, "check_acceptance", return_value=proof):
            review = schema.post_message(self.root, dict(self.raw, kind="review", review=block), owner_decision=True)
        self.assertEqual(self.read(msg)["review"], "通过")
        for field, wrong in (("played", False), ("checked", False),
                             ("verification", dict(check, manifest_digest="9"*64))):
            broken = copy.deepcopy(review)
            broken["review"]["evidence"][field] = wrong
            self.save(broken)
            self.assertEqual(self.read(msg)["review"], "未验证")


class Peers(Workspace):
    def setUp(self):
        super().setUp()
        self.addCleanup(install(self.home / "fake-vault").stop)
        self.a = peer_store.Store.init(self.root, "开发机", "default")
        self.b, self.c = [self.node(name) for name in ("second", "third")]

    def node(self, folder):
        path = self.home / folder
        path.mkdir()
        store = peer_store.Store.init(path, "同名", "default", uid=self.a.node["uid"])
        test_peers.connect(self.a, store)
        return store

    def peer(self, ref, *, node=None):
        return tasks.detail((node or self.a).root, "default", ref["origin"], ref["call_id"], ref["run_id"])

    def sync(self):
        test_peers.pump(self.a, self.b)

    def post_file(self):
        ref = self.a.post(self.b.id, "合成文件", peer_model.FILE, b"private-synthetic-input")
        self.sync()
        _, data = self.b.claim()
        self.sync()
        return ref, data

    def test_bidirectional_retry_pickup_and_review(self):
        ref, data = self.post_file()
        self.b.finish(ref, files=peer_actions.inspect_file(data))
        self.sync()
        receipt = self.a.detail(ref)["delivery"]
        before = _stamp(self.root)
        item = self.peer(ref)
        self.assertEqual((item["origin"], item["device"], item["direction"]), (self.a.id, self.b.id, "out"))
        self.assertEqual((item["delivery"], item["review"]), ("待查收", "未验证"))
        self.assertTrue(item["started"] and item["finished"])
        self.assertEqual(item["delivery_id"], receipt["delivery_id"])
        self.assertNotIn("private-synthetic-input", str(item))
        self.assertNotIn("report.json", str(item))
        self.assertFalse(self.a.detail(ref)["acked"])
        self.assertEqual(before, _stamp(self.root))
        self.a.pickup(ref, receipt)
        self.assertEqual(self.peer(ref)["review"], "未验证")
        self.a.pickup(ref, receipt, {"verdict": "revise", "comment": "请重算"})
        self.sync()
        remote = self.peer(ref, node=self.b)
        self.assertEqual((remote["device"], remote["peer"], remote["review"]), ("local", self.a.id, "需修改"))
        next_ref = self.a.retry(ref)
        self.sync()
        _, data = self.b.claim()
        self.b.finish(next_ref, files=peer_actions.inspect_file(data))
        self.sync()
        receipt2 = self.a.detail(next_ref)["delivery"]
        self.a.pickup(next_ref, receipt2)
        self.a.pickup(next_ref, receipt2, test_peers.ACCEPT)
        self.sync()
        old, current = self.peer(ref), self.peer(next_ref)
        self.assertEqual(old["feedback"][0]["text"], "请重算")
        self.assertNotIn("请重算", str(current))
        self.assertEqual((current["run_count"], current["stage"]), (2, "done"))
        self.assertEqual([r["review"] for r in current["runs"]], ["需修改", "通过"])
        self.assertEqual(len(tasks.snapshot(self.root)["tasks"]), 1)
        self.assertEqual(self.peer(next_ref, node=self.b)["review"], "通过")
        with self.assertRaises(LookupError):
            tasks.detail(self.root, "studio", ref["origin"], ref["call_id"])

    def test_two_projects_three_devices_same_call_ids_and_agents(self):
        same = "call_" + "1" * 32
        for node in (self.b, self.c):
            node.post(self.a.id, "相同标题", peer_model.FILE, b"abc", request_id=same, sender="codex")
            test_peers.pump(node, self.a)
        self.a.post(self.b.id, "相同标题", peer_model.FILE, b"abc", request_id=same)
        self.post(id=same)
        for i in range(10):
            self.post(id="local-%d" % i, project="studio" if i % 2 else "default")
        self.group_file([dict(_ref(same), dependencies=[_ref(same, self.b.id)])])
        data = tasks.snapshot(self.root)
        self.assertFalse(data["issues"])
        self.assertEqual(len(data["tasks"]), 14)
        rows = [t for t in data["tasks"] if t["call_id"] == same]
        self.assertEqual({r["origin"] for r in rows}, {"local", self.a.id, self.b.id, self.c.id})
        for row in data["tasks"]:
            item = tasks.detail(self.root, row["project"], row["origin"], row["call_id"], row["run_id"])
            self.assertEqual({k: item[k] for k in row}, row)
        self.assertEqual(len(tasks.snapshot(self.root, "studio")["tasks"]), 5)

    def test_offline_cancel_uncertain_lost_review_and_revocation(self):
        ref, _ = self.post_file()
        self.assertEqual(self.peer(ref)["execution"], "运行中")
        with self.a.tx() as db:
            db.execute("UPDATE links SET last_seen=0")
        offline = self.peer(ref)
        self.assertEqual((offline["device_status"], offline["execution"]), ("离线", "未知"))
        self.assertIsNone(offline["finished"])
        self.a.cancel(ref)
        self.assertEqual(self.peer(ref)["execution"], "中止请求")
        self.sync()
        self.b.finish(ref, uncertain=True, reason="退出结果未知")
        self.sync()
        unknown = self.peer(ref)
        self.assertEqual(unknown["risk"], "unknown")
        self.assertIsNone(unknown["finished"])
        self.b.reconcile(ref)
        self.sync()
        self.assertEqual(self.peer(ref)["execution"], "错误")
        with self.a.tx() as db:
            db.execute("UPDATE jobs SET review=?", (json.dumps(test_peers.ACCEPT),))
        self.assertEqual(self.peer(ref)["review"], "未验证")
        with self.a.tx() as db:
            db.execute("UPDATE links SET enabled=0")
        revoked = self.peer(ref)
        self.assertEqual(revoked["device_status"], "已撤权")
        self.assertFalse(revoked["feedback"] or revoked["description"] or revoked["output"])
        self.assertNotIn("合成文件", str(revoked))

    def test_no_migration_wrong_origin_or_missing_project(self):
        ref = self.a.post(self.b.id, "仅限本项目", peer_model.FILE, b"")
        with self.a.tx() as db:
            db.execute("DROP TABLE permits")
        before = _stamp(self.root)
        self.assertEqual(len(tasks.snapshot(self.root)["tasks"]), 1)
        self.assertEqual(_stamp(self.root), before)
        with self.a.tx() as db:
            db.execute("UPDATE jobs SET origin=?", (self.c.id,))
        self.assertFalse(tasks.snapshot(self.root)["tasks"])
        with self.assertRaises(LookupError):
            self.peer(ref)
        with self.a.tx() as db:
            db.execute("UPDATE jobs SET origin=?", (self.a.id,))
        (self.root / projects.FILENAME).unlink()
        self.assertEqual(tasks.snapshot(self.root)["tasks"], [])
        self.assertFalse((self.root / projects.FILENAME).exists())
