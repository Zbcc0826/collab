"""Regression coverage for launching and rerunning calls from the overlay."""

from __future__ import annotations

import http.client
import json
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from collab import runners, schema
from collab.overlay import server


class OverlayRunHttpTests(unittest.TestCase):
    host = "Host: 127.0.0.1:18790"
    origin = "Origin: http://127.0.0.1:18790"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def post_call(self, cli: str | None = "codex") -> dict:
        return schema.post_message(self.root, {
            "v": 1, "kind": "call", "from": "gemini", "to": "codex",
            "subject": "浮层执行", "call": {"cli": cli, "prompt": "测试任务"},
        })

    def post_run(self, body, *, headers=None, content_type="application/json"):
        if headers is None:
            headers = [self.host, self.origin]
        data = json.dumps(body).encode("utf-8")
        lines = ["POST /api/run HTTP/1.1", *headers, f"Content-Type: {content_type}",
                 f"Content-Length: {len(data)}", "", ""]
        client, peer = socket.socketpair()
        with client, peer:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
            client.settimeout(5)
            client.sendall("\r\n".join(lines).encode("utf-8") + data)
            client.shutdown(socket.SHUT_WR)
            handler = server.make_handler_class(self.root, quiet=True)
            handler(peer, ("127.0.0.1", 1), SimpleNamespace(server_address=("127.0.0.1", 18790)))
            response = http.client.HTTPResponse(client)
            response.begin()
            return response.status, json.loads(response.read())

    def test_pending_call_returns_run_details(self) -> None:
        call = self.post_call()
        self.assertEqual(call["status"], "open")
        run_id = "run_newround"
        result = {"run_id": run_id, "state": "running", "message": {"status": "running"}}
        with patch.object(runners, "start_detached_run", return_value=result) as start:
            status, payload = self.post_run({"id": f" {call['id']} "})
            start.assert_called_once_with(
                self.root, call["id"], force=False, expected_run_id=None, require_expected_run_id=False,
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, {
            "ok": True, "id": call["id"], "run_id": run_id, "state": "running",
            "status": "running", "reused": False,
        })

    def test_same_origin_json_and_size_checks_precede_dispatch(self) -> None:
        body = {"id": "call"}
        with patch.object(runners, "start_detached_run") as start:
            for headers in (
                [self.host], [self.origin], [self.host, "Origin: https://127.0.0.1:18790"],
                [self.host, "Origin: http://invalid.test"], [self.host, "Origin: http://localhost:18790"],
                ["Host: localhost:18790", self.origin], [self.host, self.host, self.origin],
                [self.host, self.origin, self.origin],
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(self.post_run(body, headers=headers)[0], 403)
            self.assertEqual(self.post_run(body, content_type="text/plain")[0], 415)
            self.assertEqual(self.post_run({"id": "x" * 8192})[0], 413)
            start.assert_not_called()

    def test_invalid_parameters_and_inbox_only_call(self) -> None:
        with patch.object(runners, "start_detached_run") as start:
            for body in (
                {}, {"id": " "}, {"id": 1}, {"id": "call", "force": 1}, {"id": "call", "force": None},
                {"id": "call", "expected_run_id": []}, {"id": "call", "expected_run_id": " "},
            ):
                with self.subTest(body=body):
                    status, payload = self.post_run(body)
                    self.assertEqual(status, 400)
                    self.assertFalse(payload["ok"])
                    self.assertTrue(payload["error"])
            start.assert_not_called()
        inbox_only = self.post_call(cli=None)
        status, payload = self.post_run({"id": inbox_only["id"]})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertIn("未绑定可执行 CLI", payload["error"])

    def test_typed_conflicts_and_cancelled_call(self) -> None:
        call = self.post_call()
        for conflict, code in (
            (runners.AlreadyRunningError("正在执行", run_id="run_current"), "already_running"),
            (runners.ExpectedRunMismatchError("轮次已更新", run_id="run_current"), "expected_run_mismatch"),
            (runners.StartUnconfirmedError("启动尚未确认", run_id="run_current"), "start_unconfirmed"),
        ):
            with self.subTest(code=code), patch.object(runners, "start_detached_run", side_effect=conflict):
                self.assertEqual(self.post_run({"id": call["id"]}), (409, {
                    "ok": False, "error": str(conflict), "error_code": code, "run_id": "run_current",
                }))
        runners.cancel_call(self.root, call["id"])
        status, payload = self.post_run({"id": call["id"], "force": True})
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertIn("cancelled", payload["error"])
        self.assertEqual(payload["error_code"], "run_conflict")
        self.assertIsNone(payload["run_id"])

    def test_force_passes_the_expected_round_and_requires_it(self) -> None:
        result = {"run_id": "run_newround", "state": "terminal", "message": {"status": "done"}}
        for supplied, expected in ((" run_oldround ", "run_oldround"), (None, None)):
            with self.subTest(supplied=supplied), patch.object(runners, "start_detached_run", return_value=result) as start:
                status, payload = self.post_run({"id": "call", "force": True, "expected_run_id": supplied})
                self.assertEqual((status, payload["state"], payload["status"]), (200, "terminal", "done"))
                start.assert_called_once_with(
                    self.root, "call", force=True, expected_run_id=expected, require_expected_run_id=True,
                )

    def test_other_failures_return_generic_errors(self) -> None:
        for exc, status in ((RuntimeError("internal detail"), 409), (OSError("internal detail"), 500)):
            with self.subTest(status=status), patch.object(runners, "start_detached_run", side_effect=exc):
                self.assertEqual(self.post_run({"id": "call"}), (status, {"ok": False, "error": "请求处理失败"}))


class OverlayRunScriptTests(unittest.TestCase):
    def test_syntax_and_card_actions(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for overlay script tests")
        script, = re.findall(r"<script>(.*?)</script>", server.UI_HTML_PATH.read_text(encoding="utf-8"), re.S)
        checked = subprocess.run([node, "--check", "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        functions = "\n".join(re.search(rf"^  function {name}\(.*?^  }}", script, re.M | re.S)[0] for name in (
            "addRunAction", "groupMessages", "matchesFilter", "showMiniStatus", "renderMessages",
        ))
        harness = r"""
const assert = require('node:assert/strict');
function el(tag, className, textContent) {
  return {
    tag, className, textContent, children: [], classList: { add() {}, remove() {} },
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    addEventListener(event, callback) { this[event] = callback; },
    setAttribute() {},
    getBoundingClientRect() { return {top: 0, bottom: 0}; },
    get childElementCount() { return this.children.length; },
  };
}
const feed = Object.assign(el('div'), { scrollTop: 0, scrollHeight: 0, clientHeight: 0 });
const nodes = { feed, stats: {}, 'mini-summary': {} };
const $ = id => nodes[id];
const document = { querySelector: () => null };
const makeAvatar = () => el('div');
const elapsedLabel = () => '';
const runActions = new Map(), cancelErrors = new Map(), cancelRequests = new Set();
const state = { openThreads: new Set(), recipients: new Set(), confirmMap: new Map() };
let message;
function draw(overrides = {}) {
  message = { kind: 'call', id: 'call', cli: 'codex', status: 'pending', ...overrides };
  renderMessages([message]);
}
const card = () => {
  const content = feed.children[0].children[1];
  return content.children.find(el => el.className === 'thread-body') || content;
};
const actions = () => card().children.find(node => node.className === 'm-acts').children;
const run = () => actions().find(node => node.className.split(' ').includes('run'));
const error = () => card().children.find(node => node.className === 'run-error').textContent;

let now = 10000;
Date.now = () => now;
let timers = [];
function setTimeout(callback, delay) { timers.push({ callback, end: now + delay }); }
function advance(ms) {
  now += ms;
  const due = timers.filter(timer => timer.end <= now);
  timers = timers.filter(timer => timer.end > now);
  due.forEach(timer => timer.callback());
}

const requests = [];
let resolveRequest, rejectRequest, refreshes = 0;
function fetch(url, options) {
  assert.equal(url, '/api/run');
  assert.equal(options.method, 'POST');
  assert.equal(options.headers['Content-Type'], 'application/json');
  requests.push(JSON.parse(options.body));
  return new Promise((resolve, reject) => { resolveRequest = resolve; rejectRequest = reject; });
}
function respond(ok, data) { resolveRequest({ ok, json: async () => data }); }
async function fetchMessages() {
  refreshes++;
  draw({ status: 'starting', active_run_id: 'run_newround' });
}

async function check() {
  // Replies can precede the call in the viewer's lane, and reviews have replies of their own.
  const root = {kind: 'call', project: 'a', id: 'a', subject: 'same', state: 'error',
    created_at: '2026-01-01T10:00:00Z', runs: [{run_id:'first'}, {run_id:'second'}]};
  const other = {...root, id:'b', state:'done', created_at:'2026-01-01T10:01:00Z'};
  const report = {kind:'report', project:'a', id:'c', target_id:'a', created_at:'2026-01-01T10:02:00Z'};
  const review = {...report, kind:'review', id:'d', created_at:'2026-01-01T10:03:00Z'};
  const reply = {...review, kind:'reply', id:'e', target_id:'d', created_at:'2026-01-01T10:04:00Z'};
  const retry = {...root, id:'f', relates_to:'c', runs:[], state:'running', created_at:'2026-01-01T10:05:00Z'};
  const list = [reply, report, other, review, root, retry];
  const groups = groupMessages(list);
  assert.deepEqual(groups.map(g => g.root.id), ['b', 'a']);
  assert.deepEqual(groups[1].children.map(m => m.id), ['c','d','e','f']);
  assert.equal(groupMessages([root, {...report, project:'b'}]).length, 2);
  assert.equal(groupMessages([report])[0].root, report);
  assert.equal(groupMessages([{...root, relates_to:'b'}, {...other, relates_to:'a'}]).length, 2);
  renderMessages(list);
  const toggle = () => feed.children.at(-1).children[1].children.find(n => n.className === 'call-line').children[0];
  const panel = () => feed.children.at(-1).children[1].children.find(n => n.className === 'thread-body');
  assert.equal(toggle().textContent, 'Call · 3 轮 · 3 条回复');
  assert.equal(panel().hidden, true);
  toggle().click();
  assert.equal(panel().hidden, false);
  assert.equal(panel().children.filter(n => n.tag === 'article').length, 4);
  assert.equal(nodes['mini-summary'].textContent, '运行 1');
  showMiniStatus(true);
  renderMessages(list);
  assert.equal(nodes['mini-summary'].textContent, '完成 1');
  assert.equal(panel().hidden, false);
  showMiniStatus(true);
  assert.equal(nodes['mini-summary'].textContent, '出错 1');
  state.filters = {status: 'running'};
  renderMessages(list);
  assert.equal(feed.children.length, 1);
  assert.equal(panel().children.filter(n => n.tag === 'article').length, 4);
  toggle().click();
  assert.equal(panel().hidden, true);
  state.filters = {kind: 'report'};
  renderMessages(list);
  assert.equal(feed.children.length, 1);
  assert.match(feed.children[0].className, /kind-report/);
  state.filters = {};

  for (const status of ['pending', '', 'open']) {
    draw({ status });
    assert.equal(run().textContent, '执行');
    assert(!actions().some(node => node.textContent === '复制 run'));
  }
  for (const status of ['starting', 'running', 'cancelling', 'cancelled']) {
    draw({ status });
    assert.equal(run(), undefined);
  }
  for (const cli of [undefined, null, '', ' ', 1]) {
    draw({ cli });
    assert.equal(run(), undefined);
  }
  draw({ kind: 'report' });
  assert(!card().children.some(node => node.className === 'm-acts'));

  draw();
  const first = run().click();
  assert.deepEqual(requests, [{ id: 'call' }]);
  assert.equal(run().textContent, '启动中…');
  renderMessages([message]);
  assert.equal(run().disabled, true);
  await run().click();
  assert.equal(requests.length, 1);
  respond(true, { ok: true });
  await first;
  assert.equal(refreshes, 1);
  assert.equal(run(), undefined);

  draw({ status: 'done', run_id: 'run_oldround' });
  assert.equal(run().textContent, '重跑');
  await run().click();
  renderMessages([message]);
  assert.equal(run().textContent, '确认重跑？');
  assert.equal(requests.length, 1);
  advance(2999);
  assert.equal(run().textContent, '确认重跑？');
  advance(1);
  assert.equal(run().textContent, '重跑');
  await run().click();
  draw({ status: 'done', run_id: 'run_latestround' });
  assert.equal(run().textContent, '重跑');
  await run().click();
  const rerun = run().click();
  assert.deepEqual(requests.at(-1), { id: 'call', force: true, expected_run_id: 'run_latestround' });
  renderMessages([message]);
  assert.equal(run().textContent, '启动中…');
  respond(false, { ok: false, error: '轮次不匹配' });
  await rerun;
  assert.equal(error(), '轮次不匹配');
  assert.equal(run().disabled, false);
  assert.equal(run().textContent, '重跑');
  assert.equal(refreshes, 1);

  for (const expectedRunId of ['run_active', undefined]) {
    draw({ status: 'error', active_run_id: expectedRunId });
    assert.equal(run().textContent, '重跑');
    await run().click();
    assert.equal(run().textContent, '确认重跑？');
    const retry = run().click();
    const expected = { id: 'call', force: true };
    if (expectedRunId) expected.expected_run_id = expectedRunId;
    assert.deepEqual(requests.at(-1), expected);
    rejectRequest(new Error('offline'));
    await retry;
    assert.equal(error(), '启动任务失败');
    assert.equal(run().disabled, false);
  }
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
        executed = subprocess.run([node, "-"], input=functions + harness, capture_output=True, text=True, timeout=10)
        self.assertEqual(executed.returncode, 0, executed.stderr)

    def test_collapsed_channels_scroll_both_ways(self) -> None:
        html = server.UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertNotRegex(html, r"\.collapsed [^{]*\.no-dual\s*\{[^}]*display:\s*none")
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required for overlay script tests")
        start = html.index("  $('hud').addEventListener('wheel'")
        end = html.index("  $('channels').addEventListener('keydown'", start)
        harness = r"""
const assert = require('node:assert/strict');
let collapsed = true;
const document = {body:{classList:{contains: () => collapsed}}};
const box = {scrollWidth:240, clientWidth:150, scrollLeft:0};
const hud = {addEventListener(type, fn) { this[type] = fn; }};
const $ = id => id === 'hud' ? hud : box;
function scroll(region, deltaX, deltaY, deltaMode = 0) {
  let handled = false;
  const target = {closest: selector => selector.includes(region)};
  hud.wheel({target, deltaX, deltaY, deltaMode, preventDefault() { handled = true; }});
  return [handled, box.scrollLeft];
}
"""
        checks = r"""
assert.deepEqual(scroll('#channels', 45, 1), [true, 45]);
assert.deepEqual(scroll('#channels', -10, 0), [true, 35]);
assert.deepEqual(scroll('#topbar', 0, -1, 1), [true, 19]);
assert.deepEqual(scroll('#modal', 0, 50), [false, 19]);
collapsed = false;
assert.deepEqual(scroll('#feed', 0, -50), [false, 19]);
assert.deepEqual(scroll('#channels', 0, -19), [true, 0]);
"""
        result = subprocess.run([node, "-"], input=harness + html[start:end] + checks,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
