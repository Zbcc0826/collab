"""Local owner controls. Pairing credentials, routes, file paths and generic commands stay out of HTTP."""
from __future__ import annotations

import sqlite3

from collab.peer_model import CURSOR, challenge, decode, exact, identifier, require
from collab.peer_store import Store, enabled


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


def dashboard(root, project_id, before, todo=False):
    store = _open(root, project_id)
    if before is not None:
        require(before.isascii() and before.isdigit() and 0 < int(before) < 2**63, "翻页参数无效")
    return dict(ok=True, **store.dashboard(int(before) if before else None, todo=todo))


def _scope(store, item):
    return dict(kind="peer", node=store.id, uid=store.node["uid"], ref=item["ref"],
                state=item["state"], delivery=item.get("delivery"), acked=item["acked"],
                cancelling=item["cancelling"], review=item["review"])


def post(root, body, approvals):
    store = _open(root, body.get("project"))
    op = body.get("op")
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
    exact(body, "op project ref token" + (" delivery" if op in ("pickup", "review") else "")
          + (" review" if op == "review" else ""))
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
    elif op == "retry":
        ref = store.retry(ref)
    else:
        raise ValueError("不支持此操作")
    return {"ok": True, "ref": ref}
