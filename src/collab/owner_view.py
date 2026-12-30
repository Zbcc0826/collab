"""Views over durable owner records. Keep the task/run references identical on both devices."""
from __future__ import annotations

import base64
import time

from collab import (owner_policy as policy, owner_store as box, peer_direct, peer_model,
                    peer_project, peer_store, projects, workbench_tasks as tasks)
from collab.peer_model import require

_FIELDS = """source,id,subject,call_id,run_id,snapshot_id,agent,mode,flow,project,created,updated,expires,
    peer,target,status,seen,started,delivered,cancelled,reason,ended,picked,verdict,decided,material,
    material_error,verification,verified"""
_LABEL = dict(received="待明确读取", queued="等待执行", running="执行中", complete="已回复",
              failed="执行失败", cancelled="已中止", unknown="状态待核对", timeout="执行超时",
              blocked="已阻断", revoked="已撤权", expired="已过期", sending="等待送达")
_EVENT = {"expired":"接单时限已过","received":"收到消息","verified":"核验发送身份","accepted":"接受执行","complete":"回复已保存",
          "cancelled":"本轮已中止","cancel-requested":"请求中止","checking":"开始复验","verify":"记录复验",
          "pickup":"已查收","accept":"验收通过","reject":"拒绝验收","revise":"要求修改","applying":"开始写入工作树",
          "apply":"已记录工作树结果","owner-decision":"同步发单端意见","restart":"服务重启","read":"执行者明确读取",
          "unavailable":"执行条件变化","receipt":"取得执行端回执","write-interrupted":"写入中断",
          "check-interrupted":"复验中断"}


def state(root,row,cache):
    if row["flow"]=="local":
        return "本机"
    key=(row["project"],row["peer"],row["flow"],row["agent"])
    if key not in cache:
        try:
            action=next(a for a in peer_model.PROJECTS if peer_model.ACTORS[a]==row["agent"])
            store=policy.granted(root,row["project"],row["peer"],action,sending=row["flow"]=="out")
            info=peer_direct.capabilities(store,row["peer"])
            cache[key]=("在线" if info["supported"] else "待协商") if info["online"] else "离线"
        except (*policy.ERRORS,StopIteration):
            cache[key]="已撤权"
    return cache[key]


# Only keep identifiers of previously checked records, never copy message or
# file contents into the dashboard cache. A changed field must miss the cache.
_VALID = {}
_PUBLIC = _FIELDS.replace(" ", "").replace("\n", "").split(",")


def _consistent(row):
    if row["status"] != "complete":
        return not any(row[k] is not None for k in
                       ("snapshot_id", "result", "picked", "verdict", "verification", "confirmed", "material"))
    try:
        # Large bundles are hashed as bytes. Rebuild the package only when its
        # contents, the record identity or any part of the receipt has changed.
        stamp = box.fingerprint([row[k] for k in _PUBLIC] + [
            row["fingerprint"], row["feedback"], row["checks"], row["confirmed"],
            peer_model.digest(row["payload"].encode()), peer_model.digest(row["result"].encode())])
        if stamp in _VALID:
            return True
        msg = box.payload(row)
        result = box.unpack(row["result"])
        require(result and row["mode"] in box.EXECUTE and row["snapshot_id"] == box.snapshot(row, result))
        package = box.package(msg, result)
        require(row["verdict"] in (None, "accept", "revise", "reject"))
        if row["verdict"]:
            require(row["picked"] and row["decided"] and row["feedback"] and row["feedback"].strip()
                    and row["decided"] >= (row["verified"] or row["picked"]))
        else:
            require(row["decided"] is None and row["feedback"] is None)
        if row["verification"] is not None:
            require(package and row["picked"] and row["verification"] in ("running", "failed", "unknown", "passed"))
        if row["verification"] == "passed" or package and row["verdict"] == "accept":
            require(policy.checked(row, package))
        if row["material"]:
            require(row["flow"] == "local" and row["verdict"] == "accept" and package)
        if len(_VALID) >= 2048:
            _VALID.clear()
        _VALID[stamp] = True
        return True
    except policy.ERRORS:
        return False


