"""Page by call before loading any job content or delivery bodies."""

from __future__ import annotations

import json

from collab.peer_model import identifier, require, text

FIELDS = ("origin,call_id,run_id,peer,plan,state,reason,started,cancelling,"
          "created,updated,acked,review,rowid")
PAGE_SIZE = 50


def rows(db, local, todo_clause, before=None, *, todo=False, grouped=False,
         device=None, direction=None, query=None, window=None):
    limit = before if before is not None else 2**63 - 1
    require(type(limit) is int and 0 < limit < 2**63, "翻页参数无效")
    filters = []
    values = []
    if device:
        filters.append("peer=?")
        values.append(identifier(device))
    if direction:
        require(direction in ("in", "out"), "请选择发出或收到的工单")
        filters.append("origin=?" if direction == "out" else "origin<>?")
        values.append(local)
    # Only search the saved title and IDs, not file data, model responses, or private notes.
    if query:
        needle = text(query).strip().casefold()

        def matches(plan):
            item = json.loads(plan)
            return needle in item["subject"].casefold() or (
                len(needle) >= 4 and (needle in item["call_id"] or needle in item["run_id"]))

        db.create_function("collab_matches", 1, matches)
        filters.append("collab_matches(plan)")
    if todo:
        filters.append("(" + todo_clause + ")")
        values.extend((local, local))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    if window is not None:
        require(grouped and before is None, "历史工单按折叠分组加载")
        # Filter first, then select one representative per call. Do not read any
        # content/result blobs, or decode old plans unless a recipient filter needs them.
        column = ",plan" if window.to else ""
        candidates = db.execute(
            "SELECT rowid,created,origin,call_id,state,cancelling" + column +
            " FROM jobs WHERE rowid IN (SELECT max(rowid) FROM jobs" + where + " GROUP BY origin,call_id)", values)
        chosen = window.select(candidates)
        found = {}
        for start in range(0, len(chosen), 400):
            ids = chosen[start:start + 400]
            sql = ("SELECT " + FIELDS + ", (SELECT count(*) FROM jobs AS prior "
                   "WHERE prior.origin=jobs.origin AND prior.call_id=jobs.call_id) AS round_count "
                   "FROM jobs WHERE rowid IN (" + ",".join("?" for _ in ids) + ")")
            found.update((r["rowid"], r) for r in db.execute(sql, ids))
        return [found[i] for i in chosen]
    if grouped:
        # Choose the latest matching retry first. A cursor cannot split a call across pages.
        sql = ("SELECT " + FIELDS + ", (SELECT count(*) FROM jobs AS prior "
               "WHERE prior.origin=jobs.origin AND prior.call_id=jobs.call_id) AS round_count "
               "FROM jobs WHERE rowid IN (SELECT max(rowid) FROM jobs" + where + " GROUP BY origin,call_id)")
    else:
        sql = "SELECT " + FIELDS + " FROM jobs" + where
    if before is not None:
        sql += (" AND " if grouped or where else " WHERE ")
        sql += "(created,rowid) < (SELECT created,rowid FROM jobs WHERE rowid=?)"
        values.append(before)
    return db.execute(sql + " ORDER BY created DESC,rowid DESC LIMIT ?", (*values, PAGE_SIZE + 1)).fetchall()
