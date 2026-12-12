"""Operate on committed blobs without invoking repository checkout filters."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from neo.schemas import Edit, safe_path


class GitError(ValueError):
    pass


@dataclass(frozen=True)
class Blob:
    mode: str
    oid: str
    size: int


def atomic_save(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


class Repository:
    def __init__(self, path: Path):
        self.path = path.expanduser().resolve(strict=True)
        root = Path(os.fsdecode(self.git("rev-parse", "--show-toplevel").strip())).resolve()
        if root != self.path:
            raise GitError("provide the repository root")

    def git(self, *args: str, data: bytes | None = None, index: Path | None = None) -> bytes:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "LANG": "C",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_AUTHOR_NAME": "Neo Local",
            "GIT_AUTHOR_EMAIL": "neo-local@localhost",
            "GIT_COMMITTER_NAME": "Neo Local",
            "GIT_COMMITTER_EMAIL": "neo-local@localhost",
        }
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "commit.gpgsign=false",
                "-C",
                str(self.path),
                *args,
            ],
            input=data,
            capture_output=True,
            check=False,
            env=env,
            timeout=30,
        )
        if result.returncode:
            raise GitError(f"git {args[0]} failed ({result.returncode})")
        return result.stdout

    def head(self) -> str:
        return self.git("rev-parse", "--verify", "HEAD").decode().strip()

    def clean(self) -> bool:
        return not self.git("status", "--porcelain=v1", "--untracked-files=all")

    def catalog(self, revision: str) -> dict[str, Blob]:
        entries: dict[str, Blob] = {}
        directories: dict[str, str] = {}
        seen: set[str] = set()
        raw = self.git("ls-tree", "-rlz", revision)
        for record in raw.split(b"\0"):
            if not record:
                continue
            info, raw_name = record.split(b"\t", 1)
            mode, kind, oid, size = info.decode().split()
            path = safe_path(raw_name.decode())
            for parent in Path(path).parents:
                if parent == Path("."):
                    continue
                name = parent.as_posix()
                folded = name.casefold()
                if folded in seen or directories.setdefault(folded, name) != name:
                    raise GitError("case-insensitive path collision")
            if path.casefold() in seen or path.casefold() in directories:
                raise GitError("case-insensitive path collision")
            seen.add(path.casefold())
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise GitError(f"snapshot contains a symlink or submodule: {path}")
            entries[path] = Blob(mode, oid, int(size))
        if len(entries) > 20_000 or sum(blob.size for blob in entries.values()) > 128_000_000:
            raise GitError("repository exceeds snapshot size limit")
        return entries

    def read(self, blob: Blob) -> bytes:
        return self.git("cat-file", "blob", blob.oid)

    def materialize(self, directory: Path, catalog: dict[str, Blob]) -> None:
        directory.mkdir(mode=0o755)
        objects = self.git(
            "cat-file",
            "--batch",
            data=b"".join(blob.oid.encode() + b"\n" for blob in catalog.values()),
        )
        offset = 0
        for path, blob in catalog.items():
            header = f"{blob.oid} blob {blob.size}\n".encode()
            if not objects.startswith(header, offset):
                raise GitError("unexpected response while reading committed blobs")
            start = offset + len(header)
            end = start + blob.size
            if objects[end : end + 1] != b"\n":
                raise GitError("truncated committed blob")
            destination = directory / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(objects[start:end])
            destination.chmod(0o755 if blob.mode == "100755" else 0o644)
            offset = end + 1

    @contextmanager
    def isolated(self, path: Path, revision: str) -> Iterator[Path]:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.git("worktree", "add", "--quiet", "--detach", "--no-checkout", str(path), revision)
        try:
            source = path / "source"
            self.materialize(source, self.catalog(revision))
            yield source
        finally:
            self.remove_worktree(path)

    def remove_worktree(self, path: Path) -> None:
        if path.exists():
            if (path / ".git").is_file():
                self.git("worktree", "remove", "--force", str(path))
            else:
                shutil.rmtree(path)

    def make_commit(
        self, parent: str, edits: list[Edit], catalog: dict[str, Blob], staging: Path, message: str
    ) -> str:
        index = staging / "candidate-index"
        self.git("read-tree", parent, index=index)
        for edit in edits:
            if edit.content is None:
                self.git("update-index", "--force-remove", "--", edit.path, index=index)
                continue
            oid = (
                self.git("hash-object", "-w", "--no-filters", "--stdin", data=edit.content.encode())
                .decode()
                .strip()
            )
            mode = catalog[edit.path].mode if edit.path in catalog else "100644"
            self.git("update-index", "--add", "--cacheinfo", mode, oid, edit.path, index=index)
        tree = self.git("write-tree", index=index).decode().strip()
        return self.git("commit-tree", tree, "-p", parent, "-m", message).decode().strip()

    def patch(self, parent: str, candidate: str) -> bytes:
        return self.git(
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--full-index",
            "--no-renames",
            parent,
            candidate,
            "--",
        )

    def changed(self, parent: str, candidate: str) -> set[str]:
        return {
            path.decode()
            for path in self.git(
                "diff-tree",
                "-r",
                "--no-commit-id",
                "--name-only",
                "--no-renames",
                "-z",
                parent,
                candidate,
                "--",
            ).split(b"\0")
            if path
        }

    def pin(self, run: str, revision: str) -> None:
        self.git("update-ref", f"refs/neo/runs/{run}", revision)
