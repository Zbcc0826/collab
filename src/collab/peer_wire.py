"""同一条 SSH stdio 上的有界消息传输层：设备配对认证 + 防误接 + 帧完整性。

职责边界：
- 机密性与主机验证由 SSH 负责；本模块只做「确认对端是预期配对设备」和
  「每一帧来自本会话、按序、方向正确、未被篡改」。不做加密，不调用 SSH。
- 只用标准库 hmac/hashlib(SHA-256)/secrets，比较 MAC 一律 hmac.compare_digest。

线格式（大端）：
    u32 length | u8 kind | payload        length = 1 + len(payload) <= MAX_FRAME_BYTES
    kind=0x01 握手帧：payload 为严格 JSON 对象（上限 MAX_HANDSHAKE_FRAME_BYTES）
    kind=0x02 数据帧：payload = tag(32) | envelope
        envelope = {"seq":<n>,"dir":"i2r"|"r2i","body":{...}}
        tag = HMAC(dir_key, enc(LABEL_DATA, session_id, dir, u64 seq, envelope))

握手（initiator=拨号方 I，responder=接入方 R，双方预先知道对方 node id 和 32 字节配对密钥 K）：
    I -> R  hello     {proto, v=1, role="initiator", from=I, to=R, nonce=Ni}
    R -> I  challenge {proto, v=1, role="responder", from=R, to=I, nonce=Nr,
                       mac=HMAC(K, enc(LABEL_AUTH_R, sid))}
    I -> R  confirm   {mac=HMAC(K, enc(LABEL_AUTH_I, sid))}
    R -> I  ready     {mac=HMAC(K_r2i, enc(LABEL_READY, sid))}
    sid = SHA256(enc(LABEL_SESSION, "1", I, R, Ni, Nr))，绑定版本、双方身份和双方随机挑战；
    角色标签不同，反射/角色互换无法通过校验。
    会话密钥 Ks = HMAC(K, enc(LABEL_SESSION_KEY, sid))，方向密钥 K_i2r / K_r2i 由 Ks 派生。

使用约束：
- Wire 不拥有 fd，不负责关闭；调用方在出错后应直接关闭管道/结束进程。
- 交给 Wire 之后不要再通过 Python 缓冲对象读写同一管道，否则字节会被缓冲层吞掉或乱序。
- 仅支持 POSIX（select 不支持 Windows 管道）；fd 需小于 FD_SETSIZE。
- send 与 recv 各有独立锁，可分别在两个线程中全双工使用；同一方向不要多线程并发。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import select
import struct
import threading
import time
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "Wire",
    "WireError",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "MAX_FRAME_BYTES",
    "MAX_JSON_DEPTH",
]

# 协议名与版本：写入 hello/challenge，并参与会话 id 计算。
PROTOCOL_NAME = "collab-peer-wire"
PROTOCOL_VERSION = 1

# 单帧上限（不含 4 字节长度头），含 kind 字节、MAC 和信封。
MAX_FRAME_BYTES = 1 << 20
# 认证前对端未经验证，握手帧单独用更小的上限，避免预认证阶段的大内存分配。
MAX_HANDSHAKE_FRAME_BYTES = 4096
# body 允许的最大容器嵌套层数（顶层 dict 记为 1 层）。
MAX_JSON_DEPTH = 32
# 整数限定在有符号 64 位，便于未来 App / Android 客户端对齐；也限制超长数字串的解析开销。
JSON_INT_MIN = -(2**63)
JSON_INT_MAX = 2**63 - 1
_JSON_INT_MAX_DIGITS = 20

KEY_BYTES = 32
NONCE_BYTES = 32
TAG_BYTES = 32

_HEADER = struct.Struct(">I")
_SEQ = struct.Struct(">Q")
_KIND_HANDSHAKE = 0x01
_KIND_DATA = 0x02
_DIR_I2R = "i2r"
_DIR_R2I = "r2i"

# 各用途的域分离标签，保证同一把密钥在不同场景下产生的 MAC 互不可替换。
_LABEL_SESSION = b"collab-peer-wire/v1/session-id"
_LABEL_SESSION_KEY = b"collab-peer-wire/v1/session-key"
_LABEL_DIR_KEY = b"collab-peer-wire/v1/direction-key"
_LABEL_AUTH_I = b"collab-peer-wire/v1/auth/initiator"
_LABEL_AUTH_R = b"collab-peer-wire/v1/auth/responder"
_LABEL_READY = b"collab-peer-wire/v1/ready"
_LABEL_DATA = b"collab-peer-wire/v1/data"

_NODE_ID_RE = re.compile(r"node_[0-9a-f]{32}")
_HEX32_RE = re.compile(r"[0-9a-f]{64}")
# 对 select 报告可写的阻塞管道，单次写入不超过 PIPE_BUF 字节才保证不会阻塞。
_WRITE_CHUNK = int(getattr(select, "PIPE_BUF", 512))
_READ_CHUNK = 65536

_HELLO_KEYS = frozenset({"t", "proto", "v", "role", "from", "to", "nonce"})
_CHALLENGE_KEYS = frozenset({"t", "proto", "v", "role", "from", "to", "nonce", "mac"})
_MAC_ONLY_KEYS = frozenset({"t", "mac"})
_ENVELOPE_KEYS = frozenset({"seq", "dir", "body"})


class WireError(ValueError):
    """传输层错误。消息只描述错误类别，不含载荷、密钥或对端原始字节。

    code 取值：
      config   参数不合法
      state    状态不允许（未认证、已失效、重复握手）
      timeout  超时
      eof      对端关闭或管道断开
      io       其他系统 I/O 错误
      size     帧或消息超出上限
      protocol 协议格式或流程错误
      auth     认证失败（密钥、身份、会话、序号、方向或完整性不符）
      json     JSON 内容不合规
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _JsonReject(Exception):
    """严格 JSON 解析钩子内部使用的拒绝信号，最终转换为 WireError。"""


