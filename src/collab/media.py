"""CPU 基准镜头 v1。只接受声明式时间轴，不解释路径、自由命令或滤镜。"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import zlib
from fractions import Fraction

from collab import deliveries, plans, scenes
from collab.media_tools import check_available, invoke, tool_lock

WIDTH, HEIGHT, WORLD, SIZE = 1280, 720, 2048, 112
FPS, COUNT, HOLD = 24, 120, 12
SAMPLES = (0, 11, 12, 59, 107, 108, 119)
SOURCE_NAMES = {"timeline.json", "background.yuv", "subject.yuv"}
OUTPUTS = {
    "media.probe": {"probe.json"},
    "video.render": SOURCE_NAMES | {"preview.mp4", "preset.json", "toolchain.json", "evidence.json", "replay.md"},
    "video.verify": {"verification.json"},
}
FRAME_FORMAT = {"width": WIDTH, "height": HEIGHT, "fps": FPS, "frames": COUNT, "audio": False,
                "hold_frames": HOLD, "pixel_format": "yuv420p"}
_README = """# 本机复验

用 Collab 的视频项目新建独立复验单。导入包含 manifest.json 的完整 delivery 目录。
核对计划并运行，在 verification.json 中查看全部 120 帧、时间戳和两条运动轨迹。
完整播放 preview.mp4 后，单独确认是否达到预期。验收只针对本轮清单。

