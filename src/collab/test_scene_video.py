"""可选的真实 CPU 端到端验收。仅使用程序生成的基准素材。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from collab import (decisions, media, media_tools, plans, projects, registry, runners, scene_cli, schema)
from collab.overlay import scene_api
from collab.test_scenes import SceneCase


class FrameTests(TestCase):
    def test_incomplete_timing_and_wrong_motion_are_rejected(self):
        timeline = media._timeline("subject")
        probe = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": 1280,
                              "height": 720, "pix_fmt": "yuv420p", "avg_frame_rate": "24/1"}],
                 "frames": [{"best_effort_timestamp_time": f"{i/24:.6f}"} for i in range(120)]}
        pts = media._timing(probe)
        rows = [{"frame": i, "pts_us": pts[i], "subject_x": media._position(timeline, i)[0],
                 "landmark_x": 640} for i in range(120)]
        media._check_track(rows, timeline)
        for index in (0, 11, 12, 59, 107, 108, 119):
            invalid = rows.copy()
            invalid[index] = dict(invalid[index], subject_x=invalid[index]["subject_x"]+4)
            with self.assertRaisesRegex(ValueError, f"第 {index} 帧"):
                media._check_track(invalid, timeline)
        with self.assertRaises(ValueError):
            media._check_track(rows, media._timeline("camera"))
        probe["frames"][59] = probe["frames"][58]
        with self.assertRaisesRegex(ValueError, "59"):
            media._timing(probe)
        probe["frames"].pop()
        with self.assertRaisesRegex(ValueError, "120"):
            media._timing(probe)
        with self.assertRaises(ValueError):
            media.source_files(None, plans.encode(dict(timeline, command="unexpected")))


@skipUnless(os.environ.get("COLLAB_TEST_VIDEO") == "1", "设置 COLLAB_TEST_VIDEO=1 运行本机受限媒体测试")
class RealVideoTests(SceneCase):
    @skipUnless(sys.platform == "darwin" and shutil.which("clang"), "macOS 本机媒体进程隔离检查")
    def test_macos_media_process_denies_workspace_read_write_and_loopback(self):
        # 只针对本测试私有的两个临时文件与临时监听器。先运行对照组，确认测试操作本身有效。
        helper = self.root / "checker"
        c = self.root / "checker.c"
        c.write_text(r"""
