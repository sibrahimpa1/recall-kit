"""What each client may see: per-client views with masking, enforced on every read and write.

`access.yaml` in the store (versioned like everything else) holds one entry per client name, the
same name as its token:

    codex:
      projects: [northwind-relaunch]    # omit = every project
      unfiled: false                    # memories that belong to no project
      types: [fact, decision]           # omit = every type
      hide_tags: [billing]
      mask: [email, amount]             # email | phone | amount | link
      terms: [Elm Street]               # exact words to mask

A client without an entry sees everything. A file that cannot be read denies everyone but the local
owner: a typo must not open the store.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

import yaml

from .index import STOPWORDS
from .models import MEMORY_TYPES, Memory
from .notices import quietly
from .projects import ProjectBoard
from .safety import fold
from .store import MemoryStore, StoreError


def _any_case(words: str) -> str:
    """The patterns also run in the demo page, where one part of a pattern cannot ignore case."""
    return "".join(f"[{c.upper()}{c}]" if c.isalpha() else c for c in words)


_SIGNS = "[$€£¥₹₽₺₩₴₪₿]"
_CODES = _any_case(
    "usd|eur|gbp|chf|bam|rsd|pln|czk|huf|sek|nok|dkk|jpy|cny|inr|aud|cad|nzd|sgd|hkd|aed|uah|zar|brl|mxn"
)
_NAMES = _any_case("euros?|dollars?|pounds?|francs?|zł|kč|kr|lei")
_NUMBER = r"(?:\d{1,3}(?:[   ]\d{3})+(?!\d)|\d+(?:[.,'’]\d+)*)(?:[.,]\d+)?"
_SCALE = r"(?:\s?(?:" + _any_case("k|m|mn|mio|bn|thousand|million|billion") + r")\b)?"
MASKS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    "link": re.compile(r"\b(?:https?://|www\.)\S+", re.I),
    # KM is the Bosnian mark, km a distance
    "amount": re.compile(
        rf"(?:{_SIGNS}|\b(?:{_CODES}|KM)\b)\s?{_NUMBER}{_SCALE}"
        rf"|\b{_NUMBER}{_SCALE}\s?(?:{_SIGNS}|(?:{_CODES}|{_NAMES}|KM)\b)"
    ),
    "phone": re.compile(
        r"(?<![\w-])(?:"
        r"\+\d[\d ()./-]{5,}\d"  # +387 61 123 456, +38761123456
        r"|\(?(?!(?:19|20)\d\d-\d\d-\d\d)\d{1,4}(?:[ ()/-]{1,2}\d{2,4}){2,5}"  # groups, but not 2026-11-03
        r"|0\d{1,3}[ /-]\d{5,8}|0\d{7,13}"  # 061 123456, 061123456
        r"|\d{3}\.\d{3}\.\d{4}|\d{3}-\d{4}"  # 555.014.2233, 555-0142
        r")(?![\w-])"
    ),
}
_CLIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_WORD = re.compile(r"\w+")
_STAND_IN = re.compile(r"\[(?:email|link|amount|phone|hidden)\]")
# the only strings that carry stored text; everything else in a reply is ids, dates and states
_TEXT_KEYS = frozenset(
    {
        "content",
        "rationale",
        "origin",
        "summary",
        "note",
        "text",
        "owner",
        "markdown",
        "project_name",
        "query",
        "tags",
        "key",
    }
)


def _stem(word: str) -> str:
    return re.sub(r"(ing|ed|es|s)$", "", word.lower()) or word.lower()


@dataclass(frozen=True)
class View:
    client: str
    projects: tuple[str, ...] | None = None
    unfiled: bool = True
    types: tuple[str, ...] | None = None
    hide_tags: tuple[str, ...] = ()
    mask: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()

    @property
    def limited(self) -> bool:
        return not self.unfiled or bool(self.hide_tags) or self.projects is not None or self.types is not None

    @property
    def masks(self) -> bool:
        return bool(self.mask or self.terms)

    def allows_project(self, slug: str | None) -> bool:
        if slug is None:
            return self.unfiled
        return self.projects is None or slug in self.projects

    def refusal(self, m: Memory) -> str | None:
        """Why this client does not see a memory, or None when it does."""
        if not self.allows_project(m.project):
            return f"project {m.project}" if m.project else "no project"
        if self.types is not None and m.type not in self.types:
            return f"type {m.type}"
        tags = {t.lower() for t in m.tags}
        hidden = [t for t in self.hide_tags if t.lower() in tags]
        return f"tag {hidden[0]}" if hidden else None

    def allows(self, m: Memory) -> bool:
        return self.refusal(m) is None

    def redact(self, text: str) -> tuple[str, list[str]]:
        """Replace masked values with [email], [amount], ... and say which kinds were replaced."""
        kinds = []
        # an invisible character inside a value would hide it from the patterns, not from the reader
        out = "".join(c for c in text if unicodedata.category(c) != "Cf")
        for kind, pattern in MASKS.items():
            if kind in self.mask:
                out, n = pattern.subn(f"[{kind}]", out)
                if n:
                    kinds.append(kind)
        for term in self.terms:
            words = r"\s+".join(re.escape(w) for w in term.split())  # also across a line break
            out, n = re.subn(rf"(?<!\w){words}(?!\w)", "[hidden]", out, flags=re.I)
            if n and "hidden" not in kinds:
                kinds.append("hidden")
        return (out, kinds) if kinds else (text, kinds)

    def redact_tree(self, value: Any, key: str = "") -> Any:
        if not self.masks:
            return value
        if isinstance(value, dict):
            return {k: self.redact_tree(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_tree(v, key) for v in value]
        if isinstance(value, str) and key in _TEXT_KEYS:
            return self.redact(value)[0]
        return value

    def public(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}


class Views:
    """The access.yaml file."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.path = store.home / "access.yaml"

    def all(self) -> dict[str, View]:
        if not self.path.exists():
            return {}
        try:
            raw = yaml.safe_load(self.path.read_text()) or {}
            for name, entry in raw.items():
                # "projects:" with nothing after it: the list is still to be written, not "everything"
                if entry is None or any(v is None for v in entry.values()):
                    raise StoreError(f"{name} has a setting without a value")
            return {str(name): self._parse(str(name), entry) for name, entry in raw.items()}
        except (yaml.YAMLError, AttributeError, TypeError, StoreError) as exc:
            raise StoreError("access.yaml cannot be read, so no client gets access; fix the file") from exc

    def get(self, client: str) -> View:
        return self.all().get(client) or View(client)

    @staticmethod
    def _parse(name: str, entry: dict[str, Any]) -> View:
        def names(field: str) -> tuple[str, ...] | None:
            value = entry.get(field)
            if value is None:
                return None
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise StoreError(f"{field} must be a list of names")
            return tuple(dict.fromkeys(v.strip() for v in value))

        if not _CLIENT.fullmatch(name):
            raise StoreError("client name: letters, digits, - and _ only")
        unknown = set(entry) - {"projects", "unfiled", "types", "hide_tags", "mask", "terms"}
        if unknown:  # a misspelt limit would silently not apply
            raise StoreError(f"unknown setting: {', '.join(sorted(map(str, unknown)))}")
        view = View(
            client=name,
            projects=names("projects"),
            unfiled=entry.get("unfiled", True),
            types=names("types"),
            hide_tags=names("hide_tags") or (),
            mask=names("mask") or (),
            terms=names("terms") or (),
        )
        if not isinstance(view.unfiled, bool):
            raise StoreError("unfiled must be true or false")
        if bad := set(view.mask) - set(MASKS):
            raise StoreError(f"mask must be from {', '.join(MASKS)}; got {', '.join(sorted(bad))}")
        if bad := set(view.types or ()) - set(MEMORY_TYPES):
            raise StoreError(f"types must be from {', '.join(MEMORY_TYPES)}; got {', '.join(sorted(bad))}")
        return view

    def set(self, client: str, entry: dict[str, Any], *, actor: str = "local") -> View:
        view = self._parse(client, entry)
        with self.store.mutate("access"):
            self._write({**self.all(), client: view})
            self.store.audit("access", [], actor, client=client)
            self.store.git.commit(f"access {client}")
        return view

    def remove(self, client: str, *, actor: str = "local") -> None:
        with self.store.mutate("access"):
            views = self.all()
            if views.pop(client, None) is None:
                raise StoreError(f"{client} has no limits set")
            self._write(views)
            self.store.audit("access", [], actor, client=client, removed=True)
            self.store.git.commit(f"access {client} removed")

    def _write(self, views: dict[str, View]) -> None:
        data = {}
        for name, v in sorted(views.items()):
            entry = {k: x for k, x in v.public().items() if k != "client" and x is not None}
            # an empty list of projects or types means none of them, so it has to be written down
            idle = [k for k in ("hide_tags", "mask", "terms") if not entry[k]] + ["unfiled"] * v.unfiled
            data[name] = {k: x for k, x in entry.items() if k not in idle}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        tmp.replace(self.path)

    def preview(self, view: View) -> list[dict[str, Any]]:
        """Every current memory as this client would get it: text, or the reason it is withheld."""
        rows = []
        for m in self.store.find(include_quarantined=False):
            why = view.refusal(m)
            text, kinds = view.redact(m.content)
            origin, more = view.redact(m.source)
            rows.append(
                {
                    "id": m.id,
                    "project": m.project,
                    "tags": m.tags,
                    "type": m.type,
                    "content": m.content if why else text,
                    "origin": m.source if why else origin,
                    "withheld": why,
                    "masked": [] if why else sorted({*kinds, *more}),
                }
            )
        return rows


