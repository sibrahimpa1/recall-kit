"""`rk` command line: the same operations as the MCP tools, plus ops commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from . import admin, backup, tuning
from .access import Views
from .auth import new_token
from .projects import ProjectBoard, _parse_day
from .review import operations
from .store import MemoryStore, StoreError

app = typer.Typer(
    help="recall-kit: persistent memory + project continuity for AI agents.", no_args_is_help=True
)
project_app = typer.Typer(
    help="Project status, decisions, blockers, next steps, follow-ups.", no_args_is_help=True
)
backup_app = typer.Typer(help="Encrypted backups (RECALL_BACKUP_PASSPHRASE).", no_args_is_help=True)
token_app = typer.Typer(help="Scoped API tokens for the HTTP server.", no_args_is_help=True)
access_app = typer.Typer(help="What each client may see.", no_args_is_help=True)
check_app = typer.Typer(help="Questions with known answers, and recall settings.", no_args_is_help=True)
app.add_typer(access_app, name="access")
app.add_typer(check_app, name="check")
app.add_typer(project_app, name="project")
app.add_typer(backup_app, name="backup")
app.add_typer(token_app, name="token")
console = Console()
ACTOR = os.environ.get("RECALL_ACTOR", "cli")


@app.callback()
def _root(
    home: Annotated[
        Path | None, typer.Option(help="Store directory (default $RECALL_HOME or ~/.recall-kit)")
    ] = None,
) -> None:
    if home:
        os.environ["RECALL_HOME"] = str(home)


def _store() -> MemoryStore:
    return MemoryStore()


def _out(data: Any, as_json: bool = True) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    else:
        console.print(data)


def _fail(exc: Exception) -> NoReturn:
    console.print(f"[red]error:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
    raise typer.Exit(1)


@app.command()
def init() -> None:
    """Create (or open) the store and print its location."""
    _out(_store().stats())


@app.command()
def remember(
    content: str,
    source: Annotated[str, typer.Option(help="Where this came from (required)")],
    type: Annotated[str, typer.Option("--type", "-t")] = "fact",
    tag: Annotated[list[str] | None, typer.Option("--tag")] = None,
    project: str | None = None,
    key: str | None = None,
    confidence: float = 0.9,
    force: bool = False,
) -> None:
    """Save a memory."""
    try:
        _out(
            _store().remember(
                content,
                type=type,
                source=source,
                tags=tag,
                project=project,
                key=key,
                confidence=confidence,
                actor=ACTOR,
                force=force,
            )
        )
    except StoreError as exc:
        _fail(exc)


@app.command()
def recall(
    query: str,
    k: Annotated[int, typer.Option("-k", help="Max results")] = 5,
    type: Annotated[str | None, typer.Option("--type", "-t")] = None,
    project: str | None = None,
    all_versions: Annotated[bool, typer.Option("--all-versions")] = False,
    as_of: Annotated[
        str | None, typer.Option("--as-of", help="Answer as of a date (YYYY-MM-DD) or ISO time")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Hybrid search; every hit shows its source. --as-of travels back in time."""
    try:
        res = _store().recall(
            query, k=k, type=type, project=project, include_superseded=all_versions, as_of=as_of
        )
    except StoreError as exc:
        _fail(exc)
    if as_json:
        return _out(res)
    if not res["results"]:
        console.print(f"recall: {query!r}", highlight=False)
        console.print(
            "[dim]No relevant memory. recall-kit returns nothing rather than the nearest unrelated one.[/dim]"
        )
        return None
    title = f"recall: {query!r}" + (f"  (as of {as_of})" if as_of else "")
    table = Table(title=title, show_lines=True)
    for col in ("citation", "type", "content", "source"):
        table.add_column(col, overflow="fold")
    for r in res["results"]:
        src = r["source"]
        flag = " [yellow](conflict)[/yellow]" if r.get("conflicts_with") else ""
        if r.get("changed_since"):
            flag += " [yellow](changed since)[/yellow]"
        if r.get("matched_earlier_version"):
            flag += " [dim](matched an earlier version)[/dim]"
        table.add_row(
            escape(r["citation"]),
            r["type"],
            escape(r["content"]) + flag,
            escape(f"{src['origin']}\n{src['file']} @ {(src['commit'] or '')[:8]}"),
        )
    console.print(table)


