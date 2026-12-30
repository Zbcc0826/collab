"""Resolve a user selection to a frozen, least-privilege envelope. No client-supplied command."""
from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from pathlib import Path

from collab import (owner_runner, owner_store as box, owner_tree, peer_direct, peer_guard, peer_model,
                    peer_project, peer_store, projects, registry, schema, workbench_tasks)
from collab.peer_model import ACTORS, PROJECTS, exact, identifier, require

TITLE = {"note":"发送留言", "append":"排队追加说明", "question":"提问并请求回复", "task":"提交新任务"}
SCOPE = {"note":"仅送达收件箱，不启动执行器。",
         "append":"等待执行者明确读取。本轮不支持实时接收，不改变当前运行或原验收目标。",
         "question":"只读问答。仅转交这次输入的文字，不带历史、文件或工具。",
         "task":"独立任务。只处理本次输入和列明的文件，不合入项目。"}
REQUEST_FIELDS = ("kind source target project action agent mode request_id issued expires policy model "
                  "body subject link bundle revision base signature")
HOLD_SECONDS = 300
TTL = 1800
ERRORS = (OSError, RuntimeError, sqlite3.Error, ValueError, LookupError, TypeError, AttributeError,
          RecursionError, OverflowError)


class Unavailable(ValueError):
    pass


def _text(value, limit):
    require(isinstance(value, str) and value.strip() and len(value)<=limit, "文字为空或超过长度限制。")
    require(not any(unicodedata.category(c) in ("Cf", "Cs") or
                    unicodedata.category(c)=="Cc" and c not in "\t\n" for c in value),
            "文字含不可见的控制符，请移除后重试。")
    owner_runner._safe_text(value, limit)
    return value


def project_name(root, project):
    projects._validate_project_id(project)
    data = workbench_tasks._json(workbench_tasks._read(root, (projects.FILENAME,)))
    rows = [r for r in data["projects"] if r["id"]==project]
    require(len(rows)==1 and not rows[0].get("archived"), "项目未登记或已归档。")
    return _text(rows[0]["name"], projects.NAME_MAX)


def peer_for(root, project):
    store = peer_store.Store(root)
    store.active()
    require(store.node["project"]==project, "所选设备没有配对此项目。")
    return store


def targets(root, project):
    project_name(root, project)
    rows = owner_runner.targets(root, project)
    devices = [dict(device="local", label="本机", supported=True, online=True, targets=rows,
                    reason="" if rows else "还没有启用的项目执行者。")]
    if peer_store.enabled(root):
        try:
            store = peer_for(root, project)
            with store.tx(False) as db:
                peers = db.execute("SELECT id,label,enabled FROM links ORDER BY label,id").fetchall()
        except ERRORS:
            return devices
        for peer in peers:
            try:
                info = peer_direct.capabilities(store, peer["id"])
            except ERRORS:
                info = dict(online=False,supported=False,targets=[],
                            reason="已撤权" if not peer["enabled"] else "未能核对设备。")
            devices.append(dict(device=peer["id"], label=workbench_tasks._text(peer["label"],48), **info))
    return devices


def granted(root, project, peer, action, *, sending, online=False):
    store = peer_for(root, project)
    link = store.link(identifier(peer))
    require(link["enabled"] and action in PROJECTS and action in json.loads(link["outbound" if sending else "inbound"]),
            "当前项目或设备未授权这一执行者。")
    if online:
        status = peer_direct.capabilities(store, peer)
        if not (status["online"] and status["supported"]):
            raise Unavailable(status["reason"] or "暂时无法核对设备。")
    return store


def current(root, row, *, online=False):
    if row["flow"]=="local":
        project_name(root, row["project"])
        return
    msg = box.payload(row)
    store = granted(root,row["project"],row["peer"],msg["action"],sending=row["flow"]=="out",online=online)
    require(store.node["uid"]==msg["project"] and
            store.id==msg["source" if row["flow"]=="out" else "target"], "身份或配对已更改。")


