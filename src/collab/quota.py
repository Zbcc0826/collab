"""Workspace quota providers and local, per-agent quota snapshots."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from collab import adapters, availability, registry, runners, schema

PROVIDERS_FILENAME = "quota_providers.json"
SNAPSHOT_DIRNAME = ".collab_quotas"
BUILTIN_PROVIDER_IDS = ("none", "agy", "codex")
PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CYCLE_MODES = ("remaining", "used")
ARC_DISPLAY_MODES = ("remaining", "used")
BUDGET_KINDS = ("spend", "balance", "credits", "tokens")
BASELINE_MODES = ("high_water", "fixed")
MAX_TRACK_ITEMS = 12
MAX_PROBE_TIMEOUT_SEC = 30
MAX_PROBE_STDOUT_BYTES = 65536
ERROR_BACKOFF_SEC = 60
DEFAULT_PUSH_TTL_SEC = 3600
DEFAULT_COMMAND_TTL_SEC = 300

_TRACK_ENTRIES = {"cycles": "windows", "budget": "items"}
_PLACEHOLDER_RE = re.compile(r"\{(?:agent|root)\}")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?<![\w-])(?:["']?(?:cookie|authorization|token|api[_-]?key|password)["']?)\s*[:=]""",
    re.IGNORECASE,
)
_SECRET_LINE_RE = re.compile(
    r"""((?<![\w-])["']?(?:cookie|authorization)["']?\s*[:=])[^\r\n]*""",
    re.IGNORECASE,
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_SECRET_KEY_RE = re.compile(
    r"cookie|authorization|x-api-key|api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|secret|password",
    re.IGNORECASE,
)
_probe_lock = threading.Lock()
_probe_threads: dict[tuple[str, str], threading.Thread] = {}


@contextmanager
def _maybe_locked(root: Path):
    if registry.holds_lock(root):
        yield
    else:
        with registry.locked(root):
            yield


def _redact_text(value: str) -> str:
    value = _PRIVATE_KEY_RE.sub("***", value)
    value = _SECRET_LINE_RE.sub(r"\1 ***", value)
    return runners._redact_text(value)


def _reject_secrets(value: Any, field_name: str) -> None:
    if isinstance(value, str):
        if _SECRET_ASSIGNMENT_RE.search(value) or _redact_text(value) != value:
            raise ValueError(f"{field_name} must not contain credentials")
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_secrets(key, field_name)
            _reject_secrets(item, field_name)
    elif isinstance(value, list):
        for item in value:
            _reject_secrets(item, field_name)


def _redact_snapshot_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, list):
        return [_redact_snapshot_strings(item) for item in obj]
    if isinstance(obj, dict):
        return {
            _redact_text(key): "***" if item is not None and _SECRET_KEY_RE.fullmatch(key)
            else _redact_snapshot_strings(item)
            for key, item in obj.items()
        }
    return obj


def validate_probe_argv(argv: Any) -> list[str]:
    if not isinstance(argv, list) or not 1 <= len(argv) <= 32:
        raise ValueError("command.argv must contain 1 to 32 arguments")
    for index, token in enumerate(argv):
        if (not isinstance(token, str) or not token.strip() or len(token) > 256
                or not token.isprintable() or "\x00" in token):
            raise ValueError(f"command.argv[{index}] must be printable, with 1 to 256 characters")
        if adapters._is_forbidden_flag(token):
            raise ValueError("command.argv contains a forbidden flag")
        _reject_secrets(token, f"command.argv[{index}]")

    exe = argv[0]
    exe_name = Path(exe).name.lower()
    if (not exe_name or any(ch.isspace() for ch in exe) or "{" in exe or "}" in exe
            or ".." in Path(exe).parts or exe_name in adapters.FORBIDDEN_BINARIES):
        raise ValueError("command.argv[0] must name a permitted executable without placeholders")

    if adapters._INTERPRETER_RE.fullmatch(exe_name):
        if len(argv) < 2:
            raise ValueError("an interpreter requires a static script in command.argv[1]")
        script = argv[1]
        if (script.lstrip().startswith("-") or "{" in script or "}" in script
                or ".." in Path(script).parts):
            raise ValueError("an interpreter requires a static script in command.argv[1]")
        for token in argv[1:]:
            flag = token.strip().lower().split("=", 1)[0]
            if flag in adapters._INLINE_EVAL_FLAGS or flag.startswith(("-c", "-e")):
                raise ValueError("inline evaluation is forbidden in quota probes")

    for token in argv[1:]:
        if "{prompt}" in token or "{input_path}" in token:
            raise ValueError("{prompt} and {input_path} are forbidden in quota probes")
        remainder = _PLACEHOLDER_RE.sub("", token)
        if "{" in remainder or "}" in remainder:
            raise ValueError("quota probe placeholders are limited to {agent} and {root}")
    return list(argv)


