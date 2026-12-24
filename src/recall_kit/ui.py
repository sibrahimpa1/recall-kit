"""Web workspace for the person who owns the memory: read it, travel back in time, settle what
disagrees, limit clients, forget, and see why recall answered what it did.

Local only. It binds to 127.0.0.1 and rejects other Host headers (DNS rebinding). Changes need a
token that only the served page holds, an Origin that is this server, and a JSON body, so another
site open in the same browser cannot make any. Anyone with a login on the same machine can open the
port: use `--read-only` on a shared server.
On a VPS, reach it through an SSH tunnel:  ssh -L 8766:127.0.0.1:8766 you@server
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import admin, tuning
from .access import ClientStore, Views
from .forgetting import registry
from .models import MEMORY_TYPES
from .projects import ProjectBoard
from .review import groups, operations
from .store import MemoryStore, StoreError

WEB = Path(__file__).with_name("web")
OWNER = "you"
NOT_CLIENTS = {OWNER, "", "local", "cli", "import", "recovery", "restore"}
MAX_BODY = 64_000
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; font-src 'self'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
ASSETS = {
    **dict.fromkeys(("app.js", "graph.js", "icons.js"), "text/javascript"),
    "style.css": "text/css",
    "geist.woff2": "font/woff2",
    "geist-LICENSE.txt": "text/plain",
}
log = logging.getLogger("recall.ui")


def create_app(store: MemoryStore | None = None, *, read_only: bool = False) -> Starlette:
    store = store or MemoryStore()
    lock = threading.RLock()
    token = secrets.token_hex(32)

    # ---- reading ------------------------------------------------------------
    def client_store(request: Request) -> ClientStore | None:
        name = request.query_params.get("client")
        return ClientStore(store, Views(store).get(name), name) if name else None

    def clients() -> list[str]:
        wrote = set(store.written_by().values()) - NOT_CLIENTS
        return sorted({*Views(store).all(), *wrote, *(r["client"] for r in store.notices.rows())})

    def overview(_: Request) -> Any:
        brief = admin.daily_brief(store)
        brief.pop("markdown")
        dates = [c["date"][:10] for c in store.git.log(1000)]
        return {
            "stats": store.stats(),
            "brief": brief,
            "history": {"first": min(dates, default=None), "last": max(dates, default=None)},
            "demo": (store.home / "DEMO").exists(),
            "read_only": read_only,
            "waiting": len(groups(store)) + len(_held()),
            "projects": [{"slug": p["slug"], "name": p["name"]} for p in ProjectBoard(store).list()],
            "clients": clients(),
            "types": list(MEMORY_TYPES),
        }

    def timeline(_: Request) -> Any:
        """Per day: how much was added, changed and forgotten. Comes from the audit log: no content."""
        kinds = {"remember": "added", "correct": "changed", "keep": "changed", "merge": "changed"}
        days: dict[str, Counter[str]] = {}
        for e in store.audit_log():
            kind = "forgotten" if e["action"] == "forget" else kinds.get(e["action"])
            if kind:
                days.setdefault(e["ts"][:10], Counter())[kind] += 1
        return [{"day": d, **c} for d, c in sorted(days.items())]

    def memories(request: Request) -> Any:
        q = request.query_params.get("q", "").strip()
        as_of = request.query_params.get("as_of") or None
        kind = request.query_params.get("type") or None
        project = request.query_params.get("project") or None
        status = request.query_params.get("status", "active")
        view = client_store(request)
        meta: dict[str, Any] = {}
        if q or as_of:
            narrow: dict[str, Any] = {"type": kind, "project": project, "as_of": as_of}
            if view:
                res = view.recall(q, k=50, include_superseded=status == "all", **narrow)
            else:
                res = store.recall(
                    q,
                    k=50 if q else 1000,
                    include_superseded=status == "all",
                    include_quarantined=status != "active",
                    **narrow,
                )
            items = res["results"]
            meta = {k: res[k] for k in ("as_of", "snapshot_commit", "message") if k in res}
        else:
            found = store.find(
                type=kind,
                project=project,
                status="active" if status == "active" else None,
                include_quarantined=status != "active" and view is None,
            )
            items = [store._item(m) for m in found if m.status != "retracted"]
            if view:
                items = [view._item(i) for i in items if view._may_see(i["id"])]
        if status == "quarantined":
            items = [i for i in items if i.get("quarantined")]
        return {"items": items, **meta}

    def memory(request: Request) -> Any:
        mem_id = request.path_params["mem_id"]
        view = client_store(request)
        if view:
            return view.history(mem_id)
        out = store.history(mem_id)
        m = store.get(mem_id)
        readers = store.notices.readers([v["id"] for v in out["versions"]])
        seen_by = []
        for name in clients():
            v = Views(store).get(name)
            masked = [] if v.refusal(m) else v.redact(m.content)[1]
            row = {"client": name, "withheld": v.refusal(m), "masked": masked}
            seen_by.append({**row, "read": readers.get(name)})
        return {**out, "seen_by": seen_by}

    def _held() -> list[dict[str, Any]]:
        out = []
        for m in store.all():
            if m.quarantined and m.status == "active":
                replaces = [store._item(o) for o in store.replaced_by(m)]
                out.append({**store._item(m), "replaces": replaces})
        return sorted(out, key=lambda i: i["source"]["updated"], reverse=True)

    def review(_: Request) -> Any:
        return {"groups": groups(store), "conflicts": store.conflicts(), "quarantined": _held()}

    def projects(_: Request) -> Any:
        board = ProjectBoard(store)
        return [board.resume(slug) for slug in board.slugs()]

    def activity(_: Request) -> Any:
        return store.git.log(150)

    def log_(_: Request) -> Any:
        return operations(store, 200)

    def access(_: Request) -> Any:
        views = Views(store)
        saved = views.all()
        wrote = Counter(store.written_by().values())
        out = []
        for name in clients():
            rows = views.preview(views.get(name))
            sees = sum(not r["withheld"] for r in rows)
            out.append(
                {
                    **views.get(name).public(),
                    "limited": name in saved,
                    "sees": sees,
                    "of": len(rows),
                    "wrote": wrote.get(name, 0),
                    "notices": store.notices.overview(name),
                }
            )
        named = {p["slug"]: p["name"] for p in ProjectBoard(store).list()}
        # a memory or a limit can name a project that has no file of its own
        used = {m.project for m in store.find() if m.project} | {
            p for v in saved.values() for p in v.projects or ()
        }
        projects = [{"slug": s, "name": named.get(s, s)} for s in sorted({*named, *used})]
        return {
            "projects": projects,
            "clients": out,
            "tags": sorted({t for m in store.find() for t in m.tags}),
        }

    def explain(request: Request) -> Any:
        view = client_store(request)
        q = request.query_params.get("q", "")[:300]
        return tuning.explain(store, q, allow=view.view.allows if view else None, include_withheld=True)

    def checks(request: Request) -> Any:
        given = {f: request.query_params.get(f) for f in ("min_similarity", "min_coverage", "vector_weight")}
        if not any(given.values()):
            return tuning.Bench(store).report()
        try:
            proposed = tuning.Ranking(**{f: float(v or "") for f, v in given.items()}).checked()
        except ValueError as exc:
            raise StoreError("the settings must be numbers") from exc
        return tuning.Bench(store).report(proposed)

    def suggest(_: Request) -> Any:
        return tuning.Bench(store).suggest()

    def plan(request: Request) -> Any:
        out = store.forget_plan(request.path_params["mem_id"])
        rows = store.notices.rows(ids=[v["id"] for v in out["versions"]])
        return {**out, "readers": sorted({r["client"] for r in rows})}

    def receipts(_: Request) -> Any:
        return store.forgetter.list_receipts()

    def receipt(request: Request) -> Any:
        out = store.forgetter.verify(request.path_params["receipt"])
        return {**out, "readers": store.notices.readers(out["ids"])}

    def backups(_: Request) -> Any:
        gone = {r["id"] for r in store.forgetter.buried()}
        return [
            {
                "name": name,
                "created": b["created"],
                "memories": len(b["ids"]),
                "forgotten": sorted(gone & set(b["ids"])),
                "found": Path(b["path"]).exists(),
            }
            for name, b in sorted(registry(store.home).items(), reverse=True)
        ]

    def health(_: Request) -> Any:
        return store.doctor()

    # ---- changing -------------------------------------------------------------
    def told(res: dict[str, Any]) -> dict[str, Any]:
        """Which agents have the old version and will hear of this with their next question."""
        old = res.get("superseded") or res.get("supersedes") or res.get("ids") or []
        return {**res, "tells": store.notices.waiting([old] if isinstance(old, str) else old)}

    def set_access(client: str, entry: dict | None = None) -> Any:
        views = Views(store)
        if entry is None:
            views.remove(client, actor=OWNER)
            return {"status": "removed"}
        return views.set(client, entry, actor=OWNER).public()

    def preview_access(client: str, entry: dict) -> Any:
        views = Views(store)
        return views.preview(views._parse(client, entry))

    def set_tuning(ranking: dict | None = None) -> Any:
        try:
            wanted = tuning.Ranking(**ranking) if ranking is not None else None
        except TypeError as exc:
            raise StoreError("unknown setting") from exc
        return tuning.save_ranking(store, wanted, actor=OWNER)

    def remember(content: str, source: str, type: str = "fact", project: str | None = None) -> Any:
        return store.remember(content, source=source, type=type, project=project or None, actor=OWNER)

    def correct(id: str, content: str, source: str, reason: str | None = None) -> Any:
        if store.get(id).status == "superseded":  # changed in another tab or by an agent since
            raise StoreError("this was changed since you opened it; look at the current version first")
        return told(store.correct(id, content, source=source, reason=reason or None, actor=OWNER))

    def resolve(
        ids: list, action: str, keep: str | None = None, content: str | None = None, source: str | None = None
    ) -> Any:
        if not all(isinstance(i, str) for i in ids):
            raise StoreError("ids must be text")
        return told(store.resolve(ids, action, keep=keep, content=content, source=source, actor=OWNER))

    def approve(id: str) -> Any:
        return told(store.approve(id, actor=OWNER))

    def forget(id: str) -> Any:
        return told(store.forget(id, actor=OWNER))

    def undo(operation: str) -> Any:
        return told(store.undo(operation, actor=OWNER))

    def add_check(query: str, expect: str | None = None) -> Any:
        return tuning.add_check(store, query, expect, actor=OWNER)

    def remove_check(id: str) -> Any:
        tuning.remove_check(store, id, actor=OWNER)
        return {"status": "removed"}

    # ---- wiring ------------------------------------------------------------------
    def get(path: str, handler: Callable[[Request], Any]) -> Route:
        def endpoint(request: Request) -> Response:
            return _answer(lambda: handler(request), lock)

        return Route(path, endpoint)

    def post(path: str, handler: Callable[..., Any]) -> Route:
        async def endpoint(request: Request) -> Response:
            if read_only:
                return _problem("this workspace is read-only", 403)
            origin = request.headers.get("origin")
            if origin != f"http://{request.headers.get('host')}":
                return _problem("changes are only accepted from this page", 403)
            if not secrets.compare_digest(request.headers.get("x-recall-token", "").encode(), token.encode()):
                return _problem("the page is out of date; reload it", 403)
            if request.headers.get("content-type", "").partition(";")[0] != "application/json":
                return _problem("expected JSON", 415)
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    return _problem("too much text", 413)
            try:
                kwargs = _arguments(handler, json.loads(body))
            except (ValueError, StoreError) as exc:
                return _problem(str(exc) if isinstance(exc, StoreError) else "expected JSON", 400)
            return await run_in_threadpool(_answer, lambda: handler(**kwargs), lock)

        return Route(path, endpoint, methods=["POST"])

    def index(_: Request) -> Response:
        return HTMLResponse((WEB / "index.html").read_text().replace("{{token}}", token))

    def asset(request: Request) -> Response:
        name = request.path_params["name"]
        kind = ASSETS.get(name)
        if kind is None:
            return Response("not found", status_code=404)
        return Response((WEB / name).read_bytes(), media_type=kind)

    app = Starlette(
        routes=[
            Route("/", index),
            Route("/web/{name}", asset),
            get("/api/overview", overview),
            get("/api/timeline", timeline),
            get("/api/memories", memories),
            get("/api/memory/{mem_id}", memory),
            get("/api/memory/{mem_id}/plan", plan),
            get("/api/review", review),
            get("/api/projects", projects),
            get("/api/activity", activity),
            get("/api/operations", log_),
            get("/api/access", access),
            get("/api/explain", explain),
            get("/api/checks", checks),
            get("/api/checks/suggest", suggest),
            get("/api/receipts", receipts),
            get("/api/receipts/{receipt}", receipt),
            get("/api/backups", backups),
            get("/api/health", health),
            post("/api/remember", remember),
            post("/api/correct", correct),
            post("/api/resolve", resolve),
            post("/api/approve", approve),
            post("/api/forget", forget),
            post("/api/undo", undo),
            post("/api/access/save", set_access),
            post("/api/access/preview", preview_access),
            post("/api/checks/add", add_check),
            post("/api/checks/remove", remove_check),
            post("/api/tuning", set_tuning),
        ]
    )
    return _LocalOnly(app)  # type: ignore[return-value]


def _problem(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _answer(work: Callable[[], Any], lock: threading.RLock) -> JSONResponse:
    try:
        with lock:
            return JSONResponse(work())
    except StoreError as exc:
        return _problem(str(exc), 404 if "not found" in str(exc) else 400)
    except Exception:
        log.exception("request failed")
        return _problem("something went wrong; see the terminal", 500)


def _arguments(handler: Callable[..., Any], data: Any) -> dict[str, Any]:
    """The handler's own signature is the schema: known names, right types, nothing missing."""
    import inspect
    import typing

    if not isinstance(data, dict):
        raise StoreError("expected a JSON object")
    hints = typing.get_type_hints(handler)
    params = inspect.signature(handler).parameters
    if unknown := set(data) - set(params):
        raise StoreError(f"unknown field: {', '.join(sorted(unknown))}")
    for name, p in params.items():
        if name not in data:
            if p.default is inspect.Parameter.empty:
                raise StoreError(f"{name} is missing")
        elif not isinstance(data[name], hints[name]):
            raise StoreError(f"{name} has the wrong type")
    return data


class _LocalOnly:
    """Only Host headers that name this machine, and the same safety headers on every reply."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"content-security-policy", CSP.encode()),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        host = dict(scope["headers"]).get(b"host", b"").decode("latin-1").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost", "[::1]"):
            return await Response("forbidden host", status_code=403)(scope, receive, with_headers)
        await self.app(scope, receive, with_headers)


def run(port: int = 8766, *, open_browser: bool = False, read_only: bool = False) -> None:
    import uvicorn

    if open_browser:
        import webbrowser

        threading.Timer(0.8, webbrowser.open, [f"http://127.0.0.1:{port}"]).start()
    uvicorn.run(create_app(read_only=read_only), host="127.0.0.1", port=port, log_level="warning")