def _target(rows,agent,mode):
    require(mode in TITLE and isinstance(agent,str) and registry._AGENT_ID_RE.fullmatch(agent),
            "请选择消息类型和已登记的执行者。")
    choices=[r for r in rows if r["agent"]==agent]
    require(len(choices)==1 and mode in choices[0]["modes"], "该执行者没有此项能力或授权。")
    actor=choices[0]
    if mode in box.EXECUTE:
        require(not actor["busy"], "该执行者正在处理任务。稍后再试，或先发送留言。"
                if "note" in actor["modes"] else "该执行者正在处理任务，请稍后再试。")
        require(actor["action"] in PROJECTS and ACTORS[actor["action"]]==agent, "执行器不支持此项目。")
    return actor


def _link(root, project, msg, *, incoming=False):
    ref=msg["link"]
    if ref is None:
        require(msg["mode"]!="append","追加说明必须绑定正在运行的工单。")
        return
    exact(ref, "origin call_id run_id")
    origin=ref["origin"]
    require(isinstance(origin,str) and isinstance(ref["call_id"],str))
    if ref["run_id"] is not None:
        schema.validate_run_id(ref["run_id"])
    try:
        if origin.startswith("owner_"):
            from collab.owner_view import task_detail
            row=task_detail(root, project, origin, ref["call_id"], ref["run_id"])
            latest=row
        else:
            row=workbench_tasks.detail(root, project, **ref)
            latest=workbench_tasks.detail(root,project,origin,ref["call_id"])
    except LookupError:
        raise ValueError("关联工单或轮次不存在，请从任务详情重新打开。") from None
    expected="local" if incoming else msg["target"]
    require(row["agent"]==msg["agent"] and row["device"]==expected and row["run_id"]==ref["run_id"],
            "关联工单的执行者、设备或轮次不匹配。")
    if incoming:
        require(row.get("peer")==msg["source"] and row.get("direction")=="in",
                "不允许关联其他设备或本机的私有任务。")
    if msg["mode"]=="append":
        require(row["execution"]=="运行中" and row["run_id"] and latest["run_id"]==ref["run_id"],
                "这轮已不在运行。可改为关联留言，不会注入已结束的会话。")


def _body(msg):
    exact(msg, REQUEST_FIELDS)
    require(msg["kind"]=="request" and msg["mode"] in TITLE)
    box.request_id(msg["request_id"])
    _text(msg["subject"],100)
    require("\n" not in msg["subject"] and "\t" not in msg["subject"])
    _text(msg["body"],box.MAX_TEXT)
    require(msg["revision"]==box.fingerprint([msg["request_id"],msg["link"],msg["body"]]))
    require(type(msg["issued"]) is int and type(msg["expires"]) is int
            and msg["expires"]-msg["issued"]==TTL and msg["issued"]<=time.time()+120
            and time.time()<msg["expires"], "消息已过期，请重新核对。")
    if msg["bundle"] is not None:
        task=msg["bundle"]
        require(msg["mode"]=="task" and isinstance(task,dict) and task["prompt"]==msg["body"])
        exact(task,"prompt criteria files tests writable")
        _text(task["criteria"],2000)
        owner_runner._input("task",msg["body"],peer_project.build(**task))
    if msg["bundle"] is None or msg["target"]!="local":
        require(msg["base"] is None and msg["signature"] is None)
    peer_guard.inspect(box.pack(msg), "消息")


def selection(bundle):
    return dict(files=[n for n in bundle["files"] if n not in bundle["writable"]],
                writable=bundle["writable"], tests=list(bundle["tests"]))


def manifest(bundle):
    if not bundle:
        return []
    rows=[]
    for name,value in bundle["files"].items():
        if name not in bundle["writable"]:
            rows.append(("只读",name,value))
    rows.extend(("可增删改",name,bundle["files"].get(name)) for name in bundle["writable"])
    rows.extend(("固定测试",name,value) for name,value in bundle["tests"].items())
    return sorted((kind,name,peer_model.digest(value.encode())[:12] if value is not None else "新增")
                  for kind,name,value in rows)


