"""One owner service per overlay root. Kept separate from v1 workers and agent mail."""
from __future__ import annotations

import contextlib
import fcntl
import os
import sqlite3
import threading
import time
from pathlib import Path

from collab import (owner_actions, owner_policy as policy, owner_runner, owner_store as box,
                    peer_direct, peer_model, peer_project, peer_store)
from collab.peer_model import exact, require


def _recover(db):
    """Known intent to start survives restart. It never authorizes a second launch."""
    for item in db.execute("SELECT * FROM messages WHERE status='running' AND flow!='out'").fetchall():
        box.change(db,dict(item),"restart",status="unknown",ended=time.time(),
                   reason="服务已重启，请核对本轮执行和用量。未自动重试。")
    for item in db.execute("SELECT * FROM messages WHERE verification='running'").fetchall():
        box.change(db,dict(item),"check-interrupted",notify=False,verification="unknown",verified=time.time())
    for item in db.execute("SELECT * FROM messages WHERE material='applying'").fetchall():
        box.change(db,dict(item),"write-interrupted",notify=False,material="unknown",
                   material_error="写入中断，可能已生成工作树，请检查尝试记录。未自动重试。")


def receive(store, packet):
    root,project,peer=store.root,store.node["project"],packet["peer"]
    msg=packet["payload"]
    kind=msg["kind"]
    policy.granted(root,project,peer,msg["action"],sending=kind=="receipt")
    require(msg["project"]==store.node["uid"] and msg["source"]==(store.id if kind=="receipt" else peer)
            and msg["target"]==(peer if kind=="receipt" else store.id))
    if kind=="receipt":
        return box.receipt(root,peer,msg)
    if kind=="decision":
        return owner_actions.decision(root,peer,msg)
    if kind=="cancel":
        exact(msg,"kind source target project action mode agent request_id fingerprint")
        require(msg["mode"] in box.EXECUTE)
        return box.cancel(root,peer,box.request_id(msg["request_id"]),incoming=msg)
    require(kind=="request" and msg["request_id"]==packet["message_id"] and msg["expires"]==packet["expires"])
    policy._body(msg)
    error=""
    try:
        policy.check_target(root,project,msg,incoming=True)
    except policy.Unavailable:
        raise
    except policy.ERRORS:
        error="接单条件已变化，请检查执行者、忙碌状态、关联轮次及项目权限。本次未执行。"
    return box.receive(root,msg,project,incoming=peer,error=error)


def _ingest(store):
    # Transport selects stops before cutting a batch. The durable tombstone
    # covers a request that has yet to reach the owner's inbox.
    for packet in peer_direct.pending(store,limit=64,for_owner=True):
        try:
            receive(store,packet)
        except (policy.Unavailable, OSError, sqlite3.Error):
            continue
        except policy.ERRORS:
            # Invalid or stale business packets are never jobs. A network ACK
            # remains separate from delivery, acceptance and read receipts.
            pass
        peer_direct.handled(store,packet["peer"],packet["message_id"])


def _retire_unsent(store):
    # The transport marks sent *before* frame emission. Only an expired
    # request with the original digest and a durable zero can be retired.
    records=peer_direct.unsent(store)
    if not records:
        return
    with box.database(store.root,write=True) as db:
        for record in records:
            try:
                row=box.find(db,store.id,record["message_id"])
            except LookupError:
                continue
            if (row["flow"]=="out" and row["status"]=="sending" and row["peer"]==record["peer"]
                    and row["expires"]==record["expires"] and row["expires"]<=time.time()
                    and peer_direct.matches_unsent(record,box.payload(row))):
                db.execute("DELETE FROM outbound WHERE id=?", (row["id"],))
                box.change(db,row,"expired",notify=False,status="expired",ended=time.time(),
                           reason="已过接单时限，请求未发出。")
    peer_direct.forget_unsent(store,records)


