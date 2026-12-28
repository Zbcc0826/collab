"""The HUD pages cards across both sources, keeping the existing full mailbox API intact."""
from __future__ import annotations

import contextlib
import http.client
import json
import time
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import urlencode

from collab import pulse, schema, test_peers
from collab._test_http import socketpair_http
from collab.overlay import data, history, server


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def write(root, key, when, **fields):
    message = dict(v=1, id=key, project="default", kind="call", subject=key, status="done",
                   created_at=iso(when), body="body-for-" + key, call={"cli": "codex"},
                   **{"from": "gemini", "to": "codex"})
    message.update(fields)
    path = schema.message_path(root, message)
    schema.write_message(path, message)
    return path


class Timeline(test_peers.Nodes):
    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.cutoff = self.now - history.WEEK
        self.handler = server.make_handler_class(self.a.root, quiet=True)

    def fetch(self, route="messages", expected=200, tag=None, **kwargs):
        port = 18892
        with socketpair_http(self.handler, port), contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as client:
            headers = {"If-None-Match": tag} if tag else {}
            client.request("GET", "/api/" + route + "?" + urlencode(kwargs), headers=headers)
            result = client.getresponse()
            raw = result.read()
            self.assertEqual(result.status, expected, raw[:180])
            self.tag = result.getheader("ETag")
            return json.loads(raw) if raw else None

    def test_rolling_week_equal_timestamps_new_arrival_and_last_short_page(self):
        root = self.a.root
        for n in range(23):
            write(root, "arch-%02d" % n, self.cutoff - 1)
        write(root, "now", self.now)
        write(root, "boundary", self.cutoff)
        with patch("collab.overlay.history.time.time", return_value=self.now):
            first = self.fetch(history="week")
            self.assertEqual(first["history"]["order"], ["l:boundary", "l:now"])
            self.assertNotIn("body-for-arch", json.dumps(first))
            self.assertEqual(first["filtered_counts"]["done"], 25)
            self.assertIsNone(self.fetch(history="week", tag=self.tag, expected=304))
            self.assertEqual(len(self.fetch()["messages"]), 25)
            seen = set()
            cursor = first["history"]["next"]
            for n in (10, 10, 3):
                part = self.fetch(history="older", cursor=cursor)
                self.assertEqual(len(part["messages"]), n)
                ids = [m["id"] for m in part["messages"]]
                self.assertTrue(seen.isdisjoint(ids))
                seen.update(ids)
                write(root, "arrived", self.now + 5)
                full = self.fetch(history="week", cursor=part["history"]["through"])
                self.assertEqual({m["id"] for m in full["messages"]}, seen | {"now", "boundary", "arrived"})
                cursor = part["history"]["next"]
                self.assertEqual(cursor, full["history"]["next"])
            self.assertIsNone(cursor)
            self.assertEqual(len(seen), 23)
            self.assertEqual(len(self.fetch(history="week")["messages"]), 3)

    def test_complete_threads_and_retries_match_before_pagination(self):
        root = self.a.root
        at = self.cutoff - 500
        write(root, "old", at)
        write(root, "run", at + 1, relates_to="old", status="error")
        write(root, "rv", at + 2, kind="review", review=dict(target_id="old", verdict="revise"))
        write(root, "reply", at + 3, kind="reply", reply=dict(target_id="rv"))
        write(root, "note", at + 4, kind="report", report=dict(target_id="run"))
        write(root, "recent", at + 5, runs=[dict(run_id="a", started_at=iso(at)),
                                            dict(run_id="b", started_at=iso(self.now))], started_at=iso(self.now))
        write(root, "new-report", self.now, kind="report", report=dict(target_id="old"))
        recent = self.fetch(history="week", mixed="default")
        self.assertEqual(recent["history"]["order"], ["l:recent"])
        part = self.fetch(history="older", mixed="default", cursor=recent["history"]["next"])
        self.assertEqual(part["history"]["order"], ["l:old"])
        self.assertEqual(len(part["messages"]), 6)
        local = self.fetch(history="week", status="error")
        self.assertEqual(local["history"]["order"], ["l:old"])
        self.assertEqual(len(local["messages"]), 6)
        reports = self.fetch(history="week", kind="report")
        self.assertEqual([m["id"] for m in reports["messages"]], ["new-report"])
        self.assertTrue(reports["messages"][0]["target_available"])

    def test_empty_week_compact_counts_filtered_pickups_and_direct_detail(self):
        root, old = self.a.root, self.cutoff - 2
        write(root, "earlier", old, runs=[dict(managed=True, status="done", run_id="run_12345678",
                                               finished_at=iso(old), summary="hidden summary")])
        write(root, "other", old, status="error", started_at=iso(old - 67), finished_at=iso(old), exit_code=124)
        compact = self.fetch(history="compact")
        self.assertFalse(compact["messages"] or compact["recent_deliveries"])
        self.assertNotIn("hidden summary", json.dumps(compact))
        self.assertEqual(compact["latest_call"]["state_label"], "执行超时 (67s)")
        self.assertEqual(compact["latest_call"]["state_label"], self.fetch()["messages"][-1]["state_label"])
        self.assertEqual(compact["pickup_counts_by_from"], {"gemini": 1})
        self.assertEqual(compact["filtered_counts"], {"done": 1, "error": 1})
        week = self.fetch(history="week", pickup="gemini")
        self.assertEqual(week["messages"], [])
        self.assertEqual(week["history"]["count"], 1)
        self.assertNotIn("hidden summary", json.dumps(week))
        more = self.fetch(history="older", cursor=week["history"]["next"], pickup="gemini", viewer="codex")
        self.assertEqual([m["id"] for m in more["messages"]], ["earlier"])
        self.assertEqual(more["messages"][0]["lane"], "received")
        one = self.fetch(history="item", item="earlier", project="default")
        self.assertEqual(one["messages"][0]["summary"], "hidden summary")

    def test_dashboard_and_mixed_card_budget_filter_and_no_50_card_ceiling(self):
        root = self.a.root
        for n in range(13):
            when = self.cutoff - 120 + n * 2
            write(root, "history-%02d" % n, when)
            with patch("collab.peer_model.time.time_ns", return_value=(when + 1)*10**9):
                self.send(subject=f"历史 {n}")
        for n in range(51):
            self.send(subject=f"本周 {n}")
        active = self.fetch("peer", history="week", project="default", grouped=1)
        self.assertEqual(len(active["jobs"]), 51)
        self.assertEqual(len(self.fetch("peer", project="default", grouped=1)["jobs"]), 50)
        page = self.fetch("peer",history="older",project="default",grouped=1,cursor=active["history"]["next"])
        self.assertEqual(len(page["jobs"]), 10)
        self.assertEqual(page["history"]["count"], 3)
        empty = self.fetch("peer",history="week",project="default",grouped=1,query="历史")
        self.assertFalse(empty["jobs"])
        self.assertTrue(empty["history"]["next"])
        head = self.fetch(history="week", mixed="default")
        self.assertEqual(len(head["peer"]["jobs"]), 51)
        cursor = head["history"]["next"]
        seen = set()
        for n in (10,10,6):
            part = self.fetch(history="older", mixed="default", cursor=cursor)
            self.assertEqual(len(part["messages"]), n//2)
            self.assertEqual(len(part["peer"]["jobs"]), n//2)
            self.assertEqual([k[:1] for k in part["history"]["order"]], ["l","p"]*(n//2))
            seen.update(part["history"]["order"])
            cursor = part["history"]["next"]
        self.assertIsNone(cursor)
        self.assertEqual(len(seen), 26)
        local = self.fetch(history="week", mixed="default", to="codex")
        self.assertEqual(local["history"]["count"], 10)
        self.assertFalse(local["peer"]["jobs"])

    def test_cache_is_header_only_and_honours_freshness_and_links(self):
        root = self.a.root
        path = write(root, "archived", self.cutoff - 55, stderr_tail="tokens used: 34")
        index = history.InboxIndex()
        def week():
            return data.build_messages_payload(root, window=history.Window("week", index=index))
        self.assertFalse(week()["messages"])
        self.assertNotIn("body-for-archived", str(index.cache))
        self.assertNotIn("tokens used:", str(index.cache))
        with patch.object(schema, "load_message", side_effect=AssertionError("old body read twice")), \
                patch.object(history, "_header", side_effect=AssertionError("old header parsed twice")):
            self.assertEqual(week()["history"]["count"], 1)
        self.assertEqual(index.cache[path][1]["_tokens"], 34)
        write(root, "archived", self.now, body="updated")
        self.assertEqual(week()["messages"][0]["body"], "updated")
        path.rename(path.parent/"saved")
        path.symlink_to("saved")
        self.assertEqual(week()["counts"]["total"], 0)

    def test_read_only_pulse_cache_matches_original_and_never_writes(self):
        root = self.a.root
        write(root, "old", self.cutoff - 10, runs=[dict(run_id="run_12345678", managed=True, status="done")])
        write(root, "running", self.now, status="running")
        index = history.InboxIndex()
        data.build_messages_payload(root, window=history.Window("compact", index=index))
        reference = pulse._scan_inbox(root, None)
        with patch.object(pulse, "_semantic_sha16", side_effect=AssertionError("unmodified body loaded")):
            self.assertEqual(reference, pulse._scan_inbox(root, None, cached_header=index.pulse_header))
        write(root, "old", self.cutoff - 10, status="error", body="changed")
        self.assertEqual(pulse._scan_inbox(root, None), pulse._scan_inbox(root, None, cached_header=index.pulse_header))
        baseline = root / pulse.STATE_FILENAME
        self.assertFalse(baseline.exists())
        self.fetch(history="compact")
        status = self.fetch("inbox-pulse", compact=1)
        self.assertEqual(set(status), {"ok", "message", "next_interval_human"})
        self.assertFalse(baseline.exists())
        def reject(*args):
            raise AssertionError("a committing pulse used the HUD cache")
        self.assertTrue(pulse.check_pulse(root, commit=True, cached_header=reject)["committed"])

    def test_filtered_thread_can_cross_week_but_never_projects(self):
        root = self.a.root
        old = self.cutoff - 500
        write(root, "a", old)
        write(root, "b", self.now, project="other", kind="report", report={"target_id": "a"})
        write(root, "c", self.now, relates_to="d")
        write(root, "d", self.now, relates_to="c")
        head = self.fetch(history="week")
        self.assertEqual({m["id"] for m in head["messages"]}, {"b","c","d"})
        self.assertEqual(len(head["history"]["order"]), 3)
        current = self.fetch(history="week", project="default")
        self.assertEqual(len(current["messages"]), 2)
        self.assertFalse(self.fetch(history="item", item="b", project="default")["messages"])

    def test_bad_cursor_conflicting_scopes_and_protected_workspaces(self):
        for s in ("x", "null", "{}", '[1,"x"]', '[NaN,"l:x"]', '[1e999,"l:x"]', "1"*600):
            self.assertNotIn("messages", self.fetch(history="older", cursor=s, expected=400))
        for q in (dict(history="older"),dict(history="item",item="../escape"),
                  dict(history="week",project="default",mixed="default"),dict(history="week",mixed="other"),
                  dict(history="week",mixed="default",viewer="codex"),dict(history="bad")):
            self.assertNotIn("messages",self.fetch(**q,expected=400))
        self.fetch("peer",history="week",project="default",grouped=1,before=1,expected=400)
