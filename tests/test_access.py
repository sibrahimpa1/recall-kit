"""Per-client views: what is outside the view behaves as if it did not exist."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from recall_kit.access import ClientStore, View, Views
from recall_kit.auth import new_token
from recall_kit.projects import ProjectBoard
from recall_kit.store import MemoryStore, StoreError

from .conftest import Session, ToolError, http_server, run_http_session, run_session

LIMITS = {"projects": ["portal"], "unfiled": False, "hide_tags": ["billing"], "mask": ["email", "amount"]}


@pytest.fixture
def ids(home: Path) -> dict[str, str]:
    s = MemoryStore(home)
    board = ProjectBoard(s)
    board.upsert("portal", summary="Client portal, contact it@harbor.example")
    board.upsert("secret-merger", summary="Buying a rival")
    out = {
        "ok": s.remember("The portal uses Postgres.", source="call", project="portal")["id"],
        "mail": s.remember(
            "Portal contact: it@harbor.example, budget 4,200 EUR.",
            source="it@harbor.example",
            project="portal",
        )["id"],
        "fee": s.remember("Portal fee is paid in April.", source="u", project="portal", tags=["billing"])[
            "id"
        ],
        "other": s.remember(
            "The merger closes in June.", source="u", project="secret-merger", key="merger.date"
        )["id"],
        "loose": s.remember("The owner is on holiday until Friday.", source="u")["id"],
    }
    Views(s).set("codex", LIMITS)
    s.close()
    return out


@pytest.fixture
def codex(home: Path, ids: dict) -> ClientStore:
    s = MemoryStore(home)
    return ClientStore(s, Views(s).get("codex"), "codex")


def test_nothing_outside_the_view_reaches_a_remote_client(home: Path, ids: dict) -> None:
    secret, line = new_token("codex", ["read", "write", "forget"])
    with http_server(home, line) as url:

        async def script(s: Session) -> str:
            seen = []
            for q in ("merger June", "holiday Friday", "portal fee April", "portal Postgres contact", ""):
                for extra in ({}, {"include_superseded": True}, {"as_of": "2099-01-01"}):
                    seen.append(await s.call("memory_recall", query=q, k=50, **extra))
            seen += [
                await s.call("memory_stats"),
                await s.call("project_list"),
                await s.call("project_resume", slug="portal"),
                await s.call("daily_brief"),
                await s.call("memory_conflicts"),
            ]
            errors = []
            for name in ("other", "loose", "fee"):
                for tool, args in (
                    ("memory_history", {}),
                    ("memory_correct", {"content": "x", "source": "y"}),
                    ("memory_forget", {}),
                    ("memory_forget", {"confirm": True}),
                ):
                    with pytest.raises(ToolError) as err:
                        await s.call(tool, id=ids[name], **args)
                    errors.append(str(err.value).split(": ")[1].replace(ids[name], "X"))
            with pytest.raises(ToolError) as err:
                await s.call("memory_history", id="mem_doesnotexist")
            # a withheld memory and a missing one give the same answer
            assert set(errors) == {str(err.value).split(": ")[1].replace("mem_doesnotexist", "X")}
            for tool, args in (
                ("project_resume", {}),
                ("project_update", {"note": "hi"}),
                ("project_close", {"item_id": "b1"}),
            ):
                with pytest.raises(ToolError, match="not found") as perr:
                    await s.call(tool, slug="secret-merger", **args)
                assert "known" not in str(perr.value)
            with pytest.raises(ToolError, match="not found") as perr:
                await s.call("project_resume", slug="nope")
            assert "secret-merger" not in str(perr.value)
            return json.dumps(seen)

        seen = run_http_session(url, secret, script)
    for leak in (
        "merger",
        "holiday",
        "fee is paid",
        "it@harbor",
        "4,200",
        str(home),
        *list(ids.values())[2:],
    ):
        assert leak not in seen.replace("merger June", "").replace("holiday Friday", ""), leak
    assert ids["ok"] in seen and "[email]" in seen and "[amount]" in seen
    store = MemoryStore(home)
    assert len(store.find()) == 5  # the refused writes changed nothing


def test_masked_values_cannot_be_confirmed_by_asking(codex: ClientStore, ids: dict) -> None:
    hit = codex.recall("portal contact")["results"][0]
    assert hit["id"] == ids["mail"] and hit["masked"] == ["amount", "email"]
    assert hit["source"]["origin"] == "[email]"
    for guess in ("harbor", "it@harbor.example", "4,200", "200"):
        assert codex.recall(guess)["results"] == [], guess
    assert codex.store.recall("harbor")["results"]  # the owner does find it


def test_writes_stay_inside_the_view(codex: ClientStore, ids: dict) -> None:
    with pytest.raises(StoreError, match="no access to project secret-merger"):
        codex.remember("x", source="u", project="secret-merger")
    with pytest.raises(StoreError, match="no access to no project"):
        codex.remember("x", source="u")
    with pytest.raises(StoreError, match="not available"):  # would replace a memory it cannot see
        codex.remember("July.", source="u", project="portal", key="merger.date")
    with pytest.raises(StoreError, match="not found"):
        codex.resolve([ids["ok"], ids["other"]], "keep", keep=ids["ok"])
    dup = codex.remember("The merger closes in June.", source="u", project="portal")
    assert "id" not in dup and "current" not in dup
    # a conflict with a withheld memory is found, but not reported to this client
    made = codex.remember("Portal fee is paid in July.", source="u", project="portal")
    assert "conflicts" not in made and codex.store.conflicts() and codex.conflicts() == []


def test_tagging_a_memory_private_hides_its_past_too(home: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECALL_NOW", "2026-10-01T09:00:00.000Z")
    s = MemoryStore(home)
    m = s.remember("Rates go up next year.", source="u")["id"]
    monkeypatch.setenv("RECALL_NOW", "2026-10-05T09:00:00.000Z")
    mem = s.get(m)
    mem.tags = ["private"]
    s._write(mem)
    s.git.commit("tag")
    s.index.upsert(mem)
    client = ClientStore(s, View("x", hide_tags=("private",)), "x")
    assert s.recall("rates next year", as_of="2026-10-02")["results"]
    assert client.recall("rates next year", as_of="2026-10-02")["results"] == []


def test_broken_access_file_denies_clients_not_the_owner(home: Path, ids: dict) -> None:
    (home / "access.yaml").write_text("codex:\n  project: [portal]\n")  # a typo for "projects"

    async def script(s: Session) -> dict:
        return await s.call("memory_recall", query="portal")

    with pytest.raises((ToolError, BaseExceptionGroup)) as err:
        run_session(home, script, env={"RECALL_CLIENT": "codex"})
    assert "access.yaml" in repr(err.value) or "access.yaml" in str(getattr(err.value, "exceptions", ""))
    assert MemoryStore(home).recall("portal")["results"]


def test_local_client_name_applies_its_view(home: Path, ids: dict) -> None:
    async def script(s: Session) -> list:
        return (await s.call("memory_recall", query="", k=50))["results"]

    assert len(run_session(home, script)) == 5
    assert {r["id"] for r in run_session(home, script, env={"RECALL_CLIENT": "codex"})} == {
        ids["ok"],
        ids["mail"],
    }


@pytest.mark.parametrize(
    "entry",
    [
        {"mask": ["everything"]},
        {"types": ["idea"]},
        {"projects": "portal"},
        {"unfiled": "no"},
        {"hidetags": []},
    ],
)
def test_invalid_limits_are_refused(home: Path, entry: dict) -> None:
    with pytest.raises(StoreError):
        Views(MemoryStore(home)).set("codex", entry)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Pay 6,400 EUR or €85 or 12k usd", "Pay [amount] or [amount] or [amount]"),
        ("Call +44 20 7946 0958 today", "Call [phone] today"),
        ("mail a.b+c@x-y.example.", "mail [email]."),
        ("See https://x.example/a?b=c now", "See [link] now"),
        ("Due 2026-11-03 at 14:00, 30 hours, net-45", "Due 2026-11-03 at 14:00, 30 hours, net-45"),
        ("Ask marlow, not Marlowe", "Ask [hidden], not Marlowe"),
    ],
)
def test_masks(text: str, shown: str) -> None:
    view = View("x", mask=("email", "amount", "phone", "link"), terms=("Marlow",))
    assert view.redact(text)[0] == shown
