"""Verified forgetting: what a deletion would touch, the deletion, and a receipt that can be checked.

* plan       every version, every other place that mentions it, every backup that still holds it
* forget     erase from files, index and git history, then look for it again in each layer
* receipt    the result of those checks, signed with the store's key; ids and keyed digests, no text
* tombstone  id + HMAC of the text: the same text cannot quietly come back through an agent, an
             import or an old backup. The key stays in the store, so a digest on its own cannot be
             matched against guesses.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .models import Memory, utcnow
from .review import read_jsonl
from .safety import normalize

if TYPE_CHECKING:
    from .store import MemoryStore

_WORD = re.compile(r"\w+")
_TELLING = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|(?=\w*\d)[A-Za-z0-9][\w-]{3,}")
_DATE = re.compile(r"(19|20)\d\d(-\d\d){0,2}|v?\d+(st|nd|rd|th)")


class Forgetter:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.key_file = store.home / ".forget-key"
        self.tombstones = store.home / "tombstones.jsonl"
        self.receipts = store.home / "receipts"

    # ---- key and tombstones -----------------------------------------------------
    def _key(self) -> bytes:
        if not self.key_file.exists():
            fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(secrets.token_hex(32))
        return bytes.fromhex(self.key_file.read_text().strip())

    def digest(self, text: str) -> str:
        return hmac.new(self._key(), f"2|{normalize(text)}".encode(), hashlib.sha256).hexdigest()

    def _digests(self, text: str) -> set[str]:
        """The digest, and the one that versions before 0.4 wrote for the same text."""
        old = " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
        return {self.digest(text), hmac.new(self._key(), old.encode(), hashlib.sha256).hexdigest()}

    def buried(self) -> list[dict[str, Any]]:
        return read_jsonl(self.tombstones)

    def is_forgotten(self, text: str) -> dict[str, Any] | None:
        rows = self.buried()
        if not rows:
            return None
        marks = self._digests(text)
        return next((r for r in reversed(rows) if r.get("digest") in marks), None)

    def bury(self, mems: list[Memory]) -> None:
        """Written before anything is erased, so a crash cannot lose the fact that it was asked for."""
        known = {r["id"] for r in self.buried()}
        with open(self.tombstones, "a") as fh:
            for m in mems:
                if m.id not in known:
                    row = {"id": m.id, "digest": self.digest(m.content), "ts": utcnow()}
                    fh.write(json.dumps(row) + "\n")

    # ---- plan ----------------------------------------------------------------------
    def plan(self, mem_id: str) -> dict[str, Any]:
        victims = self.store.family(mem_id)
        ids = {m.id for m in victims}
        commits = {c["commit"] for i in ids for c in self.store.git.file_log(self.store.rel(i))}
        return {
            "id": mem_id,
            "versions": [
                {"id": m.id, "content": m.content, "status": m.status, "created": m.created} for m in victims
            ],
            "commits": len(commits),
            "mentions": self.mentions(victims),
            "backups": self.backups(ids),
            "remotes": self.store.git.remotes(),
        }

    def mentions(self, victims: list[Memory]) -> list[dict[str, Any]]:
        """Other stored text that repeats a telling part of it (a code, an address, a long phrase)."""
        ids = {m.id for m in victims}
        texts = [m.content for m in victims]
        out = []
        for m in self.store.all():
            if m.id not in ids and (hit := overlap(texts, m.content)):
                out.append({"where": "memory", "ref": m.id, "text": m.content, "shares": hit})
        for path in sorted(self.store.proj_dir.glob("*.md")):
            for line in path.read_text().partition("\n---\n")[2].splitlines():
                if hit := overlap(texts, line):
                    out.append(
                        {"where": "project", "ref": path.stem, "text": line.strip("- "), "shares": hit}
                    )
        for c in self.store.checks():
            hit = "expects this memory" if c["expect"] in ids else overlap(texts, c["query"])
            if hit:
                out.append({"where": "check", "ref": c["id"], "text": c["query"], "shares": hit})
        return out

    # ---- backups ---------------------------------------------------------------------
    def backups(self, ids: set[str]) -> list[dict[str, Any]]:
        """Backups known to hold any of the ids. The registry lists ids per file, never content."""
        out = []
        for name, b in sorted(registry(self.store.home).items(), reverse=True):
            held = sorted(ids & set(b["ids"]))
            if held:
                found = Path(b["path"]).exists()
                out.append(
                    {"name": name, "path": b["path"], "created": b["created"], "ids": held, "found": found}
                )
        return out

    # ---- check every layer --------------------------------------------------------------
    def check(
        self, ids: list[str], digests: list[str], texts: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Look for the memories again. With the text (only known during the deletion itself) raw bytes
        are searched too; later checks go by id and keyed digest."""
        store, gone, marks = self.store, set(ids), set(digests)
        files = store.all()
        texts = [t for t in texts or [] if overlap([t], t) or not self._ordinary(t, files)]
        needles = [t.encode() for t in texts] + [i.encode() for i in ids]
        layers: list[dict[str, Any]] = []

        def layer(name: str, looked_at: int, unit: str, found: list[str]) -> None:
            row = {"name": name, "looked_at": looked_at, "unit": unit, "found": sorted(set(found))}
            layers.append({**row, "ok": not found})

        hits = [m.id for m in files if m.id in gone or self._digests(m.content) & marks]
        hits += [p.name for p in store.unreadable() if any(n in p.read_bytes() for n in needles)]
        layer("Memory files", len(files), "files", hits)

        rows = store.index.rows()
        hits = [r["id"] for r in rows if r["id"] in gone or self._digests(r["content"]) & marks]
        for table in ("memories_fts", "vectors"):
            hits += sorted(store.index.all_ids(table) & gone)
        hits += [i for a, b, _ in store.index.conflicts() for i in (a, b) if i in gone]
        layer("Search index and vectors", len(rows), "rows", hits)

        raw, size = [], 0
        for f in sorted(store.home.glob("index.sqlite*")):
            data = f.read_bytes()
            size += len(data)
            raw += [f.name for n in needles if n in data]
        layer("Index file, raw bytes", size, "bytes", raw)

        paths = store.git.all_paths()
        layer("Git history", store.git.count(), "commits", [p for p in paths if Path(p).stem in gone])

        blobs = 0
        bad: list[str] = []
        for sha, body in store.git.blobs():
            blobs += 1
            try:
                m = Memory.from_markdown(body.decode())
                match = m.id in gone or bool(self._digests(m.content) & marks)
            except Exception:  # not a memory file
                match = False
            if match or any(t.encode() in body for t in texts):
                bad.append(sha[:10])
        layer("Git objects, packed and loose", blobs, "objects", bad)
        return layers

    def _ordinary(self, text: str, files: list[Memory]) -> bool:
        """A word or two that other memories use as well. Finding its bytes says nothing; the search by
        id and digest still does."""
        return any(text in m.content for m in files if m.content != text)

    # ---- receipts ------------------------------------------------------------------------
    def write_receipt(
        self, victims: list[Memory], ids: list[str], actor: str, commits: int, mentions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        digests = [r["digest"] for r in self.buried() if r["id"] in ids]
        layers = self.check(ids, digests, [m.content for m in victims])
        body: dict[str, Any] = {
            "receipt": f"fr_{secrets.token_hex(5)}",
            "ts": utcnow(),
            "actor": actor,
            "ids": ids,
            "digests": digests,
            "commits_rewritten": commits,
            "layers": layers,
            "ok": all(x["ok"] for x in layers),
            "mentions": [{"where": m["where"], "ref": m["ref"]} for m in mentions],
            "backups": [{k: b[k] for k in ("name", "created")} for b in self.backups(set(ids))],
        }
        body["mac"] = self._mac(body)
        self.receipts.mkdir(exist_ok=True)
        (self.receipts / f"{body['receipt']}.json").write_text(json.dumps(body, indent=1) + "\n")
        return body

    def _mac(self, body: dict[str, Any]) -> str:
        plain = json.dumps({k: v for k, v in body.items() if k != "mac"}, sort_keys=True).encode()
        return hmac.new(self._key(), plain, hashlib.sha256).hexdigest()

    def list_receipts(self) -> list[dict[str, Any]]:
        rows = []
        for p in self.receipts.glob("fr_*.json"):
            try:
                rows.append(json.loads(p.read_text()))
            except ValueError:
                rows.append({"receipt": p.stem, "ts": "", "ids": [], "layers": [], "ok": False})
        return sorted(rows, key=lambda r: r["ts"], reverse=True)

    def verify(self, receipt: str) -> dict[str, Any]:
        """Is the receipt unchanged, and is it still true today?"""
        from .store import StoreError

        path = self.receipts / f"{receipt}.json"
        if not re.fullmatch(r"fr_[0-9a-f]{10}", receipt) or not path.exists():
            raise StoreError(f"receipt {receipt!r} not found")
        try:
            body = json.loads(path.read_text())
            genuine = hmac.compare_digest(str(body.get("mac", "")), self._mac(body))
            ids, digests = list(body["ids"]), list(body["digests"])
        except (ValueError, KeyError, TypeError) as exc:
            raise StoreError(f"receipt {receipt} is damaged") from exc
        layers = self.check(ids, digests)
        backups = self.backups(set(ids))
        clean = genuine and all(x["ok"] for x in layers)
        return {
            "receipt": receipt,
            "ts": body["ts"],
            "ids": ids,
            "genuine": genuine,
            "layers": layers,
            "backups": backups,
            "ok": clean,
            "complete": clean and not backups,
        }


def overlap(texts: list[str], other: str) -> str | None:
    """The first telling thing `other` shares with any of the texts."""
    theirs = {t.lower().rstrip(".") for t in _TELLING.findall(other)}
    their_words = [w.lower() for w in _WORD.findall(other)]
    runs = {tuple(their_words[i : i + 5]) for i in range(len(their_words) - 4)}
    for text in texts:
        for token in _TELLING.findall(text):
            low = token.lower().rstrip(".")
            if low in theirs and not _DATE.fullmatch(low):
                return token
        words = [w.lower() for w in _WORD.findall(text)]
        for i in range(len(words) - 4):
            if tuple(words[i : i + 5]) in runs:
                return " ".join(words[i : i + 5])
    return None


# ---- backup registry: which ids each backup file holds ------------------------------------------
def registry(home: Path) -> dict[str, dict[str, Any]]:
    try:
        return json.loads((home / "backups.json").read_text())
    except (OSError, ValueError):
        return {}


def register(home: Path, name: str, entry: dict[str, Any]) -> None:
    _save_registry(home, {**registry(home), name: entry})


def unregister(home: Path, paths: set[str]) -> None:
    _save_registry(home, {n: b for n, b in registry(home).items() if b["path"] not in paths})


def _save_registry(home: Path, rows: dict[str, dict[str, Any]]) -> None:
    tmp = home / "backups.tmp"
    tmp.write_text(json.dumps(rows, indent=1))
    tmp.replace(home / "backups.json")
