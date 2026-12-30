"""Read-only HUD timeline. Page complete cards, never individual receipts or retries."""
from __future__ import annotations

import json
import os
import stat
import threading
import time

from collab import mail, projects, pulse, schema

WEEK = 7 * 86400
BATCH = 10


def _fields(obj, keys):
    return {k: obj[k] for k in keys.split() if k in obj}


def _header(msg):
    """Keep only the inbox fields required for ordering, filters, counters and receipt references."""
    header = _fields(msg, "id project kind from to subject created_at relates_to started_at finished_at "
                           "status exit_code active_run_id followup_acked_at accepted_run_ids")
    kind = msg.get("kind")
    block = msg.get(kind) if isinstance(kind, str) else None
    if kind == "call":
        call = block if isinstance(block, dict) else {}
        header["call"] = _fields(call, "cli model dispatch_mode")
        if isinstance(call.get("plan"), dict):
            header["call"]["plan"] = _fields(call["plan"], "action source")
        if call.get("output_path"):
            header["call"]["output_path"] = True
        runs = []
        for run in schema.get_call_runs(msg):
            entry = _fields(run, "run_id managed status created_at started_at finished_at acked_at")
            if isinstance(run.get("delivery"), dict):
                entry["delivery"] = _fields(run["delivery"], "delivery_id manifest_digest files")
            runs.append(entry)
        header["runs"] = runs
    elif kind in ("review", "reply", "report") and isinstance(block, dict):
        header[kind] = _fields(block, "target_id verdict run_id delivery_id manifest_digest")
    return header


