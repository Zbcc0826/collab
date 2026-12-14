"""集中式 CLI 执行器注册表、安全参数渲染与新 Agent 自助接入指引。

把内置 CLI（codex / agy / cursor-cli / api）与自定义注册的 CLI（runners.json）
收拢到同一处管理：
- 自定义 CLI 严格通过 argv 模板与占位符白名单执行，绝不走 shell=True；
- 禁止 shell/包装器二进制与危险权限跳过参数（如 --force / --yolo / --dangerously-skip-permissions）；
- 提供 `build_guide()`，让拿到 collab 路径的新 Agent 能自助查看当前成员/项目/CLI 并注册自身。
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from collab import projects, registry

FILENAME = "runners.json"
BUILTIN_CLIS = ("codex", "agy", "cursor-cli", "api")
_RESERVED_IDS = set(BUILTIN_CLIS) | {"cursor", "plan"}
CLI_PICKUP_NOTE = (
    "先用 collab pickup <id> 读完并核对交付成果（有多轮时指定 --run-id）。读取后状态仍为「待查收」。"
    "核对无误后，发起方需再用 collab pickup <id> --run-id <run_id> --snapshot-id <snapshot_id> --ack "
    "标记该轮「已查收」。"
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

ALLOWED_PLACEHOLDERS = frozenset(
    {"prompt", "input_path", "output_path", "cwd", "model", "sandbox", "timeout_sec"}
)
FORBIDDEN_BINARIES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "fish",
        "csh",
        "tcsh",
        "ksh",
        "cmd",
        "cmd.exe",
        "powershell",
        "pwsh",
        "osascript",
        "env",
        "sudo",
        "eval",
        "exec",
        "xargs",
        "nohup",
        "nice",
        "timeout",
        "gtimeout",
        "stdbuf",
        "script",
        "busybox",
        "toybox",
        "time",
        "watch",
        "setsid",
        "chroot",
        "su",
        "doas",
        "arch",
        "caffeinate",
        "open",
        "launchctl",
    }
)
_INTERPRETER_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)?)?|pypy\d*|node|nodejs|deno|bun|ruby|perl|php|lua|awk|gawk|mawk|sed)$"
)
_INLINE_EVAL_FLAGS = frozenset({"-c", "-e", "--eval", "--exec", "-r", "eval", "exec"})
FORBIDDEN_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--yolo",
        "--force",
        "--allow-all",
        "--no-confirm",
        "--skip-permissions",
    }
)

BUILTIN_DESCRIPTIONS: dict[str, dict[str, Any]] = {
    "codex": {
        "readonly_by_default": True,
        "description": "OpenAI Codex CLI（默认 --sandbox read-only）",
    },
    "agy": {
        "readonly_by_default": False,
        "description": "Antigravity CLI（agy-print.sh 或 relay；设 mode=plan 时为只读）",
    },
    "cursor-cli": {
        "readonly_by_default": True,
        "description": "Cursor CLI agent（默认 mode=plan + read-only）",
    },
    "api": {
        "readonly_by_default": True,
        "description": "通用 OpenAI 兼容 HTTP API 通道（供无本地 CLI harness 的模型按 alias 独立绑定 key / base_url / model；无文件写入权限）",
    },
}


def _validate_cli_id(cli_id: Any, *, allow_builtin: bool = False) -> str:
    if not isinstance(cli_id, str) or not _ID_RE.fullmatch(cli_id.strip()):
        raise ValueError("runner id 只能包含小写字母、数字、下划线和短横线，且长度 1 到 32")
    cleaned = cli_id.strip()
    if not allow_builtin and cleaned in _RESERVED_IDS:
        raise ValueError(f"{cleaned} 为内置或保留 runner id，不能覆盖或移除")
    return cleaned


def _is_forbidden_flag(token: str) -> bool:
    low = token.strip().lower()
    if low in FORBIDDEN_FLAGS:
        return True
    return any(low.startswith(f"{flag}=") for flag in FORBIDDEN_FLAGS)


def validate_argv(argv: Any) -> list[str]:
    """校验自定义 CLI argv 模板。绝不允许 shell、包装器或越权跳过标志。"""
    if not isinstance(argv, list) or not (1 <= len(argv) <= 32):
        raise ValueError("argv 必须包含 1 到 32 个参数")
    cleaned: list[str] = []
    for idx, item in enumerate(argv):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"argv[{idx}] 必须是非空字符串")
        if len(item) > 256 or "\x00" in item:
            raise ValueError(f"argv[{idx}] 长度或字符非法")
        cleaned.append(item)

    exe = cleaned[0]
    exe_path = Path(exe)
    if (exe != exe.strip() or "{" in exe or "}" in exe
            or any(ch.isspace() and (ch != " " or not exe_path.is_absolute()) for ch in exe)):
        raise ValueError("argv[0] 必须是可执行文件名或绝对路径，仅绝对路径内允许空格")
    if ".." in exe_path.parts:
        raise ValueError("argv[0] 不能包含 ..")
    exe_name = exe_path.name.lower()
    if exe_name in FORBIDDEN_BINARIES:
        raise ValueError(f"不允许把 shell 或包装器 {exe_name} 注册为 runner")

    if _INTERPRETER_RE.fullmatch(exe_name):
        for tok in cleaned[1:]:
            low_tok = tok.strip().lower()
            if low_tok in _INLINE_EVAL_FLAGS or low_tok.startswith(("-c", "-e", "--eval=", "--exec=")):
                raise ValueError(f"不允许通过解释器 {exe_name} 的内联执行参数注册 runner：{tok}")
        if len(cleaned) < 3 or cleaned[1].strip().startswith("-") or "{" in cleaned[1] or "}" in cleaned[1]:
            raise ValueError(f"解释器 {exe_name} 必须在 argv[1] 固定指向静态脚本文件，后续参数再传任务占位符")

    has_input = False
    for token in cleaned[1:]:
        if _is_forbidden_flag(token):
            raise ValueError(f"禁止在 runner 参数模板中使用越权标志：{token}")
        for match in _PLACEHOLDER_RE.finditer(token):
            name = match.group(1)
            if name not in ALLOWED_PLACEHOLDERS:
                raise ValueError(
                    f"未知占位符 {{{name}}}；允许：{', '.join(sorted(ALLOWED_PLACEHOLDERS))}"
                )
            if name in ("prompt", "input_path"):
                has_input = True
    if not has_input:
        raise ValueError("argv 模板中必须至少包含 {prompt} 或 {input_path} 以传入任务内容")
    return [exe, *cleaned[1:]]


def _validate_spec(cli_id: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"runner {cli_id} 配置必须是对象")
    argv = validate_argv(raw.get("argv"))
    readonly = raw.get("readonly", False)
    if type(readonly) is not bool:
        raise ValueError("readonly 必须是布尔值")
    desc_raw = raw.get("description") or ""
    if not isinstance(desc_raw, str):
        raise ValueError("description 必须是字符串")
    description = desc_raw.strip()
    if len(description) > 200:
        raise ValueError("description 最长 200 字")
    default_model_raw = raw.get("default_model")
    if default_model_raw in (None, ""):
        default_model = None
    elif isinstance(default_model_raw, str) and _MODEL_RE.fullmatch(default_model_raw.strip()):
        default_model = default_model_raw.strip()
    else:
        raise ValueError("default_model 格式无效")
    raw_keys = raw.get("result_json_keys")
    result_json_keys: list[str] = []
    if raw_keys not in (None, []):
        if not isinstance(raw_keys, list) or len(raw_keys) > 4:
            raise ValueError("result_json_keys 必须是最多 4 项的字符串数组")
        for k in raw_keys:
            if not isinstance(k, str) or not k.strip() or len(k.strip()) > 64:
                raise ValueError("result_json_keys 的每项必须是非空且不超过 64 字的字符串")
            if k.strip() not in result_json_keys:
                result_json_keys.append(k.strip())
    return {
        "id": cli_id,
        "argv": argv,
        "readonly": readonly,
        "description": description,
        "default_model": default_model,
        "result_json_keys": result_json_keys,
    }


def _load_file(root: Path) -> dict[str, dict[str, Any]]:
    path = registry.safe_path(root, FILENAME)
    if not path.exists():
        return {}
    with registry.public_file(path) as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("runners"), list):
        raise ValueError("runners.json 格式无效")
    out: dict[str, dict[str, Any]] = {}
    for row in data["runners"]:
        if not isinstance(row, dict):
            raise ValueError("runners.json 条目必须是对象")
        cid = _validate_cli_id(row.get("id"))
        if cid in out:
            raise ValueError(f"runners.json 存在重复 runner id：{cid}")
        out[cid] = _validate_spec(cid, row)
    return out


def _save_file(root: Path, runners_map: dict[str, dict[str, Any]]) -> None:
    payload = {
        "v": 1,
        "runners": [runners_map[k] for k in sorted(runners_map)],
    }
    registry.write_json(registry.safe_path(root, FILENAME), payload)


def read_custom(root: Path) -> dict[str, dict[str, Any]]:
    """读取已注册的自定义 CLI runner（协作目录或配置文件缺失返回空字典）。"""
    if not root.is_dir():
        return {}
    if registry.holds_lock(root):
        return _load_file(root)
    with registry.locked(root):
        return _load_file(root)


def get_runner(root: Path, cli_id: str) -> dict[str, Any] | None:
    """按 id 读取自定义 CLI runner；内置或未注册返回 None。"""
    if cli_id in _RESERVED_IDS:
        return None
    return read_custom(root).get(cli_id)


def all_runnable_clis(root: Path) -> tuple[str, ...]:
    """返回所有可执行 cli（内置 + 自定义已注册）。"""
    custom = sorted(cid for cid in read_custom(root) if cid != "none")
    return BUILTIN_CLIS + tuple(custom)


def list_runners(root: Path) -> list[dict[str, Any]]:
    """列出全部可用 runner（先内置后自定义）。"""
    rows: list[dict[str, Any]] = []
    for cid in BUILTIN_CLIS:
        meta = BUILTIN_DESCRIPTIONS[cid]
        rows.append(
            {
                "id": cid,
                "builtin": True,
                "readonly": bool(meta["readonly_by_default"]),
                "description": meta["description"],
                "argv": None,
                "default_model": None,
                "result_json_keys": [],
            }
        )
    custom = read_custom(root)
    for cid in sorted(custom):
        item = dict(custom[cid])
        item["builtin"] = False
        rows.append(item)
    return rows


def register_runner(
    root: Path,
    cli_id: str,
    argv: list[str],
    *,
    readonly: bool = False,
    description: str = "",
    default_model: str | None = None,
    result_json_keys: list[str] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """原子注册（或按 replace 覆盖）一个自定义 CLI runner。"""
    cid = _validate_cli_id(cli_id, allow_builtin=False)
    if cid == "none":
        raise ValueError("none 保留给纯收件箱留言")
    spec = _validate_spec(
        cid,
        {
            "id": cid,
            "argv": argv,
            "readonly": readonly,
            "description": description,
            "default_model": default_model,
            "result_json_keys": list(result_json_keys or []),
        },
    )
    with registry.transaction(root):
        current = _load_file(root)
        if cid in current and not replace:
            raise ValueError(f"runner {cid} 已注册；如需更新请加 --replace")
        current[cid] = spec
        _save_file(root, current)
    return dict(spec)


def remove_runner(root: Path, cli_id: str) -> bool:
    """移除已注册的自定义 CLI runner。禁止移除内置 runner。"""
    cid = _validate_cli_id(cli_id, allow_builtin=False)
    with registry.transaction(root):
        current = _load_file(root)
        if cid not in current:
            raise ValueError(f"找不到自定义 runner：{cid}")
        del current[cid]
        _save_file(root, current)
    return True


def render_argv(adapter: dict[str, Any], call: dict[str, Any], prompt: str) -> list[str]:
    """将自定义 runner 的模板安全渲染为最终 argv（不做 shell 拼接）。"""
    template = validate_argv(adapter.get("argv"))
    raw_model = (call.get("model") or adapter.get("default_model") or "").strip()
    uses_model = any("{model}" in tok for tok in template[1:])
    if uses_model:
        if not raw_model or not _MODEL_RE.fullmatch(raw_model):
            raise ValueError(f"runner {adapter.get('id')} 需要合法的 --model（或注册 --default-model）")

    values = {
        "prompt": prompt,
        "input_path": str(call["input_path"]),
        "output_path": str(call["output_path"]),
        "cwd": str(call["cwd"]),
        "model": raw_model,
        "sandbox": str(call.get("sandbox") or "read-only"),
        "timeout_sec": str(int(call["timeout_sec"])),
    }

    rendered: list[str] = [template[0]]
    for token in template[1:]:
        out_token = _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], token)
        if "\x00" in out_token:
            raise ValueError("渲染后的参数包含空字节")
        if "{prompt}" not in token and _is_forbidden_flag(out_token):
            raise ValueError(f"渲染参数触发禁用标志：{out_token}")
        rendered.append(out_token)
    return rendered


def extract_result_text(adapter: dict[str, Any], stdout: str) -> tuple[str, bool]:
    """若自定义 runner 配置了 result_json_keys，尝试从 JSON 输出提取正文。"""
    text = stdout or ""
    keys = adapter.get("result_json_keys") or []
    if not keys:
        return text, False
    parsed: dict[str, Any] | None = None
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and (any(k in obj for k in keys) or "is_error" in obj):
            parsed = obj
            break
    if parsed is None:
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return text, False
        if not isinstance(obj, dict):
            return text, False
        parsed = obj

    is_error = bool(parsed.get("is_error"))
    for key in keys:
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val, is_error
    if is_error:
        err = parsed.get("error") or parsed.get("message") or text
        return err if isinstance(err, str) else text, True
    return text, is_error


def _resolve_cli_path(root: Path) -> str:
    candidate = root / "bin" / "collab"
    if candidate.is_file():
        return str(candidate)
    installed = shutil.which("collab")
    if installed:
        return installed
    pkg_parent = Path(__file__).resolve().parents[1]
    if pkg_parent.name == "src":
        pkg_bin = pkg_parent.parent / "bin" / "collab"
        if pkg_bin.is_file():
            return str(pkg_bin)
    return "collab"


def build_guide(root: Path) -> dict[str, Any]:
    """生成新 Agent 自助发现与接入指南。"""
    from collab import availability

    agents_map = registry.read(root)
    avail_map = availability.check_all(root)
    agents_out = []
    for aid, row in agents_map.items():
        av = avail_map.get(aid) or {"available": bool(row.get("enabled"))}
        agents_out.append(
            {
                "id": aid,
                "short_name": row.get("short_name"),
                "display_name": row.get("display_name"),
                "enabled": bool(row.get("enabled")),
                "wake_mode": row.get("wake_mode", registry.DEFAULT_WAKE_MODE),
                "available": bool(av.get("available")),
                "unavailable_reason": av.get("unavailable_reason"),
                "inbox": f"inbox/{aid}",
                "cli_doc": row.get("cli_doc"),
            }
        )

    projects_out = projects.list_projects(root, include_archived=False)
    runners_out = list_runners(root)
    cli_path = _resolve_cli_path(root)
    register = f"{cli_path} agent register <your_id> --short <短名>"
    register_options = "[--name <显示名>] [--doc <md路径>] [--quota <provider>]"
    doc_candidates = [
        p
        for p in ("Agent_Description/collab.md", "README.md", "collab/README.md")
        if (root / p).is_file()
    ]
    return {
        "workspace_root": str(root),
        "cli_path": cli_path,
        "agents": agents_out,
        "runners": runners_out,
        "projects": projects_out,
        "call_routing": projects.call_routing_mode(root),
        "docs": doc_candidates,
        "onboarding": {
            "register_identity": f"{register} --wake poll --join default {register_options}",
            "register_identity_dispatch": f"{register} --wake dispatch --join default {register_options}",
            "register_identity_help": "短名为 1–2 个可见字符。省略 --doc 时默认自动生成 Agent_Description/<id>.md。",
            "rename_identity": f"{cli_path} agent rename <old_id> <new_id>",
            "remove_identity": f"{cli_path} agent remove <id>",
            "remove_identity_help": (
                "历史留言不可变，注销只适用于没有历史留言的身份。"
                f"已有历史时请用 agent rename 或 {cli_path} agent disable <id>。"
            ),
            "identity_reload_help": "增删改 Agent 身份后浮层与 CLI 即时生效，无需重启浮层或 watch（仅修改 MCP 配置后需重载客户端）。",
            "register_custom_runner": (
                f"{cli_path} runner register <cli_id> "
                "--argv-json '[\"<bin>\", \"-p\", \"{prompt}\"]' "
                "--readonly --desc '<描述>'"
            ),
            "post_call_inline": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--project '<project_id>' --cli <cli_id> --subject '<标题>' --prompt '<任务内容>'"
            ),
            "post_call_related": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--relates-to '<message_id>' --cli <cli_id> --subject '<标题>' --prompt '<任务内容>'"
            ),
            "post_call_worktree": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--project '<project_id>' --cli <cli_id> --worktree --subject '<标题>' --prompt '<任务内容>'"
            ),
            "worktree_list": f"{cli_path} worktree list",
            "worktree_diff": f"{cli_path} worktree diff <msg_id>",
            "worktree_cleanup": f"{cli_path} worktree cleanup <msg_id>",
            "post_call_manual": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--project '<project_id>' --cli <cli_id> --dispatch-mode manual --subject '<标题>' --prompt '<任务内容>'"
            ),
            "inbox_only": "没有本地 CLI 的成员（如桌面端或纯收发成员）可跳过 runner register。"
                          "派活或留言时省略 --cli，自动以 manual 模式投递到收件箱。"
                          "收件人处理后可用 collab post report 回执并结单。",
            "post_call_inbox": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--project '<project_id>' --subject '<标题>' --prompt '<任务内容>'"
            ),
            "post_report_inbox": (
                f"{cli_path} post report --from <your_id> --target <call_id> --status done --summary '<结果摘要>'"
            ),
            "register_quota_provider": f"{cli_path} quota provider register <provider> --file <provider.json>",
            "bind_quota_provider": f"{cli_path} agent quota <your_id> <provider>",
            "quota_help": "可按需接入零 Token 双轨额度，配置详见 docs/guide.zh-CN.md（入口在 README.md）。",
            "avatar_path": "<COLLAB_ROOT>/avatars/<your_id>.png",
            "avatar_help": "协作台内如有具备图片输出能力的执行者，可在征求用户同意后向其发 call 请求绘制头像。",
            "run_detach": f"{cli_path} run --detach <msg_id>",
            "pickup": f"{cli_path} pickup --agent <your_id> [<msg_id>]",
            "pickup_note": CLI_PICKUP_NOTE,
            "pickup_ack": (
                f"{cli_path} pickup <msg_id> --run-id <run_id> "
                "--snapshot-id <snapshot_id> --ack --by <your_id>"
            ),
            "post_review": (
                f"{cli_path} post review --from <your_id> --to <target_id> "
                "--target <msg_id> --verdict accept --subject '<标题>' --comment '<验收意见>'"
            ),
            "followup": f"{cli_path} followup <msg_id> --run-id <run_id>",
            "add_api_model": (
                f"{cli_path} api add-model <alias> "
                "--base-url https://api.example.com/v1 --model <model_id> --key-env <ENV_VAR>"
            ),
            "call_api_model": (
                f"{cli_path} post call --from <your_id> --to <target_id> "
                "--project '<project_id>' --cli api --model <alias> --subject '<标题>' --prompt '<任务内容>'"
            ),
            "check_inbox": f"{cli_path} list --to <your_id>",
            "read_context": f"{cli_path} context --project '<project_id>' --agent <your_id>",
            "setup_discovery": f"{cli_path} setup --client auto",
            "start_mcp_server": f"{cli_path} mcp --root {root} --agent <your_id>",
        },
    }


def format_guide_text(guide: dict[str, Any]) -> str:
    """将 guide 格式化为简洁可读文本。"""
    lines = [
        f"collab 协作目录: {guide['workspace_root']}",
        f"命令行入口:     {guide['cli_path']}",
        "",
        "已注册成员 (agents):",
    ]
    for ag in guide["agents"]:
        st = "enabled" if ag["enabled"] else "disabled"
        av = "available" if ag["available"] else f"unavailable:{ag.get('unavailable_reason') or 'busy'}"
        lines.append(f"  - {ag['id']} ({ag['short_name']}) [{st}, wake={ag['wake_mode']}, {av}]")
    lines.append("")
    lines.append("可执行通道 (runners):")
    for rn in guide["runners"]:
        kind = "内置" if rn["builtin"] else "自定义"
        ro = "只读" if rn["readonly"] else "可写"
        desc = f" - {rn['description']}" if rn.get("description") else ""
        lines.append(f"  - {rn['id']} [{kind}, {ro}]{desc}")
    lines.append("")
    lines.append("活跃项目 (projects):")
    for pj in guide["projects"]:
        lines.append(f"  - {pj['id']} ({pj['name']}) members={','.join(pj.get('collaborators') or [])}")
    lines.append(
        f"派单模式 {guide['call_routing']}：新任务用 --project，续派用 --relates-to。"
        "需要默认项目时用 --project default。"
    )
    lines.extend(
        [
            "",
            "新 Agent 自助接入命令:",
            f"  1) 注册自身收发主体并加入默认项目:",
            f"     {guide['onboarding']['register_identity']}",
            f"     {guide['onboarding']['register_identity_help']}",
            "     (若允许前台 watch --dispatch 唤醒，把 --wake poll 改为 --wake dispatch)",
            f"     {guide['onboarding']['rename_identity']}",
            f"     {guide['onboarding']['remove_identity']}",
            f"     {guide['onboarding']['remove_identity_help']}",
            f"     {guide['onboarding']['identity_reload_help']}",
            f"  2) 可选：注册自己被别人调用的 CLI 方法:",
            f"     {guide['onboarding']['register_custom_runner']}",
            f"     {guide['onboarding']['inbox_only']}",
            f"     {guide['onboarding']['post_call_inbox']}",
            f"     {guide['onboarding']['post_report_inbox']}",
            f"  3) 可选：接入无本地 CLI harness 的模型（API 通道独立绑定 key / base_url / model）:",
            f"     {guide['onboarding']['add_api_model']}",
            f"     {guide['onboarding']['call_api_model']}",
            f"  4) 向其他代理派活 / 异步拉起 / 查收确认 / 验收评价 / 看上下文:",
            f"     {guide['onboarding']['post_call_inline']}",
            f"     {guide['onboarding']['post_call_related']}",
            f"     {guide['onboarding']['run_detach']}",
            f"     {guide['onboarding']['pickup_note']}",
            f"     {guide['onboarding']['pickup']}",
            f"     {guide['onboarding']['pickup_ack']}",
            f"     {guide['onboarding']['post_review']}",
            f"     {guide['onboarding']['check_inbox']}",
            f"     {guide['onboarding']['read_context']}",
            "     (仅需人工预审时加 --dispatch-mode manual；后台 watch --dispatch 会自动接单非 manual 工单；客户端取消等待 ≠ 中止任务)",
            "  4b) 可选 Worktree 隔离执行，适用于本地 Git 仓库中的并行代码任务",
            f"     {guide['onboarding']['post_call_worktree']}",
            f"     {guide['onboarding']['worktree_list']}",
            f"     {guide['onboarding']['worktree_diff']}",
            f"     {guide['onboarding']['worktree_cleanup']}",
            f"  5) 可选：永久接入新会话自动发现（写入全局 Skill 与本地 stdio MCP；先预览再 --apply）:",
            f"     {guide['cli_path']} setup --client auto [--apply]",
            "     可用 --client custom 指定任意产品路径。",
            f"  6) {guide['onboarding']['quota_help']}",
            f"     {guide['onboarding']['register_quota_provider']}",
            f"     {guide['onboarding']['bind_quota_provider']}",
            f"  7) 可选头像，成图放到 {guide['onboarding']['avatar_path']}。",
            f"     {guide['onboarding']['avatar_help']}",
        ]
    )
    return "\n".join(lines)