timeline.json 为可编辑时间轴。shot 为 subject（固定镜头）或 camera（平移镜头）。
起点和终点可在像素 256 到 1024 之间调整。修改后以新时间轴另建合成单。
两张原图为 8 位平面 YUV420，背景 2048 × 720，主体 112 × 112，均无文件头。
"""


def _json(data: bytes) -> dict:
    try:
        result = json.loads(data, object_pairs_hook=deliveries._unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("无法读取受管 JSON 文件") from None
    if not isinstance(result, dict):
        raise ValueError("受管 JSON 必须是对象")
    return result


def _timeline(shot: str | None, file: bytes | None = None) -> dict:
    obj = {"version": 1, "shot": "subject" if shot is None else shot, "start_x": 256, "end_x": 1024, **FRAME_FORMAT}
    if file is not None:
        if len(file) > 8192:
            raise ValueError("时间轴过大")
        parsed = _json(file)
        obj.update({k: parsed.get(k) for k in ("shot", "start_x", "end_x")})
        if plans.encode(obj) != plans.encode(parsed) or (shot is not None and shot != obj["shot"]):
            raise ValueError("时间轴与镜头或基准规格不一致")
    if obj["shot"] not in ("subject", "camera"):
        raise ValueError("请选择固定机位主体运动或镜头平移")
    left, right = obj["start_x"], obj["end_x"]
    if any(type(n) is not int or n % 2 for n in (left, right)) or not (256 <= left < right <= 1024):
        raise ValueError("横移起止点必须是 256 到 1024 内递增的偶数")
    return obj


def _background() -> bytes:
    # 深蓝网格、水平轨道和可独立追踪的白色定位条。只使用整数，避免环境差异。
    pixels = bytearray()
    for y in range(HEIGHT):
        v = 31 + min(y, HEIGHT-y) * 14 // 360
        row = bytearray([v]) * WORLD
        row[::64] = bytes([v + 7]) * (WORLD // 64)
        if y % 64 == 0:
            row[:] = bytes([v + 7]) * WORLD
        if y in (136, 137, 498, 499):
            row[:] = bytes([75]) * WORLD
        if 488 <= y <= 508:
            step = 128 if y < 493 or y > 503 else 32
            row[::step] = bytes([140]) * (WORLD // step)
        if 118 <= y < 154:
            row[WORLD//2-5:WORLD//2+5] = bytes([220]) * 10
        pixels.extend(row)
    for value in (148, 117):
        pixels.extend(bytes([value]) * (WORLD*HEIGHT//4))
    return bytes(pixels)


def source_files(shot: str | None, timeline: bytes | None) -> dict[str, bytes]:
    spec = _timeline(shot, timeline)
    # 明亮的琥珀色块。固定图形便于把真实解码像素与时间轴逐帧比对。
    subject = bytes([207]) * SIZE**2 + bytes([46]) * (SIZE**2//4) + bytes([150]) * (SIZE**2//4)
    return {"timeline.json": plans.encode(spec), "background.yuv": _background(), "subject.yuv": subject}


def validate_package(files: dict[str, bytes]) -> dict:
    if set(files) != OUTPUTS["video.render"]:
        missing = sorted(OUTPUTS["video.render"] - set(files))
        raise ValueError("成片包缺件或文件未登记：" + "、".join(missing))
    if any(files[name] != data for name, data in source_files(None, files["timeline.json"]).items()):
        raise ValueError("原图与锁定的基准素材不一致")
    if any(len(files[name]) > limit for name, limit in (
            ("preset.json", 8192), ("toolchain.json", 8192), ("evidence.json", 256*1024), ("replay.md", 16384))):
        raise ValueError("基准片的预设或证据超出大小限制")
    preset = scenes.checked(_json(files["preset.json"]))
    if preset["preset_version"] != 1 or "render" not in preset["enabled_groups"]:
        raise ValueError("缺少受支持的预设版本")
    if not files["preview.mp4"] or len(files["preview.mp4"]) > 8 * 1024**2:
        raise ValueError("基准成片为空或超出限制")
    return _json(files["timeline.json"])


def _position(spec: dict, frame: int) -> tuple[int, int]:
    progress = min(COUNT - 2*HOLD, max(0, frame - HOLD + 1))
    distance = (spec["end_x"] - spec["start_x"]) * progress
    x = spec["start_x"] + 2 * round(distance / (2 * (COUNT - 2*HOLD)))
    return x, x if spec["shot"] == "camera" else WIDTH // 2


def _frames(files: dict[str, bytes], spec: dict):
    background = memoryview(files["background.yuv"])
    subject = memoryview(files["subject.yuv"])
    for frame in range(COUNT):
        x, marker = _position(spec, frame)
        # camera 时主体在世界坐标 1024 固定；移动裁剪窗口，所有图层一起平移。
        scroll = WORLD // 2 - marker
        world_x = WORLD // 2 if spec["shot"] == "camera" else x + scroll
        planes = []
        src_offset = sprite_offset = 0
        for scale in (1, 2, 2):
            w, h = WIDTH // scale, HEIGHT // scale
            stride, size = WORLD // scale, SIZE // scale
            left = src_offset + scroll // scale
            crop = bytearray().join(background[i:i+w] for i in range(left, left+h*stride, stride))
            x0 = (world_x - scroll - SIZE//2) // scale
            y0 = (HEIGHT//2 - SIZE//2) // scale
            for row in range(size):
                start = (y0+row)*w + x0
                src = sprite_offset + row*size
                crop[start:start+size] = subject[src:src+size]
            planes.append(crop)
            src_offset += h*stride
            sprite_offset += size*size
        yield b"".join(planes)


def _encode(plan: dict, files: dict, spec: dict, active) -> bytes:
    args = ["-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-protocol_whitelist", "pipe",
            "-f", "rawvideo", "-pixel_format", "yuv420p", "-video_size", "1280x720", "-framerate", "24",
            "-threads", "1", "-i", "pipe:0", "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1",
            "-c:v", "libx264", "-threads", "1", "-g", "24", "-bf", "0", "-crf", "15", "-preset", "veryfast",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
    return invoke(plan, "ffmpeg", args, _frames(files, spec), 8 * 1024**2, active)


def _probe(plan: dict, movie: bytes, active, *, timing: bool = False) -> dict:
    entries = "stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt,duration"
    args = ["-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "pipe", "-threads", "1",
            "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"]
    if timing:
        entries += ":frame=best_effort_timestamp_time"
        args += ["-show_frames"]
    args += ["-show_entries", entries, "-of", "json", "pipe:0"]
    data = _json(invoke(plan, "ffprobe", args, [movie], 262144, active))
    streams = data.get("streams")
    if not isinstance(streams, list) or not streams or len(streams) > 32:
        raise ValueError("未识别到有效的 MP4 流")
    if not any(isinstance(s, dict) and s.get("codec_type") == "video" for s in streams):
        raise ValueError("输入不含视频流")
    return data


def _timing(data: dict) -> list[int]:
    video = data["streams"][0]
    if (len(data["streams"]) != 1 or video.get("codec_type") != "video" or video.get("codec_name") != "h264"
            or video.get("width") != WIDTH or video.get("height") != HEIGHT or video.get("pix_fmt") != "yuv420p"
            or video.get("avg_frame_rate") != "24/1" or video.get("duration") not in (None, "5.000000")):
        raise ValueError("成片必须是 5 秒、720p、24 fps、无音轨的 H.264 视频")
    frames = data.get("frames")
    if not isinstance(frames, list) or len(frames) != COUNT:
        raise ValueError("成片未完整解码到 120 帧")
    result = []
    for i, frame in enumerate(frames):
        try:
            value = round(Fraction(frame["best_effort_timestamp_time"]) * 1000000)
        except (TypeError, KeyError, ValueError, ZeroDivisionError):
            raise ValueError(f"第 {i} 帧缺少时间戳") from None
        if abs(value - round(i * 1000000 / FPS)) > 1:
            raise ValueError(f"第 {i} 帧时间戳不连续")
        result.append(value)
    return result


def _center(row: bytes, size: int, frame: int) -> float:
    hits = [n for n, y in enumerate(row) if y >= 165]
    if abs(len(hits) - size) > 2 or hits[-1] - hits[0] + 1 != len(hits):
        raise ValueError(f"第 {frame} 帧缺少完整的定位图形")
    return (hits[0] + hits[-1] + 1) / 2


def _measure(plan: dict, movie: bytes, spec: dict, active) -> list[dict]:
    pts = _timing(_probe(plan, movie, active, timing=True))
    # 完整解码。仅缩减纵向采样，保持水平方向逐像素测量精度。
    args = ["-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864", "-protocol_whitelist", "pipe",
            "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-threads", "1", "-i", "pipe:0",
            "-map", "0:v:0", "-an", "-sn", "-dn", "-filter_threads", "1", "-threads", "1",
            "-vf", "extractplanes=y,scale=1280:45:flags=neighbor", "-fps_mode", "passthrough",
            "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    stride = WIDTH * 45
    raw = invoke(plan, "ffmpeg", args, [movie], stride * COUNT, active)
    if len(raw) != stride * COUNT:
        raise ValueError("视频解码不完整")
    rows = []
    for i, timestamp in enumerate(pts):
        offset = i * stride
        x = _center(raw[offset+22*WIDTH:offset+23*WIDTH], SIZE, i)
        marker = _center(raw[offset+8*WIDTH:offset+9*WIDTH], 10, i)
        rows.append({"frame": i, "pts_us": timestamp, "subject_x": x, "landmark_x": marker})
    _check_track(rows, spec)
    return rows


_THUMB_WIDTH, _THUMB_HEIGHT = 320, 180
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


_PNG_HEADER = _PNG_MAGIC + _chunk(b"IHDR", struct.pack(">IIBBBBB", _THUMB_WIDTH, _THUMB_HEIGHT, 8, 2, 0, 0, 0))


def _sample_images(plan: dict, movie: bytes, active) -> list[str]:
    """从已解码的两个片源各取七帧，仅将小尺寸 RGB 截图随验证报告交付。"""
    selection = "+".join(f"eq(n\\,{i})" for i in SAMPLES)
    args = ["-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864", "-protocol_whitelist", "pipe",
            "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-threads", "1", "-i", "pipe:0",
            "-map", "0:v:0", "-an", "-sn", "-dn", "-filter_threads", "1", "-threads", "1",
            "-vf", f"select={selection},scale={_THUMB_WIDTH}:{_THUMB_HEIGHT}:flags=area",
            "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    width = _THUMB_WIDTH * 3
    stride = width * _THUMB_HEIGHT
    size = stride * len(SAMPLES)
    raw = invoke(plan, "ffmpeg", args, [movie], size, active)
    if len(raw) != size:
        raise ValueError("无法取得全部同帧截图")
    images = []
    for start in range(0, size, stride):
        pixels = b"".join(b"\0" + raw[j:j + width] for j in range(start, start + stride, width))
        png = _PNG_HEADER + _chunk(b"IDAT", zlib.compress(pixels)) + _chunk(b"IEND", b"")
        images.append(base64.b64encode(png).decode("ascii"))
    return images


def _check_images(pairs) -> None:
    if not isinstance(pairs, list) or len(pairs) != len(SAMPLES):
        raise ValueError("缺少原片与复建片同帧对照")
    for pair, n in zip(pairs, SAMPLES):
        if not isinstance(pair, dict) or pair.get("frame") != n:
            raise ValueError(f"第 {n} 帧对照缺失")
        for key in ("original", "rebuilt"):
            image = pair.get(key)
            if not isinstance(image, str) or not 0 < len(image) <= 240000:
                raise ValueError(f"第 {n} 帧对照无效")
            try:
                png = base64.b64decode(image, validate=True)
            except ValueError:
                raise ValueError(f"第 {n} 帧对照无效") from None
            if (not png.startswith(_PNG_HEADER) or
                    png != _PNG_HEADER + _chunk(b"IDAT", png[len(_PNG_HEADER)+8:-16]) + _chunk(b"IEND", b"")):
                raise ValueError(f"第 {n} 帧对照损坏")


def _check_track(rows: list, spec: dict) -> None:
    if not isinstance(rows, list) or len(rows) != COUNT:
        raise ValueError("缺少逐帧证据")
    for i, row in enumerate(rows):
        if (not isinstance(row, dict) or row.get("frame") != i or type(row.get("pts_us")) is not int
                or abs(row["pts_us"] - round(i*1000000/FPS)) > 1):
            raise ValueError(f"第 {i} 帧时间戳证据缺失")
        for key, expected in zip(("subject_x", "landmark_x"), _position(spec, i)):
            actual = row.get(key)
            if type(actual) not in (int, float) or not abs(actual - expected) <= 2:
                raise ValueError(f"第 {i} 帧 {key} 位置超差")
            if i:
                delta = actual - rows[i-1][key]
                fixed = i < HOLD or i >= COUNT-HOLD or (spec["shot"] == "subject" and key == "landmark_x")
                if (fixed and abs(delta) > 1) or (not fixed and delta < 0):
                    raise ValueError(f"第 {i} 帧停留或方向错误")


def _comparison(rows: list, rebuilt: list) -> dict:
    diffs = []
    for row, replay in zip(rows, rebuilt):
        delta = max(abs(row[k]-replay[k]) for k in ("subject_x", "landmark_x"))
        if delta > 2 or row["pts_us"] != replay["pts_us"]:
            raise ValueError(f"复建第 {row['frame']} 帧与原片不一致")
        diffs.append(delta)
    return {"max_delta_px": max(diffs), "samples": [
        {"frame": i, "original": rows[i], "rebuilt": rebuilt[i], "delta_px": diffs[i]} for i in SAMPLES
    ]}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _toolchain(plan: dict) -> dict:
    return {"implementation": "cpu-v1", "versions": check_available(plan["action"]), "tools": plan["tools"]}


def execute(plan: dict, inputs: dict[str, bytes], active, *, peer_source_tools=None) -> tuple[str, dict[str, bytes]]:
    action = plan["action"]
    if action not in OUTPUTS:
        raise ValueError("受限执行器没有此动作")
    if action == "media.probe":
        movie = inputs["preview.mp4"]
        data = _probe(plan, movie, active)
        streams = [{k: v for k, v in stream.items() if k in {
            "codec_name", "codec_type", "width", "height", "duration", "avg_frame_rate"
        }} for stream in data["streams"]]
        video = next(s for s in streams if s.get("codec_type") == "video")
        report = {"streams": streams, "sha256": _sha(movie), "toolchain": _toolchain(plan)}
        return (f"视频参数 · {video.get('codec_name')} · {video.get('width')} × {video.get('height')}"
                f" · {video.get('avg_frame_rate')} fps"), {"probe.json": plans.encode(report)}
    if action == "video.render":
        spec = _timeline(plan["shot"], inputs.get("timeline.json"))
        if inputs != source_files(plan["shot"], inputs["timeline.json"]):
            raise ValueError("源素材与时间轴不匹配")
        toolchain = _toolchain(plan)
        movie = _encode(plan, inputs, spec, active)
        rows = _measure(plan, movie, spec, active)
        data = {"format": FRAME_FORMAT, "timeline": spec, "sha256": _sha(movie), "frames": rows,
                "samples": [rows[i] for i in SAMPLES]}
        files = {**inputs, "preview.mp4": movie, "preset.json": plans.encode(plan["scene"]),
                 "toolchain.json": plans.encode(toolchain), "evidence.json": plans.encode(data),
                 "replay.md": _README.encode()}
        return "样片已交付 · 5 秒 / 720p / 24 fps · 120 帧解码完成，待独立复验和播放核对", files
    spec = validate_package(inputs)
    toolchain = _toolchain(plan)
    locked = _json(inputs["toolchain.json"])
    # Local replays still require identical tools. For an explicit peer replay we lock
    # the producer and the verifier independently. The original package remains immutable.
    if peer_source_tools is not None:
        if locked != peer_source_tools or locked.get("implementation") != "cpu-v1":
            raise ValueError("原片工具记录与跨机授权不符")
    elif locked != toolchain:
        raise ValueError("缺少原片锁定的编码环境，不能替换实现复验")
    original = _measure(plan, inputs["preview.mp4"], spec, active)
    submitted = _json(inputs["evidence.json"])
    if (submitted.get("frames") != original or submitted.get("timeline") != spec
            or submitted.get("format") != FRAME_FORMAT or submitted.get("sha256") != _sha(inputs["preview.mp4"])
            or submitted.get("samples") != [original[i] for i in SAMPLES]):
        raise ValueError("重新解码的成片与原始逐帧记录不符")
    # 重新从受管输入生成，不访问原工单目录。临时片只在管道和内存中存在。
    replay = _encode(plan, inputs, spec, active)
    rebuilt = _measure(plan, replay, spec, active)
    comparison = _comparison(original, rebuilt)
    pictures = [{"frame": i, "original": a, "rebuilt": b}
                for i, a, b in zip(SAMPLES, _sample_images(plan, inputs["preview.mp4"], active),
                                   _sample_images(plan, replay, active))]
    report = {"source": plan["source"], "timeline": spec, "format": FRAME_FORMAT, "toolchain": toolchain,
              "pictures": pictures,
              "original_sha256": _sha(inputs["preview.mp4"]), "replay_sha256": _sha(replay),
              "original_frames": original, "rebuilt_frames": rebuilt, **comparison}
    if peer_source_tools is not None:
        report["source_toolchain"] = locked
    return (f"独立复验完成 · 120 帧及 7 个对照点 · 最大位置偏差 {comparison['max_delta_px']:g} px"
            " · 播放判断另行确认"), {"verification.json": plans.encode(report)}


def check_evidence(plan: dict, files: dict[str, bytes]) -> None:
    action = plan.get("action")
    if action not in OUTPUTS or set(files) != OUTPUTS[action]:
        raise ValueError("缺少此动作必需的交付证据")
    if action == "media.probe":
        data = _json(files["probe.json"])
        if not data.get("streams") or data.get("sha256") != plan["inputs"][0]["sha256"]:
            raise ValueError("参数报告与输入不一致")
        chain = data.get("toolchain")
    elif action == "video.render":
        spec = validate_package(files)
        data = _json(files["evidence.json"])
        rows = data.get("frames")
        _check_track(rows, spec)
        if (data.get("sha256") != _sha(files["preview.mp4"]) or spec != data.get("timeline")
                or data.get("format") != FRAME_FORMAT or data.get("samples") != [rows[i] for i in SAMPLES]
                or spec["shot"] != plan["shot"] or _json(files["preset.json"]) != plan["scene"]):
            raise ValueError("成片与逐帧证据不一致")
        chain = _json(files["toolchain.json"])
    else:
        data = _json(files["verification.json"])
        _check_images(data.get("pictures"))
        spec = _timeline(None, plans.encode(data.get("timeline")))
        original, rebuilt = data.get("original_frames"), data.get("rebuilt_frames")
        _check_track(original, spec)
        _check_track(rebuilt, spec)
        compared = _comparison(original, rebuilt)
        hashes = {row["name"]: row["sha256"] for row in plan["inputs"]}
        if (data.get("source") != plan["source"] or data.get("format") != FRAME_FORMAT
                or data.get("original_sha256") != hashes.get("preview.mp4") or not data.get("replay_sha256")
                or any(data.get(k) != v for k, v in compared.items())):
            raise ValueError("复验报告与原交付不一致")
        chain = data.get("toolchain")
    if not isinstance(chain, dict) or chain.get("tools") != plan["tools"] or not chain.get("versions"):
        raise ValueError("工具版本与计划不一致")
