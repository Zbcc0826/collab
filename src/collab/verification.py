"""Offline evidence verification. Card text, traces and recorded commands are data only."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import struct
import sys
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
_SHA = r"[0-9a-f]{64}"
_PRIVATE = re.compile(
    r"(?:^|[\s'\"=(\[:])(?:[a-z]:[\\/]|~/|file:)|/(?:Users|Volumes|home|private|tmp|root|var|mnt|run|etc)/"
    r"|(?:^|[\s/\\])\.(?:env|ssh|aws|codex|collab|git)(?=[_./\\\s]|$)"
    r"|-----BEGIN [\w ]*PRIVATE KEY|(?:bearer\s+|gh[pousr]_|github_pat_|\bsk-)[\w.-]{12,}"
    r"|(?:password|authorization|api[_-]?key|(?:access[_-]?)?token|secret|cookie)\s*['\"]?\s*[:=]",
    re.I,
)
_BAD_LINE = re.compile(
    r"(?im)^[ \t]*(?:(?:webkit|chromium|firefox|node)[ \t]+)?"
    r"(?:FAIL(?:ED|URE)?|ERROR|SKIP(?:PED)?|NOT RUN|UNTESTED|BLOCKED|DENIED|CONFLICT|"
    r"LOGGED OUT|LOGOUT|OFFLINE|PERMISSION DENIED|Traceback|PAGEERR|panic|失败|未测|跳过|未验证|拒绝|冲突|已退出登录)"
    r"(?:\b|[:：])"
    r"|\.\.\. (?:FAIL|ERROR|skipped|expected failure|unexpected success)\b|^OK \("
)
_MAX_JSON = 256 * 1024
_MAX_TRACE = 1024 * 1024
_MAX_HISTORY = 4 * 1024 * 1024


class Invalid(ValueError):
    """The supplied material cannot establish a passing result."""


def _require(condition, reason):
    if not condition:
        raise Invalid(reason)


def _obj(value, keys):
    _require(type(value) is dict and value.keys() == set(keys.split()), "字段缺失、多余或格式不符")


def _items(value, limit=32):
    _require(type(value) is list and 0 < len(value) <= limit, "列表为空或超限")
    return value


def _number(value, low=1, high=2**63 - 1):
    _require(type(value) is int and low <= value <= high, "无效整数或时间范围")
    return value


def _text(value, limit=512):
    _require(type(value) is str and value.strip() and len(value) <= limit and
             value.isprintable() and not _PRIVATE.search(value), "文本为空、过长或含敏感信息")
    return value


def _match(value, pattern=_ID):
    _require(type(value) is str and re.fullmatch(pattern, value), "标识或格式不合法")
    return value


def _decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        _require(len(obj) == len(pairs), "JSON 键重复")
        return obj

    def invalid_number(_):
        raise Invalid("JSON 数值不合法")

    def integer(value):
        return int(value) if len(value) <= 19 else invalid_number(value)

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                          parse_int=integer, parse_constant=invalid_number, parse_float=invalid_number)
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise Invalid("JSON 无效或存在重复键") from None


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _file(root, parts, *, append=False):
    """Open only regular, single-link files. Pin every parent directory before descent."""
    path = Path(root)
    folder = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    parent = fd = None
    try:
        parent = os.open(path.anchor or ".", folder)
        for name in path.parts[int(path.is_absolute()):] + tuple(parts[:-1]):
            _require(name not in ("", ".", "..") and "/" not in name, "路径越界")
            child = os.open(name, folder, dir_fd=parent)
            os.close(parent)
            parent = child
        if append:
            # Lock before the very first create. Concurrent APFS openat(O_CREAT) can return ENOENT.
            fcntl.flock(parent, fcntl.LOCK_EX)
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if append else os.O_RDONLY
        fd = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "必须使用无链接的普通文件")
        yield fd
    except (OSError, UnicodeError):
        raise Invalid("文件不可用、路径不安全或读写失败") from None
    finally:
        if fd is not None:
            os.close(fd)
        if parent is not None:
            os.close(parent)


def _bytes(fd, limit):
    before = os.fstat(fd)
    _require(before.st_size <= limit, "文件超限")
    data = bytearray()
    while len(data) <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    after = os.fstat(fd)
    _require(len(data) == before.st_size == after.st_size and after.st_nlink == 1 and
             before.st_ctime_ns == after.st_ctime_ns, "文件在校验期间发生变化")
    return bytes(data)


def _read(root, parts, limit=_MAX_JSON):
    with _file(root, parts) as fd:
        return _bytes(fd, limit)


def _command(command):
    for token in _items(command, 64):
        if token != "/usr/bin/python3":
            _match(_text(token, 192), r"[\w.-]+(?:/[\w.-]+)*")
            _require(all(not part.startswith(".") for part in token.split("/")), "命令含隐藏或越界路径")


def validate_card(card):
    _obj(card, "schema card_id revision series feature component risk entry preconditions selectors tests")
    _number(card["schema"], 1, 1)
    _number(card["revision"])
    _match(card["series"], r"[0-9]{1,3}\.[0-9]{1,3}")
    _match(card["card_id"])
    _match(card["component"])
    _text(card["feature"])
    _text(card["entry"])
    _match(card["risk"], "standard|high")
    for condition in _items(card["preconditions"]):
        _text(condition)
    for selector in _items(card["selectors"]):
        _match(_text(selector, 160), r"(?:#[\w-]+.*|\[(?:data-|aria-)[\w-]+[^]]*\].*|"
                                    r"(?:role|label|bridge|native|api|event)=\S.*)")
        _require(not re.search(r":nth|:first|:last|xpath|>>", selector, re.I), "选择器依赖顺序")
    categories, modes, names = set(), set(), set()
    for test in _items(card["tests"], 16):
        _obj(test, "id mode platform command cases screens")
        name = _match(test["id"]).lower()
        _require(name not in names, "重复测试")
        names.add(name)
        mode = _match(test["mode"], "synthetic|browser|device")
        modes.add(mode)
        _match(test["platform"], "macos|linux|any")
        _require(mode != "device" or test["platform"] != "any", "实机平台未指定")
        _command(test["command"])
        markers = set()
        for case in _items(test["cases"]):
            _obj(case, "category action expected marker")
            categories.add(_match(case["category"], "positive|negative|permission|race"))
            _text(case["action"])
            _text(case["expected"])
            marker = _text(case["marker"])
            _require(marker == marker.strip() and marker not in markers and not _BAD_LINE.search(marker),
                     "断言标识重复或含失败状态")
            markers.add(marker)
        screens = test["screens"]
        _require(type(screens) is dict and len(screens) <= 16 and (mode != "browser" or screens),
                 "实际浏览器测试需要截图")
        for image, size in screens.items():
            _match(image, _ID + r"\.png")
            _require(image.lower() not in names, "截图重复")
            names.add(image.lower())
            _require(len(_items(size, 2)) == 2, "截图尺寸不完整")
            for dimension in size:
                _number(dimension, 1, 8192)
    _require(len(categories) == 4, "缺少正向、负向、权限或竞态条件")
    _require(modes & {"browser", "device"}, "缺少真实浏览器或设备检查")
    _require(card["risk"] != "high" or "device" in modes, "高风险功能需独立设备复验")


def load_card(root, card_id):
    raw = _read(root, ("cards", _match(card_id) + ".json"))
    card = _decode(raw)
    validate_card(card)
    _require(card["card_id"] == card_id, "功能卡 ID 不符")
    return card, _sha(raw)


def template(root, card_id):
    """Return an explicitly untested form. No actual result is inferred from the card."""
    card, digest = load_card(root, card_id)
    checks = []
    for test in card["tests"]:
        checks.append(dict(
            id=test["id"], mode=test["mode"], command=test["command"],
            operator="", environment=dict(platform=test["platform"], runtime="", fixture=""),
            started=0, finished=0, status="untested", exit_code=None,
            observations=[dict(expected=c["expected"], actual="") for c in test["cases"]],
            artifacts={name: "" for name in [test["id"] + ".log", *test["screens"]]},
        ))
    return dict(schema=1, card_id=card_id, revision=card["revision"], card_sha256=digest,
                task="", run="", delivery="", version="", checks=checks, failures=[],
                untested=[c["id"] for c in checks])


def _png(raw, size):
    """Check framing, dimensions and checksums, never render or inflate untrusted pixels."""
    _require(raw.startswith(b"\x89PNG\r\n\x1a\n"), "截图不是 PNG")
    offset = 8
    pixels = False
    for _ in range(4096):
        if offset + 12 > len(raw):
            break
        length, kind = struct.unpack_from(">I4s", raw, offset)
        end = offset + 8 + length
        _require(end + 4 <= len(raw) and
                 zlib.crc32(raw[offset+4:end]) == struct.unpack_from(">I", raw, end)[0], "截图损坏")
        if offset == 8:
            _require(kind == b"IHDR" and length == 13 and
                     list(struct.unpack_from(">II", raw, offset + 8)) == size, "截图尺寸不符")
        elif kind == b"IDAT" and length:
            pixels = True
        elif kind == b"IEND":
            _require(pixels and length == 0 and end + 4 == len(raw), "截图缺失图像或含多余数据")
            return
        offset = end + 4
    raise Invalid("截图不完整")


def _trace(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise Invalid("日志必须为 UTF-8") from None
    _require(text.strip() and not _PRIVATE.search(text) and
             not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text.replace("\r\n", "\n")),
             "日志为空、含敏感信息或控制码")
    return text


def _markers(text):
    _require(not _BAD_LINE.search(text), "日志与通过状态冲突")
    lines, passed = [], 0
    for line in text.splitlines():
        # The Python unittest module/class prefix differs between supported interpreters.
        ok = re.fullmatch(r"(test_\w+) \(.+\) \.\.\. ok", line)
        if ok:
            lines.append(ok[1])
            passed += 1
        elif not re.fullmatch(r"test_\w+", line):
            lines.append(line)
    if passed:
        _require("OK" in lines and re.search(r"(?m)^Ran " + str(passed) + r" tests? in ", text),
                 "unittest 成功条数或结束状态不符")
    return lines


def _check(root, directory, test, record, since, now, reviewer):
    _obj(record, "id mode command operator environment started finished status exit_code observations artifacts")
    _require(record["id"] == test["id"] and record["mode"] == test["mode"] and
             record["command"] == test["command"], "测试、模式或命令与功能卡不符")
    _require(record["status"] == "passed", "测试失败、未验证或被阻断")
    _number(record["exit_code"], 0, 0)
    _number(record["finished"], _number(record["started"], since, now), now)
    _match(record["operator"])
    if reviewer and test["mode"] == "device":
        _require(record["operator"] == reviewer, "缺少指定的独立实机复验")
    env = record["environment"]
    _obj(env, "platform runtime fixture")
    _match(env["platform"], "macos|linux")
    _require(test["platform"] in ("any", env["platform"]), "测试平台不符")
    for value in (env["runtime"], env["fixture"], record["operator"]):
        _require(_text(value).strip().lower() not in {"unknown", "untested", "none", "n/a", "未知", "未测"},
                 "缺少实际测试环境或操作者")
    log = test["id"] + ".log"
    artifacts = record["artifacts"]
    _require(type(artifacts) is dict and artifacts.keys() == {log, *test["screens"]}, "证据产物清单不完整")
    lines = []
    for name, sha in artifacts.items():
        raw = _read(root, (*directory, name), _MAX_TRACE if name == log else 12 * 1024 * 1024)
        _require(_sha(raw) == _match(sha, _SHA), "产物 SHA-256 不符")
        if name == log:
            lines = _markers(_trace(raw))
        else:
            _png(raw, test["screens"][name])
    observed = _items(record["observations"])
    _require(len(observed) == len(test["cases"]), "观测缺失或重复")
    for case, result in zip(test["cases"], observed):
        _obj(result, "expected actual")
        _require(result["expected"] == case["expected"] and result["actual"] == case["marker"] and
                 lines.count(case["marker"]) == 1, "预期、实际结果和原始断言不一致")


def _binding(evidence, expected):
    _require(all(evidence[name] == value for name, value in expected.items()), "卡、版本、任务、轮次或交付不匹配")


def verify(root, card_id, *, task, run, delivery, version, since, receipt, author=None, reviewer=None):
    """Compare with an independently pinned run, start time and raw manifest SHA-256."""
    card, digest = load_card(root, card_id)
    now = int(time.time())
    _number(since, 1, now)
    _match(version, re.escape(card["series"]) + r"\.[0-9]{1,4}(?:(?:a|b|rc)[0-9]+|[-.][a-zA-Z][\w.-]*)?")
    high = card["risk"] == "high"
    if high:
        _require(_match(author).lower() != _match(reviewer).lower(), "高风险卡不能自验")
    directory = ("runs", _match(task), _match(run), _match(delivery), card_id)
    raw = _read(root, (*directory, "evidence.json"))
    _require(_match(receipt, _SHA) == _sha(raw), "验收清单与独立回执不符")
    evidence = _decode(raw)
    _obj(evidence, "schema card_id revision card_sha256 task run delivery version checks failures untested")
    _number(evidence["schema"], 1, 1)
    _number(evidence["revision"])
    expected = dict(card_id=card_id, revision=card["revision"], card_sha256=digest, task=task,
                    run=run, delivery=delivery, version=version)
    _binding(evidence, expected)
    _require(evidence["failures"] == [] and evidence["untested"] == [], "存在失败或未测项目")
    checks = _items(evidence["checks"], 16)
    _require(len(checks) == len(card["tests"]), "缺少测试或出现冲突记录")
    for test, record in zip(card["tests"], checks):
        _check(root, directory, test, record, since, now, reviewer if high else None)
    return dict(expected, receipt=receipt, modes=sorted({t["mode"] for t in card["tests"]}),
                status="verified", tests=len(checks))


# Error history is separate from evidence and authorizations. No event can activate a rule.
_EXTRA = dict(observed="seed actions proof", reproduced="proof", fixed="change", verified="proof",
              proposed="layer", retry="proof pattern reason")
_NEXT = {None: {"observed"}, "observed": {"reproduced", "retry"}, "reproduced": {"fixed", "retry"},
         "fixed": {"verified", "retry"}, "verified": {"proposed"}, "proposed": set()}


def _history(root, raw):
    _require(not raw or raw.endswith(b"\n"), "错误历史存在不完整记录")
    states, proofs, proposals = {}, {}, []
    budget = 64 * 1024 * 1024
    groups = {key: {} for key in ("component", "failure_type", "test")}
    for line in raw.splitlines():
        _require(len(line) <= 16384, "错误记录过长")
        event = _decode(line)
        _require(type(event) is dict and type(event.get("event")) is str and event["event"] in _EXTRA,
                 "不支持这种错误事件")
        kind = event["event"]
        extra = _EXTRA[kind]
        _obj(event, "schema id component failure_type test at event summary " + extra)
        _number(event["schema"], 1, 1)
        bug = _match(event["id"])
        _text(event["summary"])
        signature = (_match(event["component"]), _match(event["failure_type"]),
                     _match(event["test"], r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,191}"))
        prior, at, bound = states.get(bug, (None, 1, signature))
        _require(kind in _NEXT[prior] and signature == bound, "错误事件顺序或归属不匹配")
        at = _number(event["at"], at, int(time.time()))
        if "proof" in extra:
            proof = _match(event["proof"], _SHA)
            data = _read(root, ("errors", bug, proof + ".log"), min(budget, _MAX_TRACE))
            budget -= len(data)
            _require(proof == _sha(data) and proof not in proofs.setdefault(bug, set()), "错误证据重复或不匹配")
            proofs[bug].add(proof)
            trace = _trace(data)
            if kind != "verified":
                _require(_BAD_LINE.search(trace), "缺少原始失败记录")
            else:
                lines = _markers(trace)
                test = event["test"].split(".")[-1]
                _require((test in lines and "OK" in lines) or "PASS " + event["test"] in lines,
                         "缺少指定回归测试的通过记录")
        if kind == "observed":
            _number(event["seed"], 0)
            for action in _items(event["actions"], 64):
                _match(action)
            for key, name in zip(groups, signature):
                groups[key].setdefault(name, []).append(bug)
        elif kind == "retry":
            _text(event["pattern"])
            _text(event["reason"])
        elif kind == "fixed":
            _match(event["change"])
        elif kind == "proposed":
            _match(event["layer"], "test|lint|architecture|guide")
            proposals.append(bug)
        states[bug] = (kind if kind != "retry" else prior, at, bound)
    return dict(groups, review_required=proposals, latest={k: v[0] for k, v in states.items()})


def append_error(root, event):
    """Append one checked line under an exclusive lock. Never replace a prior event."""
    try:
        line = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise Invalid("错误记录格式无效") from None
    with _file(root, ("errors.jsonl",), append=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        combined = _bytes(fd, _MAX_HISTORY) + line
        _require(len(combined) <= _MAX_HISTORY, "历史超限，先归档保留原始记录")
        index = _history(root, combined)
        _require(os.write(fd, line) == len(line), "追加未完成，需核对历史")
        os.fsync(fd)
        return index


def error_index(root):
    with _file(root, ("errors.jsonl",)) as fd:
        fcntl.flock(fd, fcntl.LOCK_SH)
        return _history(root, _bytes(fd, _MAX_HISTORY))


def main(argv=None):
    cli = argparse.ArgumentParser(description="只读核验本地证据，不执行记录中的命令")
    cli.add_argument("--root", default="docs/verification")
    commands = cli.add_subparsers(dest="action", required=True)
    commands.add_parser("index")
    form = commands.add_parser("template")
    form.add_argument("card")
    check = commands.add_parser("check")
    check.add_argument("card")
    for key in ("task", "run", "delivery", "version", "receipt", "author", "reviewer"):
        check.add_argument("--" + key, required=key not in ("author", "reviewer"))
    check.add_argument("--since", type=int, required=True)
    args = vars(cli.parse_args(argv))
    action, root = args.pop("action"), args.pop("root")
    try:
        if action == "index":
            result = error_index(root)
        elif action == "template":
            result = template(root, args["card"])
        else:
            result = verify(root, args.pop("card"), **args)
    except Invalid as exc:
        print("未通过：" + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
