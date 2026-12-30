"""Real WebKit shells on disposable fixtures. Stop before asking for system identity.

Use python3 -B tests/workbench/native_flow.py <new-output-directory>.
Linux uses a private Xvfb session. macOS builds the window classes and a test-only
entry point in a temporary folder. Neither runtime opens the user's live HUD.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def journey():
    steps = []

    def step(name, code="", *, hud=False, shot="", action="wait"):
        steps.append(dict(name=name, hud=hud, code=code, shot=shot, action=action))

    def click(name, selector, *, hud=False):
        step(name, "(()=>{const n=document.querySelector(" + json.dumps(selector)
             + ");if(!n||n.disabled)return false;n.click();return true})()", hud=hud)

    double = "document.querySelector('.brand').dispatchEvent(new MouseEvent('dblclick',{bubbles:true}))"
    step("all projects", """(()=>{
       const project=document.querySelector('#project');
       if(!project?.querySelector('option[value="*"]'))return false;
       project.value='*';project.dispatchEvent(new Event('change',{bubbles:true}));return true
    })()""",hud=True)
    step("HUD and project", "document.querySelectorAll('#channels button').length>=6 && "
         "document.querySelectorAll('#feed .msg').length>0", hud=True, shot="hud")
    step("double click title", double, hud=True)
    step("collapsed", "document.body.classList.contains('collapsed') && innerWidth<=320", hud=True, shot="collapsed")
    step("channel overflow", "(()=>{const el=document.querySelector('#channels'); el.scrollLeft=999; "
         "return el.scrollWidth>el.clientWidth && el.scrollLeft>0})()", hud=True)
    step("expand from capsule", double, hud=True)
    step("expanded", "!document.body.classList.contains('collapsed') && innerWidth>=360", hud=True)
    click("enter tasks via HUD", "[data-workbench=tasks]", hud=True)
    step("independent resizable window", action="window")
    step("workbench without native bridge", "typeof window.__collabOpen==='function' && !window.webkit?.messageHandlers?.collabMac")
    step("list and worktrees ready", "document.querySelectorAll('.tasks-table button.tr').length>=14 && "
         "!!document.querySelector('#content [title^=\"collab/\"]')", shot="tasks")
    click("open exact task", '.tasks-table [data-task*="editor-call-0011:"]')
    step("task detail", "document.querySelector('#detail-heading')?.textContent.includes('对齐搜索结果')", shot="task")
    click("follow associated worktree", '[data-key="detail:diff"]')
    step("verified run patch", "document.querySelector('.patch')?.textContent.includes('text.lower()')", shot="diff")
    click("close inspector", "#inspector .close")
    click("board", '[data-key="mode:board"]')
    step("board has the same scope", "document.querySelectorAll('.ticket').length>=14", shot="board")
    click("switch to worktrees via HUD", "[data-workbench=trees]", hud=True)
    step("Git table", "document.querySelectorAll('.tree-table button.tr').length===8", shot="trees")
    click("relationships", '[data-key="mode:map"]')
    step("actual run links", "document.querySelectorAll('.branch-route').length===8", shot="map")
    click("switch to compose via HUD", "[data-workbench=messages]", hud=True)
    step("composer ready", "!!document.querySelector('#letter[open] select[aria-label=执行者]:enabled')")
    step("store a draft", """(()=>{
       const agent=document.querySelector('#letter select[aria-label=执行者]');
       agent.value='codex';agent.dispatchEvent(new Event('change',{bubbles:true}));
       const body=document.querySelector('#letter textarea[aria-label=正文]');
       body.value='合成草稿。保留原始位置。';body.dispatchEvent(new Event('input',{bubbles:true}));return true
    })()""")
    click("refresh without losing draft", "#refresh")
    step("narrow", action="narrow")
    step("draft retained at 260", "innerWidth===260 && document.documentElement.scrollWidth<=innerWidth && "
         "document.querySelector('#letter textarea[aria-label=正文]').value==='合成草稿。保留原始位置。'", shot="narrow")
    step("restore", action="restore")
    click("review draft", "#letter .letter-foot .primary")
    step("review before authentication", "document.querySelector('.review-body')?.textContent.includes('合成草稿。保留原始位置。') && "
         "document.querySelector('.review-body')?.textContent.includes('codex')", shot="review")
    click("back to editor", "#letter .letter-foot .secondary")
    step("retained after review", "document.querySelector('#letter textarea[aria-label=正文]')?.value==='合成草稿。保留原始位置。'", shot="draft")
    step("close and restore original HUD", action="close")
    step("HUD after close", "!document.body.classList.contains('collapsed') && innerWidth>=360", hud=True)
    return steps

def mac_run(home, out, env):
    swift = (ROOT / "macos/Sources/main.swift").read_text()
    intro, guard, _ = swift.partition("let args = CommandLine.arguments")
    assert guard and "final class AppDelegate" in intro
    (home / "main.swift").write_text(intro + (HERE / "native_flow.swift").read_text())
    plan = home / "steps.json"
    plan.write_text(json.dumps(journey()))
    env.update(TEST_STEPS=str(plan), TEST_OUTPUT=str(out), COLLAB_BUNDLE_ID="io.github.collab.overlay.peers")
    for name in ("SWIFT_MODULECACHE_PATH", "CLANG_MODULE_CACHE_PATH"):
        env[name] = os.environ.get(name, str(home / "cache"))
    cmd = ["/usr/bin/swiftc", "-target", os.uname().machine + "-apple-macos13", "main.swift",
           "-framework", "AppKit", "-framework", "WebKit", "-o", "native-window"]
    subprocess.run(cmd, env=env, cwd=home, check=True, timeout=130)
    subprocess.run([str(home / "native-window")], env=env, cwd=home, check=True, timeout=120)


def gtk_run(home, out, env):
    sys.path.insert(0, str(ROOT / "linux"))
    from collab_overlay import LinuxOverlay, GLib
    import gi
    gi.require_version("WebKit2", "4.1")
    from gi.repository import WebKit2

    assert Path(os.environ["XAUTHORITY"]).resolve().is_relative_to(home)
    assert os.environ["DISPLAY"].startswith(":") and int(os.environ["DISPLAY"][1:]) >= 99
    app = LinuxOverlay()
    app.setup_window()
    app.window.show_all()
    app.webview.load_uri(app.url)

    def pause(ms=80):
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, loop.quit)
        loop.run()

    def read(view, expr):
        result = []
        def done(page, future, *_):
            try:
                result.append(json.loads(page.evaluate_javascript_finish(future).to_string()))
            except Exception as exc:
                result.append(exc)
        view.evaluate_javascript("JSON.stringify(" + expr + ")", -1, None, None, None, done, None)
        for _ in range(300):
            if result:
                if isinstance(result[0], Exception):
                    raise result[0]
                return result[0]
            pause(15)
        raise AssertionError("GTK script timed out")

    def capture(view, name):
        pause(300)
        result = []
        def done(page, future, *_):
            result.append(page.get_snapshot_finish(future))
        view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, done, None)
        for _ in range(200):
            if result:
                surface = result[0]
                surface.write_to_png(str(out / (name + ".png")))
                print("PNG", name, surface.get_width(), surface.get_height())
                return
            pause(40)
        raise AssertionError("GTK snapshot timed out")

    board = None
    for step in journey():
        end = time.monotonic() + 18
        while time.monotonic() < end:
            pause()
            page = app.webview if step["hud"] else (app.workbench and app.workbench.page)
            action = step["action"]
            if action == "window":
                if not app.workbench or not app.workbench.ready:
                    continue
                board = app.workbench
                frame = app._frame()
                assert board.window.get_resizable()
            elif action == "close":
                assert board and board is app.workbench
                board.window.destroy()
                pause()
                assert app.workbench is None and app.window.get_visible() and frame == app._frame()
            elif action in ("narrow", "restore"):
                assert app.workbench is board
                board.window.resize(*((260,620) if action=="narrow" else (900,720)))
            elif not page or page.is_loading() or not read(page, "Boolean(" + step["code"] + ")"):
                continue
            if step["shot"]:
                capture(page, step["shot"])
            print("PASS", step["name"], flush=True)
            break
        else:
            if page:
                print(read(page, "[innerWidth,innerHeight,document.body?.innerText.slice(0,320)]"))
            raise AssertionError(step["name"])
    app.window.hide()


def run(home, out, env):
    sys.path.insert(0, str(ROOT / "src"))
    import owner_fixture
    import fixture
    with contextlib.ExitStack() as stack:
        now = int(time.time())
        data = owner_fixture.Fixture(home, now)
        for fn, pct in (("_load_agy_live_quota", 75), ("_load_codex_live_quota", 54)):
            reading = dict(available=True, quota_5h_remaining_pct=pct, quota_week_remaining_pct=pct-19,
                           captured_at=fixture.iso(now-120), updated_at=fixture.iso(now-120))
            stack.enter_context(patch("collab.overlay.data."+fn, return_value=reading))
        data.start(stack)
        port = data.ports[0].split(":")[-1]
        assert int(port)>1024 and port!="18790"
        os.environ.update(COLLAB_OVERLAY_PORT=port, COLLAB_ROOT=str(data.a.root))
        env.update(COLLAB_OVERLAY_PORT=port, COLLAB_ROOT=str(data.a.root))
        (mac_run if sys.platform=="darwin" else gtk_run)(home, out, env)
        assert data.calls==[] and not data.decisions and not data.errors
        print("PASS no native authentication or model launch")


def main():
    assert __debug__
    os.umask(0o077)
    out = Path(sys.argv[1]).resolve()
    if sys.argv[2:] == ["--xvfb"]:
        home=Path.home().resolve()
        assert home==Path.cwd() and home.name.startswith("collab-window-")
        run(home,out,dict(os.environ))
        return
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="collab-window-") as folder:
        home=Path(folder).resolve()
        env=dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(home), TMPDIR=str(home),
                 PYTHONDONTWRITEBYTECODE="1", COLLAB_PEER_PREVIEW="1", LANG="en_US.UTF-8",
                 COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1")
        if sys.platform=="darwin":
            with patch.dict(os.environ,env):
                run(home, out, env)
            return
        if "TEST_XVFB_BIN" in os.environ:
            extra = Path(os.environ["TEST_XVFB_BIN"]).resolve(strict=True)
            assert ":" not in str(extra) and all((extra / p).is_file() for p in ("Xvfb","xvfb-run"))
            env["PATH"]+=":"+str(extra)
        env.update(XDG_RUNTIME_DIR=str(home),XDG_CONFIG_HOME=str(home/"config"),GDK_BACKEND="x11",
                   WEBKIT_DISABLE_DMABUF_RENDERER="1",LANG="C.UTF-8",GSETTINGS_BACKEND="memory")
        subprocess.run(["xvfb-run","-a","-s","-screen 0 1600x1000x24 -nolisten tcp","dbus-run-session",
                        "--",sys.executable,"-B",str(Path(__file__).resolve()),str(out),"--xvfb"],
                       env=env,cwd=home,timeout=160,check=True)


if __name__=="__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    main()