# ---------------------------------------------------------------------------
# 编码与密码学辅助
# ---------------------------------------------------------------------------


def _enc(*parts: bytes) -> bytes:
    """长度前缀拼接，避免字段边界歧义（a|bc 与 ab|c 产生不同输入）。"""
    return b"".join(_HEADER.pack(len(p)) + p for p in parts)


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _session_id(initiator_id: str, responder_id: str, ni: bytes, nr: bytes) -> bytes:
    """会话 id：公开值，绑定协议版本、固定角色下的双方身份和双方随机挑战。"""
    material = _enc(
        _LABEL_SESSION,
        str(PROTOCOL_VERSION).encode("ascii"),
        initiator_id.encode("ascii"),
        responder_id.encode("ascii"),
        ni,
        nr,
    )
    return hashlib.sha256(material).digest()


def _direction_keys(key: bytes, sid: bytes) -> Tuple[bytes, bytes]:
    """由配对密钥和会话 id 派生两个方向各自的帧 MAC 密钥 (i2r, r2i)。"""
    session_key = _hmac(key, _enc(_LABEL_SESSION_KEY, sid))
    k_i2r = _hmac(session_key, _enc(_LABEL_DIR_KEY, _DIR_I2R.encode("ascii")))
    k_r2i = _hmac(session_key, _enc(_LABEL_DIR_KEY, _DIR_R2I.encode("ascii")))
    return k_i2r, k_r2i


def _data_mac(dir_key: bytes, sid: bytes, direction: str, seq: int, envelope: bytes) -> bytes:
    return _hmac(
        dir_key,
        _enc(_LABEL_DATA, sid, direction.encode("ascii"), _SEQ.pack(seq), envelope),
    )


# ---------------------------------------------------------------------------
# 严格 JSON
# ---------------------------------------------------------------------------


def _pairs_no_duplicates(pairs: Any) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise _JsonReject("JSON 含重复字段")
        obj[k] = v
    return obj


def _reject_constant(_name: str) -> Any:
    raise _JsonReject("JSON 含非有限数")


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _JsonReject("JSON 含非有限数")
    return value


def _parse_int(text: str) -> int:
    if len(text) > _JSON_INT_MAX_DIGITS:
        raise _JsonReject("JSON 整数超出范围")
    value = int(text)
    if value < JSON_INT_MIN or value > JSON_INT_MAX:
        raise _JsonReject("JSON 整数超出范围")
    return value


def _check_tree(value: Any, max_depth: int) -> None:
    """迭代校验 JSON 值：类型白名单、深度、键类型、有限数、整数范围、无孤立代理字符。"""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            depth += 1
            if depth > max_depth:
                raise _JsonReject("JSON 嵌套过深")
            for k, v in item.items():
                if not isinstance(k, str):
                    raise _JsonReject("JSON 键必须是字符串")
                _check_str(k)
                stack.append((v, depth))
        elif isinstance(item, list):
            depth += 1
            if depth > max_depth:
                raise _JsonReject("JSON 嵌套过深")
            stack.extend((v, depth) for v in item)
        elif isinstance(item, str):
            _check_str(item)
        elif isinstance(item, bool) or item is None:
            continue
        elif isinstance(item, int):
            if item < JSON_INT_MIN or item > JSON_INT_MAX:
                raise _JsonReject("JSON 整数超出范围")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise _JsonReject("JSON 含非有限数")
        else:
            raise _JsonReject("JSON 含不支持的类型")


