"""Loopback workbench interface. A session guards the browser boundary, not the owner role.

Only a fresh, process-bound native system decision can consume a ticket. There
is deliberately no HTTP /approve, no environment bypass and no Agent send route.
"""
from __future__ import annotations

import json
import re
import secrets
import selectors
import threading
import time
from types import SimpleNamespace

from collab import (owner_actions, owner_policy as policy, owner_service, owner_store as box,
                    owner_view, peer_guard, peer_prompt)
from collab.peer_model import exact, require

PREFIX="/api/workbench/"
ROUTES=("session","targets","messages","message","package","prepare","confirm","progress","withdraw")
SESSION_TTL=1800
_PENDING=("review","waiting","recording")
_ERRORS={
    "unavailable":"系统身份验证不可用，未发送。请检查本机桌面授权组件。",
    "denied":"已拒绝本次操作。草稿已保留。",
    "withdrawn":"已撤回确认请求。",
    "later":"此次没有完成身份验证。请检查系统提示后重试。",
    "expired":"确认已过期，请重新核对。",
    "changed":"内容、目标或权限已变化，原确认已作废。请刷新并重新核对。",
    "error":"操作结果暂不能核对。请刷新原消息，勿换编号重复提交。",
}


def verify(root,item,aborted):
    """Only this helper writes to the private pipe with a matching one-use id."""
    proc=peer_prompt._launch(SimpleNamespace(root=root),item)
    try:
        buf=memoryview(box.pack(item).encode())
        while buf:
            count=proc.stdin.write(buf)
            if not count:
                return "unavailable"
            buf=buf[count:]
        proc.stdin.close()
        seen=False
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout,selectors.EVENT_READ)
            while not aborted() and time.time()<item["expires"]:
                if not sel.select(.2):
                    continue
                line=proc.stdout.readline(128).decode("ascii","replace").strip()
                if line=="shown" and not seen:
                    seen=True
                    continue
                for answer in ("approved","denied"):
                    if (seen and line==answer+" "+item["id"] and proc.wait(timeout=3)==0 and
                            not proc.stdout.read(1) and not aborted() and time.time()<item["expires"]):
                        return answer
                return "later" if seen else "unavailable"
        return "withdrawn" if aborted() else "expired"
    finally:
        peer_prompt._close(proc)


def _ref(row):
    return dict(source=row["source"],request=row["id"],project=row["project"],run_id=row["run_id"])


def _safe_error(exc):
    # No raw parser, filesystem, subprocess, browser or model diagnostics.
    if isinstance(exc,peer_guard.SensitiveContent):
        return "内容可能含凭据或本机路径。请移除后重新核对。"
    if isinstance(exc,ValueError):
        reason=str(exc)
        if re.fullmatch(r"[\u3400-\u9fff，、。！？（）0-9 ]{2,95}",reason):
            return reason
    return "无法核对请求。请检查项目、执行者、正文和文件清单。"


class SessionExpired(PermissionError):
    pass