def prepare(root, draft, *, issued=None):
    """Re-resolve again after the native prompt; equality of the resulting record is mandatory."""
    exact(draft,"id op project device agent mode body subject link files")
    require(draft["op"]=="send")
    project,device,agent,mode=(draft[k] for k in ("project","device","agent","mode"))
    title=project_name(root,project)
    rid=box.request_id(draft["id"])
    if device!="local":
        identifier(device)
    choices=[d for d in targets(root,project) if d["device"]==device]
    require(len(choices)==1,"所选设备没有配对此项目。")
    dest=choices[0]
    require(dest["online"] and dest["supported"],dest["reason"] or "设备离线。")
    actor=_target(dest["targets"],agent,mode)
    source,uid="local",project
    if device!="local":
        remote=granted(root,project,device,actor["action"],sending=True,online=True)
        source,uid=remote.id,remote.node["uid"]
    issued=int(time.time()) if issued is None else issued
    msg=dict(kind="request",source=source,target=device,project=uid,agent=agent,action=actor["action"],
             mode=mode,policy=actor["policy"],model=actor["model"],request_id=rid,issued=issued,expires=issued+TTL,
             body=draft["body"],subject=draft["subject"],link=draft["link"],bundle=None,base=None,signature=None,
             revision=box.fingerprint([rid,draft["link"],draft["body"]]))
    scope=SCOPE[mode]
    paid="不消耗模型额度" if mode in box.PASSIVE else "仅调用一次已配置的 CLI，可能消耗订阅额度。禁止付费 API。"
    if draft["files"] is not None:
        require(mode=="task", "仅新任务接受文件。")
        exact(draft["files"],"files writable tests criteria")
        paths={k:draft["files"][k] for k in ("files","writable","tests")}
        inputs=owner_tree.prepare(root,project,paths)
        msg["bundle"]=dict(prompt=msg["body"],criteria=draft["files"]["criteria"],**inputs["bundle"])
        if device=="local":
            msg.update(base=inputs["base"],signature=inputs["signature"])
        scope += "在隔离副本运行只读测试。" + ("本机另行授权后可创建独立工作树。" if device=="local" else "远端不能写入原项目。")
    _body(msg)
    _link(root,project,msg)
    where="本机" if device=="local" else dest["label"]+" · "+device
    lines=["目标设备　"+where, "执行者　"+agent, "项目　"+title+" · "+project,
           "方式　"+TITLE[mode], "模型　"+msg["model"], "费用　"+paid, "范围　"+scope,
           "可见性　仅参与者", "标题　"+msg["subject"]]
    if msg["link"]:
        ref=msg["link"]
        lines.append("关联　"+ref["origin"]+" / "+ref["call_id"]+" / "+(ref["run_id"] or "未运行"))
    if msg["bundle"]:
        lines.append("基线　"+inputs["base"])
        lines.extend("　".join(item) for item in manifest(msg["bundle"]))
        lines.extend(["", "验收要求",msg["bundle"]["criteria"]])
    lines.extend(["","正文",msg["body"],"","核对编号　"+box.fingerprint(msg)[:16]])
    text="\n".join(lines)
    require(len(text.encode())<=14*1024,"内容超出系统完整核对窗口的上限，请精简正文或拆分文件。")
    return dict(project=project, message=msg, title=TITLE[mode], text=text)


def check_target(root, project, msg, *, incoming):
    """Recheck target-local membership, model policy, action grant, mode and the exact related run."""
    _body(msg)
    if incoming:
        store=granted(root,project,msg["source"],msg["action"],sending=False,online=True)
        require(msg["project"]==store.node["uid"] and msg["target"]==store.id)
    else:
        require(msg["target"]=="local" and msg["source"]=="local" and msg["project"]==project)
    actor=_target(owner_runner.targets(root,project),msg["agent"],msg["mode"])
    require(all(actor[k]==msg[k] for k in ("policy","model","action")), "执行配置或授权已经变化。")
    _link(root,project,msg,incoming=incoming)
    if not incoming and msg["bundle"]:
        frozen=owner_tree.prepare(root,project,selection(msg["bundle"]))
        require(frozen["signature"]==msg["signature"] and frozen["base"]==msg["base"],"任务文件已经变化。")


def evidence(row, checks):
    return box.fingerprint([row["fingerprint"], row["run_id"], row["snapshot_id"], checks])


