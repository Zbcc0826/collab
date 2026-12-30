"""Explicit reads by a locked, enabled project executor. Never an owner send API."""
from __future__ import annotations

import time

from collab import owner_policy as policy, owner_runner, owner_store as box
from collab.peer_model import identifier, require


def list_for(root, project, agent):
    """A small, body-free unread index. Anonymous and shared MCP sessions have no route here."""
    if not box.exists(root):
        return []
    policy.project_name(root,project)
    if not any(a["agent"]==agent and "note" in a["modes"] for a in owner_runner.targets(root,project)):
        raise PermissionError("当前执行者不可用。")
    result=[]
    with box.database(root) as db:
        rows=db.execute("""SELECT source,id FROM messages WHERE project=? AND agent=? AND flow!='out'
            AND status='received' AND seen IS NULL ORDER BY created""",(project,agent))
        for source,rid in rows:
            row=box.find(db,source,rid)
            try:
                policy.current(root,row)
                msg=box.payload(row)
            except policy.ERRORS:
                continue
            result.append(dict(source=source,id=rid,mode=row["mode"],created=row["created"],link=msg["link"]))
            if len(result)==20:
                break
    return result


def read(root, project, agent, source, rid):
    if source!="local":
        identifier(source)
    box.request_id(rid)
    policy.project_name(root,project)
    require(box.exists(root))
    with box.database(root,write=True) as db:
        try:
            row=box.find(db,source,rid)
            require(row["project"]==project and row["flow"]!="out" and row["agent"]==agent
                    and row["mode"] in box.PASSIVE and row["status"]=="received")
            policy.current(root,row)
            policy._target(owner_runner.targets(root,project),agent,row["mode"])
            msg=box.payload(row)
        except policy.ERRORS:
            raise PermissionError("无权读取这条消息或消息不可用。") from None
        if not row["seen"]:
            box.change(db,row,"read",seen=time.time())
        return dict(id=rid,source=source,agent=agent,project=project,mode=row["mode"],
                    created=row["created"],seen=row["seen"],link=msg["link"],revision=msg["revision"],
                    subject=msg["subject"],body=msg["body"],authority="message-only")
