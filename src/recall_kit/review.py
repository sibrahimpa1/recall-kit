"""Contradictions: group them, decide them, and take a decision back.

A decision never edits or deletes text. Keeping one version, merging two or calling both true only
moves links and states, so every step is recorded as an operation (ids and states, no content) and
can be undone while nothing newer has built on it.
"""

from __future__ import annotations

import json
import secrets
from typing import TYPE_CHECKING, Any

from .models import Memory, utcnow
from .safety import differences, screen

if TYPE_CHECKING:
    from .store import MemoryStore

STATE = (
    "status",
    "superseded_by",
    "supersedes",
    "updated",
    "quarantined",
    "quarantine_reason",
    "pending_supersedes",
)
UNDOABLE = ("remember", "correct", "approve", "keep", "merge", "both")


def state(m: Memory) -> dict[str, Any]:
    return {f: (list(v) if isinstance(v := getattr(m, f), list) else v) for f in STATE}


# ---- the review queue ------------------------------------------------------------------------
def groups(store: MemoryStore) -> list[dict[str, Any]]:
    """Conflicting pairs joined into one question each ("is it 20, 25 or 30 hours?")."""
    links: dict[str, set[str]] = {}
    found: dict[str, str] = {}
    mems: dict[str, Memory] = {}
    for a, b, when in store.index.conflicts():
        ma, mb = store._try(a), store._try(b)
        if not ma or not mb or ma.status != "active" or mb.status != "active":
            continue
        mems |= {a: ma, b: mb}
        links.setdefault(a, set()).add(b)
        links.setdefault(b, set()).add(a)
        for i in (a, b):
            found[i] = max(found.get(i, ""), when)
    out, seen = [], set()
    for start in sorted(links, key=lambda i: mems[i].updated, reverse=True):
        if start in seen:
            continue
        member, todo = set(), [start]
        while todo:
            cur = todo.pop()
            if cur not in member:
                member.add(cur)
                todo += links[cur]
        seen |= member
        ordered = sorted((mems[i] for i in member), key=lambda m: (m.updated, m.id), reverse=True)
        keep, why = suggest(ordered)
        out.append(
            {
                "ids": [m.id for m in ordered],
                "detected": max(found[i] for i in member),
                "memories": [store._item(m) for m in ordered],
                "differences": differences(ordered[-1].content, ordered[0].content),
                "suggested": keep.id if keep else None,
                "because": why,
            }
        )
    return out


def suggest(newest_first: list[Memory]) -> tuple[Memory | None, str]:
    """Newest wins, unless an older version was recorded with clearly more confidence."""
    newest = newest_first[0]
    surer = max(newest_first[1:], key=lambda m: m.confidence)
    if surer.confidence >= newest.confidence + 0.15:
        return (
            None,
            f"The older one was saved with more confidence ({surer.confidence:g} against {newest.confidence:g})",
        )
    days = _days_between(newest_first[1].updated, newest.updated)
    return newest, f"Newer by {days} day{'s' if days != 1 else ''}" if days else "Saved last"


def _days_between(a: str, b: str) -> int:
    from datetime import datetime

    first, last = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (a, b))
    return (last - first).days


def resolve(
    store: MemoryStore,
    ids: list[str],
    action: str,
    *,
    keep: str | None = None,
    content: str | None = None,
    source: str | None = None,
    reason: str | None = None,
    actor: str = "local",
) -> dict[str, Any]:
    """keep: one version replaces the others. merge: a new text replaces all of them.
    both: they do not contradict each other; never flag this pair again."""
    from .store import StoreError

    ids = list(dict.fromkeys(ids))
    if action not in ("keep", "merge", "both"):
        raise StoreError("action must be keep, merge or both")
    if len(ids) < 2:
        raise StoreError("a decision needs at least two memories")
    if action == "keep" and keep not in ids:
        raise StoreError("keep must be one of the ids")
    if action == "merge":
        content, source = store._checked(content or "", source or "", rationale=reason)
        if code := screen(content, source, reason):
            raise StoreError(f"the merged text was not saved: it looks like {code}")
        if buried := store.forgetter.is_forgotten(content):
            raise StoreError(store._refused(buried)["message"])
    with store.mutate(action):
        mems = [store.get(i) for i in ids]
        for m in mems:
            if m.status != "active" or m.quarantined:
                raise StoreError(f"{m.id} is no longer current; reload and look again")
        now = utcnow()
        before = {m.id: state(m) for m in mems}
        created: list[str] = []
        extra: dict[str, Any] = {}
        result: dict[str, Any] = {"status": "resolved", "action": action}
        if action == "both":
            for i, a in enumerate(ids):
                for b in ids[i + 1 :]:
                    store.dismiss(a, b)
                    store.index.drop_conflict(a, b)
            before = {}
            extra["pairs"] = ids
        else:
            if action == "keep":
                winner = next(m for m in mems if m.id == keep)
                losers = [m for m in mems if m.id != keep]
            else:
                newest = max(mems, key=lambda m: (m.updated, m.id))
                winner = Memory(
                    id=store.new_id(),
                    type=newest.type,
                    content=content or "",
                    source=source or "",
                    created=now,
                    updated=now,
                    confidence=max(m.confidence for m in mems),
                    tags=sorted({t for m in mems for t in m.tags}),
                    project=newest.project,
                    rationale=reason,
                )
                losers, created = mems, [winner.id]
            keys = {m.key for m in mems if m.key}
            if not winner.key and len(keys) == 1:  # the slot moves with the value
                winner.key = keys.pop()
                extra["took_key"] = winner.id
            store._replace(losers, winner, now)
            for m in [*losers, winner]:
                store.index.upsert(m)
            store.index.drop_conflicts(winner.id)
            for other in store._detect_conflicts(winner, exclude=set(ids)):
                store.index.add_conflict(winner.id, other, now)
            result |= {"id": winner.id, "superseded": [m.id for m in losers]}
        result["operation"] = store.record(action, actor, before=before, created=created, **extra)
        store.git.commit(f"{action} {' '.join(created or ids)}")
    return result


