"""SQLite index: FTS5 (BM25) + vectors. Derived data only — `rk reindex` rebuilds it from files."""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from .embed import Embedder, cosine, pack, unpack
from .models import Memory
from .safety import content_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY, type TEXT, status TEXT, project TEXT, key TEXT, content TEXT,
    source TEXT, created TEXT, updated TEXT, confidence REAL, tags TEXT, quarantined INTEGER,
    chash TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    id UNINDEXED, content, tags, project, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS vectors (id TEXT PRIMARY KEY, model TEXT, vec BLOB);
CREATE TABLE IF NOT EXISTS conflicts (
    a TEXT, b TEXT, detected TEXT, PRIMARY KEY (a, b)
);
"""

VERSION = 2  # raised when `chash` or a column changes meaning; the store then rebuilds the index
_TOKEN = re.compile(r"\w+", re.UNICODE)
# Function words carry no topic: without this, "what is the gate code" keyword-matches every
# memory that contains "the".
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "s",
        "she",
        "so",
        "t",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "he",
        "his",
        "her",
        "about",
        "into",
        "than",
        "then",
        "there",
        "these",
        "those",
        "am",
        "been",
        "being",
        "can",
        "could",
        "should",
        "if",
        "any",
        "all",
    ]
)


class Index:
    def __init__(self, path: Path | str, embedder: Embedder) -> None:
        self.path = path
        self.embedder = embedder
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)
        if not self.db.execute("SELECT 1 FROM memories LIMIT 1").fetchone():
            self.db.execute(f"PRAGMA user_version={VERSION}")
        # SQLite >= 3.42: deleted FTS rows are scrubbed from the inverted index immediately
        with contextlib.suppress(sqlite3.OperationalError):
            self.db.execute("INSERT INTO memories_fts(memories_fts, rank) VALUES('secure-delete', 1)")

    @property
    def outdated(self) -> bool:
        return self.db.execute("PRAGMA user_version").fetchone()[0] != VERSION

    def close(self) -> None:
        self.db.close()

    # ---- writes -------------------------------------------------------------
    def upsert(self, m: Memory, vector: list[float] | None = None) -> None:
        """`vector` skips the embedding when the caller already has it for the same text."""
        vector = vector or self.embedder.embed(m.content)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._delete_rows(m.id)
            self.db.execute(
                "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    m.id,
                    m.type,
                    m.status,
                    m.project,
                    m.key,
                    m.content,
                    m.source,
                    m.created,
                    m.updated,
                    m.confidence,
                    json.dumps(m.tags),
                    int(m.quarantined),
                    content_hash(m.content),
                ),
            )
            self.db.execute(
                "INSERT INTO memories_fts(id, content, tags, project) VALUES (?,?,?,?)",
                (m.id, m.content, " ".join(m.tags), m.project or ""),
            )
            self.db.execute(
                "INSERT INTO vectors VALUES (?,?,?)",
                (m.id, self.embedder.name, pack(vector)),
            )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _delete_rows(self, mem_id: str) -> None:
        self.db.execute("DELETE FROM memories WHERE id=?", (mem_id,))
        self.db.execute("DELETE FROM memories_fts WHERE id=?", (mem_id,))
        self.db.execute("DELETE FROM vectors WHERE id=?", (mem_id,))

    def delete(self, ids: list[str]) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        for mem_id in ids:
            self._delete_rows(mem_id)
            self.db.execute("DELETE FROM conflicts WHERE a=? OR b=?", (mem_id, mem_id))
        self.db.execute("COMMIT")

    def scrub(self) -> None:
        """Make deletions physical: merge FTS segments, checkpoint WAL, rewrite the file."""
        self.db.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.execute("VACUUM")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def clear(self) -> None:
        self.db.executescript(
            "DELETE FROM memories; DELETE FROM memories_fts; DELETE FROM vectors; DELETE FROM conflicts;"
            f"PRAGMA user_version={VERSION};"
        )

    def add_conflict(self, a: str, b: str, when: str) -> None:
        a, b = sorted((a, b))
        self.db.execute("INSERT OR IGNORE INTO conflicts VALUES (?,?,?)", (a, b, when))

    def drop_conflicts(self, mem_id: str) -> None:
        self.db.execute("DELETE FROM conflicts WHERE a=? OR b=?", (mem_id, mem_id))

    def drop_conflict(self, a: str, b: str) -> None:
        self.db.execute("DELETE FROM conflicts WHERE a=? AND b=?", tuple(sorted((a, b))))

    # ---- reads --------------------------------------------------------------
    def rows(self, where: str = "1=1", params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.db.execute(f"SELECT * FROM memories WHERE {where}", params))

    def by_hash(self, chash: str) -> list[sqlite3.Row]:
        return self.rows("chash=?", (chash,))

    def conflicts(self) -> list[tuple[str, str, str]]:
        return [(r["a"], r["b"], r["detected"]) for r in self.db.execute("SELECT * FROM conflicts")]

    def conflicts_for(self, mem_id: str) -> list[str]:
        out = self.db.execute("SELECT a, b FROM conflicts WHERE a=? OR b=?", (mem_id, mem_id))
        return [r["b"] if r["a"] == mem_id else r["a"] for r in out]

    def fts(self, query: str) -> list[tuple[str, float]]:
        """Every match: a cut here would come before the filters by project, type and client."""
        tokens = [t for t in _TOKEN.findall(query) if t.lower() not in STOPWORDS]
        if not tokens:
            return []
        match = " OR ".join('"' + t.replace('"', "") + '"' for t in tokens)
        sql = "SELECT id, bm25(memories_fts) AS s FROM memories_fts WHERE memories_fts MATCH ? ORDER BY s"
        return [(r["id"], -r["s"]) for r in self.db.execute(sql, (match,))]

    def coverage(self, query: str) -> dict[str, float]:
        """Share of the query's topic words (IDF-weighted) that each memory contains, 0..1.

        One shared common word is weak evidence; most of the query's rare words is strong."""
        tokens = list(dict.fromkeys(t.lower() for t in _TOKEN.findall(query) if t.lower() not in STOPWORDS))
        total_docs = self.db.execute("SELECT count(*) FROM memories").fetchone()[0]
        if not tokens or not total_docs:
            return {}
        weights: dict[str, float] = {}
        hits: dict[str, set[str]] = {}
        for tok in tokens:
            rows = self.db.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH ?", (f'"{tok}"',))
            hits[tok] = {r["id"] for r in rows}
            weights[tok] = 1.0 + math.log(1 + total_docs / (1 + len(hits[tok])))  # smoothed IDF
        total = sum(weights.values())
        out: dict[str, float] = {}
        for tok, ids in hits.items():
            for mem_id in ids:
                out[mem_id] = out.get(mem_id, 0.0) + weights[tok] / total
        return out

    def vector_search(self, query: str) -> list[tuple[str, float]]:
        q = self.embedder.embed_query(query)
        scored = [
            (r["id"], cosine(q, unpack(r["vec"])))
            for r in self.db.execute("SELECT id, vec FROM vectors WHERE model=?", (self.embedder.name,))
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def vector(self, mem_id: str) -> list[float] | None:
        row = self.db.execute("SELECT vec FROM vectors WHERE id=?", (mem_id,)).fetchone()
        return unpack(row["vec"]) if row else None

    def vector_models(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT DISTINCT model FROM vectors")}

    def all_ids(self, table: str) -> set[str]:
        return {r[0] for r in self.db.execute(f"SELECT id FROM {table}")}
