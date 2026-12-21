"""浮窗同源写入、按轮次取件和流式播放协议。"""

from __future__ import annotations

import base64
import http.client
import io
import json
from contextlib import ExitStack
from urllib.parse import urlencode
from unittest.mock import patch
from zipfile import ZipFile

from collab import media, plans, schema
from collab._test_http import loopback_http
from collab.overlay import server
from collab.test_scenes import SceneCase


class SceneHttpTests(SceneCase):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.port = stack.enter_context(loopback_http(server.make_handler_class(self.root, quiet=True)))
        self.origin = f"http://127.0.0.1:{self.port}"
        self.calls = stack.enter_context(patch.object(media, "invoke", return_value=plans.encode(
            {"streams":[{"codec_type":"video","codec_name":"h264","width":1280,"height":720}]})))
        stack.enter_context(patch.object(media, "tool_lock", return_value={"ffprobe":"a"*64}))
        stack.enter_context(patch.object(media, "check_available", return_value={"ffprobe":"9"}))

    def request(self, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            if body is not None:
                headers.setdefault("Content-Type","application/json")
                headers.setdefault("Origin",self.origin)
                conn.request("POST", path, json.dumps(body).encode(), headers)
            else:
                conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            data = r.read()
            if r.getheader("Content-Type","").startswith("application/json"):
                data = json.loads(data)
            return r.status, dict(r.getheaders()), data
        finally:
            conn.close()

    def test_project_changes_and_controlled_files(self):
        self.assertEqual(self.request("/api/scenes")[0], 200)
        config = dict(preset="blank",enabled_groups=[],config_rev=0)
        code, _, data = self.request("/api/projects", dict(name="blank",scene=config))
        self.assertEqual(code, 200)
        self.assertEqual(data["project"]["scene"]["config_rev"], 1)
        self.assertEqual(self.request("/api/projects/update", dict(id="blank",scene=config))[0], 400)
        self.assertEqual(self.request("/api/projects/update", dict(id="blank",scene=None))[0], 400)
        raw = {k:self.raw[k] for k in ("from","to","project","body","subject")}
        raw.update(config_rev=1, intent={"action":"media.probe"}, media_base64=base64.b64encode(b"test").decode())
        self.assertEqual(self.request("/api/scene-call", raw, Origin="https://invalid.example")[0],403)
        self.assertEqual(self.request("/api/scene-call", dict(raw, config_rev=0))[0],400)
        self.assertEqual(self.request("/api/scene-call", dict(raw, path="/not-allowed"))[0],400)
        self.assertEqual(self.request("/api/scene-call", dict(raw, intent={"action":"video.render"}))[0],400)
        code, _, result = self.request("/api/scene-call", raw)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["plan"]["steps"], ["probe"])
        self.assertEqual(self.request("/api/run", dict(id=result["id"]))[0], 400)
        self.calls.assert_not_called()
        msg = self.run_one(self.saved(result))
        r = msg["runs"][0]
        ref = plans.reference(r["delivery"])
        base = "/api/scene-file?" + urlencode(ref)
        self.assertEqual(self.request(base+"&slot=movie")[0],400)
        self.assertEqual(self.request(base+"&slot=../probe.json")[0],400)
        self.assertEqual(self.request(base+"&slot=bundle", **{"Sec-Fetch-Site":"cross-site"})[0],403)
        code, headers, content = self.request(base+"&slot=bundle")
        self.assertEqual(code,200)
        self.assertEqual(headers["Cache-Control"],"no-store")
        with ZipFile(io.BytesIO(content)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["manifest.json","probe.json"])
            self.assertEqual(json.loads(archive.read("manifest.json")),r["delivery"])
        detail = self.request("/api/scene-detail?" + urlencode(ref))[2]
        self.assertTrue(detail["integrity"])
        self.assertFalse(detail["acked"])
        self.assertEqual(self.request("/api/scene-detail?" + urlencode(dict(ref,manifest_digest="b"*64)))[0],400)
        review = dict(reference=ref, approval=detail["approval"], confirm=True, verdict="accept", comment="符合")
        self.assertEqual(self.request("/api/scene-review", review, Origin="http://localhost")[0],403)
        self.ack(msg)
        self.assertEqual(self.request("/api/scene-review", review)[0],200)
        self.assertEqual(self.request("/api/scene-review", review)[0],400)
        self.assertEqual(self.request("/api/scene-detail?" + urlencode(ref))[2]["decision"]["verdict"],"accept")

    def test_ranges_are_limited_to_verified_movie(self):
        with patch("collab.overlay.scene_api.lookup",return_value=({},{})), patch.object(
                plans,"read_delivery",return_value={"preview.mp4":b"sample"}):
            url = "/api/scene-file?slot=movie"
            for spec, expected in [("bytes=0-1",b"sa"),("bytes=3-",b"ple"),("bytes=-2",b"le"),("bytes=2-99",b"mple")]:
                code, headers, data = self.request(url,Range=spec)
                self.assertEqual(code,206)
                self.assertEqual(data,expected)
                self.assertEqual(headers["Content-Type"],"video/mp4")
                self.assertEqual(headers["Accept-Ranges"],"bytes")
            for invalid in ("bytes=-","bytes=5-4","bytes=9-","bytes=0-2,3-4","bytes=-0","words=0-2"):
                self.assertEqual(self.request(url,Range=invalid)[0],416)
