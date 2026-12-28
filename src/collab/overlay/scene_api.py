"""仅限本机浮窗的场景操作。文件只由工单、轮次和清单定位，不接受文件路径。"""

from __future__ import annotations

import base64
import io
import json
import re
import secrets
import threading
import time
import zipfile
from pathlib import Path

from collab import decisions, media, plans, projects, registry, schema

MAX_UPLOAD = 8 * 1024**2


class Approvals:
    """每次打开交付签发一次短时确认编号，绑定完整引用；并非跨用户身份认证。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def issue(self, ref: dict) -> str:
        token = secrets.token_urlsafe(24)
        with self.lock:
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            if len(self.pending) >= 256:
                self.pending.pop(next(iter(self.pending)))
            self.pending[token] = (now + 600, ref)
        return token

    def consume(self, ref: dict, token: str) -> None:
        with self.lock:
            item = self.pending.pop(token, None) if isinstance(token, str) else None
        if not item or item[0] <= time.monotonic() or item[1] != ref:
            raise ValueError("确认已过期或交付已变化，请重新打开此轮")


def post(root: Path, body: dict) -> dict:
    allowed = {"from", "to", "subject", "body", "project", "intent", "config_rev", "media_base64"}
    if set(body) - allowed or not isinstance(body.get("project"), str):
        raise ValueError("请选择场景项目，只能提交本轮动作")
    raw = {k: body.get(k) for k in ("from", "to", "subject", "body", "project")}
    call = {}
    imported = None
    if "intent" in body:
        call["intent"] = body["intent"]
    if "media_base64" in body:
        value = body["media_base64"]
        if (not isinstance(body.get("intent"), dict) or body["intent"].get("action") != "media.probe"
                or not isinstance(value, str) or len(value) > 4 * ((MAX_UPLOAD + 2) // 3)):
            raise ValueError("仅探测可导入本地 MP4，浮窗上限 8 MiB")
        try:
            data = base64.b64decode(value, validate=True)
        except ValueError:
            raise ValueError("无法读取本地素材") from None
        if len(data) > MAX_UPLOAD:
            raise ValueError("浮窗导入上限 8 MiB，可通过本机命令行处理 32 MiB 以内的文件")
        imported = {"preview.mp4": data}
    raw.update(v=1, kind="call", visibility="participants", call=call)
    with registry.transaction(root):
        scene = projects.get_project(root, raw["project"]).get("scene")
        if not scene or type(body.get("config_rev")) is not int or body["config_rev"] != scene["config_rev"]:
            raise ValueError("当前场景已更新，请重新打开派单面板")
        msg = schema.post_message(root, raw, imported=imported)
    return {"ok": True, "id": msg["id"], "plan": msg["call"].get("plan")}


def lookup(root: Path, ref: dict) -> tuple[dict, dict]:
    if not decisions.reference(ref):
        raise ValueError("需要指定完整的轮次交付")
    call_id = schema._check_id(ref.get("call_id"))
    msg = schema.find_message(root, call_id)[1]
    run = schema.get_run_record(msg, ref["run_id"])
    if (not run or run.get("status") != "done" or not run.get("managed")
            or not isinstance(run.get("delivery"), dict) or plans.reference(run["delivery"]) != ref):
        raise ValueError("找不到匹配的轮次交付，请刷新")
    return msg, run


def detail(root: Path, ref: dict, approvals: Approvals) -> dict:
    msg, run = lookup(root, ref)
    plan = run.get("plan") or msg["call"]["plan"]
    reviews = schema.list_messages(root, kind="review", project=msg["project"])
    decision = decisions.by_run([msg, *reviews]).get((msg["id"], run["run_id"]))
    result = {"ok": True, "plan": plan, "manifest": run["delivery"], "acked": bool(run.get("acked_at")),
              "decision": None, "verified": None, "integrity": False, "blocked": ""}
    if decision:
        block = decision["review"]
        result["decision"] = {k: block.get(k) for k in ("verdict", "comment", "confirmed_at", "evidence")}
    else:
        result["approval"] = approvals.issue(ref)
    try:
        files = plans.read_delivery(root, msg, run)
        media.check_evidence(plan, files)
        result["integrity"] = True
        if plan["action"] == "video.render":
            result["samples"] = json.loads(files["evidence.json"])["samples"]
            try:
                match = plans.matching_verification(root, msg, run)
                if match:
                    result["verified"], report = match
                    result.update(samples=report["samples"], pictures=report["pictures"],
                                  max_delta_px=report["max_delta_px"])
            except ValueError as exc:
                result["blocked"] = str(exc)
            if not result["verified"] and not result["blocked"]:
                result["blocked"] = "等待本轮的独立复验报告"
        elif plan["action"] == "video.verify":
            report = json.loads(files["verification.json"])
            result["samples"] = report["samples"]
            result["pictures"] = report["pictures"]
            result["max_delta_px"] = report["max_delta_px"]
        else:
            result["streams"] = json.loads(files["probe.json"])["streams"]
    except (ValueError, OSError, KeyError) as exc:
        result["blocked"] = str(exc) if isinstance(exc, ValueError) else "文件缺失，请检查交付"
    return result


def review(root: Path, body: dict, approvals: Approvals) -> dict:
    if (set(body) - {"reference", "verdict", "comment", "confirm", "approval", "played"}
            or body.get("confirm") is not True or not isinstance(body.get("reference"), dict)):
        raise ValueError("请明确确认本轮裁决")
    ref = body["reference"]
    msg, run = lookup(root, ref)
    approvals.consume(ref, body.get("approval"))
    verdict = body.get("verdict")
    raw = {
        "v": 1, "kind": "review", "from": msg["from"], "to": msg["to"], "project": msg["project"],
        "subject": "本轮验收 · " + msg["subject"][:180], "visibility": schema.effective_visibility(msg),
        "review": {"target_id": msg["id"], **decisions.reference(ref), "verdict": verdict,
                   "comment": body.get("comment")},
    }
    saved = schema.post_message(root, raw, owner_decision=True, played=body.get("played") is True)
    return {"ok": True, "id": saved["id"], "run_id": run["run_id"], "verdict": verdict}


def serve_file(handler, root: Path, ref: dict, slot: str) -> None:
    if handler.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
        raise PermissionError("请通过本机浮窗访问交付")
    msg, run = lookup(root, ref)
    files = plans.read_delivery(root, msg, run)
    serve_verified(handler, run["delivery"] if slot == "bundle" else None, files, slot)


def serve_verified(handler, manifest, files, slot):
    """Send only bytes checked by the local or paired job's own verifier."""
    if slot == "bundle":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", plans.encode(manifest))
            for name, payload in files.items():
                archive.writestr(name, payload)
        data = buf.getvalue()
        mime = "application/zip"
    elif slot == "movie" and "preview.mp4" in files:
        data = files["preview.mp4"]
        mime = "video/mp4"
    else:
        raise ValueError("无此交付内容")
    total = len(data)
    left, right = 0, total - 1
    request = handler.headers.get("Range")
    if request:
        match = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", request)
        if match and any(match.groups()):
            start, end = match.groups()
            if start:
                left = int(start)
                if end:
                    right = min(right, int(end))
            else:
                left = max(0, total - int(end))
        else:
            left = total
        if left > right:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
    handler.send_response(206 if request else 200)
    if request:
        handler.send_header("Content-Range", f"bytes {left}-{right}/{total}")
    if slot == "bundle":
        handler.send_header("Content-Disposition", f'attachment; filename="{manifest["delivery_id"]}.zip"')
    handler.send_header("Content-Type", mime)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(right - left + 1))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(data[left:right+1])
