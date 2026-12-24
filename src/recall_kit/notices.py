"""Recall notices: when a memory changes, the agents that were given the old version are told.

An agent that read "net-30" goes on using it after somebody corrects it to net-45: the text is still
in its context, or in what it wrote since. So the store remembers which client was given which
memory, and that client's next recall carries what has changed since.

`reads.sqlite` holds ids and times, never text, so a forgotten memory leaves nothing in it. It belongs
to this computer: it is not in git and not in backups.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from .models import Memory, utcnow

if TYPE_CHECKING:
    from .access import ClientStore
    from .store import MemoryStore

LIMIT = 10  # notices in one answer; the rest comes with the next one
SCHEMA = """
CREATE TABLE IF NOT EXISTS reads (
    client TEXT, id TEXT, seq INTEGER, first TEXT, last TEXT, times INTEGER, told TEXT,
    PRIMARY KEY (client, id)
);
"""
log = logging.getLogger("recall_kit")


class Notices:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.path = store.home / "reads.sqlite"

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.executescript(SCHEMA)
        except sqlite3.DatabaseError as exc:
            db.close()
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
                raise
            log.warning("the read log was damaged; starting a new one")
            self.path.unlink()
            db = sqlite3.connect(self.path, timeout=30)
            db.executescript(SCHEMA)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def rows(self, client: str | None = None, ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._db() as db:
            found = [dict(r) for r in db.execute("SELECT * FROM reads ORDER BY seq")]
        wanted = None if ids is None else set(ids)
        return [
            r
            for r in found
            if (client is None or r["client"] == client) and (wanted is None or r["id"] in wanted)
        ]

    # ---- writing -----------------------------------------------------------------------
    def record(self, client: str, ids: Iterable[str]) -> None:
        """This client has the current text of these memories now."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return
        now = utcnow()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")  # two processes must not take the same number
            seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM reads").fetchone()[0]
            db.executemany(
                "INSERT INTO reads VALUES (?, ?, ?, ?, ?, 1, NULL) ON CONFLICT (client, id) DO UPDATE SET"
                " seq=excluded.seq, last=excluded.last, times=times+1, told=NULL",
                [(client, i, seq, now, now) for i in ids],
            )

    def tell(self, client: str, ids: Iterable[str]) -> None:
        """This client knows what became of these."""
        now = utcnow()
        with self._db() as db:
            db.executemany("UPDATE reads SET told=? WHERE client=? AND id=?", [(now, client, i) for i in ids])

    # ---- what a client still has to hear -------------------------------------------------
    def _settled(self, client: ClientStore, ids: list[str]) -> set[str]:
        """The ones the index already shows as current and visible: most of them, without opening a file."""
        out = set()
        for start in range(0, len(ids), 500):
            part = ids[start : start + 500]
            marks = ",".join("?" * len(part))
            for r in self.store.index.rows(f"id IN ({marks})", tuple(part)):
                m = Memory(
                    r["id"], r["type"], "", "", "", "", project=r["project"], tags=json.loads(r["tags"])
                )
                if r["status"] == "active" and not r["quarantined"] and client.view.allows(m):
                    out.add(r["id"])
        return out

    def _change(
        self, client: ClientStore, row: dict[str, Any], seqs: dict[str, int]
    ) -> dict[str, Any] | None:
        """What became of one memory this client was given, or None when it has the current version."""
        gone = {"change": "withdrawn", "id": row["id"], "read": row["last"]}
        old = self.store._try(row["id"])
        if old is None:
            return gone
        now = self.store.head_of(old.id)
        if old.status == "retracted":  # undone: what it had replaced is current again
            back = [m for i in old.supersedes if (m := self.store._try(i)) and m.status == "active"]
            if len(back) != 1:
                return gone
            now = back[0]
        if now.status != "active" or now.quarantined or not client.view.allows(now):
            return gone
        if now.id == old.id or seqs.get(now.id, 0) > row["seq"]:
            return None
        out = {**gone, "change": "corrected", "now": client._item(self.store._item(now))}
        if client.view.allows(old):
            out["was"] = client.view.redact(old.content)[0]
        return out

    def pending(self, client: ClientStore, *, again: bool = False) -> list[dict[str, Any]]:
        """Changes this client has not heard of; with `again` also the ones it was told before."""
        rows = self.rows(client.view.client)
        seqs = {r["id"]: r["seq"] for r in rows}
        current = self._settled(client, [r["id"] for r in rows if again or not r["told"]])
        out = []
        for r in reversed(rows):
            if r["id"] in current or (r["told"] and not again):
                continue
            if change := self._change(client, r, {} if r["told"] else seqs):
                out.append({**change, "told": r["told"]} if again else change)
        return out

    def deliver(self, client: ClientStore) -> dict[str, Any]:
        """The part of an answer that tells a client what changed since it last asked."""
        found = self.pending(client)
        if not found:
            return {}
        now, name = found[:LIMIT], client.view.client
        self.tell(name, [c["id"] for c in now])
        self.record(name, [c["now"]["id"] for c in now if "now" in c])
        return {"updates": now, **({"more_updates": len(found) - LIMIT} if len(found) > LIMIT else {})}

    # ---- for the owner ---------------------------------------------------------------------
    def _client(self, name: str) -> ClientStore:
        from .access import ClientStore, Views

        return ClientStore(self.store, Views(self.store).get(name), name)

    def overview(self, name: str) -> list[dict[str, Any]]:
        """Every change to what this client was given; `told` is null while it has not asked since.
        `text` is what the memory says, if it still exists: the owner may read it."""
        out = self.pending(self._client(name), again=True)
        return [{**n, "text": m.content if (m := self.store._try(n["id"])) else None} for n in out]

    def waiting(self, ids: Iterable[str]) -> list[str]:
        """Clients that will be told about a change to these memories."""
        ids = set(ids)
        names = sorted({r["client"] for r in self.rows(ids=ids) if not r["told"]})
        return [n for n in names if any(c["id"] in ids for c in self.pending(self._client(n)))]

    def readers(self, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Per client: the version it was given last, when, and whether it knows of the change."""
        rows, late = self.rows(ids=ids), set(self.waiting(ids))
        out = {}
        for r in rows:  # oldest first, so the last one stays
            out[r["client"]] = {
                "id": r["id"],
                "last": r["last"],
                "times": r["times"],
                "told": r["told"],
                "waiting": r["client"] in late,
            }
        return out


def quietly(work: Any, *args: Any) -> Any:
    """Bookkeeping: a full disk or a damaged file must not cost anybody the answer itself."""
    try:
        return work(*args)
    except sqlite3.Error:
        log.exception("the read log is not available")
        return None
