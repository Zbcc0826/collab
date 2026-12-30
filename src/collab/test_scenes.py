"""受限计划契约、旧客户端、撤权和按轮次裁决回归。默认无需媒体工具。"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from collab import (cli, mail, mcp_server, media, media_tools, plans, projects, registry,
                    pulse, runners, scenes, schema, watch)
from collab.overlay import data, scene_api


class SceneCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = patch.dict(os.environ, COLLAB_ROOT=str(self.root), COLLAB_CODEX_PROBE="0",
                              COLLAB_AGY_LIVE_QUOTA_DISABLE="1", COLLAB_CODEX_SESSIONS_DIR=str(self.root / "empty"),
                              COLLAB_SCENE_ACTIONS=",".join(scenes.STEPS), COLLAB_SCENE_DENY_STEPS="")
        self.env.start()
        self.addCleanup(self.env.stop)
        registry.read(self.root)
        self.create("studio", "video", ["probe", "render", "verify", "generate"])
        self.raw = {"v": 1, "kind": "call", "from": "agy", "to": "codex", "project": "studio",
                    "subject": "样片", "body": "逐帧核对"}

    def create(self, pid, preset, groups):
        return projects.create_project(self.root, pid, scene={
            "preset": preset, "enabled_groups": groups, "config_rev": 0})

    def call(self, intent, files=None, **extra):
        return schema.post_message(self.root, dict(self.raw, call={"intent": intent}, **extra), imported=files)

    def run_one(self, msg, **kwargs):
        return runners.run_saved(self.root, msg["id"], approve_plan=msg["call"]["plan"]["plan_id"], **kwargs)

    def ack(self, msg, i=-1):
        r = msg["runs"][i]
        return runners.ack_delivery(self.root, msg["id"], run_id=r["run_id"],
                                    snapshot_id=r["snapshot_id"], acked_by="user")["message"]

    def review(self, msg, i=-1, verdict="accept", **opts):
        d = msg["runs"][i]["delivery"]
        block = {"target_id": msg["id"], "verdict": verdict, "comment": "本轮测试",
                 **{k: d[k] for k in ("run_id", "delivery_id", "manifest_digest")}}
        return schema.post_message(self.root, dict(self.raw, kind="review", review=block),
                                   owner_decision=True, **opts)

    def path(self, msg):
        return self.root / "projects" / msg["project"] / "artifacts" / msg["id"]

    def saved(self, msg):
        return schema.find_message(self.root, msg["id"])[1]


class SceneTests(SceneCase):
    def setUp(self):
        super().setUp()
        lock = patch.object(media, "tool_lock", side_effect=lambda action: {name: "a"*64 for name in media_tools._tools(action)})
        self.lock = lock.start()
        self.addCleanup(lock.stop)
        versions = patch.object(media, "check_available", return_value={"ffprobe": "test"})
        versions.start()
        self.addCleanup(versions.stop)
        payload = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720}]}
        pipe = patch.object(media, "invoke", return_value=plans.encode(payload))
        self.pipe = pipe.start()
        self.addCleanup(pipe.stop)

    def probe(self, **kwargs):
        return self.call({"action": "media.probe"}, {"preview.mp4": b"first"}, **kwargs)

    def command(self, *args, ok=True):
        output, err = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(err):
            status = cli.main(list(args))
        self.assertEqual(status == 0, ok, err.getvalue())
        return (output if ok else err).getvalue().strip()

    def test_cli_project_policy_and_explicit_exact_review(self):
        basic = ["--from", "agy", "--to", "codex", "--subject", "核对", "--body", "检查视频"]
        with patch("collab.availability.check_all", side_effect=AssertionError("空白派单无需探测模型")):
            project = self.command("project", "create", "--name", "plain", "--preset", "blank")
            cid = self.command("post", "call", "--project", project, *basic).splitlines()[0]
        self.assertIsNone(schema.find_message(self.root, cid)[1]["call"]["cli"])
        configure = ["project", "scene", project, "--preset", "video", "--groups", "probe", "--scene-rev", "1"]
        self.assertEqual(json.loads(self.command(*configure))["enabled_groups"], ["probe"])
        self.assertIn("已更新", self.command(*configure, ok=False))
        self.assertIn("工具组", self.command("post", "call", "--project", project, *basic,
                                         "--action", "video.render", ok=False))
        self.pipe.assert_not_called()
        video = self.root / "sample.mp4"
        video.write_bytes(b"first")
        cid = self.command("post", "call", "--project", project, *basic, "--action", "media.probe",
                           "--media", str(video)).splitlines()[0]
        plan = json.loads(self.command("scene", "inspect", cid))
        self.assertEqual(plan["steps"], ["probe"])
        self.command("run", cid, ok=False)
        self.pipe.assert_not_called()
        self.command("run", cid, "--approve-plan", plan["plan_id"])
        detail = json.loads(self.command("pickup", cid, "--json"))
        d = detail["delivery"]
        self.assertEqual(self.pipe.call_count, 1)
        review = ["post", "review", *basic, "--target", cid, "--verdict", "accept", "--comment", "确认参数",
                  "--run-id", d["run_id"], "--delivery-id", d["delivery_id"], "--manifest-digest", d["manifest_digest"]]
        self.assertIn("查收", self.command(*review, "--owner-confirm", ok=False))
        self.command("pickup", cid, "--run-id", d["run_id"], "--snapshot-id", detail["snapshot_id"], "--ack")
        self.assertIn("明确确认", self.command(*review, ok=False))
        self.command(*review, "--owner-confirm")
        self.assertIn("已有裁决", self.command(*review, "--owner-confirm", ok=False))
        export = ["scene", "export", cid, "--run-id", d["run_id"], "--dest", str(self.root/"package")]
        self.assertEqual(json.loads(self.command(*export)), d)
        self.command(*export, ok=False)
        self.assertEqual(json.loads((self.root/"package"/"manifest.json").read_bytes()), d)

    def test_legacy_json_scanner_cannot_acknowledge_or_review_scene_rounds(self):
        ordinary = schema.post_message(self.root, dict(self.raw, call={}))
        first = self.run_one(self.probe())
        second = self.run_one(first, force=True, expected_run_id=first["runs"][-1]["run_id"])
        self.ack(second)
        decision = self.review(second)
        before = self.saved(second)
        old = [json.loads(p.read_bytes()) for p in self.root.glob("inbox/*/*.json")]
        self.assertEqual([m["id"] for m in old], [ordinary["id"]])
        self.assertEqual(schema.message_path(self.root, ordinary).suffix, ".json")
        rows = schema.list_messages(self.root, project="studio")
        self.assertEqual(len(rows), 5)
        hud = data.build_messages_payload(self.root, project="studio")
        self.assertEqual(hud["pickup_counts_by_from"], {"agy": 1})
        self.assertEqual(hud["pending_pickups"][0]["round_number"], 1)
        self.assertEqual(hud["pending_pickups"][0]["run_id"], before["runs"][0]["run_id"])
        queue = mcp_server.collect_delivery_views(self.root, caller="agy", is_locked=True)
        self.assertEqual([row["run_id"] for row in queue["pending_pickups"]], [before["runs"][0]["run_id"]])
        for m in rows:
            if m["id"] == ordinary["id"]:
                continue
            self.assertEqual(m["v"], 2)
            self.assertEqual(schema.message_path(self.root, m).suffix, ".collab2")
            self.assertEqual(schema.assemble_message(m, self.root, new=False)["v"], 2)
        self.assertIsNone(before["runs"][0]["acked_at"])
        self.assertTrue(before["runs"][1]["acked_at"])
        self.assertEqual(decision["accepted_run_ids"], [before["runs"][1]["run_id"]])
        self.assertEqual(len(pulse._scan_inbox(self.root, None, project="studio")[0]), 5)
        self.assertEqual(len(projects._scan_project_messages_lockfree(self.root, "studio")), 5)
        with self.assertRaises(ValueError):
            schema.post_message(self.root, dict(self.raw, v=2, call={}))

    def test_legacy_config_and_project_cas(self):
        legacy = projects.create_project(self.root, "old")
        self.assertNotIn("scene", legacy)
        old = schema.post_message(self.root, dict(self.raw, project="old", call={"cli": "codex"}))
        self.assertNotIn("plan", old["call"])
        edit = {"preset": "blank", "config_rev": 0, "enabled_groups": []}
        changed = projects.update_project(self.root, "old", scene=edit)
        self.assertEqual(changed["scene"]["config_rev"], 1)
        self.assertEqual(schema.assemble_message(old, self.root, new=False)["call"]["cli"], "codex")
        for bad in (None, edit, dict(edit, config_rev=True), dict(edit, config_rev=1, enabled_groups=["probe","probe"]),
                    dict(edit, config_rev=1, enabled_groups=["cloud"]), dict(edit, config_rev=1, other="x")):
            with self.assertRaises(ValueError):
                projects.update_project(self.root, "old", name="wrong", scene=bad)
        self.assertEqual(projects.get_project(self.root, "old"), changed)
        self.assertEqual(projects.update_project(self.root, "old", name="title")["scene"], changed["scene"])
        self.assertNotIn("scene", projects.get_project(self.root, "default"))

    def test_empty_manual_and_rejected_legacy_execution(self):
        self.create("empty", "blank", [])
        manual = dict(self.raw, project="empty", call={})
        msg = schema.post_message(self.root, manual)
        self.assertIsNone(msg["call"]["cli"])
        with self.assertRaises(ValueError):
            runners.preclaim_run(self.root, msg["id"], force=True)
        for unsafe in [{"cli": "codex"}, {"cli": "api"}, {"cli": "@scene"}, {"plan": {}},
                       {"intent": {"action": "media.probe"}}]:
            with self.assertRaises(ValueError):
                schema.post_message(self.root, dict(manual, call=unsafe))
        reply = {"v": 1, "kind": "report", "from": "codex", "to": "agy", "subject": "已核对",
                 "body": "意见已附上", "report": {"target_id": msg["id"], "status": "done", "output_path": "", "summary": "人工检查完成"}}
        schema.post_message(self.root, reply)
        self.assertEqual(self.saved(msg)["status"], "done")
        self.pipe.assert_not_called()

    def test_probe_only_rejects_unapproved_operations_all_entrypoints(self):
        projects.update_project(self.root, "studio", scene={
            "preset": "video","enabled_groups": ["probe"], "config_rev": 1})
        for action in ("video.render", "video.generate", "video.verify", "upload", "exec", "shell"):
            with self.assertRaises(ValueError):
                self.call({"action": action})
        for key in ("command", "output", "shot", "url", "steps", "worktree"):
            with self.assertRaises(ValueError):
                self.call({"action": "media.probe", key: "other"}, {"preview.mp4": b"x"})
        for item in ({"cli": "codex"}, {"cwd": "/"}, {"mode": "edit"}, {"dispatch_mode": "auto"},
                     {"worktree": True}, {"input_path": "/tmp/no"}, {"overwrite": True}, {"sandbox": "workspace-write"}):
            with self.assertRaises(ValueError):
                schema.post_message(self.root, dict(self.raw, call=dict(item, intent={"action": "media.probe"})))
        probe = self.probe()
        plan = probe["call"]["plan"]
        self.assertEqual(plan["steps"], ["probe"])
        self.assertEqual(set(plan["tools"]), {"ffprobe"})
        for call in (probe["call"], dict(probe["call"], cli="codex")):
            with self.assertRaises(ValueError):
                runners.execute_call(call, runner=Mock(side_effect=AssertionError))
        with self.assertRaises(ValueError):
            media_tools.invoke(plan, "ffmpeg", [], [], 4, lambda: True)
        for approval in ("0"*64, None, ""):
            with self.assertRaises(ValueError):
                runners.run_saved(self.root, probe["id"], force=True, approve_plan=approval)
        registry.set_wake_mode(self.root, "codex", "dispatch")
        with patch("collab.availability.check_all", return_value={}):
            result = watch.watch_once(self.root, project="studio", dispatch=True, allow_writes=True)
        self.assertEqual(result["dispatched"], [])
        self.assertIn("dispatch_mode_manual", {r["reason"] for r in result["skipped"]})
        self.assertNotIn("runs", self.saved(probe))
        self.pipe.assert_not_called()

    def test_request_digest_and_bad_shot_stop_before_execution(self):
        for shot in ("", False, [], 0):
            with self.assertRaises(ValueError):
                self.call({"action": "video.render", "shot": shot})
        msg = self.probe()
        request = self.path(msg) / "input.md"
        request.write_text("mutated", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "input.md"):
            self.run_one(msg)
        request.unlink()
        with self.assertRaisesRegex(ValueError, "input.md"):
            self.run_one(msg)
        self.assertNotIn("runs", self.saved(msg))
        self.pipe.assert_not_called()

    def test_historical_reports_are_runner_owned_and_pin_their_own_output(self):
        one = self.run_one(self.probe(), idempotency_key="r1")
        first = one["runs"][0]
        replay = self.run_one(one, force=True, expected_run_id=first["run_id"])
        replay_args = ["run", one["id"], "--idempotency-key", "r1"]
        self.assertIn(first["artifact_path"], self.command(*replay_args))
        self.assertIn(first["artifact_path"], json.loads(self.command(*replay_args, "--detach"))["output_path"])
        self.assertEqual(self.pipe.call_count, 2)
        self.assertFalse(data.read_safe_preview(self.root, one["id"], "output", run_id="run_unlisted")["available"])
        reports = schema.list_messages(self.root, kind="report", project="studio")
        self.assertEqual(len(reports), 2)
        for record in replay["runs"]:
            report = next(r for r in reports if r["id"] == record["report_id"])
            self.assertEqual(report["report"]["run_id"], record["run_id"])
            output = self.root / record["artifact_path"]
            self.assertEqual(report["report"]["output_path"], str(output))
            self.assertTrue(output.is_file())
            self.assertIn(record["run_id"], output.parts)
            with self.assertRaisesRegex(ValueError, "执行器"):
                schema.post_message(self.root, {"v": 1, "kind": "report", "from": "codex", "to": "agy",
                    "subject": "用户补充", "body": "自填", "report": dict(report["report"], summary="伪造")})
        changed = dict(first, plan=dict(first["plan"], budget=1))
        with self.assertRaisesRegex(ValueError, "计划不匹配"):
            plans.read_delivery(self.root, replay, changed)

    def test_explicit_denial_is_checked_again_on_retry(self):
        first = self.run_one(self.probe())
        rid = first["runs"][0]["run_id"]
        with patch.dict(os.environ, COLLAB_SCENE_ACTIONS="video.render"):
            with self.assertRaisesRegex(ValueError, "本机策略"):
                self.run_one(first, force=True, expected_run_id=rid)
        with patch.dict(os.environ, COLLAB_SCENE_DENY_STEPS="encode"):
            for action in ("video.render", "video.verify"):
                with self.assertRaisesRegex(ValueError, "本机策略"):
                    scenes.authorize(first["call"]["plan"]["scene"], action)
        with patch.object(media, "tool_lock", return_value={"ffprobe": "b"*64}):
            with self.assertRaisesRegex(ValueError, "版本"):
                self.run_one(first, force=True, expected_run_id=rid)
        projects.update_project(self.root, "studio", archived=True)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.run_one(first, force=True, expected_run_id=rid)
        self.assertEqual(self.pipe.call_count, 1)

    def test_pinned_version_retry_missing_inputs_dedupe_and_late_claim(self):
        first = self.run_one(self.probe(), idempotency_key="old")
        rid = first["runs"][0]["run_id"]
        self.ack(first)
        self.review(first)
        d = first["runs"][0]["delivery"]
        original = plans.read_delivery(self.root, first, first["runs"][0])
        v2 = dict(scenes.PRESETS["video"], version=2, default_groups=[])
        with patch.dict(scenes.PRESETS, video=v2):
            proj = projects.update_project(self.root, "studio", scene={
                "preset": "video", "config_rev": 1, "enabled_groups": []})
            self.assertEqual(proj["scene"]["preset_version"], 2)
            with self.assertRaises(ValueError):
                self.probe()
            second = self.run_one(first, force=True, expected_run_id=rid)
        self.assertEqual(second["runs"][1]["plan"]["scene"]["preset_version"], 1)
        with self.assertRaises(runners.RunConflict):
            self.run_one(first, force=True, expected_run_id=rid)
        with self.assertRaises(runners.RunConflict):
            runners.run_saved(self.root, first["id"], claim_run_id=rid)
        with self.assertRaises(runners.RunConflict):
            self.run_one(second, force=True)
        pid = first["call"]["plan"]["plan_id"]
        source = self.path(first) / "inputs" / pid / "preview.mp4"
        source.write_bytes(b"wrong")
        retry = dict(force=True, expected_run_id=second["runs"][1]["run_id"])
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.run_one(second, **retry)
        source.unlink()
        with self.assertRaisesRegex(ValueError, "preview.mp4"):
            self.run_one(second, **retry)
        reused = runners.preclaim_run(self.root, first["id"], idempotency_key="old")
        self.assertEqual(reused["run_id"], rid)
        self.assertEqual(self.pipe.call_count, 2)
        self.assertEqual(plans.read_delivery(self.root, second, second["runs"][0]), original)
        self.assertEqual(second["runs"][0]["delivery"], d)
        self.assertNotIn(first["id"], mail._latest_verdicts_by_call(schema.list_messages(self.root)))

    def test_write_failure_does_not_poison_same_plan_retry(self):
        with patch.object(schema, "write_message", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.probe(id="intent-fixed")
        msg = self.run_one(self.probe(id="intent-fixed"))
        rid, old = msg["runs"][0]["run_id"], msg["call"]["plan"]["plan_id"]
        args = (self.root, msg["id"], rid, old, {"action":"media.probe"}, {"preview.mp4":b"next"})
        with patch.object(schema, "write_message", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                plans.revise(*args)
        self.assertEqual(self.saved(msg)["call"], msg["call"])
        next_plan = plans.revise(*args)
        with self.assertRaises(ValueError):
            plans.revise(*args)
        with self.assertRaises(ValueError):
            self.run_one(msg, force=True, expected_run_id=rid)
        updated = self.run_one(self.saved(msg), force=True, expected_run_id=rid)
        self.assertEqual(updated["runs"][1]["plan"], next_plan)
        self.assertEqual(updated["runs"][0]["plan"]["plan_id"], old)
        first = mcp_server.build_pickup_detail(self.root, updated, run_id=rid)
        self.assertEqual(first["plan"]["plan_id"], old)
        self.assertEqual(first["delivery"]["delivery_id"], msg["runs"][0]["delivery"]["delivery_id"])


    def test_round_33_first_approved_retained_with_independent_verdict(self):
        msg = self.run_one(self.probe(), idempotency_key="one")
        rid = msg["runs"][0]["run_id"]
        self.ack(msg)
        self.review(msg)
        for i in range(2, 34):
            msg = self.run_one(msg, force=True, expected_run_id=msg["runs"][-1]["run_id"],
                               no_feedback=True, idempotency_key="repeat-%s" % i)
            self.ack(msg)
        self.assertEqual(len(msg["runs"]), 33)
        self.assertEqual(msg["runs"][0]["run_id"], rid)
        first = mcp_server.build_pickup_detail(self.root, self.saved(msg), run_id=rid)
        self.assertEqual(first["reviews"][0]["verdict"], "accept")
        self.assertEqual(first["delivery"]["run_id"], rid)
        self.assertEqual(mcp_server.build_pickup_detail(self.root, self.saved(msg))["reviews"], [])
        self.assertEqual(plans.read_delivery(self.root, msg, msg["runs"][0]).keys(), {"probe.json"})
        self.assertEqual(runners.preclaim_run(self.root, msg["id"], idempotency_key="one")["run_id"], rid)

    def test_replayed_confirmation_cannot_change_round_or_approve_twice(self):
        msg = self.run_one(self.probe())
        tokens = scene_api.Approvals()
        ref = plans.reference(msg["runs"][0]["delivery"])
        first = scene_api.detail(self.root, ref, tokens)
        self.assertTrue(first["integrity"])
        body = dict(reference=ref, approval=first["approval"], confirm=True, verdict="accept", comment="已核对")
        with self.assertRaisesRegex(ValueError, "查收"):
            scene_api.review(self.root, body, tokens)
        self.ack(msg)
        with self.assertRaisesRegex(ValueError, "过期"):
            scene_api.review(self.root, body, tokens)
        with patch("collab.overlay.scene_api.time.monotonic", return_value=0):
            body["approval"] = tokens.issue(ref)
        with patch("collab.overlay.scene_api.time.monotonic", return_value=601):
            with self.assertRaisesRegex(ValueError, "过期"):
                scene_api.review(self.root, body, tokens)
        body["approval"] = tokens.issue(ref)
        result = scene_api.review(self.root, body, tokens)
        self.assertTrue(result["ok"])
        later = self.run_one(msg, force=True, expected_run_id=ref["run_id"])
        body["reference"] = plans.reference(later["runs"][1]["delivery"])
        body["approval"] = tokens.issue(ref)
        with self.assertRaisesRegex(ValueError, "过期"):
            scene_api.review(self.root, body, tokens)
        self.assertEqual(self.saved(msg)["runs"][1]["acked_at"], None)
        self.review(later, verdict="reject")
        overlay = data.build_messages_payload(self.root, project="studio")
        verdicts = {r["run_id"]: r["followup_activity"]["latest_verdict"] for r in overlay["recent_deliveries"]}
        self.assertEqual(verdicts[ref["run_id"]], "accept")
        self.assertEqual(verdicts[body["reference"]["run_id"]], "reject")

    def test_managed_skill_scene_example_proposes_without_execution(self):
        from collab import setup_client

        for include_mcp in (False, True):
            with self.subTest(include_mcp=include_mcp):
                text = setup_client.render_skill_md(
                    self.root, display_cli="collab", agent="agy",
                    server_name="collab", include_mcp=include_mcp,
                )
                example = text.split("## 本人留言与本机场景", 1)[1].split("\n## ", 1)[0]
                args = json.loads(example.split("```json\n", 1)[1].split("\n```", 1)[0])
                server = mcp_server.CollabMCPServer(self.root, default_agent="agy")
                result = server.call_tool("collab_post_call", args)
                self.assertFalse(result["isError"], result.get("content"))
                message = self.saved(result["structuredContent"])
                plan = message["call"]["plan"]
                self.assertEqual((plan["action"], plan["shot"]), ("video.render", "camera"))
                self.assertIn("plan_id", plan)
                self.assertEqual(message["visibility"], "participants")
                self.assertNotIn("runs", message)
        self.pipe.assert_not_called()

    def test_mcp_suggest_only_and_single_round_pickup(self):
        server = mcp_server.CollabMCPServer(self.root, default_agent="agy")
        def request(name, **args):
            return server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": name, "arguments": args}})["result"]
        args = dict(project="studio", subject="渲染", prompt="受限测试", to="codex")
        proposed = request("collab_post_call", intent={"action": "video.render", "shot": "camera"}, **args)
        self.assertFalse(proposed.get("isError"), proposed["content"])
        proposal = proposed["structuredContent"]
        self.assertTrue(request("collab_run", id=proposal["id"], wait_sec=0)["isError"])
        self.assertNotIn("runs", self.saved(proposal))
        for extra in (dict(cli="codex"), dict(intent={"action": "video.render", "command": "unused"}),
                      dict(intent={"action": "media.probe", "source": {"path": "private"}})):
            with patch.object(server, "_ensure_recipient_available"):
                rejected = request("collab_post_call", **args, **extra)
            self.assertTrue(rejected.get("isError"), rejected["content"])
        self.pipe.assert_not_called()
        probe = self.run_one(self.probe())
        run = probe["runs"][0]
        pickup = request("collab_pickup", id=probe["id"], run_id=run["run_id"], ack=False)
        result = pickup["structuredContent"]
        self.assertEqual(result["delivery"]["manifest_digest"], run["delivery"]["manifest_digest"])
        self.assertNotIn("preview.mp4", str(result["delivery"]))
        self.assertEqual(result["plan"]["steps"], ["probe"])
        with patch.object(server, "_ensure_recipient_available"):
            denied = request("collab_post_review", target_id=probe["id"], subject="测试",
                             verdict="accept", comment="不能代审", to="codex")
        self.assertTrue(denied.get("isError"))
        self.assertFalse(self.saved(probe)["runs"][0]["acked_at"])

    def test_private_delivery_cannot_be_forwarded_or_broadened(self):
        msg = self.run_one(self.probe())
        ref = plans.reference(msg["runs"][0]["delivery"])
        with self.assertRaisesRegex(ValueError, "可见"):
            self.call({"action": "video.verify", "source": ref}, visibility="project")
        with self.assertRaisesRegex(ValueError, "可见"):
            self.call({"action": "media.probe", "source": ref}, to="gemini")
        with self.assertRaisesRegex(ValueError, "可见"):
            self.call({"action": "media.probe", "source": ref}, **{"from": "gemini"})

    def test_cancellation_before_publish_never_exposes_delivery(self):
        msg = self.probe()
        def cancel(*_):
            runners.cancel_call(self.root, msg["id"], "取消")
            return b'{"streams":[{"codec_type":"video"}]}'
        self.pipe.side_effect = cancel
        with self.assertRaisesRegex(ValueError, "中止"):
            self.run_one(msg)
        result = self.saved(msg)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("delivery", result["runs"][0])
        self.assertFalse(list((self.path(msg) / "runs").glob("*/delivery")))

    def test_file_or_report_replacement_does_not_carry_evidence(self):
        msg = self.run_one(self.probe())
        run = msg["runs"][0]
        self.ack(msg)
        path = self.path(msg) / "runs" / run["run_id"] / "delivery" / "probe.json"
        path.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.review(msg)
        ref = plans.reference(run["delivery"])
        info = scene_api.detail(self.root, ref, scene_api.Approvals())
        self.assertFalse(info["integrity"])
        self.assertTrue(info["blocked"])
        self.assertFalse(schema.list_messages(self.root, kind="review"))
        self.review(msg, verdict="revise")

    def test_mac_lock_tracks_changes_to_the_packaged_codec(self):
        release = self.root / "tools"
        exe, lib = release / "bin" / "ffmpeg", release / "lib" / "libavcodec.63.dylib"
        for path in (exe, lib):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"v1")
        with patch("collab.media_tools.sys.platform", "darwin"):
            before = media_tools._lock(exe)
            lib.write_bytes(b"new codec")
            self.assertNotEqual(media_tools._lock(exe), before)
            lib.unlink()
            lib.symlink_to(exe)
            with self.assertRaisesRegex(ValueError, "运行库"):
                media_tools._lock(exe)

    def test_unsupported_host_and_missing_program_fail_closed(self):
        with patch("collab.media_tools.os.access", return_value=False):
            with self.assertRaisesRegex(ValueError, "隔离"):
                media_tools._command(Path("/usr/bin/ffprobe"))
        with patch.dict(os.environ, COLLAB_MEDIA_BIN=str(self.root/"no-tools")):
            with self.assertRaisesRegex(FileNotFoundError, "ffprobe"):
                media_tools.tool_lock("media.probe")
        with patch("collab.media_tools._binary", return_value=Path(__file__)), patch("collab.media_tools._pipe") as start:
            with self.assertRaises(ValueError):
                media_tools.invoke({"action": "media.probe", "tools": {"ffprobe": "b"*64}}, "ffprobe", [], [], 10, lambda:True)
            start.assert_not_called()
