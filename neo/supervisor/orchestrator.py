"""Run durable task waves, promote verified artifacts, and optionally publish."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from neo.config import Config
from neo.context.builder import build
from neo.memory import vaccines
from neo.memory.database import AttemptBudgetExhausted, Store
from neo.providers.base import Provider, Request, call
from neo.sandbox import docker_runner
from neo.sandbox.worktree import GitError, Repository, atomic_save
from neo.schemas import Plan, Proposal, Task
from neo.supervisor.dependency_graph import batch, validate_graph
from neo.supervisor.merge import publish
from neo.supervisor.recovery import lock, recover
from neo.verification.gate import Rejected, check_scope, parse, verify

Variant = Literal["baseline", "reset", "minimal", "vaccines", "full"]


@dataclass(frozen=True)
class Candidate:
    actor: str
    revision: str
    proposal: Proposal
    patch: bytes
    digest: str


class Supervisor:
    def __init__(
        self,
        store: Store,
        repo: Repository,
        run: str,
        provider: Provider,
        *,
        variant: Variant = "full",
    ):
        self.store = store
        self.repo = repo
        self.run = run
        self.provider = provider
        self.variant = variant
        record = self.store.run(run)
        self.config = Config.model_validate_json(record["config"])
        self.plan = Plan.model_validate_json(record["plan"])
        self.tasks = validate_graph(
            self.plan, {path for task in self.plan.tasks for path in task.writes}
        )
        reserved = {path.casefold() for path in self.config.verification.protected_paths}
        if any(path.casefold() in reserved for task in self.tasks for path in task.writes):
            raise ValueError("write scope overlaps a protected verification path")
        self.image = ""
        self.history: dict[str, list[dict[str, Any]]] = {}

    def worktree(self, actor: str) -> Path:
        return self.store.root / "worktrees" / actor

    def limit(self, task: Task) -> int:
        return min(task.max_attempts or self.config.max_attempts, self.config.max_attempts)

    def task_for_attempt(self, task: Task, number: int) -> Task:
        """Return the operator brief for this attempt within the plan's write scope."""
        return task

    def task_time_left(self, task: Task) -> float:
        deadline = self.store.run(self.run)["deadline"]
        if task.max_seconds is not None:
            actor = self.store.one(
                "SELECT min(created) AS start FROM actors WHERE run_id=? AND task_id=?",
                self.run,
                task.id,
            )
            started = actor["start"] if actor and actor["start"] is not None else time.time()
            deadline = min(deadline, started + task.max_seconds)
        return float(deadline - time.time())

    def failure(
        self,
        task: Task,
        actor: str,
        revision: str,
        number: int,
        error: Rejected,
        proposal: Proposal | None,
        patch: bytes | None,
    ) -> bool:
        evidence = error.evidence
        for key in ("OPENAI_API_KEY", "NEO_CODEX_API_KEY"):
            secret = os.environ.get(key)
            if secret:
                evidence = evidence.replace(secret, "<redacted>")
        evidence = evidence[:4000]
        signature = vaccines.failure_signature(error.category, task, evidence)
        directory = self.store.root / "quarantine" / self.run / actor
        atomic_save(
            directory / "evidence.json",
            json.dumps(
                {
                    "revision": revision,
                    "category": error.category,
                    "evidence": evidence,
                    "signature": signature,
                }
            ).encode(),
        )
        if patch is not None:
            atomic_save(directory / "candidate.patch", patch)
        elif proposal is not None:
            atomic_save(directory / "proposal.json", proposal.model_dump_json().encode())
        if self.variant == "baseline":
            self.history.setdefault(task.id, []).append(
                {
                    "evidence": evidence,
                    "proposal": proposal.model_dump() if proposal else None,
                }
            )
        retry = error.retry and number < self.limit(task)
        self.store.fail(actor, error.category, evidence, str(directory), signature, retry)
        failed_tests = []
        if self.variant in {"vaccines", "full"}:
            failed_tests = vaccines.create(
                self.store,
                self.repo.path,
                task,
                self.repo.catalog(revision),
                error.category,
                signature,
                evidence,
            )
        self.store.event(
            self.run,
            "attempt_rejected",
            task=task.id,
            actor=actor,
            attempt=number,
            category=error.category,
            failed_tests=failed_tests,
            retry=retry,
            signature=signature,
        )
        return retry

    async def attempt(self, task: Task, revision: str) -> tuple[Candidate | None, bool]:
        actor, number = self.store.actor(
            self.run,
            task,
            revision,
            self.config.context.input_tokens,
            self.config.max_run_attempts,
        )
        proposal = None
        patch = None
        try:
            self.store.transition(actor, "CONTEXT_BUILDING")
            attempt_task = self.task_for_attempt(task, number)
            if not set(attempt_task.writes).issubset(task.writes):
                raise ValueError("attempt write scope exceeds the plan")
            catalog = self.repo.catalog(revision)
            constraints = (
                vaccines.retrieve(
                    self.store,
                    self.repo.path,
                    attempt_task,
                    catalog,
                    self.config.context.max_vaccines,
                )
                if self.variant in {"vaccines", "full"}
                else []
            )
            dependencies = [
                {"task": row["task_id"], "revision": row["revision"], "sha256": row["sha256"]}
                for row in self.store.all("SELECT * FROM artifacts WHERE run_id=?", self.run)
                if row["task_id"] in task.depends_on
            ]
            with self.repo.isolated(self.worktree(actor), revision) as source:
                context = build(
                    self.repo,
                    attempt_task,
                    catalog,
                    self.config.context,
                    constraints,
                    dependencies,
                    minimal=self.variant in {"minimal", "vaccines", "full"},
                    history=self.history.get(task.id, []) if self.variant == "baseline" else None,
                )
                included_constraints = json.loads(context.rpartition("\n\n")[2]).get("constraints", [])
                self.store.event(
                    self.run,
                    "context_built",
                    actor=actor,
                    attempt=number,
                    bytes=len(context.encode()),
                    vaccines=len(included_constraints),
                    constraints=included_constraints,
                )
                self.store.transition(actor, "RUNNING")
                response = await call(
                    self.provider,
                    Request(
                        context,
                        "coding",
                        task.id,
                        number,
                        self.config.provider.max_output_tokens,
                        task.max_tokens,
                    ),
                    self.store,
                    self.run,
                    actor,
                    self.config,
                )
                self.store.transition(actor, "PROPOSED")
                self.store.transition(actor, "VERIFYING")
                started = time.monotonic()
                try:
                    proposal = parse(response.text)
                    check_scope(
                        self.repo,
                        attempt_task,
                        proposal,
                        catalog,
                        self.config.verification.protected_paths,
                    )
                except Rejected as error:
                    self.store.verification(
                        actor, "attempt", "proposal", error.category, time.monotonic() - started
                    )
                    raise
                self.store.verification(
                    actor, "attempt", "proposal", "pass", time.monotonic() - started
                )
                candidate = self.repo.make_commit(
                    revision,
                    proposal.edits,
                    catalog,
                    source.parent,
                    f"Neo: {task.id} [isolated {actor}]",
                )
                changed = self.repo.changed(revision, candidate)
                if not changed:
                    raise Rejected("no_progress", "candidate does not change committed source")
                if not changed <= set(attempt_task.writes):
                    raise Rejected(
                        "unauthorized_action", "actual Git changes exceed authorized scope"
                    )
                patch = self.repo.patch(revision, candidate)
                digest = hashlib.sha256(patch).hexdigest()
                if self.variant == "full" and self.store.candidate(actor, digest):
                    raise Rejected(
                        "repeated_patch", "candidate patch repeats a previous failure", retry=False
                    )
                for edit in proposal.edits:
                    file = source / edit.path
                    if edit.content is None:
                        file.unlink()
                    else:
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_bytes(edit.content.encode())
                await verify(source, self.config, self.store, actor, "attempt", self.image)
                self.store.transition(actor, "VERIFIED")
                return Candidate(actor, revision, proposal, patch, digest), False
        except Rejected as error:
            return None, self.failure(task, actor, revision, number, error, proposal, patch)
        except GitError as error:
            failure = Rejected("infrastructure", str(error), retry=False)
            return None, self.failure(task, actor, revision, number, failure, proposal, patch)

    async def task(self, task: Task, revision: str) -> Candidate | None:
        while True:
            count = self.store.one(
                "SELECT count(*) AS n FROM actors WHERE run_id=? AND task_id=?",
                self.run,
                task.id,
            )
            if count and count["n"] >= self.limit(task):
                return None
            try:
                async with asyncio.timeout(self.task_time_left(task)):
                    candidate, retry = await self.attempt(task, revision)
            except TimeoutError:
                self.store.event(self.run, "task_deadline_exhausted", task=task.id)
                return None
            except AttemptBudgetExhausted:
                self.store.event(self.run, "attempt_budget_exhausted", task=task.id)
                return None
            if not retry:
                return candidate

    async def integrate(self, task: Task, candidate: Candidate) -> bool:
        actor = candidate.actor
        parent = self.store.run(self.run)["revision"]
        try:
            if hashlib.sha256(candidate.patch).hexdigest() != candidate.digest:
                raise Rejected("merge_conflict", "candidate hash did not match", retry=False)
            before, current = self.repo.catalog(candidate.revision), self.repo.catalog(parent)
            if any(
                before.get(edit.path) != current.get(edit.path) for edit in candidate.proposal.edits
            ):
                raise Rejected("merge_conflict", "a scoped file changed before integration")
            check_scope(
                self.repo,
                task,
                candidate.proposal,
                current,
                self.config.verification.protected_paths,
            )
            with self.repo.isolated(self.worktree(actor + "-integration"), parent) as source:
                revision = self.repo.make_commit(
                    parent,
                    candidate.proposal.edits,
                    current,
                    source.parent,
                    f"Neo: {task.id} [{self.run}]",
                )
                patch = self.repo.patch(parent, revision)
                changed = self.repo.changed(parent, revision)
                if patch != candidate.patch or not changed or not changed <= set(task.writes):
                    raise Rejected(
                        "merge_conflict", "integration changed the verified patch", retry=False
                    )
                snapshot = source.with_name("candidate-source")
                self.repo.materialize(snapshot, self.repo.catalog(revision))
                await verify(snapshot, self.config, self.store, actor, "integration", self.image)
            artifact = self.store.root / "artifacts" / self.run / f"{task.id}.patch"
            digest = atomic_save(artifact, patch)
            self.repo.pin(self.run, revision)
            self.store.accept(self.run, task.id, actor, revision, parent, artifact, digest)
            return True
        except Rejected as error:
            row = self.store.one("SELECT ordinal FROM actors WHERE id=?", actor)
            if row is None:
                raise ValueError("integration actor is missing") from error
            return self.failure(
                task, actor, parent, row["ordinal"], error, candidate.proposal, candidate.patch
            )

    async def schedule(self) -> str:
        complete = {
            row["id"]
            for row in self.store.all(
                "SELECT id FROM tasks WHERE run_id=? AND status='VERIFIED'",
                self.run,
            )
        }
        while len(complete) < len(self.tasks):
            current = self.store.run(self.run)
            wave = batch(self.tasks, complete, self.config.concurrency)
            jobs: list[asyncio.Task[Candidate | None]] = []
            async with asyncio.TaskGroup() as group:
                for task in wave:
                    jobs.append(group.create_task(self.task(task, current["revision"])))
            failed = False
            for task, job in zip(wave, jobs, strict=True):
                candidate = job.result()
                if candidate is None:
                    failed = True
                    continue
                try:
                    async with asyncio.timeout(self.task_time_left(task)):
                        can_continue = await self.integrate(task, candidate)
                except TimeoutError:
                    self.store.event(self.run, "task_deadline_exhausted", task=task.id)
                    can_continue = False
                accepted = self.store.one(
                    "SELECT 1 FROM artifacts WHERE run_id=? AND task_id=?",
                    self.run,
                    task.id,
                )
                if accepted:
                    complete.add(task.id)
                elif not can_continue:
                    failed = True
            if failed:
                return "FAILED"
        if time.time() >= self.store.run(self.run)["deadline"]:
            self.store.event(self.run, "deadline_exhausted")
            return "FAILED"
        if self.store.run(self.run)["cancelled"]:
            return "CANCELLED"
        if self.config.apply_verified_patches:
            # The durable intent is also the point after which external cancellation stops.
            with self.store.connect(write=True) as db:
                row = db.execute("SELECT cancelled FROM runs WHERE id=?", (self.run,)).fetchone()
                if row["cancelled"]:
                    return "CANCELLED"
                db.execute("UPDATE runs SET status='PUBLISHING' WHERE id=?", (self.run,))
            publish(self.store, self.repo, self.run)
        return "COMPLETE"

    async def watch(self, deadline: float) -> str:
        while time.time() < deadline:
            if self.store.run(self.run)["cancelled"]:
                return "CANCELLED"
            await asyncio.sleep(min(0.2, max(0, deadline - time.time())))
        self.store.event(self.run, "deadline_exhausted")
        return "FAILED"

    async def execute(self) -> str:
        with lock(self.store.root, self.run):
            entry = self.store.run(self.run)
            if entry["status"] in {"COMPLETE", "FAILED", "CANCELLED"}:
                return entry["status"]
            await recover(self.store, self.repo, self.run)
            if entry["status"] == "PUBLISHING":
                try:
                    publish(self.store, self.repo, self.run)
                except (ValueError, OSError) as error:
                    self.store.event(self.run, "publication_blocked", error=str(error))
                    return "PUBLISHING"
                self.store.run_status(self.run, "COMPLETE")
                return "COMPLETE"
            if entry["cancelled"]:
                self.store.run_status(self.run, "CANCELLED")
                return "CANCELLED"
            if time.time() >= entry["deadline"]:
                self.store.run_status(self.run, "FAILED")
                return "FAILED"
            if entry["verifier_image"]:
                pinned = self.config.sandbox.model_copy(update={"image": entry["verifier_image"]})
                self.image = await docker_runner.check(pinned)
            else:
                self.image = await docker_runner.check(self.config.sandbox)
                self.store.pin_verifier(self.run, self.image)
            self.store.run_status(self.run, "RUNNING")
            driver = asyncio.create_task(self.schedule())
            watch = asyncio.create_task(self.watch(entry["deadline"]))
            try:
                done, _ = await asyncio.wait([driver, watch], return_when=asyncio.FIRST_COMPLETED)
                status = driver.result() if driver in done else watch.result()
            except (ValueError, OSError, ExceptionGroup) as error:
                if self.store.run(self.run)["status"] == "PUBLISHING":
                    self.store.event(self.run, "publication_blocked", error=str(error))
                    return "PUBLISHING"
                self.store.event(self.run, "run_interrupted", error=str(error))
                self.store.run_status(self.run, "INTERRUPTED")
                raise
            finally:
                for job in (driver, watch):
                    if not job.done():
                        job.cancel()
                await asyncio.gather(driver, watch, return_exceptions=True)
            await recover(self.store, self.repo, self.run)
            self.store.run_status(self.run, status)
            return status
