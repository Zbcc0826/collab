"""collab 命令行：投递留言、查看收件箱、执行已声明的 CLI。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import unicodedata
from pathlib import Path
from typing import Any

from collab import (
    __version__,
    adapters,
    api_channel,
    availability,
    mail,
    mcp_server,
    projects,
    pulse,
    quota,
    registry,
    runners,
    scene_cli,
    peer_cli,
    schema,
    setup_client,
    watch,
    wiki,
    worktrees,
)
from collab.overlay import server as overlay_server


def _root() -> Path:
    return schema.workspace_root()


def _print_message_line(item: dict[str, Any]) -> None:
    status = item.get("status") or "-"
    print(
        f"{item.get('created_at', ''):<25} {item.get('kind', ''):<6} "
        f"{item.get('from', '')}->{item.get('to', ''):<6} {status:<7} "
        f"{item.get('id', '')}  {item.get('subject', '')}"
    )


def _body(args: argparse.Namespace) -> str:
    if args.body and args.body_file:
        raise ValueError("--body 和 --body-file 只能用一个")
    if args.body_file:
        return Path(args.body_file).read_text(encoding="utf-8")
    return args.body or ""


def _post_raw(raw: dict[str, Any], **options) -> int:
    root = _root()
    message = schema.post_message(root, raw, **options)
    print(message["id"])
    print(schema.message_path(root, message))
    if message["kind"] == "call":
        print(f"project={message['project']}", file=sys.stderr)
        if "plan" in message["call"]:
            print(f"核对本轮计划：collab scene inspect {message['id']}", file=sys.stderr)
        if not raw.get("project") and not raw.get("relates_to"):
            print(f"警告：{schema.CALL_PROJECT_WARNING}", file=sys.stderr)
    return 0


def cmd_post_file(path: Path) -> int:
    """从 JSON 文件投递。文件里可以不写 id 和 created_at。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("留言文件必须是 JSON 对象")
    return _post_raw(raw)


def cmd_post_call(args: argparse.Namespace) -> int:
    """投递一条可绑定 runner 的留言。"""
    call: dict[str, Any] = {
        "cli": args.cli,
        "overwrite": args.overwrite,
    }
    if args.timeout is not None:
        call["timeout_sec"] = args.timeout
    if args.input:
        call["input_path"] = args.input
    if args.output:
        call["output_path"] = args.output
    body_text = _body(args)
    root = _root()
    project = schema.resolve_call_project(
        root, args.project, args.relates_to, sender=args.sender, recipient=args.to,
    )
    # 内联 memory refs：派单时生成决定快照写入托管 input；与外部 --input 互斥
    prompt = mcp_server.compose_call_prompt_with_memory(
        root,
        project=project["id"],
        agent=args.sender,
        prompt=getattr(args, "prompt", None),
        body=body_text,
        memory_refs=getattr(args, "memory_ref", None),
        has_external_input=bool(args.input),
    )
    if prompt is not None:
        call["prompt"] = prompt
    if args.cwd:
        call["cwd"] = args.cwd
    if args.worktree:
        call["worktree"] = True
    if args.worktree_base is not None:
        call["worktree_base"] = args.worktree_base
    if args.sandbox is not None:
        call["sandbox"] = args.sandbox
    if args.mode is not None:
        call["mode"] = args.mode
    if args.model is not None:
        call["model"] = args.model
    if args.max_tokens is not None:
        call["max_tokens"] = args.max_tokens
    if getattr(args, "dispatch_mode", None):
        call["dispatch_mode"] = args.dispatch_mode
    options = scene_cli.intent_args(root, args, call)
    raw: dict[str, Any] = {
        "v": 1,
        "kind": "call",
        "from": args.sender,
        "to": args.to,
        "subject": args.subject,
        "body": body_text,
        "call": call,
    }
    if args.relates_to:
        raw["relates_to"] = args.relates_to
    if args.tag:
        raw["tags"] = args.tag
    if args.project:
        raw["project"] = args.project
    if getattr(args, "visibility", None) is not None:
        raw["visibility"] = args.visibility
    if "scene" not in project and not args.action and not getattr(args, "force", False):
        statuses = availability.check_all(root)
        avail = statuses.get(args.to)
        if avail is not None and not avail["available"]:
            raise RuntimeError(availability.format_unavailable_message(args.to, avail))
    return _post_raw(raw, **options)


def cmd_post_report(args: argparse.Namespace) -> int:
    """由收件人回执纯收件箱工单。"""
    root = _root()
    _, target = schema.find_message(root, args.target)
    if target.get("kind") != "call":
        raise ValueError("回执只能指向一条 kind=call 的留言")
    if (target.get("call") or {}).get("cli") is not None:
        raise ValueError(
            f"目标工单已绑定可执行 CLI（{target['call']['cli']}），请通过 collab run 执行并由执行器自动回执；"
            "collab post report 仅用于无 runner 的纯收件箱工单"
        )
    if target.get("status") in schema.TERMINAL_STATUSES:
        raise ValueError(f"目标纯收件箱工单已处于终态（{target.get('status')}），不能重复手动回执")

    recipient = args.to or target.get("from")
    subject = args.subject or f"回执：{target.get('subject') or target.get('id')}"[:schema.SUBJECT_MAX]
    if args.summary is not None and args.summary_file is not None:
        raise ValueError("--summary 和 --summary-file 只能用一个")
    body = _body(args)
    if args.summary is not None:
        raw_summary = args.summary
    elif args.summary_file is not None:
        raw_summary = args.summary_file.read_text(encoding="utf-8")
    else:
        raw_summary = body
    summary = runners._redact_summary(raw_summary) if raw_summary else ""

    output_path = ""
    if args.output is not None:
        output_path = schema._optional_path(args.output, "output_path", must_exist=True, kind="file")
        if output_path is None or schema.home_root() not in Path(output_path).parents:
            raise ValueError("output_path 必须是当前用户主目录下已存在的文件")
    exit_code = args.exit_code
    if exit_code is None:
        exit_code = {"done": 0, "error": 1}.get(args.status)
    raw: dict[str, Any] = {
        "v": 1,
        "kind": "report",
        "from": args.sender,
        "to": recipient,
        "subject": subject,
        "body": runners._redact_text(body),
        "report": {
            "target_id": args.target,
            "status": args.status,
            "exit_code": exit_code,
            "duration_sec": args.duration,
            "output_path": output_path,
            "summary": summary,
        },
    }
    if args.tag:
        raw["tags"] = args.tag
    if args.project:
        raw["project"] = args.project
    if args.visibility is not None:
        raw["visibility"] = args.visibility
    if not args.force:
        avail = availability.check_all(root).get(recipient)
        if avail is not None and not avail["available"]:
            raise RuntimeError(availability.format_unavailable_message(recipient, avail))
    return _post_raw(raw)


def cmd_post_review(args: argparse.Namespace) -> int:
    """投递一条对某次调用的评价。"""
    review: dict[str, Any] = {
        "target_id": args.target,
        "verdict": args.verdict,
        "comment": args.comment,
    }
    if args.request:
        review["request_path"] = args.request
    if args.output:
        review["output_path"] = args.output
    for field in ("run_id", "delivery_id", "manifest_digest"):
        if getattr(args, field, None) is not None:
            review[field] = getattr(args, field)
    raw: dict[str, Any] = {
        "v": 1,
        "kind": "review",
        "from": args.sender,
        "to": args.to,
        "subject": args.subject,
        "body": _body(args),
        "review": review,
    }
    if args.tag:
        raw["tags"] = args.tag
    if args.project:
        raw["project"] = args.project
    if getattr(args, "visibility", None) is not None:
        raw["visibility"] = args.visibility
    if not args.run_id and not getattr(args, "force", False):
        root = _root()
        statuses = availability.check_all(root)
        avail = statuses.get(args.to)
        if avail is not None and not avail["available"]:
            raise RuntimeError(availability.format_unavailable_message(args.to, avail))
    return _post_raw(raw, owner_decision=args.owner_confirm, played=args.played)


def cmd_post_reply(args: argparse.Namespace) -> int:
    """回应一条评价。发件人必须是被评价的代理。"""
    raw: dict[str, Any] = {
        "v": 1,
        "kind": "reply",
        "from": args.sender,
        "to": args.to,
        "subject": args.subject,
        "body": _body(args),
        "reply": {
            "target_id": args.target,
            "stance": args.stance,
            "comment": args.comment,
        },
    }
    if args.tag:
        raw["tags"] = args.tag
    if args.project:
        raw["project"] = args.project
    if getattr(args, "visibility", None) is not None:
        raw["visibility"] = args.visibility
    if not getattr(args, "force", False):
        root = _root()
        statuses = availability.check_all(root)
        avail = statuses.get(args.to)
        if avail is not None and not avail["available"]:
            raise RuntimeError(availability.format_unavailable_message(args.to, avail))
    return _post_raw(raw)


def cmd_list(args: argparse.Namespace) -> int:
    """列出收件箱。"""
    rows = schema.list_messages(
        _root(),
        to=args.to,
        sender=args.sender,
        kind=args.kind,
        status=args.status,
        project=args.project,
    )
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("没有留言。")
        return 0
    for item in rows:
        _print_message_line(item)
    return 0


