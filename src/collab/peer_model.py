"""Small, immutable peer jobs. Only fixed operations and fixed-size byte payloads cross the link."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import unicodedata
from typing import Any

from collab import deliveries

FILE = "file.inspect"
CURSOR = "cursor.ask"
ACTORS = {FILE: "file-check", CURSOR: "cursor-cli"}
MAX_INPUT = 512 * 1024
MAX_OUTPUT = 32 * 1024
TERMINAL = {"done", "cancelled", "failed", "uncertain"}
VERDICTS = ("accept", "revise", "reject")


def require(condition, message="跨设备记录不符合约定") -> None:
    if not condition:
        raise ValueError(message)


def exact(obj: Any, keys: str) -> None:
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), "字段不完整或含未授权字段")


def text(value, maximum=80, *, empty=False):
    require(isinstance(value, str) and (empty or value.strip()) and len(value) <= maximum
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value),
            "文字为空、过长或含控制字符")
    return value


def identifier(value, prefix="node_"):
    require(isinstance(value, str) and re.fullmatch(prefix + r"[0-9a-f]{32}", value), "标识无效")
    return value


def pack(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return base64.b64encode(data).decode("ascii")


def decode(value, limit=MAX_INPUT):
    require(isinstance(value, str) and len(value) <= 4 * ((limit+2)//3), "数据过大")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        raise ValueError("文件编码无效") from None
    require(len(raw) <= limit and encode(raw) == value, "附件大小或编码不符")
    return raw


def make_plan(uid, origin, target, subject, action, data, call=None):
    require(isinstance(action, str) and action in ACTORS, "未开放此动作")
    require(isinstance(data, bytes) and len(data) <= MAX_INPUT, "附件上限 512 KiB")
    require(action == FILE or not data, "只读样题不接受文件和提示词")
    return dict(project_uid=uid, origin=origin, target=target, agent=ACTORS[action],
                action=action, version=1, subject=text(subject).strip(),
                call_id=call or "call_" + secrets.token_hex(16), run_id="run_" + secrets.token_hex(16),
                size=len(data), sha256=digest(data))


def check_plan(plan, uid, origin, target, allowed, data):
    exact(plan, "project_uid origin target agent action version subject call_id run_id size sha256")
    action = plan["action"]
    require(isinstance(action, str) and action in ACTORS and action in allowed, "设备未授权此动作")
    require(plan["project_uid"] == uid and plan["origin"] == origin and plan["target"] == target
            and plan["agent"] == ACTORS[action] and type(plan["version"]) is int and plan["version"] == 1,
            "项目、身份、执行器或版本不符")
    identifier(plan["call_id"], "call_")
    identifier(plan["run_id"], "run_")
    require(text(plan["subject"]) == plan["subject"].strip(), "标题无效")
    require(isinstance(data, bytes) and (action == FILE or not data)
            and type(plan["size"]) is int and len(data) == plan["size"] <= MAX_INPUT
            and digest(data) == plan["sha256"], "输入大小或摘要不符")


def reference(plan):
    return {**{k: plan[k] for k in ("origin", "call_id", "run_id")},
            "plan_id": digest(pack(plan).encode())}


def challenge(plan):
    """The model never sees a sender-controlled free-text field or local file."""
    import random
    rng = random.Random(reference(plan)["plan_id"])
    a, b, c = (rng.randint(10, 99) for _ in range(3))
    prompt = (f"Read-only arithmetic check. Do not use tools, files, shell, web, or MCP. "
              f"Given three synthetic counts {a}, {b}, {c}, reply with their sum as digits only.")
    return prompt, str(a+b+c)


def cursor_files(plan, answer):
    prompt, expected = challenge(plan)
    require(answer == expected, "Cursor 返回结果未通过只读样题校验")
    return {"answer.txt": (answer+"\n").encode(),
            "proof.json": (pack(dict(mode="ask", agent="cursor-cli", question=prompt, answer=answer))+"\n").encode()}


def make_result(plan, files):
    items = deliveries._normalize_files(files)
    m = dict(version=1, project_id=plan["project_uid"], call_id=plan["call_id"], run_id=plan["run_id"],
             plan_id=reference(plan)["plan_id"], delivery_id="dlv_" + secrets.token_hex(16),
             files=deliveries._file_entries(items))
    m["manifest_digest"] = deliveries._manifest_digest(m)
    return {"manifest": m, "files": {k: encode(v) for k, v in items}}


def verify_result(plan, data, result):
    """Check the original plan, each byte and the action-specific evidence, also on pickup/review."""
    exact(result, "manifest files")
    m = deliveries._validate_manifest(result["manifest"], project_id=plan["project_uid"],
                                      call_id=plan["call_id"], run_id=plan["run_id"])
    require(m["plan_id"] == reference(plan)["plan_id"] and isinstance(result["files"], dict)
            and len(result["files"]) == 2, "交付未绑定本轮计划")
    files = {k: decode(v, MAX_OUTPUT) for k, v in result["files"].items()}
    require(sum(map(len, files.values())) <= MAX_OUTPUT and
            deliveries._file_entries(deliveries._normalize_files(files)) == m["files"], "文件清单校验不通过")
    if plan["action"] == FILE:
        from collab.peer_actions import verify_inspection
        verify_inspection(data, files)
    else:
        require(files == cursor_files(plan, challenge(plan)[1]), "只读答案不匹配")
    return files


def receipt(result):
    return {key: result["manifest"][key] for key in ("delivery_id", "manifest_digest")}


def checked_review(value):
    exact(value, "verdict comment")
    require(value["verdict"] in VERDICTS, "裁决无效")
    text(value["comment"], 500, empty=value["verdict"] == "accept")
    return value
