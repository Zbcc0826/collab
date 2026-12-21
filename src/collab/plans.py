"""冻结单步意图、输入与本地执行计划。计划不含用户路径、命令或环境变量。"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

from collab import decisions, deliveries, projects, registry, runners, scenes, schema


def encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode() + b"\n"


def digest(plan: dict) -> str:
    return hashlib.sha256(encode({k: v for k, v in plan.items() if k != "plan_id"})).hexdigest()


def reference(delivery: dict) -> dict:
    return {"call_id": delivery["call_id"], **decisions.reference(delivery)}


def read_delivery(root: Path, msg: dict, run: dict) -> dict[str, bytes]:
    d = run.get("delivery")
    plan = run.get("plan") or msg["call"].get("plan")
    if (not isinstance(d, dict) or not isinstance(plan, dict) or d.get("plan_id") != plan.get("plan_id")
            or plan.get("plan_id") != digest(plan) or plan.get("call_id") != msg["id"]
            or plan.get("project_id") != projects.project_of(msg)):
        raise ValueError("本轮缺少交付或计划不匹配")
    return deliveries.read_files(root, projects.project_of(msg), msg["id"], run["run_id"], d)


def _local_source(root: Path, msg: dict, ref: dict) -> tuple[dict, dict[str, bytes]]:
    if not isinstance(ref, dict) or set(ref) != {"call_id", *decisions.REFERENCE_FIELDS}:
        raise ValueError("引用须包含工单、轮次、交付和清单摘要")
    decisions.reference(ref)
    source = schema.find_message(root, schema._check_id(ref["call_id"]))[1]
    if (source.get("kind") != "call" or projects.project_of(source) != msg["project"]
            or not all(schema.can_read_message(source, msg[k]) for k in ("from", "to"))
            or (schema.effective_visibility(source) == "participants" and msg["visibility"] != "participants")):
        raise ValueError("须引用同项目、相同或更窄可见范围的成片")
    run = schema.get_run_record(source, ref["run_id"])
    if (not run or run.get("status") != "done" or not run.get("delivery")
            or reference(run["delivery"]) != ref
            or (run.get("plan") or source["call"].get("plan", {})).get("action") != "video.render"):
        raise ValueError("未找到匹配的成片交付")
    return run["delivery"], read_delivery(root, source, run)


def _package(files: dict[str, bytes]) -> tuple[dict, dict[str, bytes]]:
    try:
        manifest = json.loads(files["source.json"], object_pairs_hook=deliveries._unique_fields)
    except (KeyError, UnicodeError, ValueError, RecursionError):
        raise ValueError("缺少或无法读取原始交付清单") from None
    if not isinstance(manifest, dict):
        raise ValueError("交付清单无效")
    manifest = deliveries._validate_manifest(manifest, project_id=manifest.get("project_id"),
                                            call_id=manifest.get("call_id"), run_id=manifest.get("run_id"))
    items = deliveries._normalize_files({k: v for k, v in files.items() if k != "source.json"})
    if manifest["files"] != deliveries._file_entries(items):
        raise ValueError("复验包缺件或内容与原始清单不符")
    return manifest, dict(items)


def freeze(root: Path, msg: dict, project: dict, intent: dict, imported: dict | None,
           *, request_digest: str) -> tuple[dict, dict]:
    from collab import media

    if not isinstance(intent, dict):
        raise ValueError("intent 必须是单一动作请求")
    action = intent.get("action")
    scene = scenes.checked(project["scene"])
    scenes.authorize(scene, action)
    if scene["preset_version"] != 1:
        raise ValueError("此版本未安装，请项目负责人检查预设")
    if set(intent) - ({"action", "shot"} if action == "video.render" else {"action", "source"}):
        raise ValueError("该受限动作包含未授权的参数")
    files = dict(imported or {})
    source = None
    shot = None
    if action == "video.render":
        if set(files) - {"timeline.json"}:
            raise ValueError("合成仅接受声明式时间轴")
        files = media.source_files(intent.get("shot"), files.get("timeline.json"))
        shot = json.loads(files["timeline.json"])["shot"]
    else:
        if "source" in intent:
            if files:
                raise ValueError("受管交付与本地导入不可同时指定")
            manifest, contents = _local_source(root, msg, intent["source"])
            source = reference(manifest)
            if action == "media.probe":
                files = {"preview.mp4": contents["preview.mp4"]}
            else:
                files = dict(contents, **{"source.json": encode(manifest)})
        if action == "media.probe":
            if set(files) != {"preview.mp4"} or not files["preview.mp4"]:
                raise ValueError("探测需要一份受管 MP4 或用本地命令明确导入")
        else:
            manifest, contents = _package(files)
            source = reference(manifest)
            media.validate_package(contents)
    items = deliveries._normalize_files(files)
    plan = {
        "version": 1, "revision": 1, "project_id": project["id"], "call_id": msg["id"], "scene": scene,
        "action": action, "steps": list(scenes.STEPS[action]), "tools": media.tool_lock(action),
        "source": source, "shot": shot, "inputs": deliveries._file_entries(items),
        "outputs": sorted(media.OUTPUTS[action]), "node": "local", "network": False,
        "budget": 0, "implementation": "cpu-v1", "request_sha256": request_digest,
    }
    return dict(plan, plan_id=digest(plan)), files


def _base(msg: dict) -> tuple:
    return ("projects", projects._validate_project_id(msg["project"]), "artifacts",
            deliveries._validate_call_id(msg["id"]))


@contextmanager
def staged_inputs(root: Path, msg: dict, inputs: dict):
    """只在消息写入成功后保留本次创建的版本目录。"""
    key = deliveries._validate_plan_id(msg["call"]["plan"]["plan_id"])
    with runners._walk_dir_fd(root, (*_base(msg), "inputs"), create=True) as fd:
        os.mkdir(key, 0o700, dir_fd=fd)
        try:
            with runners._walk_dir_fd(root, (*_base(msg), "inputs", key)) as directory:
                for name, data in inputs.items():
                    deliveries._write_exclusive(directory, name, data)
                os.fsync(directory)
            os.fsync(fd)
            yield
        except BaseException:
            deliveries._remove_tree_at(fd, key)
            raise


def _check_request(root: Path, msg: dict, plan: dict) -> None:
    try:
        with runners._walk_dir_fd(root, _base(msg)) as directory:
            request = deliveries._read_regular_file(directory, "input.md", max_bytes=4 * schema.INLINE_PROMPT_MAX + 4)
    except (ValueError, OSError) as exc:
        raise ValueError("原任务说明 input.md 缺失或不可读，请恢复原文件") from exc
    if hashlib.sha256(request).hexdigest() != plan.get("request_sha256"):
        raise ValueError("原任务说明 input.md 已变更，不能沿用旧计划")


def read_inputs(root: Path, msg: dict) -> dict[str, bytes]:
    plan = msg["call"]["plan"]
    _check_request(root, msg, plan)
    result = {}
    try:
        key = deliveries._validate_plan_id(plan["plan_id"])
        with runners._walk_dir_fd(root, (*_base(msg), "inputs", key)) as directory:
            for entry in plan["inputs"]:
                name = deliveries._validate_filename(entry["name"])
                try:
                    result[name] = deliveries._read_regular_file(directory, name, max_bytes=deliveries.MAX_FILE_BYTES)
                except ValueError as exc:
                    raise ValueError(f"输入 {name} 缺失或不可读，请恢复原文件后重试") from exc
                if hashlib.sha256(result[name]).hexdigest() != entry["sha256"]:
                    raise ValueError(f"输入 {name} 已变更，不能沿用旧计划")
    except OSError as exc:
        raise ValueError("冻结输入目录不可用，未执行") from exc
    if deliveries._file_entries(deliveries._normalize_files(result)) != plan["inputs"]:
        raise ValueError("冻结输入与计划不一致")
    return result


def revise(root: Path, call_id: str, expected_run_id: str, previous_plan: str,
           intent: dict, imported: dict | None = None) -> dict:
    """用户明确换输入时冻结下一版。旧轮次仍然只指向当时的计划。不会开工。"""
    schema.validate_run_id(expected_run_id)
    with registry.transaction(root):
        path, observed = schema.find_message(root, schema._check_id(call_id))
        if not isinstance((observed.get("call") or {}).get("plan"), dict):
            raise ValueError("旧式工单不能变更受限计划")
        project = projects.require_collaborators(root, observed["project"], observed["from"], observed["to"])
        with runners._locked_message(path, root=root) as msg:
            last = schema.get_run_record(msg)
            before = msg["call"]["plan"]
            if (not last or last["run_id"] != expected_run_id or msg.get("status") not in ("done", "error")
                    or previous_plan != before.get("plan_id") or previous_plan != digest(before)):
                raise ValueError("轮次或计划已更新，请重新打开核对")
            if not isinstance(intent, dict) or intent.get("action") != before["action"]:
                raise ValueError("修改动作或验收目标请另建关联工单")
            _check_request(root, msg, before)
            candidate, inputs = freeze(root, msg, project, intent, imported, request_digest=before["request_sha256"])
            if all(before[k] == candidate[k] for k in ("inputs", "source", "scene", "tools")):
                raise ValueError("内容未变化，请直接重跑原计划")
            candidate.update(revision=before.get("revision", 1) + 1, previous_plan_id=previous_plan)
            candidate["plan_id"] = digest(candidate)
            msg["call"]["plan"] = candidate
            with staged_inputs(root, msg, inputs):
                schema.write_message(path, msg)
    schema.mark_summary_dirty(root, project["id"])
    return candidate


def preflight(root: Path, msg: dict, approval: str | None) -> dict[str, bytes]:
    """执行前重验。模板选项以冻结版本为准，人员、撤权和执行端条件以当前为准。"""
    from collab import media

    call = msg["call"]
    plan = call.get("plan")
    if (not isinstance(plan, dict) or not approval or digest(plan) != approval or approval != plan.get("plan_id")
            or plan.get("project_id") != msg["project"] or plan.get("call_id") != msg["id"]):
        raise ValueError("请在本机核对并批准本轮完整计划（--approve-plan），计划变更后需重新确认")
    if (call.get("cli") != scenes.SCENE_CLI or call.get("dispatch_mode") != "manual"
            or any(call.get(k) for k in ("worktree", "model", "mode", "sandbox", "overwrite"))
            or plan.get("version") != 1 or plan.get("node") != "local" or plan.get("network") is not False
            or plan.get("implementation") != "cpu-v1" or plan.get("budget") != 0):
        raise ValueError("执行设置与本机受限计划不一致")
    base = root.resolve().joinpath(*_base(msg))
    if any(Path(call[key]) != base / name for key, name in (("input_path", "input.md"), ("output_path", "output.txt"))):
        raise ValueError("受限任务只使用本单托管路径")
    projects.require_collaborators(root, msg["project"], msg["from"], msg["to"])
    agents = registry.read(root)
    if not all(agents.get(msg[k], {}).get("enabled") for k in ("from", "to")):
        raise ValueError("参与者已停用")
    action = plan["action"]
    scenes.authorize(plan["scene"], action)
    if plan["scene"]["preset_version"] != 1 or plan["steps"] != scenes.STEPS[action] or (
        plan["outputs"] != sorted(media.OUTPUTS[action])
    ):
        raise ValueError("预设或子动作版本不一致，请先核对")
    inputs = read_inputs(root, msg)
    if media.tool_lock(action) != plan["tools"]:
        raise ValueError("本机工具版本与计划不符，请恢复锁定版本或新建关联工单")
    return inputs


def execute(root: Path, msg: dict, run_id: str, active) -> tuple[str, dict]:
    from collab import media

    run = schema.get_run_record(msg, run_id)
    if (not run or not run.get("managed") or run.get("status") != "running"
            or run.get("plan") != msg["call"].get("plan")):
        raise ValueError("受限动作只能由已授权的活动轮次运行")
    inputs = preflight(root, msg, run.get("approved_plan"))
    plan = msg["call"]["plan"]
    if plan["action"] == "video.verify":
        manifest, inputs = _package(inputs)
        if reference(manifest) != plan["source"]:
            raise ValueError("复验目标变更")
    text, files = media.execute(plan, inputs, active)
    if not active() or sorted(files) != plan["outputs"]:
        raise ValueError("执行已中止或交付文件与计划不符")
    media.check_evidence(plan, files)
    return text, files


def matching_verification(root: Path, msg: dict, run: dict) -> tuple[dict, dict] | None:
    from collab import media

    ref = reference(run["delivery"])
    messages = schema.list_messages(root, project=msg["project"])
    verdicts = decisions.by_run(messages)
    failure = None
    for other in reversed(messages):
        if (other.get("kind") != "call" or not schema.can_read_message(other, msg["from"])
                or not schema.can_read_message(other, msg["to"])
                or (schema.effective_visibility(msg) == "project" and schema.effective_visibility(other) == "participants")):
            continue
        for checked in reversed(schema.get_call_runs(other)):
            plan = checked.get("plan") or (other.get("call") or {}).get("plan") or {}
            if plan.get("action") != "video.verify" or plan.get("source") != ref:
                continue
            decision = verdicts.get((other["id"], checked.get("run_id")))
            if decision and decision["review"]["verdict"] != "accept":
                failure = failure or "对应的复验报告已被退回，请重新复验"
                continue
            if not checked.get("managed") or checked.get("status") != "done" or not checked.get("delivery"):
                if checked.get("status") == "error":
                    failure = failure or "本轮复验执行失败，请查看复验工单"
                continue
            try:
                files = read_delivery(root, other, checked)
                media.check_evidence(plan, files)
            except (OSError, ValueError, KeyError, TypeError):
                failure = failure or "复验报告缺件或校验失败，请恢复原报告或重新复验"
                continue
            return reference(checked["delivery"]), json.loads(files["verification.json"])
    if failure:
        raise ValueError(failure)
    return None


def check_acceptance(root: Path, msg: dict, run: dict, *, played: bool) -> dict:
    from collab import media

    files = read_delivery(root, msg, run)
    plan = run.get("plan") or msg["call"]["plan"]
    media.check_evidence(plan, files)
    evidence = {"checked": True}
    if plan["action"] == "video.render":
        verified = matching_verification(root, msg, run)
        if not verified:
            raise ValueError("该份成片尚无有效的独立复验报告，请先发起复验")
        if not played:
            raise ValueError("请完整播放并核对样片后明确确认（--played）")
        evidence.update(played=True, verification=verified[0])
    return evidence
