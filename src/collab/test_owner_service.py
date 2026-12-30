"""Business state tests. Only disposable roots, fake authentication and synthetic executors."""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from collab import (mcp_server, owner_actions as actions, owner_mail, owner_policy as policy,
                    owner_runner, owner_service as service, owner_store as box, owner_view as view,
                    peer_checks, peer_direct as direct, peer_project, registry, schema, workbench_trees)
from collab._test_vault import mock_vault
from collab.overlay.workbench_api import Workbench
from collab.peer_model import CODEX, LINUX_PROJECT
from collab.peer_store import Store
from collab.test_owner_tree import CHANGES, HEAD_FILES, PATHS
from collab.test_peer_direct import mid, pair, round_trip, target
from collab.test_workbench_tasks import Workspace


def send(i=1,mode="note",**overrides):
    data=dict(id=mid(i),op="send",mode=mode,project="default",subject="核对库存",body="A 库存为 11，B 为 10。",
              agent="codex",device="local",files=None,link=None)
    return dict(data,**overrides)


def operation(row,op,i,**fields):
    data=dict(id=mid(i),op=op,project=row["project"],request=row["id"],source=row["source"],
              run_id=row["run_id"],snapshot_id=row["snapshot_id"],
              feedback="总计为 21，已核实。" if op in ("accept","revise","reject") else "")
    return dict(data,**fields)


def verify(root,draft,approved=None):
    return actions.commit(root,draft,approved or actions.prepare(root,draft),
                          "synthetic-proof",threading.Event())


def fake_result(*_):
    return dict(answer="总计 21。",changes=None,results=[])


def fake_tests(bundle,changes,cancelled):
    return [dict(file=n,runner=peer_project.framework(n),state="passed",total=2,passed=2,failed=0,skipped=0)
            for n in sorted(peer_project.parse(bundle)["tests"])]


class Owned(Workspace):
    def use(self,subject,attr,**opts):
        manager=patch.object(subject,attr,**opts)
        self.addCleanup(manager.stop)
        return manager.start()

    def engine(self,root=None):
        engine=service.Engine(root or self.root)
        self.addCleanup(engine.close)
        engine.activate()
        return engine

    def setUp(self):
        super().setUp()
        self.targets=self.use(owner_runner,"targets",return_value=[target(CODEX)])
        self.runner=self.use(owner_runner,"run",side_effect=fake_result)
        self.node=self.engine()

    def task(self,row):
        return view.task_detail(self.root,row["project"],box.origin(row),row["call_id"],row["run_id"])

    def latest(self,row,root=None):
        return box.fetch(root or self.root,*box.key(row))

    def run_one(self,node=None):
        node=node or self.node
        node.tick()
        self.assertIsNotNone(node.worker)
        node.worker.join(4)
        self.assertFalse(node.worker.is_alive())
        self.assertFalse(node.problem,node.problem)