@app.command()
def correct(
    mem_id: str, content: str, source: Annotated[str, typer.Option()], reason: str | None = None
) -> None:
    """Supersede a stale memory with a corrected version."""
    try:
        _out(_store().correct(mem_id, content, source=source, reason=reason, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@app.command()
def forget(
    mem_id: str, yes: Annotated[bool, typer.Option("--yes", help="Confirm permanent deletion")] = False
) -> None:
    """Permanently delete a memory (all versions, every layer). Without --yes: show what would go."""
    try:
        store = _store()
        if yes:
            return _out(store.forget(mem_id, actor=ACTOR))
        _out(store.forget_plan(mem_id))
    except StoreError as exc:
        _fail(exc)
    _fail(StoreError("nothing deleted yet; this is permanent: re-run with --yes"))


@app.command()
def receipts(
    receipt: Annotated[str | None, typer.Argument(help="Check this receipt again, now")] = None,
) -> None:
    """Deletion receipts. With an id: is it genuine, and is every layer still clean?"""
    try:
        forgetter = _store().forgetter
        if receipt is None:
            keep = ("receipt", "ts", "actor", "ids", "ok", "backups", "mentions")
            return _out([{k: r.get(k) for k in keep} for r in forgetter.list_receipts()])
        res = forgetter.verify(receipt)
    except StoreError as exc:
        _fail(exc)
    _out(res)
    if not res["ok"]:
        raise typer.Exit(1)


@app.command()
def resolve(
    ids: list[str],
    keep: Annotated[str | None, typer.Option(help="This one replaces the others")] = None,
    merge: Annotated[str | None, typer.Option(help="New text that replaces all of them")] = None,
    both: Annotated[bool, typer.Option("--both", help="Both are true; stop flagging them")] = False,
    source: str | None = None,
    reason: str | None = None,
) -> None:
    """Settle memories that disagree."""
    chosen = [a for a, on in (("keep", keep), ("merge", merge), ("both", both)) if on]
    if len(chosen) != 1:
        _fail(StoreError("choose one of --keep, --merge or --both"))
    try:
        _out(
            _store().resolve(
                ids, chosen[0], keep=keep, content=merge, source=source, reason=reason, actor=ACTOR
            )
        )
    except StoreError as exc:
        _fail(exc)


@app.command()
def undo(operation: str) -> None:
    """Take back an operation (see `rk log`)."""
    try:
        _out(_store().undo(operation, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@app.command()
def notices(client: Annotated[str | None, typer.Argument()] = None) -> None:
    """Changes to memories an agent was given: what it was told, and what it hears next (told: null)."""
    store = _store()
    names = [client] if client else sorted({r["client"] for r in store.notices.rows()})
    _out({n: store.notices.overview(n) for n in names})


@app.command("log")
def log_(limit: int = 20) -> None:
    """Recent operations: who did what, and whether it can still be undone."""
    _out(operations(_store(), limit))


@app.command()
def explain(query: str, client: str | None = None, k: Annotated[int, typer.Option("-k")] = 5) -> None:
    """Why recall answers what it answers: the evidence for every candidate, kept or dropped."""
    try:
        store = _store()
        view = Views(store).get(client) if client else None
        res = tuning.explain(store, query, k=k, allow=view.allows if view else None, include_withheld=True)
    except StoreError as exc:
        _fail(exc)
    table = Table(title=escape(f"explain: {query!r}"))
    for col in ("#", "outcome", "meaning", "words", "matched", "content"):
        table.add_column(col, overflow="fold")
    for c in res["candidates"]:
        table.add_row(
            str(c["position"] or ""),
            c["outcome"],
            f"{c['similarity']:.2f}{' *' if c['by_meaning'] else ''}",
            f"{c['coverage']:.0%}{' *' if c['by_words'] else ''}",
            escape(" ".join(c["words"])),
            escape(c["content"]),
        )
    console.print(table)


# ---- access ------------------------------------------------------------------------------
@access_app.command("list")
def access_list() -> None:
    """Every client with limits. A client that is not listed sees everything."""
    try:
        _out([v.public() for v in Views(_store()).all().values()])
    except StoreError as exc:
        _fail(exc)


@access_app.command("set")
def access_set(
    client: str,
    project: Annotated[list[str] | None, typer.Option(help="Only these projects")] = None,
    no_unfiled: Annotated[bool, typer.Option("--no-unfiled", help="Hide memories without a project")] = False,
    type: Annotated[list[str] | None, typer.Option("--type", help="Only these types")] = None,
    hide_tag: Annotated[list[str] | None, typer.Option()] = None,
    mask: Annotated[list[str] | None, typer.Option(help="email | phone | amount | link")] = None,
    term: Annotated[list[str] | None, typer.Option(help="Exact words to mask")] = None,
) -> None:
    """Replace what a client may see."""
    entry = {
        "projects": project or None,
        "unfiled": not no_unfiled,
        "types": type or None,
        "hide_tags": hide_tag or None,
        "mask": mask or None,
        "terms": term or None,
    }
    try:
        _out(Views(_store()).set(client, entry, actor=ACTOR).public())
    except StoreError as exc:
        _fail(exc)


@access_app.command("remove")
def access_remove(client: str) -> None:
    """Remove a client's limits: it sees everything again."""
    try:
        Views(_store()).remove(client, actor=ACTOR)
    except StoreError as exc:
        _fail(exc)


@access_app.command("preview")
def access_preview(client: str) -> None:
    """Every current memory as this client gets it."""
    try:
        views = Views(_store())
        rows = views.preview(views.get(client))
    except StoreError as exc:
        _fail(exc)
    table = Table()
    for col in ("id", "what the client gets"):
        table.add_column(col, overflow="fold")
    for r in rows:
        table.add_row(
            r["id"],
            f"[dim]withheld ({escape(r['withheld'])})[/dim]" if r["withheld"] else escape(r["content"]),
        )
    console.print(table)


# ---- checks and tuning ---------------------------------------------------------------------
@check_app.command("add")
def check_add(
    query: str,
    expect: Annotated[str | None, typer.Option(help="The memory that should come first")] = None,
    nothing: Annotated[bool, typer.Option("--nothing", help="Recall should return nothing")] = False,
) -> None:
    """Save a question with its right answer."""
    if bool(expect) == nothing:
        _fail(StoreError("say what is right: --expect ID or --nothing"))
    try:
        _out(tuning.add_check(_store(), query, expect, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@check_app.command("remove")
def check_remove(check_id: str) -> None:
    try:
        tuning.remove_check(_store(), check_id, actor=ACTOR)
    except StoreError as exc:
        _fail(exc)


@check_app.command("run")
def check_run() -> None:
    """Run all checks. Exit code 1 if one fails."""
    report = tuning.Bench(_store()).report()
    _out(report)
    if report["passed"] < report["total"]:
        raise typer.Exit(1)


@check_app.command("tune")
def check_tune(
    save: Annotated[bool, typer.Option("--save", help="Use the suggested settings")] = False,
    reset: Annotated[bool, typer.Option("--reset", help="Back to the defaults")] = False,
) -> None:
    """Search the recall settings for the ones that pass the most checks."""
    store = _store()
    if reset:
        return _out(tuning.save_ranking(store, None, actor=ACTOR))
    try:
        found = tuning.Bench(store).suggest()
    except StoreError as exc:
        _fail(exc)
    found.pop("checks")
    if save:
        tuning.save_ranking(store, tuning.Ranking(**found["suggested"]), actor=ACTOR)
    _out({**found, "saved": save})


@app.command()
def history(mem_id: str) -> None:
    """All versions of a memory with git commits."""
    try:
        _out(_store().history(mem_id))
    except StoreError as exc:
        _fail(exc)


@app.command()
def conflicts() -> None:
    """Current memories that appear to disagree."""
    _out(_store().conflicts())


@app.command()
def approve(mem_id: str) -> None:
    """Release a quarantined memory after human review."""
    try:
        _out(_store().approve(mem_id, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@app.command("list")
def list_(
    type: Annotated[str | None, typer.Option("--type", "-t")] = None,
    project: str | None = None,
    status: str = "active",
) -> None:
    """List memories (newest first)."""
    rows = _store().find(type=type, project=project, status=status or None)
    _out(
        [
            {
                "id": m.id,
                "type": m.type,
                "content": m.content,
                "source": m.source,
                "updated": m.updated,
                "quarantined": m.quarantined,
            }
            for m in rows
        ]
    )


@app.command()
def stats() -> None:
    _out(_store().stats())


@app.command()
def doctor() -> None:
    """Check files, index, vectors and git agree. Exit code 1 on problems."""
    report = _store().doctor()
    _out(report)
    if not report["ok"]:
        raise typer.Exit(1)


@app.command()
def reindex() -> None:
    """Rebuild the SQLite index (FTS + vectors + conflicts) from the markdown files."""
    _out(_store().reindex())


# ---- projects ----------------------------------------------------------------------------
@project_app.command("update")
def project_update(
    slug: str,
    name: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    note: str | None = None,
) -> None:
    """Create or update a project."""
    try:
        _out(
            ProjectBoard(_store()).upsert(
                slug, name=name, status=status, summary=summary, note=note, actor=ACTOR
            )
        )
    except StoreError as exc:
        _fail(exc)


@project_app.command("add")
def project_add(slug: str, kind: str, text: str, due: str | None = None, owner: str | None = None) -> None:
    """Add a blocker | next_step | followup."""
    try:
        _out(ProjectBoard(_store()).add_item(slug, kind, text, due=due, owner=owner, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@project_app.command("close")
def project_close(slug: str, item_id: str) -> None:
    """Resolve/complete an item (b1, n2, f3)."""
    try:
        _out(ProjectBoard(_store()).close_item(slug, item_id, actor=ACTOR))
    except StoreError as exc:
        _fail(exc)


@project_app.command("decide")
def project_decide(
    slug: str, decision: str, why: Annotated[str, typer.Option()], source: Annotated[str, typer.Option()]
) -> None:
    """Record a decision with its rationale."""
    try:
        _out(
            ProjectBoard(_store()).record_decision(slug, decision, rationale=why, source=source, actor=ACTOR)
        )
    except StoreError as exc:
        _fail(exc)


@project_app.command("list")
def project_list() -> None:
    _out(ProjectBoard(_store()).list())


@app.command()
def resume(slug: str, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Briefing to resume a project in a fresh session."""
    try:
        b = ProjectBoard(_store()).resume(slug)
    except StoreError as exc:
        _fail(exc)
    if as_json:
        _out(b)
    else:
        typer.echo(b["markdown"])


@app.command()
def brief(today: str | None = None, as_json: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Daily brief: due follow-ups, stale/blocked projects, memory hygiene."""
    try:
        b = admin.daily_brief(_store(), today=_parse_day(today) if today else None)
    except StoreError as exc:
        _fail(exc)
    if as_json:
        _out(b)
    else:
        console.print(Markdown(b["markdown"]))


@app.command()
def ics(out: Annotated[Path, typer.Option()] = Path("followups.ics"), include_done: bool = False) -> None:
    """Export follow-ups as an iCalendar file (subscribe to it or import it)."""
    out.write_text(admin.followups_ics(_store(), include_done=include_done), newline="")
    _out({"written": str(out)})


# ---- ops ---------------------------------------------------------------------------------
@backup_app.command("create")
def backup_create(out: Annotated[Path, typer.Option()] = Path("backups")) -> None:
    try:
        _out(backup.create(_store().home, out))
    except backup.BackupError as exc:
        _fail(exc)


@backup_app.command("restore")
def backup_restore(
    file: Path,
    to: Annotated[Path, typer.Option()],
    force: bool = False,
    forgotten: Annotated[
        Path | None, typer.Option(help="tombstones.jsonl kept elsewhere: do not bring these back")
    ] = None,
    without_history: Annotated[
        bool, typer.Option("--without-history", help="Only the files, if the git history is damaged")
    ] = False,
) -> None:
    """Decrypt, extract, verify hashes and git history, drop what was forgotten, rebuild the index, run doctor."""
    try:
        _out(backup.restore(file, to, force=force, forgotten=forgotten, without_history=without_history))
    except backup.BackupError as exc:
        _fail(exc)


@backup_app.command("verify")
def backup_verify(file: Path) -> None:
    """Prove a backup restores (into a temp dir)."""
    try:
        _out(backup.verify(file))
    except backup.BackupError as exc:
        _fail(exc)


@backup_app.command("scrub")
def backup_scrub(file: Path) -> None:
    """Remove everything this store has forgotten from an older backup file."""
    try:
        _out(backup.scrub(file, _store().home))
    except backup.BackupError as exc:
        _fail(exc)


@backup_app.command("prune")
def backup_prune(out: Annotated[Path, typer.Option()] = Path("backups"), keep: int = 14) -> None:
    _out({"removed": backup.prune(out, keep, _store().home)})


@token_app.command("new")
def token_new(
    name: Annotated[str, typer.Option()], scopes: Annotated[str, typer.Option()] = "read,write"
) -> None:
    """Generate a token. Give the secret to the client; add the hash line to RECALL_TOKENS."""
    try:
        secret, line = new_token(name, [s.strip() for s in scopes.split(",")])
    except ValueError as exc:
        _fail(exc)
    console.print("[bold]Client secret[/bold] (shown once, store it in the client's env):")
    typer.echo(secret)
    console.print("[bold]Server entry[/bold] (append to RECALL_TOKENS, separated by ';'):")
    typer.echo(line)


@app.command("import")
def import_(
    path: Path,
    origin: Annotated[str, typer.Option(help='Where this came from, e.g. "ChatGPT saved memories"')],
    project: str | None = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be imported")] = False,
) -> None:
    """Import a text/markdown file or a folder of notes (ChatGPT/Claude memory lists, Notion export)."""
    from .importer import collect, import_items

    try:
        items = collect(path, origin)
    except (OSError, StoreError) as exc:
        _fail(exc)
    _out(import_items(_store(), items, project=project, dry_run=dry_run, actor=ACTOR))


@app.command()
def ui(
    port: int = 8766,
    open_browser: Annotated[bool, typer.Option("--open")] = False,
    read_only: Annotated[bool, typer.Option("--read-only", help="No changes from the browser")] = False,
) -> None:
    """Web workspace on http://127.0.0.1:PORT (local only)."""
    from . import ui as dashboard

    dashboard.run(port, open_browser=open_browser, read_only=read_only)


@app.command()
def serve(http: bool = False, host: str = "127.0.0.1", port: int = 8765) -> None:
    """Run the MCP server (stdio by default, Streamable HTTP with --http)."""
    from . import server

    if http:
        server.run_http(host, port)
    else:
        server.run_stdio()


@app.command()
def demo(reset: bool = False) -> None:
    """Load fictional sample data (made-up clients and projects) into an empty store."""
    from .seed import demo as load

    try:
        _out(load(_store(), reset=reset))
    except StoreError as exc:
        _fail(exc)


if __name__ == "__main__":
    app()