def cmd_show(message_id: str) -> int:
    """打印一条留言。"""
    _path, message = schema.find_message(_root(), message_id)
    print(json.dumps(message, ensure_ascii=False, indent=2))
    return 0


def cmd_check(
    path: Path | None = None, *, workspace: bool = False, skills: bool = False, as_json: bool = False,
) -> int:
    """检查工作区、已登记的 Skill 副本或单条留言。"""
    if skills and path is not None and not workspace:
        raise ValueError("--skills 用于检查已登记的 Skill 副本，无需提供留言路径")
    if workspace or path is None:
        root = _root()
        workspace_report = registry.check_workspace(root) if workspace or not skills else None
        skills_report = setup_client.check_skills(root) if skills else None
        if as_json:
            output = dict(workspace_report) if workspace_report is not None else {}
            if skills_report is not None:
                output["skills"] = skills_report
            print(json.dumps(output, ensure_ascii=False, indent=2))
        elif workspace_report is not None:
            report = workspace_report
            status = "通过" if report["ok"] else "失败"
            print(f"工作区体检{status}  Agent={report['agents_count']}  项目={report['projects_count']}")
            for error in report["errors"]:
                print(f"错误：{error}")
            for warning in report["warnings"]:
                print(f"警告：{warning}")
        if not as_json and skills_report is not None:
            _print_skill_check(skills_report)
        exit_report = workspace_report if workspace_report is not None else skills_report
        return 0 if exit_report["ok"] else 2

    raw = json.loads(path.read_text(encoding="utf-8"))
    message = schema.assemble_message(raw, _root(), new=True)
    print(f"格式正确 {message['kind']} {message['from']} -> {message['to']}")
    return 0


def _print_skill_check(report: dict[str, Any]) -> None:
    labels = {
        "current": "内容一致",
        "unstamped": "内容一致但未盖戳",
        "outdated": "落后，需预览核对",
        "missing": "文件缺失",
        "symlink": "目标文件为符号链接",
        "unreadable": "无法读取",
    }
    print(f"Skill 副本检查  副本={len(report['copies'])}")
    for error in report["errors"]:
        print(f"错误：{error}")
    for row in report["copies"]:
        agents = ", ".join(row["agents"])
        installed = row["installed_version"] or "—"
        print(f"[{labels[row['status']]}] {row['path']}  ({agents})")
        print(f"  已装版本 {installed}  期望版本 {row['expected_version']}")
        if row.get("error"):
            print(f"  {row['error']}")
        if row["preview_command"]:
            print(f"  预览：{row['preview_command']}")
    if report["copies"]:
        print("未盖戳但正文一致时，用 --mode skill 预览并询问用户征求同意后再 --apply。")
    if any(row["status"] in ("outdated", "missing") for row in report["copies"]):
        print("如需更新，先预览并核对目标路径，确认后在预览命令末尾加 --apply。")


def _print_agent_table(rows: list[dict[str, Any]]) -> None:
    def width(value: str) -> int:
        return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
                   for char in value if not unicodedata.category(char).startswith("M"))

    table = [("ID", "SHORT", "NAME", "STATE", "WAKE", "AVAILABILITY", "INBOX", "DOC")]
    for row in rows:
        state = "enabled" if row["enabled"] else "disabled"
        if row["available"]:
            available = "available"
        else:
            reason = row["unavailable_reason"] or "unavailable"
            until = f" (until {row['available_at']})" if row["available_at"] else ""
            available = f"unavailable:{reason}{until}"
        table.append((row["id"], row["short_name"], row["display_name"], state,
                      row.get("wake_mode", registry.DEFAULT_WAKE_MODE), available, row["inbox"], row["cli_doc"]))

    widths = [max(map(width, column)) for column in zip(*table)]
    for line in table:
        cells = [value + " " * (size - width(value)) for value, size in zip(line[:-1], widths)]
        print("  ".join([*cells, line[-1]]))


def cmd_run(
    message_id: str,
    force: bool,
    *,
    no_feedback: bool = False,
    worker: bool = False,
    run_id: str | None = None,
    detach: bool = False,
    expected_run_id: str | None = None,
    idempotency_key: str | None = None,
    approve_plan: str | None = None,
) -> int:
    """执行一条 call（支持后台 --detach 预占位启动及内部 --worker 认领执行）。"""
    if detach and worker:
        raise ValueError("--detach 和 --worker 不能同时使用")
    if detach and run_id:
        raise ValueError("--detach 不能与 --run-id 同时使用")
    root = _root()
    if detach:
        started = runners.start_detached_run(
            root,
            message_id,
            force=force,
            expected_run_id=expected_run_id,
            idempotency_key=idempotency_key,
            no_feedback=no_feedback,
            require_expected_run_id=False,
            approve_plan=approve_plan,
        )
        msg = started["message"]
        run_rec = started.get("run") or {}
        out: dict[str, Any] = {
            "id": msg["id"],
            "run_id": started["run_id"],
            "state": started["state"],
            "status": run_rec.get("status") or msg.get("status"),
            "reused": bool(started.get("reused")),
            "runner_log_path": started.get("runner_log_path"),
            "output_path": schema.output_for_run(root, msg, started["run_id"]),
        }
        if run_rec.get("snapshot_id"):
            out["snapshot_id"] = run_rec["snapshot_id"]
        if run_rec.get("exit_code") is not None:
            out["exit_code"] = run_rec["exit_code"]
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if worker:
        if not run_id:
            raise ValueError("--worker 必须配合 --run-id 使用")
        message = runners.run_saved(
            root,
            message_id,
            force=force,
            no_feedback=no_feedback,
            claim_run_id=run_id,
            managed=True,
        )
    else:
        message = runners.run_saved(
            root,
            message_id,
            force=force,
            no_feedback=no_feedback,
            expected_run_id=expected_run_id,
            idempotency_key=idempotency_key,
            approve_plan=approve_plan,
        )
    if "plan" in message["call"]:
        selected = (message.get("idempotency_keys") or {}).get(idempotency_key) if idempotency_key else run_id
        run = schema.get_run_record(message, selected)
        if not run:
            raise ValueError("未找到对应轮次")
        output = schema.output_for_run(root, message, run["run_id"])
        print(f"{run['status']} exit={run.get('exit_code')} run={run['run_id']} {output or ''}".rstrip())
        if run.get("status") != "done" and run.get("summary"):
            print(run["summary"], file=sys.stderr)
        return 0 if run.get("status") == "done" else 1
    print(f"{message['status']} exit={message.get('exit_code')} {message['call']['output_path']}")
    if message.get("stderr_tail") and message.get("status") != "done":
        print(message["stderr_tail"], file=sys.stderr)
    return 0 if message.get("status") == "done" else 1


