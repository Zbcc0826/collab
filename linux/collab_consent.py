"""Native desktop prompt. Check a fresh polkit authorization, never execute a privileged program."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk


def authenticate():
    action = "org.freedesktop.policykit.exec"
    # Never accept "yes", cached authorizations or a missing authorization policy.
    policy = subprocess.run(["/usr/bin/pkaction", "--action-id", action, "--verbose"],
                            env=dict(os.environ, LC_ALL="C"), capture_output=True, text=True, timeout=5, check=True)
    rules = re.findall(r"implicit (?:any|inactive|active):\s+(\w+)", policy.stdout)
    if len(rules) != 3 or any(rule not in ("auth_admin", "auth_self") for rule in rules):
        return False
    tick = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    command = ["/usr/bin/pkcheck", "--action-id", action, "--process",
               f"{os.getpid()},{tick},{os.getuid()}"]
    # A silent success would not be evidence of anybody being present.
    if subprocess.run(command, timeout=5).returncode != 1:
        return False
    return subprocess.run(command + ["--allow-user-interaction"], timeout=120).returncode == 0


WIRE_LIMIT = 96 * 1024
UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _request(raw, now):
    """Bound the decoded text as well as its JSON encoding. Never show a prefix."""
    if len(raw) > WIRE_LIMIT:
        return None
    try:
        item = json.loads(raw.decode("utf-8"))
        if (not isinstance(item, dict) or not re.fullmatch("permit_[a-f0-9]{32}", item["id"])
                or type(item["expires"]) is not int or item["expires"] <= now
                or not isinstance(item["title"], str) or not isinstance(item["body"], str)
                or type(item.get("review", False)) is not bool):
            return None
        if not item.get("review"):
            return item if len(raw) < 16384 else None
        for key, limit in (("title", 256), ("body", 14 * 1024)):
            text = item[key]
            if not text.strip() or len(text.encode("utf-8")) > limit or UNSAFE.search(text):
                return None
        return item
    except (TypeError, ValueError, KeyError, RecursionError):
        return None


def _buttons(dialog):
    dialog.add_button("稍后", Gtk.ResponseType.CANCEL)
    dialog.add_button("拒绝", Gtk.ResponseType.REJECT)
    allow = dialog.add_button("验证并允许", Gtk.ResponseType.ACCEPT)
    dialog.set_default_response(Gtk.ResponseType.CANCEL)
    dialog.set_keep_above(True)
    return allow


def _run_dialog(dialog):
    try:
        dialog.show_all()
        dialog.present()
        return dialog.run()
    finally:
        dialog.destroy()
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)


def _legacy_dialog(item):
    dialog = Gtk.MessageDialog(flags=Gtk.DialogFlags.MODAL, message_type=Gtk.MessageType.QUESTION,
                               buttons=Gtk.ButtonsType.NONE, text=item["title"])
    dialog.set_title("Collab · 设备授权")
    dialog.format_secondary_text(item["body"] + "\n\n允许时由系统验证身份。Collab 不读取密码，不执行管理员命令。")
    _buttons(dialog)
    dialog.connect("map-event", lambda *_: print("shown", flush=True))
    return _run_dialog(dialog)


def _at_end(view):
    """Require actual text layout. A newly created adjustment can have range zero."""
    if not view.get_mapped():
        return False
    visible = view.get_visible_rect()
    end = view.get_iter_location(view.get_buffer().get_end_iter())
    return (visible.height >= 64 and visible.width > 100 and end.height > 0
            and visible.y + visible.height + 2 >= end.y + end.height)


def _review_dialog(item):
    display = Gdk.Display.get_default()
    monitor = (display.get_primary_monitor() or display.get_monitor(0)) if display else None
    if monitor is None:
        return Gtk.ResponseType.CANCEL
    area = monitor.get_workarea()
    width, height = min(648, area.width - 32), min(592, area.height - 64)
    if width < 260 or height < 300:
        return Gtk.ResponseType.CANCEL
    dialog = Gtk.Dialog(title="Collab · 核对消息", flags=Gtk.DialogFlags.MODAL, use_header_bar=0)
    dialog.set_default_size(width, height)
    dialog.move(area.x + (area.width - width) // 2, area.y + (area.height - height - 32) // 2)
    box = dialog.get_content_area()
    box.set_border_width(16)
    box.set_spacing(12)
    header = Gtk.Label(label="请核对目标、正文和权限。滚动到末尾后可验证身份。")
    header.set_xalign(0)
    header.set_line_wrap(True)
    header.set_max_width_chars(36 if width >= 480 else 16)
    box.pack_start(header, False, False, 0)
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    view = Gtk.TextView()
    view.set_editable(False)
    view.set_cursor_visible(False)
    view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    view.set_left_margin(8)
    view.set_right_margin(8)
    view.set_pixels_above_lines(2)
    view.set_pixels_below_lines(2)
    accessible = view.get_accessible()
    if accessible is not None:
        accessible.set_name("消息目标、权限与完整正文")
    text = item["title"] + "\n\n" + item["body"]
    view.get_buffer().set_text(text)
    view.get_buffer().place_cursor(view.get_buffer().get_start_iter())
    scroll.add(view)
    box.pack_start(scroll, True, True, 0)
    if width < 380:
        dialog.get_action_area().set_orientation(Gtk.Orientation.VERTICAL)
    allow = _buttons(dialog)
    allow.set_sensitive(False)
    shown = clicked = False

    def update(*_):
        allow.set_sensitive(shown and _at_end(view))

    def mapped(*_):
        nonlocal shown
        if (not shown and dialog.get_mapped() and view.get_mapped()
                and view.get_visible_rect().height >= 64 and view.get_visible_rect().width > 100):
            shown = True
            print("shown", flush=True)
        update()
        return False

    def confirm(*_):
        nonlocal clicked
        clicked = shown and _at_end(view)

    dialog.connect("map-event", mapped)
    view.connect("size-allocate", mapped)
    scroll.get_vadjustment().connect("value-changed", update)
    scroll.get_vadjustment().connect("changed", update)
    allow.connect("clicked", confirm)
    response = _run_dialog(dialog)
    if not shown or (response == Gtk.ResponseType.ACCEPT and not clicked):
        return Gtk.ResponseType.CANCEL
    return response


def main():
    item = _request(sys.stdin.buffer.read(WIRE_LIMIT + 1), time.time())
    if not item:
        return
    rid = item["id"]
    response = _review_dialog(item) if item.get("review") else _legacy_dialog(item)
    if response == Gtk.ResponseType.REJECT:
        print("denied", rid, flush=True)
    elif (response == Gtk.ResponseType.ACCEPT and time.time() < item["expires"]
          and authenticate() and time.time() < item["expires"]):
        print("approved", rid, flush=True)


if __name__ == "__main__":
    main()
