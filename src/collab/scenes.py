"""本地场景目录和项目选择。选中工具组不授予任何执行权限。"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

PRESETS = {
    "video": {"label": "PV 与视频", "version": 1, "stages": ["导入", "编排", "预览", "验收"],
              "default_groups": ["probe", "render", "verify"]},
    "blank": {"label": "空白", "version": 1, "stages": [], "default_groups": []},
}
# 这是项目候选目录。子动作只有在对应的固定实现内部可用。
GROUPS = {
    "probe": ("查视频参数", "只读 MP4 基本参数。不编码、不上传。", "本机命令行 · ffprobe · CPU", "media.probe"),
    "render": ("合成样片", "按时间轴合成 5 秒样片并逐帧检查。", "本机命令行 · FFmpeg + ffprobe · CPU", "video.render"),
    "verify": ("独立复验", "核对清单、临时重建、解码对照。只交付检查报告。", "本机命令行 · FFmpeg + ffprobe · CPU", "video.verify"),
    "generate": ("模型生成", "预留受控工作流，未接入模型或外部服务。", "受控工作流 · GPU", "video.generate"),
}
STEPS = {
    "media.probe": ["probe"],
    "video.render": ["compose", "encode", "probe", "decode", "compare"],
    "video.verify": ["check_manifest", "compose", "encode", "rebuild_in_memory", "probe", "decode", "compare", "sample_frames"],
}
ACTIONS = {row[3]: key for key, row in GROUPS.items()}
SCENE_CLI = "@scene"  # 保留标志，不在通用 CLI 注册表中。


def _choices(preset: Any, groups: Any) -> list[str]:
    if not isinstance(preset, str) or preset not in PRESETS:
        raise ValueError("请选择视频或空白场景")
    if (not isinstance(groups, list) or any(not isinstance(g, str) or g not in GROUPS for g in groups)
            or len(groups) != len(set(groups))):
        raise ValueError("工具组必须是有效且不重复的组名列表")
    return [key for key in GROUPS if key in groups]


def checked(scene: Any) -> dict[str, Any]:
    if not isinstance(scene, dict) or set(scene) != {"preset", "preset_version", "enabled_groups", "config_rev"}:
        raise ValueError("场景配置字段不完整")
    _choices(scene["preset"], scene["enabled_groups"])
    if any(type(scene[k]) is not int or scene[k] < 1 for k in ("config_rev", "preset_version")):
        raise ValueError("场景版本无效")
    return dict(scene, enabled_groups=list(scene["enabled_groups"]))


def change(request: Any, old: dict | None = None) -> dict:
    if not isinstance(request, dict) or set(request) != {"preset", "enabled_groups", "config_rev"}:
        raise ValueError("场景需要 preset、enabled_groups 和 config_rev")
    rev = checked(old)["config_rev"] if old is not None else 0
    if type(request["config_rev"]) is not int or request["config_rev"] != rev:
        raise ValueError("项目场景已更新，请刷新并核对工具组后重试")
    preset = request["preset"]
    groups = _choices(preset, request["enabled_groups"])
    return {"preset": preset, "preset_version": PRESETS[preset]["version"],
            "enabled_groups": groups, "config_rev": rev + 1}


def authorize(scene: dict, action: str) -> None:
    checked(scene)
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("未登记的场景动作")
    if ACTIONS[action] not in scene["enabled_groups"]:
        raise ValueError("该动作不在项目工具组内，请项目负责人先启用")
    if action not in STEPS:
        raise ValueError("尚无受控实现，未获准使用外部模型或联网")
    allowed = {x.strip() for x in os.environ.get("COLLAB_SCENE_ACTIONS", ",".join(STEPS)).split(",")}
    denied = {x.strip() for x in os.environ.get("COLLAB_SCENE_DENY_STEPS", "").split(",")}
    if action not in allowed or denied.intersection(STEPS[action]):
        raise ValueError("本机策略已禁止此动作或其子步骤，请联系本机所有者")


def catalog() -> dict:
    from collab import media

    groups = []
    for key, (label, description, requirement, action) in GROUPS.items():
        status, reason = "可用", "仅本机执行，每轮需确认"
        try:
            authorize(dict(preset="blank", preset_version=1, config_rev=1, enabled_groups=[key]), action)
            media.check_available(action)
        except FileNotFoundError as exc:
            status, reason = "未安装", str(exc)
        except (ValueError, OSError, RuntimeError) as exc:
            status, reason = ("需授权" if "本机策略" in str(exc) else "环境不支持"), str(exc)
        groups.append(dict(id=key, label=label, description=description, requirement=requirement,
                           action=action, status=status, reason=reason, steps=list(STEPS.get(action, []))))
    return {"ok": True, "presets": [dict(id=k, **v) for k, v in PRESETS.items()], "groups": groups,
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"), "node": "本机"}
