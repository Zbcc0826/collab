"""Usability checks across real local HTTP handlers and disposable peer stores."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import urllib.parse
import zipfile

from collab import peer_worker, test_peers
from collab._test_http import socketpair_http
from collab.overlay import server
from collab.peer_model import FILE, encode, pack


class Inbox(test_peers.Nodes):
    def fetch(self, params, *, status=200, route="/api/peer", source="same-origin", extra=""):
        port = 18892
        handler = server.make_handler_class(self.a.root, quiet=True)
        url = route + "?" + urllib.parse.urlencode({"project": "default", **params}) + extra
        with socketpair_http(handler, port), contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as client:
            client.request("GET", url, headers={"Sec-Fetch-Site":source})
            response = client.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, data[:160])
            if response.getheader("Content-Type") == "application/zip":
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertEqual(response.getheader("Content-Disposition"),
                                 'attachment; filename="' + params["delivery_id"] + '.zip"')
                return data
        return json.loads(data)

    def test_matching_unicode_titles_and_same_label_devices_no_content_search(self):
        c = self.node("c", self.b.node["label"], self.a.node["uid"])
        test_peers.connect(self.a, c)
        a = self.send(subject="AAA 土地报告", data=b"private text")
        b = self.a.post(c.id, "aaa 土地报告", FILE, b"other")
        self.b.post(self.a.id, "AAA 土地报告", FILE, b"reverse")
        self.sync()
        self.assertEqual(len(self.fetch(dict(query="AaA 土地", grouped=1))["jobs"]),3)
        only = self.fetch(dict(query="土地报告", device=self.b.id, direction="out", grouped=1))
        self.assertEqual([j["ref"] for j in only["jobs"]], [a])
        self.assertEqual(self.fetch(dict(direction="in"))["jobs"][0]["direction"], "in")
        self.assertEqual(self.fetch(dict(query=b["run_id"][-8:]))["jobs"][0]["ref"], b)
        for query in ("private", "%%", "a' OR 1=1 --", "aaa%"):
            self.assertFalse(self.fetch(dict(query=query))["jobs"])
        self.assertNotIn(encode(b"private text"),pack(only))
        for invalid in (dict(direction="else"),dict(device="../b"),dict(query="x"*81),dict(query="a\nb")):
            self.assertFalse(self.fetch(invalid,status=400)["ok"])

    def test_sort_by_dispatch_not_arrival_or_review(self):
        from unittest.mock import patch
        with patch("collab.peer_model.time.time_ns", return_value=1750000100*10**9):
            earlier=self.b.post(self.a.id, "先发后到", FILE, b"sample")
        with patch("collab.peer_model.time.time_ns", return_value=1750000200*10**9):
            later=self.send(subject="本机后发")
        self.sync()
        for node in (self.a,self.b):
            self.assertEqual([j["ref"] for j in node.dashboard(grouped=True)["jobs"]],[later,earlier])
            self.assertEqual(node.detail(earlier)["created"],1750000100)
        self.assertTrue(peer_worker.work_one(self.a))
        self.sync()
        delivery=self.b.detail(earlier)["delivery"]
        self.b.pickup(earlier,delivery)
        self.b.pickup(earlier,delivery,test_peers.ACCEPT)
        self.sync()
        self.assertEqual([j["ref"] for j in self.a.dashboard(grouped=True)["jobs"]],[later,earlier])
        new_round=self.b.retry(earlier)
        self.sync()
        for node in (self.a,self.b):
            self.assertEqual([j["ref"] for j in node.dashboard(grouped=True)["jobs"]],[new_round,later])
            self.assertEqual(node.detail(earlier)["review"],test_peers.ACCEPT)

    def test_cursor_sorts_stable_ties_and_offline_batches(self):
        from unittest.mock import patch
        refs=[]
        for i in range(54):
            with patch("collab.peer_model.time.time_ns",return_value=(1750000100+i%3)*10**9):
                refs.append(self.send(subject=f"单 {i}"))
        top=self.fetch({"grouped":1})
        bottom=self.fetch({"grouped":1,"before":top["more"]})
        all_rows=top["jobs"]+bottom["jobs"]
        self.assertEqual([row["ref"] for row in all_rows], [refs[i] for i in
                         sorted(range(54),key=lambda n:(n%3,n),reverse=True)])
        self.assertEqual(len({j["ref"]["call_id"] for j in all_rows}),54)

    def test_page_cursor_cannot_split_a_call_or_lose_its_first_round(self):
        earliest = self.send(subject="较早工单")
        first = self.send(subject="多轮工单")
        self.a.cancel(first)
        for i in range(49):
            self.send(subject="普通工单"+str(i))
        last = self.a.retry(first)
        page = self.fetch(dict(grouped=1))
        self.assertEqual(len(page["jobs"]),50)
        self.assertEqual(page["jobs"][0]["ref"], last)
        self.assertEqual(page["jobs"][0]["round_count"], 2)
        end = self.fetch(dict(grouped=1,before=page["more"]))
        self.assertEqual([j["ref"] for j in end["jobs"]],[earliest])
        self.assertIsNone(end["more"])
        exact = self.fetch(dict(grouped=1,query=first["run_id"]))
        self.assertEqual(exact["jobs"][0]["ref"], first)
        self.assertEqual(exact["jobs"][0]["round_count"], 2)
        self.assertEqual(self.a.detail(first)["rounds"][-1]["ref"],first)

    def test_bundle_uses_exact_round_and_does_not_ack(self):
        first, delivery = self.delivered()
        def get(ref, receipt, **kw):
            return self.fetch(dict(**ref, **receipt,slot="bundle"), route="/api/peer-file", **kw)
        def unpack(ref, receipt):
            with zipfile.ZipFile(io.BytesIO(get(ref,receipt))) as z:
                self.assertEqual(set(z.namelist()),{"manifest.json","report.txt","report.json"})
                self.assertEqual(json.loads(z.read("manifest.json")), self.a.detail(ref)["manifest"])
                self.assertEqual(z.read("report.txt").decode(), self.a.detail(ref)["files"]["report.txt"])
        unpack(first,delivery)
        self.assertFalse(self.a.detail(first)["acked"])
        get(first,delivery,source="cross-site",status=403)
        get(first,delivery,extra="&slot=bundle",status=400)
        get(first,delivery,extra="&path=unrelated",status=400)
        get(first,dict(delivery,manifest_digest="0"*64),status=400)
        self.a.pickup(first,delivery)
        self.a.pickup(first,delivery,test_peers.ACCEPT)
        second=self.a.retry(first)
        self.sync()
        self.assertTrue(peer_worker.work_one(self.b))
        self.sync()
        other=self.a.detail(second)["delivery"]
        get(second,delivery,status=400)
        get(first,other,status=400)
        unpack(second,other)
        unpack(first,delivery)
        self.assertFalse(self.a.detail(second)["acked"])
        with self.a.tx() as db:
            db.execute("UPDATE jobs SET content=? WHERE run_id=?", (b"changed", second["run_id"]))
        get(second,other,status=400)
