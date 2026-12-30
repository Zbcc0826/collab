"""Disposable demo outside the installed package. Never connects to a live profile.

Run /usr/bin/python3 -I -B tests/workbench/preview.py in a built checkout.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT/"macos/build/Collab Preview.app"


def server_for(overlay, seen):
    class DemoServer(overlay):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            class Handler(self.RequestHandlerClass):
                def do_POST(self):
                    # Only the synthetic mailbox is writable. Legacy dispatch,
                    # configuration changes and scene jobs are disabled.
                    if not urlsplit(self.path).path.startswith("/api/workbench/"):
                        self.close_connection = True
                        return self._send_json(403, {"ok":False,"error":"演示版仅开放工作台内的模拟操作。"})
                    super().do_POST()

                def _send_bytes(self, code, content_type, body, *, etag=None):
                    path = urlsplit(self.path).path
                    if path in ("/", "/index.html", "/workbench", "/workbench.js", "/workbench-messages.js"):
                        page = body.decode()
                        for old, new in (
                            ('class="title">COLLAB<','class="title">演示版<'),
                            ('<strong>Collab</strong>', '<strong>Collab · 演示</strong>'),
                            ('<title>任务工作台 · Collab', '<title>临时演示 · Collab'),
                            (' · Collab 工作台',' · Collab 临时演示'),
                            ('<header id="head">', '<header id="head"><strong>演示</strong>'),
                            ('核对并验证', '模拟确认'),
                            ('请核对本次操作的全部内容。下一步由系统验证身份。','仅限临时样例。模拟确认和执行，不调用真实模型。'),
                            ('等待系统验证','等待模拟确认'),
                            ('请在系统窗口核对内容并验证身份。完成前不会提交。','仅处理临时样例，不进行系统鉴权。'),
                            ('系统验证已完成','模拟确认完成'),
                            ('CLI · 可能消耗订阅额度','模拟执行 · 不消耗额度'),
                        ):
                            page = page.replace(old,new)
                        body = page.encode()
                    super()._send_bytes(code,content_type,body,etag=etag)
                    if code == 200 and path in ("/api/messages","/api/summary"):
                        seen.set()

            self.RequestHandlerClass = Handler

    return DemoServer


def start(home, stack, port, seen):
    sys.path[:0] = [str(ROOT/"src"), str(ROOT/"tests/workbench")]
    from collab import owner_actions, owner_runner, peer_checks, peer_project
    from collab.overlay.server import OverlayServer
    import owner_fixture

    class Demo(owner_fixture.Fixture):
        def run(self,root,project,agent,action,mode,body,bundle,cancelled):
            if root not in (self.a.root,self.b.root) or cancelled():
                raise owner_runner.Cancelled()
            self.calls.append(mode)
            if bundle:
                task=peer_project.parse(bundle)
                if not (task["writable"] == ["search.py"] and set(task["tests"]) == {"test_search.py"}):
                    raise owner_runner.Reject("仅支持合成查找样例。")
                changes={"search.py":"def position(text, term):\n    return text.lower().find(term.lower())\n"}
                tests=peer_checks.run(bundle,changes,cancelled)
                return dict(answer="模拟交付。已修改查找规则，测试结果来自隔离副本。",
                            changes=changes,results=tests)
            return dict(answer="这是合成回信。"+agent+" 已收到这条"+("提问" if mode=="question" else "任务")+
                        "，没有调用模型或执行外部操作。",changes=None,results=[])

    original=owner_actions.prepare
    def prepare(*args,**kwargs):
        proposal=original(*args,**kwargs)
        return dict(proposal,title="演示 · "+proposal["title"],text=proposal["text"].replace(
            "仅调用一次已配置的 CLI，可能消耗订阅额度。禁止付费 API。","假执行器，不调用模型，不消耗额度。",1))

    stack.enter_context(patch.object(owner_actions,"prepare",prepare))
    demo=Demo(home,int(time.time()))
    demo.start(stack,freeze=False,port=port,server_type=server_for(OverlayServer,seen),checks=peer_checks.run)
    return demo


def native(demo, gui, seen, smoke):
    root=demo.a.root
    env={**os.environ,**gui,"COLLAB_PEER_PREVIEW":"1","COLLAB_ROOT":str(root),
         "COLLAB_OVERLAY_PORT":demo.ports[0].rsplit(":",1)[-1]}
    if sys.platform=="darwin":
        target=root/"macos/build"/APP.name
        shutil.copytree(APP,target)
        program=[str(target/"Contents/MacOS/CollabOverlay")]
    else:
        program=["/usr/bin/python3","-I","-B",str(ROOT/"linux/collab_overlay.py")]
    with subprocess.Popen(program,env=env,cwd=root) as shell:
        try:
            end=time.monotonic()+25
            while not seen.wait(.25):
                if shell.poll() is not None or time.monotonic()>=end:
                    raise RuntimeError("临时浮窗未能加载样例。请检查系统环境和端口。")
            print("PASS native shell loaded disposable HUD",flush=True)
            if not smoke:
                shell.wait()
        finally:
            if shell.poll() is None:
                shell.terminate()
                shell.wait(timeout=10)


def main():
    if not __debug__ or not (sys.platform=="darwin" or sys.platform.startswith("linux")):
        raise SystemExit("Needs macOS or Linux and enabled assertions")
    parser=argparse.ArgumentParser(description="仅临时数据的本机演示，退出后不保留。")
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--pipe",action="store_true",help="headless UI check over a private test pipe")
    mode.add_argument("--smoke",action="store_true",help="start the native HUD, check the initial load and exit")
    opt=parser.parse_args()
    port=0
    if not opt.pipe and sys.platform=="darwin":
        with (APP/"Contents/Info.plist").open("rb") as stream:
            info=plistlib.load(stream)
        port=info["CollabPreviewPort"]
        if info["CFBundleIdentifier"]!="io.github.collab.overlay.preview" or port==18790 or not 1024<=port<=65535:
            raise SystemExit("需要专用预览应用和独立端口。")
    gui={k:os.environ[k] for k in ("DISPLAY","XAUTHORITY","WAYLAND_DISPLAY","XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS","GDK_BACKEND","WEBKIT_DISABLE_DMABUF_RENDERER") if k in os.environ}
    os.umask(0o077)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM,stop)
    if hasattr(signal,"SIGHUP"):
        signal.signal(signal.SIGHUP,stop)
    with tempfile.TemporaryDirectory(prefix="collab-sample-") as tmp, contextlib.ExitStack() as stack:
        home=Path(tmp).resolve()
        os.environ.clear()
        os.environ.update(HOME=str(home),TMPDIR=str(home),PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                          LANG="en_US.UTF-8" if sys.platform=="darwin" else "C.UTF-8",
                          PYTHONDONTWRITEBYTECODE="1",COLLAB_CODEX_PROBE="0",COLLAB_AGY_LIVE_QUOTA_DISABLE="1")
        tempfile.tempdir=str(home)
        seen=threading.Event()
        demo=start(home,stack,port,seen)
        if opt.pipe:
            print(json.dumps(demo.describe()),flush=True)
            for line in sys.stdin:
                if line.strip()!="report":
                    raise ValueError("Only a status report is available")
                print(json.dumps(demo.command("report")),flush=True)
        else:
            print("Collab 2.0 临时演示。仅使用合成数据、模拟身份确认与假执行器。退出后清空。",flush=True)
            print("本机工作台",demo.ports[0]+"/workbench","  合成对端",demo.ports[1]+"/workbench",flush=True)
            print("从演示版托盘菜单退出，或在此窗口按 Ctrl+C。",flush=True)
            native(demo,gui,seen,opt.smoke)
        if demo.errors:
            raise RuntimeError("Synthetic routing problem")


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
