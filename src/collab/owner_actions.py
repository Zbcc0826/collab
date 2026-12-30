"""Post-consent operations for the exact request, execution and immutable delivery.

Only the originating owner can inspect, verify and decide. A remote decision is
informational. It cannot execute tests, materialize files or grant permission.
"""
from __future__ import annotations

import time

from collab import owner_policy as policy, owner_store as box, owner_tree, peer_checks, peer_project
from collab.peer_model import exact, require

_DECISION = ("picked", "decided", "verdict", "feedback", "checks", "verification", "verified", "confirmed")


def prepare(root, draft, *, issued=None):
    require(isinstance(draft,dict))
    if draft.get("op")=="send":
        return policy.prepare(root,draft,issued=issued)
    return policy.operation(root,draft)


def _notify(db,row,cid):
    """The latest decision is self-contained. Older arrivals cannot reset a later review."""
    if row["flow"]!="out":
        return
    payload = dict(kind="decision", **box.routing(box.payload(row)), fingerprint=row["fingerprint"],
                   snapshot_id=row["snapshot_id"], **{k:row[k] for k in _DECISION})
    box._queue(db,cid,row["peer"],payload,int(time.time())+6*86400)


def decision(root, peer, msg):
    exact(msg,"kind source target project action mode agent request_id fingerprint snapshot_id " + " ".join(_DECISION))
    require(msg["kind"]=="decision" and peer==msg["source"])
    row=box.fetch(root,peer,msg["request_id"])
    payload=box.payload(row)
    policy.current(root,row)
    require(row["flow"]=="in" and row["status"]=="complete" and box.routing(payload)==box.routing(msg)
            and row["fingerprint"]==msg["fingerprint"] and row["snapshot_id"]==msg["snapshot_id"])
    result=box.unpack(row["result"])
    require(box.snapshot(row,result)==row["snapshot_id"])
    package=box.package(payload,result)
    for name in ("picked","decided","verified"):
        if msg[name] is not None:
            require(type(msg[name]) in (int,float) and payload["issued"]<=msg[name]<=time.time()+120)
    require(msg["picked"] is not None and msg["verdict"] in (None,"accept","revise","reject"))
    if msg["verdict"]:
        policy._text(msg["feedback"],1000)
        require(msg["decided"] and msg["decided"]>=msg["picked"])
    else:
        require(msg["feedback"] is None and msg["decided"] is None)
    if msg["verification"] is None:
        require(msg["confirmed"] is None and msg["checks"] is None and msg["verified"] is None)
    else:
        require(package and msg["verified"] and msg["verified"]>=msg["picked"]
                and msg["verification"] in ("passed","failed","unknown"))
        if msg["checks"] is not None:
            require(isinstance(msg["checks"],str) and len(msg["checks"])<16384)
            peer_project._results(payload["bundle"], box.unpack(msg["checks"]))
    values={k:msg[k] for k in _DECISION}
    if msg["verification"]=="passed" or (package and msg["verdict"]=="accept"):
        require(policy.checked({**row,**values},package))
    with box.database(root,write=True) as db:
        row=box.find(db,*box.key(row))
        if row["picked"]:
            require(row["picked"]==msg["picked"])
            if row["decided"] or (row["verified"] and (msg["verified"] or 0)<row["verified"]):
                return
            if all(row[k]==values[k] for k in _DECISION):
                return
        box.change(db,row,"owner-decision",notify=False,**values)


def _verify(root,row,msg,result,stop):
    try:
        def cancelled():
            if stop.is_set():
                return True
            policy.current(root,row)
            return False
        require(not cancelled())
        data=peer_project.build(**msg["bundle"])
        checks=peer_checks.run(data,result["changes"],cancelled)
        require(not cancelled())
        ok=peer_project._results(msg["bundle"],checks) and checks==result["results"]
        state="passed" if ok else "failed"
    except Exception:
        checks,state=None,"unknown"
    return dict(verification=state,verified=time.time(),checks=box.pack(checks) if checks is not None else None,
                confirmed=policy.evidence(row,checks) if state=="passed" else None)

def _apply(root,row,msg,result):
    try:
        require(row["flow"]=="local")
        policy.current(root,row)
        tree=owner_tree.apply(root,row["project"],row["call_id"],row["run_id"],
                              policy.selection(msg["bundle"]), msg["signature"], result["changes"])
        return dict(material="ready", tree=box.pack(tree),material_error="")
    except Exception:
        return dict(material="unknown",material_error="工作树未能确认写入。请检查尝试记录和工作树，未自动重试。")


def commit(root, draft, approved, proof, stop):
    """Verify freshness again after native authentication. Never accept a web-provided verdict as authority."""
    cid,op=draft["id"],draft["op"]
    token=box.fingerprint(draft)
    previous=box.replay(root,cid,token)
    if previous:
        return previous
    msg=approved["message"]
    require(prepare(root,draft,issued=msg["issued"])==approved,"核对内容已经变化，请重新确认。")
    require(not stop.is_set() and proof,"确认已失效。")
    if op=="send":
        return box.receive(root,msg,draft["project"],token=token,proof=proof)
    key=(msg["source"],msg["request_id"])
    if op=="cancel":
        return box.cancel(root,*key,cid=cid,token=token,proof=proof)
    with box.database(root,write=True) as db:
        row=box.find(db,*key)
        if not box._id(db,op,cid,token,key,proof):
            return row
        require(row["flow"]!="in" and row["status"]=="complete" and box.payload(row)==msg
                and row["snapshot_id"]==draft["snapshot_id"] and row["run_id"]==draft["run_id"])
        result=box.unpack(row["result"])
        require(box.snapshot(row,result)==row["snapshot_id"])
        policy.current(root,row)
        if op=="pickup":
            require(not row["picked"])
            box.change(db,row,op,notify=False,picked=time.time())
            _notify(db,row,cid)
            return row
        require(row["picked"] and row["verification"]!="running")
        package=box.package(msg,result)
        if op=="verify":
            require(package and not row["verdict"])
            box.change(db,row,"checking",notify=False,verification="running",verified=None,checks=None,confirmed=None)
        elif op=="apply":
            require(not row["material"] and policy.approved(row,package))
            box.change(db,row,"applying",notify=False,material="applying")
        else:
            require(op in ("accept","revise","reject") and not row["verdict"])
            if op=="accept" and package:
                require(policy.checked(row,package))
            box.change(db,row,op,notify=False,verdict=op,feedback=draft["feedback"],decided=time.time())
            _notify(db,row,cid)
            return row
    # No slow external effect inside an inbox transaction. A crash from here
    # leaves a durable attempt and never replays the system confirmation.
    fields=_apply(root,row,msg,result) if op=="apply" else _verify(root,row,msg,result,stop)
    with box.database(root,write=True) as db:
        row=box.find(db,*key)
        require(row["snapshot_id"]==draft["snapshot_id"])
        box.change(db,row,op,notify=False,**fields)
        if op=="verify":
            _notify(db,row,cid)
    if op=="apply":
        # A scan reading before this transaction cannot see the new binding.
        from collab import workbench_trees
        workbench_trees.invalidate(root)
    return row