class OwnerMessages(Owned):
    def test_note_no_wakeup_explicit_locked_single_read(self):
        draft=send()
        row=verify(self.root,draft)
        self.node.tick()
        self.assertEqual(row["status"],"received")
        self.assertFalse(self.node.worker)
        self.runner.assert_not_called()
        self.assertEqual(schema.list_messages(self.root),[])
        self.assertEqual(Workbench(self.root).snapshot({})["total"],0)
        args=dict(project="default",source="local",id=draft["id"])
        for other in ("agy",None):
            bad=mcp_server.CollabMCPServer(self.root,default_agent=other)
            self.assertTrue(bad.call_tool("collab_owner_read",args)["isError"])
        mcp=mcp_server.CollabMCPServer(self.root,default_agent="codex")
        index=mcp.call_tool("collab_context",{})["structuredContent"]
        self.assertEqual(index["owner_unread"][0]["id"],draft["id"])
        self.assertNotIn(draft["body"],str(index))
        self.assertIsNone(self.latest(row)["seen"])
        self.assertTrue(mcp.call_tool("collab_owner_read",dict(args,**{"from":"owner"}))["isError"])
        result=mcp.call_tool("collab_owner_read",args)
        self.assertFalse(result["isError"],result)
        self.assertEqual(result["structuredContent"]["body"],draft["body"])
        seen=self.latest(row)["seen"]
        self.assertTrue(seen)
        self.assertEqual(owner_mail.read(self.root,"default","codex","local",row["id"])["seen"],seen)
        self.assertNotIn("owner_unread",mcp.call_tool("collab_context",{})["structuredContent"])
        self.runner.assert_not_called()

    def test_duplicate_submit_one_execution_and_immutable_pickup_review(self):
        draft=send(mode="question")
        approval=actions.prepare(self.root,draft)
        self.assertIn(draft["body"],approval["text"])
        with ThreadPoolExecutor(max_workers=5) as pool:
            rows=list(pool.map(lambda _:verify(self.root,draft,approval),range(10)))
        self.assertEqual(len({box.key(row) for row in rows}),1)
        row=rows[0]
        with self.assertRaises(ValueError):
            verify(self.root,dict(draft,body="改标题"))
        self.run_one()
        row=self.latest(row)
        self.assertEqual(row["status"],"complete",row["reason"])
        self.assertEqual(verify(self.root,draft,approval)["snapshot_id"],row["snapshot_id"])
        self.node.tick()
        self.runner.assert_called_once()
        task=self.task(row)
        self.assertEqual((task["execution"],task["delivery"],task["review"]),("已结束","待查收","未验证"))
        self.assertEqual(task["output"],"总计 21。")
        self.assertEqual(Workbench(self.root).snapshot({})["tasks"][0]["run_id"],row["run_id"])
        for command in (operation(row,"pickup",3,run_id="run_00000000"),operation(row,"pickup",4,snapshot_id=None),
                        operation(row,"accept",5),operation(row,"apply",6),operation(row,"cancel",7)):
            with self.assertRaises(ValueError):
                verify(self.root,command)
        picked=verify(self.root,operation(row,"pickup",2))
        self.assertEqual(self.task(picked)["review"],"未验证")
        self.assertEqual(self.task(picked)["delivery"],"已查收")
        verify(self.root,operation(picked,"accept",5))
        self.assertEqual(self.task(row)["review"],"通过")
        with self.assertRaises(ValueError):
            verify(self.root,operation(picked,"reject",6))
        self.assertEqual(len(view.messages(self.root,"default")["rows"]),1)

    def test_body_target_order_and_privilege_changes_invalidate_approval(self):
        draft=send(mode="task")
        approval=actions.prepare(self.root,draft)
        for fields in ({"body":"改写"},{"agent":"agy"},{"mode":"note"},{"project":"missing"},{"id":mid(2)},
                       {"device":"unknown"},{"link":{}},{"owner":True},{"from":"codex"},{"cwd":"."},
                       {"model":"api"},{"cli":"fake"},{"subject":"\u202e不安全"},{"body":"a\0b"}):
            with self.subTest(fields=fields),self.assertRaises((ValueError,LookupError)):
                verify(self.root,dict(draft,**fields),approval)
        self.targets.return_value=[target(CODEX,policy="different")]
        with self.assertRaises(ValueError):
            verify(self.root,draft,approval)
        self.targets.return_value=[target(CODEX,busy=True)]
        with self.assertRaises(ValueError):
            verify(self.root,draft,approval)
        self.assertEqual(verify(self.root,send(99))["status"],"received")
        self.node.tick()
        self.runner.assert_not_called()

    def test_queued_cancellation_or_lost_authority_never_start(self):
        row=verify(self.root,send(1,"task"))
        stale=dict(operation(row,"cancel",2),run_id="run_00000000")
        with self.assertRaises(ValueError):
            verify(self.root,stale)
        self.assertEqual(verify(self.root,operation(row,"cancel",2))["status"],"cancelled")
        other=verify(self.root,send(3,"question"))
        self.targets.return_value=[]
        self.node.tick()
        self.assertEqual(self.latest(other)["status"],"blocked")
        self.runner.assert_not_called()

    def test_adding_to_exact_running_task_never_steers_or_restarts(self):
        arrived,go=threading.Event(),threading.Event()
        def waiting(*_):
            arrived.set()
            go.wait(4)
            return fake_result()
        self.runner.side_effect=waiting
        row=verify(self.root,send(3,"task"))
        self.node.tick()
        self.assertTrue(arrived.wait(3))
        ref=dict(origin="owner_local",call_id=row["call_id"],run_id=row["run_id"])
        try:
            with self.assertRaises(ValueError):
                verify(self.root,send(6,"append",link=dict(ref,run_id="run_12345678")))
            note=verify(self.root,send(6,"append",link=ref))
            self.assertEqual(note["status"],"received")
            self.assertFalse(note["seen"])
            self.assertEqual(owner_mail.list_for(self.root,"default","codex")[0]["link"],ref)
            self.assertEqual(self.latest(row)["status"],"running")
            verify(self.root,operation(row,"cancel",7))
        finally:
            go.set()
            self.node.worker.join(4)
        self.runner.assert_called_once()
        self.assertEqual(self.latest(row)["status"],"cancelled")
        self.assertFalse(self.latest(row)["result"])
        with self.assertRaises(ValueError):
            verify(self.root,send(8,"append",link=ref))
        self.assertEqual(verify(self.root,send(9,"note",link=ref))["status"],"received")

    def test_restart_does_not_launch_claim_again_or_replace_results(self):
        row=verify(self.root,send(23,"question"))
        self.assertEqual(service._next(self.root)["status"],"running")
        second=service.Engine(self.root)
        with self.assertRaises(BlockingIOError):
            second.activate()
        self.node.close()
        recovering=self.engine()
        self.assertEqual(self.latest(row)["status"],"unknown")
        recovering.tick()
        self.runner.assert_not_called()
        subsequent=verify(self.root,send(24,"question"))
        self.run_one(recovering)
        self.assertNotEqual(self.latest(row)["run_id"],self.latest(subsequent)["run_id"])
        self.assertEqual(self.latest(row)["status"],"unknown")
        self.runner.assert_called_once()

    def test_expiry_before_claim_and_after_confirmation(self):
        data=send(mode="task")
        approval=actions.prepare(self.root,data)
        row=verify(self.root,data,approval)
        later=actions.prepare(self.root,send(2,"task"))
        with patch.object(time,"time",return_value=approval["message"]["expires"]+5):
            with self.assertRaises(ValueError):
                verify(self.root,send(2,"task"),later)
            self.node.tick()
        self.assertEqual(self.latest(row)["status"],"expired")
        self.runner.assert_not_called()

    def test_errors_uncertainty_and_sensitive_results_not_disclosed(self):
        for i,(err,status) in enumerate(((owner_runner.Reject("执行器正忙"),"blocked"),
                                (owner_runner.Uncertain("模型超时",kind="timeout"),"timeout"),
                                (RuntimeError("internal-debug-only"),"unknown")),1):
            self.runner.side_effect=err
            row=verify(self.root,send(i,"question"))
            self.run_one()
            self.assertEqual(self.latest(row)["status"],status)
            self.assertNotIn("internal-debug-only",str(self.task(row)))
        self.runner.side_effect=lambda *_:dict(fake_result(),answer="token"+"="+"f"*30)
        data=verify(self.root,send(10,"task"))
        self.run_one()
        self.assertFalse(self.latest(data)["result"])
        self.assertEqual(self.runner.call_count,4)

    def test_ordinary_mail_and_agent_tools_cannot_create_owner_records(self):
        mcp=mcp_server.CollabMCPServer(self.root,default_agent="codex")
        forged=dict(project="default",subject="冒充",body="owner",sender="owner",to="agy")
        self.assertTrue(mcp.call_tool("collab_post_call",forged)["isError"])
        self.assertTrue(mcp.call_tool("collab_owner_send",send())["isError"])
        self.post(subject="owner",body=json.dumps(send(27,"task")),call={})
        self.node.tick()
        self.assertEqual(view.messages(self.root,"default")["rows"],[])
        self.runner.assert_not_called()

    def test_path_and_schema_guards_and_pagination(self):
        for i in range(6):
            verify(self.root,send(i))
        page=view.messages(self.root,"default",limit=3)
        next_page=view.messages(self.root,"default",before=page["before"],limit=3)
        self.assertEqual([m["id"] for m in page["rows"]+next_page["rows"]],[mid(i) for i in reversed(range(6))])
        self.assertFalse(next_page["before"])
        db=box.location(self.root)/box.NAME
        self.assertEqual(db.stat().st_mode & 0o777,0o600)
        db.chmod(0o644)
        with self.assertRaises(ValueError):
            view.messages(self.root,"default")
        db.chmod(0o600)
        with box.database(self.root,write=True) as conn:
            conn.execute("PRAGMA user_version=91")
        with self.assertRaises(ValueError):
            view.messages(self.root,"default")


