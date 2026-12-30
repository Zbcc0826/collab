#!/usr/bin/env python3
"""Optional Linux smoke test. Isolated Xvfb only, synthetic loopback pages, no approval."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


def isolated():
    with tempfile.TemporaryDirectory(prefix="collab-native-gtk-") as path:
        # Also support an unpacked Xvfb in an isolated preview, no system install.
        search = "/usr/bin:/bin"
        if "TEST_XVFB_BIN" in os.environ:
            extra = Path(os.environ["TEST_XVFB_BIN"]).resolve(strict=True)
            if ":" in str(extra) or not all((extra / name).is_file() for name in ("xvfb-run", "Xvfb")):
                raise ValueError("Invalid test Xvfb directory")
            search += ":" + str(extra)
        env = dict(PATH=search, LANG="C.UTF-8", HOME=path, TMPDIR=path,
                   XDG_RUNTIME_DIR=path, XDG_CONFIG_HOME=path + "/config", GDK_BACKEND="x11",
                   WEBKIT_DISABLE_DMABUF_RENDERER="1", COLLAB_ROOT=path, COLLAB_PEER_PREVIEW="1")
        subprocess.run(["xvfb-run", "-a", "-s", "-screen 0 1024x640x24 -nolisten tcp",
                        "dbus-run-session", "--", sys.executable, "-B", str(Path(__file__).resolve()), "--child"],
                       check=True, timeout=75, env=env, cwd=path)


class Pages(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/?desktop=1":
            html = "<title>HUD</title><button>打开</button>"
        elif self.path == "/workbench?view=tasks&project=studio&agent=codex":
            html = "<title>Workbench</title><textarea id='draft'></textarea><script>window.received=[]</script>"
        else:
            self.send_error(404)
            return
        raw = ("<!doctype html><meta charset='utf-8'>" + html).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_):
        pass


def child():
    home = Path.cwd()
    assert home.name.startswith("collab-native-gtk-") and home == Path.home()
    assert home in Path(os.environ["XAUTHORITY"]).resolve().parents
    assert os.environ["DISPLAY"].startswith(":") and int(os.environ["DISPLAY"][1:]) >= 99
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "linux"))
    import collab_consent as consent
    from collab_overlay import GLib, Gtk, LinuxOverlay, WebKit2

    def step(ms=40):
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, loop.quit)
        loop.run()

    def until(condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            step()
            if condition():
                return
        raise AssertionError("isolated GTK event failed to arrive")

    def js(page, expr):
        result = []

        def complete(view, future, *_):
            result.append(json.loads(view.evaluate_javascript_finish(future).to_string()))

        page.evaluate_javascript("JSON.stringify(" + expr + ")", -1, None, None, None, complete, None)
        until(lambda: result)
        return result[0]

    def run_preview(port):
        os.environ["COLLAB_OVERLAY_PORT"] = str(port)
        app = LinuxOverlay()
        app.setup_window()
        started = []
        app.webview.connect("load-changed", lambda _, event: started.append(event))
        app.window.show_all()
        app.webview.load_uri(app.url)
        until(lambda: WebKit2.LoadEvent.FINISHED in started)
        frame = app._frame()

        def opened(view):
            packet = dict(type="openWorkbench", view=view, project="studio", agent="codex")
            js(app.webview, "(window.webkit.messageHandlers.collabMac.postMessage(" + json.dumps(packet) + "), true)")

        opened("tasks")
        until(lambda: app.workbench and app.workbench.ready)
        board = app.workbench
        page = board.page
        assert not js(page, "!!window.webkit?.messageHandlers?.collabMac")
        assert board.window.get_resizable()
        w, h = board.window.get_size()
        assert 260 <= w < 1024 and 420 <= h < 640, (w, h)
        js(page, "(document.getElementById('draft').value='保留草稿',true)")
        opened("messages")
        step(160)
        js(page, "(window.__collabOpen=r=>window.received.push(r),true)")
        until(lambda: js(page, "window.received.length===1"))
        opened("trees")
        until(lambda: js(page, "window.received.length===2"))
        assert board is app.workbench
        assert js(page, "window.received.map(r=>r.view)") == ["messages", "trees"]
        assert js(page, "document.getElementById('draft').value") == "保留草稿"
        board.window.destroy()
        until(lambda: app.workbench is None)
        assert app._frame() == frame
        print("PASS independent window, bounded route, delayed switch, retained draft, HUD restoration")

    def inspect(dialog):
        dialog.show_all()
        dialog.present()
        scroll = next(w for w in dialog.get_content_area().get_children() if isinstance(w, Gtk.ScrolledWindow))
        view = scroll.get_child()
        button = dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT)
        try:
            until(lambda: view.get_mapped())
            step(200)
            buf = view.get_buffer()
            assert buf.get_text(*buf.get_bounds(), False) == item["title"] + "\n\n" + item["body"]
            assert not button.get_sensitive()
            w, h = dialog.get_size()
            assert 0 < w <= 1024 and 0 < h <= 640, (w, h)
            view.scroll_to_iter(buf.get_end_iter(), 0, True, 0, 1)
            until(button.get_sensitive)
            assert consent._at_end(view)
            return Gtk.ResponseType.CANCEL
        finally:
            dialog.destroy()

    with ThreadingHTTPServer(("127.0.0.1", 0), Pages) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run_preview(server.server_port)
        finally:
            server.shutdown()
    item = dict(title="核对消息", body="目标  合成设备\n权限  仅留言\n" + "长正文测试\n" * 600 + "最后一行")
    with patch.object(consent, "_run_dialog", inspect), patch.object(consent, "authenticate", side_effect=AssertionError):
        with redirect_stdout(io.StringIO()) as captured:
            assert consent._review_dialog(item) == Gtk.ResponseType.CANCEL
        assert captured.getvalue() == "shown\n"
    print("PASS visible full native review and scrolling gate, cancelled without system authentication")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    if sys.argv[1:] == ["--child"]:
        child()
    else:
        isolated()
