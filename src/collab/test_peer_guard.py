"""Synthetic sentinels only. Do not contact a model or network."""
import base64
import json
from urllib.parse import quote

from collab._test_vault import seed_grants
from collab import peer_guard as guard, peer_tasks, peer_worker, test_peers
from collab.peer_model import TASK, encode, pack

TOKEN = "sk-" + "placeholder" * 3


class Guard(test_peers.Nodes):
    def test_before_enqueue_and_no_value_in_errors(self):
        for raw in ("AWS_SECRET_ACCESS_KEY = " + "z"*38, "ASIA"+"X"*16,
                    base64.b64encode(("样例 " + TOKEN).encode()).decode(), TOKEN, "token = " + TOKEN, "password: " + "f" * 15,
                    "-----BEGIN " + "OPENSSH PRIVATE KEY-----", "https://user:" + "p" * 9 + "@example.invalid/",
                    "Bearer " + "q"*23, quote("api_key = " + "abcdef"), TOKEN.replace("-", "-\u200b"),
                    base64.b64encode(TOKEN.encode()).decode(), r'{"key":"\u0073k-' + "m"*31 + '"}'):
            with self.assertRaises(guard.SensitiveContent) as err:
                self.send(data=raw.encode())
            self.assertNotIn(raw, str(err.exception))
            self.assertNotIn(TOKEN, str(err.exception))
        with self.assertRaises(guard.SensitiveContent):
            self.send(subject=TOKEN)
        self.assertFalse(self.a.dashboard()["jobs"])
        self.assertIsNone(self.a.outgoing(self.b.id)["event"])
        self.assertNotIn(TOKEN.encode(), self.a.file.read_bytes())

    def test_to_model_and_review(self):
        for spec in [(TOKEN, "approved", {}), ("ok", TOKEN, {}), ("ok", "approved", {"a.md":TOKEN})]:
            with self.assertRaises(guard.SensitiveContent):
                peer_tasks.build(spec[0], spec[1], "output.md", spec[2])
        ref, delivery = self.delivered()
        self.a.pickup(ref, delivery)
        with self.assertRaises(guard.SensitiveContent):
            self.a.pickup(ref, delivery, {"verdict":"accept", "comment":TOKEN})
        self.assertFalse(self.a.detail(ref)["review"])

    def test_existing_queue_rechecked(self):
        self.send()
        with self.a.tx() as db:
            row = db.execute("select payload from outbox").fetchone()
            event = json.loads(row[0])
            event["data"] = encode(TOKEN.encode())
            db.execute("update outbox set payload=?", (pack(event),))
        with self.assertRaises(guard.SensitiveContent):
            self.a.outgoing(self.b.id)

    def test_reject_generated_result_before_copy(self):
        seed_grants(self.a, self.b.id, [TASK], [])
        seed_grants(self.b, self.a.id, [], [TASK])
        ref = self.a.post(self.b.id, "核对", TASK, peer_tasks.build("核算", "结果", "r.json", {}))
        self.sync()
        self.b.decide_incoming(ref, True)
        self.sync()
        def reply(store, plan, data, stopped):
            return peer_tasks.output(plan, data, TOKEN)
        self.assertTrue(peer_worker.work_one(self.b, task_fn=reply))
        self.sync()
        job = self.a.detail(ref)
        self.assertEqual(job["state"], "failed")
        self.assertNotIn(TOKEN, pack(job))
        self.assertFalse((self.b.path/"copies"/ref["run_id"]).exists())

    def test_allowed(self):
        for s in ("task-" + "a"*20, "统计 token 消耗", "检查登录状态", "A,18,7\n", "分析授权方式", "a"*256, "提示服务异常"):
            guard.inspect(s)