class Owner:
    def __init__(self,root):
        self.root=root.resolve()
        self.engine=owner_service.Engine(self.root)
        self.lock=threading.RLock()
        self.sessions={}
        self.tickets={}
        self.busy=None
        self.thread=None
        self.cooldown=0.

    def start(self):
        self.engine.start()

    def close(self):
        with self.lock:
            self.engine.stop.set()
            for t in self.tickets.values():
                t["stop"].set()
        if self.thread:
            self.thread.join(timeout=6)
        if not self.thread or not self.thread.is_alive():
            self.engine.close()

    def _prune(self):
        now=time.time()
        for token,entry in list(self.sessions.items()):
            if entry[1]<=now:
                del self.sessions[token]
        for tid,t in list(self.tickets.items()):
            if t["state"] in ("review","waiting") and (now>=t["expires"] or t["session"] not in self.sessions):
                t["state"]="expired"
                t["stop"].set()
            if t["state"] not in _PENDING and now>=t["expires"]+180:
                del self.tickets[tid]

    def session(self,host):
        with self.lock:
            self._prune()
            require(len(self.sessions)<128,"工作台会话过多，请稍后重试。")
            token=secrets.token_urlsafe(32)
            self.sessions[token]=(host,time.time()+SESSION_TTL)
            return dict(session=token)

    def _check(self,token,host):
        with self.lock:
            self._prune()
            if self.sessions.get(token,(None,))[0]!=host or not host:
                raise SessionExpired
            self.sessions[token]=(host,time.time()+SESSION_TTL)
            require(not self.engine.stop.is_set(),"服务正在关闭。")

    def _begin(self,token,draft):
        cid=box.request_id(draft.get("id"))
        h=box.fingerprint(draft)
        previous=box.replay(self.root,cid,h)
        if previous:
            return dict(state="recorded",ref=_ref(previous))
        with self.lock:
            self._prune()
            require(sum(t["state"] in _PENDING for t in self.tickets.values())<24 and len(self.tickets)<192,
                    "待核对的申请过多。")
            for ticket in self.tickets.values():
                if ticket["draft"]["id"]!=cid or ticket["state"] not in _PENDING:
                    continue
                require(ticket["session"]==token and ticket["hash"]==h,"该编号已有不同的核对请求。")
                return self._status(ticket)
            approved=owner_actions.prepare(self.root,draft)
            expires=int(time.time())+policy.HOLD_SECONDS
            tid=secrets.token_urlsafe(24)
            item=dict(id="permit_"+secrets.token_hex(16),title=approved["title"],
                      body=approved["text"],review=True,expires=expires)
            ticket=dict(session=token,id=tid,hash=h,draft=draft,approved=approved,item=item,
                        expires=expires,stop=threading.Event(),state="review")
            self.tickets[tid]=ticket
            return self._status(ticket)

    def _status(self,t):
        state=t["state"]
        output=dict(state=state,ticket=t["id"],expires=t["expires"])
        if state=="review":
            output.update(title=t["item"]["title"],text=t["item"]["body"],digest=box.fingerprint(t["item"]))
        if state in _ERRORS:
            output.update(reason=_ERRORS[state])
        if state=="recorded":
            output.update(ref=t["ref"])
        return output

    def _verify(self,t):
        try:
            try:
                answer=verify(self.root,t["item"],t["stop"].is_set)
            except Exception:
                answer="unavailable"
            with self.lock:
                self._prune()
                if t["state"]!="waiting" or t["stop"].is_set():
                    return
                if answer!="approved":
                    t["state"]=answer if answer in _ERRORS else "unavailable"
                    return
                t["state"]="recording"
            proof=box.fingerprint([t["item"],t["hash"],"approved"])
            try:
                row=owner_actions.commit(self.root,t["draft"],t["approved"],proof,t["stop"])
            except (ValueError,LookupError,PermissionError):
                with self.lock:
                    t["state"]="changed"
                return
            except Exception:
                with self.lock:
                    t["state"]="error"
                return
            with self.lock:
                t.update(state="recorded",ref=_ref(row))
            self.engine.wake.set()
        finally:
            with self.lock:
                self.busy=None
                self.cooldown=time.monotonic()+.5

    def _ticket(self,token,op,body):
        exact(body,"ticket digest" if op=="confirm" else "ticket")
        with self.lock:
            self._prune()
            t=self.tickets.get(body["ticket"])
            if not t or t["session"]!=token:
                raise PermissionError
            if op=="withdraw" and t["state"] in ("review","waiting"):
                t["stop"].set()
                t["state"]="withdrawn"
            if op=="confirm":
                require(body["digest"]==box.fingerprint(t["item"]),"核对内容不一致。")
                if t["state"]=="review":
                    require(not self.busy and time.monotonic()>=self.cooldown,
                            "另一张确认正在处理中，请稍后再试。")
                    self.engine.activate()
                    t["state"]="waiting"
                    self.busy=t["id"]
                    self.thread=threading.Thread(target=self._verify,args=(t,),daemon=True,name="collab-owner-auth")
                    self.thread.start()
            return self._status(t)

    def post(self,endpoint,token,host,body):
        if endpoint=="session":
            exact(body,"")
            return self.session(host)
        self._check(token,host)
        if endpoint=="targets":
            exact(body,"project")
            return dict(devices=policy.targets(self.root,body["project"]),warning=self.engine.problem)
        if endpoint=="messages":
            exact(body,"project before")
            return owner_view.messages(self.root,**body)
        if endpoint in ("message","package"):
            exact(body,"project source request" if endpoint=="message" else "project source request run_id snapshot_id")
            item=owner_view.detail(self.root,body["project"],body["source"],body["request"],include_files=endpoint=="package")
            if endpoint=="package":
                require(item["run_id"]==body["run_id"] and item["snapshot_id"]==body["snapshot_id"] and item.get("package"))
                return dict(files=item["package"])
            return dict(message=item)
        if endpoint=="prepare":
            return self._begin(token,body)
        if endpoint in ("confirm","progress","withdraw"):
            return self._ticket(token,endpoint,body)
        raise LookupError


def serve(handler):
    # Always close the connection on malformed input, even before consuming a POST body.
    handler.close_connection=True
    try:
        owner=getattr(handler.server,"owner",None)
        endpoint=handler.path[len(PREFIX):]
        if endpoint not in ROUTES:
            raise LookupError
        if owner is None:
            raise RuntimeError
        headers=handler.headers
        tokens=headers.get_all("X-Collab-Session") or []
        if (headers.get_all("X-Collab-View")!=["workbench"] or len(tokens)!=(0 if endpoint=="session" else 1)
                or headers.get("Sec-Fetch-Site") not in (None,"same-origin")):
            raise PermissionError
        body=handler._read_json_body()
        data=owner.post(endpoint,tokens[0] if tokens else None,headers["Host"],body)
        handler._send_json(200,dict(ok=True,**data))
        return
    except SessionExpired:
        code,error=401,"工作台会话已过期，请重新核对。"
    except PermissionError:
        code,error=403,"请从本机工作台重新打开并核对。"
    except LookupError:
        code,error=404,"找不到相应的记录。"
    except (ValueError,OverflowError,TypeError,RecursionError,AttributeError) as exc:
        code,error=400,_safe_error(exc)
    except Exception:
        code,error=503,"本机直发服务暂不可用，请检查授权组件和消息库。"
    handler._send_json(code,dict(ok=False,error=error))
