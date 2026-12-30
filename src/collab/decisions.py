"""按轮次投影业务裁决（review verdict）。

纯函数模块：只读入参字典，不做任何磁盘、网络或锁操作，也不修改入参。

- 新式 call：``message["call"]["plan"]`` 为字典；每轮 run 带
  ``run["delivery"] = {delivery_id, manifest_digest, files}``。
- 新式 review：review 块在 target_id / verdict / comment 之外，必须同时给出
  run_id、delivery_id、manifest_digest 三个定位字段，把裁决钉到某一轮的某份交付。
- 查收确认（ack，run["acked_at"]）与业务裁决互不推导：已查收不等于验收，
  旧式 accepted_run_ids 也不参与本模块的投影。
- 磁盘上的交付文件、审批、证据核验以及“拒绝二次终态裁决”的幂等由调用方负责。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from collab import projects

# 与 schema.RUN_ID_RE 保持一致；这里不 import schema，避免 schema 集成本模块时循环导入。
RUN_ID_RE = re.compile(r"^run_[A-Za-z0-9_-]{8,64}$")
# 交付 id：固定前缀 dlv_ + 32 位小写十六进制。
DELIVERY_ID_RE = re.compile(r"^dlv_[0-9a-f]{32}$")
# 交付清单摘要：64 位小写十六进制（sha256）。
MANIFEST_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
# 与 schema.VERDICTS 保持一致。
VERDICTS = ("accept", "revise", "reject")
# review 块里把裁决钉到具体交付的三个定位字段，顺序即返回字典的键顺序。
REFERENCE_FIELDS = ("run_id", "delivery_id", "manifest_digest")

_PATTERNS = {
    "run_id": RUN_ID_RE,
    "delivery_id": DELIVERY_ID_RE,
    "manifest_digest": MANIFEST_DIGEST_RE,
}

RunKey = Tuple[str, str]


def _check_field(name: str, value: Any) -> str:
    """严格校验单个定位字段：必须是字符串且整串匹配，不做 strip 或大小写归一。"""
    if not isinstance(value, str) or not _PATTERNS[name].fullmatch(value):
        raise ValueError(f"review.{name} 格式无效")
    return value


def reference(raw_review: dict) -> dict:
    """提取并校验 review 块的交付定位。

    三个定位字段都不存在（键缺失或值为 None）时视为 v0.2 旧式评价，返回 {}；
    只要出现任意一个，就必须三项齐全且格式合法，否则抛 ValueError。
    返回值只含 run_id / delivery_id / manifest_digest 三个键。
    """
    if not isinstance(raw_review, dict):
        raise ValueError("review 必须是对象")
    present = [name for name in REFERENCE_FIELDS if raw_review.get(name) is not None]
    if not present:
        return {}
    missing = [name for name in REFERENCE_FIELDS if name not in present]
    if missing:
        raise ValueError("review 交付定位缺少字段：" + "、".join(missing))
    return {name: _check_field(name, raw_review[name]) for name in REFERENCE_FIELDS}


def _require_party(message: dict, key: str, label: str) -> str:
    value = message.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label}.{key} 无效")
    return value


def _check_delivery(run: dict, ref: dict) -> None:
    """核对该轮交付记录完整，且与 review 引用的交付逐字段一致。"""
    delivery = run.get("delivery")
    if not isinstance(delivery, dict):
        raise ValueError("目标轮次没有交付记录")
    for name in ("delivery_id", "manifest_digest"):
        value = delivery.get(name)
        if not isinstance(value, str) or not _PATTERNS[name].fullmatch(value):
            raise ValueError(f"目标轮次 delivery.{name} 无效")
        if value != ref[name]:
            raise ValueError(f"review.{name} 与目标轮次交付不一致")
    if not isinstance(delivery.get("files"), list):
        raise ValueError("目标轮次 delivery.files 必须是列表")


def resolve(call: dict, review_message: dict) -> dict:
    """校验一条新式 review 对某个新式 call 的裁决资格，返回被裁决的那一轮 run。

    校验：review 由原发起人发给原接收方、同项目、target_id 指向该 call、
    verdict 合法、run_id 唯一命中、该轮 managed 且 status=done、交付完整且与
    delivery_id / manifest_digest 一致。不检查 ack、磁盘、审批与证据。
    任一不满足抛 ValueError。返回的是 call["runs"] 里的原对象，调用方不应原地修改。
    """
    if not isinstance(call, dict) or call.get("kind") != "call":
        raise ValueError("目标不是 call")
    call_id = call.get("id")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("call.id 无效")
    call_block = call.get("call")
    if not isinstance(call_block, dict) or not isinstance(call_block.get("plan"), dict):
        raise ValueError("目标不是新式 call（缺少 call.plan）")

    if not isinstance(review_message, dict) or review_message.get("kind") != "review":
        raise ValueError("不是 review 留言")
    review_id = review_message.get("id")
    if not isinstance(review_id, str) or not review_id:
        raise ValueError("review.id 无效")
    block = review_message.get("review")
    if not isinstance(block, dict):
        raise ValueError("review 块无效")
    ref = reference(block)
    if not ref:
        raise ValueError("旧式 review 没有交付定位，不能按轮次裁决")
    if block.get("target_id") != call_id:
        raise ValueError("review.target_id 与 call 不一致")
    if block.get("verdict") not in VERDICTS:
        raise ValueError("review.verdict 无效")

    # 只有原发起人发给原接收方的评价才有裁决权；第三方或接收方自评一律无效。
    if _require_party(review_message, "from", "review") != _require_party(call, "from", "call"):
        raise ValueError("只有 call 的发起人可以裁决")
    if _require_party(review_message, "to", "review") != _require_party(call, "to", "call"):
        raise ValueError("review 必须发给 call 的接收方")
    if projects.project_of(review_message) != projects.project_of(call):
        raise ValueError("review 与 call 不在同一项目")

    raw_runs = call.get("runs")
    runs = raw_runs if isinstance(raw_runs, list) else []
    matched = [run for run in runs if isinstance(run, dict) and run.get("run_id") == ref["run_id"]]
    if not matched:
        raise ValueError("review.run_id 不属于该 call")
    if len(matched) > 1:
        raise ValueError("call 中 run_id 重复，无法确定目标轮次")
    run = matched[0]
    if run.get("managed") is not True:
        raise ValueError("目标轮次不是受管轮次")
    if run.get("status") != "done":
        raise ValueError("目标轮次未成功完成（status 必须是 done）")
    _check_delivery(run, ref)
    return run


def _parse_created_at(value: Any) -> Optional[datetime]:
    """解析带时区的 ISO 时间；无时区或无法解析返回 None，避免跨时区按字符串比较。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _index_calls(messages: List[Any]) -> Dict[str, dict]:
    """按 id 收集 call；同一 id 出现内容不同的多份时视为歧义，整组丢弃。"""
    calls: Dict[str, dict] = {}
    ambiguous = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("kind") != "call":
            continue
        call_id = message.get("id")
        if not isinstance(call_id, str) or not call_id or call_id in ambiguous:
            continue
        previous = calls.get(call_id)
        if previous is None:
            calls[call_id] = message
        elif previous != message:
            ambiguous.add(call_id)
            del calls[call_id]
    return calls


