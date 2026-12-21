"""Regression coverage for pickup filters, reruns and review acknowledgements."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import adapters, mail, mcp_server, projects, pulse, registry, schema
from collab.overlay import data as overlay_data


FINISHED_AT = "2026-12-01T10:00:00+08:00"
ACCEPTED_AT = "2026-12-01T02:00:00Z"


class PickupTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mcp = mcp_server.CollabMCPServer(self.root, default_agent="agy")

    def make_call(self, subject: str, *statuses: str) -> dict:
        call = schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "agy", "to": "codex",
            "subject": subject, "call": {"cli": "codex", "prompt": "task"},
        })
        runs = [self.make_run(i, status) for i, status in enumerate(statuses, 1)]
        call.update(runs=runs, status=statuses[-1], active_run_id=runs[-1]["run_id"])
        self.save(call)
        return call

    @staticmethod
    def make_run(number: int, status: str) -> dict:
        return {
            "run_id": f"run_round{number:03d}", "snapshot_id": f"snap_{number:08x}",
            "managed": True, "status": status, "started_at": "2026-12-01T01:59:00Z",
            "finished_at": FINISHED_AT if status in schema.TERMINAL_STATUSES else None,
        }

    def save(self, message: dict) -> None:
        schema.write_message(schema.message_path(self.root, message), message)

    def review(self, call: dict, verdict: str = "accept", *, author: str = "agy", historical: bool = False) -> dict:
        raw = {
            "v": 1, "kind": "review", "from": author, "to": "codex", "subject": "Review",
            "review": {"target_id": call["id"], "verdict": verdict, "comment": "Reviewed the output"},
        }
        with patch.object(schema, "now_iso", return_value=ACCEPTED_AT):
            if historical:
                message = schema.assemble_message(raw, self.root, new=True)
                message.pop("accepted_run_ids", None)
                self.save(message)
                return message
            return schema.post_message(self.root, raw)

    def mcp_pickup(self, **args) -> dict:
        reply = self.mcp.call_tool("collab_pickup", args)
        self.assertFalse(reply["isError"], reply)
        return reply["structuredContent"]

    def assert_pickup_cards(self, *calls: dict, payload: dict | None = None) -> None:
        if payload is None:
            payload = overlay_data.build_messages_payload(self.root)
        expected = {call["id"] for call in calls}
        cards = [row for row in payload["messages"] if row["kind"] == "call"
                 and row["from"] == "agy" and row["delivery_state"] == "awaiting_pickup"]
        self.assertCountEqual([row["id"] for row in cards], expected)
        self.assertCountEqual([row["id"] for row in payload["pending_pickups"]], expected)
        self.assertEqual(payload["delivery_counts"]["awaiting_pickup"], len(expected))
        self.assertEqual(payload["pickup_counts_by_from"], {"agy": len(expected)} if expected else {})

    def test_reruns_count_only_latest_managed_round(self) -> None:
        first = self.make_call("First", "error", "done")
        second = self.make_call("Second", "error", "done")
        self.assert_pickup_cards(first, second)
        self.assert_pickup_cards(payload=overlay_data.build_messages_payload(self.root, status="error"))
        pending = self.mcp_pickup()["pending_pickups"]
        self.assertCountEqual([(r["id"], r["run_id"]) for r in pending], [
            (first["id"], first["active_run_id"]), (second["id"], second["active_run_id"]),
        ])

        for status in ("starting", "running", "cancelling", "done"):
            with self.subTest(status=status):
                latest = self.make_run(2, status)
                if status == "done":
                    latest.update(acked_at=ACCEPTED_AT, acked_by="agy")
                second["runs"][-1] = latest
                second["status"] = status
                self.save(second)
                payload = overlay_data.build_messages_payload(self.root)
                self.assert_pickup_cards(first, payload=payload)
                row = next(row for row in payload["messages"] if row["id"] == second["id"])
                self.assertEqual([run["status"] for run in row["runs"]], ["error", status])
                self.assertEqual([item["id"] for item in self.mcp_pickup()["pending_pickups"]], [first["id"]])
                summary = projects.read_project_summary(self.root, "default", refresh=True)["text"]
                actions, recent = summary.split("## Recent Deliveries", 1)
                self.assertEqual(actions.count("待 agy 查收"), 1)
                self.assertIn(f"[历史 · error]` `{second['id']}`", recent)

    def test_accept_writes_ack_only_for_unconfirmed_terminal_runs(self) -> None:
        call = self.make_call("Mixed runs", "error", "done", "cancelled", "running")
        call["runs"][1].update(acked_at="2026-12-01T01:59:59Z", acked_by="user")
        call["runs"][2]["managed"] = False
        self.save(call)

        real_dirty = schema.mark_summary_dirty

        def mark_dirty(root, project_id):
            self.assertFalse(registry.holds_lock(root))
            _, stored = schema.find_message(root, call["id"])
            self.assertEqual(stored["runs"][0]["acked_at"], ACCEPTED_AT)
            real_dirty(root, project_id)

        with patch.object(schema, "mark_summary_dirty", side_effect=mark_dirty) as dirty:
            review = self.review(call)
        dirty.assert_called_once_with(self.root, "default")
        _, stored = schema.find_message(self.root, call["id"])
        self.assertEqual(stored["runs"][0]["acked_at"], review["created_at"])
        self.assertEqual(stored["runs"][0]["acked_by"], review["from"])
        self.assertEqual(stored["runs"][1:], call["runs"][1:])

        # The newest round finishes in the same second as the review, after it was posted.
        stored["runs"][-1] = self.make_run(4, "done")
        stored["status"] = "done"
        self.save(stored)
        self.assert_pickup_cards(stored)
        self.assertEqual(self.mcp_pickup(id=stored["id"], include_output=False)["delivery_state"], "awaiting_pickup")
        self.review(stored)
        self.assert_pickup_cards()

    def test_cancelled_calls_excluded_from_pickup(self) -> None:
        single = self.make_call("Cancelled single", "cancelled")
        rerun = self.make_call("Cancelled rerun", "error", "cancelled")
        for call in (single, rerun):
            self.assertEqual(schema.project_delivery_state(call), "none")
        payload = overlay_data.build_messages_payload(self.root)
        self.assert_pickup_cards(payload=payload)
        self.assertEqual(payload["pickup_counts_by_from"], {})
        self.assertEqual(payload["delivery_counts"]["awaiting_pickup"], 0)
        by_id = {row["id"]: row for row in payload["messages"] if row["kind"] == "call"}
        for call in (single, rerun):
            self.assertEqual(by_id[call["id"]]["delivery_state"], "none")
        pickup_all = self.mcp_pickup()
        self.assertEqual(pickup_all["pending_pickups"], [])
        mcp_context = self.mcp.call_tool("collab_context", {"kind": "call"})
        self.assertFalse(mcp_context["isError"], mcp_context)
        self.assertGreaterEqual(len(mcp_context["structuredContent"]["recent_deliveries"]), 3)
        for call in (single, rerun):
            detail = self.mcp_pickup(id=call["id"], include_output=False)
            self.assertEqual(detail["delivery_state"], "none")
            self.assertFalse(detail["can_ack"])
        context = mail.build_context(self.root, "default", "agy", kind="call")
        for row in context["timeline"]:
            self.assertNotIn("待查收", row["status_label"])
            self.assertEqual(row["delivery_state"], "none")
        summary = projects.read_project_summary(self.root, "default", refresh=True)["text"]
        actions, recent = summary.split("## Recent Deliveries", 1)
        self.assertIn("- 当前无待查收、运行中或待处理线程。", actions)
        self.assertNotIn("待 agy 查收", actions)
        self.assertNotIn("待查收", recent)
        self.assertIn(f"[历史 · cancelled]` `{single['id']}`", recent)
        self.assertIn(f"[历史 · cancelled]` `{rerun['id']}`", recent)
        events = pulse.check_pulse(self.root, agent="agy")["changes"]
        self.assertFalse(any(ev.get("event") == "entered_awaiting_pickup" for ev in events))

    def test_docs_and_guide_cover_complete_lifecycle(self) -> None:
        guide = adapters.build_guide(self.root)
        rendered = adapters.format_guide_text(guide)
        for key, marker in (
            ("pickup_ack", "--ack"),
            ("post_review", "--verdict accept"),
        ):
            cmd = guide["onboarding"][key]
            self.assertIn(marker, cmd)
            self.assertNotIn("#", cmd)
            self.assertIn(cmd, rendered)
        self.assertIn("--subject", guide["onboarding"]["post_review"])
        self.assertIn("--comment", guide["onboarding"]["post_review"])

        repo_root = Path(__file__).resolve().parents[2]
        for rel in ("README.md", "README.zh-CN.md", "docs/guide.zh-CN.md", "docs/guide.en.md", "Agent_Description/collab.md"):
            text = (repo_root / rel).read_text(encoding="utf-8")
            with self.subTest(doc=rel):
                self.assertNotIn("（done、error、cancelled）且尚未确认时，交付态为 `awaiting_pickup`", text)
                self.assertIn("--ack", text)
                self.assertIn("--verdict accept", text)
                self.assertIn("--subject", text)
                in_fence = False
                fence_lang = ""
                for lineno, line in enumerate(text.splitlines(), 1):
                    s = line.lstrip()
                    if s.startswith("```"):
                        if not in_fence:
                            in_fence = True
                            fence_lang = s[3:].strip().lower()
                        else:
                            in_fence = False
                            fence_lang = ""
                        continue
                    if in_fence and fence_lang in ("", "zsh", "bash", "sh"):
                        self.assertNotIn("#", line, f"{rel}:{lineno}")

    def test_historical_accept_projects_without_mutating_the_call(self) -> None:
        accepted = self.make_call("Old accepted", "done")
        stale_summary = projects.read_project_summary(self.root, "default")
        self.assertIn("待 agy 查收", stale_summary["text"])
        Path(stale_summary["path"]).write_text(
            stale_summary["text"].replace(projects._SUMMARY_FORMAT_MARKER, "<!-- collab summary format v2 -->"),
            encoding="utf-8",
        )
        self.review(accepted, historical=True)
        refreshed = projects.read_project_summary(self.root, "default")
        self.assertTrue(refreshed["rebuilt"])
        self.assertIn(f"[已查收 · done]` `{accepted['id']}`", refreshed["text"])
        self.assert_pickup_cards()
        for historical in (False, True):
            for verdict, author in (("revise", "agy"), ("reject", "agy"), ("accept", "gemini")):
                with self.subTest(verdict=verdict, author=author, historical=historical):
                    call = self.make_call(f"{verdict} by {author}", "done")
                    self.review(call, verdict, author=author, historical=historical)
                    _, stored = schema.find_message(self.root, call["id"])
                    self.assertNotIn("acked_at", stored["runs"][0])
                    self.assertEqual(self.mcp_pickup(id=call["id"], include_output=False)["delivery_state"], "awaiting_pickup")

        rerun = self.make_call("Old accept before rerun", "error", "done")
        rerun["runs"][0]["finished_at"] = None
        rerun["runs"][-1]["finished_at"] = "2026-12-01T02:01:00Z"
        self.save(rerun)
        self.review(rerun, historical=True)
        payload = overlay_data.build_messages_payload(self.root)
        rendered = {row["id"]: row for row in payload["messages"]}
        self.assertEqual(rendered[accepted["id"]]["delivery_state"], "picked_up")
        self.assertEqual([r["delivery_state"] for r in rendered[rerun["id"]]["runs"]], ["picked_up", "awaiting_pickup"])
        self.assertNotIn(accepted["id"], [row["id"] for row in self.mcp_pickup()["pending_pickups"]])
        detail = self.mcp_pickup(id=accepted["id"], include_output=False)
        self.assertEqual(detail["delivery_state"], "picked_up")
        self.assertTrue(detail["acked"])
        self.assertFalse(detail["can_ack"])

        context = mail.build_context(self.root, "default", "agy", kind="call", search="已查收", load_ids=[accepted["id"]])
        self.assertEqual([row["id"] for row in context["timeline"]], [accepted["id"]])
        self.assertEqual(context["timeline"][0]["delivery_state"], "picked_up")
        self.assertEqual(context["loaded"][0]["delivery_state"], "picked_up")
        summary = projects.read_project_summary(self.root, "default", refresh=True)["text"]
        actions, recent = summary.split("## Recent Deliveries", 1)
        self.assertNotIn(accepted["id"], actions)
        self.assertIn(f"[已查收 · done]` `{accepted['id']}`", recent)
        _, stored = schema.find_message(self.root, accepted["id"])
        self.assertNotIn("acked_at", stored["runs"][0])

    def test_review_write_and_ack_write_fail_independently(self) -> None:
        call = self.make_call("Partial write", "done")
        real_write = schema.write_message

        def fail_review(path, message):
            if message["kind"] == "review":
                raise OSError("review write failed")
            real_write(path, message)

        with patch.object(schema, "write_message", side_effect=fail_review):
            with self.assertRaisesRegex(OSError, "review write failed"):
                self.review(call)
        self.assertEqual(schema.list_messages(self.root, kind="review"), [])
        self.assert_pickup_cards(call)

        def fail_ack(path, message):
            if message["kind"] == "call":
                self.assertFalse(registry.holds_lock(self.root))
                raise OSError("ack write failed")
            real_write(path, message)

        with patch.object(schema, "write_message", side_effect=fail_ack):
            review = self.review(call)
        _, stored_review = schema.find_message(self.root, review["id"])
        self.assertEqual(stored_review, review)
        _, stored_call = schema.find_message(self.root, call["id"])
        self.assertNotIn("acked_at", stored_call["runs"][0])
        self.assert_pickup_cards()


class PickupScriptTests(unittest.TestCase):
    def test_filter_clicks_scroll_to_bottom_and_polling_keeps_its_position(self) -> None:
        script, = re.findall(r"<script>(.*?)</script>", Path(__file__).with_name("overlay").joinpath("ui.html").read_text(), re.S)
        for name in ("fillQPop", "renderPickupBar"):
            handler = re.search(rf"^  function {name}\(.*?^  }}", script, re.M | re.S)[0]
            expected_calls = 2 if name == "renderPickupBar" else 1
            self.assertEqual(handler.count("renderMessages(state.allMessages, { scrollToBottom: true });"), expected_calls)
        self.assertIn("{ scrollToBottom = false } = {}", script)
        self.assertIn("if (scrollToBottom || keepBottom) feed.scrollTop = feed.scrollHeight;", script)

        node = shutil.which("node")
        if node is None:
            return
        checked = subprocess.run([node, "--check", "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr)

        functions = "\n".join(re.search(rf"^  function {name}\(.*?^  }}", script, re.M | re.S)[0] for name in (
            "groupMessages", "matchesFilter", "showMiniStatus", "renderMessages", "renderPickupBar", "fillQPop",
        ))
        harness = r"""
