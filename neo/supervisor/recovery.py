from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from neo.actors.base import ACTIVE
from neo.memory.database import Store
from neo.sandbox.docker_runner import cleanup, container_name
from neo.sandbox.worktree import Repository


@contextmanager
def lock(root: Path, name: str) -> Iterator[None]:
    directory = root / "locks"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / name).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another Neo process owns the {name} lock") from error
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


async def recover(store: Store, repo: Repository, run: str) -> None:
    for actor in store.all("SELECT * FROM actors WHERE run_id=?", run):
        if actor["state"] not in ACTIVE:
            continue
        await cleanup(container_name(actor["id"]))
        path = Path(actor["worktree"])
        repo.remove_worktree(path)
        repo.remove_worktree(path.with_name(path.name + "-integration"))
        store.transition(actor["id"], "CANCELLED")
        store.event(run, "attempt_interrupted", actor=actor["id"])
