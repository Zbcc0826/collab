"""Bounded, local checks before storing or sending user-controlled content.

Never include a match, a filename or an excerpt in a diagnostic. This is an
accidental disclosure guard. An arbitrary program running as the user is not
contained by a pattern matcher.
"""
from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from urllib.parse import unquote


class SensitiveContent(ValueError):
    """A fixed, safe message suitable for both an API and a visible notification."""


_RULES = (
    ("私钥", r"(?i)-----\s*BEGIN\s+(?:[A-Z\d_-]{1,24}\s+){0,5}PRIVATE\s+KEY(?:\s+BLOCK)?\s*-----"),
    ("访问令牌", r"(?i)(?<![a-z0-9])(?:sk-(?:(?:live|test|proj|ant|admin)-)?|(?:rk|pk)_(?:test|live)_|"
                  r"github_pat_|gh[pousr]_|glpat-|tskey-|xox[baprs]-|npm_|hf_|ya29\.|"
                  r"(?:AKIA|ASIA)(?=[A-Z0-9]{16})|AIza|SG\.)[A-Za-z0-9_+./=-]{12,}"),
    ("云端凭证", r"(?i)(?:ASIA|AKIA)[A-Z0-9]{16}\b|(?:aws_secret_access_key|aws_session_token|"
                 r"accountkey|private_key_id|client_secret|auth_token|access_key_id)[\"']?\s{0,16}[:=]\s{0,16}[\"']?[^\s\"']{4,}"),
    ("会话凭证", r"(?i)(?:\bBearer|\bBasic)\s+[A-Za-z0-9._~+/=-]{8,}|"
                 r"\beyJ[\w-]{6,}\.eyJ[\w-]{6,}\.[\w-]{8,}"),
    ("凭证字段", r"""(?i)(?:authorization|(?:set-)?cookie|(?:x[-_])?api[-_ ]?key|"""
                 r"""(?:client|app|aws|access|signing|private|ssh)[-_ ]?(?:secret|key)(?:[-_ ]?(?:id|key))?|"""
                 r"""(?:access|refresh|id|auth|session|personal|api|github|bot)?[-_ ]?token|"""
                 r"""password|passwd|passphrase|secret|session[-_]?id|口令|密码|密钥|令牌)"""
                 r"""["']?\s{0,16}(?:[:=：]|=>)\s{0,16}["']?[^\s"'{}\[\],;]{3,}"""),
    ("带密码的网址", r"""(?i)[a-z][a-z0-9+.-]{0,20}://[^/\s:@]{1,128}:[^/\s@]{1,512}@"""),
    ("登录文件", r"""(?i)(?:[./\\](?:\.ssh|\.aws|\.gnupg|\.collab_peers|\.kube)[/\\]|"""
                 r"""(?:^|[/\\\s])(?:id_rsa|id_ed25519|\.netrc|\.npmrc|\.env(?:\.[\w-]+)?|"""
                 r"""auth\.json|credentials\.json|queue\.sqlite3)(?:$|[/\\\s"']))"""),
    ("敏感参数", r"""(?i)(?:--(?:api[-_]key|token|password|secret)|\bcurl\s+-u)\s+[^ \t\n]{3,}"""),
)
_REGULAR = [(title, re.compile(pattern)) for title, pattern in _RULES]
_ESCAPE = re.compile(r"\\(?:u00|x)([A-Fa-f0-9]{2})")
_BLOCK = re.compile(r"(?<![a-zA-Z0-9+/=_-])[a-zA-Z0-9+/_-]{24,}={0,2}(?![a-zA-Z0-9+/_-])")
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")


def _inspect(value, field):
    for category, pattern in _REGULAR:
        if pattern.search(value):
            raise SensitiveContent(f"{field}含疑似{category}，已停止传输。请移除后重新派单。")


def inspect(value, field="工单"):
    """Check raw text and common representations. Decode only one layer with bounded work."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or len(value) > 524288:
        raise SensitiveContent("无法检查跨设备内容")
    if not value:
        return
    if not value.isascii():
        value = _INVISIBLE.sub("", unicodedata.normalize("NFKC", value))
    value = value.replace("\x00", "")
    if len(value) > 1048576:
        raise SensitiveContent("无法检查跨设备内容")
    _inspect(value, field)
    if "%" in value or "\\" in value:
        expanded = _ESCAPE.sub(lambda m: chr(int(m[1], 16)), unquote(value))
        expanded = expanded.replace('\\"', '"').replace("\\n", "\n")
        if expanded != value:
            _inspect(expanded, field)
        value = expanded
    for candidate in _BLOCK.finditer(value):
        data = candidate.group()
        try:
            raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
        except (ValueError, binascii.Error):
            continue
        _inspect(raw.decode("utf8", "replace").replace("\x00", ""), field)


def task(item):
    for key, label in (("prompt", "任务说明"), ("criteria", "验收条件"), ("filename", "文件名")):
        inspect(item[key], label)
    for pos, (name, body) in enumerate(item["files"].items(), 1):
        inspect(name, "文件名")
        inspect(body, f"附件 {pos}")


def proposal(subject, action, content):
    from collab import peer_model
    inspect(subject, "工单标题")
    if action in peer_model.PROJECTS:
        from collab import peer_project
        peer_project.parse(content)
    elif action == peer_model.TASK:
        from collab.peer_tasks import parse
        task(parse(content))
    elif action == peer_model.FILE:
        inspect(content, "检查文件")


def outgoing(event):
    """Apply the same gate to queued work after reconnects and upgrades."""
    from collab import peer_model as p
    kind = event["kind"]
    if kind == "offer":
        plan = event["plan"]
        proposal(plan["subject"], plan["action"], p.decode(event["data"]))
    elif kind == "review":
        inspect(event["review"]["comment"], "验收意见")
    elif kind == "progress":
        inspect(event.get("reason", ""), "执行说明")
        result = event.get("result")
        if result and "task-receipt.json" in result["files"]:
            for name, blob in result["files"].items():
                if name != "task-receipt.json":
                    inspect(name, "交付文件名")
                    inspect(p.decode(blob, 52 * 1024), "交付内容")