def builtin_providers() -> dict[str, dict[str, Any]]:
    providers = {
        "none": {"id": "none", "label": "None", "mode": "none",
                 "tracks": {"cycles": None, "budget": None},
                 "arcs": {"top": None, "bottom": None}},
    }
    for pid, label in (("agy", "Antigravity / Gemini"), ("codex", "Codex CLI")):
        windows = [
            dict(id="5h", label="5h", window_sec=18000, mode="remaining", unit="%", blocking=True),
            dict(id="week", label="Week", window_sec=604800, mode="remaining", unit="%", blocking=True),
        ]
        providers[pid] = {
            "id": pid, "label": label, "mode": "builtin",
            "tracks": {"cycles": {"enabled": True, "windows": windows}, "budget": None},
            "arcs": {
                "top": {"track": "cycles", "id": "5h", "display": "remaining"},
                "bottom": {"track": "cycles", "id": "week", "display": "remaining"},
            },
        }
    return providers


def is_valid_provider_id(pid: Any) -> bool:
    return isinstance(pid, str) and PROVIDER_ID_RE.fullmatch(pid) is not None


def _check_custom_id(pid: str) -> None:
    if not is_valid_provider_id(pid):
        raise ValueError("invalid quota provider ID")
    if pid in BUILTIN_PROVIDER_IDS:
        raise ValueError(f"built-in quota provider {pid} is protected")


def _optional_text(value: Any, field: str, max_length: int | None = None) -> str | None:
    if value is not None and (not isinstance(value, str)
                              or (max_length is not None and len(value) > max_length)):
        raise ValueError(f"{field} must be a string within its length limit")
    return value


def _nonempty_text(value: Any, field: str, max_length: int | None = None) -> str:
    value = _optional_text(value, field, max_length)
    if not value or not value.strip() or not value.isprintable():
        raise ValueError(f"{field} must be a non-empty printable string")
    return value