def _flush(store):
    root=store.root
    _retire_unsent(store)
    with box.database(root) as db:
        # Read metadata only. A disconnected destination cannot consume
        # every slot or cause an unsent request to be marked attempted.
        live={}
        ids=[]
        for mid,peer,expires in db.execute(
                "SELECT id,peer,expires FROM outbound "
                "ORDER BY row_number() OVER (PARTITION BY peer ORDER BY rowid),rowid"):
            if expires>time.time():
                if peer not in live:
                    try:
                        info=peer_direct.capabilities(store,peer)
                        live[peer]=info["online"] and info["supported"]
                    except policy.ERRORS:
                        live[peer]=False
                if not live[peer]:
                    continue
            ids.append(mid)
            if len(ids)==256:
                break
    for mid in ids:
        # Mark before crossing databases. A crash between their commits must
        # not cause a possibly submitted request to be treated as unsent.
        with box.database(root,write=True) as db:
            expired=db.execute("SELECT payload FROM outbound WHERE id=? AND expires<=?",(mid,time.time())).fetchone()
            if expired:
                msg=box.unpack(expired[0])
                if msg["kind"] in ("receipt","decision"):
                    fresh,expires=peer_direct.renew_snapshot(msg)
                    db.execute("UPDATE outbound SET id=?,expires=?,attempted=0 WHERE id=?",(fresh,expires,mid))
                    mid=fresh
            db.execute("UPDATE outbound SET attempted=1 WHERE id=? AND attempted=0 AND expires>?",(mid,time.time()))
        with box.database(root,write=True) as db:
            record=db.execute("SELECT * FROM outbound WHERE id=?",(mid,)).fetchone()
            if not record:
                continue
            msg=box.unpack(record["payload"])
            peer=record["peer"]
            # Keep the owner lock until enqueue commits. An interrupted
            # transfer can be retried with exactly the same transport id.
            if time.time()<record["expires"]:
                try:
                    peer_direct.enqueue(store,peer,mid,msg,expires=record["expires"])
                except policy.ERRORS:
                    continue
            elif msg["kind"] in ("receipt","decision"):
                # Expiry between transactions. Renew on the next pass.
                continue
            elif msg["kind"]=="request" and not record["attempted"]:
                row=box.find(db,msg["source"],mid)
                if row["status"]=="sending":
                    box.change(db,row,"expired",notify=False,status="expired",ended=time.time(),
                               reason="直发过期，尚未取得接单回执。")
            db.execute("DELETE FROM outbound WHERE id=?",(mid,))

def _stop_received(root,row):
    """Check the gap between the last ingestion pass and claiming/starting a job."""
    if row["flow"]!="in":
        return False
    store=peer_store.Store(root)
    packet=peer_direct.cancellation(store,row["source"],row["id"])
    if packet is None:
        return False
    receive(store,packet)
    peer_direct.handled(store,packet["peer"],packet["message_id"])
    return True


def _next(root):
    with box.database(root) as db:
        keys=list(db.execute("SELECT source,id FROM messages WHERE status='queued' AND flow!='out' ORDER BY created"))
    for key in keys:
        item=box.fetch(root,*key)
        if item["status"]!="queued":
            continue
        try:
            msg=box.payload(item)
            policy.current(root,item,online=True)
            policy.check_target(root,item["project"],msg,incoming=item["flow"]=="in")
            if _stop_received(root,item):
                continue
            problem=None
        except policy.Unavailable:
            if item["expires"]>time.time():
                continue
            problem="expired"
        except policy.ERRORS:
            problem="blocked"
        with box.database(root,write=True) as db:
            row=box.find(db,*key)
            if row["status"]!="queued":
                continue
            now=time.time()
            if now>=row["expires"]:
                box.change(db,row,"expired",status="expired",ended=now,reason="超过接单时限，未启动。")
            elif problem or row["fingerprint"]!=item["fingerprint"]:
                box.change(db,row,"unavailable",status="blocked",ended=now,
                           reason="项目、授权、能力或目标已变化，本次未执行。")
            else:
                return box.change(db,row,"accepted",status="running",started=now,seen=now)
    return None


