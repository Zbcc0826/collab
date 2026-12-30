"""跨机任务流：临时目录成对 store 与内存传输，不访问网络、不调用模型。"""
from __future__ import annotations

import secrets
import tempfile
import unittest
from pathlib import Path

from collab._test_vault import seed_pair
from collab import peer_tasks
from collab.peer_model import TASK, pack
from collab.peer_store import Store

# 验收通过意见。
ACCEPT = {"verdict": "accept", "comment": "合计正确"}
# 固定任务示例：提示、标准、交付名与输入附件。
PROMPT, CRITERIA, FILENAME = "核对库存", "合计正确", "result.md"
FILES = {"input.csv": "n\n2\n4\n"}
ANSWER, SUBJECT = "合计 6\n", "核对库存"


def pump(a, b):
    """排空两端出站队列，模拟已配对传输。"""
    for _ in range(256):
        out = a.outgoing(b.id)
        b.incoming(a.id, out)
        reply = b.outgoing(a.id)
        a.incoming(b.id, reply)
        if not out["seq"] and not reply["seq"]:
            return
    raise AssertionError("queues failed to drain")


def connect(a, b):
    """两端显式白名单 TASK。"""
    key = secrets.token_bytes(32)
    seed_pair(a, b.id, b.node["label"], key, [TASK], [TASK])
    seed_pair(b, a.id, a.node["label"], key, [TASK], [TASK])


class PeerTaskFlowTests(unittest.TestCase):
    def setUp(self):
        from collab._test_vault import mock_vault
        mock_vault(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.a = self.node("a", "sender")
        self.b = self.node("b", "remote", self.a.node["uid"])
        connect(self.a, self.b)

    def node(self, folder, name, uid=None):
        """初始化启用 Cursor 的独立节点。"""
        path = self.root / folder
        path.mkdir()
        return Store.init(path, name, "default", cursor=True, uid=uid)

    def payload(self, files=None):
        """按契约编码任务字节。"""
        return peer_tasks.build(PROMPT, CRITERIA, FILENAME, dict(FILES if files is None else files))

    def send(self, data=None, **kwargs):
        return self.a.post(self.b.id, SUBJECT, TASK, self.payload() if data is None else data, **kwargs)

    def sync(self):
        pump(self.a, self.b)

    def arrive(self, **kwargs):
        """真实派单后须停在待审批，且不可领取。"""
        ref = self.send(**kwargs)
        self.sync()
        self.assertEqual(self.b.detail(ref)["state"], "waiting")
        self.assertIsNone(self.b.claim())
        return ref

    def approve_claim(self, ref):
        """许可一次后手动领取。"""
        self.b.decide_incoming(ref, True)
        with self.assertRaises(ValueError):
            self.b.decide_incoming(ref, True)
        job = self.b.claim()
        self.assertIsNotNone(job)
        self.assertIsNone(self.b.claim())
        return job

    def finish_ok(self, ref, job):
        """用约定输出模拟响应并同步交付。"""
        plan, content = job
        files = peer_tasks.output(plan, content, ANSWER)
        self.assertEqual(files[FILENAME], ANSWER.encode())
        self.b.finish(ref, files=files)
        self.sync()

    def test_dispatch_approve_deliver_pickup_and_review(self):
        src = dict(FILES)
        data = self.payload(src)
        src["input.csv"] = "tampered\n"
        ref = self.arrive(data=data)
        self.assertEqual(self.a.detail(ref)["state"], "waiting")
        self.assertNotIn("input.csv", pack(self.a.dashboard()))
        job = self.approve_claim(ref)
        self.assertEqual(job[1], data)
        self.finish_ok(ref, job)
        detail = self.a.detail(ref)
        self.assertEqual((detail["state"], detail["files"][FILENAME]), ("done", ANSWER))
        receipt = detail["delivery"]
        self.a.pickup(ref, receipt)
        self.a.pickup(ref, receipt, ACCEPT)
        self.sync()
        self.assertEqual(self.b.detail(ref)["review"], ACCEPT)

    def test_decline_fail_cancel_retry_need_new_approval(self):
        declined = self.arrive()
        self.b.decide_incoming(declined, False)
        self.sync()
        self.assertEqual(self.a.detail(declined)["state"], "cancelled")
        failed = self.arrive()
        self.b.decide_incoming(failed, True)
        self.b.claim()
        self.b.finish(failed, reason="合计不符")
        self.sync()
        self.assertEqual(self.a.detail(failed)["state"], "failed")
        cancelled = self.arrive()
        self.b.decide_incoming(cancelled, True)
        self.a.cancel(cancelled)
        self.sync()
        self.assertEqual(self.b.detail(cancelled)["state"], "cancelled")
        for old in (declined, failed, cancelled):
            nxt = self.a.retry(old)
            self.assertEqual(nxt["call_id"], old["call_id"])
            self.assertNotEqual(nxt["run_id"], old["run_id"])
            self.sync()
            self.assertEqual(self.b.detail(nxt)["state"], "waiting")
            self.assertIsNone(self.b.claim())

    def test_expired_permit_same_subject_retry_and_isolation(self):
        first = self.arrive(request_id="call_" + "1" * 32)
        self.assertEqual(first, self.send(request_id="call_" + "1" * 32))
        other = self.payload({"input.csv": "n\n9\n"})
        second = self.send(data=other, request_id="call_" + "2" * 32)
        self.sync()
        self.assertNotEqual(first["call_id"], second["call_id"])
        self.assertEqual(self.b.detail(first)["plan"]["subject"], SUBJECT)
        self.assertEqual(self.b.detail(second)["plan"]["subject"], SUBJECT)
        self.b.decide_incoming(first, True)
        with self.b.tx() as db:
            db.execute("UPDATE jobs SET updated=updated-301 WHERE run_id=?", (first["run_id"],))
        self.assertIsNone(self.b.claim())
        self.sync()
        self.assertEqual((self.a.detail(first)["started"], self.a.detail(first)["state"]), (0, "cancelled"))
        nxt = self.a.retry(first)
        self.sync()
        self.assertEqual(self.b.detail(nxt)["state"], "waiting")
        self.assertIsNone(self.b.claim())
        self.assertEqual(self.b.detail(second)["state"], "waiting")
        job = self.approve_claim(second)
        self.assertEqual(job[1], other)
        self.finish_ok(second, job)
        back = self.b.post(self.a.id, SUBJECT, TASK, self.payload())
        self.sync()
        self.assertEqual(self.a.detail(back)["state"], "waiting")
        self.assertIsNone(self.a.claim())


if __name__ == "__main__":
    unittest.main()
