from __future__ import annotations

import hashlib
from pathlib import Path

from neo.memory.database import Store
from neo.sandbox.worktree import Repository
from neo.supervisor.recovery import lock


def publish(store: Store, repo: Repository, run: str) -> None:
    with lock(store.root, "repo-" + hashlib.sha256(str(repo.path).encode()).hexdigest()[:24]):
        row = store.run(run)
        expected, candidate = row["original"], row["revision"]
        artifacts = store.all("SELECT * FROM artifacts WHERE run_id=? ORDER BY rowid", run)
        parent = expected
        for artifact in artifacts:
            patch = Path(artifact["path"]).read_bytes()
            if (
                artifact["parent"] != parent
                or hashlib.sha256(patch).hexdigest() != artifact["sha256"]
                or patch != repo.patch(parent, artifact["revision"])
            ):
                raise ValueError("verified artifact integrity check failed")
            parent = artifact["revision"]
        if parent != candidate or expected == candidate:
            raise ValueError("verified artifact chain is incomplete")

        previous = store.one("SELECT * FROM merge_transactions WHERE run_id=?", run)
        head = repo.head()
        if previous and head == candidate:
            if previous["expected"] != expected or previous["candidate"] != candidate:
                raise ValueError("interrupted merge record mismatched")
        else:
            config = repo.git("config", "--local", "--no-includes", "--null", "--list")
            if (
                any(
                    key.split(b"\n", 1)[0].lower().startswith(b"filter.")
                    for key in config.split(b"\0")
                )
                or b"include." in config.lower()
            ):
                raise ValueError("publishing with repository checkout filters is unsupported")
            if head != expected or not repo.clean():
                raise ValueError("parent revision moved or working tree contains changes")
            with store.connect(write=True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO merge_transactions VALUES (?,?,?,'PENDING')",
                    (run, expected, candidate),
                )
            repo.git("merge", "--ff-only", "--no-overwrite-ignore", candidate)
            if repo.head() != candidate:
                raise ValueError("parent revision changed during publication")
        with store.connect(write=True) as db:
            db.execute("UPDATE merge_transactions SET status='DONE' WHERE run_id=?", (run,))
            db.execute("UPDATE runs SET published=1 WHERE id=?", (run,))
            store._event(db, run, "published", revision=candidate)