def _check_str(text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise _JsonReject("JSON 字符串含无效字符") from None


def _loads_strict(raw: bytes) -> Any:
    """严格解析：UTF-8、无重复键、无 NaN/Infinity、有限浮点、64 位整数。深度由调用方再检查。"""
    try:
        text = raw.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=_pairs_no_duplicates,
            parse_constant=_reject_constant,
            parse_float=_parse_float,
            parse_int=_parse_int,
        )
    except _JsonReject as exc:
        raise WireError("json", str(exc)) from None
    except RecursionError:
        raise WireError("json", "JSON 嵌套过深") from None
    except (UnicodeDecodeError, ValueError):
        raise WireError("json", "JSON 格式无效") from None


def _dumps_strict(obj: Any, max_depth: int) -> bytes:
    try:
        _check_tree(obj, max_depth)
        text = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except _JsonReject as exc:
        raise WireError("json", str(exc)) from None
    except (TypeError, ValueError, RecursionError):
        raise WireError("json", "对象无法序列化为 JSON") from None
    return text.encode("utf-8")


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


def _fd_of(obj: Any, name: str) -> int:
    if isinstance(obj, int) and not isinstance(obj, bool):
        fd = obj
    else:
        fileno = getattr(obj, "fileno", None)
        if not callable(fileno):
            raise WireError("config", f"{name} 必须是可 fileno() 的二进制管道")
        try:
            fd = fileno()
        except (OSError, ValueError):
            raise WireError("config", f"{name} 没有可用的文件描述符") from None
    if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
        raise WireError("config", f"{name} 没有可用的文件描述符")
    return fd


def _check_timeout(timeout: Any) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise WireError("config", "timeout 必须是正数")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise WireError("config", "timeout 必须是正数")
    return value


def _check_node_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _NODE_ID_RE.fullmatch(value):
        raise WireError("config", f"{name} 必须是 node_ 加 32 位小写十六进制")
    return value


def _hex32(value: Any) -> bytes:
    if not isinstance(value, str) or not _HEX32_RE.fullmatch(value):
        raise WireError("protocol", "握手字段格式无效")
    return bytes.fromhex(value)


# ---------------------------------------------------------------------------
# Wire
# ---------------------------------------------------------------------------


