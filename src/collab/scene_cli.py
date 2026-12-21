"""本机用户的场景操作。外部路径只在本地命令行转成受限输入。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from collab import deliveries, plans, registry, scenes, schema


def scene_args(args) -> dict:
    if not args.preset:
        if args.groups is not None:
            raise ValueError("--groups 需要指定 --preset")
        return {}
    groups = scenes.PRESETS[args.preset]["default_groups"]
    if args.groups is not None:
        groups = [] if not args.groups.strip() else [g.strip() for g in args.groups.split(",")]
    return {"scene": dict(preset=args.preset, enabled_groups=groups, config_rev=getattr(args, "scene_rev", 0))}


def _file(path: Path) -> bytes:
    parent = schema.require_under_home(path.absolute().parent)
    with registry.directory_fd(parent, create=False) as directory:
        return deliveries._read_regular_file(directory, path.name, max_bytes=deliveries.MAX_FILE_BYTES)


def import_bundle(path: Path) -> dict:
    if path.is_symlink():
        raise ValueError("复验目录不能是链接")
    directory = schema.require_under_home(path.absolute())
    with registry.directory_fd(directory, create=False) as fd:
        manifest = deliveries._load_disk_manifest(fd)
        checked = deliveries._validate_manifest(manifest, project_id=manifest.get("project_id"),
                                               call_id=manifest.get("call_id"), run_id=manifest.get("run_id"))
        files = deliveries._verify_delivery_dir(fd, checked)
    return {**files, "source.json": plans.encode(checked)}


def intent_args(root: Path, args, call: dict) -> dict:
    if not args.action:
        if any((args.shot, args.media, args.bundle, args.timeline, args.source, args.source_run)):
            raise ValueError("请提供 --action")
        return {}
    intent = {"action": args.action}
    call["intent"] = intent
    if args.shot:
        intent["shot"] = args.shot
    if args.source or args.source_run:
        if not args.source or not args.source_run:
            raise ValueError("请成对提供 --source 与 --source-run")
        src = schema.find_message(root, args.source)[1]
        run = schema.get_run_record(src, args.source_run)
        if not run or not run.get("delivery"):
            raise ValueError("此轮没有文件交付")
        intent["source"] = plans.reference(run["delivery"])
    if args.timeline:
        return {"imported": {"timeline.json": _file(args.timeline)}}
    if args.media:
        return {"imported": {"preview.mp4": _file(args.media)}}
    if args.bundle:
        return {"imported": import_bundle(args.bundle)}
    return {}


def command(root: Path, args) -> int:
    if args.scene_command == "list":
        value = scenes.catalog()
    else:
        msg = schema.find_message(root, args.id)[1]
        if not (msg.get("call") or {}).get("plan"):
            raise ValueError("该工单没有受限执行计划")
        value = msg["call"]["plan"]
        if args.scene_command == "revise":
            args.action = value["action"]
            raw = {}
            options = intent_args(root, args, raw)
            value = plans.revise(root, args.id, args.expected_run_id, args.previous_plan, raw["intent"], **options)
        if args.scene_command == "export":
            run = schema.get_run_record(msg, args.run_id)
            if not run or run.get("status") != "done" or not run.get("delivery"):
                raise ValueError("此轮没有可导出的交付")
            files = plans.read_delivery(root, msg, run)
            value = run["delivery"]
            dest = args.dest.absolute()
            if dest.name in ("", ".", ".."):
                raise ValueError("请指定一个新的导出目录")
            parent = schema.require_under_home(dest.parent)
            with registry.directory_fd(parent, create=False) as directory:
                os.mkdir(dest.name, 0o700, dir_fd=directory)
                try:
                    with registry.directory_fd(parent / dest.name, create=False) as fd:
                        for name, data in files.items():
                            deliveries._write_exclusive(fd, name, data)
                        deliveries._write_exclusive(fd, "manifest.json", plans.encode(value))
                        os.fsync(fd)
                except BaseException:
                    deliveries._remove_tree_at(directory, dest.name)
                    raise
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


def configure(sub, project_sub, project_create, call, run, review) -> None:
    parser = sub.add_parser("scene", help="列出能力、核对单步计划或导出复验包")
    actions = parser.add_subparsers(dest="scene_command", required=True)
    actions.add_parser("list", help="本机预设与实现状态")
    inspect = actions.add_parser("inspect", help="核对工单绑定的计划、动作、费用与文件")
    inspect.add_argument("id")
    revise = actions.add_parser("revise", help="为同一工单准备下一版输入，不自动执行")
    revise.add_argument("id")
    revise.add_argument("--expected-run-id", required=True)
    revise.add_argument("--previous-plan", required=True, help="scene inspect 显示的现有计划摘要")
    export = actions.add_parser("export", help="校验后导出整轮文件，仅写入新建目录")
    export.add_argument("id")
    export.add_argument("--run-id", required=True)
    export.add_argument("--dest", type=Path, required=True)

    change = project_sub.add_parser("scene", help="启用场景或更新项目候选工具组")
    change.add_argument("id")
    change.add_argument("--scene-rev", type=int, required=True, help="当前场景版本，首次启用填 0")
    for command_parser in (change, project_create):
        command_parser.add_argument("--preset", choices=tuple(scenes.PRESETS), required=command_parser is change)
        command_parser.add_argument("--groups", help="逗号分隔的工具组，留空字符串表示零工具")
    call.add_argument("--action", choices=tuple(scenes.STEPS), help="只申请本轮受限动作")
    for command_parser in (call, revise):
        command_parser.add_argument("--shot", choices=("subject", "camera"), help="主体运动或镜头平移")
        source = command_parser.add_mutually_exclusive_group()
        source.add_argument("--media", type=Path, help="本机导入一份 MP4，仅探测")
        source.add_argument("--timeline", type=Path, help="编辑后的声明式时间轴")
        source.add_argument("--bundle", type=Path, help="供独立复验的完整导出目录")
        source.add_argument("--source", help="同项目内已交付的原工单 ID")
        command_parser.add_argument("--source-run", help="原工单中指定的执行轮次")
    run.add_argument("--approve-plan", help="核对 scene inspect 后明确批准本轮计划摘要")
    review.add_argument("--run-id")
    review.add_argument("--delivery-id")
    review.add_argument("--manifest-digest")
    review.add_argument("--owner-confirm", action="store_true", help="作为本机所有者，确认对指定交付作出裁决")
    review.add_argument("--played", action="store_true", help="已完整播放本轮成片并核对运动效果")
