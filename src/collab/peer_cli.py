"""Owner controls for the isolated peer mailbox. No public HTTP endpoint or generic command channel."""
from __future__ import annotations

import json
import sqlite3
import threading
import sys

from collab import peer_link, peer_worker
from collab.peer_model import ACTORS, require
from collab.peer_store import Store


def configure(sub):
    peer = sub.add_parser("peer", help="本机与已配对设备之间的受限协作")
    ops = peer.add_subparsers(dest="peer_command", required=True)
    init = ops.add_parser("init", help="在独立工作区初始化单个项目节点")
    init.add_argument("--project", required=True)
    init.add_argument("--label", required=True)
    init.add_argument("--uid", help="加入已知项目 UID")
    init.add_argument("--enable-cursor-test", "--enable-cursor", action="store_true",
                      help="允许本机作为 Cursor 执行端，各项能力需先授权")
    pair = ops.add_parser("pair", help="经已验证 SSH 邀请已初始化的设备")
    pair.add_argument("--host", required=True)
    pair.add_argument("--directory", required=True)
    pair.add_argument("--peer", required=True)
    pair.add_argument("--send-cursor-test", action="store_true")
    pair.add_argument("--receive-cursor-test", action="store_true")
    pair.add_argument("--send-task", action="store_true", help="可向对方发送自定义 Cursor 单")
    pair.add_argument("--receive-task", action="store_true", help="申请在本机自动处理 Cursor 任务")
    pair.add_argument("--video", action="store_true", help="双向开放基准片合成与复验")
    enable = ops.add_parser("enable", help="申请扩大设备权限，任一端完成身份验证后生效")
    enable.add_argument("--peer", required=True)
    enable.add_argument("--send", action="append", default=[], choices=ACTORS)
    enable.add_argument("--receive", action="append", default=[], choices=ACTORS)
    secure = ops.add_parser("secure", help="将旧版凭据迁移到本机系统凭据库")
    secure.add_argument("--check", action="store_true", help="仅统计当前工作区的模型绑定是否存在")
    secure.add_argument("--previous-workspace", help="可选，已变为符号链接的原工作区绝对路径，仅限同一工作区")
    ops.add_parser("requests", help="查看授权状态，不可在命令行确认")
    ops.add_parser("enroll", help="仅供已验证的 SSH 配对入口使用")
    for name in ("serve", "sync", "revoke"):
        op = ops.add_parser(name)
        op.add_argument("--peer", required=True)
    ops.add_parser("info")
    ops.add_parser("daemon", help="无桌面时在前台接单并维护连接")
    listing = ops.add_parser("list")
    listing.add_argument("--before", type=int)
    listing.add_argument("--grouped", action="store_true", help="每个工单只显示最近的匹配轮次")
    listing.add_argument("--todo", action="store_true", help="只看待我处理的轮次")
    listing.add_argument("--device", help="只看此设备的工单")
    listing.add_argument("--direction", choices=("in", "out"), help="收到或发出的工单")
    listing.add_argument("--query", help="按工单名称、工单号或轮次号查找")
    show = ops.add_parser("show", help="查看指定轮次")
    reconcile = ops.add_parser("reconcile", help="执行端核实异常进程已退出后标记为失败，不重启也不授予权限")
    for key in ("origin", "call-id", "run-id", "plan-id"):
        for operation in (show, reconcile):
            operation.add_argument("--" + key, required=True)
    bridge = ops.add_parser("agent", help="本机 Agent 兼容入口，从标准输入读取跨设备 MCP 参数 JSON")
    bridge.add_argument("--agent", required=True)
    bridge.add_argument("operation", choices=("guide", "context", "post_call", "show_message",
                                               "run", "wait", "pickup", "post_review", "cancel"))


def execute(root, args):
    mode = args.peer_command
    if mode == "init":
        if args.enable_cursor_test:
            require(peer_worker.cursor_binary(), "找不到 Cursor CLI，无法开启只读样题")
        return Store.init(root, args.label, args.project, args.enable_cursor_test, args.uid).identity()
    if mode == "secure":
        from collab import helper_models, peer_store
        if args.check:
            return helper_models.binding_status(root, args.previous_workspace)
        return dict(pairs=Store(root).secure() if peer_store.enabled(root) else 0,
                    models=helper_models.secure(root, args.previous_workspace))
    store = Store(root)
    if mode == "requests":
        from collab import peer_consent
        return peer_consent.statuses(store)
    if mode == "agent":
        from collab.mcp_server import CollabMCPServer
        from collab.peer_agents import routed
        raw = sys.stdin.buffer.read(800001)
        require(len(raw) <= 800000, "Agent 请求过大")
        payload = json.loads(raw or b"{}")
        tool = "collab_" + args.operation
        require(isinstance(payload, dict) and (args.operation in ("guide", "context") or routed(tool, payload)),
                "此入口仅处理跨设备工单")
        value = CollabMCPServer(root, default_agent=args.agent).call_tool(tool, payload)
        if value.get("isError"):
            raise ValueError(value["content"][0]["text"][:500])
        return value.get("structuredContent", {})
    if mode == "info":
        return store.identity()
    if mode == "pair":
        return peer_link.pair(store, args.host, args.directory, args.peer,
                              args.send_cursor_test, args.receive_cursor_test, send_task=args.send_task,
                              receive_task=args.receive_task, video=args.video)
    if mode == "enable":
        return store.enable(args.peer, args.send, args.receive)
    if mode == "enroll":
        return peer_link.enroll(store)
    if mode == "serve":
        peer_link.serve(store, args.peer)
        return None
    if mode == "daemon":
        runtime = peer_link.Runtime(root)
        runtime.start()
        try:
            runtime.stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            runtime.close()
        return None
    if mode == "sync":
        peer_link.dial(store, args.peer, threading.Event(), once=True)
        return store.dashboard()
    if mode == "list":
        return store.dashboard(args.before, grouped=args.grouped, todo=args.todo, device=args.device,
                               direction=args.direction, query=args.query)
    if mode == "revoke":
        store.deactivate(args.peer)
        return {"revoked":args.peer}
    require(mode in ("show", "reconcile"))
    ref = {k:vars(args)[k] for k in ("origin","call_id","run_id","plan_id")}
    if mode == "reconcile":
        store.reconcile(ref)
    return store.detail(ref)


def command(root, args):
    try:
        value = execute(root, args)
    except sqlite3.Error:
        raise ValueError("设备队列不可写、忙碌或损坏") from None
    except EOFError:
        return 0
    if value is not None:
        print(json.dumps(value, ensure_ascii=False))
    return 0
