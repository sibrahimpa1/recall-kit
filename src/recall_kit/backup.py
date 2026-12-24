"""Encrypted backups with a verified restore.

Format (`.rkb`): MAGIC | salt(16) | nonce(12) | AES-256-GCM(tar.gz of the store)
Key = scrypt(passphrase, salt). The passphrase comes from RECALL_BACKUP_PASSPHRASE only.
The archive contains the markdown files, project files, audit log and the full .git history;
the SQLite index is left out and rebuilt on restore (it is derived data).
A manifest of sha256 hashes rides inside the archive and is checked after every restore, and the git
history is checked for missing objects both before it is archived and after it is unpacked.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import secrets
import shutil
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .forgetting import register, unregister
from .gitrepo import GitRepo
from .models import utcnow
from .review import read_jsonl

MAGIC = b"RKBACKUP1"
EXCLUDE = {"index.sqlite", "index.sqlite-wal", "index.sqlite-shm", ".lock", ".journal"}
EXCLUDE |= {"reads.sqlite", "reads.sqlite-journal"}  # who was given what belongs to this computer

PAUSES = (0.2, 0.6, 1.8)  # seconds before another try


class BackupError(RuntimeError):
    pass


def _passphrase(passphrase: str | None) -> bytes:
    value = passphrase or os.environ.get("RECALL_BACKUP_PASSPHRASE")
    if not value or len(value) < 12:
        raise BackupError("set RECALL_BACKUP_PASSPHRASE (12+ characters) to create or restore backups")
    return value.encode()


def _key(passphrase: bytes, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase)


@contextmanager
def _locked(home: Path) -> Iterator[None]:
    with open(home / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _transient(rel: Path) -> bool:
    """Files git makes while it works. They are not history, and a restored `index.lock` would block
    the store."""
    if rel.parts[0] != ".git":
        return False
    return rel.name.endswith(".lock") or rel.name == "gc.pid" or rel.name.startswith(("tmp_", ".tmp-"))


def _files(home: Path) -> list[Path]:
    out = []
    for p in sorted(home.rglob("*")):
        rel = p.relative_to(home)
        if rel.parts[0] == ".git":
            if not p.is_dir() and not _transient(rel):
                out.append(p)
        elif p.is_file() and p.name not in EXCLUDE and p.suffix not in (".tmp", ".rkb", ".part"):
            out.append(p)
    return out


def _refs_dir(home: Path) -> None:
    """Only files are copied and archived. After a gc `.git/refs` has none, but without the folder git
    does not see a repository."""
    if (home / ".git").is_dir():
        (home / ".git" / "refs").mkdir(exist_ok=True)


def _stage(home: Path, copy: Path) -> None:
    """A complete copy of the store, or an error. The store's lock keeps recall-kit out; the person's
    own git does not know that lock, so what was copied is checked and copied again if need be."""
    git = GitRepo(home)
    problem = ""
    for pause in (0.0, *PAUSES):
        time.sleep(pause)
        shutil.rmtree(copy, ignore_errors=True)
        copy.mkdir(mode=0o700)
        try:
            with _locked(home), git.quiet(required=False):
                for p in _files(home):
                    to = copy / p.relative_to(home)
                    to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, to)
                refs = git.refs()
        except FileNotFoundError as exc:
            problem = f"{Path(exc.filename).name} was moved while it was read"
            continue
        _refs_dir(copy)
        staged = GitRepo(copy)
        found = staged.problem()
        if found is None and staged.refs() == refs:
            return
        problem = found or "a branch moved while it was read"
    raise BackupError(f"no backup was made: the git history could not be copied completely ({problem})")


def _manifest(home: Path) -> dict[str, str]:
    return {
        str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in _files(home)
        if ".git" not in p.relative_to(home).parts
    }


def _archive(home: Path, created: str) -> tuple[bytes, dict[str, str]]:
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="recall-backup-") as tmp:
        copy = Path(tmp) / "store"
        _stage(home, copy)
        manifest = _manifest(copy)
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for p in _files(copy):
                tar.add(p, arcname=str(p.relative_to(copy)))
            data = json.dumps({"created": created, "files": manifest}).encode()
            info = tarfile.TarInfo("MANIFEST.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue(), manifest


def _seal(plain: bytes, pw: bytes) -> bytes:
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    return MAGIC + salt + nonce + AESGCM(_key(pw, salt)).encrypt(nonce, plain, MAGIC)


def _ids(manifest: dict[str, str]) -> list[str]:
    return sorted(Path(p).stem for p in manifest if p.startswith("memories/"))


def create(home: Path, out_dir: Path, *, passphrase: str | None = None) -> dict[str, Any]:
    pw = _passphrase(passphrase)
    out_dir.mkdir(parents=True, exist_ok=True)
    created = utcnow()
    plain, manifest = _archive(home, created)
    blob = _seal(plain, pw)
    stamp = datetime.fromisoformat(created.replace("Z", "+00:00")).strftime("%Y%m%dT%H%M%SZ")
    name = f"recall-{stamp}-{secrets.token_hex(3)}.rkb"
    path = out_dir / name
    _write_private(path, blob)
    with _locked(home):  # so a later `forget` can say which files still hold the memory
        register(home, name, {"path": str(path.resolve()), "created": created, "ids": _ids(manifest)})
    return {"path": str(path), "bytes": len(blob), "files": len(manifest)}


def scrub(path: Path, home: Path, *, passphrase: str | None = None) -> dict[str, Any]:
    """Take everything the live store has forgotten out of an old backup as well: unpack to a
    private temporary folder, erase, seal again under the same passphrase, replace the file."""
    pw = _passphrase(passphrase)
    if path.is_symlink() or not path.is_file():
        raise BackupError(f"{path} is not a backup file")
    plain = _decrypt(path, pw)
    with tempfile.TemporaryDirectory(prefix="recall-scrub-") as tmp:
        inside = Path(tmp) / "store"
        inside.mkdir(mode=0o700)
        info = _unpack(plain, inside, forgotten=[home])
        cleaned, manifest = _archive(inside, info["backup_created"])
        if info["removed"]:
            _write_private(path, _seal(cleaned, pw))
    with _locked(home):
        entry = {"path": str(path.resolve()), "created": info["backup_created"], "ids": _ids(manifest)}
        register(home, path.name, entry)
    return {"path": str(path), "removed": info["removed"], "doctor_ok": info["doctor_ok"]}


def _write_private(path: Path, blob: bytes) -> None:
    """Owner-only from the first byte, and never half a file under the final name."""
    tmp = path.with_suffix(".part")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def _decrypt(path: Path, pw: bytes) -> bytes:
    blob = path.read_bytes()
    if not blob.startswith(MAGIC):
        raise BackupError(f"{path} is not a recall-kit backup")
    salt = blob[len(MAGIC) : len(MAGIC) + 16]
    nonce = blob[len(MAGIC) + 16 : len(MAGIC) + 28]
    try:
        return AESGCM(_key(pw, salt)).decrypt(nonce, blob[len(MAGIC) + 28 :], MAGIC)
    except InvalidTag as exc:
        raise BackupError("wrong passphrase or the backup was modified") from exc


def restore(
    path: Path,
    target: Path,
    *,
    passphrase: str | None = None,
    force: bool = False,
    forgotten: Path | None = None,
    without_history: bool = False,
) -> dict[str, Any]:
    """Unpack and check next to the target, then swap. Whatever is wrong with the backup or the
    passphrase, a store that is already there is untouched until the replacement has been verified.

    What was forgotten stays forgotten: tombstones from the store being replaced, and from
    `forgotten` (a tombstones.jsonl saved elsewhere), are applied before the swap.

    `without_history` saves the files of a backup whose git history is damaged: history starts anew."""
    pw = _passphrase(passphrase)
    occupied = target.exists() and any(target.iterdir())
    if occupied and not force:
        raise BackupError(f"{target} is not empty; pass --force to replace it")
    plain = _decrypt(path, pw)
    target.parent.mkdir(parents=True, exist_ok=True)
    # hold the live store still: something forgotten now must not come back with the swap
    with _locked(target) if occupied else nullcontext():
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}-restore-", dir=target.parent))
        try:
            result = _unpack(
                plain,
                staging,
                forgotten=[p for p in (target if occupied else None, forgotten) if p],
                without_history=without_history,
            )
            if target.exists():
                retired = staging.with_name(staging.name + "-old")
                target.rename(retired)
                try:
                    staging.rename(target)
                except OSError:
                    retired.rename(target)
                    raise
                _discard(retired)
            else:
                staging.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return {"restored_to": str(target), **result}


def _discard(old: Path) -> None:
    """The replaced store. It may hold what was forgotten, so it must not stay behind unnoticed."""
    for pause in (0.0, *PAUSES):
        time.sleep(pause)
        shutil.rmtree(old, ignore_errors=True)
        if not old.exists():
            return
    raise BackupError(f"the store was restored, but the old one is still in {old}; delete it by hand")


def _unpack(
    plain: bytes, target: Path, forgotten: list[Path] | None = None, *, without_history: bool = False
) -> dict[str, Any]:
    with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as tar:
        tar.extractall(target, filter="data")
    manifest = json.loads((target / "MANIFEST.json").read_text())
    (target / "MANIFEST.json").unlink()
    actual = _manifest(target)
    bad = sorted(k for k, v in manifest["files"].items() if actual.get(k) != v)
    if bad:
        raise BackupError(f"restore verification failed for {bad}")
    for p in (target / ".git").rglob("*"):  # an older version archived these as well
        if _transient(p.relative_to(target)):
            p.unlink(missing_ok=True)
    _refs_dir(target)
    if without_history:
        shutil.rmtree(target / ".git", ignore_errors=True)
    elif problem := GitRepo(target).problem():
        raise BackupError(
            f"the git history in this backup is incomplete ({problem}); use another backup, or restore"
            " only its current files with --without-history"
        )
    from .store import MemoryStore  # late import: the store rebuilds the index on open

    _carry_over(target, forgotten or [])
    store = MemoryStore(target)
    try:
        removed = store.forget_buried()
        doctor = store.doctor()
        stats = store.stats()
    finally:
        store.close()
    return {
        "files_verified": len(manifest["files"]),
        "backup_created": manifest["created"],
        "active_memories": stats["active"],
        "removed": removed,
        "doctor_ok": doctor["ok"],
    }


def _carry_over(target: Path, sources: list[Path]) -> None:
    """Tombstones, receipts, the key that signs them and the read log outlive a restore."""
    for src in sources:
        if (src / "reads.sqlite").is_file():  # so that agents hear of what the restore changes
            shutil.copy2(src / "reads.sqlite", target / "reads.sqlite")
        marks = src / "tombstones.jsonl" if src.is_dir() else src
        if not marks.is_file():
            if src.is_dir():
                continue
            raise BackupError(f"{src} not found")
        have = {r["id"] for r in read_jsonl(target / "tombstones.jsonl")}
        with open(target / "tombstones.jsonl", "a") as fh:
            for row in read_jsonl(marks):
                if row.get("id") and row["id"] not in have:
                    fh.write(json.dumps(row) + "\n")
        if not src.is_dir():
            continue
        if (src / ".forget-key").is_file():
            shutil.copy2(src / ".forget-key", target / ".forget-key")
        if (src / "receipts").is_dir():
            shutil.copytree(src / "receipts", target / "receipts", dirs_exist_ok=True)


def verify(path: Path, *, passphrase: str | None = None) -> dict[str, Any]:
    """Restore into a throwaway directory and run the store's own consistency check."""
    with tempfile.TemporaryDirectory(prefix="recall-verify-") as tmp:
        return restore(path, Path(tmp) / "store", passphrase=passphrase)


def prune(out_dir: Path, keep: int, home: Path | None = None) -> list[str]:
    files = sorted(out_dir.glob("recall-*.rkb"))
    removed = files[:-keep] if keep > 0 else []
    paths = {str(p.resolve()) for p in removed}
    for p in removed:
        p.unlink()
    if home and paths:  # a receipt must not go on naming a backup that is gone
        with _locked(home):
            unregister(home, paths)
    return [str(p) for p in removed]
