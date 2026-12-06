"""收件箱留言的固定格式。

每条留言都有同一组必填字段。调用 CLI、评价、回应评价分别放在
call / review / reply 里，只有与 kind 对应的那一块可以出现。
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from collab import adapters, projects, registry

# run 可以实际拉起的 CLI。gemini 只收留言，不在这里执行。
RUNNABLE_CLIS = adapters.BUILTIN_CLIS
KINDS = ("call", "review", "reply", "report")
REPORT_STATUSES = ("done", "error", "cancelled")
REPORT_SUMMARY_MAX = 400
STATUS_FILTERS = ("pending", "running", "done", "error", "cancelling", "cancelled")
CANCEL_REASON_MAX = 500
RUN_FIELDS = {
    "runner_stage", "runner_pid", "run_token", "relay_job_id", "relay_dir",
    "cancel_reason", "cancel_requested_at",
}
VERDICTS = ("accept", "revise", "reject")
STANCES = ("accept", "clarify", "disagree")
SANDBOXES = ("read-only", "workspace-write")
AGY_MODES = ("plan", "accept-edits")
CURSOR_MODES = ("plan", "ask", "edit")

_IMPORT_HOME = Path.home()
HOME_ROOT = _IMPORT_HOME
_PKG_PARENT = Path(__file__).resolve().parents[1]
_SOURCE_CHECKOUT = _PKG_PARENT.name == "src" and (_PKG_PARENT.parent / "bin" / "collab").is_file()
DEFAULT_WORKSPACE = _PKG_PARENT.parent if _SOURCE_CHECKOUT else _PKG_PARENT

# 留言正文和标题的长度上限，避免收件箱被塞进整份源码。
SUBJECT_MAX = 200
BODY_MAX = 20_000
INLINE_PROMPT_MAX = 200_000
COMMENT_MAX = 8_000
TAG_MAX = 8
TAG_LEN = 32
TIMEOUT_MIN = 30
TIMEOUT_MAX = 3600
DEFAULT_TIMEOUT = 600

_ID_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")


def workspace_root() -> Path:
    """解析协作目录，不创建目录。可用 COLLAB_ROOT 覆盖默认位置。"""
    override = (os.environ.get("COLLAB_ROOT") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    use_default = _SOURCE_CHECKOUT or DEFAULT_WORKSPACE != _PKG_PARENT
    if use_default and DEFAULT_WORKSPACE.is_dir() and os.access(DEFAULT_WORKSPACE, os.W_OK):
        return DEFAULT_WORKSPACE
    fallback = Path.home() / ".local" / "share" / "collab" / "workspace"
    return fallback.resolve()


def inbox_dir(root: Path, agent: str) -> Path:
    """某个代理的收件箱目录。"""
    agents = registry.read(root)
    if agent not in agents:
        raise ValueError(f"未知代理 {agent}，只能是 {'、'.join(agents)}")
    return root / "inbox" / agent


def ensure_inboxes(root: Path) -> None:
    """三个收件箱目录都建出来。"""
    for agent in registry.read(root):
        inbox_dir(root, agent).mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    """本机时区的秒级时间戳。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_id(sender: str, kind: str) -> str:
    """生成可做文件名的留言 id。"""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    return f"{stamp}-{sender}-{kind}-{uuid.uuid4().hex[:8]}"


