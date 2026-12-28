"""Local owner controls. Pairing credentials, routes, file paths and generic commands stay out of HTTP."""
from __future__ import annotations

import sqlite3

from collab.peer_model import CURSOR, TASK, RENDER, challenge, decode, encode, exact, identifier, require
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
    return dict(ok=True, **store.dashboard(int(before) if before else None, todo=todo, **filters))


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


def _scope(store, item):
    scope = dict(kind="peer", node=store.id, uid=store.node["uid"], ref=item["ref"],
                 state=item["state"], delivery=item.get("delivery"), cancelling=item["cancelling"])
    # A remote read receipt must not cancel an in-flight request to replay this exact movie.
    if item["direction"] != "in" or item["action"] != RENDER or item["state"] != "done":
        scope.update(acked=item["acked"], review=item["review"])
    return scope


def post(root, body, approvals):
    store = _open(root, body.get("project"))
    op = body.get("op")
    if op == "compile":
        # Canonicalize locally. No prompt or file leaves the sender before the separate send.
        exact(body, "project op spec action")
        item = body["spec"]
        if body["action"] == TASK:
            from collab import peer_tasks
            exact(item, "prompt criteria filename files")
            data = peer_tasks.build(**item)
        elif body["action"] == RENDER:
            from collab import peer_video
            exact(item, "shot start_x end_x")
            data = peer_video.render(**item)
        else:
            raise ValueError("请选择 Agent 或视频合成")
        return dict(ok=True, data=encode(data), size=len(data))
    if op == "send":
        exact(body, "project op peer subject action data request_id")
        ref = store.post(body["peer"], body["subject"], body["action"], decode(body["data"]),
                         request_id=identifier(body["request_id"], "call_"))
        return {"ok": True, "ref": ref}
    ref = body.get("ref")
    item = store.detail(ref)
    scope = _scope(store, item)
    if op == "detail":
        exact(body, "op project ref")
        if item["action"] == CURSOR:
            item["question"] = challenge(item["plan"])[0]
        return dict(ok=True, job=item, token=approvals.issue(scope))
    additions = {"pickup":" delivery", "review":" delivery review", "verify":" delivery request_id",
                 "revise":" data"}
    require(isinstance(op, str))
    exact(body, "op project ref token" + additions.get(op, ""))
    approvals.consume(scope, body["token"])
    if op in ("allow","decline"):
        store.decide_incoming(ref, op=="allow")
    elif op == "reconcile":
        store.reconcile(ref)
    elif op == "cancel":
        store.cancel(ref)
    elif op in ("pickup","review"):
        require("delivery" in item and item["delivery"] == body["delivery"], "交付已变化")
        if op == "review":
            require(isinstance(body["review"], dict), "缺少本轮裁决")
        store.pickup(ref, body["delivery"], body.get("review"))
    elif op == "verify":
        ref = store.request_verification(ref, body["delivery"], body["request_id"])
    elif op == "revise":
        ref = store.revise(ref, decode(body["data"]))
    elif op == "retry":
        ref = store.retry(ref)
    else:
        raise ValueError("不支持此操作")
    return {"ok": True, "ref": ref}