def cmd_pickup(args: argparse.Namespace) -> int:
    """列出待查收交付、分页阅读不可变快照，或显式 --ack 确认。"""
    root = _root()
    if args.id is None:
        if args.ack:
            raise ValueError("--ack 必须指定目标留言 id")
        if args.run_id or args.snapshot_id or args.offset > 0:
            raise ValueError("--run-id / --snapshot-id / --offset 必须配合留言 id 使用")
        if args.agent:
            agents = registry.read(root)
            if args.agent not in agents:
                raise ValueError(f"未知代理 {args.agent}")
        allowed_projects = None
        if args.project:
            projects.get_project(root, args.project)
            allowed_projects = {args.project}
        views = mcp_server.collect_delivery_views(
            root,
            caller=args.agent,
            is_locked=bool(args.agent),
            allowed_projects=allowed_projects,
            participant_only=bool(args.agent),
        )
        paged = mcp_server.paginate_pending_pickups(views["pending_pickups"], cursor=args.cursor, limit=args.limit)
        payload = {
            "mode": "list",
            "caller": args.agent,
            "pending_pickups": paged["items"],
            "total_pending": paged["total"],
            "has_more": paged["has_more"],
            "next_cursor": paged["next_cursor"],
            "active_runs": views["active_runs"][: args.limit],
            "total_active": len(views["active_runs"]),
        }
        if paged["total"]:
            payload["pickup_note"] = adapters.CLI_PICKUP_NOTE
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(mcp_server.format_pickup_list_text(payload))
        return 0

    _, message = schema.find_message(root, args.id)
    if message.get("kind") != "call":
        raise ValueError("只有 kind=call 的留言支持 pickup")

    if args.ack:
        acked_by = (args.by or args.agent or "user").strip()
        acked = runners.ack_delivery(
            root,
            args.id,
            run_id=args.run_id,
            snapshot_id=args.snapshot_id,
            acked_by=acked_by,
        )
        run_rec = acked["run"]
        payload = {
            "mode": "ack",
            "acked": True,
            "already_acked": bool(acked["already_acked"]),
            "id": acked["id"],
            "run_id": acked["run_id"],
            "snapshot_id": run_rec.get("snapshot_id"),
            "status": run_rec.get("status"),
            "acked_at": run_rec.get("acked_at"),
            "acked_by": run_rec.get("acked_by"),
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            verb = "already_acked" if acked["already_acked"] else "acked"
            print(f"{verb} {acked['id']} run={acked['run_id']} snapshot={run_rec.get('snapshot_id') or '-'} by={run_rec.get('acked_by')}")
        return 0

    detail = mcp_server.build_pickup_detail(
        root,
        message,
        run_id=args.run_id,
        snapshot_id=args.snapshot_id,
        include_output=not args.no_output,
        offset_chars=args.offset,
        max_output_chars=args.max_chars,
        viewer=args.agent,
        is_locked=bool(args.agent),
    )
    if args.json:
        print(json.dumps(mcp_server._redact_obj(detail), ensure_ascii=False, indent=2))
    else:
        print(mcp_server.format_pickup_detail_text(detail))
    return 0


def cmd_followup(args: argparse.Namespace) -> int:
    """人工标记指定交付轮次已跟进确认。"""
    acked_by = (args.by or "user").strip()
    acked = runners.ack_delivery(
        _root(),
        args.id,
        run_id=args.run_id,
        snapshot_id=args.snapshot_id,
        acked_by=acked_by,
    )
    run_rec = acked["run"]
    payload = {
        "acked": True,
        "already_acked": bool(acked["already_acked"]),
        "id": acked["id"],
        "run_id": acked["run_id"],
        "snapshot_id": run_rec.get("snapshot_id"),
        "status": run_rec.get("status"),
        "acked_at": run_rec.get("acked_at"),
        "acked_by": run_rec.get("acked_by"),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        verb = "already_acked" if acked["already_acked"] else "acked"
        print(f"{verb} {acked['id']} run={acked['run_id']} by={run_rec.get('acked_by')}")
    return 0


def cmd_project(args: argparse.Namespace) -> int:
    """创建或管理项目。省略协作者时拉入当前全部已启用智能体。"""
    root = _root()
    if args.project_command == "list":
        rows = projects.list_projects(root, include_archived=args.all)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                cwd_part = f"\t{row['cwd']}" if row.get("cwd") else ""
                arch_part = "\t[archived]" if row.get("archived") else ""
                print(f"{row['id']}\t{row['name']}\t{','.join(row['collaborators'])}{cwd_part}{arch_part}")
        return 0
    if args.project_command == "create":
        created = projects.create_project(root, args.name, args.agent, cwd=args.cwd, **scene_cli.scene_args(args))
        print(created["id"])
        return 0
    if args.project_command == "scene":
        updated = projects.update_project(root, args.id, **scene_cli.scene_args(args))
        print(json.dumps(updated["scene"], ensure_ascii=False))
        return 0
    if args.project_command == "call-routing":
        if args.mode is not None:
            projects.set_call_routing_mode(root, args.mode)
        print(projects.call_routing_mode(root))
        return 0
    if args.project_command == "members":
        if args.remove:
            updated = projects.remove_collaborators(root, args.id, args.agent)
            removed = ",".join(updated["removed"]) or "none"
            missing = ",".join(updated["missing"]) or "none"
            remaining = ",".join(updated["collaborators"])
            print(f"{args.id} removed={removed} missing={missing} remaining={remaining}")
        else:
            updated = projects.add_collaborators(root, args.id, args.agent)
            print(",".join(updated["collaborators"]))
        return 0
    if args.project_command == "cwd":
        updated = projects.set_cwd(root, args.id, None if args.clear else args.cwd)
        print(updated.get("cwd") or "(cleared)")
        return 0
    if args.project_command == "rename":
        updated = projects.update_project(root, args.id, name=args.name)
        print(f"{updated['id']}\t{updated['name']}")
        return 0
    if args.project_command in ("archive", "unarchive"):
        updated = projects.update_project(root, args.id, archived=(args.project_command == "archive"))
        print(f"{updated['id']} archived={updated['archived']}")
        return 0
    if args.project_command == "summary":
        result = projects.read_project_summary(root, args.id, refresh=args.refresh)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(result["text"], end="" if result["text"].endswith("\n") else "\n")
        return 0
    print(f"未知 project 子命令 {args.project_command}", file=sys.stderr)
    return 2


def cmd_worktree(args: argparse.Namespace) -> int:
    root = _root()
    if args.action == "list":
        result = worktrees.list_worktrees(root, project=args.project)
        if not args.json:
            for row in result:
                print(f"{row['call_id']} {row['run_id'] or '-'} {row['status']} {row['branch']} "
                      f"changed={row['changed_files']} ahead={row['commits_ahead']} {row['path']}")
    elif args.action == "diff":
        result = worktrees.diff_worktree(root, args.call_id, run_id=args.run_id, max_bytes=args.max_bytes)
        if not args.json:
            print(result["diff"], end="" if not result["diff"] or result["diff"].endswith("\n") else "\n")
            for path in result["untracked_files"]:
                print(f"?? {path}")
            if result["truncated"]:
                print("（差异已截断）")
    else:
        result = worktrees.cleanup_worktree(
            root, args.call_id, run_id=args.run_id, delete_branch=args.delete_branch, force=args.force,
        )
        if not args.json:
            print(f"{result['status']} {result['call_id']} {result['run_id'] or '-'} {result['branch']}")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    """打印压缩后的项目往来。--load 才带上点名邮件的正文。"""
    payload = mail.build_context(
        _root(),
        args.project,
        args.agent,
        load_ids=args.load,
        limit=args.limit,
        thread_id=args.thread,
        kind=args.kind,
        since=args.since,
        search=args.search,
    )
    if any(row["delivery_state"] == "awaiting_pickup" for row in payload["timeline"]):
        payload["digest"] = f"{adapters.CLI_PICKUP_NOTE}\n\n{payload['digest']}"
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload["digest"])
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    """项目记忆 query / record / resolve；结果以 JSON 打印。"""
    from collab import memory

    root = _root()
    project = args.project or projects.DEFAULT_ID
    if args.memory_command == "query":
        result: Any = memory.query(
            root,
            project,
            args.agent,
            search=args.search,
            ref=args.ref,
            limit=args.limit,
        )
    elif args.memory_command == "record":
        result = memory.record(
            root,
            project,
            args.agent,
            kind=args.kind,
            text=args.text,
            source=args.source,
            supersedes=args.supersedes,
        )
    elif args.memory_command == "resolve":
        result = memory.resolve(
            root,
            project,
            args.agent,
            ref=args.ref,
            verdict=args.verdict,
        )
    else:
        raise ValueError(f"未知 memory 子命令：{args.memory_command}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_pulse(args: argparse.Namespace) -> int:
    """检测收件箱变化并给出 5 分钟 → 4 小时自适应检查建议。"""
    result = pulse.check_pulse(_root(), agent=args.agent, project=args.project, commit=not args.no_commit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result["message"])
        for ch in result.get("changes") or []:
            print(f"  - [{ch.get('type')}] {ch.get('id')} ({ch.get('from')}->{ch.get('to')}) {ch.get('subject')}")
    return 0 if result.get("ok") else 1


def _print_watch_cycle(res: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2 if len(res.get("notifications") or []) else None), flush=True)
        return
    n_ev = len(res.get("notifications") or [])
    n_disp = len(res.get("dispatched") or [])
    n_skip = len(res.get("skipped") or [])
    flag = " [CIRCUIT-OPEN]" if res.get("circuit_open") else ""
    print(f"watch events={n_ev} dispatched={n_disp} skipped={n_skip}{flag}: {res['pulse']['message']}", flush=True)


def cmd_watch(args: argparse.Namespace) -> int:
    """前台收件箱事件通知；仅显式加 --dispatch 时受控拉起 wake_mode=dispatch 的待办 call。"""
    results = watch.watch_loop(
        _root(),
        project=args.project,
        agent=args.agent,
        dispatch=args.dispatch,
        allow_writes=args.allow_writes,
        interval_sec=args.interval,
        max_hops=args.max_hops,
        max_errors=args.max_errors,
        notify=args.notify_macos,
        once=args.once,
        on_cycle=lambda item: _print_watch_cycle(item, args.json),
    )
    if not results:
        return 0
    return 0 if results[-1].get("ok") and not results[-1].get("circuit_open") else 1


def cmd_runner(args: argparse.Namespace) -> int:
    """列出、注册或移除自定义可执行 CLI 适配器。"""
    root = _root()
    if args.runner_command == "list":
        rows = adapters.list_runners(root)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                kind = "builtin" if row["builtin"] else "custom"
                ro = "readonly" if row["readonly"] else "writable"
                desc = f"\t{row['description']}" if row.get("description") else ""
                print(f"{row['id']}\t{kind}\t{ro}{desc}")
        return 0
    if args.runner_command == "register":
        if bool(args.argv_json) == bool(args.cmd):
            raise ValueError("--argv-json 和 --cmd 必须二选一")
        if args.argv_json:
            if args.arg:
                raise ValueError("--arg 只能与 --cmd 一起使用")
            try:
                argv = json.loads(args.argv_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"--argv-json 不是合法 JSON：{exc}") from None
        else:
            argv = [args.cmd, *(args.arg or [])]
        saved = adapters.register_runner(
            root,
            args.id,
            argv,
            readonly=args.readonly,
            description=args.desc or "",
            default_model=args.default_model,
            result_json_keys=args.result_key,
            replace=args.replace,
        )
        print(f"{saved['id']} readonly={saved['readonly']} argv={json.dumps(saved['argv'], ensure_ascii=False)}")
        return 0
    if args.runner_command == "remove":
        adapters.remove_runner(root, args.id)
        print(f"removed {args.id}")
        return 0
    print(f"未知 runner 子命令 {args.runner_command}", file=sys.stderr)
    return 2


def _quota_json_input(*, path: Path | None = None, inline: str | None = None, stdin: bool = False) -> dict:
    if path is not None:
        with registry.public_file(path, encoding="utf-8") as stream:
            data = json.load(stream)
    elif stdin:
        data = json.load(sys.stdin)
    else:
        data = json.loads(inline) if inline is not None else {}
    if not isinstance(data, dict):
        raise ValueError("额度 JSON 必须是对象")
    return data


def _quota_provider_input(args: argparse.Namespace) -> dict:
    raw = _quota_json_input(path=args.file)
    for name in ("mode", "label", "description", "how_to_fetch", "ttl_sec"):
        value = getattr(args, name)
        if value is not None:
            raw[name] = value
    if args.cycles is not None or args.budget is not None:
        tracks = raw.setdefault("tracks", {})
        if not isinstance(tracks, dict):
            raise ValueError("tracks 必须是对象")
        for name in ("cycles", "budget"):
            value = getattr(args, name)
            if value is not None:
                tracks[name] = None if value == "none" else json.loads(value)
    if args.arcs is not None:
        if args.arcs in ("auto", "none"):
            raw["arcs"] = args.arcs
        else:
            arcs = json.loads(args.arcs)
            if not isinstance(arcs, (list, dict)):
                raise ValueError("--arcs 必须是 auto、none、JSON 数组或 JSON 对象")
            raw["arcs"] = arcs
    if args.slash is not None:
        slash = json.loads(args.slash)
        if not isinstance(slash, dict):
            raise ValueError("--slash 必须是 JSON 对象")
        raw["slash"] = slash
    is_slash = (raw.get("mode") == "slash" or args.slash is not None or args.slash_command is not None
                or (raw.get("slash") is not None and args.mode != "command"))
    if args.argv is not None or args.timeout is not None or args.slash_command is not None:
        key = "slash" if is_slash else "command"
        probe = raw.get(key)
        if key == "command" and isinstance(probe, list):
            probe = {"argv": probe}
        elif probe is None:
            probe = {}
        if not isinstance(probe, dict):
            raise ValueError("slash 必须是对象" if is_slash else "command 必须是对象或数组")
        if args.slash_command is not None:
            probe["command"] = args.slash_command
        if args.argv is not None:
            probe["argv"] = json.loads(args.argv)
        if args.timeout is not None:
            probe["timeout_sec"] = args.timeout
        raw[key] = probe
    default_mode = "slash" if raw.get("slash") is not None else "command" if raw.get("command") is not None else "push"
    raw.setdefault("mode", default_mode)
    return raw


def _set_quota_provider_arcs(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    slots = {
        position: value for position, value in (("top", args.top), ("bottom", args.bottom))
        if value is not None
    }
    if args.none and args.auto:
        raise ValueError("--none 不能与 --auto 一起使用")
    if args.none or args.auto:
        if slots:
            raise ValueError("--none 或 --auto 不能与 --top 或 --bottom 一起使用")
        return quota.set_provider_arcs(root, args.id, "none" if args.none else "auto")
    if not slots:
        raise ValueError("请指定 --top、--bottom、--none 或 --auto")
    for position, value in slots.items():
        if value.lstrip().startswith("{"):
            slots[position] = json.loads(value)
    if len(slots) == 2:
        return quota.set_provider_arcs(root, args.id, slots)
    with registry.transaction(root):
        existing = quota.ensure_known_provider(root, args.id)["arcs"] or {}
        if "bottom" in slots and existing.get("top") is None:
            raise ValueError("single arc must be bound to top")
        return quota.set_provider_arcs(root, args.id, {**existing, **slots})


def _print_quota_row(row: dict[str, Any]) -> None:
    if row["last_error"]:
        status = row["last_error"]
    elif row["stale"]:
        status = "stale"
    else:
        status = row["status_note"] or ("available" if row["available"] else "unavailable")
    print(f"{row['agent']}\t{row['provider_label']}\t{status}")
    arcs = row["arcs"]
    if arcs["mode"] != "auto":
        slots = []
        for position in ("top", "bottom"):
            slot = arcs[position]
            if slot is not None:
                slots.append(f"{position}={slot['track']}:{slot['id']}:{slot['display']}")
        print("  arcs " + (" ".join(slots) or "none"))
    for cycle in row["cycles"] or []:
        key = "used_pct" if cycle["mode"] == "used" else "remaining_pct"
        value = cycle.get(key)
        if value is not None:
            print(f"  {cycle['label']}  {value}% {cycle['mode']}")
    for item in row["budget"] or []:
        key = "used" if item["kind"] == "spend" else "remaining"
        value = item.get(key)
        if value is not None:
            print(f"  {item['label']}  {value} {item['unit']}")


def cmd_quota(args: argparse.Namespace) -> int:
    root = _root()
    if args.quota_action == "provider":
        action = args.provider_action
        if action == "list":
            providers = quota.list_providers(root)
            if args.json:
                print(json.dumps(providers, ensure_ascii=False, indent=2))
            else:
                for spec in providers:
                    print(f"{spec['id']}\t{spec['mode']}\t{spec['label']}")
        elif action == "show":
            spec = quota.ensure_known_provider(root, args.id)
            if args.json:
                print(json.dumps(spec, ensure_ascii=False, indent=2))
            else:
                print(f"{spec['id']}\t{spec['mode']}\t{spec['label']}")
                for key in ("description", "how_to_fetch", "ttl_sec", "command", "slash", "tracks", "arcs", "updated_at"):
                    if spec.get(key) is not None:
                        value = spec[key]
                        print(key, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
        elif action == "register":
            spec = quota.register_provider(root, args.id, _quota_provider_input(args), overwrite=args.overwrite)
            print(f"registered {spec['id']}")
        elif action == "arcs":
            spec = _set_quota_provider_arcs(root, args)
            if args.json:
                print(json.dumps(spec, ensure_ascii=False, indent=2))
            else:
                print(f"updated arcs for {spec['id']}")
        else:
            if not quota.remove_provider(root, args.id, reset_agents=args.reset_agents):
                raise ValueError("unknown quota provider")
            print(f"removed {args.id}")
        return 0

    if args.quota_action == "report":
        if args.clear:
            if args.plan is not None or args.note is not None:
                raise ValueError("--clear 不能与 --plan 或 --note 一起使用")
            print("cleared" if quota.clear_snapshot(root, args.agent) else "no snapshot")
        else:
            raw = _quota_json_input(path=args.file, inline=args.json_data, stdin=args.stdin)
            if args.plan is not None:
                raw["plan_type"] = args.plan
            if args.note is not None:
                raw["status_note"] = args.note
            saved = quota.report_snapshot(root, args.agent, raw, reset_baseline=args.reset_baseline)
            print(f"reported {args.agent} {saved['updated_at']}")
        return 0

    refresh = args.quota_action == "refresh"
    if refresh and args.agent and args.all:
        raise ValueError("Agent 和 --all 只能用一个")
    agents = registry.read(root)
    if args.agent is not None and args.agent not in agents:
        raise ValueError("unknown Agent")
    rows = []
    for agent in ([args.agent] if args.agent is not None else agents):
        provider = agents[agent]["quota_provider"]
        if refresh:
            if quota.ensure_known_provider(root, provider)["mode"] not in quota.PROBE_MODES:
                if args.agent is not None:
                    raise ValueError("refresh requires a command or slash quota provider")
                continue
        tracks = quota.resolve_agent_quota(root, agent, provider, force_refresh=refresh or args.refresh)
        rows.append(dict(tracks, agent=agent))
    if args.json:
        print(json.dumps(rows[0] if args.agent is not None else rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            _print_quota_row(row)
    return int(refresh and any(row["last_error"] for row in rows))


def cmd_guide(args: argparse.Namespace) -> int:
    """打印新 Agent 自助发现与注册指南。"""
    guide = adapters.build_guide(_root())
    if args.json:
        print(json.dumps(guide, ensure_ascii=False, indent=2))
    else:
        print(adapters.format_guide_text(guide))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """启动纯标准库本地 stdio MCP 服务。"""
    root = Path(args.root).expanduser().resolve() if args.root else _root()
    if args.agent is not None:
        cleaned = args.agent.strip()
        if not cleaned:
            raise ValueError("--agent 不能为空")
        default_agent: str | None = cleaned
    else:
        env_agent = (os.environ.get("COLLAB_AGENT") or "").strip()
        default_agent = env_agent or None
    default_wait, max_wait = mcp_server.resolve_wait_budget_from_env(
        default_wait_sec=args.default_wait_sec,
        max_wait_sec=args.max_wait_sec,
    )
    server = mcp_server.CollabMCPServer(
        root,
        default_agent=default_agent,
        default_wait_sec=default_wait,
        max_wait_sec=max_wait,
    )
    return server.serve_stdio()


def cmd_setup(args: argparse.Namespace) -> int:
    """预览或安装客户端全局 Skill 与本地 stdio MCP 接入配置。"""
    root = args.root if args.root is not None else _root()
    report = setup_client.run_setup(
        root,
        clients=args.client,
        agent=args.agent,
        mode=args.mode,
        server_name=args.server_name,
        cli_path=args.cli_path,
        home=args.home,
        skill_path=args.skill_path,
        mcp_config=args.mcp_config,
        mcp_format=args.mcp_format,
        default_wait_sec=args.default_wait_sec,
        max_wait_sec=args.max_wait_sec,
        apply=args.apply,
        remove=args.remove,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(setup_client.format_setup_report(report))
    return 0


def cmd_overlay(args: argparse.Namespace) -> int:
    """管理协作台群聊浮层服务。"""
    root = Path(args.root).expanduser().resolve() if getattr(args, "root", None) else _root()
    if args.overlay_command == "serve":
        return overlay_server.serve_overlay(root, port=args.port)
    if args.overlay_command == "start":
        return overlay_server.start_overlay_daemon(root, port=args.port)
    if args.overlay_command == "stop":
        return overlay_server.stop_overlay_daemon(root)
    if args.overlay_command == "status":
        return overlay_server.status_overlay_daemon(root)
    print(f"未知 overlay 子命令 {args.overlay_command}", file=sys.stderr)
    return 2


def _add_common(parser: argparse.ArgumentParser, *, project_help: str = "项目 ID，省略时继承目标留言的项目") -> None:
    parser.add_argument("--from", dest="sender", required=True, help="发件代理")
    parser.add_argument("--to", required=True, help="收件代理")
    parser.add_argument("--subject", required=True, help="一行标题")
    parser.add_argument("--body", help="可选补充说明")
    parser.add_argument("--body-file", type=Path, help="从文件读补充说明")
    parser.add_argument("--tag", action="append", help="可选标签，可重复")
    parser.add_argument("--project", help=project_help)
    parser.add_argument("--visibility", choices=schema.VISIBILITIES, default=None, help="留言可见范围")


def _add_quota_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="quota_action", required=True)
    providers = actions.add_parser("provider").add_subparsers(dest="provider_action", required=True)
    providers.add_parser("list").add_argument("--json", action="store_true")
    show_provider = providers.add_parser("show")
    show_provider.add_argument("id")
    show_provider.add_argument("--json", action="store_true")
    register = providers.add_parser("register")
    register.add_argument("id")
    register.add_argument("--file", type=Path)
    register.add_argument("--mode", choices=("push", *quota.PROBE_MODES))
    register.add_argument("--label")
    register.add_argument("--description")
    register.add_argument("--how-to-fetch")
    register.add_argument("--ttl", dest="ttl_sec", type=int)
    register.add_argument("--cycles")
    register.add_argument("--budget")
    register.add_argument("--arcs", help="auto、none、JSON 数组或 JSON 对象")
    register.add_argument("--argv")
    register.add_argument("--timeout", type=float)
    register.add_argument("--slash", help="slash 探针 JSON 配置对象")
    register.add_argument("--slash-command", help="单个本地斜杠命令，如 /usage")
    register.add_argument("--overwrite", action="store_true")
    arcs = providers.add_parser("arcs", help="设置头像额度环位")
    arcs.add_argument("id")
    arcs.add_argument("--top", help="track:id[:display]、JSON 对象或 none")
    arcs.add_argument("--bottom", help="track:id[:display]、JSON 对象或 none")
    arcs.add_argument("--none", action="store_true", help="隐藏头像额度环")
    arcs.add_argument("--auto", action="store_true", help="恢复自动选择环位")
    arcs.add_argument("--json", action="store_true")
    remove = providers.add_parser("remove")
    remove.add_argument("id")
    remove.add_argument("--reset-agents", action="store_true")

    report = actions.add_parser("report")
    report.add_argument("agent")
    inputs = report.add_mutually_exclusive_group()
    inputs.add_argument("--file", type=Path)
    inputs.add_argument("--stdin", action="store_true")
    inputs.add_argument("--json-data")
    inputs.add_argument("--clear", action="store_true")
    report.add_argument("--plan")
    report.add_argument("--note")
    report.add_argument("--reset-baseline", action="store_true", help="重置高水位预充值基线为本次余额")

    refresh = actions.add_parser("refresh")
    refresh.add_argument("agent", nargs="?")
    refresh.add_argument("--all", action="store_true")
    refresh.add_argument("--json", action="store_true")
    show = actions.add_parser("show")
    show.add_argument("agent", nargs="?")
    show.add_argument("--refresh", action="store_true")
    show.add_argument("--json", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    """命令行参数。"""
    parser = argparse.ArgumentParser(
        prog="collab",
        description="协作台：在收件箱留言，让 Cursor、Codex、Antigravity 互相调用 CLI。",
    )
    parser.add_argument("--version", action="version", version=f"collab {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    agent = sub.add_parser("agent").add_subparsers(dest="action", required=True)
    register = agent.add_parser("register")
    register.add_argument("id")
    register.add_argument("--short", required=True)
    register.add_argument("--name")
    register.add_argument("--doc")
    register.add_argument("--skill-copy", metavar="PATH", help="登记本客户端 Skill 副本的绝对路径")
    register.add_argument("--quota", default="none")
    register.add_argument("--wake", default=registry.DEFAULT_WAKE_MODE, help="唤醒模式：poll（巡检）或 dispatch（允许分发唤醒）")
    register.add_argument("--join", action="append", help="注册后顺便加入指定项目（可重复，如 --join default）")
    register.add_argument("--json", action="store_true")
    skill_copy = agent.add_parser("skill-copy", help="补登记或清除已注册 Agent 的 Skill 副本路径")
    skill_copy.add_argument("id")
    skill_change = skill_copy.add_mutually_exclusive_group(required=True)
    skill_change.add_argument("--path", metavar="PATH", help="Skill 副本的绝对路径")
    skill_change.add_argument("--clear", action="store_true", help="清除登记路径")
    agent.add_parser("list").add_argument("--json", action="store_true")
    for action in ("enable", "disable"):
        agent.add_parser(action).add_argument("id")
    rename = agent.add_parser("rename", help="迁移 Agent 身份及其历史留言")
    rename.add_argument("old_id")
    rename.add_argument("new_id")
    rename.add_argument("--short")
    rename.add_argument("--name")
    rename.add_argument("--json", action="store_true")
    remove = agent.add_parser("remove", help="删除没有历史留言的 Agent")
    remove.add_argument("id")
    remove.add_argument("--json", action="store_true")
    wake_parser = agent.add_parser("wake", help="设置 Agent 唤醒模式（poll 或 dispatch）")
    wake_parser.add_argument("id")
    wake_parser.add_argument("mode", choices=registry.WAKE_MODES)
    agent_quota = agent.add_parser("quota", help="绑定 Agent 的额度提供方")
    agent_quota.add_argument("id")
    agent_quota.add_argument("provider")

    _add_quota_parser(sub.add_parser("quota", help="管理和读取本地额度快照"))

    post = sub.add_parser("post", help="投递一条留言")
    post_sub = post.add_subparsers(dest="post_command", required=True)
    post_file = post_sub.add_parser(
        "file", help="投递一份 JSON 留言",
        description="新工单用 project 指定项目，或用 relates_to 继承项目。严格模式要求至少提供一项。",
    )
    post_file.add_argument("path", type=Path)

    call = post_sub.add_parser(
        "call", help="投递任务或纯收件箱留言",
        description="新任务用 --project；续派用 --relates-to。严格模式要求至少提供一项，默认项目也需显式选择。",
    )
    _add_common(call, project_help="项目 ID；可用 --relates-to 继承，默认项目请显式传 default")
    call.add_argument("--cli",
                      help="执行通道；省略或传 none 则仅投递收件箱")
    call.add_argument("--input", help="任务文件绝对路径（省略时使用 --prompt 或 --body 托管写入）")
    call.add_argument("--output", help="标准输出写入的绝对路径（省略时自动分配到项目托管目录）")
    call.add_argument("--prompt", help="内联任务内容（省略 --input 时写入项目托管附件）")
    call.add_argument("--cwd", help="CLI 工作目录，默认项目 cwd 或协作目录；此参数不决定派单项目")
    call.add_argument("--worktree", action="store_true", help="在独立 Git worktree 分支中隔离执行（执行后保留供验收/合并）")
    call.add_argument("--worktree-base", default=None, help="可选：worktree 基准 Git 引用，默认使用当前 HEAD")
    call.add_argument("--sandbox", choices=schema.SANDBOXES, help="仅 codex：read-only 或 workspace-write")
    call.add_argument(
        "--mode",
        choices=tuple(sorted(set(schema.AGY_MODES) | set(schema.CURSOR_MODES))),
        help="agy: plan/accept-edits；cursor: plan/ask/edit（默认 plan 只读）",
    )
    call.add_argument("--max-tokens", type=int, help="API 输出上限，Astra 默认 128000")
    call.add_argument("--model", help="agy、cursor-cli、api 或自定义 runner 的模型名 / 别名")
    call.add_argument("--timeout", type=int, default=None, help="硬超时秒数（省略时 codex 默认 900，其余默认 600）")
    call.add_argument(
        "--dispatch-mode",
        choices=("auto", "manual", "sync", "async"),
        help="派发策略：有 runner 时默认 auto；纯收件箱仅支持 manual，由收件人处理",
    )
    call.add_argument("--overwrite", action="store_true", help="允许 run 覆盖已有产出")
    call.add_argument("--force", action="store_true", help="目标 Agent 暂不可用时仍强制投递")
    call.add_argument("--relates-to", help="继承现有留言的项目；ID 必须存在。与 --project 并用时项目须一致")
    call.add_argument(
        "--memory-ref",
        action="append",
        help="随单附带已确认决定 id（可重复）；派单时写入托管 input 快照，不能与 --input 同用",
    )

    memory_parser = sub.add_parser("memory", help="查询/录入/确认项目记忆（决定与候选）")
    memory_sub = memory_parser.add_subparsers(dest="memory_command", required=True)
    memory_query = memory_sub.add_parser("query", help="概览有效决定/候选，或按 ref/search 展开")
    memory_query.add_argument("--project", default=projects.DEFAULT_ID)
    memory_query.add_argument("--agent", required=True)
    memory_query.add_argument("--search", help="在公开工单与项目记忆中搜索（支持中文两字词）")
    memory_query.add_argument("--ref", help="展开指定记忆记录 id")
    memory_query.add_argument("--limit", type=int, default=12)
    memory_record = memory_sub.add_parser("record", help="录入原文 source 或候选 candidate")
    memory_record.add_argument("--project", default=projects.DEFAULT_ID)
    memory_record.add_argument("--agent", required=True)
    memory_record.add_argument("--kind", required=True, choices=("source", "candidate"))
    memory_record.add_argument("--text", required=True, help="原文或候选决定正文")
    memory_record.add_argument("--source", help="candidate 必须指向同项目原文或公开消息 id")
    memory_record.add_argument("--supersedes", help="可选：指向当前有效决定 id")
    memory_resolve = memory_sub.add_parser("resolve", help="确认或驳回候选决定")
    memory_resolve.add_argument("--project", default=projects.DEFAULT_ID)
    memory_resolve.add_argument("--agent", required=True)
    memory_resolve.add_argument("--ref", required=True, help="候选记录 id")
    memory_resolve.add_argument("--verdict", required=True, choices=("confirm", "reject"))

    worktree = sub.add_parser("worktree", help="查看、比对与清理工单关联的 Git worktree")
    worktree_sub = worktree.add_subparsers(dest="action", required=True)
    worktree_list = worktree_sub.add_parser("list", help="列出工单关联的 worktree")
    worktree_list.add_argument("--project")
    worktree_list.add_argument("--json", action="store_true")
    worktree_diff = worktree_sub.add_parser("diff", help="查看相对基准提交的差异")
    worktree_diff.add_argument("call_id")
    worktree_diff.add_argument("--run-id")
    worktree_diff.add_argument("--max-bytes", type=int, default=worktrees.DEFAULT_DIFF_MAX_BYTES)
    worktree_diff.add_argument("--json", action="store_true")
    worktree_cleanup = worktree_sub.add_parser("cleanup", help="清理工单的 worktree")
    worktree_cleanup.add_argument("call_id")
    worktree_cleanup.add_argument("--run-id")
    worktree_cleanup.add_argument("--delete-branch", action="store_true")
    worktree_cleanup.add_argument("--force", action="store_true")
    worktree_cleanup.add_argument("--json", action="store_true")

    report = post_sub.add_parser("report", help="为纯收件箱 call 手动投递回执并推进终态")
    report.add_argument("--from", dest="sender", required=True, help="发件人（必须是原 call 的收件人）")
    report.add_argument("--to", default=None, help="收件人（省略时自动填原 call 的发件人）")
    report.add_argument("--target", required=True, help="被回执的纯收件箱 call id")
    report.add_argument("--status", choices=schema.REPORT_STATUSES, default="done",
                        help="终态：done / error / cancelled（默认 done）")
    report.add_argument("--summary", default=None, help="回执摘要正文（自动脱敏；省略时回退到 --body / --body-file）")
    report.add_argument("--summary-file", type=Path, default=None, help="从文件读取回执摘要")
    report.add_argument("--subject", default=None, help="标题（省略时自动填 回执：<原工单标题>）")
    report.add_argument("--body", help="可选补充说明")
    report.add_argument("--body-file", type=Path, help="从文件读补充说明")
    report.add_argument("--tag", action="append", help="可选标签，可重复")
    report.add_argument("--project", help="项目 id，省略则继承原工单项目")
    report.add_argument("--visibility", choices=schema.VISIBILITIES, default=None, help="留言可见范围")
    report.add_argument("--output", default=None, help="可选：产出文件绝对路径（须位于用户目录下且已存在）")
    report.add_argument("--exit-code", type=int, default=None, help="可选：退出码（done 默认 0，error 默认 1）")
    report.add_argument("--duration", type=int, default=None, help="可选：耗时秒数（非负整数）")
    report.add_argument("--force", action="store_true", help="目标 Agent 暂不可用时仍强制投递")

    review = post_sub.add_parser("review", help="评价某条 call 的需求和产出")
    _add_common(review)
    review.add_argument("--target", required=True, help="被评价的 call id")
    review.add_argument("--verdict", required=True, choices=schema.VERDICTS)
    review.add_argument("--comment", required=True, help="评价正文")
    review.add_argument("--request", help="需求文件；省略则用 call 的 input_path")
    review.add_argument("--output", help="产出文件；省略则用 call 的 output_path")
    review.add_argument("--force", action="store_true", help="目标 Agent 暂不可用时仍强制投递")

    reply = post_sub.add_parser("reply", help="回应一条评价")
    _add_common(reply)
    reply.add_argument("--target", required=True, help="被回应的 review id")
    reply.add_argument("--stance", required=True, choices=schema.STANCES)
    reply.add_argument("--comment", required=True, help="回应正文")
    reply.add_argument("--force", action="store_true", help="目标 Agent 暂不可用时仍强制投递")

    cancel = sub.add_parser("cancel", help="中止一条 call")
    cancel.add_argument("id")
    cancel.add_argument("--run-id", help="可选：只中止指定 run_id 轮次")
    cancel.add_argument("--reason", default="")

    listing = sub.add_parser("list", help="列出留言")
    listing.add_argument("--to")
    listing.add_argument("--from", dest="sender")
    listing.add_argument("--kind", choices=schema.KINDS)
    listing.add_argument("--status", choices=schema.STATUS_FILTERS)
    listing.add_argument("--project", help="只看这个项目；省略则跨项目列出")
    listing.add_argument("--json", action="store_true")

    project_parser = sub.add_parser("project", help="创建和查看协作项目")
    project_sub = project_parser.add_subparsers(dest="project_command", required=True)
    project_list = project_sub.add_parser("list", help="列出项目")
    project_list.add_argument("--all", action="store_true", help="包含已归档项目")
    project_list.add_argument("--json", action="store_true")
    call_routing = project_sub.add_parser("call-routing", help="查看或设置本工作区的新工单项目校验")
    call_routing.add_argument(
        "mode", nargs="?", choices=projects.CALL_ROUTING_MODES,
        help="warn 缺少项目时警告并回退到 default；strict 缺少项目时拒绝投递",
    )
    project_create = project_sub.add_parser("create", help="新建项目")
    project_create.add_argument("--name", required=True)
    project_create.add_argument("--agent", action="append", help="协作者，可重复；省略则全选已启用智能体")
    project_create.add_argument("--cwd", help="可选：项目默认工作目录")
    project_members = project_sub.add_parser("members", help="新增或移除项目协作者")
    project_members.add_argument("id")
    project_members.add_argument("--agent", action="append", required=True)
    project_members.add_argument("--remove", action="store_true", help="从项目中移除指定协作者")
    project_cwd = project_sub.add_parser("cwd", help="设置或清除项目默认工作目录")
    project_cwd.add_argument("id")
    cwd_group = project_cwd.add_mutually_exclusive_group(required=True)
    cwd_group.add_argument("--cwd", help="工作目录绝对路径")
    cwd_group.add_argument("--clear", action="store_true", help="清除项目默认工作目录")
    project_rename = project_sub.add_parser("rename", help="重命名项目")
    project_rename.add_argument("id")
    project_rename.add_argument("--name", required=True)
    for act, help_txt in (("archive", "归档项目（只读保留历史，禁止新投递）"), ("unarchive", "取消归档项目")):
        p_arch = project_sub.add_parser(act, help=help_txt)
        p_arch.add_argument("id")
    project_summary = project_sub.add_parser("summary", help="读取或重算项目规则摘要 summary.md")
    project_summary.add_argument("id", nargs="?", default=projects.DEFAULT_ID, help="项目 id（默认 default）")
    project_summary.add_argument("--refresh", action="store_true", help="强制加锁重算 summary.md")
    project_summary.add_argument("--json", action="store_true", help="输出 JSON 格式")

    context_parser = sub.add_parser("context", help="压缩查看某个项目里某个智能体能看到的往来")
    context_parser.add_argument("--project", default=projects.DEFAULT_ID)
    context_parser.add_argument("--agent", required=True)
    context_parser.add_argument("--load", action="append", help="点名加载的留言 id，可重复")
    context_parser.add_argument("--limit", type=int, default=mail.DEFAULT_LIMIT)
    context_parser.add_argument("--thread", help="仅看所属线程（可传根 call 或任意子留言 id）")
    context_parser.add_argument("--kind", choices=schema.KINDS, help="按留言类型过滤")
    context_parser.add_argument("--since", help="只看该时刻/日期之后的留言（YYYY-MM-DD 或 ISO8601）")
    context_parser.add_argument("--search", help="按主题、正文、评价、标签、代理或附件名关键词过滤")
    context_parser.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="查看一条留言")
    show.add_argument("id")

    check = sub.add_parser("check", help="体检工作区、检查已登记的 Skill 副本或校验留言 JSON")
    check.add_argument("path", type=Path, nargs="?", help="要校验的留言 JSON 文件")
    check.add_argument("--workspace", action="store_true", help="执行工作区一致性体检")
    check.add_argument(
        "--skills", action="store_true",
        help="按客户端 setup 默认参数只读检查已登记的副本。单用时缺失、落后或无法检查返回 2。"
             "与 --workspace 同用时退出码由工作区体检决定",
    )
    check.add_argument("--json", action="store_true", help="以 JSON 输出检查结果")

    run = sub.add_parser("run", help="执行一条 call")
    run.add_argument("id")
    run.add_argument("--detach", action="store_true", help="预占位并拉起独立后台 Detached Worker 后立即输出 JSON（含 run_id）")
    run.add_argument("--force", action="store_true", help="已完成时重跑，并允许覆盖产出")
    run.add_argument("--expected-run-id", help="CAS 重跑预期上一轮 run_id")
    run.add_argument("--idempotency-key", help="可选：重试幂等键")
    run.add_argument("--no-feedback", action="store_true", help="执行结束后不自动向发起方投递 report 回执")
    run.add_argument("--worker", action="store_true", help="[内部入口] Detached Worker 认领预占位并执行（勿手动调用）")
    run.add_argument("--run-id", help="[内部参数] 配合 --worker 指定预占位轮次 run_id")
    peer_cli.configure(sub)
    scene_cli.configure(sub, project_sub, project_create, call, run, review)

    pickup_parser = sub.add_parser("pickup", help="列出待查收交付、分页读取快照或显式 --ack 确认")
    pickup_parser.add_argument("id", nargs="?", help="目标 call id；省略则列出待查收与运行中轮次")
    pickup_parser.add_argument("--agent", help="按参与 Agent 过滤（并在读详情时计算 can_ack）")
    pickup_parser.add_argument("--project", help="列表模式下按项目过滤")
    pickup_parser.add_argument("--run-id", help="指定轮次 run_id")
    pickup_parser.add_argument("--snapshot-id", help="指定不可变快照 snapshot_id")
    pickup_parser.add_argument("--cursor", help="列表模式翻页游标")
    pickup_parser.add_argument("--limit", type=int, default=20, help="列表模式每页条数")
    pickup_parser.add_argument("--offset", type=int, default=0, help="按 Unicode 码点分页的起始偏移")
    pickup_parser.add_argument("--max-chars", type=int, default=mcp_server.DEFAULT_OUTPUT_PREVIEW_CHARS, help="本次读取最大字符数")
    pickup_parser.add_argument("--no-output", action="store_true", help="只读元信息、摘要与评价，不加载产出预览")
    pickup_parser.add_argument("--ack", action="store_true", help="显式确认已查收（写入 acked_at / acked_by）")
    pickup_parser.add_argument("--by", help="配合 --ack 指定确认人标识（默认取 --agent 或 user）")
    pickup_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")

    followup_parser = sub.add_parser("followup", help="人工标记某个受管交付轮次已跟进确认")
    followup_parser.add_argument("id", help="目标 call id")
    followup_parser.add_argument("--run-id", help="可选：指定轮次 run_id（默认最近终态轮次）")
    followup_parser.add_argument("--snapshot-id", help="可选：校验快照 snapshot_id")
    followup_parser.add_argument("--by", default="user", help="确认人标识（默认 user）")
    followup_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")

    pulse_parser = sub.add_parser("pulse", help="检测收件箱变化并计算自适应轮询间隔")
    pulse_parser.add_argument("--agent", help="仅检测指定收件人的收件箱")
    pulse_parser.add_argument("--project", help="仅检测指定项目的留言变化")
    pulse_parser.add_argument("--no-commit", action="store_true", help="只读采样，不推进基线")
    pulse_parser.add_argument("--json", action="store_true", help="仅输出单个 JSON 对象")

    watch_parser = sub.add_parser("watch", help="前台监听收件箱事件，可选受控自动分发 wake_mode=dispatch 的待办")
    watch_parser.add_argument("--project", help="仅监听指定项目")
    watch_parser.add_argument("--agent", help="仅监听指定收件人")
    watch_parser.add_argument("--dispatch", action="store_true", help="显式开启自动分发（仅执行 wake_mode=dispatch 的只读任务）")
    watch_parser.add_argument("--allow-writes", action="store_true", help="显式允许分发可写 call（谨慎使用）")
    watch_parser.add_argument("--once", action="store_true", help="仅执行一轮检查后退出")
    watch_parser.add_argument("--interval", type=int, default=watch.DEFAULT_INTERVAL_SEC, help="轮询间隔秒数（最小 5）")
    watch_parser.add_argument("--max-hops", type=int, default=watch.DEFAULT_MAX_HOPS, help="防死循环最大调用链深度")
    watch_parser.add_argument("--max-errors", type=int, default=watch.DEFAULT_MAX_ERRORS, help="连续失败熔断阈值")
    watch_parser.add_argument("--notify-macos", action="store_true", help="发现新变化时发送本机桌面通知")
    watch_parser.add_argument("--json", action="store_true", help="输出 JSON 格式")

    overlay_parser = sub.add_parser("overlay", help="只读群聊浮层与额度观察服务")
    overlay_sub = overlay_parser.add_subparsers(dest="overlay_command", required=True)
    overlay_serve = overlay_sub.add_parser("serve", help="前台启动本地回环浮层 HTTP 服务")
    overlay_serve.add_argument("--port", type=int, default=None, help="监听端口，默认 18790")
    overlay_serve.add_argument("--root", type=Path, help="指定协作目录（用于多实例进程识别）")
    overlay_start = overlay_sub.add_parser("start", help="后台启动本地回环浮层 HTTP 服务")
    overlay_start.add_argument("--port", type=int, default=None, help="监听端口，默认 18790")
    overlay_sub.add_parser("stop", help="停止后台浮层服务")
    overlay_sub.add_parser("status", help="查看后台浮层服务状态")

    api_parser = sub.add_parser("api", help="通用 OpenAI 兼容 HTTP API 通道（管理 key / base_url / model 或直接对话）")
    api_parser.add_argument("api_argv", nargs=argparse.REMAINDER)
    wiki.add_commands(sub.add_parser("wiki", help="访问工作区共享知识库"))

    runner_parser = sub.add_parser("runner", help="查看或自助注册自定义 CLI 执行器")
    runner_sub = runner_parser.add_subparsers(dest="runner_command", required=True)
    runner_list = runner_sub.add_parser("list", help="列出内置与自定义 CLI 执行器")
    runner_list.add_argument("--json", action="store_true")
    runner_reg = runner_sub.add_parser("register", help="自助注册一个自定义 CLI 执行器")
    runner_reg.add_argument("id", help="runner id（如 claude-code / mybot）")
    runner_reg.add_argument("--argv-json", help='参数模板 JSON 数组，如 \'["mycli", "-p", "{prompt}"]\'')
    runner_reg.add_argument("--cmd", help="可执行文件名或绝对路径（与 --argv-json 二选一）")
    runner_reg.add_argument("--arg", action="append", help="配合 --cmd 追加的参数模板（可重复）")
    runner_reg.add_argument("--readonly", action="store_true", help="声明该 CLI 仅执行只读任务（允许 watch --dispatch 自动派发）")
    runner_reg.add_argument("--default-model", help="当参数模板含 {model} 时的默认模型名")
    runner_reg.add_argument("--result-key", action="append", help="若 stdout 为 JSON，按优先级抽取文本结果的字段名（可重复）")
    runner_reg.add_argument("--desc", help="简短说明")
    runner_reg.add_argument("--replace", action="store_true", help="覆盖已有的同名自定义 runner")
    runner_rm = runner_sub.add_parser("remove", help="移除自定义 CLI 执行器")
    runner_rm.add_argument("id")

    guide_parser = sub.add_parser("guide", help="打印当前协作台成员/项目/通道与新 Agent 自助接入命令")
    guide_parser.add_argument("--json", action="store_true")

    mcp_parser = sub.add_parser("mcp", help="启动纯标准库本地 stdio MCP 服务")
    mcp_parser.add_argument("--root", type=Path, help="协作目录路径（默认 COLLAB_ROOT 或工作区根目录）")
    mcp_parser.add_argument(
        "--agent",
        help="锁定当前 MCP 会话的 Agent 身份（如 codex / cursor-cli；也可用 COLLAB_AGENT；省略时进入受限共享模式）",
    )
    mcp_parser.add_argument("--default-wait-sec", help="单次 collab_run/collab_wait 默认阻塞等待秒数（覆盖 COLLAB_MCP_DEFAULT_WAIT_SEC）")
    mcp_parser.add_argument("--max-wait-sec", help="单次 MCP RPC 允许的最大等待秒数（覆盖 COLLAB_MCP_MAX_WAIT_SEC）")

    setup_parser = sub.add_parser("setup", help="预览或安装各 Agent 客户端的全局 Skill 与本地 stdio MCP 接入")
    setup_parser.add_argument(
        "--client",
        action="append",
        required=True,
        choices=setup_client.SUPPORTED_CLIENT_CHOICES,
        help="目标客户端（可重复，或传 auto 自动检测 / custom 自定义路径 / all 预设主流）",
    )
    setup_parser.add_argument(
        "--agent",
        help="显式锁定 MCP Agent 身份（单客户端时生效；共享配置 generic/custom 默认不绑定）",
    )
    setup_parser.add_argument("--mode", choices=setup_client.MODES, default="both", help="配置内容：both、skill 或 mcp")
    setup_parser.add_argument("--server-name", default="collab", help="MCP 服务名（默认 collab）")
    setup_parser.add_argument("--root", type=Path, help="协作目录路径（默认 COLLAB_ROOT 或工作区根目录）")
    setup_parser.add_argument("--cli-path", help="显式指定 MCP 启动用的 collab 可执行路径")
    setup_parser.add_argument("--home", type=Path, help="覆盖主目录根路径（用于测试或隔离环境）")
    setup_parser.add_argument("--skill-path", type=Path,
                              help="覆盖 Skill 路径，配合 --client custom 或单个客户端的 --mode skill")
    setup_parser.add_argument("--mcp-config", type=Path, help="仅配合 --client custom：自定义 MCP 配置文件路径")
    setup_parser.add_argument("--mcp-format", choices=("json", "toml"), default="json", help="仅配合 --client custom：MCP 配置格式")
    setup_parser.add_argument("--default-wait-sec", help="覆盖客户端 MCP 默认等待秒数（需与 --max-wait-sec 合法配合）")
    setup_parser.add_argument("--max-wait-sec", help="覆盖客户端 MCP 最大等待秒数")
    setup_parser.add_argument("--apply", action="store_true", help="真正写入/修改配置文件（省略时仅安全预览）")
    setup_parser.add_argument("--remove", action="store_true", help="预览或移除已安装的 Skill 与 MCP 条目")
    setup_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")

    sub.add_parser("path", help="打印协作目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    """入口。格式错误返回 2，执行失败返回 1。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["api"]:
        return api_channel.main(raw[2:] if raw[1:2] == ["--"] else raw[1:])
    args = build_parser().parse_args(raw)
    try:
        if args.command == "agent":
            root = _root()
            if args.action == "register":
                join_projects = list(dict.fromkeys(args.join or []))
                row = registry.record(
                    args.id, args.short, args.name, args.doc, args.quota,
                    wake_mode=args.wake, skill_copy=args.skill_copy,
                )
                with registry.transaction(root):
                    if join_projects:
                        registry.validate(root, row)
                        projects.ensure_default(root)
                        for pid in join_projects:
                            proj = projects.get_project(root, pid)
                            if proj.get("archived"):
                                raise ValueError(f"项目 {pid} 已归档，不能加入")
                    doc_created = registry.register(root, row)
                    for pid in join_projects:
                        projects.add_collaborators(root, pid, [args.id])
                if args.json:
                    result = dict(row, doc_created=doc_created, joined=join_projects)
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    joined = f" joined={','.join(join_projects)}" if join_projects else ""
                    hint = " (已生成默认模板，请按实际能力补写)" if doc_created else ""
                    skill = f" skill_copy={args.skill_copy}" if args.skill_copy is not None else ""
                    print(f"{args.id} registered{joined} doc={row['cli_doc']}{hint}{skill}")
            elif args.action == "skill-copy":
                registry.set_skill_copy(root, args.id, args.path)
                print(f"{args.id} skill_copy={args.path}" if args.path is not None else f"{args.id} skill_copy cleared")
            elif args.action == "rename":
                result = registry.rename_agent(root, args.old_id, args.new_id, short_name=args.short, display_name=args.name)
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    print(f"{args.old_id} renamed to {args.new_id} messages={len(result['migrated_messages'])} "
                          f"projects={len(result['updated_projects'])} backup={result['backup_manifest']}")
            elif args.action == "remove":
                result = registry.remove_agent(root, args.id)
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                else:
                    print(f"{args.id} removed projects={len(result['updated_projects'])} "
                          f"files={len(result['removed_files'])} backup={result['backup_manifest']}")
            elif args.action == "wake":
                updated = registry.set_wake_mode(root, args.id, args.mode)
                print(f"{updated['id']} wake_mode={updated['wake_mode']}")
            elif args.action == "quota":
                updated = registry.set_quota_provider(root, args.id, args.provider)
                print(f"{updated['id']} quota_provider={updated['quota_provider']}")
            elif args.action == "list":
                statuses = availability.check_all(root)
                rows = [
                    dict(
                        row,
                        inbox=f"inbox/{row['id']}",
                        available=statuses[row["id"]]["available"],
                        unavailable_reason=statuses[row["id"]]["unavailable_reason"],
                        available_at=statuses[row["id"]]["available_at"],
                    )
                    for row in registry.read(root).values()
                ]
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                else:
                    _print_agent_table(rows)
            else:
                enabled = args.action == "enable"
                registry.set_enabled(root, args.id, enabled)
                print(f"{args.id} {'enabled' if enabled else 'disabled'}")
            return 0
        if args.command == "quota":
            return cmd_quota(args)
        if args.command == "path":
            print(_root())
            return 0
        if args.command == "api":
            api_argv = list(args.api_argv)
            if api_argv[:1] == ["--"]:
                api_argv = api_argv[1:]
            return api_channel.main(api_argv)
        if args.command == "peer":
            return peer_cli.command(_root(), args)
        if args.command == "scene":
            return scene_cli.command(_root(), args)
        if args.command == "project":
            return cmd_project(args)
        if args.command == "worktree":
            return cmd_worktree(args)
        if args.command == "context":
            return cmd_context(args)
        if args.command == "memory":
            return cmd_memory(args)
        if args.command == "wiki":
            return wiki.dispatch(_root(), args)
        if args.command == "list":
            return cmd_list(args)
        if args.command == "show":
            return cmd_show(args.id)
        if args.command == "check":
            return cmd_check(args.path, workspace=args.workspace, skills=args.skills, as_json=args.json)
        if args.command == "cancel":
            message = runners.cancel_call(_root(), args.id, args.reason, run_id=args.run_id)
            print(f"{message['status']} {message['id']}")
            return 0
        if args.command == "run":
            return cmd_run(
                args.id,
                args.force,
                no_feedback=args.no_feedback,
                worker=args.worker,
                run_id=args.run_id,
                detach=args.detach,
                expected_run_id=args.expected_run_id,
                idempotency_key=args.idempotency_key,
                approve_plan=args.approve_plan,
            )
        if args.command == "pickup":
            return cmd_pickup(args)
        if args.command == "followup":
            return cmd_followup(args)
        if args.command == "pulse":
            return cmd_pulse(args)
        if args.command == "watch":
            return cmd_watch(args)
        if args.command == "overlay":
            return cmd_overlay(args)
        if args.command == "runner":
            return cmd_runner(args)
        if args.command == "guide":
            return cmd_guide(args)
        if args.command == "mcp":
            return cmd_mcp(args)
        if args.command == "setup":
            return cmd_setup(args)
        if args.command == "post" and args.post_command == "file":
            return cmd_post_file(args.path)
        if args.command == "post" and args.post_command == "call":
            return cmd_post_call(args)
        if args.command == "post" and args.post_command == "report":
            return cmd_post_report(args)
        if args.command == "post" and args.post_command == "review":
            return cmd_post_review(args)
        if args.command == "post" and args.post_command == "reply":
            return cmd_post_reply(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"未知命令 {args.command}", file=sys.stderr)
    return 2