#include <arpa/inet.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>
int main(int argc, char **argv) {
    if (argc != 4) return 1;
    int r = open(argv[1], O_RDONLY);
    int w = open(argv[2], O_WRONLY | O_CREAT | O_EXCL, 0600);
    int s = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(atoi(argv[3]));
    int ok = s >= 0 && connect(s, (struct sockaddr *)&addr, sizeof(addr)) == 0;
    printf("%d%d%d", r >= 0, w >= 0, ok);
    return 0;
}
""", encoding="ascii")
        subprocess.run(["clang", str(c), "-o", str(helper)], check=True, timeout=25)
        other = self.root / "output"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            args = [str(c), str(other), str(listener.getsockname()[1])]
            self.assertEqual(subprocess.check_output([str(helper), *args], timeout=3), b"111")
            other.unlink()
            self.assertEqual(media_tools._pipe(helper, args, [], 8, lambda: True, 5), b"000")
            self.assertFalse(other.exists())

    def test_real_revise_verify_reject_and_targeted_accept(self):
        first = self.run_one(self.call({"action": "video.render", "shot": "subject"}))
        old = first["runs"][0]
        cid, rid = first["id"], old["run_id"]
        plans.revise(self.root, cid, rid, old["plan"]["plan_id"], {"action": "video.render", "shot": "camera"})
        second = self.run_one(self.saved(first), force=True, expected_run_id=rid)
        new = second["runs"][1]
        self.assertEqual(old["snapshot_id"], new["snapshot_id"])
        self.assertNotEqual(old["delivery"]["delivery_id"], new["delivery"]["delivery_id"])
        def movie(run):
            return plans.read_delivery(self.root, second, run)["preview.mp4"]
        self.assertNotEqual(movie(new), movie(old))
        self.ack(second)
        with self.assertRaisesRegex(ValueError, "独立复验"):
            self.review(second, played=True)
        wrong = self.run_one(self.call({"action": "video.verify", "source": plans.reference(old["delivery"])}))
        with self.assertRaisesRegex(ValueError, "独立复验"):
            self.review(second, played=True)
        ref = plans.reference(new["delivery"])
        match = self.run_one(self.call({"action": "video.verify", "source": ref}))
        detail = scene_api.detail(self.root, ref, scene_api.Approvals())
        self.assertTrue(detail["verified"])
        pairs = detail["pictures"]
        self.assertEqual([p["frame"] for p in pairs], list(media.SAMPLES))
        self.assertNotEqual(pairs[0]["original"], pairs[-1]["original"])
        media._check_images(pairs)
        pairs[1]["rebuilt"] = pairs[1]["rebuilt"][:-4]
        with self.assertRaisesRegex(ValueError, "第 11 帧"):
            media._check_images(pairs)
        with self.assertRaisesRegex(ValueError, "完整播放"):
            self.review(second)
        self.review(match, verdict="reject")
        with self.assertRaisesRegex(ValueError, "退回"):
            self.review(second, played=True)
        bad = self.run_one(match, force=True, expected_run_id=match["runs"][-1]["run_id"])
        bad_rid = bad["runs"][-1]["run_id"]
        file = self.path(bad) / "runs" / bad_rid / "delivery" / "verification.json"
        file.write_bytes(b"altered")
        self.assertIn("校验失败", scene_api.detail(self.root, ref, scene_api.Approvals())["blocked"])
        with self.assertRaises(ValueError):
            self.review(second, played=True)
        good = self.run_one(bad, force=True, expected_run_id=bad_rid)
        evidence = self.review(second, played=True)
        self.assertEqual(evidence["accepted_run_ids"], [new["run_id"]])
        self.assertEqual(evidence["review"]["evidence"]["verification"],
                         plans.reference(good["runs"][-1]["delivery"]))
        after = self.saved(second)
        self.assertEqual(after["runs"][0], old)
        self.assertNotIn((cid, rid), decisions.by_run(schema.list_messages(self.root)))
        self.assertNotEqual(match["id"], wrong["id"])

    def test_isolated_rebuild_locked_materials_and_independent_decoding(self):
        source = self.run_one(self.call({"action": "video.render"}))
        run = source["runs"][0]
        ref = plans.reference(run["delivery"])
        directory = self.path(source) / "runs" / run["run_id"] / "delivery"
        bundle = scene_cli.import_bundle(directory)
        expected = plans.read_delivery(self.root, source, run)
        report = json.loads(expected["evidence.json"])
        self.assertEqual([f["frame"] for f in report["samples"]], list(media.SAMPLES))
        probe = self.run_one(self.call({"action":"media.probe","source":ref}))
        self.assertEqual([x["name"] for x in probe["runs"][0]["delivery"]["files"]], ["probe.json"])
        with tempfile.TemporaryDirectory(dir=self.root.parent) as tmp, patch.dict(os.environ,COLLAB_ROOT=tmp):
            isolated = Path(tmp)
            registry.read(isolated)
            projects.create_project(isolated, "studio", scene={"preset":"blank","enabled_groups":["verify"],"config_rev":0})
            raw = dict(self.raw, call={"intent":{"action":"video.verify"}})
            bad = dict(bundle, **{"preview.mp4":b"partial"})
            with self.assertRaisesRegex(ValueError, "清单"):
                schema.post_message(isolated, raw, imported=bad)
            request = schema.post_message(isolated, raw, imported=bundle)
            plan = request["call"]["plan"]
            self.assertNotIn(str(self.root), str(plan))
            # 让 A 的路径在复建期间失效。
            offline = self.root.with_name(self.root.name + "-offline")
            self.root.rename(offline)
            try:
                result = runners.run_saved(isolated, request["id"], approve_plan=plan["plan_id"])
                files = plans.read_delivery(isolated, result, result["runs"][0])
                self.assertEqual(set(files), {"verification.json"})
                self.assertEqual(json.loads(files["verification.json"])["max_delta_px"], 0)
            finally:
                offline.rename(self.root)
            altered = dict(expected)
            report["frames"][59]["subject_x"] += 1
            altered["evidence.json"] = plans.encode(report)
            with self.assertRaisesRegex(ValueError,"逐帧记录"):
                media.execute(plan, altered, lambda: True)
        self.assertEqual(plans.read_delivery(self.root, source, run), expected)