def _run(root,row,stop):
    source,rid=box.key(row)
    result=None
    def cancelled():
        if stop.is_set():
            return True
        current=box.fetch(root,source,rid)
        if current["cancelled"] or current["status"]!="running":
            return True
        policy.current(root,current)
        return False
    try:
        msg=box.payload(row)
        data=peer_project.build(**msg["bundle"]) if msg["bundle"] else None
        if cancelled() or _stop_received(root,row):
            raise owner_runner.Cancelled()
        result=owner_runner.run(root,row["project"],row["agent"],msg["action"],row["mode"],msg["body"],data,cancelled)
        box.package(msg,result)
        status,reason="complete",""
    except owner_runner.Reject as exc:
        status,reason="blocked",str(exc)
    except owner_runner.Uncertain as exc:
        status,reason=exc.kind,str(exc)
    except owner_runner.Cancelled:
        status,reason="unknown","执行中断，状态待核对。"
    except Exception:
        status,reason="unknown","未收到可核对的完整结果，请检查本轮状态和用量。"
    with box.database(root,write=True) as db:
        current=box.find(db,source,rid)
        if current["status"]!="running":
            return
        try:
            policy.current(root,current)
        except policy.ERRORS:
            status,reason="revoked","无法核对当前授权，已停止交付。"
        if current["cancelled"]:
            status,reason="cancelled","已中止本轮交付，已启动的模型可能消耗额度。"
        elif stop.is_set():
            status,reason="unknown","服务关闭，执行状态待核对。未自动重试。"
        box.change(db,current,status,status=status,ended=time.time(),reason=reason,
                   result=box.pack(result) if status=="complete" else None)

class Engine:
    """Lifetime is bound to one overlay. No request launches a shell or owns the worker."""

    def __init__(self,root):
        self.root=Path(root).resolve()
        self.stop=threading.Event()
        self.wake=threading.Event()
        self.thread=self.worker=None
        self.guard=threading.Lock()
        self.lock=None
        self.next_lease=0
        self.problem=""

    def activate(self):
        with self.guard:
            require(not self.stop.is_set(),"服务正在关闭。")
            if self.lock is not None:
                return
            folder=box.location(self.root)
            folder.mkdir(mode=0o700,exist_ok=True)
            peer_store._safe(folder,True)
            path=folder/"engine.lock"
            fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
            try:
                peer_store._safe(path,False)
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with box.database(self.root,write=True) as db:
                    _recover(db)
                self.lock=fd
            except Exception:
                os.close(fd)
                raise

    def _execute(self,row):
        try:
            _run(self.root,row,self.stop)
        except Exception:
            # The claim is durable. A database outage cannot cause a retry.
            self.problem="有执行结果未能落库，请保留现场并核对。"
        finally:
            self.next_lease=0
            self.wake.set()

    def tick(self):
        paired=peer_store.enabled(self.root)
        if not (paired or self.lock is not None or box.exists(self.root)):
            return
        self.activate()
        store=None
        if paired:
            try:
                store=peer_store.Store(self.root)
                store.active()
                if time.monotonic()>=self.next_lease:
                    all_targets=owner_runner.targets(self.root,store.node["project"])
                    peer_direct.advertise(store,[r for r in all_targets if r["action"] in peer_model.PROJECTS])
                    self.next_lease=time.monotonic()+7
                _ingest(store)
            except policy.ERRORS:
                store=None
                self.problem="设备直发暂不可用，请核对配对、权限和项目状态。"
        if not self.stop.is_set() and not (self.worker and self.worker.is_alive()):
            row=_next(self.root)
            if row:
                self.worker=threading.Thread(target=self._execute,args=(row,),daemon=True,name="collab-owner-run")
                self.worker.start()
                self.next_lease=0
        if store:
            _flush(store)

    def loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.tick()
            except policy.ERRORS:
                self.problem="所有者服务暂不可用，请检查本机权限和消息库。"
            self.wake.wait(1.25)

    def start(self):
        self.thread=threading.Thread(target=self.loop,daemon=True,name="collab-owner")
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        for thread in (self.thread,self.worker):
            if thread:
                thread.join(timeout=5)
                if thread.is_alive():
                    return  # retain the exclusive lease until process exit
        with self.guard:
            if self.lock is None:
                return
            if peer_store.enabled(self.root):
                with contextlib.suppress(*policy.ERRORS):
                    peer_direct.advertise(peer_store.Store(self.root),[])
            os.close(self.lock)
            self.lock=None
