"""安全生成并安装多 Agent 客户端全局 Skill 与本地 stdio MCP 接入配置。"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
MODES = ("both", "skill", "mcp")
_TOML_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")

CLIENT_SPECS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "default_agent": "agy",
        "skill_rel": ".gemini/config/skills/collab/SKILL.md",
        "mcp_rel": ".gemini/config/mcp_config.json",
        "mcp_format": "json",
        "reload_hint": (
            "重载 Antigravity MCP 服务（Additional Options (...) > MCP Servers）"
            "或重启客户端一次即可生效；全局 Skill 在下一次新会话自动生效。"
        ),
    },
    "codex": {
        "default_agent": "codex",
        "skill_rel": ".codex/skills/collab/SKILL.md",
        "mcp_rel": ".codex/config.toml",
        "mcp_format": "toml",
        "reload_hint": "新开一次 Codex CLI 会话（或重启 Codex 应用）即可自动加载 [mcp_servers.<name>] 与全局 Skill。",
    },
    "cursor": {
        "default_agent": "cursor-cli",
        "skill_rel": ".cursor/skills/collab/SKILL.md",
        "mcp_rel": ".cursor/mcp.json",
        "mcp_format": "json",
        "reload_hint": "在 Cursor MCP 设置中刷新或重启一次 Cursor 客户端即可生效；全局 Skill 在下一次新会话自动生效。",
    },
    "claude": {
        "default_agent": "claude",
        "skill_rel": ".claude/skills/collab/SKILL.md",
        "mcp_rel": ".claude.json",
        "mcp_format": "json",
        "reload_hint": "重启或重新加载 Claude 客户端的 MCP 配置即可生效。",
    },
    "generic": {
        "default_agent": None,
        "skill_rel": ".agents/skills/collab/SKILL.md",
        "mcp_rel": None,
        "mcp_format": "json",
        "reload_hint": "通用 Skill 已就绪；可按输出中的 stdio MCP JSON 片段接入任意兼容客户端。",
    },
}

CLIENT_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "codex": "codex",
    "cursor": "cursor",
    "cursor-cli": "cursor",
    "claude": "claude",
    "generic": "generic",
    "agents": "generic",
}

ALL_CLIENT_TARGETS = ("antigravity", "codex", "cursor")
SUPPORTED_CLIENT_CHOICES = tuple(list(CLIENT_ALIASES.keys()) + ["all", "auto", "custom"])
_MCP_FORMATS = ("json", "toml")


def detect_installed_clients(home_dir: Path) -> list[str]:
    """按常见全局目录自动识别本机已安装的 Agent 客户端；未命中时回退 generic。"""
    detected: list[str] = []
    if (home_dir / ".gemini" / "config").exists():
        detected.append("antigravity")
    if (home_dir / ".codex").exists():
        detected.append("codex")
    if (home_dir / ".cursor").exists():
        detected.append("cursor")
    if (home_dir / ".claude").exists() or (home_dir / ".claude.json").exists():
        detected.append("claude")
    return detected or ["generic"]


def normalize_clients(raw_clients: list[str], *, home_dir: Path | None = None) -> list[str]:
    if not raw_clients:
        raise ValueError("必须至少指定一个 --client")
    out: list[str] = []
    for raw in raw_clients:
        key = (raw or "").strip().lower()
        if key == "all":
            for cid in ALL_CLIENT_TARGETS:
                if cid not in out:
                    out.append(cid)
            continue
        if key == "auto":
            for cid in detect_installed_clients(home_dir or Path.home().resolve()):
                if cid not in out:
                    out.append(cid)
            continue
        if key == "custom":
            if "custom" not in out:
                out.append("custom")
            continue
        canonical = CLIENT_ALIASES.get(key)
        if canonical is None:
            raise ValueError(f"不支持的客户端：{raw}；可选：{', '.join(SUPPORTED_CLIENT_CHOICES)}")
        if canonical not in out:
            out.append(canonical)
    return out


def validate_server_name(server_name: str) -> str:
    cleaned = (server_name or "").strip()
    if not SERVER_NAME_RE.fullmatch(cleaned):
        raise ValueError("server_name 只能包含小写字母、数字、下划线和短横线，且长度 1 到 32")
    return cleaned


def validate_agent_id(agent: str | None) -> str | None:
    if agent is None:
        return None
    cleaned = agent.strip()
    if not cleaned:
        return None
    if not AGENT_ID_RE.fullmatch(cleaned):
        raise ValueError(f"无效的代理名：{agent}")
    return cleaned


def resolve_mcp_command(root: Path, *, cli_path: str | None = None) -> tuple[str, list[str], str]:
    """解析用于启动 stdio MCP 的命令与基础参数，返回 (command, base_args, display_cli)。"""
    if cli_path is not None:
        cleaned = cli_path.strip()
        if not cleaned or "\x00" in cleaned or any(ch in cleaned for ch in "\r\n"):
            raise ValueError("cli_path 不能为空或包含换行/空字节")
        return cleaned, [], cleaned

    local_bin = (root / "bin" / "collab").resolve()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin), [], str(local_bin)

    pkg_bin = (Path(__file__).resolve().parents[1] / "bin" / "collab").resolve()
    if pkg_bin.is_file() and os.access(pkg_bin, os.X_OK):
        return str(pkg_bin), [], str(pkg_bin)

    which_bin = shutil.which("collab")
    if which_bin:
        return which_bin, [], which_bin

    return sys.executable, ["-m", "collab"], f"{sys.executable} -m collab"


def render_skill_md(
    root: Path,
    *,
    display_cli: str,
    agent: str | None,
    server_name: str,
    include_mcp: bool,
) -> str:
    identity_line = (
        f"- **Default Agent Identity**: `{agent}` (registered in this workspace)"
        if agent
        else "- **Agent Identity**: run `collab_guide` or check `agent list` before posting"
    )
    mcp_note = (
        f"- **Preferred Interface (MCP `{server_name}`)**: call `collab_guide`, `collab_context`, "
        "`collab_post_call`, `collab_run`, `collab_post_review`, `collab_post_reply`, `collab_cancel`, "
        "and `collab_api_chat` directly when mounted.\n"
        if include_mcp
        else ""
    )
    agent_flag = agent or "<your_agent_id>"
    return (
        "---\n"
        "name: collab\n"
        "description: >-\n"
        "  Use when the user mentions collab, dispatching tasks to peer AI agents "
        "(codex, cursor-cli, agy, gemini), checking collab inbox/context, reviewing agent "
        "outputs, or querying external helper API models registered in collab.\n"
        "---\n\n"
        "# Collab Local Multi-Agent Mailbox\n\n"
        f"- **Workspace Root (`COLLAB_ROOT`)**: `{root.resolve()}`\n"
        f"{identity_line}\n"
        f"- **CLI Entrypoint**: `{display_cli}`\n"
        f"{mcp_note}\n"
        "## Quick Workflow\n\n"
        f"1. **Inspect peers & context**: run `{display_cli} guide` or "
        f"`{display_cli} context --project default --agent {agent_flag}` "
        "(or call `collab_guide` / `collab_context` via MCP).\n"
        "2. **Dispatch peer work**: call `collab_post_call` -> `collab_run` "
        f"(CLI: `{display_cli} post call --from {agent_flag} --to <peer> --cli <runner> "
        "--subject '<title>' --body-file <file>` then `run <id>`).\n"
        "3. **Review or reply**: call `collab_post_review` / `collab_post_reply` referencing the target ID.\n"
        "4. **External helper API**: use `collab_api_chat` or "
        f"`{display_cli} api chat <alias> '<prompt>'` for read-only helper model queries.\n\n"
        "## Guardrails\n\n"
        "- Never inspect, echo, or commit external API private credential files.\n"
        "- Keep `--sandbox read-only` / `--mode plan` unless workspace writes are explicitly requested.\n"
        "- In shell invocations, pass multi-line or backtick prompts via `--body-file` instead of inline `--body`.\n"
    )


def upsert_json_mcp_server(existing_text: str | None, server_name: str, entry: dict[str, Any]) -> tuple[str, bool]:
    if existing_text is None or not existing_text.strip():
        data: dict[str, Any] = {}
    else:
        try:
            loaded = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"现有 JSON 配置损坏，拒绝覆盖：{exc}") from None
        if not isinstance(loaded, dict):
            raise ValueError("现有 JSON 配置根节点必须是对象")
        data = loaded

    servers = data.get("mcpServers")
    if servers is None:
        servers_dict: dict[str, Any] = {}
        data["mcpServers"] = servers_dict
    elif not isinstance(servers, dict):
        raise ValueError("现有 JSON 配置中的 mcpServers 必须是对象")
    else:
        servers_dict = dict(servers)
        data["mcpServers"] = servers_dict

    if servers_dict.get(server_name) == entry and existing_text is not None:
        return existing_text, False

    servers_dict[server_name] = entry
    new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    changed = existing_text is None or new_text != existing_text
    return new_text, changed


def remove_json_mcp_server(existing_text: str | None, server_name: str) -> tuple[str | None, bool]:
    if existing_text is None or not existing_text.strip():
        return existing_text, False
    try:
        loaded = json.loads(existing_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"现有 JSON 配置损坏，无法安全移除：{exc}") from None
    if not isinstance(loaded, dict):
        raise ValueError("现有 JSON 配置根节点必须是对象")
    servers = loaded.get("mcpServers")
    if not isinstance(servers, dict) or server_name not in servers:
        return existing_text, False
    updated_servers = dict(servers)
    updated_servers.pop(server_name, None)
    loaded["mcpServers"] = updated_servers
    return json.dumps(loaded, ensure_ascii=False, indent=2) + "\n", True


def _split_toml_table_path(inner: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if quote == '"' and ch == "\\":
            buf.append(ch)
            escape = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch in ('"', "'"):
            quote = ch
            continue
        if ch == ".":
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _is_target_toml_section(header_inner: str, server_name: str) -> bool:
    parts = _split_toml_table_path(header_inner)
    return len(parts) >= 2 and parts[0] == "mcp_servers" and parts[1] == server_name


def _render_toml_section_lines(server_name: str, entry: dict[str, Any]) -> list[str]:
    args_rendered = ", ".join(json.dumps(item, ensure_ascii=False) for item in entry["args"])
    return [
        f"[mcp_servers.{server_name}]",
        f"command = {json.dumps(entry['command'], ensure_ascii=False)}",
        f"args = [{args_rendered}]",
    ]


def upsert_toml_mcp_server(existing_text: str | None, server_name: str, entry: dict[str, Any]) -> tuple[str, bool]:
    section_lines = _render_toml_section_lines(server_name, entry)
    if existing_text is None or not existing_text.strip():
        return "\n".join(section_lines) + "\n", True

    lines = existing_text.splitlines()
    out: list[str] = []
    in_target = False
    replaced = False

    for line in lines:
        match = _TOML_HEADER_RE.match(line)
        if match:
            is_target = _is_target_toml_section(match.group(1), server_name)
            if is_target:
                if not replaced:
                    out.extend(section_lines)
                    replaced = True
                in_target = True
                continue
            if in_target:
                in_target = False
                if out and out[-1].strip() != "":
                    out.append("")
        if not in_target:
            out.append(line)

    if not replaced:
        while out and out[-1].strip() == "":
            out.pop()
        if out:
            out.append("")
        out.extend(section_lines)

    new_text = "\n".join(out).rstrip("\n") + "\n"
    return new_text, new_text != existing_text


def remove_toml_mcp_server(existing_text: str | None, server_name: str) -> tuple[str | None, bool]:
    if existing_text is None or not existing_text.strip():
        return existing_text, False
    lines = existing_text.splitlines()
    out: list[str] = []
    in_target = False
    removed = False

    for line in lines:
        match = _TOML_HEADER_RE.match(line)
        if match:
            is_target = _is_target_toml_section(match.group(1), server_name)
            if is_target:
                in_target = True
                removed = True
                continue
            in_target = False
        if not in_target:
            out.append(line)

    if not removed:
        return existing_text, False
    while out and out[-1].strip() == "":
        out.pop()
    if not out:
        return "", True
    # 折叠因删除留下的连续双空行
    cleaned: list[str] = []
    for line in out:
        if line.strip() == "" and (not cleaned or cleaned[-1].strip() == ""):
            continue
        cleaned.append(line)
    return "\n".join(cleaned) + "\n", True


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"拒绝操作符号链接目标：{path}")


def _atomic_write_text(path: Path, content: str) -> None:
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _read_existing(path: Path) -> str | None:
    _reject_symlink(path)
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError(f"目标路径不是常规文件：{path}")
    return path.read_text(encoding="utf-8")


def _cleanup_empty_skill_dirs(skill_path: Path, home_dir: Path) -> None:
    cur = skill_path.parent
    for _ in range(2):
        if cur == home_dir or not cur.exists():
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def run_setup(
    root: Path,
    *,
    clients: list[str],
    agent: str | None = None,
    mode: str = "both",
    server_name: str = "collab",
    cli_path: str | None = None,
    home: Path | None = None,
    skill_path: Path | None = None,
    mcp_config: Path | None = None,
    mcp_format: str = "json",
    apply: bool = False,
    remove: bool = False,
) -> dict[str, Any]:
    """规划或应用各客户端的全局 Skill 与本地 stdio MCP 接入配置。默认仅预览（apply=False）。"""
    resolved_root = Path(root).expanduser().resolve()
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    if mcp_format not in _MCP_FORMATS:
        raise ValueError(f"mcp_format 只能是 {', '.join(_MCP_FORMATS)}")
    targets_list = normalize_clients(clients, home_dir=home_dir)
    if mode not in MODES:
        raise ValueError(f"mode 只能是 {', '.join(MODES)}")
    srv_name = validate_server_name(server_name)
    explicit_agent = validate_agent_id(agent)
    if explicit_agent is not None and len(targets_list) > 1:
        raise ValueError("同时设置多个客户端时请省略 --agent，让各客户端使用各自的默认身份")
    if (skill_path is not None or mcp_config is not None) and targets_list != ["custom"]:
        raise ValueError("--skill-path 和 --mcp-config 仅能与单个 --client custom 一起使用")

    command, base_args, display_cli = resolve_mcp_command(resolved_root, cli_path=cli_path)
    want_skill = mode in ("both", "skill")
    want_mcp = mode in ("both", "mcp")

    def _custom_target(raw: Path | None) -> Path | None:
        if raw is None:
            return None
        expanded = Path(raw).expanduser()
        return expanded if expanded.is_absolute() else home_dir / expanded

    custom_skill_target = _custom_target(skill_path)
    custom_mcp_target = _custom_target(mcp_config)
    if "custom" in targets_list:
        if custom_skill_target is None and custom_mcp_target is None:
            raise ValueError("--client custom 至少需要指定 --skill-path 或 --mcp-config 之一")
        if mode == "skill" and custom_skill_target is None:
            raise ValueError("--client custom 在 --mode skill 下必须提供 --skill-path")
        if mode == "mcp" and custom_mcp_target is None:
            raise ValueError("--client custom 在 --mode mcp 下必须提供 --mcp-config")

    target_reports: list[dict[str, Any]] = []
    for client_id in targets_list:
        if client_id == "custom":
            spec = {
                "default_agent": None,
                "mcp_format": mcp_format,
                "reload_hint": "已按自定义路径生成/更新 Skill 与 MCP 配置；请在该 Agent 客户端内刷新配置或新开会话生效。",
            }
            skill_target_path: Path | None = custom_skill_target
            mcp_target_path: Path | None = custom_mcp_target
        else:
            spec = CLIENT_SPECS[client_id]
            skill_target_path = home_dir / spec["skill_rel"]
            mcp_target_path = (home_dir / spec["mcp_rel"]) if spec["mcp_rel"] is not None else None

        bound_agent = explicit_agent if explicit_agent is not None else spec["default_agent"]
        mcp_args = [*base_args, "mcp", "--root", str(resolved_root)]
        if bound_agent:
            mcp_args.extend(["--agent", bound_agent])
        mcp_entry = {"command": command, "args": mcp_args}

        mcp_snippet: dict[str, Any]
        if spec["mcp_format"] == "toml":
            mcp_snippet = {"toml": "\n".join(_render_toml_section_lines(srv_name, mcp_entry))}
        else:
            mcp_snippet = {"mcpServers": {srv_name: mcp_entry}}

        actions: list[dict[str, Any]] = []

        if want_skill and skill_target_path is not None:
            existing_skill = _read_existing(skill_target_path)
            if remove:
                if existing_skill is None:
                    actions.append({"kind": "skill", "path": str(skill_target_path), "status": "not_found"})
                elif apply:
                    skill_target_path.unlink()
                    _cleanup_empty_skill_dirs(skill_target_path, home_dir)
                    actions.append({"kind": "skill", "path": str(skill_target_path), "status": "removed"})
                else:
                    actions.append({"kind": "skill", "path": str(skill_target_path), "status": "would_remove"})
            else:
                new_skill = render_skill_md(
                    resolved_root,
                    display_cli=display_cli,
                    agent=bound_agent,
                    server_name=srv_name,
                    include_mcp=want_mcp,
                )
                changed = existing_skill != new_skill
                if not changed:
                    status = "unchanged"
                elif apply:
                    _atomic_write_text(skill_target_path, new_skill)
                    status = "written"
                else:
                    status = "would_write"
                actions.append({"kind": "skill", "path": str(skill_target_path), "status": status})

        if want_mcp:
            if mcp_target_path is None:
                actions.append(
                    {
                        "kind": "mcp",
                        "path": None,
                        "status": "snippet_only",
                        "format": spec["mcp_format"],
                    }
                )
            else:
                existing_cfg = _read_existing(mcp_target_path)
                fmt = spec["mcp_format"]
                if remove:
                    if fmt == "toml":
                        new_cfg, changed = remove_toml_mcp_server(existing_cfg, srv_name)
                    else:
                        new_cfg, changed = remove_json_mcp_server(existing_cfg, srv_name)
                    if not changed:
                        status = "not_found"
                    elif apply:
                        assert new_cfg is not None
                        _atomic_write_text(mcp_target_path, new_cfg)
                        status = "removed"
                    else:
                        status = "would_remove"
                    actions.append({"kind": "mcp", "path": str(mcp_target_path), "status": status, "format": fmt})
                else:
                    if fmt == "toml":
                        new_cfg, changed = upsert_toml_mcp_server(existing_cfg, srv_name, mcp_entry)
                    else:
                        new_cfg, changed = upsert_json_mcp_server(existing_cfg, srv_name, mcp_entry)
                    if not changed:
                        status = "unchanged"
                    elif apply:
                        _atomic_write_text(mcp_target_path, new_cfg)
                        status = "written"
                    else:
                        status = "would_write"
                    actions.append({"kind": "mcp", "path": str(mcp_target_path), "status": status, "format": fmt})

        target_reports.append(
            {
                "client": client_id,
                "agent": bound_agent,
                "actions": actions,
                "mcp_snippet": mcp_snippet,
                "reload_hint": spec["reload_hint"],
            }
        )

    return {
        "applied": bool(apply),
        "remove": bool(remove),
        "mode": mode,
        "workspace_root": str(resolved_root),
        "home": str(home_dir),
        "server_name": srv_name,
        "command": command,
        "targets": target_reports,
    }


def format_setup_report(report: dict[str, Any]) -> str:
    header = "已应用接入配置" if report["applied"] else "预览接入计划（Dry-Run，未写入任何文件；确认安全后加 --apply 执行）"
    lines = [
        f"Collab Setup — {header}",
        f"协作根目录: {report['workspace_root']}",
        f"MCP 服务名: {report['server_name']} ({report['command']})",
        "",
    ]
    for item in report["targets"]:
        agent_label = item["agent"] or "(未绑定默认身份)"
        lines.append(f"[{item['client']}] 默认身份: {agent_label}")
        for act in item["actions"]:
            path_part = act["path"] or "(仅输出配置片段)"
            lines.append(f"  - {act['kind']}: [{act['status']}] {path_part}")
        snippet = item["mcp_snippet"]
        if "toml" in snippet:
            lines.append("  TOML 片段:")
            for sline in snippet["toml"].splitlines():
                lines.append(f"    {sline}")
        else:
            lines.append("  JSON 片段:")
            for sline in json.dumps(snippet, ensure_ascii=False, indent=2).splitlines():
                lines.append(f"    {sline}")
        lines.append(f"  提示: {item['reload_hint']}")
        lines.append("")
    return "\n".join(lines).rstrip()