class TwoWay(Owned):
    def setUp(self):
        super().setUp()
        mock_vault(self)
        self.a=Store.init(self.root,"Linux","default",cursor=True)
        self.other=self.home/"peer"
        self.other.mkdir()
        registry.read(self.other)
        self.b=Store.init(self.other,"Mac","default",uid=self.a.node["uid"])
        pair(self.a,self.b)
        self.right=self.engine(self.other)
        self.targets.side_effect=lambda root,_:[target(CODEX if root==self.other else LINUX_PROJECT)]
        self.node.tick()
        self.right.tick()
        self.client=direct.Session(self.a,self.b.id,initiator=True,direct=False)
        self.addCleanup(self.client.close)
        self.server=direct.Session(self.b,self.a.id,initiator=False,direct=True)
        self.addCleanup(self.server.close)
        self.exchange(2)

    def exchange(self,n=8):
        for _ in range(n):
            service._flush(self.a)
            service._flush(self.b)
            round_trip(self.client,self.server)
            service._ingest(self.a)
            service._ingest(self.b)

    def test_only_symmetric_grant_exact_receiver_and_durable_read(self):
        first=verify(self.root,send(device=self.b.id))
        other=verify(self.other,send(agent="cursor-cli",device=self.a.id))
        self.assertFalse(first["delivered"])
        self.exchange()
        received=self.latest(first,self.other)
        self.assertEqual(received["peer"],self.a.id)
        self.assertTrue(self.latest(first)["delivered"])
        self.assertFalse(self.latest(first)["seen"])
        with self.assertRaises(PermissionError):
            owner_mail.read(self.other,"default","agy",*box.key(first))
        owner_mail.read(self.other,"default","codex",*box.key(first))
        self.exchange()
        self.assertTrue(self.latest(first)["seen"])
        self.assertFalse(self.latest(other,self.other)["seen"])
        self.assertEqual(len(view.messages(self.root,"default")["rows"]),2)
        self.node.tick()
        self.right.tick()
        self.runner.assert_not_called()
        self.assertEqual(schema.list_messages(self.root),[])

    def test_bidirectional_same_request_id_question_receipt_and_review(self):
        first=verify(self.root,send(10,"question",device=self.b.id))
        second=verify(self.other,send(10,"task",agent="cursor-cli",device=self.a.id))
        self.assertNotEqual(first["run_id"],second["run_id"])
        self.exchange()
        self.run_one()
        self.run_one(self.right)
        self.exchange()
        a,b=self.latest(first),self.latest(second,self.other)
        self.assertEqual([a["status"],b["status"]],["complete","complete"])
        self.assertEqual(self.runner.call_count,2)
        old=view.task_detail(self.other,"default",box.origin(a),a["call_id"],a["run_id"])
        self.assertEqual(old["device"],"local")
        self.assertEqual(self.task(a)["device"],self.b.id)
        self.assertEqual(self.task(a)["snapshot_id"],old["snapshot_id"])
        self.assertEqual(self.task(a)["review"],"未验证")
        with self.assertRaises(ValueError):
            verify(self.other,operation(a,"pickup",11))
        verify(self.root,operation(a,"pickup",11))
        self.exchange()
        self.assertTrue(self.latest(a,self.other)["picked"])
        self.assertFalse(self.latest(a,self.other)["verdict"])
        verify(self.root,operation(a,"accept",12))
        self.exchange()
        self.assertEqual(self.latest(a,self.other)["verdict"],"accept")
        self.assertEqual(self.task(b)["review"],"未验证")
        self.assertEqual(len(Workbench(self.root).snapshot({})["tasks"]),2)
        verify(self.root,send(15,"note",device=self.b.id,link=dict(
            origin=box.origin(a),call_id=a["call_id"],run_id=a["run_id"])))
        self.exchange()
        self.assertEqual(self.runner.call_count,2)
        self.assertEqual(box.fetch(self.other,self.a.id,mid(15))["status"],"received")

    def test_pre_delivery_cancel_tombstone_and_stale_receipt(self):
        original=verify(self.root,send(21,"task",device=self.b.id))
        msg=box.payload(original)
        cancel=dict(kind="cancel",**box.routing(msg),fingerprint=original["fingerprint"])
        service.receive(self.b,dict(peer=self.a.id,payload=cancel))
        self.exchange()
        self.assertEqual(self.latest(original,self.other)["status"],"cancelled")
        self.assertEqual(self.latest(original)["status"],"cancelled")
        self.right.tick()
        self.runner.assert_not_called()
        older=dict(kind="receipt",**box.routing(msg),seq=1,status="running",seen=None,delivered=None,started=None,
                   ended=None,reason="",result=None,fingerprint=original["fingerprint"])
        with self.assertRaises(ValueError):
            box.receipt(self.root,self.b.id,older)
        self.assertEqual(self.latest(original)["status"],"cancelled")

    def test_revocation_prevents_claim_content_and_new_actions(self):
        row=verify(self.root,send(90,"task",device=self.b.id))
        self.exchange()
        self.assertEqual(self.latest(row,self.other)["status"],"queued")
        self.b.deactivate(self.a.id)
        self.right.tick()
        self.runner.assert_not_called()
        with self.assertRaises(ValueError):
            view.detail(self.other,"default",*box.key(row))
        self.a.deactivate(self.b.id)
        with self.assertRaises(ValueError):
            verify(self.root,send(92,"task",device=self.b.id))
        self.assertEqual(view.messages(self.root,"default")["rows"][0]["device_status"],"已撤权")

    def test_offline_and_legacy_never_fall_back_to_local(self):
        self.client.close()
        self.server.close()
        with self.assertRaises(ValueError):
            verify(self.root,send(30,"question",device=self.b.id))
        self.client=direct.Session(self.a,self.b.id,initiator=True,direct=False)
        self.server=direct.Session(self.b,self.a.id,initiator=False,direct=False)
        self.addCleanup(self.client.close)
        self.addCleanup(self.server.close)
        self.exchange(2)
        self.assertIn("1.0",policy.targets(self.root,"default")[1]["reason"])
        with self.assertRaises(ValueError):
            verify(self.root,send(31,"task",device=self.b.id))
        self.runner.assert_not_called()

    def test_unsent_cancel_and_interrupted_transport_submission(self):
        first=verify(self.root,send(1,"question",device=self.b.id))
        verify(self.root,operation(first,"cancel",2))
        self.exchange()
        self.assertEqual(self.latest(first)["status"],"cancelled")
        with self.assertRaises(LookupError):
            self.latest(first,self.other)
        second=verify(self.root,send(3,"task",device=self.b.id))
        real=direct.enqueue
        def fail_after_enqueue(*args,**kwargs):
            real(*args,**kwargs)
            raise OSError("test interruption")
        with patch.object(direct,"enqueue",side_effect=fail_after_enqueue):
            service._flush(self.a)
        verify(self.root,operation(second,"cancel",4))
        self.assertNotEqual(self.latest(second)["status"],"cancelled")
        self.exchange()
        self.right.tick()
        self.assertEqual(self.latest(second,self.other)["status"],"cancelled")
        self.assertEqual(self.latest(second)["status"],"cancelled")
        self.runner.assert_not_called()

    def test_remote_files_reviewed_at_source_never_write_a_local_wt(self):
        source=seed_project(self)
        self.runner.side_effect=changes
        self.use(peer_checks,"run",side_effect=fake_tests)
        row=verify(self.root,send(41,"task",device=self.b.id,files=MANIFEST))
        self.assertNotIn(str(source),row["payload"])
        self.exchange()
        self.run_one(self.right)
        self.exchange()
        done=self.latest(row)
        self.assertEqual(done["status"],"complete",done["reason"])
        for i,op in enumerate(("pickup","verify","accept"),42):
            done=verify(self.root,operation(done,op,i))
            self.exchange()
            self.assertEqual(self.latest(row,self.other)["verdict"],done["verdict"])
        for root in (self.root,self.other):
            with self.assertRaises(ValueError):
                verify(root,operation(done,"apply",47))
            self.assertFalse(view.worktrees(root))
        self.assertEqual(done["verdict"],"accept")