class ClientStore:
    """The store as one client sees it. Something outside the view behaves exactly like something
    that does not exist, so ids and keys cannot be probed."""

    def __init__(self, store: MemoryStore, view: View, actor: str, *, track: bool = False) -> None:
        self.track = track  # a real client, not the owner looking through its eyes
        self.store, self.view, self.actor = store, view, actor

    # ---- helpers ------------------------------------------------------------
    def _visible(self, mem_id: str) -> Memory:
        missing = StoreError(f"memory {mem_id} not found")
        m = self.store._try(mem_id)
        if m is None or not self.view.allows(m) or not self.view.allows(self.store.head_of(mem_id)):
            raise missing
        return m

    def _may_see(self, mem_id: str) -> bool:
        m = self.store._try(mem_id)
        return m is not None and self.view.allows(m)

    def _item(self, item: dict[str, Any]) -> dict[str, Any]:
        """Drop references to withheld memories, then mask."""
        item = dict(item)
        if "conflicts_with" in item:
            item["conflicts_with"] = [i for i in item["conflicts_with"] if self._may_see(i)]
            if not item["conflicts_with"]:
                del item["conflicts_with"]
        for ref in ("matched_earlier_version", "superseded_by"):
            if item.get(ref) and not self._may_see(item[ref]):
                del item[ref]
        if not self.view.masks:
            return item
        kinds = set()
        for text in (item.get("content"), item.get("rationale"), (item.get("source") or {}).get("origin")):
            kinds.update(self.view.redact(text or "")[1])
        item = self.view.redact_tree(item)
        if kinds:
            item["masked"] = sorted(kinds)
        return item

    def _hidden_words(self, query: str, items: Iterable[dict[str, Any]]) -> set[str]:
        """Words of the query that match only masked text. Answering on those would confirm a guess
        ("is it 4,200 euros?"), so they are taken out of the question."""
        asked = {_stem(w): w for w in _WORD.findall(fold(query)) if w.lower() not in STOPWORDS}
        hidden: set[str] = set()
        for r in items:
            text = " \n".join([r["content"], *r["tags"], r["project"] or ""])  # what the index searches
            shown = self.view.redact(text)[0]
            secret = {_stem(w) for w in _WORD.findall(fold(text))}
            secret -= {_stem(w) for w in _WORD.findall(fold(shown))}
            hidden |= {w for s, w in asked.items() if s in secret}
        return hidden

    def sendable(self, *texts: str | None) -> None:
        """A client that copies a masked text back would replace the real value with "[amount]"."""
        for text in texts:
            hit = _STAND_IN.search(text or "") if self.view.masks else None
            if hit:
                raise StoreError(
                    f"not saved: {hit[0]} stands for a value you cannot see, and saving it would erase that"
                    " value; ask the user to make this change"
                )

    def _given(self, items: Iterable[dict[str, Any]]) -> None:
        if self.track:
            ids = [i["id"] for i in items if i.get("status") == "active" and "changed_since" not in i]
            quietly(self.store.notices.record, self.view.client, ids)

    def _news(self) -> dict[str, Any]:
        return (self.track and quietly(self.store.notices.deliver, self)) or {}

    def updates(self, *, again: bool = False) -> dict[str, Any]:
        """What changed among the memories this client was given."""
        found = self._news()
        if again:
            return {"updates": self.store.notices.pending(self, again=True)}
        return {"updates": [], **found}

    def undo(self, operation: str, *, own_only: bool = True) -> dict[str, Any]:
        res = self.store.undo(operation, actor=self.actor, own_only=own_only)
        if self.track:  # it did this itself, so it is no news
            quietly(self.store.notices.tell, self.view.client, res["ids"])
            back = [m for i in res["ids"] if (m := self.store._try(i)) and self._may_see(i)]
            self._given([{"id": m.id, "status": m.status} for m in back])
        return res

    # ---- memories -------------------------------------------------------------
    def recall(self, query: str, *, k: int = 5, **kw: Any) -> dict[str, Any]:
        asked = query
        res = self.store.recall(query, k=k, allow=self.view.allows, **kw)
        if self.view.masks and query.strip():
            wide = self.store.recall(query, k=50, allow=self.view.allows, **kw)["results"]
            drop = self._hidden_words(query, wide)
            if drop:
                query = " ".join(w for w in _WORD.findall(fold(query)) if w not in drop)
                topic = [w for w in _WORD.findall(query) if w.lower() not in STOPWORDS]
                if topic:
                    res = self.store.recall(query, k=k, allow=self.view.allows, **kw)
                else:
                    res = {**res, "results": []}
        res["query"] = asked
        res["results"] = [self._item(r) for r in res["results"]]
        res |= self._news()
        if not kw.get("as_of"):  # an answer about the past is not what the client believes now
            self._given(res["results"])
        return res

    def history(self, mem_id: str) -> dict[str, Any]:
        self._visible(mem_id)
        h = self.store.history(mem_id, include_quarantined=False)
        h["versions"] = [self._item(v) for v in h["versions"] if self._may_see(v["id"])]
        self._given(h["versions"])
        return h

    def conflicts(self) -> list[dict[str, Any]]:
        out = [
            self.view.redact_tree({**c, "newer": self._item(c["newer"]), "older": self._item(c["older"])})
            for c in self.store.conflicts()
            if self._may_see(c["newer"]["id"]) and self._may_see(c["older"]["id"])
        ]
        self._given([c[side] for c in out for side in ("newer", "older")])
        return out

    def remember(self, content: str, **kw: Any) -> dict[str, Any]:
        probe = Memory("", kw.get("type", "fact"), content, "", "", "", tags=kw.get("tags") or [])
        probe.project = (kw.get("project") or "").strip() or None
        self.sendable(content, kw.get("source"), kw.get("rationale"))
        if why := self.view.refusal(probe):
            raise StoreError(f"{self.view.client} has no access to {why}; the memory was not saved")
        key = kw.get("key")
        if key and any(not self.view.allows(m) for m in self.store._holders(key)):
            raise StoreError(f"key {key!r} is not available to {self.view.client}")
        res = self.store.remember(content, actor=self.actor, **kw)
        if res["status"] in ("duplicate", "rejected_stale") and not self._may_see(res["id"]):
            return {"status": res["status"], "message": "nothing was saved"}
        if "current" in res and not self._may_see(res["current"]["id"]):
            del res["current"]
        if res["status"] in ("created", "duplicate"):
            self._given([{"id": res["id"], "status": "active"}])
        return self._own_conflicts(res)

    def _own_conflicts(self, res: dict[str, Any]) -> dict[str, Any]:
        if "conflicts" in res:
            res["conflicts"] = [c for c in res["conflicts"] if self._may_see(c["id"])]
            if not res["conflicts"]:
                del res["conflicts"]
                res.pop("message", None)
        return self.view.redact_tree(res)

    def correct(self, mem_id: str, content: str, **kw: Any) -> dict[str, Any]:
        self._visible(mem_id)
        self.sendable(content, kw.get("source"), kw.get("reason"))
        res = self.store.correct(mem_id, content, actor=self.actor, **kw)
        if res["status"] == "corrected":
            self._given([{"id": res["id"], "status": "active"}])
        return self._own_conflicts(res)

    def resolve(self, ids: list[str], action: str, **kw: Any) -> dict[str, Any]:
        for i in ids:
            self._visible(i)
        self.sendable(kw.get("content"), kw.get("source"), kw.get("reason"))
        res = self.store.resolve(ids, action, actor=self.actor, **kw)
        self._given([{"id": res["id"], "status": "active"}] if "id" in res else [])
        return res

    def _forgettable(self, mem_id: str) -> None:
        self._visible(mem_id)
        if not all(self.view.allows(m) for m in self.store.family(mem_id)):
            raise StoreError(f"memory {mem_id} not found")

    def forget_plan(self, mem_id: str) -> dict[str, Any]:
        self._forgettable(mem_id)
        plan = self.store.forget_plan(mem_id)
        plan["mentions"] = [
            m
            for m in plan["mentions"]
            if (m["where"] == "memory" and self._may_see(m["ref"]))
            or (m["where"] == "project" and self.view.allows_project(m["ref"]))
        ]
        return self.view.redact_tree(plan)

    def forget(self, mem_id: str) -> dict[str, Any]:
        self._forgettable(mem_id)
        res = self.store.forget(mem_id, actor=self.actor)
        if self.track:
            quietly(self.store.notices.tell, self.view.client, res["ids"])
        for ref in ("mentions", "backups"):
            if self.view.limited:
                res.pop(ref, None)
        return res

    def stats(self) -> dict[str, Any]:
        stats = self.store.stats(allow=self.view.allows)
        if self.view.limited:
            stats.pop("home")
        return stats

    # ---- projects -------------------------------------------------------------
    def _project(self, slug: str) -> None:
        if not self.view.allows_project(slug):
            raise StoreError(f"project {slug!r} not found")

    def board(self, slug: str) -> ProjectBoard:
        """The project board, once this client is allowed to touch that project."""
        self._project(slug)
        return ProjectBoard(self.store)

    def project_list(self) -> list[dict[str, Any]]:
        rows = ProjectBoard(self.store).list()
        return [self.view.redact_tree(r) for r in rows if self.view.allows_project(r["slug"])]

    def resume(self, slug: str) -> dict[str, Any]:
        self._project(slug)
        try:
            brief = ProjectBoard(self.store).resume(slug, allow=self.view.allows)
        except StoreError as exc:
            if self.view.limited:  # the usual message lists every project
                raise StoreError(f"project {slug!r} not found") from exc
            raise
        for part in ("recent_decisions", "context"):
            brief[part] = [self._item(d) for d in brief[part]]
        brief = {**self.view.redact_tree(brief), **self._news()}
        self._given([*brief["recent_decisions"], *brief["context"]])
        return brief

    def daily_brief(self, today: Any = None) -> dict[str, Any]:
        from . import admin

        return self.view.redact_tree(
            admin.daily_brief(
                self.store, today=today, allow=self.view.allows, allow_project=self.view.allows_project
            )
        )