def _require_text(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError(f"{label} 不能为空")
    if len(text) > limit:
        raise ValueError(f"{label} 最长 {limit} 字")
    return text


def _check_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 80:
        raise ValueError("id 必须是 1 到 80 个字符")
    if any(ch not in _ID_CHARS for ch in value):
        raise ValueError("id 只能包含字母、数字、点、下划线和短横线")
    return value


def home_root() -> Path:
    """允许路径落点的当前用户主目录。测试改 HOME 或 HOME_ROOT 均生效。"""
    if HOME_ROOT != _IMPORT_HOME:
        return HOME_ROOT.resolve()
    return Path.home().resolve()


def require_under_home(path: Path) -> Path:
    """把路径收成绝对路径，并限制在用户主目录或当前协作目录下。"""
    if not path.is_absolute():
        raise ValueError(f"路径必须是绝对路径：{path}")
    resolved = path.expanduser().resolve()
    home = home_root()
    ws_root = workspace_root().resolve()
    allowed_roots = (home,) if ws_root == home or home in ws_root.parents else (home, ws_root)
    if any(resolved == root_dir or root_dir in resolved.parents for root_dir in allowed_roots):
        return resolved
    raise ValueError(f"路径必须在 {home} 下：{path}")


def _optional_path(value: Any, label: str, *, must_exist: bool = False, kind: str = "file") -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    resolved = require_under_home(Path(value))
    if must_exist:
        if kind == "file" and not resolved.is_file():
            raise ValueError(f"{label} 不是已存在的文件：{resolved}")
        if kind == "dir" and not resolved.is_dir():
            raise ValueError(f"{label} 不是已存在的目录：{resolved}")
    return str(resolved)


def _tags(value: Any) -> list[str]:
    if value in (None, []):
        return []
    if not isinstance(value, list):
        raise ValueError("tags 必须是字符串数组")
    if len(value) > TAG_MAX:
        raise ValueError(f"tags 最多 {TAG_MAX} 个")
    cleaned = []
    for item in value:
        text = _require_text(item, "tag", TAG_LEN)
        if any(ch.isspace() for ch in text):
            raise ValueError("tag 不能包含空白")
        cleaned.append(text)
    return cleaned


def _timeout(value: Any) -> int:
    if value in (None, ""):
        return DEFAULT_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("timeout_sec 必须是整数")
    if not TIMEOUT_MIN <= value <= TIMEOUT_MAX:
        raise ValueError(f"timeout_sec 必须在 {TIMEOUT_MIN} 到 {TIMEOUT_MAX} 秒之间")
    return value


def validate_call(
    raw: Any,
    *,
    root: Path | None = None,
    allow_missing_input: bool = False,
    allow_missing_output_parent: bool = False,
    default_cwd: str | None = None,
) -> dict[str, Any]:
    """校验 call 块。post 时输入文件必须已经存在（或由托管附件生成）。"""
    if not isinstance(raw, dict):
        raise ValueError("call 必须是对象")
    cli = raw.get("cli")
    if cli not in RUNNABLE_CLIS and (root is None or not isinstance(cli, str) or adapters.get_runner(root, cli) is None):
        allowed_clis = adapters.all_runnable_clis(root) if root is not None else RUNNABLE_CLIS
        raise ValueError(f"cli 只能是 {'、'.join(allowed_clis)}")
    input_path = _optional_path(raw.get("input_path"), "input_path", must_exist=not allow_missing_input, kind="file")
    if not input_path:
        raise ValueError("call 必须给出 input_path")
    output_path = _optional_path(raw.get("output_path"), "output_path")
    if not output_path:
        raise ValueError("call 必须给出 output_path")
    if input_path == output_path:
        raise ValueError("input_path 和 output_path 不能是同一个文件")
    parent = Path(output_path).parent
    if not allow_missing_output_parent and not parent.is_dir():
        raise ValueError(f"output_path 的父目录不存在：{parent}")
    cwd_text = raw.get("cwd")
    if cwd_text not in (None, ""):
        cwd = _optional_path(cwd_text, "cwd", must_exist=True, kind="dir")
    elif default_cwd not in (None, ""):
        cwd = _optional_path(default_cwd, "cwd", must_exist=True, kind="dir")
    else:
        home = home_root()
        base_ws = (root if root is not None else workspace_root()).resolve()
        if base_ws.is_dir() and (base_ws == home or home in base_ws.parents):
            cwd = str(base_ws)
        else:
            cwd = str(Path(input_path).parent)
        cwd = str(require_under_home(Path(cwd)))
    sandbox = raw.get("sandbox") or "read-only"
    if sandbox not in SANDBOXES:
        raise ValueError(f"sandbox 只能是 {' 或 '.join(SANDBOXES)}")
    mode = raw.get("mode")
    if mode == "":
        mode = None
    if cli == "cursor-cli":
        # 不写 mode 就是只读 plan。edit 必须同时把 sandbox 设为 workspace-write，记录里才看得出会改文件。
        if mode is None:
            mode = "plan"
        elif mode not in CURSOR_MODES:
            raise ValueError("cursor-cli 的 mode 只能是 plan、ask 或 edit")
        if mode == "edit" and sandbox != "workspace-write":
            raise ValueError("cursor-cli 要改文件时，mode 用 edit，并且 sandbox 用 workspace-write")
        if mode != "edit" and sandbox != "read-only":
            raise ValueError("cursor-cli 的 plan 和 ask 只能使用 read-only")
    elif mode not in (None, ""):
        if cli == "agy" and mode not in AGY_MODES:
            raise ValueError("agy 的 mode 只能省略、plan 或 accept-edits")
        if cli != "agy":
            raise ValueError("只有 agy 和 cursor-cli 可以设置 mode")
    model = raw.get("model")
    if model not in (None, ""):
        if not isinstance(model, str) or not model.strip() or len(model.strip()) > 80:
            raise ValueError("model 必须是不超过 80 字的字符串")
        model = model.strip()
    else:
        model = None
    if cli == "codex" and model:
        raise ValueError("codex 的模型由本机登录决定，call 里不要写 model")
    overwrite = raw.get("overwrite")
    if overwrite not in (None, False, True):
        raise ValueError("overwrite 必须是布尔值")
    return {
        "cli": cli,
        "input_path": input_path,
        "output_path": output_path,
        "cwd": cwd,
        "sandbox": sandbox,
        "timeout_sec": _timeout(raw.get("timeout_sec")),
        "mode": mode or None,
        "model": model,
        "overwrite": bool(overwrite),
    }


def validate_review(raw: Any) -> dict[str, Any]:
    """校验评价块。需求和产出路径可以省略，投递时再从被评价的 call 补上。"""
    if not isinstance(raw, dict):
        raise ValueError("review 必须是对象")
    verdict = raw.get("verdict")
    if verdict not in VERDICTS:
        raise ValueError(f"verdict 只能是 {'、'.join(VERDICTS)}")
    return {
        "target_id": _check_id(raw.get("target_id")),
        "request_path": _optional_path(raw.get("request_path"), "request_path"),
        "output_path": _optional_path(raw.get("output_path"), "output_path"),
        "verdict": verdict,
        "comment": _require_text(raw.get("comment"), "comment", COMMENT_MAX),
    }


def validate_reply(raw: Any) -> dict[str, Any]:
    """校验对评价的回应。"""
    if not isinstance(raw, dict):
        raise ValueError("reply 必须是对象")
    stance = raw.get("stance")
    if stance not in STANCES:
        raise ValueError(f"stance 只能是 {'、'.join(STANCES)}")
    return {
        "target_id": _check_id(raw.get("target_id")),
        "stance": stance,
        "comment": _require_text(raw.get("comment"), "comment", COMMENT_MAX),
    }


def validate_report(raw: Any) -> dict[str, Any]:
    """校验完工回执块。"""
    if not isinstance(raw, dict):
        raise ValueError("report 必须是对象")
    expected_keys = {"target_id", "status", "exit_code", "duration_sec", "output_path", "summary"}
    unknown = set(raw) - expected_keys
    if unknown:
        raise ValueError("report 含有无法识别的字段：" + "、".join(sorted(unknown)))
    status = raw.get("status")
    if status not in REPORT_STATUSES:
        raise ValueError(f"report.status 只能是 {'、'.join(REPORT_STATUSES)}")
    exit_code = raw.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise ValueError("report.exit_code 必须是整数或 null")
    duration_sec = raw.get("duration_sec")
    if duration_sec is not None and (
        isinstance(duration_sec, bool) or not isinstance(duration_sec, int) or duration_sec < 0
    ):
        raise ValueError("report.duration_sec 必须是非负整数或 null")
    raw_output = raw.get("output_path")
    if not isinstance(raw_output, str):
        raise ValueError("report.output_path 必须是字符串")
    output_path = _optional_path(raw_output, "output_path") or ""
    raw_summary = raw.get("summary")
    if raw_summary is None:
        summary = ""
    elif not isinstance(raw_summary, str):
        raise ValueError("report.summary 必须是字符串")
    else:
        summary = raw_summary.strip()
    if len(summary) > REPORT_SUMMARY_MAX:
        raise ValueError(f"report.summary 最长 {REPORT_SUMMARY_MAX} 字")
    return {
        "target_id": _check_id(raw.get("target_id")),
        "status": status,
        "exit_code": exit_code,
        "duration_sec": duration_sec,
        "output_path": output_path,
        "summary": summary,
    }


def validate_envelope(raw: Any, agents=None) -> dict[str, Any]:
    """校验所有留言共有的字段，不检查 kind 对应的块是否互相匹配。"""
    if not isinstance(raw, dict):
        raise ValueError("留言必须是 JSON 对象")
    unknown = set(raw) - RUN_FIELDS - {
        "v",
        "id",
        "kind",
        "from",
        "to",
        "created_at",
        "subject",
        "body",
        "relates_to",
        "tags",
        "project",
        "call",
        "review",
        "reply",
        "report",
        "status",
        "started_at",
        "exit_code",
        "finished_at",
        "stderr_tail",
    }
    if unknown:
        raise ValueError("含有无法识别的字段：" + "、".join(sorted(unknown)))
    if raw.get("v") not in (1, "1"):
        raise ValueError("v 必须是 1")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ValueError(f"kind 只能是 {'、'.join(KINDS)}")
    if agents is None:
        agents = registry.read(workspace_root())
    sender = raw.get("from")
    recipient = raw.get("to")
    if sender not in agents:
        raise ValueError(f"from 只能是 {'、'.join(agents)}")
    if recipient not in agents:
        raise ValueError(f"to 只能是 {'、'.join(agents)}")
    relates = raw.get("relates_to")
    if relates not in (None, ""):
        relates = _check_id(relates)
    else:
        relates = None
    body = raw.get("body") or ""
    if not isinstance(body, str):
        raise ValueError("body 必须是字符串")
    if len(body) > BODY_MAX:
        raise ValueError(f"body 最长 {BODY_MAX} 字")
    message: dict[str, Any] = {
        "v": 1,
        "id": _check_id(raw["id"]) if raw.get("id") else "",
        "kind": kind,
        "from": sender,
        "to": recipient,
        "created_at": raw.get("created_at") or "",
        "subject": _require_text(raw.get("subject"), "subject", SUBJECT_MAX),
        "body": body,
        "relates_to": relates,
        "tags": _tags(raw.get("tags")),
    }
    return message


def _prepare_message(raw: dict[str, Any], root: Path, *, new: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """校验并组装留言（只读，不落盘），必要时返回待生成的项目托管附件描述。"""
    agents = registry.read(root)
    message = validate_envelope(raw, agents)
    if new and any(not agents[message[k]]["enabled"] for k in ("from", "to")):
        raise ValueError("Agent 已停用")
    if new and RUN_FIELDS.intersection(raw):
        raise ValueError("外部投递不能指定运行或中止字段")
    if new:
        message["id"] = message["id"] or new_id(message["from"], message["kind"])
        message["created_at"] = now_iso()
    else:
        if not message["id"]:
            raise ValueError("id 不能为空")
        created = raw.get("created_at")
        if not isinstance(created, str) or not created.strip():
            raise ValueError("created_at 不能为空")
        message["created_at"] = created
    kind = message["kind"]
    target: dict[str, Any] | None = None
    pending_artifact: dict[str, Any] | None = None
    if kind == "call":
        if "review" in raw or "reply" in raw or "report" in raw:
            raise ValueError("call 留言不能同时带 review、reply 或 report")
        project = _resolve_project(message, raw, root, None, new)
        raw_call = raw.get("call")
        if not isinstance(raw_call, dict):
            raise ValueError("call 必须是对象")
        raw_prompt = raw_call.get("prompt")
        if raw_prompt is not None and not isinstance(raw_prompt, str):
            raise ValueError("call.prompt 必须是字符串")
        explicit_in = raw_call.get("input_path")
        explicit_out = raw_call.get("output_path")
        if isinstance(raw_prompt, str) and raw_prompt.strip() and explicit_in not in (None, ""):
            raise ValueError("input_path 和 prompt 不能同时指定")

        call_copy = dict(raw_call)
        call_copy.pop("prompt", None)
        need_managed_in = new and explicit_in in (None, "")
        need_managed_out = new and explicit_out in (None, "")
        if need_managed_in or need_managed_out:
            artifact_dir = registry.safe_path(root, f"projects/{message['project']}/artifacts/{message['id']}")
            pending_artifact = {"dir": artifact_dir, "input_path": None, "input_text": None}
            if need_managed_in:
                inline_text = raw_prompt if (isinstance(raw_prompt, str) and raw_prompt.strip()) else message["body"]
                if not inline_text.strip():
                    raise ValueError("call 必须给出 input_path，或提供内联 prompt / body")
                if len(inline_text) > INLINE_PROMPT_MAX:
                    raise ValueError(f"内联任务正文最长 {INLINE_PROMPT_MAX} 字")
                managed_in = artifact_dir / "input.md"
                call_copy["input_path"] = str(managed_in)
                pending_artifact["input_path"] = managed_in
                pending_artifact["input_text"] = inline_text if inline_text.endswith("\n") else inline_text + "\n"
            if need_managed_out:
                call_copy["output_path"] = str(artifact_dir / "output.txt")

        message["call"] = validate_call(
            call_copy,
            root=root,
            allow_missing_input=(not new) or (pending_artifact is not None and pending_artifact["input_path"] is not None),
            allow_missing_output_parent=need_managed_out,
            default_cwd=project.get("cwd"),
        )
        message["status"] = "open" if new else raw.get("status", "open")
        if not new:
            message.update({k: raw[k] for k in RUN_FIELDS if k in raw})
    elif kind == "review":
        if "call" in raw or "reply" in raw or "report" in raw:
            raise ValueError("review 留言不能同时带 call、reply 或 report")
        review = validate_review(raw.get("review"))
        _path, target = find_message(root, review["target_id"])
        if target.get("kind") != "call":
            raise ValueError("评价只能指向一条 kind=call 的留言")
        call = target.get("call") or {}
        if not review["request_path"]:
            review["request_path"] = call.get("input_path")
        if not review["output_path"]:
            review["output_path"] = call.get("output_path")
        if not review["request_path"] or not review["output_path"]:
            raise ValueError("评价必须能对应到需求路径和产出路径")
        message["review"] = review
        message["relates_to"] = message["relates_to"] or review["target_id"]
        _resolve_project(message, raw, root, target, new)
    elif kind == "reply":
        if "call" in raw or "review" in raw or "report" in raw:
            raise ValueError("reply 留言不能同时带 call、review 或 report")
        reply = validate_reply(raw.get("reply"))
        _target_path, target = find_message(root, reply["target_id"])
        if target.get("kind") != "review":
            raise ValueError("回应只能指向一条 kind=review 的评价")
        if message["from"] != target.get("to") or message["to"] != target.get("from"):
            raise ValueError("回应必须由被评价的代理发回给评价者")
        message["reply"] = reply
        message["relates_to"] = message["relates_to"] or reply["target_id"]
        _resolve_project(message, raw, root, target, new)
    else:
        if "call" in raw or "review" in raw or "reply" in raw:
            raise ValueError("report 留言不能同时带 call、review 或 reply")
        report = validate_report(raw.get("report"))
        _target_path, target = find_message(root, report["target_id"])
        if target.get("kind") != "call":
            raise ValueError("回执只能指向一条 kind=call 的留言")
        if message["from"] != target.get("to") or message["to"] != target.get("from"):
            raise ValueError("回执必须由原 call 的收件人发回给原发件人")
        if not report["output_path"]:
            call = target.get("call") or {}
            report["output_path"] = call.get("output_path") or ""
        message["report"] = report
        message["relates_to"] = message["relates_to"] or report["target_id"]
        _resolve_project(message, raw, root, target, new)
    return message, pending_artifact


def assemble_message(raw: dict[str, Any], root: Path, *, new: bool) -> dict[str, Any]:
    """把外部 JSON 收成可落盘的留言，并核对评价对象确实存在。"""
    message, _ = _prepare_message(raw, root, new=new)
    return message


def _resolve_project(
    message: dict[str, Any],
    raw: dict[str, Any],
    root: Path,
    target: dict[str, Any] | None,
    new: bool,
) -> dict[str, Any]:
    """把留言放进项目。省略时从 target_id 或 relates_to 继承；显式冲突拒绝。"""
    related: dict[str, Any] | None = None
    relates = message.get("relates_to")
    if isinstance(relates, str) and relates:
        try:
            _rel_path, related = find_message(root, relates)
        except ValueError:
            related = None

    raw_project = raw.get("project", None)
    if raw_project in (None, ""):
        if target is not None:
            project_id = projects.project_of(target)
        elif related is not None:
            project_id = projects.project_of(related)
        else:
            project_id = projects.DEFAULT_ID
    elif isinstance(raw_project, str):
        project_id = raw_project
    else:
        raise ValueError("project 必须是字符串")

    if new:
        projects.ensure_default(root)
        project = projects.require_collaborators(root, project_id, message["from"], message["to"])
    else:
        project = projects.get_project(root, project_id)
    if target is not None and projects.project_of(target) != project_id:
        raise ValueError("必须和被指向的留言在同一个项目")
    if related is not None and projects.project_of(related) != project_id:
        raise ValueError("relates_to 必须指向同一个项目里的留言")
    message["project"] = project_id
    return project


def message_path(root: Path, message: dict[str, Any]) -> Path:
    """收件人 inbox 里的留言文件。"""
    return inbox_dir(root, message["to"]) / f"{message['id']}.json"


def write_message(path: Path, message: dict[str, Any]) -> None:
    """原子写入一条留言。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    registry.write_json(path, message)


def load_message(path: Path) -> dict[str, Any]:
    """读取一条已落盘的留言。"""
    with registry.public_file(path) as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"留言不是对象：{path}")
    return data


def iter_message_files(root: Path) -> list[Path]:
    """三个收件箱里的 json，不含临时文件。"""
    found: list[Path] = []
    inbox = root / "inbox"
    if not inbox.is_dir():
        return found
    for agent in registry.read(root):
        folder = inbox / agent
        if not folder.is_dir():
            continue
        for path in folder.glob("*.json"):
            if path.name.endswith(".tmp.json"):
                continue
            found.append(path)
    return found


def find_message(root: Path, message_id: str) -> tuple[Path, dict[str, Any]]:
    """按 id 查找留言。id 在整个协作目录里必须唯一。"""
    message_id = _check_id(message_id)
    matches = [path for path in iter_message_files(root) if path.stem == message_id]
    if not matches:
        raise ValueError(f"找不到留言 {message_id}")
    if len(matches) > 1:
        raise ValueError(f"留言 id 重复：{message_id}")
    return matches[0], load_message(matches[0])


def _matches_status(item: dict[str, Any], status: str) -> bool:
    """--status 仅匹配 call；pending 覆盖缺字段、open 与显式 pending。"""
    if item.get("kind") != "call":
        return False
    raw_status = item.get("status")
    if status == "pending":
        return raw_status in (None, "", "open", "pending")
    return raw_status == status


def list_messages(
    root: Path,
    *,
    to: str | None = None,
    sender: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    project: str | None = None,
) -> list[dict[str, Any]]:
    """按时间列出留言。给出 project 时只看那个项目，旧留言算默认项目。"""
    agents = registry.read(root)
    if project is not None:
        projects.get_project(root, project)
    if to is not None and to not in agents:
        raise ValueError(f"to 只能是 {'、'.join(agents)}")
    if sender is not None and sender not in agents:
        raise ValueError(f"from 只能是 {'、'.join(agents)}")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind 只能是 {'、'.join(KINDS)}")
    if status is not None and status not in STATUS_FILTERS:
        raise ValueError(f"status 只能是 {'、'.join(STATUS_FILTERS)}")
    rows = []
    for path in iter_message_files(root):
        try:
            item = load_message(path)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if to and item.get("to") != to:
            continue
        if sender and item.get("from") != sender:
            continue
        if kind and item.get("kind") != kind:
            continue
        if status and not _matches_status(item, status):
            continue
        if project is not None and projects.project_of(item) != project:
            continue
        rows.append(item)
    rows.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return rows


def _write_managed_text(target: Path, text: str) -> None:
    """在项目托管附件目录下原子写入文本文件。"""
    tmp = f".collab-artifact-{uuid.uuid4().hex}.tmp"
    with registry.directory_fd(target.parent, create=True) as parent_fd:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent_fd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, target.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=parent_fd)
            except OSError:
                pass
            raise


def post_message(root: Path, raw: dict[str, Any]) -> dict[str, Any]:
    """校验并写入收件人的 inbox；若省略了任务/产出路径则原子落盘到项目托管附件目录。"""
    with registry.transaction(root):
        ensure_inboxes(root)
        message, pending = _prepare_message(raw, root, new=True)
        path = message_path(root, message)
        if path.exists() or any(item.stem == message["id"] for item in iter_message_files(root)):
            raise ValueError(f"留言 id 已存在：{message['id']}")
        created_input: Path | None = None
        created_dir: Path | None = None
        if pending is not None:
            artifact_dir: Path = pending["dir"]
            existed_dir = artifact_dir.exists()
            with registry.directory_fd(artifact_dir, create=True):
                pass
            if not existed_dir:
                created_dir = artifact_dir
            if pending["input_path"] is not None and pending["input_text"] is not None:
                _write_managed_text(pending["input_path"], pending["input_text"])
                created_input = pending["input_path"]
        try:
            write_message(path, message)
        except BaseException:
            if created_input is not None:
                try:
                    created_input.unlink(missing_ok=True)
                except OSError:
                    pass
            if created_dir is not None:
                try:
                    created_dir.rmdir()
                except OSError:
                    pass
            raise
        return message