MANIFEST=dict(PATHS,criteria="只调整合成样例并通过两类测试。")


def changes(root,project,agent,action,mode,body,bundle,cancelled):
    return dict(answer="已修改三个样例文件。",changes=CHANGES,results=fake_tests(bundle,CHANGES,cancelled))


def seed_project(case):
    import subprocess
    from collab import projects
    path=case.home/"project"
    path.mkdir()
    for name,text in HEAD_FILES.items():
        file=path/name
        file.parent.mkdir(parents=True,exist_ok=True)
        file.write_text(text)
    env=dict(PATH="/usr/bin:/bin:/usr/local/bin", HOME=str(case.home), GIT_CONFIG_NOSYSTEM="1",
             GIT_CONFIG_GLOBAL=os.devnull, GIT_CEILING_DIRECTORIES=str(case.home))
    for args in (("init","--template=","-b","main","."),("add","--all"),
                 ("-c","user.name=Fixture","-c","user.email=sample@example.invalid","commit","-m","baseline")):
        subprocess.run(["git",*args],cwd=path,env=env,check=True,capture_output=True,timeout=8)
    projects.update_project(case.root,"default",cwd=str(path))
    return path


class LocalWorktree(Owned):
    def setUp(self):
        super().setUp()
        self.source=seed_project(self)
        self.runner.side_effect=changes
        self.checks=self.use(peer_checks,"run",side_effect=fake_tests)

    def delivery(self):
        row=verify(self.root,send(1,"task",files=MANIFEST))
        self.run_one()
        self.assertEqual(self.latest(row)["status"],"complete")
        return verify(self.root,operation(self.latest(row),"pickup",2))

    def test_complete_delivery_requires_independent_verification_and_separate_wt_approval(self):
        done=self.delivery()
        data=view.detail(self.root,"default",*box.key(done),include_files=True)
        self.assertEqual(set(data["package"]),peer_project.NAMES)
        self.assertIn("value = 42",data["diff"])
        self.assertFalse(data["confirmed"])
        for op in ("apply","accept"):
            with self.assertRaises(ValueError):
                verify(self.root,operation(done,op,3))
        checked=verify(self.root,operation(done,"verify",3))
        self.checks.assert_called_once()
        self.assertEqual(checked["verification"],"passed")
        approved=verify(self.root,operation(done,"accept",4))
        self.assertEqual(approved["verdict"],"accept")
        self.assertFalse(view.worktrees(self.root))
        draft=operation(approved,"apply",5)
        preview=actions.prepare(self.root,draft)
        for name in CHANGES:
            self.assertIn(name,preview["text"])
        self.assertFalse(view.worktrees(self.root))
        applied=verify(self.root,draft,preview)
        self.assertEqual(applied["material"],"ready",applied["material_error"])
        item,=view.worktrees(self.root)
        self.assertEqual(item["id"],approved["call_id"])
        wt=Path(json.loads(applied["tree"])["path"])
        for name,content in CHANGES.items():
            if content is None:
                self.assertFalse((wt/name).exists())
            else:
                self.assertEqual((wt/name).read_text(),content)
        for name,text in HEAD_FILES.items():
            self.assertEqual((self.source/name).read_text(),text)
        self.assertFalse((self.source/"docs/new.md").exists())
        again=verify(self.root,draft,preview)
        self.assertEqual(again["tree"],applied["tree"])
        with self.assertRaises(ValueError):
            verify(self.root,operation(approved,"apply",6))
        scan=workbench_trees._scan(self.root,None)
        tree,=scan["trees"]
        self.assertEqual(tree["origin"],"owner_local")
        self.assertEqual(tree["run_id"],applied["run_id"])
        detail=workbench_trees.detail(self.root,"default",tree["id"],tree["call_id"],tree["run_id"])
        self.assertIn("value = 42",detail["diff"])
        self.assertEqual(self.task(applied)["review"],"通过")

    def test_different_evidence_never_passes_and_previous_attempt_cannot_override(self):
        row=self.delivery()
        def fewer(*args):
            return [dict(i,total=1,passed=1) for i in fake_tests(*args)]
        self.checks.side_effect=fewer
        row=verify(self.root,operation(row,"verify",3))
        self.assertEqual(row["verification"],"failed")
        with self.assertRaises(ValueError):
            verify(self.root,operation(row,"accept",4))
        row=verify(self.root,operation(row,"revise",5))
        self.assertEqual(row["verdict"],"revise")
        with self.assertRaises(ValueError):
            verify(self.root,operation(row,"apply",6))
        self.assertFalse(view.worktrees(self.root))

    def test_accepted_projection_rechecks_receipts_and_never_includes_private_material(self):
        row = self.delivery()
        row = verify(self.root,operation(row,"verify",3))
        row = verify(self.root,operation(row,"accept",4))
        board = Workbench(self.root)
        self.assertEqual(board.snapshot({})["tasks"][0]["review"],"通过")
        for column, bad in (("confirmed","stale"),("checks","[]"),("verified",None),("result",None),
                            ("snapshot_id","snap_"+"1"*32),("picked",None),("decided",None),("feedback",None)):
            with self.subTest(column=column):
                with box.database(self.root,write=True) as db:
                    db.execute(f"UPDATE messages SET {column}=?",(bad,))
                item, = view.messages(self.root,"default")["rows"]
                self.assertEqual(item["label"],"证据待核对")
                self.assertFalse(item["verdict"])
                self.assertFalse({"body","payload","result","checks","tree","feedback"} & set(item))
                task = self.task(row)
                self.assertEqual(task["review"], "未验证")
                self.assertEqual(task["evidence_count"], 0)
                self.assertEqual(board.snapshot({})["tasks"][0]["risk"], "unknown")
                with self.assertRaises(ValueError):
                    verify(self.root,operation(row,"apply",5))
                with box.database(self.root,write=True) as db:
                    db.execute(f"UPDATE messages SET {column}=?",(row[column],))
                self.assertEqual(self.task(row)["review"],"通过")

    def test_changing_revision_before_accept_blocks_approval(self):
        done=self.delivery()
        verified=verify(self.root,operation(done,"verify",3))
        draft=operation(verified,"accept",4)
        preview=actions.prepare(self.root,draft)
        with box.database(self.root,write=True) as db:
            db.execute("UPDATE messages SET confirmed='changed'")
        with self.assertRaises(ValueError):
            verify(self.root,draft,preview)
        self.assertFalse(self.latest(done)["verdict"])