# ---- operations and undo -----------------------------------------------------------------------
def operations(store: MemoryStore, limit: int = 100) -> list[dict[str, Any]]:
    """Newest first, each with whether it can still be undone and, if not, why."""
    log = store.audit_log()
    undone = {e["undoes"] for e in log if e["action"] == "undo"}
    out = []
    for e in reversed(log):
        row = {k: e.get(k) for k in ("ts", "action", "ids", "actor", "op", "client", "receipt", "undoes")}
        if row["op"] and e["action"] not in UNDOABLE:
            row["op"] = None  # project edits log what they did under the same name
        elif row["op"]:
            blocked = "already undone" if e["op"] in undone else _blocked(store, e)
            row |= {"undoable": blocked is None, "blocked": blocked}
        out.append({k: v for k, v in row.items() if v is not None})
        if len(out) >= limit:
            break
    return out


def _blocked(store: MemoryStore, e: dict[str, Any]) -> str | None:
    for mem_id, was in e.get("after", {}).items():
        m = store._try(mem_id)
        if m is None:
            return "part of it was deleted"
        if {f: getattr(m, f) for f in was} != was:
            return "changed again since"
    for i in e.get("pairs", []):
        if store._try(i) is None:
            return "part of it was deleted"
    return None


def undo(store: MemoryStore, op_id: str, *, actor: str = "local", own_only: bool = False) -> dict[str, Any]:
    from .store import StoreError

    with store.mutate("undo"):
        log = store.audit_log()
        entry = next((e for e in log if e.get("op") == op_id and e["action"] in UNDOABLE), None)
        if entry is None or (own_only and entry["actor"] != actor):
            raise StoreError(f"operation {op_id} not found")
        if any(e.get("undoes") == op_id for e in log):
            raise StoreError("already undone")
        if why := _blocked(store, entry):
            raise StoreError(f"cannot undo: {why}")
        now = utcnow()
        touched: list[Memory] = []
        for mem_id, was in entry.get("before", {}).items():
            m = store.get(mem_id)
            for field, value in was.items():
                setattr(m, field, value)
            if entry.get("took_key") == mem_id:
                m.key = None
            touched.append(m)
        for mem_id in entry.get("created", []):
            # kept as a retracted version: hidden from recall, still found by `forget`
            m = store.get(mem_id)
            m.status, m.updated = "retracted", now
            touched.append(m)
        for m in touched:
            store._write(m)
        pairs = entry.get("pairs", [])
        for i, a in enumerate(pairs):
            for b in pairs[i + 1 :]:
                store.undismiss(a, b)
        store.audit("undo", [m.id for m in touched] or pairs, actor, undoes=op_id)
        store.git.commit(f"undo {op_id} ({entry['action']})")
        for m in touched:
            store.index.upsert(m)
            store.index.drop_conflicts(m.id)
        for mem_id in [m.id for m in touched if m.status == "active" and not m.quarantined] + pairs:
            for other in store._detect_conflicts(store.get(mem_id), exclude=set()):
                store.index.add_conflict(mem_id, other, now)
    return {"status": "undone", "operation": op_id, "action": entry["action"], "ids": entry["ids"]}


def new_op() -> str:
    return f"op_{secrets.token_hex(5)}"


def read_jsonl(path: Any) -> list[dict[str, Any]]:
    """Tolerates one torn last line, which is what a killed append leaves behind."""
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out
