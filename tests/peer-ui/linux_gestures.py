"""Native GTK/WebKit title and drag regression in a disposable Xvfb + XFCE session.

Run with /usr/bin/python3 -B tests/peer-ui/linux_gestures.py on Linux.
Uses the actual overlay page, temporary data and an ephemeral loopback server.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_isolated():
    with tempfile.TemporaryDirectory(prefix="collab-gtk-") as home:
        # No inherited display, D-Bus, credentials, or existing Collab instance.
        env = dict(
            PATH=os.environ["PATH"], LANG="C.UTF-8", HOME=home, TMPDIR=home,
            XDG_RUNTIME_DIR=home, XDG_CONFIG_HOME=home + "/.config",
            GDK_BACKEND="x11", WEBKIT_DISABLE_DMABUF_RENDERER="1",
            COLLAB_ROOT=home, COLLAB_PEER_PREVIEW="1", COLLAB_CODEX_PROBE="0",
            COLLAB_CODEX_SESSIONS_DIR=home + "/empty", COLLAB_AGY_LIVE_QUOTA_DISABLE="1",
        )
        subprocess.run([
            "xvfb-run", "-a", "-s", "-screen 0 1024x600x24 -nolisten tcp",
            "dbus-run-session", "--", sys.executable, "-B", str(Path(__file__).resolve()), "--child",
        ], check=True, env=env, cwd=home, timeout=65)


def child():
    # Never send pointer events to the user's display.
    home = Path.cwd()
    assert home.name.startswith("collab-gtk-") and Path.home() == home
    assert home in Path(os.environ["XAUTHORITY"]).resolve().parents
    assert os.environ["DISPLAY"].startswith(":") and int(os.environ["DISPLAY"][1:]) >= 99
    wm = subprocess.Popen(["xfwm4", "--compositor=off", "--sm-client-disable"])
    try:
        for _ in range(60):
            if "window id" in subprocess.check_output(
                    ["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], text=True):
                break
            time.sleep(.05)
        else:
            raise TimeoutError("XFCE window manager did not become ready")
        # Reserve a 27px desktop panel on a small display.
        subprocess.run(["xprop", "-root", "-f", "_NET_WORKAREA", "32c",
                        "-set", "_NET_WORKAREA", ", ".join(["0, 27, 1024, 573"] * 4)], check=True)
        _exercise_title()
    finally:
        wm.terminate()
        wm.wait(timeout=4)


def _exercise_title():
    sys.path[:0] = [str(ROOT / "linux"), str(ROOT / "src")]
    from collab._test_vault import install, seed_pair
    install(str(Path.home() / "test-vault"))
    from collab.overlay.server import OverlayServer
    from collab_overlay import GLib, LinuxOverlay, PILL_H, PILL_W, WebKit2

    x11 = ctypes.CDLL("libX11.so.6")
    xtest = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    display = ctypes.c_void_p(x11.XOpenDisplay(None))
    assert display.value

    def step(ms):
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, loop.quit)
        loop.run()

    def javascript(source):
        result = []

        def done(view, response, *_):
            result.append(view.evaluate_javascript_finish(response).to_string())

        app.webview.evaluate_javascript("JSON.stringify(" + source + ")", -1, None, None, None, done, None)
        for _ in range(100):
            step(15)
            if result:
                return json.loads(result[0])
        raise TimeoutError("No WebKit response")

    def point(selector):
        x, y = app.window.get_position()
        left, top, width, height = javascript(
            "(() => {const r=document.querySelector(" + json.dumps(selector) + ")"
            ".getBoundingClientRect();return [r.left,r.top,r.width,r.height]})()")
        assert width and height, selector
        return x + round(left + width / 2), y + round(top + height / 2)

    def move(x, y, delay=45):
        assert xtest.XTestFakeMotionEvent(display, 0, x, y, 0)
        x11.XFlush(display)
        step(delay)

    def button(down):
        assert xtest.XTestFakeButtonEvent(display, 1, int(down), 0)
        x11.XFlush(display)
        step(42)

    def double(selector):
        move(*point(selector))
        for _ in range(2):
            button(True)
            button(False)

    def check(toggles, moves):
        step(410)
        assert (app.toggles, app.moves) == (toggles, moves), (app.toggles, app.moves)
        assert app.collapsed == bool(toggles % 2)
        assert app.collapsed == javascript("document.body.classList.contains('collapsed')")
        assert tuple(app.window.get_size()) == ((PILL_W, PILL_H) if app.collapsed else (430, 557))

    def drag():
        x, y = point(title)
        old_x, _ = app.window.get_position()
        direction = 1 if x < 512 else -1
        move(x, y)
        button(True)
        for distance in (2, 18, 70, 120):
            move(x + direction * distance, y, 90)
        button(False)
        step(100)
        assert abs(app.window.get_position()[0] - old_x) > 50

    class Probe(LinuxOverlay):
        moves = toggles = 0

        def _begin_drag(self, event):
            self.moves += 1
            super()._begin_drag(event)

        def toggle_collapse(self):
            self.toggles += 1
            super().toggle_collapse()

    # Test an actual native link activation and save to a new path on the disposable desktop.
    import zipfile
    from collab import peer_worker
    from collab.peer_model import FILE
    from collab.peer_store import Store
    from collab.test_peer_tasks_flow import pump
    from collab_overlay import Gtk
    other = Path.home()/"other"
    other.mkdir()
    a = Store.init(Path.home(), "A", "default")
    b = Store.init(other, "B", "default", uid=a.node["uid"])
    key = os.urandom(32)
    seed_pair(a, b.id, "B", key, [FILE], [])
    seed_pair(b, a.id, "A", key, [], [FILE])
    ref = a.post(b.id, "本机下载验证", FILE, b"sample")
    pump(a, b)
    assert peer_worker.work_one(b)
    pump(a, b)
    from unittest.mock import patch
    old = int(time.time()) - 9 * 86400
    for i in range(13):
        with patch("collab.peer_model.time.time_ns", return_value=(old + i) * 10**9):
            a.post(b.id, f"往期校验 {i}", FILE, b"sample")

    def download():
        for _ in range(80):
            if javascript("!!document.querySelector('.peer-item')"):
                break
            step(80)
        javascript("(document.querySelector('.peer-item').click(),true)")
        for _ in range(80):
            if javascript("!!document.querySelector('.peer-download')"):
                break
            step(80)
        javascript("(document.querySelector('.peer-download').scrollIntoView({block:'center'}),true)")
        step(350)
        name = a.detail(ref)["delivery"]["delivery_id"]+".zip"
        dest = Path.home()/name
        dialogs = []
        def answer_dialog():
            for dialog in Gtk.Window.list_toplevels():
                if isinstance(dialog, Gtk.FileChooserDialog) and dialog.get_visible():
                    if not dialogs:
                        dialog.set_current_folder(str(Path.home()))
                        dialog.set_current_name(name)
                        dialogs.append(dialog.get_title())
                    elif len(dialogs) == 1:
                        dialogs.append("saved")
                        dialog.response(Gtk.ResponseType.ACCEPT)
                        return False
            return True
        GLib.timeout_add(250, answer_dialog)
        move(*point(".peer-download"))
        button(True)
        button(False)
        for _ in range(70):
            step(80)
            if dest.is_file() and zipfile.is_zipfile(dest):
                break
        assert dialogs == ["保存本轮交付包","saved"],dialogs
        with zipfile.ZipFile(dest) as bundle:
            assert set(bundle.namelist()) == {"manifest.json","report.json","report.txt"}
            assert json.loads(bundle.read("manifest.json"))["run_id"]==ref["run_id"]
        assert not a.detail(ref)["acked"]
        javascript("(document.getElementById('mclose').click(),true)")
        step(350)
        print("PASS: real GTK WebKit ZIP download and no implicit pickup")

    with OverlayServer(Path.home(), 0, quiet=True) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ["COLLAB_OVERLAY_PORT"] = str(server.server_port)
        app = Probe()
        app.setup_window()
        loaded = []
        app.webview.connect("load-changed", lambda _, event: loaded.append(event))
        app.window.show_all()
        app.webview.load_uri(app.url)
        try:
            for _ in range(160):
                step(80)
                if WebKit2.LoadEvent.FINISHED in loaded:
                    break
            else:
                raise TimeoutError("Page did not finish loading")
            title = ".brand .title"
            download()
            count = "document.querySelectorAll('.peer-list .peer-item').length"
            assert javascript(count) == 1
            # One visible card cannot scroll. A real upward wheel tick still fetches just ten.
            move(*point(".peer-item"))
            for down in (1, 0):
                assert xtest.XTestFakeButtonEvent(display, 4, down, 0)
                x11.XFlush(display)
                step(40)
            for _ in range(50):
                if javascript(count) == 11:
                    break
                step(55)
            assert javascript(count) == 11
            check(0, 0)
            start = tuple(app.window.get_position())
            x, y = point(title)
            move(x, y)
            button(True)
            move(x + 2, y + 1)
            move(x, y)
            button(False)
            check(0, 0)
            double(title)
            check(1, 0)
            double(title)
            check(2, 0)
            assert tuple(app.window.get_position()) == start
            assert javascript(count) == 1
            print("PASS: GTK wheel loads 10 earlier cards and title double-click resets the window")
            double("#btn-filter")
            check(2, 0)
            drag()
            check(2, 1)
            double("#sdot")
            check(3, 1)
            drag()
            check(3, 2)
            double("#mini-summary")
            check(4, 2)
            # Dragging on the second press must not count as a double-click.
            move(*point(title))
            button(True)
            button(False)
            drag()
            check(4, 3)
            double(title)
            check(5, 3)
            double(title)
            check(6, 3)
            double(title)
            check(7, 3)
            # The expanded window is vertically centered on this small desktop.
            # A second toggle must restore the exact previous edge, even after quota.
            edge = (714, 552)
            app.window.move(*edge)
            step(350)
            assert tuple(app.window.get_position()) == edge
            double(title)
            check(8, 3)
            double(title)
            check(9, 3)
            assert tuple(app.window.get_position()) == edge
            app.open_quota_panel()
            step(350)
            assert app.quota_open
            app.close_quota_panel()
            check(9, 3)
            assert tuple(app.window.get_position()) == edge
            app.open_quota_panel()
            step(350)
            double(title)
            check(10, 3)
            assert not app.quota_open
            double(title)
            check(11, 3)
            assert tuple(app.window.get_position()) == edge
            drag()
            check(11, 4)
            moved = tuple(app.window.get_position())
            double(title)
            check(12, 4)
            double(title)
            check(13, 4)
            assert tuple(app.window.get_position()) == moved
            print("PASS: GTK title, pill, edge, quota, controls, four real drags and 13 toggles")
        finally:
            x11.XCloseDisplay(display)
            server.shutdown()


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    if sys.argv[1:] == ["--child"]:
        child()
    else:
        run_isolated()