def _boolean(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def _integer(value: Any, field: str, minimum: int, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{field} must be an integer within its allowed range")
    return value


def _number(
    value: Any, field: str, *, minimum: float = 0.0, maximum: float | None = None,
) -> int | float | None:
    if value is None:
        return None
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{field} must be a finite number within its allowed range")
    return value


def _timestamp(value: Any, field: str, now: datetime | None = None) -> str | None:
    if value is not None and availability._parse_iso_dt(value, now.tzinfo if now else None) is None:
        raise ValueError(f"{field} must be an ISO timestamp")
    return value


def _schema(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError("schema must map strings to strings")
    return dict(value)


def _item_id(raw: Any) -> str:
    item_id = raw.get("id") if isinstance(raw, dict) else None
    if not isinstance(item_id, str) or ITEM_ID_RE.fullmatch(item_id) is None:
        raise ValueError("quota track item must have a valid id")
    return item_id


def _baseline_mode(value: Any) -> str | None:
    if value is not None and (not isinstance(value, str) or value not in BASELINE_MODES):
        raise ValueError("baseline_mode must be high_water, fixed or null")
    return value


def _item_specs(track: str, raw: list, *, defaults: dict | None = None):
    if not isinstance(raw, list) or len(raw) > MAX_TRACK_ITEMS:
        raise ValueError(f"{track} must be a list of at most {MAX_TRACK_ITEMS} items")
    seen = set()
    for entry in raw:
        item_id = _item_id(entry)
        if item_id in seen:
            raise ValueError(f"{track} contains a duplicate item id")
        seen.add(item_id)
        merged = dict(defaults.get(item_id, {}), **entry) if defaults is not None else entry
        label = merged.get("label", item_id if defaults is not None else None)
        spec = {
            "id": item_id,
            "label": _nonempty_text(label, "label"),
            "blocking": _boolean(merged.get("blocking", False), "blocking"),
        }
        if track == "cycles":
            mode = merged.get("mode", "remaining")
            if mode not in CYCLE_MODES:
                raise ValueError("cycle mode must be remaining or used")
            spec.update(mode=mode, unit=_nonempty_text(merged.get("unit", "%"), "unit"))
            if merged.get("period_label") is not None:
                spec["period_label"] = _optional_text(merged["period_label"], "period_label")
            if merged.get("window_sec") is not None:
                spec["window_sec"] = _integer(merged["window_sec"], "window_sec", 1)
        else:
            kind = merged.get("kind", "spend")
            if kind not in BUDGET_KINDS:
                raise ValueError("budget kind must be spend, balance, credits or tokens")
            spec.update(kind=kind, unit=_nonempty_text(merged.get("unit"), "unit", 16))
            baseline_mode = _baseline_mode(merged.get("baseline_mode"))
            if baseline_mode is not None:
                spec["baseline_mode"] = baseline_mode
        fields = merged.get("fields")
        if fields is not None:
            if not isinstance(fields, list) or not all(isinstance(field, str) for field in fields):
                raise ValueError("fields must be a list of strings")
            spec["fields"] = list(fields)
        if merged.get("schema") is not None:
            spec["schema"] = _schema(merged["schema"])
        yield spec, entry


def _track_spec(track: str, raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "none":
        return None
    key = _TRACK_ENTRIES[track]
    if isinstance(raw, list):
        raw = {key: raw}
    if not isinstance(raw, dict):
        raise ValueError(f"{track} must be an object, a list, or none")
    if not _boolean(raw.get("enabled", True), f"{track}.enabled"):
        return None
    spec = {"enabled": True, key: [item for item, _ in _item_specs(track, raw.get(key, []))]}
    if raw.get("schema") is not None:
        spec["schema"] = _schema(raw["schema"])
    return spec


def parse_arc_slot(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        parts = raw.split(":")
        if len(parts) not in (2, 3):
            raise ValueError("arc slot must use track:id[:display]")
        raw = dict(zip(("track", "id", "display"), parts))
    if not isinstance(raw, dict) or set(raw) - {"track", "id", "display", "label", "unit"}:
        raise ValueError("arc slot must specify track and id and may specify display, label and unit")
    _reject_secrets(raw, "arc slot")
    track = raw.get("track")
    if track not in ("cycles", "budget"):
        raise ValueError("arc slot track must be cycles or budget")
    slot = {"track": track, "id": _item_id(raw)}
    if "display" in raw:
        display = raw["display"]
        if display not in ARC_DISPLAY_MODES:
            raise ValueError("arc slot display must be remaining or used")
        slot["display"] = display
    for key, limit in (("label", 40), ("unit", 16)):
        if key in raw:
            slot[key] = _nonempty_text(raw[key], f"arc slot {key}", limit)
    return slot


def _arcs_spec(raw: Any, tracks: dict[str, Any]) -> dict[str, dict[str, Any] | None] | None:
    if raw is None or raw == "auto":
        return None
    if raw == "none":
        raw = []
    if isinstance(raw, list):
        if len(raw) > 2:
            raise ValueError("arcs may bind at most 2 primary slots (top and bottom); extra items remain in detailed view")
        slots = dict(zip(("top", "bottom"), map(parse_arc_slot, raw)))
        top, bottom = slots.get("top"), slots.get("bottom")
    elif isinstance(raw, dict) and not set(raw) - {"top", "bottom"}:
        top, bottom = (
            None if raw.get(position) in (None, "none") else parse_arc_slot(raw[position])
            for position in ("top", "bottom")
        )
    else:
        raise ValueError("arcs must be auto, none, a slot list, or a top/bottom object")
    if top is None and bottom is not None:
        raise ValueError("single arc must be bound to top")
    for slot in (top, bottom):
        if slot is not None and tracks.get(slot["track"]) is None:
            raise ValueError(f"arc slot refers to a disabled track: {slot['track']}")
    if top is not None and bottom is not None:
        if (top["track"], top["id"]) == (bottom["track"], bottom["id"]):
            raise ValueError("arcs cannot bind the same track item twice")
    return {"top": top, "bottom": bottom}


def _command_spec(raw: Any) -> dict[str, Any]:
    if isinstance(raw, list):
        raw = {"argv": raw}
    if not isinstance(raw, dict) or set(raw) - {"argv", "timeout_sec", "cwd"}:
        raise ValueError("command must specify argv and may specify timeout_sec and cwd")
    argv = validate_probe_argv(raw.get("argv"))
    timeout = _number(
        raw.get("timeout_sec", 5.0), "command.timeout_sec", minimum=1, maximum=MAX_PROBE_TIMEOUT_SEC,
    )
    if timeout is None:
        raise ValueError("command.timeout_sec must be a number")
    cwd = raw.get("cwd")
    if cwd is not None:
        cwd = _nonempty_text(cwd, "command.cwd")
        if "{" in cwd or "}" in cwd:
            raise ValueError("command.cwd must be a static directory")
    return {"argv": argv, "timeout_sec": float(timeout), "cwd": cwd}


def _provider_spec(pid: str, raw: Any) -> dict[str, Any]:
    _check_custom_id(pid)
    if not isinstance(raw, dict):
        raise ValueError("quota provider must be an object")
    _reject_secrets({key: value for key, value in raw.items() if key != "arcs"}, "quota provider configuration")
    if "env" in raw:
        raise ValueError("quota providers cannot supply an environment")
    if raw.get("id", pid) != pid:
        raise ValueError("quota provider ID must match its registry key")
    mode = raw.get("mode")
    if mode not in ("push", "command"):
        raise ValueError("quota provider mode must be push or command")
    command = raw.get("command")
    if mode == "command":
        command = _command_spec(command)
    elif command is not None:
        raise ValueError("push providers cannot specify a command")
    default_ttl = DEFAULT_PUSH_TTL_SEC if mode == "push" else DEFAULT_COMMAND_TTL_SEC
    tracks = raw.get("tracks", {})
    if not isinstance(tracks, dict):
        raise ValueError("tracks must be an object")
    normalized_tracks = {track: _track_spec(track, tracks.get(track)) for track in _TRACK_ENTRIES}
    return {
        "id": pid,
        "label": _nonempty_text(raw.get("label", pid), "label", 64),
        "mode": mode,
        "description": _optional_text(raw.get("description"), "description", 300),
        "how_to_fetch": _optional_text(raw.get("how_to_fetch"), "how_to_fetch", 400),
        "command": command,
        "ttl_sec": _integer(raw.get("ttl_sec", default_ttl), "ttl_sec", 0, 2592000),
        "tracks": normalized_tracks,
        "arcs": _arcs_spec(raw.get("arcs"), normalized_tracks),
        "updated_at": _timestamp(raw.get("updated_at"), "updated_at"),
    }


def read_custom_providers(root: Path) -> dict[str, dict[str, Any]]:
    """Read the atomically replaced provider registry without taking a lock."""
    path = registry.safe_path(root, PROVIDERS_FILENAME)
    try:
        with registry.public_file(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1
            or not isinstance(data.get("providers"), dict)):
        raise ValueError(f"invalid {PROVIDERS_FILENAME}")
    return {pid: _provider_spec(pid, spec) for pid, spec in data["providers"].items()}


def is_known_provider(root: Path, pid: str) -> bool:
    return pid in BUILTIN_PROVIDER_IDS or (is_valid_provider_id(pid) and pid in read_custom_providers(root))


def list_providers(root: Path) -> list[dict[str, Any]]:
    custom = read_custom_providers(root)
    return [*builtin_providers().values(), *(custom[pid] for pid in sorted(custom))]


def get_provider(root: Path, pid: str) -> dict[str, Any] | None:
    if not is_valid_provider_id(pid):
        return None
    if pid in BUILTIN_PROVIDER_IDS:
        return builtin_providers()[pid]
    return read_custom_providers(root).get(pid)


def ensure_known_provider(root: Path, pid: str) -> dict[str, Any]:
    spec = get_provider(root, pid)
    if spec is None:
        raise ValueError("unknown quota provider")
    return spec


def _write_providers(root: Path, providers: dict[str, dict[str, Any]]) -> None:
    registry.write_json(registry.safe_path(root, PROVIDERS_FILENAME), {"v": 1, "providers": providers})


def register_provider(root: Path, pid: str, raw_spec: Any, *, overwrite: bool = False) -> dict[str, Any]:
    spec = _provider_spec(pid, raw_spec)
    spec["updated_at"] = schema.now_iso()
    with _maybe_locked(root):
        providers = read_custom_providers(root)
        if pid in providers and not overwrite:
            raise ValueError(f"quota provider {pid} is already registered")
        providers[pid] = spec
        _write_providers(root, providers)
    return spec


def set_provider_arcs(root: Path, pid: str, raw_arcs: Any) -> dict[str, Any]:
    _check_custom_id(pid)
    with _maybe_locked(root):
        providers = read_custom_providers(root)
        if pid not in providers:
            raise ValueError("unknown quota provider")
        spec = providers[pid]
        spec["arcs"] = _arcs_spec(raw_arcs, spec["tracks"])
        spec["updated_at"] = schema.now_iso()
        _write_providers(root, providers)
    return spec


def remove_provider(root: Path, pid: str, *, reset_agents: bool = False) -> bool:
    _check_custom_id(pid)
    with registry.transaction(root) as agents:
        providers = read_custom_providers(root)
        if pid not in providers:
            return False
        refs = sorted(agent for agent, row in agents.items() if row["quota_provider"] == pid)
        if refs and not reset_agents:
            raise ValueError(f"quota provider {pid} is used by {', '.join(refs)}")
        if refs:
            updated = {agent: dict(agents[agent], quota_provider="none") for agent in refs}
            registry.write_json(registry.safe_path(root, "agents.json"), [
                updated.get(agent, row) for agent, row in agents.items()
            ])
            agents.update(updated)
        del providers[pid]
        _write_providers(root, providers)
    return True


def _validate_json_data(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("quota JSON keys must be strings")
            _validate_json_data(item)
    elif isinstance(value, list):
        for item in value:
            _validate_json_data(item)
    elif type(value) in (int, float):
        _number(value, "quota JSON number", minimum=-math.inf)
    elif value is not None and not isinstance(value, (str, bool)):
        raise ValueError("quota snapshot must contain only JSON data")


def _percent(numerator: int | float, limit: int | float, *, cycle: bool) -> float:
    pct = numerator / limit * 100.0
    return round(_number(pct, "derived percentage", minimum=0 if cycle else -math.inf,
                         maximum=100 if cycle else None), 2)


def _cycle_values(raw: dict[str, Any]) -> dict[str, Any]:
    used = _number(raw.get("used"), "used")
    limit = _number(raw.get("limit"), "limit")
    used_pct = _number(raw.get("used_pct"), "used_pct", maximum=100)
    remaining_pct = _number(raw.get("remaining_pct"), "remaining_pct", maximum=100)
    if used_pct is None and remaining_pct is None and used is not None and limit:
        used_pct = _percent(used, limit, cycle=True)
    if used_pct is None and remaining_pct is not None:
        used_pct = round(100.0 - remaining_pct, 2)
    if remaining_pct is None and used_pct is not None:
        remaining_pct = round(100.0 - used_pct, 2)
    values = dict(used=used, limit=limit, used_pct=used_pct, remaining_pct=remaining_pct)
    if raw.get("groups") is not None:
        if not isinstance(raw["groups"], list):
            raise ValueError("groups must be a list")
        _validate_json_data(raw["groups"])
        values["groups"] = raw["groups"]
    return values


def _budget_values(
    raw: dict[str, Any], kind: str, *, baseline_mode: str | None = None,
    prev_item: dict[str, Any] | None = None, reset_baseline: bool = False,
) -> dict[str, Any]:
    used = _number(raw.get("used"), "used")
    remaining = _number(raw.get("remaining"), "remaining")
    limit = _number(raw.get("limit"), "limit")
    used_pct = _number(raw.get("used_pct"), "used_pct", minimum=-math.inf)
    remaining_pct = _number(raw.get("remaining_pct"), "remaining_pct", minimum=-math.inf)
    effective_mode = _baseline_mode(raw.get("baseline_mode")) or _baseline_mode(baseline_mode)
    if effective_mode is None:
        effective_mode = "high_water" if kind == "balance" and limit is None else "fixed"
    if effective_mode == "high_water" and remaining is not None:
        prev_baseline = None
        if not reset_baseline and isinstance(prev_item, dict):
            candidate = prev_item.get("baseline")
            if candidate is None:
                candidate = prev_item.get("limit")
            try:
                prev_baseline = _number(candidate, "previous baseline")
            except ValueError:
                pass  # Ignore invalid data in an existing snapshot.
        baseline = max(value for value in (prev_baseline, limit, remaining) if value is not None)
        if baseline > 0:
            remaining_pct = round(100.0 * remaining / baseline, 2)
            if not math.isfinite(remaining_pct):
                remaining_pct = _percent(remaining, baseline, cycle=False)
            used = round(max(0.0, baseline - remaining), 4)
            used_pct = round(max(0.0, min(100.0, 100.0 - remaining_pct)), 2)
        else:
            remaining_pct, used, used_pct = 0.0, 0.0, None
        return dict(used=used, remaining=remaining, limit=baseline, baseline=baseline,
                    used_pct=used_pct, remaining_pct=remaining_pct, baseline_mode=effective_mode)

    if limit is not None:
        if remaining is None and used is not None:
            remaining = round(limit - used, 4)
        elif used is None and remaining is not None and kind == "spend":
            used = round(limit - remaining, 4)
    if limit:
        if used is not None:
            used_pct = _percent(used, limit, cycle=False)
        if remaining is not None:
            remaining_pct = _percent(remaining, limit, cycle=False)
        if used_pct is None and remaining_pct is not None:
            used_pct = round(100.0 - remaining_pct, 2)
    return dict(used=used, remaining=remaining, limit=limit, used_pct=used_pct,
                remaining_pct=remaining_pct, baseline_mode=effective_mode)


def _snapshot_track(
    track: str, spec: dict | None, raw: Any, now: datetime, *,
    previous_items: dict[str, dict[str, Any]] | None = None, reset_baseline: bool = False,
) -> list | None:
    if spec is None:
        return None
    declared = {item["id"]: item for item in spec[_TRACK_ENTRIES[track]]}
    items = []
    for item, entry in _item_specs(track, [] if raw is None else raw, defaults=declared):
        item["reset_at"] = _timestamp(entry.get("reset_at"), "reset_at", now)
        item["note"] = _optional_text(entry.get("note"), "note")
        if track == "cycles":
            item.update(_cycle_values(entry))
        else:
            item_id = item["id"]
            item.update(_budget_values(
                entry, item["kind"], baseline_mode=declared.get(item_id, {}).get("baseline_mode"),
                prev_item=(previous_items or {}).get(item_id), reset_baseline=reset_baseline,
            ))
        items.append(item)
    return items


def normalize_snapshot(
    provider_spec: dict[str, Any], raw: Any, *, now: datetime | None = None, source: str = "push",
    previous_snapshot: dict[str, Any] | None = None, reset_baseline: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("quota snapshot must be an object")
    moment = availability._now_local(now)
    extra = raw.get("extra")
    if extra is not None:
        if not isinstance(extra, dict) or len(extra) > 16:
            raise ValueError("extra must be an object with at most 16 items")
        _validate_json_data(extra)
    stamp = _timestamp(raw.get("updated_at"), "updated_at", moment)
    snapshot = {
        "source": source,
        "available": _boolean(raw.get("available", True), "available"),
        "updated_at": stamp or moment.isoformat(),
        "plan_type": _optional_text(raw.get("plan_type"), "plan_type"),
        "status_note": _optional_text(raw.get("status_note"), "status_note"),
        "extra": extra,
    }
    previous_budget = (previous_snapshot or {}).get("budget")
    previous_items = {
        item["id"]: item for item in previous_budget
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    } if isinstance(previous_budget, list) else None
    for track in _TRACK_ENTRIES:
        snapshot[track] = _snapshot_track(
            track, provider_spec["tracks"][track], raw.get(track), moment,
            previous_items=previous_items if track == "budget" else None, reset_baseline=reset_baseline,
        )
    return _redact_snapshot_strings(snapshot)


def _snapshot_path(root: Path, agent: str) -> Path:
    if not is_valid_provider_id(agent):
        raise ValueError("invalid Agent ID")
    return registry.safe_path(root, f"{SNAPSHOT_DIRNAME}/{agent}.json")


def _write_snapshot(root: Path, agent: str, snapshot: dict[str, Any]) -> None:
    path = _snapshot_path(root, agent)
    with registry.directory_fd(path.parent, create=True):
        registry.write_json(path, _redact_snapshot_strings(snapshot))


def read_snapshot(root: Path, agent: str) -> dict[str, Any] | None:
    try:
        with registry.public_file(_snapshot_path(root, agent), encoding="utf-8") as stream:
            snapshot = json.load(stream)
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def clear_snapshot(root: Path, agent: str) -> bool:
    with _maybe_locked(root):
        path = _snapshot_path(root, agent)
        try:
            with registry.directory_fd(path.parent) as parent:
                os.unlink(path.name, dir_fd=parent)
        except FileNotFoundError:
            return False
    return True


def _agent_provider(root: Path, agents: dict, agent: str) -> dict[str, Any]:
    if agent not in agents:
        raise ValueError("unknown Agent")
    return ensure_known_provider(root, agents[agent]["quota_provider"])


def report_snapshot(
    root: Path, agent: str, raw: Any, *, now: datetime | None = None, reset_baseline: bool = False,
) -> dict[str, Any]:
    with registry.transaction(root) as agents:
        spec = _agent_provider(root, agents, agent)
        if spec["id"] in BUILTIN_PROVIDER_IDS:
            raise ValueError("report requires a custom quota provider")
        previous = read_snapshot(root, agent)
        if reset_baseline or (previous and previous.get("provider_id") != spec["id"]):
            previous = None
        snapshot = normalize_snapshot(
            spec, raw, now=now, previous_snapshot=previous, reset_baseline=reset_baseline,
        )
        snapshot["provider_id"] = spec["id"]
        _write_snapshot(root, agent, snapshot)
    return snapshot


def is_snapshot_stale(
    snapshot: dict[str, Any] | None, provider_spec: dict[str, Any], *, now: datetime | None = None,
) -> bool:
    ttl = provider_spec.get("ttl_sec", 0)
    if not snapshot or not ttl:
        return False
    moment = availability._now_local(now)
    updated = availability._parse_iso_dt(snapshot.get("updated_at"), moment.tzinfo)
    return updated is not None and (moment - updated).total_seconds() > ttl


def _probe_command(
    root: Path, agent: str, spec: dict[str, Any], now: datetime, *,
    previous_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command = spec["command"]
    substitutions = {"{agent}": agent, "{root}": str(root.absolute())}
    argv = [_PLACEHOLDER_RE.sub(lambda match: substitutions[match[0]], arg) for arg in command["argv"]]
    result = subprocess.run(
        argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=root / (command["cwd"] or "."), timeout=command["timeout_sec"], check=False,
    )
    if len(result.stdout) > MAX_PROBE_STDOUT_BYTES:
        raise ValueError(f"quota probe stdout exceeds {MAX_PROBE_STDOUT_BYTES} bytes")
    if result.returncode:
        stderr = _redact_text(result.stderr.decode("utf-8", errors="replace")).strip()[:400]
        raise ValueError(f"quota probe exited with status {result.returncode}" + (f" ({stderr})" if stderr else ""))
    try:
        raw = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise ValueError("quota probe returned invalid JSON") from None
    return normalize_snapshot(spec, raw, now=now, source="command", previous_snapshot=previous_snapshot)


def probe_agent(root: Path, agent: str, *, now: datetime | None = None) -> dict[str, Any]:
    moment = availability._now_local(now)
    with registry.transaction(root) as agents:
        spec = _agent_provider(root, agents, agent)
        if spec["mode"] != "command":
            raise ValueError("refresh requires a command quota provider")
        previous = read_snapshot(root, agent)

    previous_for_provider = previous if previous and previous.get("provider_id") == spec["id"] else None
    try:
        snapshot = _probe_command(root, agent, spec, moment, previous_snapshot=previous_for_provider)
        last_error = None
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as exc:
        snapshot = (dict(previous_for_provider) if previous_for_provider else
                    dict(source="command", available=False, updated_at=None, cycles=None, budget=None))
        last_error = _redact_text(str(exc))[:500]
    snapshot.update(provider_id=spec["id"], last_error=last_error, last_probe_at=moment.isoformat())
    snapshot = _redact_snapshot_strings(snapshot)

    with registry.transaction(root) as agents:
        current = read_snapshot(root, agent)
        binding = agents.get(agent, {}).get("quota_provider")
        if current != previous or binding != spec["id"] or get_provider(root, binding) != spec:
            # A report, clear, or configuration change superseded this probe.
            return current if current and binding == current.get("provider_id") else {}
        _write_snapshot(root, agent, snapshot)
    return snapshot


def _resolve_arcs(spec: dict[str, Any], tracks_payload: dict[str, Any]) -> dict[str, Any]:
    arcs = spec.get("arcs")
    if arcs == {"top": None, "bottom": None}:
        return {"mode": "none", "top": None, "bottom": None}

    declared = {
        track: {item["id"]: item for item in (spec["tracks"][track] or {}).get(entries, [])}
        for track, entries in _TRACK_ENTRIES.items()
    }
    live = {
        track: {
            item["id"]: item for item in tracks_payload[track] or []
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        for track in _TRACK_ENTRIES
    }

    def resolve(slot: dict[str, Any] | None) -> dict[str, Any] | None:
        if slot is None:
            return None
        track, item_id = slot["track"], slot["id"]
        live_item = live[track].get(item_id)
        reading = live_item or {}
        definition = declared[track].get(item_id, {})
        kind = reading.get("kind") or definition.get("kind")
        display = slot.get("display")
        if display is None:
            if track == "cycles":
                display = reading.get("mode") or definition.get("mode") or "remaining"
            else:
                display = "used" if kind == "spend" else "remaining"
        remaining_pct, used_pct = reading.get("remaining_pct"), reading.get("used_pct")
        pct = used_pct if display == "used" else remaining_pct
        if type(pct) not in (int, float) or (isinstance(pct, float) and math.isnan(pct)):
            pct = None
        else:
            pct = round(float(max(0.0, min(100.0, pct))), 2)
        return {
            "track": track,
            "id": item_id,
            "label": slot.get("label") or reading.get("label") or definition.get("label") or item_id,
            "display": display,
            "pct": pct,
            "remaining_pct": remaining_pct,
            "used_pct": used_pct,
            "unit": slot.get("unit") or reading.get("unit") or definition.get("unit"),
            "kind": kind,
            "baseline_mode": reading.get("baseline_mode") or definition.get("baseline_mode"),
            "missing": live_item is None,
        }

    if isinstance(arcs, dict):
        return {"mode": "explicit", "top": resolve(arcs.get("top")), "bottom": resolve(arcs.get("bottom"))}
    candidates = live if any(live.values()) else declared
    slots = [{"track": track, "id": item_id} for track, items in candidates.items() for item_id in items]
    top, bottom = (slots + [None, None])[:2]
    return {"mode": "auto", "top": resolve(top), "bottom": resolve(bottom)}


def _quota_tracks(
    spec: dict[str, Any], snapshot: dict[str, Any] | None, *, now: datetime | None = None,
    probing: bool = False,
) -> dict[str, Any]:
    sample = snapshot or {}
    tracks = {
        "provider_id": spec["id"],
        "provider_label": spec["label"],
        "mode": spec["mode"],
        "available": sample.get("available") is True,
        "stale": is_snapshot_stale(sample, spec, now=now),
        "updated_at": sample.get("updated_at"),
        "ttl_sec": spec.get("ttl_sec"),
        "plan_type": sample.get("plan_type"),
        "status_note": sample.get("status_note"),
        "how_to_fetch": spec.get("how_to_fetch"),
        "last_error": sample.get("last_error"),
        "probing": bool(probing),
        "schema": {},
    }
    for track, track_spec in spec["tracks"].items():
        tracks[track] = None if track_spec is None else sample.get(track) or []
        tracks["schema"][track] = track_spec.get("schema") if track_spec else None
    tracks["arcs"] = _resolve_arcs(spec, tracks)
    return tracks


def is_probing(root: Path, agent: str) -> bool:
    key = (str(root.resolve()), agent)
    with _probe_lock:
        thread = _probe_threads.get(key)
        return thread is not None and thread.is_alive()


def wait_for_probes(timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    with _probe_lock:
        threads = list(_probe_threads.values())
    for thread in threads:
        if thread is not threading.current_thread() and thread.is_alive():
            thread.join(max(0.0, deadline - time.monotonic()))


def reset_runtime_state() -> None:
    wait_for_probes(timeout=2.0)
    with _probe_lock:
        for key, thread in list(_probe_threads.items()):
            if not thread.is_alive():
                del _probe_threads[key]


def _start_background_probe(root: Path, agent: str) -> bool:
    key = (str(root.resolve()), agent)

    def run() -> None:
        try:
            probe_agent(root, agent)
        except Exception:
            pass
        finally:
            with _probe_lock:
                if _probe_threads.get(key) is threading.current_thread():
                    del _probe_threads[key]

    with _probe_lock:
        existing = _probe_threads.get(key)
        if existing is not None and existing.is_alive():
            return False
        thread = threading.Thread(target=run, name=f"collab-quota-{agent}", daemon=True)
        thread.start()
        _probe_threads[key] = thread
    return True


def resolve_agent_quota(
    root: Path, agent: str, provider_id: str, *, now: datetime | None = None,
    allow_command: bool = False, force_refresh: bool = False, background_command: bool = False,
) -> dict[str, Any]:
    moment = availability._now_local(now)
    if provider_id in BUILTIN_PROVIDER_IDS:
        return builtin_tracks(provider_id, availability._live_for_provider(provider_id, root=root, now=moment))
    spec = ensure_known_provider(root, provider_id)
    snapshot = read_snapshot(root, agent) or {}
    if snapshot.get("provider_id") != provider_id:
        snapshot = {}
    if spec["mode"] == "command":
        last_probe = availability._parse_iso_dt(snapshot.get("last_probe_at"), moment.tzinfo)
        in_backoff = last_probe is not None and (moment - last_probe).total_seconds() < ERROR_BACKOFF_SEC
        needs_probe = not snapshot.get("updated_at") or is_snapshot_stale(snapshot, spec, now=moment)
        if force_refresh or (allow_command and needs_probe and not in_backoff):
            if background_command and not force_refresh:
                _start_background_probe(root, agent)
                return _quota_tracks(spec, snapshot, now=moment, probing=True)
            refreshed = probe_agent(root, agent, now=moment)
            snapshot = refreshed if refreshed.get("provider_id") == provider_id else {}
    return _quota_tracks(spec, snapshot, now=moment, probing=is_probing(root, agent))


def builtin_tracks(provider_id: str, live_payload: dict[str, Any] | None) -> dict[str, Any]:
    spec = builtin_providers()[provider_id]
    live = live_payload or {}
    available = provider_id != "none" and live.get("available") is True
    snapshot = {
        "available": available,
        "updated_at": live.get("updated_at") if available else None,
        "plan_type": live.get("plan_type") if available else None,
        "status_note": live.get("quota_note") or live.get("status_note"),
    }
    if spec["tracks"]["cycles"] is not None:
        windows = []
        for window in spec["tracks"]["cycles"]["windows"]:
            suffix = window["id"]
            remaining = live.get(f"quota_{suffix}_remaining_pct") if available else None
            reset = live.get(f"reset_{suffix}_at") if available else None
            if reset is None and available and suffix == "5h":
                reset = live.get("reset_at")
            item = dict(window, remaining_pct=remaining, reset_at=reset,
                        used_pct=round(100.0 - remaining, 2) if isinstance(remaining, (int, float)) else None)
            if provider_id == "agy" and suffix == "5h":
                item["groups"] = live.get("groups") or [] if available else []
            windows.append(item)
        snapshot["cycles"] = windows
    return _quota_tracks(spec, _redact_snapshot_strings(snapshot), probing=bool(live.get("probing")))