def by_run(messages: Iterable[Any]) -> Dict[RunKey, dict]:
    """把历史留言投影成 {(call_id, run_id): 裁决该轮的 review 留言}。

    只纳入 resolve 通过的新式 review；旧式、缺参、错配、无权限、无法解析
    created_at 的评价一律忽略。按 created_at 的真实时间稳定排序，同一时刻保持
    输入顺序；同一轮出现多条有效裁决时以最早一条为准，后到的不能覆盖。
    返回字典按裁决时间顺序插入，值为输入中的原 review 对象。
    """
    rows = list(messages)
    calls = _index_calls(rows)
    candidates: List[Tuple[datetime, int, str, dict]] = []
    for index, message in enumerate(rows):
        if not isinstance(message, dict) or message.get("kind") != "review":
            continue
        block = message.get("review")
        target_id = block.get("target_id") if isinstance(block, dict) else None
        call = calls.get(target_id) if isinstance(target_id, str) else None
        if call is None:
            continue
        created = _parse_created_at(message.get("created_at"))
        if created is None:
            continue
        try:
            run = resolve(call, message)
        except ValueError:
            continue
        candidates.append((created, index, run["run_id"], message))

    candidates.sort(key=lambda row: (row[0], row[1]))
    decided: Dict[RunKey, dict] = {}
    seen_review_ids = set()
    for _created, _index, run_id, message in candidates:
        key = (message["review"]["target_id"], run_id)
        # 同一条 review 被重复传入时只算一次。
        if key in decided or message["id"] in seen_review_ids:
            continue
        seen_review_ids.add(message["id"])
        decided[key] = message
    return decided
