"""Web workspace: serves data, travels in time, and accepts changes only from its own page."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from recall_kit.projects import ProjectBoard
from recall_kit.seed import seed
from recall_kit.store import MemoryStore
from recall_kit.ui import MAX_BODY, create_app

from .conftest import free_port


@pytest.fixture
def dashboard(home: Path) -> Iterator[str]:
    store = MemoryStore(home)
    seed(store)
    store.remember("<img src=x onerror=alert(1)> is a note with markup.", source="xss probe")
    store.close()
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "recall_kit.cli", "ui", "--port", str(port)],
        env={**os.environ, "RECALL_HOME": str(home)},
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/api/overview", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _get(url: str) -> dict:
    return json.loads(urllib.request.urlopen(url, timeout=10).read())


def test_dashboard_api(dashboard: str) -> None:
    over = _get(dashboard + "/api/overview")
    assert over["stats"]["superseded"] == 2 and over["brief"]["memory_conflicts"] == 1
    assert len(over["brief"]["quarantined_memories"]) == 1 and over["history"]["first"] == "2026-10-12"

    q = urllib.parse.quote("Tallow invoice terms")
    now = _get(f"{dashboard}/api/memories?q={q}")["items"]
    assert "net-45" in now[0]["content"]
    then = _get(f"{dashboard}/api/memories?q={q}&as_of=2026-10-25")
    assert "net-30" in then["items"][0]["content"] and then["items"][0]["changed_since"]

    listed = _get(dashboard + "/api/memories")["items"]
    assert all(m["status"] == "active" and not m.get("quarantined") for m in listed)
    assert len(_get(dashboard + "/api/memories?status=quarantined")["items"]) == 1

    hist = _get(f"{dashboard}/api/memory/{now[0]['id']}")
    assert len(hist["versions"]) == 2 and hist["current"] == now[0]["id"]

    review = _get(dashboard + "/api/review")
    assert len(review["conflicts"]) == 1 and review["quarantined"][0]["quarantine_reason"]
    projects = _get(dashboard + "/api/projects")
    assert {p["slug"] for p in projects} == {"northwind-relaunch", "vps-hardening"}
    assert _get(dashboard + "/api/activity")[0]["commit"]


def test_dashboard_is_local_and_escapes_content(dashboard: str) -> None:
    page = urllib.request.urlopen(dashboard + "/")
    html = page.read().decode()
    assert "script-src" in page.headers["Content-Security-Policy"]
    script = urllib.request.urlopen(dashboard + "/web/app.js").read().decode()
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "innerHTML" not in html and "onerror=alert" not in html  # content only via textContent

    with pytest.raises(urllib.error.HTTPError) as post:
        urllib.request.urlopen(urllib.request.Request(dashboard + "/api/memories", data=b"{}", method="POST"))
    assert post.value.code == 405

    with pytest.raises(urllib.error.HTTPError) as rebind:  # DNS-rebinding style request
        urllib.request.urlopen(
            urllib.request.Request(dashboard + "/api/overview", headers={"Host": "evil.example"})
        )
    assert rebind.value.code == 403


ORIGIN = "http://127.0.0.1:8766"


class Page:
    """The workspace as the browser page uses it: same origin, with the token from the page."""

    def __init__(self, store: MemoryStore, **kw: bool) -> None:
        self.http = TestClient(create_app(store, **kw), base_url=ORIGIN)
        found = re.search(r'recall-token" content="(\w+)"', self.http.get("/").text)
        assert found
        self.headers = {"Origin": ORIGIN, "X-Recall-Token": found.group(1)}

    def get(self, path: str) -> dict:
        res = self.http.get(f"/api/{path}")
        assert res.status_code == 200, res.text
        return res.json()

    def post(self, path: str, status: int = 200, **body: object) -> dict:
        res = self.http.post(f"/api/{path}", json=body, headers=self.headers)
        assert res.status_code == status, res.text
        return res.json()


@pytest.fixture
def store(home: Path) -> MemoryStore:
    s = MemoryStore(home)
    seed(s)
    return s


def test_changes_need_the_page_token_origin_and_json(store: MemoryStore) -> None:
    page = Page(store)
    body = {"content": "Planted.", "source": "elsewhere"}

    def send(**headers: str) -> int:
        given = {k: v for k, v in {**page.headers, **headers}.items() if v}
        return page.http.post("/api/remember", json=body, headers=given).status_code

    assert send(**{"X-Recall-Token": ""}) == 403
    assert send(**{"X-Recall-Token": "0" * 64}) == 403
    assert send(Origin="http://evil.example") == 403
    assert send(Origin="null") == 403
    assert send(Origin="") == 403
    assert send(Origin="http://127.0.0.1:9999") == 403  # another local app
    assert send(Host="evil.example", Origin="http://evil.example") == 403
    plain = page.http.post("/api/remember", content=json.dumps(body), headers=page.headers)
    assert plain.status_code == 415
    page.post("remember", 413, content="x" * MAX_BODY, source="u")
    assert not [m for m in store.all() if m.content == "Planted."]
    assert send() == 200


def test_wrong_input_is_a_clear_400(store: MemoryStore) -> None:
    page = Page(store)
    for path, body in (
        ("remember", {"content": "x"}),
        ("remember", {"content": 5, "source": "u"}),
        ("remember", {"content": "x", "source": "u", "force": True}),
        ("resolve", {"ids": [1, 2], "action": "keep"}),
        ("tuning", {"ranking": {"speed": 1}}),
        ("tuning", {"ranking": {"min_similarity": 7, "min_coverage": 0.4, "vector_weight": 1}}),
        ("access/save", {"client": "../x", "entry": {}}),
    ):
        assert page.post(path, 400, **body)["error"]
    assert (
        page.http.post(
            "/api/undo", content=b"[]", headers={**page.headers, "Content-Type": "application/json"}
        ).status_code
        == 400
    )
    assert page.http.get("/api/checks?min_similarity=a&min_coverage=1&vector_weight=1").status_code == 400
    assert page.http.get("/web/..%2fui.py").status_code == 404


def test_read_only_mode_refuses_every_change(store: MemoryStore) -> None:
    page = Page(store, read_only=True)
    assert page.get("overview")["read_only"] is True
    for route in ("remember", "correct", "resolve", "approve", "forget", "undo", "access/save", "tuning"):
        assert "read-only" in page.post(route, 403)["error"]


def test_settle_undo_and_approve_from_the_page(store: MemoryStore) -> None:
    page = Page(store)
    (group,) = page.get("review")["groups"]
    waiting = page.get("overview")["waiting"]
    done = page.post("resolve", ids=group["ids"], action="keep", keep=group["ids"][0])
    assert page.get("review")["groups"] == [] and page.get("overview")["waiting"] == waiting - 1
    page.post("undo", operation=done["operation"])
    assert len(page.get("review")["groups"]) == 1
    held = page.get("review")["quarantined"][0]["id"]
    page.post("approve", id=held)
    assert page.get("review")["quarantined"] == []
    assert page.get("operations")[0]["actor"] == "you"


def test_project_edits_are_logged_but_not_offered_for_undo(store: MemoryStore) -> None:
    ProjectBoard(store).upsert("vps-hardening", note="checked", actor="codex")
    page = Page(store)
    row = page.get("operations")[0]
    assert row["action"] == "project" and "op" not in row and "undoable" not in row
    verb = next(e["op"] for e in reversed(store.audit_log()) if e["action"] == "project")
    page.post("undo", 404, operation=verb)


def test_forget_from_the_page_leaves_a_checkable_receipt(store: MemoryStore) -> None:
    page = Page(store)
    mem = page.post("remember", content="Locker code 5521-HERON.", source="chat")["id"]
    assert len(page.get(f"memory/{mem}/plan")["versions"]) == 1
    receipt = page.post("forget", id=mem)["receipt"]
    assert page.get(f"receipts/{receipt}")["complete"]
    assert page.http.get(f"/api/memory/{mem}").status_code == 404
    assert page.get("timeline")[-1]["forgotten"] == 1


def test_seeing_as_a_client_matches_what_the_client_gets(store: MemoryStore) -> None:
    page = Page(store)
    entry = {"projects": ["northwind-relaunch"], "unfiled": False, "mask": ["link"]}
    rows = page.post("access/preview", client="codex", entry=entry)
    assert any(r["withheld"] for r in rows) and page.get("access")["clients"]
    page.post("access/save", client="codex", entry=entry)
    visible = {r["id"] for r in rows if not r["withheld"]}
    assert {i["id"] for i in page.get("memories?client=codex")["items"]} == visible
    hidden = next(r["id"] for r in rows if r["withheld"])
    assert page.http.get(f"/api/memory/{hidden}?client=codex").status_code == 404
    why = {s["client"]: s["withheld"] for s in page.get(f"memory/{hidden}")["seen_by"]}
    assert why["codex"]
    page.post("access/save", client="codex", entry=None)
    assert len(page.get("memories?client=codex")["items"]) == len(rows)


def test_checks_and_settings_from_the_page(store: MemoryStore) -> None:
    page = Page(store)
    top = page.get("explain?q=Tallow%20invoice%20terms")["candidates"][0]
    row = page.post("checks/add", query="Tallow invoice terms", expect=top["id"])
    assert page.get("checks")["passed"] == 1
    tried = page.get("checks?min_similarity=1&min_coverage=1&vector_weight=1")
    assert tried["passed"] == 1 and "new_passed" in tried
    saved = page.post("tuning", ranking={"min_similarity": 0.5, "min_coverage": 0.5, "vector_weight": 1.0})
    assert saved["min_similarity"] == 0.5
    page.post("tuning", ranking=None)
    page.post("checks/remove", id=row["id"])
    assert page.get("checks")["total"] == 0
