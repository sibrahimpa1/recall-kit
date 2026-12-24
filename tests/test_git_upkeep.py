"""Git must not work on the store behind recall-kit's back.

`git commit` starts `git maintenance run --auto --detach`. That process outlives the commit, ignores
the store's lock, and moves objects between files: a backup could trip over a vanished file or miss
objects, and a repack could write an erased memory into a new pack.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from recall_kit import backup, gitrepo
from recall_kit.store import MemoryStore, StoreError

PASS = "correct horse battery staple"


@pytest.fixture
def store(home: Path) -> MemoryStore:
    s = MemoryStore(home)
    for n in range(6):
        s.remember(f"Shelf {n} holds item number {n * 37}.", source="user")
    return s


def _git(home: Path, *args: str, **env: str) -> str:
    """The person's own git, without recall-kit's settings."""
    done = subprocess.run(
        ["git", "-c", "user.name=u", "-c", "user.email=u@example.com", *args],
        cwd=home,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def _repack_after_listing(monkeypatch: pytest.MonkeyPatch, times: int) -> list[int]:
    """Between backup listing the files and reading them, git moves fresh loose objects into a pack."""
    real, calls = backup._files, []

    def listed(home: Path) -> list[Path]:
        if len(calls) >= times or not (home / ".git").exists():
            return real(home)
        calls.append(1)
        _git(home, "commit", "-q", "--allow-empty", "-m", f"by hand {len(calls)}")
        files = real(home)
        _git(home, "repack", "-adq")
        return files

    monkeypatch.setattr(backup, "_files", listed)
    return calls


def test_no_commit_starts_background_maintenance(store: MemoryStore, tmp_path: Path, monkeypatch) -> None:
    trace, real = tmp_path / "trace", gitrepo._env
    monkeypatch.setattr(gitrepo, "_env", lambda: {**real(), "GIT_TRACE": str(trace)})
    store.remember("The kiln is serviced in May.", source="user")
    assert "commit" in trace.read_text() and "maintenance" not in trace.read_text()

    trace.unlink()  # nor does the person's own git, when they commit in the store by hand
    (store.home / "notes.txt").write_text("by hand")
    _git(store.home, "add", "-A")
    _git(store.home, "commit", "-q", "-m", "by hand", GIT_TRACE=str(trace))
    assert "commit" in trace.read_text() and "maintenance" not in trace.read_text()


def test_backup_survives_a_repack_halfway(store: MemoryStore, tmp_path: Path, monkeypatch) -> None:
    calls = _repack_after_listing(monkeypatch, times=2)
    info = backup.create(store.home, tmp_path / "b", passphrase=PASS)
    assert len(calls) == 2 and not list((store.home / ".git/objects").glob("[0-9a-f][0-9a-f]/*"))
    backup.restore(Path(info["path"]), tmp_path / "r", passphrase=PASS)
    want = _git(store.home, "rev-list", "--objects", "--all")
    assert _git(tmp_path / "r", "rev-list", "--objects", want.split()[0]) == want
    _git(tmp_path / "r", "fsck", "--full", "--strict")


def test_backup_fails_clearly_when_history_is_incomplete(
    store: MemoryStore, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(backup, "PAUSES", (0.0, 0.0), raising=False)
    blob = _git(store.home, "rev-parse", "HEAD~3:audit.jsonl").strip()
    (store.home / ".git/objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(backup.BackupError, match="history"):
        backup.create(store.home, tmp_path / "b", passphrase=PASS)
    assert not list((tmp_path / "b").iterdir()) and not (store.home / "backups.json").exists()


def test_a_ref_that_never_reached_the_copy_is_noticed(
    store: MemoryStore, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(backup, "PAUSES", (0.0, 0.0), raising=False)
    real = backup._files  # a directory that vanishes while it is listed is skipped without an error
    monkeypatch.setattr(backup, "_files", lambda home: [p for p in real(home) if p.parent.name != "heads"])
    with pytest.raises(backup.BackupError, match="history"):
        backup.create(store.home, tmp_path / "b", passphrase=PASS)


def test_incomplete_backup_is_refused_and_the_files_can_still_be_saved(
    store: MemoryStore, tmp_path: Path, monkeypatch
) -> None:
    """Backups made by an older version may have lost objects."""
    blob = _git(store.home, "rev-parse", "HEAD~3:audit.jsonl").strip()
    lost = store.home / ".git/objects" / blob[:2] / blob[2:]
    body = lost.read_bytes()
    lost.unlink()
    with monkeypatch.context() as m:
        m.setattr(gitrepo.GitRepo, "problem", lambda self: None)
        path = Path(backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"])
    lost.write_bytes(body)
    count = len(store.all())
    store.close()
    for run in (
        lambda: backup.verify(path, passphrase=PASS),
        lambda: backup.scrub(path, store.home, passphrase=PASS),
        lambda: backup.restore(path, store.home, passphrase=PASS, force=True),
    ):
        with pytest.raises(backup.BackupError, match="history"):
            run()
    assert len(MemoryStore(store.home).all()) == count  # the live store was not touched

    backup.restore(path, tmp_path / "r", passphrase=PASS, without_history=True)
    saved = MemoryStore(tmp_path / "r")
    assert len(saved.all()) == count and saved.doctor()["ok"] and saved.git.problem() is None


def test_backup_right_after_a_gc(store: MemoryStore, tmp_path: Path) -> None:
    """gc packs the refs and leaves `.git/refs` with empty folders only; git needs the folder."""
    _git(store.home, "gc", "-q")
    assert not [p for p in (store.home / ".git/refs").rglob("*") if p.is_file()]
    path = Path(backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"])
    assert backup.verify(path, passphrase=PASS)["doctor_ok"]
    backup.restore(path, tmp_path / "r", passphrase=PASS)
    head = _git(store.home, "rev-parse", "HEAD")
    assert head.strip() in _git(tmp_path / "r", "rev-list", "HEAD")


def test_leftover_git_locks_are_not_archived_or_restored(store: MemoryStore, tmp_path: Path) -> None:
    for name in ("index.lock", "objects/maintenance.lock", "objects/pack/tmp_pack_x", "gc.pid"):
        (store.home / ".git" / name).write_text("")
    old = time.time() - 7200
    os.utime(store.home / ".git/objects/maintenance.lock", (old, old))
    path = Path(backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"])
    backup.restore(path, tmp_path / "r", passphrase=PASS)
    assert MemoryStore(tmp_path / "r").remember("Writable.", source="u")["status"] == "created"


def test_forget_waits_for_other_maintenance_or_changes_nothing(store: MemoryStore, monkeypatch) -> None:
    mem = store.remember("Vault code is 9184-OSPREY.", source="user")["id"]
    monkeypatch.setattr(gitrepo, "PATIENCE", 0.3, raising=False)
    lock = store.home / ".git/objects/maintenance.lock"
    lock.write_text("")  # someone else's `git maintenance run` is at work
    with pytest.raises(StoreError, match="maintenance"):
        store.forget(mem)
    assert store.get(mem) and not store.forgetter.buried() and store.doctor()["ok"]

    old = time.time() - 7200  # left behind by a killed git: does not block forever
    os.utime(lock, (old, old))
    assert store.forget(mem)["status"] == "forgotten"
    assert "OSPREY" not in store.git.all_objects_text() and not lock.exists()


def test_no_maintenance_can_start_while_a_memory_is_erased(store: MemoryStore, monkeypatch) -> None:
    mem = store.remember("Vault code is 9184-OSPREY.", source="user")["id"]
    real, held = store.git.purge, []

    def purge(paths: list[str]) -> None:
        held.append((store.home / ".git/objects/maintenance.lock").exists())
        real(paths)

    monkeypatch.setattr(store.git, "purge", purge)
    store.forget(mem)
    assert held == [True]


def test_upkeep_runs_in_the_foreground(store: MemoryStore, monkeypatch) -> None:
    monkeypatch.setattr(gitrepo, "LOOSE_LIMIT", 0, raising=False)
    store.remember("One more.", source="user")
    objects = store.home / ".git/objects"
    assert not list(objects.glob("[0-9a-f][0-9a-f]/*")) and len(list(objects.glob("pack/*.pack"))) == 1
    assert store.git.problem() is None and not (objects / "maintenance.lock").exists()


def test_staged_copies_are_removed(store: MemoryStore, tmp_path: Path, monkeypatch) -> None:
    room = tmp_path / "tmp"
    room.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(room))
    path = Path(backup.create(store.home, tmp_path / "b", passphrase=PASS)["path"])
    backup.verify(path, passphrase=PASS)
    backup.scrub(path, store.home, passphrase=PASS)
    assert not list(room.iterdir())
