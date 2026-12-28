"""Owner controls for the isolated peer mailbox. No public HTTP endpoint or generic command channel."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from collab import deliveries, peer_link, peer_worker, registry
from collab.peer_model import ACTORS, CURSOR, FILE, TASK, RENDER, MAX_INPUT, VERDICTS, require
from collab.peer_store import Store


def configure(sub):
    peer = sub.add_parser("peer", help="本机与已配对设备之间的受限协作")
    ops = peer.add_subparsers(dest="peer_command", required=True)
    init = ops.add_parser("init", help="在独立工作区初始化单个项目节点")
    init.add_argument("--project", required=True)
    init.add_argument("--label", required=True)
    init.add_argument("--uid", help="加入已知项目 UID")
    init.add_argument("--enable-cursor-test", "--enable-cursor", action="store_true",
                      help="允许本机作为 Cursor 执行端，仍须单独授权每个动作和每轮执行")
    pair = ops.add_parser("pair", help="经已验证 SSH 邀请已初始化的设备")
    pair.add_argument("--host", required=True)
    pair.add_argument("--directory", required=True)
    pair.add_argument("--peer", required=True)
    pair.add_argument("--send-cursor-test", action="store_true")
    pair.add_argument("--receive-cursor-test", action="store_true")
    pair.add_argument("--send-task", action="store_true", help="可向对方发送自定义 Cursor 单")
    pair.add_argument("--receive-task", action="store_true", help="可在本机逐单确认自定义 Cursor 单")
    pair.add_argument("--video", action="store_true", help="双向开放基准片合成与复验")
    enable = ops.add_parser("enable", help="为已有设备添加动作，需在对端显式开通对应方向")
    enable.add_argument("--peer", required=True)
    enable.add_argument("--send", action="append", default=[], choices=ACTORS)
    enable.add_argument("--receive", action="append", default=[], choices=ACTORS)
    enable.add_argument("--owner-confirm", action="store_true", required=True)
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
    post = ops.add_parser("post", help="向指定设备派单")
    post.add_argument("--peer", required=True)
    post.add_argument("--subject", required=True)
    group = post.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", type=Path)
    group.add_argument("--text")
    group.add_argument("--cursor-test", action="store_true")
    group.add_argument("--task", help="给 Cursor 的任务说明，须另填 --criteria")
    group.add_argument("--shot", choices=("camera","subject"), help="5 秒镜头")
    post.add_argument("--start-x", type=int, default=256)
    post.add_argument("--end-x", type=int, default=1024)
    post.add_argument("--criteria")
    post.add_argument("--output-name", default="result.md")
    post.add_argument("--input-file", type=Path, action="append", default=[])
    post.add_argument("--request-id")
    post.add_argument("--confirm-send", action="store_true", required=True)
    for name in ("show", "allow", "decline", "retry", "cancel", "pickup", "review", "reconcile", "verify"):
        op = ops.add_parser(name)
        for key in ("origin", "call-id", "run-id", "plan-id"):
            op.add_argument("--"+key, required=True)
        if name in ("pickup", "review", "verify"):
            op.add_argument("--delivery-id", required=True)
            op.add_argument("--manifest-digest", required=True)
        if name == "verify":
            op.add_argument("--request-id", required=True, help="独立 call_ 派单标识")
        if name == "review":
            op.add_argument("--played", action="store_true", help="我已完整播放这一轮样片")
            op.add_argument("--verdict", choices=VERDICTS, required=True)
            op.add_argument("--comment", default="")
        if name in ("allow", "review", "retry", "reconcile", "verify"):
            op.add_argument("--owner-confirm", action="store_true", required=True)


def execute(root, args):
    mode = args.peer_command
    if mode == "init":
        if args.enable_cursor_test:
            require(peer_worker.cursor_binary(), "找不到 Cursor CLI，无法开启只读样题")
        return Store.init(root, args.label, args.project, args.enable_cursor_test, args.uid).identity()
    store = Store(root)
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
    if mode == "post":
        action = CURSOR if args.cursor_test else FILE
        if args.task is not None:
            from collab import peer_tasks
            require(len(args.input_file) <= peer_tasks.MAX_FILES, "每轮最多 8 个文件")
            files = {}
            for source in args.input_file:
                path = source.absolute()
                require(path.name not in files, "重复文件名")
                with registry.directory_fd(path.parent, create=False) as fd:
                    files[path.name] = deliveries._read_regular_file(
                        fd, path.name, max_bytes=peer_tasks.MAX_TASK).decode("utf8")
            action, data = TASK, peer_tasks.build(args.task, args.criteria, args.output_name, files)
        elif args.shot:
            from collab import peer_video
            action, data = RENDER, peer_video.render(args.shot, args.start_x, args.end_x)
        elif args.file:
            path = args.file.absolute()
            with registry.directory_fd(path.parent, create=False) as fd:
                data = deliveries._read_regular_file(fd, path.name, max_bytes=MAX_INPUT)
        else:
            data = (args.text or "").encode()
        return store.post(args.peer, args.subject, action, data, request_id=args.request_id)
    ref = {k:vars(args)[k] for k in ("origin","call_id","run_id","plan_id")}
    if mode == "cancel":
        store.cancel(ref)
    elif mode == "reconcile":
        store.reconcile(ref)
    elif mode == "retry":
        return store.retry(ref)
    elif mode in ("allow", "decline"):
        store.decide_incoming(ref, mode=="allow")
    elif mode == "verify":
        delivery = dict(delivery_id=args.delivery_id, manifest_digest=args.manifest_digest)
        return store.request_verification(ref, delivery, args.request_id)
    elif mode in ("pickup","review"):
        delivery = dict(delivery_id=args.delivery_id, manifest_digest=args.manifest_digest)
        review = dict(verdict=args.verdict, comment=args.comment) if mode == "review" else None
        if review and args.played:
            review["played"] = True
        store.pickup(ref, delivery, review)
    else:
        require(mode == "show")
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