def _message(row,device):
    revoked=device=="已撤权"
    invalid=not revoked and not _consistent(row)
    status="revoked" if revoked else "blocked" if invalid else row["status"]
    cancelling=row["cancelled"] and status not in box.TERMINAL
    stale=status not in box.TERMINAL and box.unconfirmed(row)
    uncertain=stale or (row["flow"]=="out" and status in ("running","sending","queued") and device!="在线")
    label=_LABEL[status]
    reason=row["reason"]
    if status=="received" and row["seen"]:
        label="已读取"
    if revoked:
        reason="设备或授权已变化，内容不可用。"
    elif invalid:
        label="证据待核对"
        reason="交付或验收记录不一致，请核对本轮。"
    elif stale:
        label="状态待核对"
        reason=("未收到中止回执，不能确认已停止。" if cancelling else "接单时限已过，尚未收到执行端回执。")+"不会自动重跑。"
    elif cancelling:
        label="已请求中止"
        reason="等待执行端确认，尚不能确定已停止。"
    elif uncertain:
        label="状态待核对"
        reason="尚未得到执行端的新回执。不会自动重跑。"
    elif row["mode"]=="append":
        if status=="received" and not row["seen"]:
            label="等待执行者读取"
        if not reason:
            reason="本轮不支持实时接收。读取不代表已应用。"
    out={k:row[k] for k in _PUBLIC}
    out["invalid"]=invalid
    if revoked or invalid:
        out.update(snapshot_id=None,picked=None,verdict=None,decided=None,material=None,material_error=None,
                   verification=None,verified=None)
    if revoked:
        out.update(subject="已撤权的消息",seen=None)
    out.update(device_status=device, status=status, label=label, reason=reason, origin=box.origin(row),
               device=row["peer"] if row["flow"]=="out" else "local",uncertain=bool(uncertain),
               direction=row["flow"],stale=stale,can_cancel=bool(not stale and row["flow"]!="in" and row["mode"] in box.EXECUTE
                    and status not in box.TERMINAL and not row["cancelled"]))
    return out

def _task(item):
    direction=item["flow"]
    status=item["status"]
    phase="done" if status=="complete" else status
    if item["uncertain"]:
        phase="unknown"
    if item["cancelled"] and not item["stale"] and status not in box.TERMINAL:
        phase="cancelling"
    delivery="未交付"
    proof=[]
    if item["snapshot_id"]:
        delivery="已查收" if item["picked"] else "待查收"
        proof.append(tasks._item("回复快照",item["snapshot_id"]))
    if item["verification"]:
        value={"running":"复验中","passed":"通过","failed":"失败","unknown":"待核对"}[item["verification"]]
        proof.append(tasks._item("隔离复验",value))
    reviewer=("发单端所有者" if direction=="in" else "本机所有者") if item["verdict"] else ""
    if reviewer:
        proof.append(tasks._item("验收人",reviewer))
    invalid=item["invalid"]
    result=tasks._status(phase,delivery,item["verdict"],note=item["reason"],
                         offline=direction=="out" and item["device_status"]!="在线",invalid=invalid)
    if item["verification"]=="running" and not invalid:
        result.update(review="验证中",reason="正在独立复验")
    elif item["verification"] in ("unknown","failed") and not item["verdict"]:
        result.update(risk="blocked",reason="复验未通过，检查本轮测试证据。")
    timing=tasks._timing(item["created"],item["started"],item["ended"],item["updated"])
    run=dict(run_id=item["run_id"],snapshot_id=item["snapshot_id"],delivery_id=item["snapshot_id"],
             review_source=reviewer,evidence_count=len(proof),usage_tokens=None,usage_source="",usage_updated=None,
             **timing,**result)
    return dict(kind="owner",sender="发单端所有者" if direction=="in" else "本机所有者",
                request=item["id"],source=item["source"],runs=[run],run_count=1,group_id=None,parent=None,
                dependencies=[],**{k:item[k] for k in ("project","origin","call_id","device","device_status",
                "agent","subject","peer","direction")},**run),proof


def extend(root,rows):
    if not box.exists(root):
        return
    try:
        scope=tasks._scope(root)
        cache={}
        with box.database(root) as db:
            for row in db.execute("SELECT * FROM messages WHERE mode IN ('question','task')"):
                if not scope.get(row["project"]):
                    continue
                task,_=_task(_message(row,state(root,row,cache)))
                rows["tasks"].append(task)
        rows["tasks"].sort(key=lambda t:(t["created"],t["project"],t["origin"],t["call_id"]),reverse=True)
    except policy.ERRORS:
        rows["issues"].append("部分所有者任务无法核对，请检查消息库。")

