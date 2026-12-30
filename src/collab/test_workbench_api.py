"""Regression guards for the lazy, loopback-only read projection."""
from __future__ import annotations

import contextlib
import http.client
import json
import time
from unittest.mock import patch
from urllib.parse import urlencode

from collab import workbench_tasks, workbench_trees
from collab._test_http import socketpair_http
from collab.overlay import server, workbench_api
from collab.test_workbench_tasks import Workspace


class ReadAPI(Workspace):
    def setUp(self):
        super().setUp()
        self.handler = server.make_handler_class(self.root, quiet=True)
        self.port = 18275

    def get(self, endpoint="snapshot", *, status=200, headers=None, **query):
        uri = endpoint if endpoint.startswith("/") else "/api/workbench/" + endpoint
        if query:
            uri += "?" + urlencode(query)
        if headers is None:
            headers = {"X-Collab-View": "workbench"}
        with socketpair_http(self.handler, self.port), contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)) as client:
            client.request("GET", uri, headers=headers)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, (endpoint, body[:150]))
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            if uri == "/workbench":
                self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
            if response.getheader("Content-Type").startswith("application/json"):
                return json.loads(body)
            return body

    def test_snapshot_without_query_on_python39_and_exact_round(self):
        msg = self.post()
        self.fake(msg, "round-1")
        self.fake(msg, "round-2")
        first = self.get()
        self.assertEqual(first["total"], 1)
        self.assertNotIn(str(self.root), json.dumps(first))
        self.assertNotIn("round-1", json.dumps(first))
        task = first["tasks"][0]
        self.assertEqual(task["run_count"], 2)
        old = dict(project="default", origin="local", call_id=msg["id"], run_id=task["runs"][0]["run_id"])
        self.assertIn("round-1", self.get("task", **old)["task"]["output"])
        self.get("task", status=404, **dict(old, project="studio"))
        self.get("task", status=404, **dict(old, run_id="run_11112222"))
        self.get("task", status=400, **old, path="..")
        self.get("tree", status=400, project="default", tree_id="wt_"+"0"*32, ref="main")
        self.get("snapshot?refresh=1&refresh=0", status=400)

    def test_static_allowlist_and_legacy_startup(self):
        with patch.object(workbench_tasks, "snapshot", side_effect=AssertionError), \
                patch.object(workbench_trees, "snapshot", side_effect=AssertionError):
            self.assertIn(b"data-workbench", self.get("/"))
            for path in workbench_api.ASSETS:
                self.assertGreater(len(self.get(path)), 150)
            self.get("/workbench/../projects.json", status=404)
            self.get("/workbench_api.py", status=404)

    def test_reject_missing_header_and_cross_origin(self):
        self.get(headers={}, status=403)
        for override in ({"Host":"elsewhere.invalid"}, {"Origin":"https://elsewhere.invalid"},
                         {"Sec-Fetch-Site":"cross-site"}):
            self.get(headers={"X-Collab-View":"workbench", **override}, status=403)
        self.get("unknown", status=404)
        self.get(offset="1", status=400)
        self.get(offset="-1", status=400)

    def test_pages_cannot_splice_different_generations(self):
        for _ in range(5):
            self.post()
        with patch.object(workbench_api, "_PAGE", 3):
            one = self.get()
            self.assertEqual(one["next"], 3)
            two = self.get(offset=3, revision=one["revision"])
            self.assertEqual(len({t["call_id"] for t in one["tasks"]+two["tasks"]}), 5)
            self.assertIsNone(two["next"])
            self.assertTrue(self.get(offset=3, revision="stale")["restart"])
            self.post()
            time.sleep(.45)
            new = self.get(refresh=1)
            self.assertNotEqual(one["revision"], new["revision"])
            self.assertTrue(self.get(offset=3, revision=one["revision"])["restart"])

    def tearDown(self):
        deadline = time.monotonic()+3
        while time.monotonic()<deadline and (self.root, None) in workbench_trees._pending:
            time.sleep(.01)


class ConcurrentRead(Workspace):
    def test_projection_and_peer_writer_do_not_race(self):
        from collab import peer_store
        from concurrent.futures import ThreadPoolExecutor
        store=peer_store.Store.init(self.root,"preview","default")
        def mix(i):
            if i%4==0:
                with store.tx() as db:
                    db.execute("UPDATE node SET label=?",("preview-"+str(i),))
                return "write"
            if i%4==1:
                with store.tx(False) as db:
                    self.assertEqual(db.execute("SELECT id FROM node").fetchone()[0],store.id)
                return "read"
            issues=[]
            self.assertEqual(len(workbench_api._nodes(self.root,issues)),1)
            self.assertFalse(issues)
            return "snapshot"
        with ThreadPoolExecutor(max_workers=6) as pool:
            done=list(pool.map(mix,range(256)))
        self.assertEqual([done.count(k) for k in ("write","read","snapshot")],[64,64,128])
