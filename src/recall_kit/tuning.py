"""Why recall answered what it did, and a bench for changing that.

`explain` shows the evidence behind every candidate, including the ones that were left out.
Checks are questions with a known right answer (a memory, or "nothing"). They follow corrections:
a check on a superseded memory expects its current version. `report` replays all checks under new
settings before anything is saved, and `suggest` searches the settings and says how the winner
does on checks it was not chosen on.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import yaml

from .index import STOPWORDS, Index
from .models import Memory, utcnow
from .safety import screen

if TYPE_CHECKING:
    from .embed import Embedder
    from .store import MemoryStore

RRF_K = 60
MIN_COVERAGE = 0.4  # IDF-weighted share of the query's topic words a keyword-only hit must contain
_CHECK = re.compile(r"chk_[0-9a-f]{8}")


@dataclass(frozen=True)
class Ranking:
    min_similarity: float  # cosine a hit needs to count on meaning alone
    min_coverage: float  # share of the question's topic words it needs to count on words alone
    vector_weight: float  # meaning against words when both rank

    @classmethod
    def default(cls, e: Embedder) -> Ranking:
        return cls(e.min_similarity, MIN_COVERAGE, e.vector_weight)

    def checked(self) -> Ranking:
        from .store import StoreError

        limits = {"min_similarity": (0.0, 1.0), "min_coverage": (0.0, 1.0), "vector_weight": (0.0, 10.0)}
        for field, (low, high) in limits.items():
            value = getattr(self, field)
            if not isinstance(value, int | float) or isinstance(value, bool) or not low <= value <= high:
                raise StoreError(f"{field} must be between {low:g} and {high:g}")
        return self


@dataclass(frozen=True)
class Signals:
    """Everything the index knows about one question. Independent of the settings, so the bench
    can try hundreds of settings without searching again."""

    keyword: list[tuple[str, float]]
    vector: list[tuple[str, float]]
    coverage: dict[str, float]


def signals(index: Index, query: str, mode: str = "hybrid") -> Signals:
    return Signals(
        index.fts(query) if mode in ("hybrid", "keyword") else [],
        index.vector_search(query) if mode in ("hybrid", "vector") else [],
        index.coverage(query) if mode == "hybrid" else {},
    )


def fuse(sig: Signals, ranking: Ranking, *, gate: bool = True) -> dict[str, float]:
    """Reciprocal-rank fusion of the word and meaning rankings, behind a relevance gate: a candidate
    needs real evidence from at least one side, or an unanswerable question would return the nearest
    thing in the store."""
    sims = dict(sig.vector)

    def relevant(mem_id: str) -> bool:
        return (
            not gate
            or sims.get(mem_id, 0.0) >= ranking.min_similarity
            or sig.coverage.get(mem_id, 0.0) >= ranking.min_coverage
        )

    fused: dict[str, float] = {}
    for rows, weight in ((sig.keyword, 1.0), (sig.vector, ranking.vector_weight)):
        for rank, mem_id in enumerate(i for i, _ in rows if relevant(i)):
            fused[mem_id] = fused.get(mem_id, 0.0) + weight / (RRF_K + rank + 1)
    return fused


# ---- explain ------------------------------------------------------------------------------------
def explain(
    store: MemoryStore,
    query: str,
    *,
    k: int = 5,
    allow: Callable[[Memory], bool] | None = None,
    include_withheld: bool = False,
) -> dict[str, Any]:
    ranking = store.ranking
    sig = signals(store.index, query)
    fused = fuse(sig, ranking)
    order = [r["id"] for r in store.recall(query, k=k, allow=allow)["results"]] if query.strip() else []
    kw_rank = {i: n + 1 for n, (i, _) in enumerate(sig.keyword)}
    sims = dict(sig.vector)
    words = [w for w in dict.fromkeys(re.findall(r"\w+", query.lower())) if w not in STOPWORDS]
    word_hits = {w: {i for i, _ in store.index.fts(w, limit=1000)} for w in words}
    near = [i for i, s in sig.vector[:8] if s > 0]
    rows = []
    for mem_id in dict.fromkeys([*order, *fused, *[i for i, _ in sig.keyword[:12]], *near]):
        m = store.load(mem_id)
        if m is None:
            continue
        head = store.head_of(mem_id)
        by_meaning = sims.get(mem_id, 0.0) >= ranking.min_similarity
        by_words = sig.coverage.get(mem_id, 0.0) >= ranking.min_coverage
        withheld = allow is not None and not (allow(m) and allow(head))
        if (withheld or m.quarantined) and not include_withheld:
            continue
        if withheld:
            outcome = "withheld"
        elif m.quarantined:
            outcome = "quarantined"
        elif mem_id in order:
            outcome = "returned"
        elif not (by_meaning or by_words):
            outcome = "weak"
        elif m.status == "retracted":
            outcome = "undone"
        elif m.status != "active":
            outcome = "replaced"
        else:
            outcome = "past-limit"
        rows.append(
            {
                "id": mem_id,
                "content": m.content,
                "project": m.project,
                "status": m.status,
                "outcome": outcome,
                "position": order.index(mem_id) + 1 if mem_id in order else None,
                "led_to": head.id if head.id != mem_id and head.id in order else None,
                "similarity": round(sims.get(mem_id, 0.0), 3),
                "coverage": round(sig.coverage.get(mem_id, 0.0), 3),
                "keyword_rank": kw_rank.get(mem_id),
                "words": [w for w in words if mem_id in word_hits[w]],
                "by_meaning": by_meaning,
                "by_words": by_words,
                "score": round(fused.get(mem_id, 0.0), 4),
            }
        )
    rows.sort(key=lambda r: (r["position"] or 99, -r["score"], -r["similarity"]))
    return {"query": query, "words": words, "ranking": asdict(ranking), "candidates": rows}


# ---- checks -------------------------------------------------------------------------------------
def add_check(store: MemoryStore, query: str, expect: str | None, *, actor: str = "local") -> dict[str, Any]:
    from .store import StoreError

    query = query.strip()
    if not query or len(query) > 300:
        raise StoreError("a check needs a question of at most 300 characters")
    if code := screen(query):
        raise StoreError(f"the question was not saved: it looks like {code}")
    if expect is not None:
        store.get(expect)
    if any(c["query"].lower() == query.lower() for c in store.checks()):
        raise StoreError("there is already a check with this question")
    row = {"id": f"chk_{secrets.token_hex(4)}", "query": query, "expect": expect, "created": utcnow()}
    with store.mutate("check"):
        store.check_dir.mkdir(exist_ok=True)
        # one file per check, so forgetting a memory can remove its checks from history as well
        text = yaml.safe_dump(row, sort_keys=False, allow_unicode=True)
        (store.check_dir / f"{row['id']}.yaml").write_text(text)
        store.audit("check", [str(row["id"])], actor)
        store.git.commit(f"check {row['id']}")
    return row


def remove_check(store: MemoryStore, check_id: str, *, actor: str = "local") -> None:
    from .store import StoreError

    path = store.check_dir / f"{check_id}.yaml"
    if not _CHECK.fullmatch(check_id) or not path.exists():
        raise StoreError(f"check {check_id!r} not found")
    with store.mutate("check"):
        path.unlink()
        store.audit("check-removed", [check_id], actor)
        store.git.commit(f"check removed {check_id}")


class Bench:
    """All checks against one state of the store."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.checks = store.checks()
        self.mems = {m.id: m for m in store.all()}
        self.signals = [signals(store.index, c["query"]) for c in self.checks]
        self.wanted = [self._head(c["expect"]) if c["expect"] else None for c in self.checks]

    def _head(self, mem_id: str) -> str:
        seen = set()
        while mem_id not in seen and mem_id in self.mems and self.mems[mem_id].superseded_by:
            seen.add(mem_id)
            mem_id = self.mems[mem_id].superseded_by or mem_id
        return mem_id

    def answers(self, i: int, ranking: Ranking) -> list[str]:
        """The same steps recall takes: fuse, follow to the current version, drop what is held back."""
        best: dict[str, tuple[float, str]] = {}
        for mem_id, score in fuse(self.signals[i], ranking).items():
            m = self.mems.get(self._head(mem_id))
            if m and m.status == "active" and not m.quarantined:
                best[m.id] = max(best.get(m.id, (0.0, "")), (round(score, 6), m.updated))
        order = sorted(best, key=lambda x: best[x], reverse=True)
        items = [(best[x][0], best[x][1], self.mems[x]) for x in order]
        return [t[2].id for t in self.store._newer_first_on_conflict(items)]

    def grade(self, i: int, ranking: Ranking) -> tuple[bool, int | None, str | None]:
        got = self.answers(i, ranking)
        want = self.wanted[i]
        top = got[0] if got else None
        if want is None:
            return not got, None, top
        return top == want, got.index(want) + 1 if want in got else None, top

    def report(self, proposed: Ranking | None = None) -> dict[str, Any]:
        now = self.store.ranking
        rows = []
        for i, c in enumerate(self.checks):
            ok, rank, top = self.grade(i, now)
            row = {**c, "expect": self.wanted[i], "ok": ok, "rank": rank, "top": top}
            if proposed:
                ok2, rank2, top2 = self.grade(i, proposed)
                row |= {"new_ok": ok2, "new_rank": rank2, "new_top": top2}
            for field in ("expect", "top", "new_top"):
                if row.get(field) in self.mems:
                    row[f"{field}_text"] = self.mems[row[field]].content
            rows.append(row)
        out: dict[str, Any] = {
            "ranking": asdict(now),
            "default": asdict(Ranking.default(self.store.index.embedder)),
            "embedder": self.store.index.embedder.name,
            "total": len(rows),
            "passed": sum(r["ok"] for r in rows),
            "checks": rows,
        }
        if proposed:
            out["proposed"] = asdict(proposed)
            out["new_passed"] = sum(r["new_ok"] for r in rows)
        return out

    def suggest(self) -> dict[str, Any]:
        """Grid search, ties broken towards the defaults. `held_out` is leave-one-out: each check is
        graded with settings chosen on the others, which is the number to believe."""
        from .store import StoreError

        if len(self.checks) < 4:
            raise StoreError("a suggestion needs at least 4 checks")
        base = Ranking.default(self.store.index.embedder)
        grid = [
            Ranking(round(s, 2), round(c, 2), w)
            for s in sorted({base.min_similarity, *(x / 20 for x in range(3, 13))})
            for c in sorted({base.min_coverage, *(x / 10 for x in range(2, 9))})
            for w in sorted({base.vector_weight, 0.5, 1.0, 1.5, 2.0, 3.0})
        ]

        def distance(r: Ranking) -> float:
            return (
                abs(r.min_similarity - base.min_similarity)
                + abs(r.min_coverage - base.min_coverage)
                + abs(r.vector_weight - base.vector_weight) / 5
            )

        grid.sort(key=distance)
        n = len(self.checks)
        table = [[self.grade(i, r)[0] for i in range(n)] for r in grid]
        totals = [sum(row) for row in table]
        spots = range(len(grid))
        best = max(spots, key=lambda g: totals[g])  # first maximum = nearest to the defaults
        held = 0
        for i in range(n):
            without = [totals[g] - table[g][i] for g in spots]
            held += table[without.index(max(without))][i]
        found = {"suggested": asdict(grid[best]), "held_out": held, "tried": len(grid)}
        return {**found, **self.report(grid[best])}


def save_ranking(store: MemoryStore, ranking: Ranking | None, *, actor: str = "local") -> dict[str, Any]:
    """None goes back to the defaults. Saved per embedding model: a similarity of 0.3 means something
    else in another model."""
    path = store.home / "tuning.json"
    with store.mutate("tuning"):
        data = load_tuning(store)
        name = store.index.embedder.name
        if ranking is None:
            data.pop(name, None)
        else:
            data[name] = asdict(ranking.checked())
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1) + "\n")
        tmp.replace(path)
        store.audit("tuning", [], actor, settings=data.get(name))
        store.git.commit("tuning")
    return asdict(store.ranking)


def load_tuning(store: MemoryStore) -> dict[str, Any]:
    try:
        data = json.loads((store.home / "tuning.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