def messages(root,project,*,limit=50,before=None):
    if project!="":
        policy.project_name(root,project)
    scope=tasks._scope(root)
    require(type(limit) is int and 1<=limit<=100)
    require(before is None or type(before) is int and before>0)
    result,cache=[],{}
    if box.exists(root):
        with box.database(root) as db:
            for row in db.execute("""SELECT *,rowid AS cursor FROM messages
                    WHERE (?='' OR project=?) AND rowid<? ORDER BY rowid DESC""",(project,project,before or 2**63-1)):
                if not scope.get(row["project"]):
                    continue
                result.append(dict(_message(row,state(root,row,cache)),cursor=row["cursor"]))
                if len(result)>limit:
                    break
    return dict(rows=result[:limit],before=result[limit-1]["cursor"] if len(result)>limit else None)


def _logs(root,row):
    with box.database(root) as db:
        rows=db.execute("SELECT stamp,event FROM events WHERE source=? AND id=? ORDER BY rowid DESC LIMIT 30",
                        box.key(row)).fetchall()
    return [{"stamp":r[0],"event":_EVENT.get(r[1],_LABEL.get(r[1],"状态更新"))} for r in reversed(rows)]


def detail(root,project,source,request,*,include_files=False):
    policy.project_name(root,project)
    require(isinstance(source,str))
    row=box.fetch(root,source,request)
    require(row["project"]==project)
    policy.current(root,row)
    item=_message(row,state(root,row,{}))
    msg=box.payload(row)
    item.update(body=msg["body"],link=msg["link"],base=msg["base"],model=msg["model"],
                revision=msg["revision"],policy=msg["policy"],feedback=row["feedback"],
                files=policy.manifest(msg["bundle"]),criteria=msg["bundle"]["criteria"] if msg["bundle"] else None,
                events=_logs(root,row),checks=box.unpack(row["checks"]) if row["checks"] and not item["invalid"] else None)
    if item["invalid"]:
        item.update(confirmed=False,feedback=None,checks=None)
        return item
    if row["result"]:
        result=box.unpack(row["result"])
        require(row["snapshot_id"]==box.snapshot(row,result) and row["status"]=="complete")
        files=box.package(msg,result)
        item.update(answer=result["answer"],results=result["results"],passed=not files or files[1]["passed"],
                    confirmed=not files or policy.checked(row,files))
        if files:
            item["diff"]=files[0][peer_project.PATCH].decode()
            if include_files:
                item["package"]={k:base64.b64encode(v).decode() for k,v in files[0].items()}
    return item


def task_detail(root,project,origin,call_id,run_id=None):
    projects._validate_project_id(project)
    require(origin.startswith("owner_"))
    source=origin[6:]
    if source!="local":
        peer_model.identifier(source)
    peer_model.identifier(call_id,"call_")
    with box.database(root) as db:
        rows=db.execute("SELECT id,run_id,mode FROM messages WHERE source=? AND project=? AND call_id=?",
                        (source,project,call_id)).fetchall()
    if len(rows)!=1 or rows[0]["mode"] not in box.EXECUTE or run_id and rows[0]["run_id"]!=run_id:
        raise LookupError
    item=detail(root,project,source,rows[0]["id"])
    task,proof=_task(item)
    feedback=[]
    if item.get("answer"):
        feedback.append(tasks._feedback("reply",item["agent"],item["answer"],item["ended"]))
    if item["feedback"]:
        feedback.append(tasks._feedback("review",task["sender"],item["feedback"],item["decided"]))
    log="\n".join(time.strftime("%m-%d %H:%M:%S",time.localtime(e["stamp"]))+"  "+e["event"] for e in item["events"])
    task.update(description=item["body"],feedback=feedback,output=item.get("answer",""),log=log,
                evidence=proof,preview_issues=[item["material_error"]] if item["material_error"] else [])
    return task

def worktrees(root, call_id=None):
    """Project only successful local writes. Never consume a remote or mailbox-supplied path."""
    if not box.exists(root):
        return []
    query="""SELECT * FROM messages WHERE flow='local' AND status='complete'
             AND material='ready' AND verdict='accept'"""
    result=[]
    with box.database(root) as db:
        for raw in db.execute(query+(" AND call_id=?" if call_id else ""),(call_id,) if call_id else ()):
            row=dict(raw)
            require(_consistent(row),"工作树的本轮验收证据不一致。")
            msg=box.payload(row)
            meta=box.unpack(row["tree"])
            require(msg["source"]==msg["target"]=="local" and row["project"]==msg["project"]
                    and msg["base"]==meta["base_commit"])
            result.append(dict(kind="call",id=row["call_id"],project=row["project"],to=row["agent"],
                               subject=row["subject"],call=dict(worktree=True,cwd=meta["repo_root"]),
                               runs=[dict(run_id=row["run_id"],status="done",worktree=meta)]))
    return result
