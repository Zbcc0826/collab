"""收件箱留言的固定格式。

每条留言都有同一组必填字段。调用 CLI、评价、回应评价分别放在
call / review / reply 里，只有与 kind 对应的那一块可以出现。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from collab import adapters, decisions, projects, registry, scenes

# run 可以实际拉起的 CLI。gemini 只收留言，不在这里执行。
RUNNABLE_CLIS = adapters.BUILTIN_CLIS
KINDS = ("call", "review", "reply", "report")
REPORT_STATUSES = ("done", "error", "cancelled")
TERMINAL_STATUSES = REPORT_STATUSES
REPORT_SUMMARY_MAX = 400
STATUS_FILTERS = ("pending", "starting", "running", "done", "error", "cancelling", "cancelled")
DISPATCH_MODES = ("auto", "manual")
VISIBILITIES = ("project", "participants")
DEFAULT_NEW_VISIBILITY = "project"
LEGACY_DEFAULT_VISIBILITY = "participants"
CALL_PROJECT_REQUIRED = (
    "请用 --project <项目 ID>（MCP/JSON: project）指定项目，"
    "或用 --relates-to <工单 ID>（MCP/JSON: relates_to）继承关联项目。"
    "如需默认项目，请显式指定 default。"
)
CALL_PROJECT_WARNING = f"本次派单回退到 default。{CALL_PROJECT_REQUIRED}"
_LEGACY_DISPATCH_MODE = {"sync": "auto", "async": "manual"}
DELIVERY_STATES = ("none", "running_async", "awaiting_pickup", "picked_up")
DELIVERY_STATE_LABELS = {
    "none": "",
    "running_async": "后台运行",
    "awaiting_pickup": "待查收",
    "picked_up": "已查收",
}
RUN_ID_RE = re.compile(r"^run_[A-Za-z0-9_-]{8,64}$")
SNAPSHOT_ID_RE = re.compile(r"^snap_[0-9a-f]{8,64}$")
CANCEL_REASON_MAX = 500
TRANSIENT_RUN_FIELDS = {
    "runner_stage", "runner_pid", "run_token", "relay_job_id", "relay_dir",
    "cancel_reason", "cancel_requested_at",
    "starting_expires_at", "canceled_run_id",
}
RUN_FIELDS = TRANSIENT_RUN_FIELDS | {"active_run_id", "runs", "idempotency_keys", "worktree"}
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
TIMEOUT_MAX = 14400
DEFAULT_TIMEOUT = 600
CODEX_DEFAULT_TIMEOUT = 900
CLI_DEFAULT_TIMEOUTS: dict[str, int] = {"codex": CODEX_DEFAULT_TIMEOUT}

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


def default_timeout_for_cli(cli: Any) -> int:
    return CLI_DEFAULT_TIMEOUTS.get(str(cli or "").strip(), DEFAULT_TIMEOUT)


def _timeout(value: Any, *, default: int = DEFAULT_TIMEOUT) -> int:
    if value in (None, ""):
        return default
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
    validate_git_repo: bool = False,
) -> dict[str, Any]:
    """校验 call 块。post 时输入文件必须已经存在（或由托管附件生成）。"""
    if not isinstance(raw, dict):
        raise ValueError("call 必须是对象")
    from collab import worktrees

    worktree = raw.get("worktree")
    if worktree is not None and not isinstance(worktree, bool):
        raise ValueError("worktree 必须是布尔值")
    worktree_base = worktrees.validate_base_ref(raw.get("worktree_base"))
    if worktree_base is not None and not worktree:
        raise ValueError("指定 worktree_base 时必须同时启用 worktree")
    cli = raw.get("cli")
    if worktree and cli in (None, "", "none", "api"):
        raise ValueError("未绑定本地可执行 CLI（或 api 通道）的 call 不能使用 --worktree")
    dispatch = raw.get("dispatch_mode")
    if cli in (None, "", "none"):
        cli = None
        if dispatch is None or (isinstance(dispatch, str) and not dispatch.strip()):
            dispatch = "manual"
        dispatch_mode = normalize_dispatch_mode(dispatch, strict=True)
        if dispatch_mode != "manual":
            raise ValueError("未绑定 runner 的 call 仅支持 manual 派发模式")
        if any(raw.get(key) is not None for key in ("sandbox", "mode", "model")):
            raise ValueError("未绑定 runner 的 call 不能指定执行器参数 sandbox、mode 或 model")
    else:
        if cli not in RUNNABLE_CLIS:
            allowed_clis = adapters.all_runnable_clis(root) if root is not None else RUNNABLE_CLIS
            if cli not in allowed_clis:
                raise ValueError(
                    f"未知 CLI 通道 {cli!r}。可用通道：{'、'.join(allowed_clis)}。"
                    "若需自定义 CLI，请先执行 collab runner register <cli_id> ...。"
                    "省略 --cli 或传 --cli none 可仅投递收件箱。"
                )
        dispatch_mode = normalize_dispatch_mode(dispatch, strict=True)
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
    sandbox = (raw.get("sandbox") or "read-only") if cli is not None else None
    if cli is not None and sandbox not in SANDBOXES:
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
    call = {
        "cli": cli,
        "input_path": input_path,
        "output_path": output_path,
        "cwd": cwd,
        "sandbox": sandbox,
        "timeout_sec": _timeout(raw.get("timeout_sec"), default=default_timeout_for_cli(cli)),
        "mode": mode or None,
        "model": model,
        "overwrite": bool(overwrite),
        "dispatch_mode": dispatch_mode,
    }
    if raw.get("max_tokens") is not None:
        limit = raw["max_tokens"]
        if cli != "api" or type(limit) is not int or limit < 1:
            raise ValueError("max_tokens 仅适用于 api 且必须为正整数")
        call["max_tokens"] = limit
    if worktree:
        if validate_git_repo:
            worktrees.resolve_git_context(Path(cwd), base_ref=worktree_base)
        call["worktree"] = True
        if worktree_base is not None:
            call["worktree_base"] = worktree_base
    return call


def validate_run_id(value: Any) -> str:
    """校验运行轮次 run_id 格式。"""
    if not isinstance(value, str) or not RUN_ID_RE.fullmatch(value):
        raise ValueError("无效的 run_id")
    return value


def validate_snapshot_id(value: Any) -> str:
    """校验交付快照 snapshot_id 格式。"""
    if not isinstance(value, str) or not SNAPSHOT_ID_RE.fullmatch(value):
        raise ValueError("无效的 snapshot_id")
    return value


def normalize_dispatch_mode(raw: Any, *, strict: bool = False) -> str:
    """规范化 dispatch_mode，读取时兼容旧值 sync->auto、async->manual。"""
    if raw is None or raw == "":
        return "auto"
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if not cleaned:
            return "auto"
        if cleaned in DISPATCH_MODES:
            return cleaned
        if cleaned in _LEGACY_DISPATCH_MODE:
            return _LEGACY_DISPATCH_MODE[cleaned]
    if strict:
        raise ValueError("dispatch_mode 只能是 auto 或 manual（兼容旧值 sync / async）")
    return "auto"


def normalize_visibility(raw: Any, *, strict: bool = False) -> str | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        value = raw.strip()
        if value in VISIBILITIES:
            return value
    if strict:
        raise ValueError("visibility 只能是 project 或 participants")
    return None


def effective_visibility(message: dict[str, Any]) -> str:
    if normalize_visibility(message.get("visibility")) == "project":
        return "project"
    return LEGACY_DEFAULT_VISIBILITY


def can_read_message(message: dict[str, Any], viewer: str) -> bool:
    return viewer in (message.get("from"), message.get("to")) or effective_visibility(message) == "project"


def get_call_runs(message: dict[str, Any]) -> list[dict[str, Any]]:
    """安全提取 kind=call 消息上的运行清单列表。"""
    raw = message.get("runs")
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict) and isinstance(row.get("run_id"), str)]


def get_run_record(message: dict[str, Any], run_id: str | None = None) -> dict[str, Any] | None:
    """查找指定 run_id 或当前活动/最近一轮交付记录。"""
    runs = get_call_runs(message)
    if not runs:
        return None
    if run_id is not None:
        for row in runs:
            if row.get("run_id") == run_id:
                return row
        return None
    active_id = message.get("active_run_id")
    if isinstance(active_id, str):
        for row in runs:
            if row.get("run_id") == active_id:
                return row
    return runs[-1]


def output_for_run(root: Path, message: dict[str, Any], run_id: str | None = None) -> str | None:
    """受限工单只读取所选轮的文本，尚未产出或失败时不能借用前一轮结果。"""
    call = message.get("call") or {}
    if "plan" not in call:
        return call.get("output_path")
    run = get_run_record(message, run_id)
    if not run or not run.get("artifact_available") or not run.get("artifact_path"):
        return None
    expected = Path("projects", projects._validate_project_id(projects.project_of(message)), "artifacts",
                    _check_id(message["id"]), "runs", validate_run_id(run["run_id"]), "output.txt")
    if run["artifact_path"] != str(expected):
        raise ValueError("本轮文本路径无效")
    return str(root / expected)


def get_latest_managed_run(message: dict[str, Any]) -> dict[str, Any] | None:
    return next((run for run in reversed(get_call_runs(message)) if run.get("managed")), None)


def is_timeout_error(status: Any, exit_code: Any) -> bool:
    return str(status or "") == "error" and type(exit_code) is int and exit_code == 124


def project_completion_state(status: Any, latest_verdict: Any) -> str | None:
    normalized = str(status or "")
    if normalized == "done":
        return "done"
    if normalized in ("error", "cancelled", "unknown") and str(latest_verdict or "") == "accept":
        return "partial"
    return None


def initiator_accepts_by_call(messages: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    calls = {m["id"]: m for m in messages if m.get("kind") == "call" and isinstance(m.get("id"), str)}
    accepts: dict[str, list[dict[str, Any]]] = {}
    for message in messages:
        review = message.get("review")
        if message.get("kind") != "review" or not isinstance(review, dict) or review.get("verdict") != "accept":
            continue
        target_id = review.get("target_id")
        call = calls.get(target_id) if isinstance(target_id, str) else None
        if call and "plan" in (call.get("call") or {}):
            # 新单查收与正式裁决完全独立，不让旧的按单验收投影到新一轮。
            continue
        if call and call.get("from") and message.get("from") == call["from"] and (
            projects.project_of(message) == projects.project_of(call)
        ):
            accepts.setdefault(call["id"], []).append(message)
    return accepts


def _accept_covers_run(message: dict[str, Any], run: dict[str, Any], review: dict[str, Any]) -> bool:
    run_ids = review.get("accepted_run_ids")
    if isinstance(run_ids, list):
        return run.get("run_id") in run_ids

    from collab.availability import _parse_iso_dt

    accepted_at = _parse_iso_dt(review.get("created_at"))
    if accepted_at is None:
        return False
    finished_at = _parse_iso_dt(run.get("finished_at"))
    if (finished_at is None and message.get("status") in TERMINAL_STATUSES
            and run.get("run_id") == (get_run_record(message) or {}).get("run_id")):
        finished_at = _parse_iso_dt(message.get("finished_at"))
    # 旧轮次没有结束时间时，至少排除验收之后启动的重跑。
    run_at = (finished_at or _parse_iso_dt(run.get("started_at"))
              or _parse_iso_dt(run.get("created_at")) or _parse_iso_dt(message.get("created_at")))
    return run_at is None or accepted_at >= run_at


def project_delivery_state(
    message: dict[str, Any],
    run: dict[str, Any] | None = None,
    *,
    accept_reviews: Sequence[dict[str, Any]] = (),
) -> str:
    """由受管轮次状态、确认记录与原发起方验收投影交付态。"""
    if message.get("kind") != "call":
        return "none"
    runs = get_call_runs(message)
    target = run if run is not None else get_latest_managed_run(message)
    if target is None or not target.get("managed"):
        return "none"
    run_status = target.get("status")
    if run_status in ("starting", "running", "cancelling"):
        return "running_async"
    if run_status == "cancelled":
        return "none"
    if run_status in TERMINAL_STATUSES:
        acked = target.get("acked_at")
        if "plan" in (message.get("call") or {}):
            return "picked_up" if acked else "awaiting_pickup"
        if not acked and runs and target.get("run_id") == runs[-1].get("run_id"):
            acked = message.get("followup_acked_at")
        if acked or any(_accept_covers_run(message, target, review) for review in accept_reviews):
            return "picked_up"
        return "awaiting_pickup"
    return "none"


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
        **decisions.reference(raw),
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
    expected_keys = {"target_id", "run_id", "status", "exit_code", "duration_sec", "output_path", "summary"}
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
    result: dict[str, Any] = {
        "target_id": _check_id(raw.get("target_id")),
        "status": status,
        "exit_code": exit_code,
        "duration_sec": duration_sec,
        "output_path": output_path,
        "summary": summary,
    }
    raw_run_id = raw.get("run_id")
    if raw_run_id not in (None, ""):
        result["run_id"] = validate_run_id(raw_run_id)
    return result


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
        "visibility",
        "call",
        "review",
        "accepted_run_ids",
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


def _prepare_message(
    raw: dict[str, Any], root: Path, *, new: bool,
    imported: dict[str, bytes] | None = None, owner_decision: bool = False, played: bool = False,
    runner_report: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, Path | None, Path | None]:
    """组装留言，并返回待生成的附件及待查收或结单的工单路径。"""
    agents = registry.read(root)
    stored_v2 = not new and isinstance(raw, dict) and raw.get("v") == 2
    message = validate_envelope(dict(raw, v=1) if stored_v2 else raw, agents)
    if new and any(not agents[message[k]]["enabled"] for k in ("from", "to")):
        raise ValueError("Agent 已停用")
    if new and RUN_FIELDS.intersection(raw):
        raise ValueError("外部投递不能指定运行或中止字段")
    if new and "accepted_run_ids" in raw:
        raise ValueError("外部投递不能指定已验收轮次")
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
    accept_target: Path | None = None
    manual_report_target: Path | None = None
    if kind == "call":
        if "review" in raw or "reply" in raw or "report" in raw:
            raise ValueError("call 留言不能同时带 review、reply 或 report")
        if new:
            project = resolve_call_project(
                root, raw.get("project"), raw.get("relates_to"),
                sender=message["from"], recipient=message["to"],
            )
            message["project"] = project["id"]
        else:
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
        if new:
            if message["id"] in (".", ".."):
                raise ValueError("无效的工单 id")
            if "plan" in raw_call or raw_call.get("cli") == scenes.SCENE_CLI:
                raise ValueError("不能提交已有计划，请用 intent 申请单一动作")
            if "scene" in project and raw_call.get("cli") not in (None, "", "none"):
                raise ValueError("场景项目只接受人工收件箱或受限动作，不派发通用 CLI")
            if "intent" in raw_call:
                if "scene" not in project:
                    raise ValueError("请先为项目配置场景")
                if (set(raw_call) - {"intent", "prompt", "cli", "overwrite", "dispatch_mode"}
                        or raw_call.get("overwrite") not in (False, None)
                        or raw_call.get("dispatch_mode") not in (None, "manual")):
                    raise ValueError("受限动作禁止指定执行参数、路径或自动派发")
                call_copy.pop("intent")
        elif raw_call.get("cli") == scenes.SCENE_CLI:
            call_copy.update(cli=None, sandbox=None)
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
            default_cwd=None if "intent" in raw_call else project.get("cwd"),
            validate_git_repo=new,
        )
        if new and "intent" in raw_call:
            from collab import plans
            if raw.get("visibility") is None:
                raw = dict(raw, visibility="participants")
            _resolve_visibility(message, raw, root, None, new)
            plan, inputs = plans.freeze(root, message, project, raw_call["intent"], imported,
                                        request_digest=hashlib.sha256(pending_artifact["input_text"].encode()).hexdigest())
            message["call"].update(cli=scenes.SCENE_CLI, plan=plan)
            pending_artifact["inputs"] = inputs
        elif not new and "plan" in raw_call:
            message["call"].update(cli=scenes.SCENE_CLI, plan=raw_call["plan"])
        message["status"] = "open" if new else raw.get("status", "open")
        if not new:
            message.update({k: raw[k] for k in RUN_FIELDS if k in raw})
    elif kind == "review":
        if "call" in raw or "reply" in raw or "report" in raw:
            raise ValueError("review 留言不能同时带 call、reply 或 report")
        review = validate_review(raw.get("review"))
        target_path, target = find_message(root, review["target_id"])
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
        if "plan" in call:
            run = decisions.resolve(target, message)
            if new:
                if not owner_decision:
                    raise ValueError("此轮需要发起方在本机明确确认裁决，不能通过普通留言或 MCP 代批")
                if message["relates_to"] != target["id"] or any(
                    raw["review"].get(k) for k in ("request_path", "output_path")
                ):
                    raise ValueError("逐轮评价必须引用原工单与本轮文件")
                related = list_messages(root, kind="review", project=message["project"])
                if (target["id"], run["run_id"]) in decisions.by_run([target, *related]):
                    raise ValueError("此轮已有裁决，修改后请显式启动新一轮")
                from collab import plans
                review["output_path"] = str(root / "projects" / message["project"] / "artifacts"
                                            / target["id"] / "runs" / run["run_id"] / "delivery" / "manifest.json")
                if review["verdict"] == "accept":
                    if not run.get("acked_at"):
                        raise ValueError("请先查收该轮交付，再执行正式验收")
                    proof = plans.check_acceptance(root, target, run, played=played)
                    review["evidence"] = proof
                    message["accepted_run_ids"] = [run["run_id"]]
                review["confirmed_at"] = now_iso()
            else:
                for key in ("confirmed_at", "evidence"):
                    if key in raw["review"]:
                        review[key] = raw["review"][key]
                if "accepted_run_ids" in raw:
                    message["accepted_run_ids"] = raw["accepted_run_ids"]
        elif "run_id" in review:
            raise ValueError("旧式工单没有可定位的文件交付")
        elif new and review["verdict"] == "accept" and message["from"] == target.get("from"):
            # 同一秒内完成的后续重跑也不能继承本次验收。
            message["accepted_run_ids"] = [
                run["run_id"] for run in get_call_runs(target)
                if run.get("managed") and run.get("status") in TERMINAL_STATUSES
            ]
            if message["accepted_run_ids"]:
                accept_target = target_path
        elif not new and "accepted_run_ids" in raw:
            message["accepted_run_ids"] = raw["accepted_run_ids"]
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
        target_path, target = find_message(root, report["target_id"])
        if target.get("kind") != "call":
            raise ValueError("回执只能指向一条 kind=call 的留言")
        if message["from"] != target.get("to") or message["to"] != target.get("from"):
            raise ValueError("回执必须由原 call 的收件人发回给原发件人")
        call = target.get("call") or {}
        is_manual_inbox_report = new and call.get("cli") is None and not report.get("run_id")
        if is_manual_inbox_report:
            if target.get("status") in TERMINAL_STATUSES:
                raise ValueError(f"目标纯收件箱工单已处于终态（{target.get('status')}），不能重复手动回执")
            manual_report_target = target_path
        if "plan" in call and new:
            if not runner_report or not report.get("run_id"):
                raise ValueError("受限任务的回执由执行器按轮次生成，请在验收意见里补充说明")
            run = get_run_record(target, report["run_id"])
            if not run or run.get("status") != report["status"] or not run.get("managed"):
                raise ValueError("回执与目标轮次不匹配")
            report["output_path"] = output_for_run(root, target, report["run_id"]) or ""
        elif "plan" not in call and not report["output_path"]:
            report["output_path"] = call.get("output_path") or ""
        message["report"] = report
        message["relates_to"] = message["relates_to"] or report["target_id"]
        _resolve_project(message, raw, root, target, new)
    _resolve_visibility(message, raw, root, target, new)
    # 只有服务端能升级信封。旧客户端按 *.json 扫描并在通过时改写所有轮次的查收。
    if stored_v2 or "plan" in message.get("call", {}) or (target and target.get("v") == 2):
        message["v"] = 2
    return message, pending_artifact, accept_target, manual_report_target


def assemble_message(raw: dict[str, Any], root: Path, *, new: bool) -> dict[str, Any]:
    """把外部 JSON 收成可落盘的留言，并核对评价对象确实存在。"""
    message, _, _, _ = _prepare_message(raw, root, new=new)
    return message


def _find_related_message(root: Path, relates: str | None) -> dict[str, Any] | None:
    if isinstance(relates, str) and relates:
        try:
            return find_message(root, relates)[1]
        except (ValueError, FileNotFoundError):
            pass
    return None


def resolve_call_project(
    root: Path,
    project: Any,
    relates_to: str | None,
    *,
    sender: str,
    recipient: str,
    default_only: bool = False,
) -> dict[str, Any]:
    """解析新工单项目，供记忆快照预检和落盘校验共用。"""
    if project is not None and (not isinstance(project, str) or not project.strip()):
        raise ValueError("project 必须是非空的项目 ID")
    if default_only and project not in (None, projects.DEFAULT_ID):
        raise PermissionError("共享 MCP 会话仅允许投递到 default；请使用绑定 --agent 的独占会话投递其他项目")
    if relates_to is not None:
        _, related = find_message(root, relates_to)
        related_project = projects.project_of(related)
        if (default_only and related_project != projects.DEFAULT_ID) or not can_read_message(related, sender):
            raise PermissionError("无权关联该留言")
        try:
            projects.require_collaborators(root, related_project, sender, allow_archived=True)
        except ValueError as exc:
            raise PermissionError("无权关联该留言") from exc
        if project not in (None, related_project):
            raise ValueError("relates_to 必须指向同一个项目里的留言")
        project = related_project
    if project is None:
        if projects.call_routing_mode(root) == "strict":
            raise ValueError(CALL_PROJECT_REQUIRED)
        project = projects.DEFAULT_ID
    return projects.require_collaborators(root, project, sender, recipient)


def _resolve_visibility(
    message: dict[str, Any],
    raw: dict[str, Any],
    root: Path,
    target: dict[str, Any] | None,
    new: bool,
) -> None:
    explicit = normalize_visibility(raw.get("visibility"), strict=True)
    if not new:
        if explicit is not None:
            message["visibility"] = explicit
        return

    related = _find_related_message(root, message.get("relates_to"))
    parents = [p for p in (target, related) if p is not None]
    if any(effective_visibility(parent) == "participants" for parent in parents):
        if explicit == "project":
            raise ValueError("私密留言的子留言或关联留言不能放宽为 project 可见")
        resolved = "participants"
    else:
        resolved = explicit or DEFAULT_NEW_VISIBILITY
    message["visibility"] = resolved

    if message["kind"] == "review" and target is not None and effective_visibility(target) == "participants":
        if not {message["from"], message["to"]}.issubset({target.get("from"), target.get("to")}):
            raise ValueError("仅双方可见的 call 只能由原参与双方互相评价")


def _resolve_project(
    message: dict[str, Any],
    raw: dict[str, Any],
    root: Path,
    target: dict[str, Any] | None,
    new: bool,
) -> dict[str, Any]:
    """把留言放进项目。省略时从 target_id 或 relates_to 继承；显式冲突拒绝。"""
    related = _find_related_message(root, message.get("relates_to"))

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
    extension = ".collab2" if message.get("v") == 2 else ".json"
    return inbox_dir(root, message["to"]) / (message["id"] + extension)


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
    """扫描所有注册收件人的两代留言，不含临时文件。"""
    found: list[Path] = []
    inbox = root / "inbox"
    if not inbox.is_dir():
        return found
    for agent in registry.read(root):
        folder = inbox / agent
        if not folder.is_dir():
            continue
        found.extend(registry.inbox_entries(folder))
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


def mark_summary_dirty(root: Path, project_id: str) -> None:
    """在业务锁释放后写入可持久重试的摘要脏标记；绝不持有或反向申请业务锁。"""
    if not isinstance(project_id, str) or not projects._ID_RE.fullmatch(project_id):
        return
    try:
        target = root.resolve() / "projects" / project_id / ".summary.dirty"
        payload = json.dumps({"dirty_at": now_iso(), "nonce": uuid.uuid4().hex[:12]}, ensure_ascii=False)
        _write_managed_text(target, payload)
    except OSError:
        return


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


def post_message(root: Path, raw: dict[str, Any], *, imported: dict[str, bytes] | None = None,
                 owner_decision: bool = False, played: bool = False, runner_report: bool = False) -> dict[str, Any]:
    """校验并写入收件人的 inbox；若省略了任务/产出路径则原子落盘到项目托管附件目录。"""
    with registry.transaction(root):
        ensure_inboxes(root)
        message, pending, accept_target, manual_report_target = _prepare_message(
            raw, root, new=True, imported=imported, owner_decision=owner_decision, played=played,
            runner_report=runner_report,
        )
        path = message_path(root, message)
        if path.exists() or any(item.stem == message["id"] for item in iter_message_files(root)):
            raise ValueError(f"留言 id 已存在：{message['id']}")
        created_input: Path | None = None
        created_dir: Path | None = None
        if pending is not None:
            artifact_dir: Path = pending["dir"]
            existed_dir = artifact_dir.exists()
            if "inputs" in pending and existed_dir:
                raise ValueError("已有同名输入目录，禁止复用")
            with registry.directory_fd(artifact_dir, create=True):
                pass
            if not existed_dir:
                created_dir = artifact_dir
        try:
            if pending is not None and pending["input_path"] is not None and pending["input_text"] is not None:
                _write_managed_text(pending["input_path"], pending["input_text"])
                created_input = pending["input_path"]
            if pending is not None and "inputs" in pending:
                from collab import plans
                with plans.staged_inputs(root, message, pending["inputs"]):
                    write_message(path, message)
            else:
                write_message(path, message)
        except BaseException:
            if created_input is not None:
                try:
                    created_input.unlink(missing_ok=True)
                except OSError:
                    pass
            if created_dir is not None:
                if pending is not None and "inputs" in pending:
                    try:
                        (created_dir / "inputs").rmdir()
                    except OSError:
                        pass
                try:
                    created_dir.rmdir()
                except OSError:
                    pass
            raise
    if accept_target is not None:
        _ack_accepted_runs(root, accept_target, message)
    if manual_report_target is not None:
        _finalize_inbox_only_call(root, manual_report_target, message)
    mark_summary_dirty(root, message["project"])
    return message


def _finalize_inbox_only_call(root: Path, path: Path, report_msg: dict[str, Any]) -> None:
    """在注册表事务释放后，用工单状态锁推进纯收件箱工单。"""
    from collab import runners

    rep = report_msg["report"]
    with runners._locked_message(path, root=root) as call:
        if (call.get("kind") != "call" or call.get("id") != rep["target_id"]
                or (call.get("call") or {}).get("cli") is not None
                or call.get("status") in TERMINAL_STATUSES):
            return
        exit_code = rep["exit_code"]
        if exit_code is None:
            exit_code = {"done": 0, "error": 1}.get(rep["status"])
        call.update(status=rep["status"], finished_at=report_msg["created_at"], exit_code=exit_code)
        write_message(path, call)


def _ack_accepted_runs(root: Path, path: Path, review: dict[str, Any]) -> None:
    from collab import runners

    try:
        with runners._locked_message(path, root=root) as call:
            if (call.get("kind") != "call" or call.get("id") != review["review"]["target_id"]
                    or call.get("from") != review["from"]):
                return
            changed = False
            for run in get_call_runs(call):
                if (run["run_id"] in review["accepted_run_ids"] and run.get("managed")
                        and run.get("status") in TERMINAL_STATUSES and not run.get("acked_at")):
                    run.update(acked_at=review["created_at"], acked_by=review["from"])
                    changed = True
            if changed:
                write_message(path, call)
    except (OSError, ValueError, runners.RunConflict):
        # 评价已原子落盘。确认写入失败时，读路径仍可从这条评价恢复交付态。
        pass