def _signature(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("需要独立的普通文件")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class InboxIndex:
    """Per-server, bounded header cache. No persistent index or second copy of message bodies."""

    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()

    def pulse_header(self, path, info):
        # Public-file checks and fstat happen in the caller. The cache is replaced, not mutated.
        cached = self.cache.get(path)
        return cached[1] if cached and cached[0] == _signature(info) else None

    def scan(self, paths, token_count):
        result = {}
        with self.lock:
            folders = {}
            for path in paths:
                try:
                    if path.parent not in folders:
                        folders[path.parent] = not path.parent.is_symlink()
                    if not folders[path.parent]:
                        continue
                    stamp = _signature(path.lstat())
                    old = self.cache.get(path)
                    if old and old[0] == stamp:
                        result[path] = old
                    else:
                        with schema.registry.public_file(path, "rb") as stream:
                            stamp = _signature(os.fstat(stream.fileno()))
                            raw = stream.read()
                        msg = json.loads(raw.decode("utf8"))
                        if not isinstance(msg, dict):
                            continue
                        header = _header(msg)
                        header["_tokens"] = token_count(msg.get("stderr_tail"))
                        header["_pulse_sha"] = pulse._semantic_sha16(msg, raw)
                        result[path] = stamp, header
                except (OSError, ValueError):
                    continue
            self.cache = result if len(result) <= 16384 else dict(list(result.items())[-16384:])
        return result


def _groups(items, by_id):
    """Mirror groupMessages: explicit same-project edges and exact local video references only."""
    roots = {}
    groups = {}
    for start in items:
        current = start
        trail = {}
        while current and current["id"] not in roots:
            key = current["id"]
            if key in trail:
                for mid, item in trail.items():
                    roots[mid] = mid if item["kind"] == "call" else None
                break
            trail[key] = current
            parent_id = mail._parent_id(current)
            parent = by_id.get(parent_id)
            plan = (current.get("call") or {}).get("plan") or {}
            if not parent_id and plan.get("action") == "video.verify":
                ref = plan.get("source") or {}
                source = by_id.get(ref.get("call_id"))
                if (source and ((source.get("call") or {}).get("plan") or {}).get("action") == "video.render"
                        and any(run["run_id"] == ref.get("run_id") and run.get("delivery")
                                and all(run["delivery"].get(k) == ref.get(k) for k in ("delivery_id", "manifest_digest"))
                                for run in schema.get_call_runs(source))):
                    parent = source
            current = parent if parent and projects.project_of(parent) == projects.project_of(current) else None
        if start["id"] not in roots:
            root = roots.get(current["id"]) if current else None
            for mid, item in reversed(trail.items()):
                if not root and item["kind"] == "call":
                    root = mid
                roots[mid] = root
        groups.setdefault(roots.get(start["id"]) or start["id"], []).append(start)
    return groups


def _cursor(raw):
    if not raw or len(raw) > 512:
        raise ValueError("历史位置无效")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("历史位置无效") from None
    if (not isinstance(value, list) or len(value) != 2 or type(value[0]) not in (float, int)
            or not (-1e13 < value[0] < 1e13) or not isinstance(value[1], str) or not value[1].startswith(("l:", "p:"))):
        raise ValueError("历史位置无效")
    return tuple(value)


class Window:
    """One ordering across local threads and peer jobs. Cursors only select within a fresh filtered view."""

    def __init__(self, mode, cursor=None, *, index=None, mixed=None, pickup=None, item=None):
        if mode not in ("week", "older", "compact", "item") or (mode == "older" and not cursor):
            raise ValueError("历史范围无效")
        if (mode in ("compact", "item") and cursor) or (mode == "item") != bool(item):
            raise ValueError("历史参数冲突")
        self.mode = mode
        self.item = schema._check_id(item) if item else None
        self.cursor = _cursor(cursor) if cursor else None
        self.cutoff = time.time() - WEEK
        self.mixed, self.pickup = mixed, pickup
        self.index = index or InboxIndex()
        self.files = {}
        self.local = {}
        self.visible = set()
        self.counts = {}
        self.latest_id = None
        self.page = {}
        self.to = self.status = None

    def read(self, header):
        path, stamp = self.files[header["id"]]
        msg = schema.load_message(path)
        if msg.get("id") != header["id"] or _signature(path.lstat()) != stamp:
            raise ValueError("消息刚刚更新，请重试")
        return msg

    def collect(self, messages, by_id, matching, pending, kind, to, status, epoch, normalize):
        self.to, self.status = to, status
        for m in messages:
            if m["kind"] != "call" or m["id"] not in matching:
                continue
            state = normalize(m.get("status"))
            self.counts[state] = self.counts.get(state, 0) + 1
            self.latest_id = m["id"]
        if self.mode == "compact":
            return
        if self.mode == "item":
            self.visible = {self.item} & matching
            return
        if self.pickup:
            matching = matching.intersection(pending)
        if kind and kind != "call":
            groups = {m["id"]: [m] for m in messages if m["id"] in matching}
        else:
            groups = _groups(messages, by_id)

        def timestamp(msg):
            created = epoch(msg.get("created_at")) or 0
            if not self.mixed:
                return max(created, epoch(msg.get("started_at")) or 0, epoch(msg.get("finished_at")) or 0)
            runs = schema.get_call_runs(msg)
            if msg["kind"] == "call" and len(runs) > 1:
                return max(created, *(epoch(r.get("started_at")) or 0 for r in runs))
            return created

        for root, members in groups.items():
            if not any(m["id"] in matching for m in members):
                continue
            stamp = max(timestamp(m) for m in members if not self.mixed or m["id"] == root or m["kind"] == "call")
            self.local[(stamp, "l:" + root)] = [m["id"] for m in members]

    def select(self, peer_rows=()):
        """Return peer rowids. Only the chosen rows will have their plans and reviews loaded."""
        if self.mode == "item":
            return []
        keys = list(self.local)
        remote = {}
        for row in peer_rows:
            if self.mixed:
                state = "cancelling" if row["cancelling"] else {
                    "sending": "pending", "waiting": "pending", "queued": "pending",
                    "failed": "error", "uncertain": "error", "revoked": "cancelled",
                }.get(row["state"], row["state"])
                if (self.status and self.status != state) or (self.to and self.to != json.loads(row["plan"])["agent"]):
                    continue
                self.counts[state] = self.counts.get(state, 0) + 1
            if self.mode != "compact":
                key = (row["created"], "p:" + row["origin"] + "/" + row["call_id"])
                remote[key] = row["rowid"]
                keys.append(key)
        if self.mode == "compact":
            return []
        keys.sort(reverse=True)
        if self.mode == "older":
            keys = [key for key in keys if key <= self.cursor]
            end = min(BATCH, len(keys))
        else:
            floor = min((self.cutoff, ""), self.cursor) if self.cursor else (self.cutoff, "")
            end = next((i for i, key in enumerate(keys) if key < floor), len(keys))
        chosen = keys[:end]
        self.page = dict(next=json.dumps(keys[end]) if end < len(keys) else None,
                         count=min(BATCH, len(keys) - end),
                         through=json.dumps(chosen[-1]) if self.mode == "older" and chosen else None,
                         order=[k[1] for k in reversed(chosen)])
        for key in chosen:
            self.visible.update(self.local.get(key, ()))
        return [remote[key] for key in chosen if key in remote]
