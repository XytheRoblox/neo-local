"""SQLite owns scheduling and acceptance state. Git effects are reconciled on restart."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from neo.actors.base import validate_transition
from neo.config import Config
from neo.memory.migrations import SCHEMA
from neo.schemas import Message, Plan, Task, Usage


class AttemptBudgetExhausted(ValueError):
    pass


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise ValueError("database schema is newer than this version of Neo")
            if version == 0:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
            if version < 2:
                db.execute("ALTER TABLE runs ADD COLUMN verifier_image TEXT")
                db.execute("PRAGMA user_version=2")

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.root / "neo.db", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        results = self.all(sql, *args)
        return results[0] if results else None

    def run(self, run_id: str) -> dict[str, Any]:
        result = self.one("SELECT * FROM runs WHERE id=?", run_id)
        if result is None:
            raise ValueError(f"unknown run {run_id}")
        return result

    @staticmethod
    def _event(db: sqlite3.Connection, run: str, kind: str, **fields: Any) -> None:
        db.execute(
            "INSERT INTO events(run_id,at,kind,data) VALUES (?,?,?,?)",
            (run, time.time(), kind, json.dumps(fields, ensure_ascii=True)),
        )

    def event(self, run: str, kind: str, **fields: Any) -> None:
        with self.connect(write=True) as db:
            self._event(db, run, kind, **fields)

    def create(self, repo: Path, revision: str, plan: Plan, config: Config) -> str:
        run = uuid.uuid4().hex
        now = time.time()
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO runs (id,repo,original,revision,plan,config,status,created,deadline) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run,
                    str(repo),
                    revision,
                    revision,
                    plan.model_dump_json(),
                    config.model_dump_json(),
                    "READY",
                    now,
                    now + config.max_seconds,
                ),
            )
            db.executemany(
                "INSERT INTO tasks VALUES (?,?,?,?,NULL)",
                [(run, task.id, task.model_dump_json(), "PENDING") for task in plan.tasks],
            )
            db.execute("INSERT INTO repository_revisions VALUES (?,?,NULL)", (run, revision))
            self._event(db, run, "run_created", revision=revision)
        return run

    def run_status(self, run: str, status: str) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE runs SET status=? WHERE id=?", (status, run))
            if status in {"FAILED", "CANCELLED"}:
                db.execute(
                    "UPDATE tasks SET status=? WHERE run_id=? AND status='PENDING'", (status, run)
                )
            self._event(db, run, "run_status", status=status)

    def cancel(self, run: str) -> None:
        with self.connect(write=True) as db:
            status = db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone()
            if status[0] in {"READY", "RUNNING", "INTERRUPTED"}:
                db.execute("UPDATE runs SET cancelled=1 WHERE id=?", (run,))
                self._event(db, run, "cancellation_requested")

    def actor(
        self, run: str, task: Task, revision: str, budget: int, limit: int
    ) -> tuple[str, int]:
        actor = uuid.uuid4().hex
        with self.connect(write=True) as db:
            counts = db.execute(
                "SELECT count(*),count(CASE WHEN task_id=? THEN 1 END) FROM actors WHERE run_id=?",
                (task.id, run),
            ).fetchone()
            if counts[0] >= limit:
                raise AttemptBudgetExhausted("run attempt budget exhausted")
            ordinal = counts[1] + 1
            now = time.time()
            worktree = str(self.root / "worktrees" / actor)
            message = Message(kind="assigned" if ordinal == 1 else "retry", attempt=ordinal)
            db.execute(
                "INSERT INTO actors VALUES (?,?,?,?,?,?,?,?,?)",
                (actor, run, task.id, ordinal, "CREATED", worktree, budget, now, now),
            )
            db.execute("INSERT INTO attempts(actor_id,revision) VALUES (?,?)", (actor, revision))
            db.execute(
                "INSERT INTO actor_messages(actor_id,payload) VALUES (?,?)",
                (actor, message.model_dump_json()),
            )
            self._transition(db, actor, "QUEUED")
        return actor, ordinal

    def _transition(self, db: sqlite3.Connection, actor: str, state: str) -> None:
        previous = db.execute("SELECT * FROM actors WHERE id=?", (actor,)).fetchone()
        validate_transition(previous["state"], state)
        db.execute("UPDATE actors SET state=?,updated=? WHERE id=?", (state, time.time(), actor))
        if state == "CONTEXT_BUILDING":
            db.execute("UPDATE actor_messages SET ack=? WHERE actor_id=?", (time.time(), actor))
        self._event(
            db,
            previous["run_id"],
            "actor_state",
            actor=actor,
            task=previous["task_id"],
            attempt=previous["ordinal"],
            state=state,
        )

    def transition(self, actor: str, state: str) -> None:
        with self.connect(write=True) as db:
            self._transition(db, actor, state)

    def fail(
        self, actor: str, category: str, evidence: str, quarantine: str, signature: str, retry: bool
    ) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "UPDATE attempts SET category=?,evidence=?,quarantine=? WHERE actor_id=?",
                (category, evidence, quarantine, actor),
            )
            db.execute(
                "INSERT INTO failure_signatures VALUES (?,?,?,1) ON CONFLICT(signature) "
                "DO UPDATE SET occurrences=occurrences+1",
                (signature, category, evidence),
            )
            self._transition(db, actor, "QUARANTINED")
            self._transition(db, actor, "RETRY_PENDING" if retry else "FAILED")

    def candidate(self, actor: str, digest: str) -> bool:
        with self.connect(write=True) as db:
            row = db.execute("SELECT run_id,task_id FROM actors WHERE id=?", (actor,)).fetchone()
            cursor = db.execute(
                "SELECT 1 FROM attempts a JOIN actors b ON a.actor_id=b.id "
                "WHERE b.run_id=? AND b.task_id=? AND a.candidate_hash=? AND a.actor_id<>? AND a.category IS NOT NULL",
                (row["run_id"], row["task_id"], digest, actor),
            )
            repeated = cursor.fetchone() is not None
            db.execute("UPDATE attempts SET candidate_hash=? WHERE actor_id=?", (digest, actor))
            return repeated

    def accept(
        self, run: str, task: str, actor: str, revision: str, parent: str, patch: Path, digest: str
    ) -> None:
        with self.connect(write=True) as db:
            cursor = db.execute(
                "UPDATE runs SET revision=? WHERE id=? AND revision=? AND cancelled=0",
                (revision, run, parent),
            )
            if cursor.rowcount != 1:
                raise ValueError("run revision changed or cancellation requested")
            db.execute(
                "INSERT INTO artifacts VALUES (?,?,?,?,?,?)",
                (run, task, revision, parent, str(patch), digest),
            )
            db.execute("INSERT INTO repository_revisions VALUES (?,?,?)", (run, revision, parent))
            db.execute(
                "UPDATE tasks SET status='VERIFIED',revision=? WHERE run_id=? AND id=?",
                (revision, run, task),
            )
            self._transition(db, actor, "MERGED")
            self._event(db, run, "artifact_accepted", task=task, revision=revision, sha256=digest)

    def verification(self, actor: str, phase: str, check: str, outcome: str, took: float) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO verification_results VALUES (NULL,?,?,?,?,?)",
                (actor, phase, check, outcome, took),
            )

    def budget_used(self, db: sqlite3.Connection, run: str, task: str | None = None) -> int:
        query = (
            "SELECT coalesce(sum(coalesce(t.input_tokens+t.output_tokens,t.reserved)),0) "
            "FROM token_usage t "
        )
        if task is not None:
            return int(
                db.execute(
                    query + "JOIN actors a ON a.run_id=t.run_id AND "
                    "substr(t.call_key,1,32)=a.id WHERE t.run_id=? AND a.task_id=?",
                    (run, task),
                ).fetchone()[0]
            )
        return int(db.execute(query + "WHERE t.run_id=?", (run,)).fetchone()[0])

    def remaining_tokens(self, run: str, run_limit: int, task: str, task_limit: int | None) -> int:
        with self.connect() as db:
            available = run_limit - self.budget_used(db, run)
            if task_limit is not None:
                available = min(available, task_limit - self.budget_used(db, run, task))
            return available

    def reserve(
        self,
        run: str,
        key: str,
        phase: str,
        tokens: int,
        budget: int,
        task: str = "",
        task_limit: int | None = None,
    ) -> bool:
        with self.connect(write=True) as db:
            if self.budget_used(db, run) + tokens > budget:
                return False
            if task_limit is not None and self.budget_used(db, run, task) + tokens > task_limit:
                return False
            db.execute(
                "INSERT INTO token_usage(run_id,call_key,phase,reserved) VALUES (?,?,?,?)",
                (run, key, phase, tokens),
            )
            return True

    def pin_verifier(self, run: str, image: str) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE runs SET verifier_image=? WHERE id=?", (image, run))
            self._event(db, run, "verifier_pinned", image=image)

    def tokens(self, run: str, key: str, usage: Usage) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "UPDATE token_usage SET input_tokens=?,output_tokens=?,cached_tokens=?,estimated=? "
                "WHERE run_id=? AND call_key=?",
                (usage.input, usage.output, usage.cached, int(usage.estimated), run, key),
            )
