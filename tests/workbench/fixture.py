"""Throw-away mailbox, Git histories and three synthetic nodes. Also runs on unmodified 1.0."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from collab import projects, registry, worktrees, peer_model, peer_project
from collab._test_vault import install, seed_pair
from collab.peer_store import Store
from collab.overlay.server import OverlayServer
from collab.test_overlay_history import iso, write

# title, actor, state, minutes before snapshot, task description
CASES = [
    ("校对发布说明的快捷键表", "agy", "accept", 137, "对照键盘映射检查两处快捷键说明。"),
    ("历史文档的编码兼容", "cursor-cli", "error", 124, "覆盖旧版 GBK 和空白行，保留原文。"),
    ("为索引加入增量更新", "codex", "accept", 116, "按文档指纹更新倒排索引，未更改的文件跳过。"),
    ("校验离线模式的缓存", "cursor-grok", "revise", 87, "复现缓存失效，检查断网后回到文档的行为。"),
    ("整理首次启动指引", "gemini", "pending", 77, "写清楚本地导入和新建目录的差别。"),
    ("修复撤销后的光标偏移", "codex", "retry", 63, "中文输入后撤销两次，光标应该回到同一字符。"),
    ("导出 PDF 时保留脚注", "cursor-claude", "done", 52, "保留脚注序号及跳回正文的锚点。"),
    ("在窄窗口折叠工具栏", "agy", "accept", 45, "在 320 和 375 像素下检查常用操作是否仍可访问。"),
    ("复查引用链接与示例", "cursor-cli", "timeout", 39, "跳过外部 URL，仅检查内部章节锚点。"),
    ("添加键盘切换文档标签", "cursor-grok", "running", 26, "切换时保留滚动位置与选区。"),
    ("对齐搜索结果高亮位置", "codex", "revise", 21, "在多字节和大小写混合文本上验证命中区间。"),
    ("验证大文档首屏延迟", "agy", "pending", 15, "冷启动加载大文档，报告耗时和峰值内存。"),
    ("合并中英文索引结果", "cursor-claude", "running", 10, "按来源去重，保留最近打开顺序。"),
    ("补齐索引迁移说明", "agy", "pending", 7, "记录迁移失败时恢复旧索引的方法。"),
    ("测试移动端只读预览", "cursor-cli", "running", 3, "窄屏滚动时不应触发编辑工具。"),
]
DOCS = (1, 5, 9, 14)
REMOTE = [(2, "同步示例文档的目录结构", 72), (3, "复验跨设备导出的内容", 12)]
ACTOR_NAMES = (("cursor-grok", "Gr", "Cursor Grok"), ("cursor-claude", "Cl", "Cursor Claude"))
TRACKED = "search.py"
LONG_BRANCH = "feature/document-search/normalize-incremental-index-and-fallback-for-legacy-encoding"


def git(cwd, *args):
    return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                    "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, text=True,
                                   stderr=subprocess.PIPE, timeout=12).strip()


def seed_tree(root, repo):
    git(repo, "init", "--template=", "-b", "main", ".")
    (repo / TRACKED).write_text("def position(text, term):\n    return text.find(term)\n", encoding="utf-8")
    (repo / "test_search.py").write_text(
        "import unittest\nfrom search import position\n\nclass Search(unittest.TestCase):\n"
        "    def test_index(self):\n        self.assertEqual(position('ABC', 'a'), 0)\n")
    git(repo, "add", "--", TRACKED, "test_search.py")
    git(repo, "commit", "-m", "Search baseline")
    folder = root / "projects/default"
    folder.mkdir(parents=True, exist_ok=True)
    registry.write_json(folder / "workbench-trees.json", dict(repo_root=str(repo), target_ref="main"))
    extra = root.parent / "manual"
    git(repo, "worktree", "add", "-b", LONG_BRANCH, str(extra), "HEAD")
    (extra / "notes.txt").write_text("Validate the migration separately.\n")


def task_id(n):
    return "editor-call-%04d" % n


def task_ref(n):
    return dict(origin="local", call_id=task_id(n))


def add_call(root, repo, docs, now, n, case):
    subject, agent, state, age, body = case
    project = docs if n in DOCS else "default"
    sender = "agy" if agent == "codex" else "codex"
    stamp = now - 60 * age
    key = task_id(n)
    call = dict(cli=None if agent == "gemini" else agent, cwd=str(repo if project == "default" else root / "manual"),
                dispatch_mode="manual", timeout_sec=1200)
    row = {"from": sender, "to": agent, "project": project, "subject": subject, "body": body,
           "call": call, "visibility": "participants", "status": "pending", "runs": []}
    if state == "pending":
        write(root, key, stamp, **row)
        return
    states = ["timeout", "done"] if state == "retry" else [state]
    for seq, outcome in enumerate(states, 1):
        run = "run_%06d%02d" % (n, seq)
        status = {"timeout": "error", "accept": "done", "revise": "done"}.get(outcome, outcome)
        code = {"timeout": 124, "error": 1, "running": None}.get(outcome, 0)
        summary = {"timeout": "执行超时，尚未产出完整报告。", "error": "旧编码转换失败，缺少样例对照。",
                   "running": "已加载样例，正在逐项核对。", "revise": "首轮修改已交付，等待复核。"
                   }.get(outcome, "已核对样例，结果见本轮交付。")
        start = stamp + 5 + (seq-1)*1450
        end = start + (1200 if outcome == "timeout" else 85)
        record = dict(run_id=run, managed=True, status=status,
                      created_at=iso(start-1), started_at=iso(start), summary=summary, exit_code=code)
        folder = root / "projects" / project / "artifacts" / key / "runs" / run
        folder.mkdir(parents=True, exist_ok=True)
        if status != "running":
            output = folder / "output.txt"
            record.update(finished_at=iso(end), artifact_available=True, artifact_path=str(output.relative_to(root)))
            output.write_text("%s\n\n%s\n%s\n" % (subject, summary, run), encoding="utf-8")
            snap, log = folder / "snapshot.txt", folder / "runner.log"
            snap.write_bytes(output.read_bytes())
            log.write_text("检查合成样例 · %s\n退出码 %d\n" % (run, code))
            record.update(snapshot_id="snap_" + hashlib.sha256(snap.read_bytes()).hexdigest()[:16],
                          snapshot_path=str(snap.relative_to(root)), runner_log_path=str(log.relative_to(root)))
            call["output_path"] = str(output)
            if outcome in ("accept", "revise") or seq < len(states):
                record.update(acked_at=iso(end+9), acked_by=sender)
        if n in (3, 4, 6, 10, 11):
            call["worktree"] = True
            wt = worktrees.create_worktree(root, project, key, run, repo, base_ref="main")
            path = Path(wt["path"])
            if n in (3, 10, 11):
                (path / TRACKED).write_text("def position(text, term):\n    return text.lower().find(term.lower())\n")
            if n == 3:
                git(path, "add", "--", TRACKED)
                git(path, "commit", "-m", "Normalize index lookup")
            if n == 11:
                (path / "broken-case.txt").write_text("中文大小写 12\n")
            wt.update(worktrees.inspect_worktree(wt))
            if n == 4:
                path.rename(root.parent / "displaced")
            record.update(worktree=wt)
            row["worktree"] = wt
        row["runs"].append(record)
        for attr in ("status", "started_at", "finished_at", "exit_code", "summary"):
            row[attr] = record.get(attr)
        if status == "running":
            row["active_run_id"] = run
        else:
            write(root, "report-%02d-%d" % (n, seq), end, kind="report", project=project,
                  subject="回执：" + subject, body=summary, relates_to=key, call=None,
                  report=dict(target_id=key, run_id=run, status=status, exit_code=code, summary=summary),
                  **{"from": agent, "to": sender})
    write(root, key, stamp, **row)
    if state in ("accept", "revise"):
        reason = "已核对样例与交付内容。" if state == "accept" else "请补充断点恢复用例，再提交一次。"
        write(root, "review-%02d" % n, end+15, kind="review", project=project,
              subject="复核：" + subject, body=reason, relates_to=key, call=None,
              review=dict(target_id=key, verdict=state, comment=reason),
              accepted_run_ids=[run] if state == "accept" else [], **{"from": sender, "to": agent})


def node(folder, label, seq):
    folder.mkdir()
    for agent, short, full in ACTOR_NAMES:
        registry.register(folder, registry.record(agent, short, full))
    store = Store.init(folder, label, "default", cursor=True, uid="p-" + "1" * 28)
    with store.tx() as db:
        db.execute("UPDATE node SET id=?", ("node_" + str(seq)*32,))
    return Store(folder)


def dataset(home, now):
    local = node(home / "local", "开发机", 1)
    root = local.root
    os.environ["COLLAB_ROOT"] = str(root)
    repo, docs = home / "editor", root / "manual"
    repo.mkdir()
    docs.mkdir()
    projects.update_project(root, "default", name="北辰编辑器", cwd=str(repo))
    pid = projects.create_project(root, "发布手册", cwd=str(docs))["id"]
    seed_tree(root, repo)
    for n, case in enumerate(CASES, 1):
        add_call(root, repo, pid, now, n, case)
    group = dict(id="search", title="全文检索", goal="稳定定位中英文搜索结果", acceptance="覆盖 Unicode 与离线场景",
                 tasks=[task_ref(3), dict(**task_ref(11), parent=task_ref(3)),
                        dict(**task_ref(12), dependencies=[task_ref(11), task_ref(13)]),
                        dict(**task_ref(13), dependencies=[task_ref(3)])])
    registry.write_json(root / "projects/default/task-groups.json", dict(version=1, groups=[group]))
    nodes = [local]
    for n, title, age in REMOTE:
        other = node(home / ("node%d" % n), "验证机", n)
        key = secrets.token_bytes(32)
        outbound = [peer_model.LINUX_PROJECT, peer_model.FILE]
        inbound = [*peer_model.MAC_TASKS, peer_model.FILE]
        seed_pair(local, other.id, other.node["label"], key, outbound, inbound)
        seed_pair(other, local.id, local.node["label"], key, inbound, outbound)
        data = peer_project.build("核对目录", "只改目录样例", {"index.txt": "abc"}, ["index.txt"],
                                  {"test_list.py": "import unittest\n"})
        with patch("collab.peer_model.time.time_ns", return_value=(now - age * 60) * 10**9), \
             patch("collab.peer_model.secrets.token_hex", return_value=str(n+3)*32):
            local.post(other.id, title, peer_model.LINUX_PROJECT, data, sender="codex",
                       request_id="call_" + str(n+1)*32)
        with local.tx() as db:
            db.execute("UPDATE jobs SET updated=created WHERE peer=?", (other.id,))
        nodes.append(other)
    return nodes, pid


def standard_env(home):
    os.environ.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                      GIT_AUTHOR_DATE="2026-12-29T06:50:00+00:00", GIT_COMMITTER_DATE="2026-12-29T06:50:00+00:00",
                      COLLAB_CODEX_PROBE="0", COLLAB_AGY_LIVE_QUOTA_DISABLE="1",
                      COLLAB_CODEX_SESSIONS_DIR=str(home / "none"))


def main():
    os.umask(0o077)
    now = int(sys.argv[1]) if len(sys.argv) > 1 else int(time.time())
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        home = Path(tmp).resolve()
        standard_env(home)
        stack.callback(install(str(home / "test-vault")).stop)
        nodes, docs = dataset(home, now)
        a, b, _ = nodes
        for fn, pct in (("_load_agy_live_quota", 75), ("_load_codex_live_quota", 54)):
            reading = dict(available=True, quota_5h_remaining_pct=pct, quota_week_remaining_pct=pct-19,
                           updated_at=iso(now-120), captured_at=iso(now-120))
            stack.enter_context(patch("collab.overlay.data."+fn, return_value=reading))
        if len(sys.argv) > 1:
            # Give the scan label the same wall clock as the page. Timeouts stay monotonic.
            try:
                from collab import workbench_trees
            except ImportError:
                pass  # The v1 baseline has no workbench.
            else:
                from unittest.mock import Mock
                clock = Mock(wraps=time)
                clock.time.return_value = now
                stack.enter_context(patch.object(workbench_trees, "time", clock))
        stop = threading.Event()

        def ping():
            while not stop.is_set():
                with a.tx() as db:
                    db.execute("UPDATE links SET last_seen=?,worker=1 WHERE id=?", (time.time(), b.id))
                stop.wait(2.0)

        thread = threading.Thread(target=ping, daemon=True)
        thread.start()
        with OverlayServer(a.root, 0, quiet=True) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                stamp = hashlib.sha256(json.dumps([now, CASES, DOCS, REMOTE, LONG_BRANCH,
                                                  git(home/"editor", "rev-parse", "HEAD")]).encode()).hexdigest()
                print(json.dumps(dict(url="http://127.0.0.1:%d" % server.server_address[1], docs=docs, now=now,
                                      dataset=stamp, count=len(CASES)+len(REMOTE))), flush=True)
                for raw in sys.stdin:
                    if raw.strip() == "arrive":
                        add_call(a.root, home / "editor", docs, now+60, 16,
                                 ("重新核查索引", "agy", "pending", 0, "重新测试"))
                        print("arrived", flush=True)
            finally:
                stop.set()
                thread.join(timeout=3)
                server.shutdown()


if __name__ == "__main__":
    main()
