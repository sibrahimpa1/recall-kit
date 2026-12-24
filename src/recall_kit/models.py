"""Data model: one memory = one markdown file with YAML frontmatter."""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

import yaml

MemoryType = Literal["fact", "preference", "decision", "project"]
MEMORY_TYPES: tuple[str, ...] = ("fact", "preference", "decision", "project")
Status = Literal["active", "superseded", "retracted"]  # retracted: created by an undone operation

_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)


def utcnow() -> str:
    """Current UTC time. RECALL_NOW (ISO, e.g. 2026-10-20T09:00:00Z) overrides the clock so demos
    and tests can build a history spread over weeks; never set it in normal use."""
    fake = os.environ.get("RECALL_NOW")
    if fake:
        return fake
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def plain(value: Any) -> Any:
    """YAML turns an unquoted date into a date object, and editors like Obsidian remove the quotes."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return value.isoformat() if isinstance(value, date) else value


@dataclass
class Memory:
    id: str
    type: str
    content: str
    source: str
    created: str
    updated: str
    confidence: float = 0.9
    status: str = "active"
    supersedes: list[str] = field(default_factory=list)
    superseded_by: str | None = None
    tags: list[str] = field(default_factory=list)
    project: str | None = None
    key: str | None = None
    rationale: str | None = None
    quarantined: bool = False
    quarantine_reason: str | None = None
    # a quarantined correction waits here: what it will supersede once a person approves it
    pending_supersedes: list[str] = field(default_factory=list)

    # ---- (de)serialisation -------------------------------------------------
    def frontmatter(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("content")
        # keep files tidy: drop empty optionals
        return {k: v for k, v in data.items() if v not in (None, [], False) or k in ("supersedes", "tags")}

    def to_markdown(self) -> str:
        fm = yaml.safe_dump(self.frontmatter(), sort_keys=False, allow_unicode=True).strip()
        return f"---\n{fm}\n---\n{self.content.strip()}\n"

    @classmethod
    def from_markdown(cls, text: str) -> Memory:
        m = _FRONTMATTER.match(text)
        if not m:
            raise ValueError("memory file has no YAML frontmatter")
        try:
            meta = plain(yaml.safe_load(m.group(1)))
        except yaml.YAMLError as exc:
            raise ValueError("the frontmatter is not valid YAML") from exc
        if not isinstance(meta, dict):
            raise ValueError("the frontmatter is not a list of fields")
        meta["content"] = m.group(2).strip()
        return cls(**cls._tidy({k: v for k, v in meta.items() if k in cls.__dataclass_fields__}))

    @staticmethod
    def _tidy(meta: dict[str, Any]) -> dict[str, Any]:
        """People edit these files by hand: accept what is clear, name what is not."""
        for name in ("id", "type", "source", "created", "updated"):
            if meta.get(name) in (None, ""):
                raise ValueError(f"{name} is missing")
            meta[name] = str(meta[name])
        for name in ("created", "updated"):
            try:
                datetime.fromisoformat(meta[name].replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"{name} is not a date") from exc
        for name in ("tags", "supersedes", "pending_supersedes"):
            value = meta.get(name) or []
            meta[name] = [str(v) for v in (value if isinstance(value, list) else [value])]
        for name in ("project", "key", "rationale", "superseded_by"):
            meta[name] = str(meta[name]) if meta.get(name) not in (None, "") else None
        if meta.setdefault("status", "active") not in ("active", "superseded", "retracted"):
            raise ValueError(f"status {meta['status']!r} is unknown")
        try:
            meta["confidence"] = float(meta.get("confidence", 0.9))
        except (TypeError, ValueError) as exc:
            raise ValueError("confidence is not a number") from exc
        return meta

    def public(self) -> dict[str, Any]:
        return asdict(self)
