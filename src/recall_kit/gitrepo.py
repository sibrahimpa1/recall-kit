"""Thin git wrapper: every change to the store is a commit, so history is free and auditable.

Commit messages carry only ids and actions, never memory content, so a forgotten memory cannot
survive in a commit message. `purge()` rewrites history to remove a file from every commit.

Git normally starts `git maintenance run --auto --detach` after a commit. That process outlives the
commit and moves objects around outside the store's lock: a backup could miss objects, and a repack
could write an erased memory into a new pack. So automatic maintenance is off, here and in the
store's own git config, and `commit` does the upkeep itself, in the foreground.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_ENV = {
    "GIT_AUTHOR_NAME": "recall-kit",
    "GIT_AUTHOR_EMAIL": "recall-kit@localhost",
    "GIT_COMMITTER_NAME": "recall-kit",
    "GIT_COMMITTER_EMAIL": "recall-kit@localhost",
    "GIT_CONFIG_NOSYSTEM": "1",
}

GITIGNORE = "index.sqlite\nindex.sqlite-*\n.lock\n.journal\n.forget-key\nbackups.json\n*.rkb\n*.part\n*.tmp\nreads.sqlite*\n"
TIMEOUT = 60  # seconds; no single read or commit should ever take this long
REWRITE_TIMEOUT = 900
LOOSE_LIMIT = 2000  # loose objects before `commit` packs them
PATIENCE = 10.0  # seconds to wait for someone else's maintenance
OURS = b"recall-kit\n"  # what git itself leaves in the lock file is empty
STALE = 3600.0  # a maintenance lock this old was left by a git that was killed


class GitBusy(RuntimeError):
    pass


def _env() -> dict[str, str]:
    """The caller's environment minus GIT_*: when an agent runs from inside a git hook, GIT_DIR and
    GIT_INDEX_FILE point at *that* repository and the store would be committed into it."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **_ENV}


class GitRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        if shutil.which("git") is None:
            raise RuntimeError("git is required (recall-kit versions the store with git)")
        self._quiet = 0
        self._logs: tuple[str, dict[str, list[dict[str, str]]]] | None = None

    def _git(
        self, *args: str, data: bytes | None = None, env: dict[str, str] | None = None, timeout: int = TIMEOUT
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                [
                    "git",
                    *("-c", "commit.gpgsign=false"),
                    *("-c", "core.hooksPath=/dev/null"),
                    *("-c", "maintenance.auto=false"),
                    *("-c", "gc.auto=0"),
                    *args,
                ],
                cwd=self.root,
                env=env or _env(),
                input=data,
                stdin=subprocess.DEVNULL if data is None else None,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"git {args[0]} did not finish within {timeout}s") from exc

    def _run(self, *args: str, check: bool = True, timeout: int = TIMEOUT) -> str:
        env = _env()
        fake_now = os.environ.get("RECALL_NOW")  # demo/test clock, see models.utcnow
        if fake_now and args[0] == "commit":  # never while rewriting history
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = fake_now
        proc = self._git(*args, env=env, timeout=timeout)
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
        return proc.stdout.decode(errors="replace").strip()

    def ensure(self) -> None:
        ignore = self.root / ".gitignore"
        if (self.root / ".git").exists():
            self._own_config()
            have = ignore.read_text() if ignore.exists() else ""
            missing = [ln for ln in GITIGNORE.splitlines() if ln not in have.splitlines()]
            if missing:  # a store made by an older version
                ignore.write_text(have + "".join(f"{ln}\n" for ln in missing))
                self._run("add", ".gitignore")
                self._run("commit", "-q", "-m", "update .gitignore", "--", ".gitignore")
            return
        self._run("init", "-q", "-b", "main")
        self._own_config()
        ignore.write_text(GITIGNORE)
        self._run("add", ".gitignore")
        self._run("commit", "-q", "-m", "init recall-kit store")

    def _own_config(self) -> None:
        """For git commands a person runs in the store by hand. A choice they made there stays."""
        config = self.root / ".git" / "config"
        if config.exists() and "[maintenance]" not in config.read_text():
            self._run("config", "maintenance.auto", "false")
            self._run("config", "gc.auto", "0")

    def commit(self, message: str) -> str:
        self._run("add", "-A")
        if not self._run("status", "--porcelain"):
            return self.head()
        self._run("commit", "-q", "-m", message)
        self._upkeep()
        return self.head()

    def _upkeep(self) -> None:
        """Pack loose objects now and then. The commit is already safe, so this may fail."""
        # objects are spread evenly over 256 directories; one of them is a fair sample
        sample = self.root / ".git" / "objects" / "17"
        loose = len(list(sample.iterdir())) * 256 if sample.is_dir() else 0
        if loose < LOOSE_LIMIT and LOOSE_LIMIT > 0:
            return
        try:
            with self.quiet(required=False):
                self._run("gc", "-q", check=False, timeout=REWRITE_TIMEOUT)
        except RuntimeError:
            pass

    @contextmanager
    def quiet(self, *, required: bool = True) -> Iterator[None]:
        """Hold git's own maintenance lock, so no `git maintenance` (the person's, a scheduled one, an
        older recall-kit's) starts meanwhile. Waits for one that is running. Then it raises, or goes
        on without the lock if the caller can cope. Call with the store's lock held."""
        if self._quiet:
            self._quiet += 1
            try:
                yield
            finally:
                self._quiet -= 1
            return
        lock, held = self.root / ".git" / "objects" / "maintenance.lock", False
        deadline = time.monotonic() + PATIENCE
        while not held:
            try:
                fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(OURS)
                held = True
            except FileExistsError:
                try:
                    # ours is only ever taken under the store's lock, which the caller holds now, so
                    # one that is still there belongs to a recall-kit that was killed
                    if lock.read_bytes() == OURS or time.time() - lock.stat().st_mtime > STALE:
                        lock.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:  # released just now
                    continue
                if time.monotonic() > deadline:
                    if required:
                        raise GitBusy(
                            "git maintenance is running in the store, so nothing was changed; try again"
                            f" (if none is running, delete {lock})"
                        ) from None
                    break
                time.sleep(0.05)
        self._quiet = 1 if held else 0
        try:
            yield
        finally:
            if held:
                self._quiet = 0
                lock.unlink(missing_ok=True)

    def refs(self) -> str:
        return self._run("show-ref", "--head", check=False)

    def problem(self) -> str | None:
        """Is every object of the history there and readable? None, or what git says is wrong."""
        proc = self._git("fsck", "--full", "--no-dangling", "--no-progress", timeout=REWRITE_TIMEOUT)
        if proc.returncode == 0 and self.refs():
            return None
        said = (proc.stderr + proc.stdout).decode(errors="replace").strip().splitlines()
        return said[0] if said else "it has no commits"

    def head(self) -> str:
        return self._run("rev-parse", "HEAD")

    def _head_fast(self) -> str:
        """HEAD without a subprocess (recall cites a commit per result)."""
        git = self.root / ".git"
        try:
            ref = (git / "HEAD").read_text().strip()
            if not ref.startswith("ref: "):
                return ref
            return (git / ref[5:]).read_text().strip()
        except OSError:  # packed ref
            return self._run("rev-parse", "-q", "--verify", "HEAD", check=False)

    def _file_logs(self) -> dict[str, list[dict[str, str]]]:
        """Commits per file, newest first, read once per HEAD instead of once per memory."""
        head = self._head_fast()
        if self._logs and self._logs[0] == head:
            return self._logs[1]
        table: dict[str, list[dict[str, str]]] = {}
        row: dict[str, str] = {}
        out = self._run(
            "-c", "core.quotePath=false", "log", "--name-only", "--format=%x01%H%x09%cI%x09%s", check=False
        )
        for line in out.splitlines():
            if line.startswith("\x01"):
                sha, when, subject = line[1:].split("\t", 2)
                row = {"commit": sha, "date": when, "message": subject}
            elif line:
                table.setdefault(line, []).append(row)
        self._logs = (head, table)
        return table

    def last_commit(self, relpath: str) -> str | None:
        rows = self._file_logs().get(relpath)
        return rows[0]["commit"] if rows else None

    def rev_before(self, iso_moment: str) -> str | None:
        """Last commit made at or before the given moment."""
        return self._run("rev-list", "-1", f"--before={iso_moment}", "HEAD", check=False) or None

    def ls_files(self, rev: str, prefix: str) -> list[str]:
        return self._run("ls-tree", "-r", "--name-only", rev, "--", prefix, check=False).splitlines()

    def read_many(self, rev: str, relpaths: list[str]) -> list[str]:
        """Contents of many files at one revision, in a single git process."""
        if not relpaths:
            return []
        proc = self._git("cat-file", "--batch", data="".join(f"{rev}:{p}\n" for p in relpaths).encode())
        out, pos, texts = proc.stdout, 0, []
        for _ in relpaths:
            end = out.index(b"\n", pos)
            size = int(out[pos:end].split()[-1])
            texts.append(out[end + 1 : end + 1 + size].decode())
            pos = end + 1 + size + 1
        return texts

    def log(self, limit: int = 200) -> list[dict[str, str]]:
        out = self._run("log", f"-{limit}", "--format=%H%x09%cI%x09%s", check=False)
        return [
            dict(zip(("commit", "date", "message"), ln.split("\t", 2), strict=True))
            for ln in out.splitlines()
        ]

    def show(self, rev: str, relpath: str) -> str | None:
        proc = self._git("show", f"{rev}:{relpath}")
        return proc.stdout.decode(errors="replace") if proc.returncode == 0 else None

    def file_log(self, relpath: str) -> list[dict[str, str]]:
        return [dict(r) for r in self._file_logs().get(relpath, [])]

    def purge(self, relpaths: list[str]) -> None:
        """Remove files from *every* commit, then drop the old objects for good.

        fast-export | filter | fast-import: one pass whatever the history length, no shell, and the
        branch only moves when the whole rewritten history is in place, so a crash leaves the old
        history intact and the forget journal repeats the purge."""
        if not relpaths:
            return
        stream = self._git(
            "-c",
            "core.quotePath=false",
            "fast-export",
            "--all",
            "--no-data",
            "--signed-tags=strip",
            "--tag-of-filtered-object=rewrite",
            timeout=REWRITE_TIMEOUT,
        )
        if stream.returncode != 0:
            raise RuntimeError(f"git fast-export failed: {stream.stderr.decode(errors='replace').strip()}")
        rewritten = drop_paths(stream.stdout, {p.encode() for p in relpaths})
        done = self._git("fast-import", "--quiet", "--force", data=rewritten, timeout=REWRITE_TIMEOUT)
        if done.returncode != 0:
            raise RuntimeError(f"git fast-import failed: {done.stderr.decode(errors='replace').strip()}")
        self._logs = None
        self._run("reset", "-q", "--mixed")
        shutil.rmtree(self.root / ".git" / "refs" / "original", ignore_errors=True)
        self._run("reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
        self._run("gc", "-q", "--prune=now", timeout=REWRITE_TIMEOUT)

    def all_paths(self) -> set[str]:
        """Every path in every commit on every ref."""
        out = self._run("-c", "core.quotePath=false", "log", "--all", "--format=", "--name-only", check=False)
        return {line for line in out.splitlines() if line}

    def count(self) -> int:
        return int(self._run("rev-list", "--all", "--count", check=False) or 0)

    def remotes(self) -> list[str]:
        """Names only: a remote URL can hold a password."""
        return self._run("remote", check=False).splitlines()

    def blobs(self) -> Iterator[tuple[str, bytes]]:
        """Every file version in the object database, reachable or not."""
        out = self._git(
            "cat-file", "--batch-all-objects", "--batch", "--unordered", timeout=REWRITE_TIMEOUT
        ).stdout
        pos = 0
        while pos < len(out):
            end = out.index(b"\n", pos)
            sha, kind, size = out[pos:end].split()
            body = out[end + 1 : end + 1 + int(size)]
            pos = end + 1 + int(size) + 1
            if kind == b"blob":
                yield sha.decode(), body

    def all_objects_text(self) -> str:
        """Every object in the object database, decompressed (used by tests and `doctor`)."""
        proc = self._git("cat-file", "--batch-all-objects", "--batch", "--unordered", timeout=REWRITE_TIMEOUT)
        return proc.stdout.decode("utf-8", errors="replace")


def drop_paths(stream: bytes, paths: set[bytes]) -> bytes:
    """Filter a `git fast-export --no-data` stream: drop changes to `paths`, then drop commits that
    are left without any change and point their children at the nearest kept ancestor."""
    out: list[bytes] = []
    moved: dict[bytes, bytes | None] = {}  # mark of a dropped commit -> mark that replaces it
    pos, end = 0, len(stream)

    def line() -> bytes:
        nonlocal pos
        stop = stream.find(b"\n", pos)
        stop = end if stop < 0 else stop
        got = stream[pos:stop]
        pos = stop + 1
        return got

    def data(header: bytes) -> bytes:
        nonlocal pos
        size = int(header[5:])
        body = stream[pos : pos + size]
        pos += size
        if stream[pos : pos + 1] == b"\n":
            pos += 1
        return header + b"\n" + body + b"\n"

    def target(mark: bytes) -> bytes | None:
        return moved.get(mark, mark)

    while pos < end:
        cur = line()
        if not cur.startswith(b"commit "):
            if cur.startswith(b"data "):
                out.append(data(cur))
            elif cur.startswith(b"from "):  # reset / tag
                parent = target(cur[5:])
                if parent is not None:
                    out.append(b"from " + parent + b"\n")
            else:
                out.append(cur + b"\n")
            continue
        head, mark, parents, changes = [cur + b"\n"], b"", [], []
        had_changes = False
        while pos < end:
            here = pos
            cur = line()
            if cur.startswith((b"commit ", b"reset ", b"tag ", b"blob", b"done", b"feature ")):
                pos = here
                break
            if cur.startswith(b"mark "):
                mark = cur[5:]
                head.append(cur + b"\n")
            elif cur.startswith(b"data "):
                head.append(data(cur))
            elif cur.startswith((b"from ", b"merge ")):
                parent = target(cur.split(b" ", 1)[1])
                if parent is not None and parent not in parents:
                    parents.append(parent)
            elif cur.startswith((b"M ", b"D ")):
                had_changes = True
                path = cur.split(b" ", 3)[3] if cur.startswith(b"M ") else cur[2:]
                if path.strip(b'"') not in paths:
                    changes.append(cur + b"\n")
            elif cur:
                head.append(cur + b"\n")
        if had_changes and not changes and len(parents) < 2:
            moved[mark] = parents[0] if parents else None
            ref = head[0][len(b"commit ") :]
            if parents:  # keep the branch pointing somewhere if its tip was dropped
                out.append(b"reset " + ref + b"from " + parents[0] + b"\n\n")
            continue
        out += head
        out += [(b"from " if i == 0 else b"merge ") + p + b"\n" for i, p in enumerate(parents)]
        out += [*changes, b"\n"]
    return b"".join(out)
