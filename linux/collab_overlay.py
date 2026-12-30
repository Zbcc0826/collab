#!/usr/bin/env python3
"""Linux 桌面浮层：无边框、置顶的 WebKit 窗口，对应 macOS 的 CollabOverlay.app。"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2

# 展开窗口默认尺寸，与 macOS 浮层一致
TITLE = "Collab 2.0 · 跨设备预览" if os.environ.get("COLLAB_PEER_PREVIEW") == "1" else "Collab 协作台浮层"
EXPANDED_W = 430
EXPANDED_H = 620
# 收起后的胶囊尺寸
PILL_W = 310
PILL_H = 48
# 收起状态下展开用量面板时的窗口尺寸
QUOTA_W = 380
QUOTA_H = 470
# 屏幕边距
SCREEN_MARGIN = 18


def _env_root() -> Path:
    """协作根目录：优先 COLLAB_ROOT，否则落到本机默认安装位置。"""
    raw = (os.environ.get("COLLAB_ROOT") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.home() / "collab"


def _env_port() -> int:
    """浮层 HTTP 端口。"""
    raw = (os.environ.get("COLLAB_OVERLAY_PORT") or "").strip()
    return int(raw) if raw else 18790


def _cmdline(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def _workbench_target(message):
    """Only transport a validated route. No generic URL or JavaScript command."""
    if (not isinstance(message, dict) or set(message) != {"type", "view", "project", "agent"}
            or message["type"] != "openWorkbench" or message["view"] not in ("tasks", "trees", "messages")
            or not isinstance(message["project"], str) or not isinstance(message["agent"], str)
            or (message["project"] and not re.fullmatch("[a-z][a-z0-9-]{0,31}", message["project"]))
            or (message["agent"] and not re.fullmatch("[a-z][a-z0-9_-]{1,31}", message["agent"]))):
        return None
    return {key: message[key] for key in ("view", "project", "agent")}


def _select_script(target):
    # A document may finish loading while its module is still preparing data.
    # A newer selection supersedes this timer without reloading a draft.
    return """(() => {
        const route = %s;
        const token = {};
        window.__collabPendingOpen = token;
        let attempts = 60;
        function open() {
            if (window.__collabPendingOpen !== token) return;
            if (typeof window.__collabOpen === "function") {
                delete window.__collabPendingOpen;
                window.__collabOpen(route);
            } else if (--attempts) {
                setTimeout(open, 100);
            } else {
                delete window.__collabPendingOpen;
            }
        }
        open();
    })()""" % json.dumps(target, ensure_ascii=True, separators=(",", ":"))


class WorkbenchWindow:
    """A normal GTK toplevel with its own WebView and no HUD message handler."""

    def __init__(self, owner, target):
        self.owner = owner
        self.url = f"http://127.0.0.1:{owner.port}/workbench?" + urlencode(target)
        self.ready = self.focused = False
        self.needs_load = True
        self.pending = None
        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_title("Collab · 工作台")
        self.window.set_keep_above(False)
        self.window.set_resizable(True)
        self.window.set_size_request(260, 420)
        area = owner._monitor_geo()
        width = min(1260, max(260, area.width - 32))
        height = min(800, max(420, area.height - 64))
        self.window.set_default_size(width, height)
        self.window.move(area.x + max(0, (area.width - width) // 2),
                         area.y + max(0, (area.height - height - 32) // 2))
        self.window.connect("destroy", self._closed)
        self.window.connect("focus-in-event", self._focus, True)
        self.window.connect("focus-out-event", self._focus, False)
        self.page = WebKit2.WebView.new_with_context(owner.webview.get_context())
        self.page.get_settings().set_enable_developer_extras(False)
        self.page.connect("decide-policy", self._policy)
        self.page.connect("load-changed", self._changed)
        self.page.connect("load-failed", self._failed)
        self.page.connect("web-process-terminated", self._failed)
        self.page.connect("run-file-chooser", self._deny_picker)
        self.page.connect("permission-request", self._deny_permission)
        self.window.add(self.page)

    def present(self, target=None):
        if target is not None:
            self.pending = target
        if self.needs_load:
            self.needs_load = False
            self.page.load_uri(self.url)
        self._focus(None, None, True)
        self.window.show_all()
        self.window.deiconify()
        self.window.present()
        self._send_pending()

    def _focus(self, _window, _event, focused):
        if self.owner.workbench is self:
            self.focused = focused
            self.owner._apply_level()
        return False

    def _closed(self, _window):
        if self.owner.workbench is self:
            self.owner.workbench = None
            self.pending = None
            self.owner._apply_level()
            if self.owner.window.get_visible():
                self.owner.window.present()

    def _deny_picker(self, _page, request):
        request.cancel()
        return True

    def _deny_permission(self, _page, request):
        request.deny()
        return True

    def _policy(self, _page, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            request = decision.get_navigation_action().get_request()
            if request.get_uri() == self.url and request.get_http_method() == "GET":
                return False
        elif kind == WebKit2.PolicyDecisionType.RESPONSE:
            response = decision.get_response()
            if (response.get_uri() == self.url and response.get_status_code() == 200
                    and response.get_mime_type() == "text/html"):
                return False
            if not self.ready:
                self._failed()
        decision.ignore()
        return True

    def _failed(self, *_args):
        if self.owner.workbench is self:
            self.needs_load = True
            self.ready = False
            self.window.set_title("工作台未加载，请从浮层重新打开")
        return True

    def _changed(self, page, event):
        if (self.owner.workbench is self and event == WebKit2.LoadEvent.FINISHED
                and not self.needs_load and page.get_uri() == self.url):
            self.ready = True
            self.window.set_title("Collab · 工作台")
            self._send_pending()

    def _send_pending(self):
        if self.ready and self.pending and self.page.get_uri() == self.url:
            target, self.pending = self.pending, None
            self.page.run_javascript(_select_script(target), None, None, None)


class LinuxOverlay:
    """Linux 置顶浮层窗口与托盘。"""

    def __init__(self) -> None:
        self.root = _env_root()
        self.port = _env_port()
        self.url = f"http://127.0.0.1:{self.port}/?desktop=1"
        self.always_on_top = True
        self.collapsed = False
        self.quota_open = False
        self.quota_grow_up = False
        self.quota_grow_right = False
        self.expanded_w = EXPANDED_W
        self.expanded_h = EXPANDED_H
        self.opacity = 0.96
        self.lock_fd = -1
        self.pid_path = self.root / ".collab_overlay_app.pid"
        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.webview = (WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
                        if os.environ.get("COLLAB_PEER_PREVIEW") == "1" else WebKit2.WebView())
        self.status_icon = None
        self.workbench = None
        self._drag_origin = None
        self._can_drag = False
        self._title_frames = None
        self._quota_frames = None

    def acquire_lock(self) -> bool:
        """单实例锁。已有浮层时通知旧进程现身并退出。"""
        lock_path = self.root / ".collab_overlay_app.lock"
        self.lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                old_pid = int(self.pid_path.read_text(encoding="utf-8").strip() or "0")
            except (OSError, ValueError):
                old_pid = 0
            if (old_pid > 1 and b"collab_overlay.py" in _cmdline(old_pid)
                    and str(self.root).encode() in _cmdline(old_pid)):
                try:
                    os.kill(old_pid, signal.SIGUSR1)
                except OSError:
                    pass
            return False
        self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
        return True

    def ensure_backend(self) -> None:
        """确认本机 HUD HTTP 服务可用；未启动时拉起 overlay serve。"""
        if self._backend_alive():
            return
        collab_bin = self.root / "bin" / "collab"
        log_path = self.root / ".collab_overlay.log"
        env = os.environ.copy()
        env["COLLAB_ROOT"] = str(self.root)
        with open(log_path, "a", encoding="utf-8") as log_fh:
            subprocess.Popen(
                [str(collab_bin), "overlay", "serve", "--root", str(self.root), "--port", str(self.port)],
                cwd=str(self.root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
            )
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if self._backend_alive():
                return
            time.sleep(0.1)
        raise RuntimeError(f"浮层 HTTP 服务未能在 {self.port} 就绪")

    def _backend_alive(self) -> bool:
        """探测本机 HUD 健康检查。"""
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/health",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            workspace = str(data.get("workspace") or "")
            return bool(data.get("ok")) and Path(workspace).resolve() == self.root
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            return False

    def setup_window(self) -> None:
        """创建无边框、透明、置顶窗口。"""
        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.window.set_visual(visual)
        self.window.set_title(TITLE)
        self.window.set_decorated(False)
        self.window.set_keep_above(True)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_accept_focus(True)
        # XFCE 对 UTILITY 窗口经常不落实 ABOVE，改用普通窗口才能真正压在其他窗口上面
        self.window.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        self.window.set_app_paintable(True)
        self.window.stick()
        self.window.set_opacity(self.opacity)
        self.window.connect("destroy", self._on_destroy)
        self.window.connect("draw", self._on_draw)
        self.window.connect("screen-changed", self._on_screen_changed)

        settings = self.webview.get_settings()
        settings.set_enable_developer_extras(False)
        self.webview.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        manager = self.webview.get_user_content_manager()
        manager.register_script_message_handler("collabMac")
        manager.connect("script-message-received::collabMac", self._on_js_message)
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("button-press-event", self._on_press)
        self.webview.connect("button-release-event", self._reset_drag)
        self.webview.connect("motion-notify-event", self._on_motion)
        self.window.connect("focus-out-event", self._reset_drag)
        self.webview.connect("decide-policy", self._on_policy)
        self.webview.get_context().connect("download-started", self._on_download)
        self.window.add(self.webview)

        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        # 小屏幕先扣除桌面面板和边距，首次显示与双击还原使用同一范围。
        geo = monitor.get_workarea()
        self.expanded_w = min(self.expanded_w, geo.width - 16)
        self.expanded_h = min(self.expanded_h, geo.height - 16)
        self.window.set_default_size(self.expanded_w, self.expanded_h)
        x = geo.x + geo.width - self.expanded_w - SCREEN_MARGIN
        if os.environ.get("COLLAB_PEER_PREVIEW") == "1":
            x = geo.x + SCREEN_MARGIN
        y = geo.y + geo.height - self.expanded_h - SCREEN_MARGIN - 36
        self.window.move(max(geo.x + 8, x), max(geo.y + 8, y))

    def setup_tray(self) -> None:
        """XFCE 托盘：显示/隐藏、折叠、置顶、退出。"""
        self.status_icon = Gtk.StatusIcon()
        self.status_icon.set_from_icon_name("user-available")
        self.status_icon.set_tooltip_text(TITLE)
        self.status_icon.set_visible(True)
        self.status_icon.connect("activate", lambda *_: self.toggle_visible())
        self.status_icon.connect("popup-menu", self._on_tray_menu)

    def show(self) -> None:
        """显示浮层并加载桌面模式页面。"""
        self.window.show_all()
        self.webview.load_uri(self.url)
        self.window.present()
        self._force_above()
        # 映射完成后再抬一次，避免 XFCE 在首次 map 时丢掉置顶
        GLib.timeout_add(250, self._force_above)
        GLib.timeout_add(800, self._force_above)

    def toggle_visible(self) -> None:
        """托盘单击切换显示。"""
        if self.window.get_visible():
            self.window.hide()
        else:
            self.window.show_all()
            self.window.present()

    def _on_tray_menu(self, _icon, button, activate_time) -> None:
        menu = Gtk.Menu()
        show_item = Gtk.MenuItem(label="隐藏浮层" if self.window.get_visible() else "显示浮层")
        show_item.connect("activate", lambda *_: self.toggle_visible())
        collapse_item = Gtk.MenuItem(label="展开群聊浮层" if self.collapsed else "折叠为悬浮胶囊")
        collapse_item.connect("activate", lambda *_: self.toggle_collapse())
        top_item = Gtk.CheckMenuItem(label="始终置顶")
        top_item.set_active(self.always_on_top)
        top_item.connect("toggled", self._on_toggle_top)
        snap_item = Gtk.MenuItem(label="停靠到右下角")
        snap_item.connect("activate", lambda *_: self.snap_bottom_right())
        reload_item = Gtk.MenuItem(label="重新加载")
        reload_item.connect("activate", lambda *_: self.webview.load_uri(self.url))
        quit_item = Gtk.MenuItem(label="退出协作台浮层")
        quit_item.connect("activate", lambda *_: Gtk.main_quit())
        for item in (show_item, collapse_item, top_item, snap_item, reload_item, quit_item):
            menu.append(item)
        menu.show_all()
        menu.popup(None, None, None, None, button, activate_time)

    def _on_toggle_top(self, item: Gtk.CheckMenuItem) -> None:
        self.always_on_top = bool(item.get_active())
        self._apply_level()

    def _apply_level(self):
        self.window.set_keep_above(self.always_on_top and not (self.workbench and self.workbench.focused))

    def _on_screen_changed(self, widget, _old_screen) -> None:
        visual = widget.get_screen().get_rgba_visual()
        if visual is not None:
            widget.set_visual(visual)

    def _on_draw(self, widget, cr) -> bool:
        """清成全透明，只留下页面自己的圆角 HUD。"""
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(1)  # cairo.OPERATOR_SOURCE
        cr.paint()
        return False

    def _on_destroy(self, *_args) -> None:
        Gtk.main_quit()

    def _is_archive(self, url):
        uri = urlsplit(url)
        return (uri.scheme == "http" and uri.netloc == f"127.0.0.1:{self.port}"
                and uri.path in ("/api/scene-file", "/api/peer-file"))

    def _on_download(self, _context, download):
        if download.get_web_view() != self.webview or not self._is_archive(download.get_request().get_uri()):
            download.cancel()
            return
        download.set_allow_overwrite(False)
        download.connect("decide-destination", self._save_archive)

    def _save_archive(self, download, name):
        response = download.get_response()
        if (not response or not self._is_archive(response.get_uri())
                or response.get_mime_type() != "application/zip"
                or not re.fullmatch(r"dlv_[0-9a-f]{32}\.zip", name or "")):
            download.cancel()
            return True
        dialog = Gtk.FileChooserDialog(title="保存本轮交付包", transient_for=self.window,
                                       action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "保存", Gtk.ResponseType.ACCEPT)
        dialog.set_current_name(name)
        dialog.set_modal(True)
        try:
            while dialog.run() == Gtk.ResponseType.ACCEPT:
                path = dialog.get_filename()
                if path and path.lower().endswith(".zip") and not os.path.lexists(path):
                    download.set_destination(Path(path).absolute().as_uri())
                    return True
                dialog.set_title("请使用未占用的 .zip 文件名")
            download.cancel()
            return True
        finally:
            dialog.destroy()

    def _on_policy(self, _view, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            action = decision.get_navigation_action()
            url = action.get_request().get_uri()
            if self._is_archive(url) and action.is_user_gesture():
                decision.download()
                return True
            uri = urlsplit(url)
            if (uri.scheme != "http" or uri.netloc != f"127.0.0.1:{self.port}"
                    or uri.path not in ("/", "/index.html")):
                decision.ignore()
                return True
        return False

    def _on_load_changed(self, _view, event) -> None:
        if event == WebKit2.LoadEvent.FINISHED:
            self.close_quota_panel()
            self._sync_collapsed()

    def _on_js_message(self, _manager, js_result) -> None:
        """处理页面发来的 collabMac 消息。"""
        try:
            payload = json.loads(js_result.get_js_value().to_json(0))
        except (TypeError, ValueError, AttributeError):
            return
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if kind == "openWorkbench":
            target = _workbench_target(payload)
            if (not target or _manager != self.webview.get_user_content_manager()
                    or self.webview.get_uri() != self.url):
                return
            if self.workbench is None:
                self.workbench = WorkbenchWindow(self, target)
                self.workbench.present()
            else:
                self.workbench.present(target)
        elif kind == "startDrag":
            # WebKit 在按下时就通知可拖动区域。立即交给窗口管理器会吞掉
            # mouseup，页面收不到完整的双击。等超过 GTK 阈值才开始移动。
            self._can_drag = self._drag_origin is not None
        elif kind == "toggleCollapse":
            self.toggle_collapse()
        elif kind == "quotaPanel":
            if payload.get("open"):
                self.open_quota_panel()
            else:
                self.close_quota_panel()
        elif kind == "hide":
            self.window.hide()
        elif kind == "setOpacity":
            try:
                self.opacity = min(1.0, max(0.35, float(payload.get("value"))))
            except (TypeError, ValueError):
                return
            self.window.set_opacity(self.opacity)

    def _on_press(self, _widget, event) -> bool:
        # 原点和后续位移使用同一套 GTK 坐标，兼容页面缩放。
        self._drag_origin = (int(event.x), int(event.y)) if event.button == 1 else None
        self._can_drag = False
        return False

    def _reset_drag(self, _widget, _event) -> bool:
        self._drag_origin = None
        return False

    def _on_motion(self, view, event) -> bool:
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self._drag_origin = None
        if not self._can_drag or self._drag_origin is None:
            return False
        if not view.drag_check_threshold(*self._drag_origin, int(event.x), int(event.y)):
            return False
        self._drag_origin = None
        self._begin_drag(event)
        return True

    def _begin_drag(self, event) -> None:
        """使用原始指针事件的屏幕坐标和时间戳开始拖动。"""
        self.window.begin_move_drag(1, int(event.x_root), int(event.y_root), event.time)

    def _monitor_geo(self):
        display = self.window.get_display()
        gdk_win = self.window.get_window()
        monitor = display.get_monitor_at_window(gdk_win) if gdk_win is not None else None
        if monitor is None:
            monitor = display.get_primary_monitor() or display.get_monitor(0)
        return monitor.get_workarea()

    def _frame(self):
        return (*self.window.get_position(), *self.window.get_size())

    def _set_frame(self, x: int, y: int, w: int, h: int, *, margin=8):
        geo = self._monitor_geo()
        x = max(geo.x + margin, min(x, geo.x + geo.width - w - margin))
        y = max(geo.y + margin, min(y, geo.y + geo.height - h - margin))
        self.window.resize(w, h)
        self.window.move(x, y)
        return x, y, w, h

    def _switch_frame(self, current, target, previous):
        # 小屏展开时可能上下等距。窗口没被移动或缩放时，精确回到上次的位置，
        # 包括手动贴边的胶囊。实际位置已改变则按当前位置重新计算。
        if previous and current == previous[1]:
            return self._set_frame(*previous[0][:2], *target[2:], margin=0)
        return self._set_frame(*target)

    def toggle_collapse(self) -> None:
        """双击标题：展开窗口与胶囊互相切换。"""
        current = self.close_quota_panel() or self._frame()
        x, y, w, h = current
        geo = self._monitor_geo()
        if not self.collapsed:
            self.expanded_w, self.expanded_h = w, h
            self.collapsed = True
            near_right = (geo.x + geo.width - (x + w)) <= (x - geo.x)
            near_top = (y - geo.y) <= (geo.y + geo.height - (y + h))
            nx = x + w - PILL_W if near_right else x
            ny = y if near_top else y + h - PILL_H
            nw, nh = PILL_W, PILL_H
        else:
            self.collapsed = False
            nw = min(max(self.expanded_w, 360), geo.width - 16)
            nh = min(max(self.expanded_h, 420), geo.height - 16)
            grow_right = (x + w / 2) < (geo.x + geo.width / 2)
            grow_up = (y + h / 2) >= (geo.y + geo.height / 2)
            nx = x if grow_right else x + w - nw
            ny = y + h - nh if grow_up else y
        target = self._switch_frame(current, (nx, ny, nw, nh), self._title_frames)
        self._title_frames = current, target
        self._sync_collapsed()

    def open_quota_panel(self) -> None:
        """收起状态下点头像：窗口向空间更大的一侧长出用量面板。"""
        if not self.collapsed or self.quota_open:
            return
        current = self._frame()
        x, y, w, h = current
        geo = self._monitor_geo()
        nw = min(max(QUOTA_W, w), geo.width - 16)
        nh = min(QUOTA_H, geo.height - 16)
        self.quota_grow_right = (x + w / 2) < (geo.x + geo.width / 2)
        self.quota_grow_up = (y + h / 2) >= (geo.y + geo.height / 2)
        nx = x if self.quota_grow_right else x + w - nw
        ny = y + h - nh if self.quota_grow_up else y
        self.quota_open = True
        js = (
            "window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('open', %s, %s);"
            % ("true" if self.quota_grow_up else "false", "true" if self.quota_grow_right else "false")
        )
        self.webview.run_javascript(js, None, None, None)
        self._quota_frames = current, self._set_frame(nx, ny, nw, nh)

    def close_quota_panel(self):
        """关闭用量面板并缩回胶囊。"""
        if not self.quota_open:
            return
        self.quota_open = False
        current = self._frame()
        x, y, w, h = current
        nx = x if self.quota_grow_right else x + w - PILL_W
        ny = y + h - PILL_H if self.quota_grow_up else y
        self.webview.run_javascript(
            "window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('closing');",
            None, None, None,
        )
        pill = self._switch_frame(current, (nx, ny, PILL_W, PILL_H), self._quota_frames)
        self._quota_frames = None
        self.webview.run_javascript(
            "window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('closed');",
            None, None, None,
        )

        # GTK 的窗口尺寸异步更新。紧接着双击标题时使用已请求的胶囊尺寸。
        return pill

    def snap_bottom_right(self) -> None:
        """把当前窗口停靠到屏幕右下角。"""
        geo = self._monitor_geo()
        w, h = self.window.get_size()
        self._set_frame(
            geo.x + geo.width - w - SCREEN_MARGIN,
            geo.y + geo.height - h - SCREEN_MARGIN - 36,
            w,
            h,
        )
        self.window.present()

    def _sync_collapsed(self) -> None:
        flag = "true" if self.collapsed else "false"
        self.webview.run_javascript(
            f"window.__collabSetCollapsed && window.__collabSetCollapsed({flag});",
            None, None, None,
        )

    def _force_above(self) -> bool:
        """确保浮层保持置顶。"""
        if self.always_on_top and not (self.workbench and self.workbench.focused):
            self.window.set_keep_above(True)
            gdk_win = self.window.get_window()
            if gdk_win is not None:
                gdk_win.raise_()
        return False

    def raise_window(self) -> None:
        """再次启动时把已有浮层提到前面。"""
        self.window.show_all()
        self.window.present()
        self._force_above()


def main() -> int:
    overlay = LinuxOverlay()
    if not overlay.acquire_lock():
        return 0
    overlay.ensure_backend()
    overlay.setup_window()
    overlay.setup_tray()
    overlay.show()

    def _raise(_signum, _frame) -> None:
        GLib.idle_add(overlay.raise_window)

    signal.signal(signal.SIGUSR1, _raise)
    signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())
    Gtk.main()
    try:
        overlay.pid_path.unlink(missing_ok=True)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
