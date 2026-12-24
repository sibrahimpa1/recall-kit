"""Verified forgetting: the plan, the receipt, tombstones and old backups."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from recall_kit import backup
from recall_kit.projects import ProjectBoard
from recall_kit.store import MemoryStore, StoreError
from recall_kit.tuning import add_check

from .conftest import cli, cli_json, one_call

PASS = "correct horse battery staple"
CODE = "Storage unit gate code is 4471-ZEBRA."


@pytest.fixture
def store(home: Path) -> MemoryStore:
    s = MemoryStore(home)
    s.remember("The depot opens at 07:00.", source="user")
    return s


def test_plan_names_every_version_mention_and_backup(store: MemoryStore, tmp_path: Path) -> None:
    old = store.remember(CODE, source="user")["id"]
    path = backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"]
    new = store.correct(old, CODE.replace("4471", "9902"), source="user")["id"]
    near = store.remember("Told the courier 4471-ZEBRA on Monday.", source="user")["id"]
    ProjectBoard(store).upsert("move", summary="Boxes go behind 9902-ZEBRA.")
    chk = add_check(store, "gate code", new)["id"]
    plan = store.forget_plan(old)
    assert {v["id"] for v in plan["versions"]} == {old, new} and plan["commits"] == 2
    assert {(m["where"], m["ref"]) for m in plan["mentions"]} == {
        ("memory", near),
        ("project", "move"),
        ("check", chk),
    }
    assert [b["path"] for b in plan["backups"]] == [str(Path(path).resolve())]
    assert store.get(old)  # a plan changes nothing


def test_receipt_is_checkable_and_tamper_evident(store: MemoryStore) -> None:
    mem = store.remember(CODE, source="user")["id"]
    chk = add_check(store, "gate code 4471-ZEBRA", mem)["id"]
    res = store.forget(mem)
    assert res["status"] == "forgotten" and all(x["ok"] for x in res["layers"])
    assert {x["name"] for x in res["layers"]} >= {"Git objects, packed and loose", "Index file, raw bytes"}
    for f in store.home.rglob("*"):  # nothing in the store, receipt included, repeats the text
        assert not f.is_file() or b"ZEBRA" not in f.read_bytes(), f
    assert "ZEBRA" not in store.git.all_objects_text() and chk not in [c["id"] for c in store.checks()]

    assert store.forgetter.verify(res["receipt"])["complete"]
    path = store.forgetter.receipts / f"{res['receipt']}.json"
    body = json.loads(path.read_text())
    body["ids"] = []
    path.write_text(json.dumps(body))
    assert not store.forgetter.verify(res["receipt"])["genuine"]


def test_verify_notices_if_the_memory_comes_back(store: MemoryStore) -> None:
    mem = store.remember(CODE, source="user")
    text = store._path(mem["id"]).read_text()
    receipt = store.forget(mem["id"])["receipt"]
    # copied back by hand under another name: found by its digest, not by its id
    (store.mem_dir / "mem_feedfeed00.md").write_text(text.replace(mem["id"], "mem_feedfeed00"))
    store.git.commit("manual")
    store.reindex()
    bad = {x["name"] for x in store.forgetter.verify(receipt)["layers"] if not x["ok"]}
    assert bad == {"Memory files", "Search index and vectors", "Git objects, packed and loose"}
    assert cli(store.home, "receipts", receipt, check=False).returncode == 1


def test_forgotten_text_cannot_be_saved_again_by_an_agent(home: Path) -> None:
    mem = one_call(home, "memory_remember", content=CODE, source="user")
    plan = one_call(home, "memory_forget", id=mem["id"])
    assert plan["status"] == "not_deleted" and plan["plan"]["versions"][0]["id"] == mem["id"]
    one_call(home, "memory_forget", id=mem["id"], confirm=True)
    again = one_call(home, "memory_remember", content="storage unit gate code is 4471 zebra", source="chat")
    assert again["status"] == "rejected_forgotten" and "id" not in again
    # a person can overrule it
    forced = cli_json(home, "remember", CODE, "--source", "user", "--force")
    assert forced["status"] == "created"


def test_old_backup_does_not_bring_it_back(store: MemoryStore, tmp_path: Path) -> None:
    mem = store.remember(CODE, source="user")["id"]
    path = Path(backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"])
    receipt = store.forget(mem)["receipt"]
    assert not store.forgetter.verify(receipt)["complete"]  # the backup still holds it
    marks = tmp_path / "tombstones.jsonl"
    marks.write_text((store.home / "tombstones.jsonl").read_text())
    store.close()

    res = backup.restore(path, store.home, passphrase=PASS, force=True)  # over the live store
    assert res["removed"] == [mem] and res["doctor_ok"]
    back = MemoryStore(store.home)
    assert "ZEBRA" not in back.git.all_objects_text()
    assert back.forgetter.verify(receipt)["genuine"]  # receipts survive the restore

    res = backup.restore(path, tmp_path / "new-disk", passphrase=PASS, forgotten=marks)  # disk was lost
    assert res["removed"] == [mem]
    assert backup.restore(path, tmp_path / "plain", passphrase=PASS)["removed"] == []


def test_scrubbing_a_backup_closes_the_receipt(store: MemoryStore, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RECALL_BACKUP_PASSPHRASE", PASS)
    mem = store.remember(CODE, source="user")["id"]
    path = Path(backup.create(store.home, tmp_path / "b")["path"])
    receipt = store.forget(mem)["receipt"]
    before = path.read_bytes()
    with pytest.raises(backup.BackupError):
        backup.scrub(path, store.home, passphrase="not the right one")
    assert path.read_bytes() == before
    assert cli_json(store.home, "backup", "scrub", str(path))["removed"] == [mem]
    assert store.forgetter.verify(receipt)["complete"]
    backup.restore(path, tmp_path / "r", passphrase=PASS)
    restored = MemoryStore(tmp_path / "r")
    assert "ZEBRA" not in restored.git.all_objects_text() and len(restored.find()) == 1
    assert backup.scrub(path, store.home, passphrase=PASS)["removed"] == []  # nothing left to do


def test_killed_deletion_still_ends_with_a_receipt(store: MemoryStore) -> None:
    mem = store.remember(CODE, source="user")["id"]
    store.close()
    code = (
        "import os, signal, sys\nfrom recall_kit.store import MemoryStore\n"
        "s = MemoryStore(sys.argv[1])\n"
        "s.index.scrub = lambda: os.kill(os.getpid(), signal.SIGKILL)\n"
        "s.forget(sys.argv[2])"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(store.home), mem])
    assert proc.returncode == -signal.SIGKILL
    again = MemoryStore(store.home)
    (receipt,) = again.forgetter.list_receipts()
    assert receipt["ok"] and receipt["ids"] == [mem] and again.doctor()["ok"]
    assert again.remember(CODE, source="chat")["status"] == "rejected_forgotten"


def test_receipt_ids_are_validated(store: MemoryStore) -> None:
    with pytest.raises(StoreError, match="not found"):
        store.forgetter.verify("../audit")
