"""Two consented calls for a portable CPU shot and an independent, linked replay."""
from __future__ import annotations

from collab import media, plans, scenes
from collab.peer_model import (RENDER, VERIFY, decode, digest, encode, exact, identifier,
                               require, text)

# Static source planes are defined by cpu-v1. Peers reproduce them locally and check their
# full byte count/digest against the original manifest. The downloaded ZIP includes both.
PLANES = {"background.yuv", "subject.yuv"}
MAX_WIRE = 610 * 1024
PRESET = scenes.change(dict(preset="video", enabled_groups=["render"], config_rev=0))


def render(shot="subject", start_x=256, end_x=1024):
    timeline = dict(media._timeline(shot), start_x=start_x, end_x=end_x)
    return plans.encode(media._timeline(shot, plans.encode(timeline)))


def _sha(value):
    require(isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value),
            "视频摘要无效")


def _chain(chain):
    exact(chain, "implementation tools versions")
    require(chain["implementation"] == "cpu-v1", "合成实现不匹配")
    for field in ("tools", "versions"):
        exact(chain[field], "ffmpeg ffprobe")
    for key in ("ffmpeg", "ffprobe"):
        _sha(chain["tools"][key])
        text(chain["versions"][key], 64)
    return chain


def parse(action, data):
    require(isinstance(data, bytes) and len(data) <= 4096, "镜头参数过大")
    if action == RENDER:
        item = media._timeline(None, data)
        require(data == plans.encode(item), "时间轴版本不符")
        return item
    require(action == VERIFY)
    item = media._json(data)
    exact(item, "ref delivery sha256 timeline toolchain")
    ref = item["ref"]
    exact(ref, "origin call_id run_id plan_id")
    identifier(ref["origin"])
    identifier(ref["call_id"], "call_")
    identifier(ref["run_id"], "run_")
    _sha(ref["plan_id"])
    exact(item["delivery"], "delivery_id manifest_digest")
    identifier(item["delivery"]["delivery_id"], "dlv_")
    _sha(item["delivery"]["manifest_digest"])
    _sha(item["sha256"])
    _chain(item["toolchain"])
    media._timeline(None, plans.encode(item["timeline"]))
    require(data == plans.encode(item), "复验引用格式不符")
    return item


def source(ref, delivery, files):
    """Do not send movie bytes back over SSH. Both devices already have the same delivery."""
    return plans.encode(dict(ref=ref, delivery=delivery, sha256=digest(files["preview.mp4"]),
                             timeline=media._json(files["timeline.json"]),
                             toolchain=_chain(media._json(files["toolchain.json"]))))


def _plan(action, item, tools):
    if action == RENDER:
        return dict(action=action, shot=item["shot"], scene=PRESET, tools=tools)
    return dict(action=action, source=item, tools=tools,
                inputs=[dict(name="preview.mp4", sha256=item["sha256"])])


def execute(store, plan, data, active):
    action = plan["action"]
    item = parse(action, data)
    local = _plan(action, item, media.tool_lock(action))
    if action == RENDER:
        inputs = media.source_files(item["shot"], data)
        _, files = media.execute(local, inputs, active)
    else:
        source_files = store.video_source(plan["origin"], data)
        _, files = media.execute(local, source_files, active, peer_source_tools=item["toolchain"])
    media.check_evidence(local, files)
    transport(action, files)
    return files


def transport(action, files):
    require(set(files) == media.OUTPUTS[action], "媒体交付不完整")
    parts = {k:v for k, v in files.items() if k not in PLANES}
    require(sum(map(len, parts.values())) <= MAX_WIRE, "样片超过当前跨机传输上限")
    return {k:encode(v) for k, v in parts.items()}


def unpack(plan, data, raw):
    action = plan["action"]
    item = parse(action, data)
    require(set(raw) == media.OUTPUTS[action] - PLANES, "跨设备媒体包不完整")
    require(sum(len(v) for v in raw.values() if isinstance(v, str)) <= 4 * (MAX_WIRE // 3 + 8),
            "收到的跨机交付过大")
    files = {k:decode(v, MAX_WIRE) for k, v in raw.items()}
    require(sum(map(len, files.values())) <= MAX_WIRE, "收到的跨机交付过大")
    if action == RENDER:
        require(files["timeline.json"] == data, "时间轴与原计划不一致")
        chain = _chain(media._json(files["toolchain.json"]))
        files.update(media.source_files(item["shot"], data))
    else:
        report = media._json(files["verification.json"])
        require(report.get("source_toolchain") == item["toolchain"]
                and report.get("timeline") == item["timeline"], "复验工具记录或镜头不匹配")
        _sha(report.get("replay_sha256"))
        chain = _chain(report.get("toolchain"))
    media.check_evidence(_plan(action, item, chain["tools"]), files)
    return files


def present(action, files):
    if action == RENDER:
        proof = media._json(files["evidence.json"])
        return dict(files={}, movie=True, proof=dict(sha256=proof["sha256"], samples=proof["samples"],
                    toolchain=media._json(files["toolchain.json"])))
    report = media._json(files["verification.json"])
    return dict(files={}, proof={k:report[k] for k in ("max_delta_px", "original_sha256", "replay_sha256",
                "toolchain", "source_toolchain", "samples", "pictures")})