const assert = require('node:assert/strict');
function el(tag, cls, label) {
  return {
    tag, cls, label, children: [], classList: {add() {}, remove() {}},
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    addEventListener(event, callback) { this[event] = callback; },
    setAttribute() {},
    get childElementCount() { return this.children.length; }
  };
}
const feed = Object.assign(el('div'), {scrollTop: 0, clientHeight: 50});
Object.defineProperty(feed, 'scrollHeight', {get() { return this.children.length * 100; }});
const nodes = {feed, 'pickup-bar': el('div'), qpop: el('div'), stats: {}, 'mini-summary': {}};
const $ = id => nodes[id];
const document = {querySelector: () => null};
const makeAvatar = () => el('div');
const cancelErrors = new Map();
const cancelRequests = new Set();
const elapsedLabel = () => '';
function updateFilterBtn() {}
function hideQPop() {}
const state = {
  openThreads: new Set(), recipients: new Set(), pickupCountsByFrom: {agy: 2}, pickupFromFilter: '',
  viewer: 'codex', confirmMap: new Map(),
};
const pending = {kind: 'call', from: 'agy', status: 'done', delivery_state: 'awaiting_pickup'};
const list = [
  {...pending, id: 'new', subject: 'New', lane: 'received', created_at: '2026-12-01T02:00:00Z'},
  {...pending, id: 'old', subject: 'Old', lane: 'other', created_at: '2026-12-01T01:00:00Z'},
  {...pending, id: 'rerun', status: 'running', delivery_state: 'running_async', has_unacked_older_runs: true},
  {...pending, id: 'review', kind: 'review'},
];
renderMessages(list);
feed.scrollTop = 0;
renderMessages(list);
assert.equal(feed.scrollTop, 0);
feed.scrollTop = feed.scrollHeight - feed.clientHeight;
renderMessages(list);
assert.equal(feed.scrollTop, feed.scrollHeight);

const click = (node, label) => node.children.find(child => child.label === label).click({stopPropagation() {}});
function assertFiltered() {
  assert.equal(state.pickupFromFilter, 'agy');
  assert.equal(feed.children.length, 2);
  assert.equal(feed.children[1].children[1].children.find(child => child.cls === 'm-title').label, 'New');
  assert.equal(feed.scrollTop, feed.scrollHeight);
}
renderPickupBar();
feed.scrollTop = 0;
click($('pickup-bar'), 'agy · 2');
assertFiltered();
feed.scrollTop = 0;
click($('pickup-bar'), '全部');
assert.equal(state.pickupFromFilter, '');
assert.equal(feed.scrollTop, feed.scrollHeight);
feed.scrollTop = 0;
fillQPop({id: 'agy', helperModels: []});
click($('qpop').children.find(child => child.cls === 'qp-pickup'), '查看');
assertFiltered();
"""
        executed = subprocess.run([node, "-"], input=functions + harness, capture_output=True, text=True, timeout=10)
        self.assertEqual(executed.returncode, 0, executed.stderr)