class Wire:
    """一条双向字节流上的认证消息通道。

    reader/writer：可 fileno() 的二进制管道对象（Popen.stdout/stdin、
    sys.stdin.buffer/stdout.buffer），或直接传 int fd。
    timeout：每次 send/recv（以及握手中的每一帧）的默认超时秒数。
    """

    def __init__(self, reader: Any, writer: Any, *, timeout: float = 25) -> None:
        self._rfd = _fd_of(reader, "reader")
        self._wfd = _fd_of(writer, "writer")
        self._timeout = _check_timeout(timeout)
        # 持有原对象引用，防止调用方的文件对象被回收时连带关闭 fd。
        self._reader_obj = reader
        self._writer_obj = writer
        flush = getattr(writer, "flush", None)
        if callable(flush):
            try:
                flush()
            except (OSError, ValueError):
                raise WireError("io", "writer 无法刷新缓冲") from None

        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        # new -> handshaking -> ready；任何流同步或认证错误后 _broken=True，不可恢复。
        self._state = "new"
        self._broken = False

        self._local_id: Optional[str] = None
        self._remote_id: Optional[str] = None
        self._initiator: Optional[bool] = None
        self._sid: Optional[bytes] = None
        self._send_key: Optional[bytes] = None
        self._recv_key: Optional[bytes] = None
        self._send_dir = ""
        self._recv_dir = ""
        self._send_seq = 0
        self._recv_seq = 0

    # -- 只读属性（均不含秘密） ------------------------------------------------

    @property
    def authenticated(self) -> bool:
        return self._state == "ready" and not self._broken

    @property
    def broken(self) -> bool:
        return self._broken

    @property
    def session_id(self) -> Optional[str]:
        """会话 id 的十六进制（公开值，可用于日志关联）；未认证时为 None。"""
        return self._sid.hex() if self._sid is not None and self._state == "ready" else None

    @property
    def local_id(self) -> Optional[str]:
        return self._local_id

    @property
    def remote_id(self) -> Optional[str]:
        return self._remote_id

    @property
    def initiator(self) -> Optional[bool]:
        return self._initiator

    def __repr__(self) -> str:
        state = "broken" if self._broken else self._state
        return f"<Wire state={state} remote={self._remote_id or '-'}>"

    # -- 握手 -----------------------------------------------------------------

    def handshake(self, local_id: str, remote_id: str, key: bytes, *, initiator: bool) -> None:
        """双向认证。成功后才允许 send/recv；失败则本 Wire 永久失效。

        key 仅用于本次计算，不保存到实例上；实例只保留派生出的本会话方向密钥。
        """
        _check_node_id(local_id, "local_id")
        _check_node_id(remote_id, "remote_id")
        if local_id == remote_id:
            raise WireError("config", "local_id 与 remote_id 不能相同")
        if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
            raise WireError("config", "key 必须是 32 字节 bytes")
        if not isinstance(initiator, bool):
            raise WireError("config", "initiator 必须是 bool")
        key = bytes(key)

        with self._send_lock, self._recv_lock:
            if self._broken:
                raise WireError("state", "连接已失效，需要重新建立")
            if self._state != "new":
                raise WireError("state", "握手只能执行一次")
            self._state = "handshaking"
            try:
                if initiator:
                    sid = self._handshake_initiator(local_id, remote_id, key)
                else:
                    sid = self._handshake_responder(local_id, remote_id, key)
            except WireError:
                self._broken = True
                raise
            except Exception:
                self._broken = True
                raise WireError("protocol", "握手失败") from None
            self._local_id = local_id
            self._remote_id = remote_id
            self._initiator = initiator
            self._sid = sid
            self._state = "ready"

    def _handshake_initiator(self, local_id: str, remote_id: str, key: bytes) -> bytes:
        ni = secrets.token_bytes(NONCE_BYTES)
        self._send_handshake(
            {
                "t": "hello",
                "proto": PROTOCOL_NAME,
                "v": PROTOCOL_VERSION,
                "role": "initiator",
                "from": local_id,
                "to": remote_id,
                "nonce": ni.hex(),
            }
        )
        msg = self._recv_handshake("challenge", _CHALLENGE_KEYS)
        self._check_peer_hello(msg, expect_role="responder", local_id=local_id, remote_id=remote_id)
        nr = _hex32(msg["nonce"])
        their_mac = _hex32(msg["mac"])
        sid = _session_id(local_id, remote_id, ni, nr)
        if not hmac.compare_digest(_hmac(key, _enc(_LABEL_AUTH_R, sid)), their_mac):
            raise WireError("auth", "对端认证失败")

        self._send_handshake({"t": "confirm", "mac": _hmac(key, _enc(_LABEL_AUTH_I, sid)).hex()})

        k_i2r, k_r2i = _direction_keys(key, sid)
        msg = self._recv_handshake("ready", _MAC_ONLY_KEYS)
        if not hmac.compare_digest(_hmac(k_r2i, _enc(_LABEL_READY, sid)), _hex32(msg["mac"])):
            raise WireError("auth", "对端认证失败")
        self._install_keys(sid, send_key=k_i2r, recv_key=k_r2i, send_dir=_DIR_I2R, recv_dir=_DIR_R2I)
        return sid

    def _handshake_responder(self, local_id: str, remote_id: str, key: bytes) -> bytes:
        msg = self._recv_handshake("hello", _HELLO_KEYS)
        self._check_peer_hello(msg, expect_role="initiator", local_id=local_id, remote_id=remote_id)
        ni = _hex32(msg["nonce"])
        nr = secrets.token_bytes(NONCE_BYTES)
        sid = _session_id(remote_id, local_id, ni, nr)
        self._send_handshake(
            {
                "t": "challenge",
                "proto": PROTOCOL_NAME,
                "v": PROTOCOL_VERSION,
                "role": "responder",
                "from": local_id,
                "to": remote_id,
                "nonce": nr.hex(),
                "mac": _hmac(key, _enc(_LABEL_AUTH_R, sid)).hex(),
            }
        )

        msg = self._recv_handshake("confirm", _MAC_ONLY_KEYS)
        if not hmac.compare_digest(_hmac(key, _enc(_LABEL_AUTH_I, sid)), _hex32(msg["mac"])):
            raise WireError("auth", "对端认证失败")

        k_i2r, k_r2i = _direction_keys(key, sid)
        self._send_handshake({"t": "ready", "mac": _hmac(k_r2i, _enc(_LABEL_READY, sid)).hex()})
        self._install_keys(sid, send_key=k_r2i, recv_key=k_i2r, send_dir=_DIR_R2I, recv_dir=_DIR_I2R)
        return sid

    @staticmethod
    def _check_peer_hello(msg: Dict[str, Any], *, expect_role: str, local_id: str, remote_id: str) -> None:
        if msg["proto"] != PROTOCOL_NAME:
            raise WireError("protocol", "对端协议不匹配")
        version = msg["v"]
        if isinstance(version, bool) or not isinstance(version, int) or version != PROTOCOL_VERSION:
            raise WireError("protocol", "对端协议版本不受支持")
        if msg["role"] != expect_role:
            raise WireError("protocol", "对端角色不匹配")
        # 防误接：对端自报身份和它认为的目标都必须与本端预期完全一致。
        if msg["from"] != remote_id or msg["to"] != local_id:
            raise WireError("auth", "对端节点身份不匹配")

    def _install_keys(self, sid: bytes, *, send_key: bytes, recv_key: bytes, send_dir: str, recv_dir: str) -> None:
        self._sid = sid
        self._send_key = send_key
        self._recv_key = recv_key
        self._send_dir = send_dir
        self._recv_dir = recv_dir
        self._send_seq = 0
        self._recv_seq = 0

    def _send_handshake(self, obj: Dict[str, Any]) -> None:
        payload = _dumps_strict(obj, 1)
        self._write_frame(_KIND_HANDSHAKE, payload, self._deadline(None), limit=MAX_HANDSHAKE_FRAME_BYTES)

    def _recv_handshake(self, expect_t: str, keys: frozenset) -> Dict[str, Any]:
        kind, payload = self._read_frame(MAX_HANDSHAKE_FRAME_BYTES, self._deadline(None), idle_ok=False)
        if kind != _KIND_HANDSHAKE:
            raise WireError("protocol", "握手阶段收到非握手帧")
        msg = _loads_strict(payload)
        if not isinstance(msg, dict) or set(msg) != keys or msg.get("t") != expect_t:
            raise WireError("protocol", "握手消息不符合预期")
        for k, v in msg.items():
            if k != "v" and not isinstance(v, str):
                raise WireError("protocol", "握手字段格式无效")
        return msg

    # -- 数据收发 ---------------------------------------------------------------

    def send(self, obj: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        """发送一个 dict。参数或大小不合规时抛错但连接仍可用；I/O 中途失败则连接失效。"""
        deadline = self._deadline(timeout)
        if not isinstance(obj, dict):
            raise WireError("json", "只允许发送 dict")
        body = _dumps_strict(obj, MAX_JSON_DEPTH)
        with self._send_lock:
            self._require_ready()
            seq = self._send_seq
            if seq > JSON_INT_MAX:
                raise self._fail("protocol", "发送序号耗尽，需要重新建立连接")
            envelope = b'{"seq":%d,"dir":"%s","body":' % (seq, self._send_dir.encode("ascii")) + body + b"}"
            self._send_envelope(envelope, deadline)

    def _send_envelope(self, envelope: bytes, deadline: float) -> None:
        """对信封计算 MAC 并写出，成功后递增发送序号。调用方需持有 _send_lock。"""
        assert self._send_key is not None and self._sid is not None
        seq = self._send_seq
        tag = _data_mac(self._send_key, self._sid, self._send_dir, seq, envelope)
        self._write_frame(_KIND_DATA, tag + envelope, deadline, limit=MAX_FRAME_BYTES)
        self._send_seq = seq + 1

    def recv(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """接收一个 dict。超时前一个字节都没收到时连接仍可用；其余任何错误都会使连接失效。"""
        deadline = self._deadline(timeout)
        with self._recv_lock:
            self._require_ready()
            kind, payload = self._read_frame(MAX_FRAME_BYTES, deadline, idle_ok=True)
            try:
                return self._open_data_frame(kind, payload)
            except WireError as exc:
                self._broken = True
                raise exc from None

    def _open_data_frame(self, kind: int, payload: bytes) -> Dict[str, Any]:
        assert self._recv_key is not None and self._sid is not None
        if kind != _KIND_DATA:
            raise WireError("protocol", "收到非数据帧")
        if len(payload) <= TAG_BYTES:
            raise WireError("protocol", "数据帧过短")
        tag, envelope = payload[:TAG_BYTES], payload[TAG_BYTES:]
        seq = self._recv_seq
        expected = _data_mac(self._recv_key, self._sid, self._recv_dir, seq, envelope)
        # 先验 MAC 再解析：未认证字节不会进入 JSON 解析器。
        if not hmac.compare_digest(expected, tag):
            raise WireError("auth", "数据帧认证失败（篡改、重放、乱序或方向错误）")
        doc = _loads_strict(envelope)
        if not isinstance(doc, dict) or set(doc) != _ENVELOPE_KEYS:
            raise WireError("protocol", "数据帧信封格式无效")
        got_seq = doc["seq"]
        if isinstance(got_seq, bool) or not isinstance(got_seq, int) or got_seq != seq:
            raise WireError("auth", "数据帧序号不符")
        if doc["dir"] != self._recv_dir:
            raise WireError("auth", "数据帧方向不符")
        body = doc["body"]
        if not isinstance(body, dict):
            raise WireError("json", "消息体必须是 JSON 对象")
        try:
            _check_tree(body, MAX_JSON_DEPTH)
        except _JsonReject as exc:
            raise WireError("json", str(exc)) from None
        self._recv_seq = seq + 1
        return body

    # -- 状态与底层 I/O ----------------------------------------------------------

    def _require_ready(self) -> None:
        if self._broken:
            raise WireError("state", "连接已失效，需要重新建立")
        if self._state != "ready":
            raise WireError("state", "尚未完成认证")

    def _fail(self, code: str, message: str) -> WireError:
        self._broken = True
        return WireError(code, message)

    def _deadline(self, timeout: Optional[float]) -> float:
        seconds = self._timeout if timeout is None else _check_timeout(timeout)
        return time.monotonic() + seconds

    def _read_exact(self, n: int, deadline: float, *, idle_ok: bool) -> bytes:
        """读满 n 字节。idle_ok=True 且一个字节都没读到就超时时，不标记连接失效。"""
        buf = bytearray()
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if idle_ok and not buf:
                    raise WireError("timeout", "等待对端消息超时")
                raise self._fail("timeout", "读取帧超时")
            try:
                readable, _, _ = select.select([self._rfd], [], [], remaining)
            except (OSError, ValueError):
                raise self._fail("io", "读取管道失败") from None
            if not readable:
                continue
            try:
                chunk = os.read(self._rfd, min(n - len(buf), _READ_CHUNK))
            except BlockingIOError:
                continue
            except OSError:
                raise self._fail("io", "读取管道失败") from None
            if not chunk:
                if buf:
                    raise self._fail("eof", "对端在帧中途关闭连接")
                raise self._fail("eof", "对端已关闭连接")
            buf += chunk
        return bytes(buf)

    def _read_frame(self, limit: int, deadline: float, *, idle_ok: bool) -> Tuple[int, bytes]:
        header = self._read_exact(_HEADER.size, deadline, idle_ok=idle_ok)
        (length,) = _HEADER.unpack(header)
        if length < 1 or length > limit:
            raise self._fail("size", "帧长度超出允许范围")
        body = self._read_exact(length, deadline, idle_ok=False)
        return body[0], body[1:]

    def _write_frame(self, kind: int, payload: bytes, deadline: float, *, limit: int) -> None:
        length = 1 + len(payload)
        if length > limit:
            raise WireError("size", "消息超过单帧上限")
        if self._broken:
            raise WireError("state", "连接已失效，需要重新建立")
        data = memoryview(_HEADER.pack(length) + bytes((kind,)) + payload)
        offset = 0
        while offset < len(data):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if offset == 0:
                    raise WireError("timeout", "写入超时（对端未读取）")
                raise self._fail("timeout", "写入帧超时")
            try:
                _, writable, _ = select.select([], [self._wfd], [], remaining)
            except (OSError, ValueError):
                raise self._fail("io", "写入管道失败") from None
            if not writable:
                continue
            try:
                written = os.write(self._wfd, data[offset : offset + _WRITE_CHUNK])
            except BlockingIOError:
                continue
            except BrokenPipeError:
                raise self._fail("eof", "对端已关闭连接") from None
            except OSError:
                raise self._fail("io", "写入管道失败") from None
            offset += written