def checked(row, package):
    if not (package and package[1]["passed"] and row["verification"]=="passed" and row["checks"]
            and row["picked"] and row["verified"] and row["verified"]>=row["picked"]):
        return False
    checks = box.unpack(row["checks"])
    return (checks == package[1]["results"] and peer_project._results(box.payload(row)["bundle"], checks)
            and row["confirmed"] == evidence(row, checks))


def approved(row, package):
    """A decision alone cannot authorize writing if its supporting receipt was lost."""
    return (row["flow"]=="local" and row["target"]=="local" and row["verdict"]=="accept"
            and row["decided"] and row["feedback"] and row["feedback"].strip()
            and checked(row,package) and row["decided"]>=row["verified"])


def operation(root, draft):
    """Bind a later cancellation, inspection decision or WT write to the actual stored delivery."""
    exact(draft,"op id source request project run_id snapshot_id feedback")
    box.request_id(draft["id"])
    row=box.fetch(root,draft["source"],draft["request"])
    op=draft["op"]
    require(row["project"]==draft["project"] and row["flow"]!="in" and row["mode"] in box.EXECUTE)
    title=project_name(root,row["project"])
    current(root,row)
    msg=box.payload(row)
    run=box.refs(msg)["run_id"]
    require(draft["run_id"]==run, "指定运行不匹配。")
    result=box.unpack(row["result"]) if row["result"] else None
    snapshot=box.snapshot(row,result)
    require(snapshot==row["snapshot_id"],"本轮交付快照不一致。")
    require(draft["snapshot_id"]==snapshot,"交付已经变化，请刷新后重试。")
    lines=["项目　"+title, "执行者　"+row["agent"],"设备　"+row["target"],"任务　"+msg["subject"],"运行　"+run]
    require(op in ("apply","cancel","pickup","verify","accept","revise","reject"))
    if op not in ("accept","revise","reject"):
        require(draft["feedback"]=="")
    if op=="cancel":
        require(not box.unconfirmed(row),"接单时限已过，尚未收到执行端回执。")
        require(not row["cancelled"] and row["status"] not in box.TERMINAL,"本轮已结束或已请求中止。")
        lines.append("离线时只能提交中止请求，实际停止以执行端回执为准。")
    else:
        require(row["status"]=="complete" and result, "没有可核对的交付。")
        lines.append("快照　"+snapshot)
        package=box.package(msg,result)
        if op=="verify":
            require(row["picked"] and package and not row["verdict"] and row["verification"]!="running",
                    "请先查收未验收的文件交付，等待正在执行的复验完成。")
            lines.append("在本机隔离副本独立运行下列固定测试。不使用模型，不写入项目。")
            lines.extend("　".join(item) for item in manifest(msg["bundle"]))
        elif op=="apply":
            require(msg["bundle"] and not row["material"] and approved(row,package), "仅可为本机复验、验收通过的交付创建一次工作树。")
            frozen=owner_tree.prepare(root,row["project"],selection(msg["bundle"]))
            require(frozen["signature"]==msg["signature"],"项目内容或基线已变化，不能写入。")
            lines.extend(["在已登记的项目创建新的独立工作树。原工作目录保持不变，不合入、不提交、不推送。",
                          "基线　"+msg["base"],"改动摘要　"+box.fingerprint(result["changes"])])
            for name,value in sorted(result["changes"].items()):
                kind="删除" if value is None else "修改" if name in msg["bundle"]["files"] else "新增"
                lines.append(kind+"　"+name)
        elif op=="pickup":
            require(not row["picked"],"本轮已经查收。")
            lines.append("只标记本轮查收，验收结果保持不变。")
        else:
            require(row["picked"] and not row["verdict"] and row["verification"]!="running",
                    "本轮尚未查收、正在复验或已有验收结论。")
            feedback=_text(draft["feedback"],1000)
            if op=="accept" and package:
                require(checked(row,package),"测试未通过或缺少本轮独立复验，无法通过验收。")
                lines.append("复验证据　"+row["confirmed"])
            lines.append("验收意见　"+feedback)
    title={"cancel":"请求中止本轮","verify":"在隔离副本复验","apply":"创建并写入独立工作树","pickup":"查收本轮交付",
           "accept":"确认本轮通过","revise":"要求修改","reject":"拒绝本轮交付"}[op]
    return dict(project=row["project"],message=msg,title=title,text="\n".join(lines))
