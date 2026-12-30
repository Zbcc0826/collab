#!/usr/bin/env python3
"""Headless checks for workbench routes, consent payloads and shell event handling.

Run with python3 -B tests/workbench/native_shell.py. GI is stubbed unconditionally.
No user window, peer service, system authentication or external dependency is started.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
SWIFT = ROOT / "macos/Sources"
HUD = "http://127.0.0.1:19023/?desktop=1"
ROUTE = dict(type="openWorkbench", view="tasks", project="studio-1", agent="cursor-grok")
CONSENT = dict(id="permit_" + "1" * 32, title="核对消息", body="目标  合成设备\n正文  库存复核\n权限  仅留言",
               review=True, expires=300)
INVALID_ROUTES = [
    dict(ROUTE, view="external"), dict(ROUTE, project="../studio"), dict(ROUTE, project="A"),
    dict(ROUTE, project="a"*33), dict(ROUTE, agent="x"), dict(ROUTE, agent="codex\n"),
    dict(ROUTE, agent=None), dict(ROUTE, view=["tasks"]), dict(ROUTE, agent="';alert(1)//"),
    dict(ROUTE, url="https://example.invalid"), dict(ROUTE, project="ok&agent=agy"),
    {k: v for k, v in ROUTE.items() if k != "agent"},
]
INVALID_CONSENTS = [
    dict(CONSENT, id=CONSENT["id"] + "\n"), dict(CONSENT, expires=100), dict(CONSENT, review="true"),
    dict(CONSENT, review=None), dict(CONSENT, body="\t "), dict(CONSENT, body="x\x00hidden"),
    dict(CONSENT, body="u\u202etext"), dict(CONSENT, title="X"*257),
    dict(CONSENT, body="文" * (14 * 1024 // 3 + 1)),
]


def module(name):
    gi, repo = ModuleType("gi"), ModuleType("gi.repository")
    gi.require_version = MagicMock()
    gi.repository = repo
    repo.Gtk, repo.WebKit2, repo.Gdk, repo.GLib = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    repo.WebKit2.PolicyDecisionType = Obj(NAVIGATION_ACTION=1, RESPONSE=2, NEW_WINDOW_ACTION=3)
    repo.WebKit2.LoadEvent = Obj(FINISHED=9)
    repo.Gtk.ResponseType = Obj(ACCEPT=3, CANCEL=1, REJECT=2)
    repo.Gtk.events_pending.return_value = False
    spec = importlib.util.spec_from_file_location(name, ROOT / "linux" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"gi": gi, "gi.repository": repo}):
        spec.loader.exec_module(mod)
    return mod


class Shell(unittest.TestCase):
    def setUp(self):
        self.mod = module("collab_overlay")
        self.app = self.mod.LinuxOverlay.__new__(self.mod.LinuxOverlay)
        app = self.app
        app.port, app.url = 19023, HUD
        app.webview, app.window = MagicMock(), MagicMock()
        app.always_on_top, app.workbench = True, None
        app.webview.get_uri.return_value = HUD
        self.manager = app.webview.get_user_content_manager()
        app._monitor_geo = lambda: Obj(x=-1680, y=20, width=1680, height=1024)
        self.page = self.mod.WebKit2.WebView.new_with_context.return_value
        self.page.load_uri.side_effect = lambda url: setattr(self.page.get_uri, "return_value", url)

    def send(self, body=ROUTE, *, manager=None):
        result = MagicMock()
        result.get_js_value().to_json.return_value = json.dumps(body)
        self.app._on_js_message(manager or self.manager, result)

    def test_hud_route_and_context_boundaries(self):
        for bad in INVALID_ROUTES + [None, "tasks"]:
            self.send(bad)
        self.send(manager=MagicMock())
        for bad in (HUD + "&x=1", HUD.replace("19023", "19024"), "about:blank", "file:///tmp/page",
                    HUD.replace("127.0.0.1", "localhost"), HUD.replace("/?", "/workbench?")):
            self.app.webview.get_uri.return_value = bad
            self.send()
        self.assertIsNone(self.app.workbench)
        self.mod.Gtk.Window.assert_not_called()
        self.app.webview.get_uri.return_value = HUD
        self.send()
        board = self.app.workbench
        self.assertEqual(board.url, HUD.split("/?")[0] + "/workbench?view=tasks&project=studio-1&agent=cursor-grok")
        self.page.load_uri.assert_called_once_with(board.url)
        self.page.get_user_content_manager.assert_not_called()
        board.window.set_keep_above.assert_called_once_with(False)
        board.window.set_resizable.assert_called_once_with(True)
        board.window.set_size_request.assert_called_once_with(260, 420)
        board.window.set_default_size.assert_called_once_with(1260, 800)
        self.app.window.set_keep_above.assert_called_with(False)
        self.app._force_above()
        self.app.window.get_window.assert_not_called()

    def test_reopen_selects_latest_without_reloading_or_changing_hud(self):
        self.app.collapsed = True
        self.app._monitor_geo = lambda: Obj(x=0, y=0, width=900, height=700)
        self.send()
        board = self.app.workbench
        board.window.set_default_size.assert_called_once_with(868, 636)
        self.send(dict(ROUTE, view="trees"))
        self.send(dict(ROUTE, view="messages", agent="agy"))
        self.page.run_javascript.assert_not_called()
        board._changed(self.page, 9)
        script = self.page.run_javascript.call_args[0][0]
        self.assertIn('"view":"messages"', script)
        self.assertIn('"agent":"agy"', script)
        self.send(dict(ROUTE, project="", agent=""))
        self.assertEqual(self.page.run_javascript.call_count, 2)
        self.assertEqual(self.page.load_uri.call_count, 1)
        self.assertIs(self.app.workbench, board)
        self.assertEqual(board.window.present.call_count, 4)
        board._focus(None, None, False)
        self.app.window.set_keep_above.assert_called_with(True)
        self.app.always_on_top = False
        board._closed(None)
        self.app.window.set_keep_above.assert_called_with(False)
        self.assertIsNone(self.app.workbench)
        self.app.webview.load_uri.assert_not_called()
        self.app.window.resize.assert_not_called()
        self.assertTrue(self.app.collapsed)
        board._changed(self.page, 9)
        self.assertEqual(self.page.run_javascript.call_count, 2)

    def test_navigation_restricted_and_failed_start_recoverable(self):
        self.send()
        board = self.app.workbench
        decision = MagicMock()
        req = decision.get_navigation_action().get_request()
        req.get_http_method.return_value = "GET"
        req.get_uri.return_value = board.url
        self.assertFalse(board._policy(None, decision, 1))
        req.get_http_method.return_value = "POST"
        self.assertTrue(board._policy(None, decision, 1))
        req.get_http_method.return_value = "GET"
        for bad in (HUD, board.url + "&extra=1", "about:blank", "file:///local", "https://example.invalid"):
            req.get_uri.return_value = bad
            self.assertTrue(board._policy(None, decision, 1))
        self.assertTrue(board._policy(None, decision, 3))
        response = decision.get_response()
        response.get_uri.return_value = board.url
        response.get_status_code.return_value = 200
        response.get_mime_type.return_value = "text/html"
        self.assertFalse(board._policy(None, decision, 2))
        response.get_mime_type.return_value = "application/zip"
        self.assertTrue(board._policy(None, decision, 2))
        board._changed(self.page, 9)
        self.send(dict(ROUTE, view="trees"))
        self.assertEqual(self.page.load_uri.call_count, 2)
        board._changed(self.page, 9)
        self.assertIn('"view":"trees"', self.page.run_javascript.call_args[0][0])
        request = MagicMock()
        board._deny_picker(self.page, request)
        request.cancel.assert_called_once()
        board._deny_permission(self.page, request)
        request.deny.assert_called_once()
        download = MagicMock()
        download.get_web_view.return_value = self.page
        self.app._on_download(None, download)
        download.cancel.assert_called_once()
        self.app.webview.load_uri.assert_not_called()

    def test_old_gestures_still_delegate(self):
        self.app._drag_origin = (12, 12)
        self.send({"type": "startDrag"})
        self.assertTrue(self.app._can_drag)
        self.app.toggle_collapse = MagicMock()
        self.app.open_quota_panel = MagicMock()
        self.send({"type": "toggleCollapse"})
        self.app.toggle_collapse.assert_called_once()
        self.send({"type": "quotaPanel", "open": True})
        self.app.open_quota_panel.assert_called_once()
        self.assertIsNone(self.app.workbench)

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_delayed_javascript_dispatch_on_both_platforms(self):
        swift = (SWIFT / "main.swift").read_text()
        script = swift.split('page.callAsyncJavaScript("""', 1)[1].split('"""', 1)[0]
        targets = [self.mod._workbench_target(dict(ROUTE, view=v)) for v in ("trees", "messages")]
        linux = [self.mod._select_script(t) for t in targets]
        harness = r"""
        const assert=require("node:assert/strict"), vm=require("node:vm");
        const {linux,mac,targets}=JSON.parse(require("node:fs").readFileSync(0,"utf8"));
        (async()=>{
          for (const kind of ["linux","mac"]) {
            const jobs=[], received=[], window={draft:"untouched"};
            const context=vm.createContext({window,setTimeout:fn=>jobs.push(fn)});
            const send=vm.runInContext("(async function(route){"+mac+"})", context);
            for(let i=0;i<2;i++) {
              if(kind==="linux") vm.runInContext(linux[i],context);
              else send(targets[i]);
            }
            window.__collabOpen=value=>received.push(value);
            while(jobs.length) jobs.shift()();
            await new Promise(resolve=>setImmediate(resolve));
            assert.deepEqual(JSON.parse(JSON.stringify(received)),[targets[1]]);
            assert.equal(window.draft,"untouched");
          }
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        subprocess.run(["node", "-e", harness], check=True,
                       input=json.dumps(dict(linux=linux, mac=script, targets=targets)), text=True, timeout=10)


class Consent(unittest.TestCase):
    def setUp(self):
        self.mod = module("collab_consent")
        self.response = self.mod.Gtk.ResponseType

    def test_bounded_complete_text_and_legacy_envelope(self):
        parse = lambda item: self.mod._request(json.dumps(item).encode(), 100)
        self.assertEqual(parse(CONSENT), CONSENT)
        old = {k: v for k, v in CONSENT.items() if k != "review"}
        self.assertEqual(parse(old), old)
        long = dict(CONSENT, body="文" * 4778 + "ok")
        self.assertGreater(len(json.dumps(long)), 16384)
        self.assertEqual(parse(long), long)
        self.assertIsNone(parse(dict(old, body=long["body"])))
        for bad in INVALID_CONSENTS:
            self.assertIsNone(parse(bad), str(bad)[:120])
        self.assertIsNone(self.mod._request(b" " * (self.mod.WIRE_LIMIT + 1), 100))

    def test_unmapped_incomplete_or_unlaid_out_text_is_ineligible(self):
        view = MagicMock()
        view.get_mapped.return_value = False
        self.assertFalse(self.mod._at_end(view))
        view.get_mapped.return_value = True
        view.get_visible_rect.return_value = Obj(y=0, height=250, width=420)
        view.get_iter_location.return_value = Obj(y=242, height=20)
        self.assertFalse(self.mod._at_end(view))
        view.get_visible_rect.return_value.y = 12
        self.assertTrue(self.mod._at_end(view))
        view.get_iter_location.return_value.height = 0
        self.assertFalse(self.mod._at_end(view))

    def test_review_needs_visible_text_and_manual_confirmation(self):
        mod = self.mod
        area = Obj(width=920, height=720, x=0, y=0)
        mod.Gdk.Display.get_default().get_primary_monitor().get_workarea.return_value = area
        dlg, view = mod.Gtk.Dialog(), mod.Gtk.TextView()
        view.get_mapped.return_value = True
        view.get_visible_rect.return_value = Obj(y=0, height=250, width=520)
        view.get_iter_location.return_value = Obj(y=500, height=20)
        callbacks = {}
        def register(name, callback):
            callbacks[name] = callback
        dlg.connect.side_effect = register
        dlg.add_button.return_value.connect.side_effect = register
        def action(scroll, click):
            callbacks["map-event"]()
            if scroll:
                view.get_visible_rect.return_value.y = 270
            if click:
                callbacks["clicked"]()
            return self.response.ACCEPT
        for scroll, click, permitted in [(False, True, False), (True, False, False), (True, True, True)]:
            view.get_visible_rect.return_value.y = 0
            dlg.run.side_effect = lambda: action(scroll, click)
            with redirect_stdout(io.StringIO()) as log:
                result = mod._review_dialog(CONSENT)
            self.assertEqual(log.getvalue(), "shown\n")
            self.assertEqual(result == self.response.ACCEPT, permitted)
        view.get_buffer().set_text.assert_called_with(CONSENT["title"] + "\n\n" + CONSENT["body"])
        view.set_editable.assert_called_with(False)
        dlg.set_default_response.assert_called_with(self.response.CANCEL)
        area.width = 200
        self.assertEqual(mod._review_dialog(CONSENT), self.response.CANCEL)

    def test_fake_policy_requires_fresh_approval_and_rechecks_expiry(self):
        for clicked, times, auth, expected in (
                (self.response.CANCEL, [100], None, ""),
                (self.response.REJECT, [100], None, "denied"),
                (self.response.ACCEPT, [100, 300], None, ""),
                (self.response.ACCEPT, [100, 110], False, ""),
                (self.response.ACCEPT, [100, 110, 300], True, ""),
                (self.response.ACCEPT, [100, 110, 120], True, "approved")):
            stdin = Obj(buffer=io.BytesIO(json.dumps(CONSENT).encode()))
            with patch.object(self.mod, "_review_dialog", return_value=clicked), \
                    patch.object(self.mod, "_legacy_dialog", side_effect=AssertionError), \
                    patch.object(self.mod, "authenticate", return_value=auth) as fake, \
                    patch.object(self.mod, "time", Obj(time=MagicMock(side_effect=times))), \
                    patch.object(self.mod, "sys", Obj(stdin=stdin)), redirect_stdout(io.StringIO()) as log:
                self.mod.main()
            self.assertEqual(fake.call_count, int(auth is not None))
            self.assertEqual(log.getvalue(), expected + " " + CONSENT["id"] + "\n" if expected else "")

    def test_polkit_never_accepts_silent_or_cached_authentication(self):
        good = "\n".join(f"implicit {kind}: auth_admin" for kind in ("any", "inactive", "active"))
        for rules, silent, interactive, expected in (
                (good.replace("auth_admin", "auth_admin_keep"), 1, 0, False),
                (good, 0, 0, False), (good, 1, 2, False), (good, 1, 0, True)):
            with patch.object(self.mod.subprocess, "run", side_effect=[
                    Obj(stdout=rules), Obj(returncode=silent), Obj(returncode=interactive)]) as fake, \
                    patch.object(self.mod, "Path", return_value=Obj(read_text=lambda: "x) " + "1 " * 20)):
                self.assertEqual(self.mod.authenticate(), expected)
                if expected:
                    self.assertEqual(fake.call_args[0][0][-1], "--allow-user-interaction")
                if silent == 0:
                    self.assertEqual(fake.call_count, 2)


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swift"), "requires macOS Swift")
class Swift(unittest.TestCase):
    def test_route_and_request_parsers_without_starting_appkit(self):
        code = (SWIFT / "main.swift").read_text()
        route = code[code.index("struct WorkbenchTarget:"):code.index("// MARK: - Independent workbench window")]
        consent = (SWIFT / "Consent.swift").read_text()
        request = consent[consent.index("private struct Request:"):consent.index("private func respond(")]
        invalid_routes = json.dumps(INVALID_ROUTES, ensure_ascii=False)
        invalid_requests = json.dumps(INVALID_CONSENTS, ensure_ascii=False)
        script = "import Foundation\n" + route + request + """
        let route: [String:Any] = ["type":"openWorkbench","view":"messages","project":"","agent":"cursor-grok"]
        let url = WorkbenchTarget(route)!.url(port: 19023)!
        precondition(url.absoluteString == "http://127.0.0.1:19023/workbench?view=messages&project=&agent=cursor-grok")
        precondition(WorkbenchTarget.isHUD(URL(string:"http://127.0.0.1:19023/?desktop=1"),port:19023))
        precondition(!WorkbenchTarget.isHUD(url,port:19023))
        precondition(!WorkbenchTarget.isHUD(URL(string:"http://127.0.0.1:19024/?desktop=1"),port:19023))
        let wide = WorkbenchTarget.initialSize(in: NSSize(width:1440,height:900))
        let narrow = WorkbenchTarget.initialSize(in: NSSize(width:900,height:640))
        precondition(wide.width == 1260 && wide.height == 800)
        precondition(narrow.width == 868 && narrow.height == 576)
        let badRoutes = try! JSONSerialization.jsonObject(with:Data(##"BADROUTES"##.utf8)) as! [[String:Any]]
        for packet in badRoutes { precondition(WorkbenchTarget(packet) == nil) }
        let badRequests = try! JSONSerialization.jsonObject(with:Data(##"BADREQUESTS"##.utf8)) as! [[String:Any]]
        for item in badRequests {
            let data = try! JSONSerialization.data(withJSONObject:item)
            precondition(Request.parse(data,now:100) == nil)
        }
        let text = String(repeating:"文",count:4778) + "ok"
        let data = try! JSONSerialization.data(withJSONObject:[
            "id":"permit_" + String(repeating:"1",count:32),"title":"核对","expires":300,"body":text,"review":true
        ])
        precondition(Request.parse(data,now:100)?.body == text)
        let legacy = try! JSONSerialization.data(withJSONObject:[
            "id":"permit_" + String(repeating:"3",count:32),"title":"配对","expires":300,"body":"测试"
        ])
        precondition(Request.parse(legacy,now:100)?.review == false)
        """.replace("BADROUTES", invalid_routes).replace("BADREQUESTS", invalid_requests)
        with tempfile.TemporaryDirectory(prefix="collab-swift-") as home:
            env = dict(PATH=os.environ["PATH"], HOME=home, TMPDIR=home,
                       CLANG_MODULE_CACHE_PATH=home + "/cache", SWIFT_MODULE_CACHE_PATH=home + "/cache")
            result = subprocess.run(["swift", "-module-cache-path", home + "/cache", "-"],
                                    input=script, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
