"""Read-only overlay. Pairing credentials, routes, file paths and generic commands stay out of HTTP."""
from __future__ import annotations

import sqlite3

from collab.peer_model import CURSOR, challenge, exact, require
from collab.peer_store import REF, Store, enabled
from collab.overlay import scene_api


def summary(root):
    if enabled(root):
        try:
            store = Store(root)
            store.active()
            return {"peer_project": store.node["project"], "peer_attention": store.attention()}
        except (ValueError, OSError, sqlite3.Error):
            pass
    return {}


def project(root):
    return summary(root).get("peer_project")


def _open(root, project_id):
    require(enabled(root), "本机未开启跨设备协作")
    store = Store(root)
    require(store.node["project"] == project_id, "未绑定此项目")
    store.active()
    return store


def dashboard(root, project_id, before, todo=False, **filters):
    store = _open(root, project_id)
    if before is not None:
        require(before.isascii() and before.isdigit() and 0 < int(before) < 2**63, "翻页参数无效")
    response = store.dashboard(int(before) if before else None, todo=todo, **filters)
    # An SSH peer may be connected even when its v1 worker is stopped.
    # Return only capability counts. No private routes or model settings.
    from collab import peer_direct
    try:
        with store.tx(False) as db:
            links = {r["id"]: r for r in db.execute(
                "SELECT id,enabled,outbound,error,last_seen FROM links WHERE enabled=1")}
            for row in response["peers"]:
                if row["enabled"] and row["online"] and row["id"] in links:
                    status = peer_direct._remote(db, links[row["id"]])
                    targets = status["targets"]
                    row["direct"] = dict(
                        supported=status["supported"], online=status["online"],
                        notes=sum("note" in r["modes"] for r in targets),
                        busy=sum(r["busy"] and "task" in r["modes"] for r in targets),
                        ready=sum(not r["busy"] and "task" in r["modes"] for r in targets))
    except (sqlite3.Error, ValueError, TypeError, LookupError, OSError):
        # The original job queue remains usable while the owner lane is unavailable.
        pass
    return dict(ok=True, **response)


def serve_file(handler, root, params):
    if handler.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
        raise PermissionError("请通过本机浮窗访问交付")
    exact(params, "project " + " ".join(REF) + " delivery_id manifest_digest slot")
    require(all(len(values) == 1 for values in params.values()), "交付引用不唯一")
    store = _open(root, params["project"][0])
    ref = {key: params[key][0] for key in REF}
    delivery = {key: params[key][0] for key in ("delivery_id", "manifest_digest")}
    manifest, files = store.read_delivery(ref, delivery)
    scene_api.serve_verified(handler, manifest, files, params["slot"][0])


def post(root, body):
    """Only detail reads use POST. Never mint a bearer token or accept a browser decision."""
    exact(body, "project op ref")
    require(body["op"] == "detail", "跨设备工单由发单 Agent 管理，授权请使用本机系统对话框")
    store = _open(root, body["project"])
    item = store.detail(body["ref"])
    if item["action"] == CURSOR:
        item["question"] = challenge(item["plan"])[0]
    return dict(ok=True, job=item)
