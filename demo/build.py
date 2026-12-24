"""Build the static demo: the workspace page with its data and a browser stand-in for the server.

    uv run python demo/build.py            # writes demo/dist, ready for any static host

The data is made by the real store: `rk demo` runs here, and its files, git history and audit log are
exported. The word lists, patterns and limits come from the Python modules as well, so the browser
code in this folder holds logic only. `tests/test_demo.py` compares its answers with the server's.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import secrets
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

os.environ["RECALL_EMBEDDER"] = "hashing"  # small enough to run in the page; the semantic model is not

from recall_kit import access, forgetting, index, models, review, safety, seed, tuning, ui
from recall_kit.embed import HashingEmbedder
from recall_kit.projects import ProjectBoard
from recall_kit.store import MAX_CONTENT, MAX_FIELD, MemoryStore

HERE = Path(__file__).parent
SCRIPTS = ("page.js", "engine.js", "search.js", "rules.js")
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'"
)


def _pattern(p: re.Pattern[str]) -> dict[str, str]:
    return {"source": p.pattern, "flags": "i" if p.flags & re.I else ""}


def rules() -> dict[str, Any]:
    e = HashingEmbedder()
    return {
        "types": list(models.MEMORY_TYPES),
        "max_content": MAX_CONTENT,
        "max_field": MAX_FIELD,
        "injection": [[name, _pattern(p)] for name, p in safety.INJECTION_PATTERNS],
        "number": _pattern(safety._NUM),
        "negation": _pattern(safety._NEG),
        "days": safety._DAYS,
        "months": safety._MONTHS,
        "opposites": safety._OPPOSITES,
        "stopwords": sorted(index.STOPWORDS),
        "masks": {name: _pattern(p) for name, p in access.MASKS.items()},
        "text_keys": sorted(access._TEXT_KEYS),
        "telling": _pattern(forgetting._TELLING),
        "date": _pattern(forgetting._DATE),
        "undoable": list(review.UNDOABLE),
        "rrf_k": tuning.RRF_K,
        "not_clients": sorted(ui.NOT_CLIENTS),
        "embedder": {
            "name": e.name,
            "dim": e.dim,
            "conflict_similarity": e.conflict_similarity,
        },
        "ranking": tuning.asdict(tuning.Ranking.default(e)),
    }


def export(store: MemoryStore) -> dict[str, Any]:
    """The store as the browser gets it: no key, no digests, no paths of this computer."""

    def memory(text: str) -> dict[str, Any]:
        m = models.Memory.from_markdown(text)
        return {**m.frontmatter(), "content": m.content}

    git = store.git
    log = git.log(100_000)[::-1]
    number = {c["commit"]: n for n, c in enumerate(log)}
    past: dict[str, list[Any]] = {}
    for path in sorted(p for p in git.all_paths() if p.startswith("memories/")):
        rows = []
        for c in reversed(git.file_log(path)):
            text = git.show(c["commit"], path)
            rows.append([number[c["commit"]], memory(text) if text is not None else None])
        past[Path(path).stem] = rows
    projects = {}
    for slug in ProjectBoard(store).slugs():
        text = (store.proj_dir / f"{slug}.md").read_text()
        projects[slug] = {
            "data": ProjectBoard(store).get(slug),
            "lines": text.partition("\n---\n")[2].splitlines(),
            "commit": git.last_commit(f"projects/{slug}.md"),
        }
    receipts = [
        {k: v for k, v in r.items() if k not in ("mac", "digests")} for r in store.forgetter.list_receipts()
    ]
    return {
        "commits": [{"commit": c["commit"], "date": c["date"]} for c in log],
        "memories": {m.id: {**m.frontmatter(), "content": m.content} for m in store.all()},
        "rows": [r["id"] for r in store.index.rows()],
        "past": past,
        "projects": projects,
        "audit": store.audit_log(),
        "conflicts": [list(c) for c in store.index.conflicts()],
        "dismissed": store._dismissed(),
        "checks": store.checks(),
        "access": {k: v.public() for k, v in access.Views(store).all().items()},
        "tuning": tuning.load_tuning(store).get(store.index.embedder.name),
        "buried": [{"id": r["id"], "ts": r["ts"]} for r in store.forgetter.buried()],
        "backups": {
            name: {"created": b["created"], "ids": b["ids"]}
            for name, b in forgetting.registry(store.home).items()
        },
        "receipts": receipts,
        "reads": store.notices.rows(),
    }


@contextmanager
def _repeatable() -> Iterator[None]:
    """The same ids on every build, so a deploy that changes nothing keeps what a visitor has done."""
    dice, hex_, bytes_ = random.Random(1), secrets.token_hex, secrets.token_bytes
    secrets.token_hex = lambda n=None: dice.randbytes(n or 32).hex()  # type: ignore[assignment]
    secrets.token_bytes = lambda n=None: dice.randbytes(n or 32)  # type: ignore[assignment]
    try:
        yield
    finally:
        secrets.token_hex, secrets.token_bytes = hex_, bytes_


def sample_store(home: Path) -> MemoryStore:
    with _repeatable():
        with seed.at("2026-10-12T08:00:00.000Z"):
            store = MemoryStore(home)
        seed.demo(store)
    return store


def data(store: MemoryStore) -> dict[str, Any]:
    out: dict[str, Any] = {"rules": rules(), "state": export(store)}
    text = json.dumps(out, sort_keys=True)
    return {"version": hashlib.sha256(text.encode()).hexdigest()[:12], **out}


def page() -> str:
    html = (ui.WEB / "index.html").read_text()
    for old, new in (
        ("{{token}}", ""),
        ('href="/web/style.css"', 'href="style.css"'),
        (
            '<script src="/web/app.js" type="module"></script>',
            '<script src="page.js" type="module"></script>\n<script src="app.js" type="module"></script>',
        ),
        (
            '<meta charset="utf-8">',
            f'<meta charset="utf-8">\n<meta http-equiv="Content-Security-Policy" content="{CSP}">\n'
            '<meta name="referrer" content="no-referrer">',
        ),
        (
            "<title>",
            '<meta name="description" content="One memory for all your AI agents: see it, correct it, '
            'limit it, erase it.">\n<title>',
        ),
        (
            "Demo data</a></p>",
            'Demo data</a> <button type="button" class="link" id="reset">Reset</button></p>',
        ),
    ):
        if html.count(old) != 1:
            raise SystemExit(f"web/index.html changed: {old!r} is not there exactly once")
        html = html.replace(old, new)
    return html


def build(out: Path, home: Path) -> MemoryStore:
    store = sample_store(home)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    (out / "index.html").write_text(page())
    for name in ui.ASSETS:
        shutil.copyfile(ui.WEB / name, out / name)
    for name in SCRIPTS:
        shutil.copyfile(HERE / name, out / name)
    text = json.dumps(data(store), ensure_ascii=False, separators=(",", ":"))
    (out / "data.js").write_text(f"export default {text};\n")
    (out / ".nojekyll").touch()
    return store


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "dist"
    with tempfile.TemporaryDirectory() as tmp:
        build(out, Path(tmp) / "store").close()
    size = sum(p.stat().st_size for p in out.iterdir())
    print(f"{out}: {size / 1000:.0f} kB")


if __name__ == "__main__":
    main()
