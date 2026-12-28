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
from gi.repository import Gtk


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


def main():
    item = json.loads(sys.stdin.buffer.read(16384))
    rid = item["id"]
    if not re.fullmatch("permit_[a-f0-9]{32}", rid) or item["expires"] <= time.time():
        return
    dialog = Gtk.MessageDialog(flags=Gtk.DialogFlags.MODAL, message_type=Gtk.MessageType.QUESTION,
                               buttons=Gtk.ButtonsType.NONE, text=item["title"])
    dialog.set_title("Collab · 设备授权")
    dialog.set_keep_above(True)
    dialog.format_secondary_text(item["body"] + "\n\n允许时由系统验证身份。Collab 不读取密码，不执行管理员命令。")
    dialog.add_button("稍后", Gtk.ResponseType.CANCEL)
    dialog.add_button("拒绝", Gtk.ResponseType.REJECT)
    dialog.add_button("验证并允许", Gtk.ResponseType.ACCEPT)
    dialog.set_default_response(Gtk.ResponseType.CANCEL)
    dialog.connect("map-event", lambda *_: print("shown", flush=True))
    dialog.present()
    response = dialog.run()
    dialog.destroy()
    while Gtk.events_pending():
        Gtk.main_iteration_do(False)
    if response == Gtk.ResponseType.REJECT:
        print("denied", rid, flush=True)
    elif (response == Gtk.ResponseType.ACCEPT and time.time() < item["expires"]
          and authenticate() and time.time() < item["expires"]):
        print("approved", rid, flush=True)


if __name__ == "__main__":
    main()
