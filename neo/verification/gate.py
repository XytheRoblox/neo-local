from __future__ import annotations

import ast
import time
from pathlib import Path

from pydantic import ValidationError

from neo.config import Config
from neo.memory.database import Store
from neo.sandbox import docker_runner
from neo.sandbox.process import ProcessLimit
from neo.sandbox.worktree import Blob, Repository
from neo.schemas import Proposal, Task, protected


class Rejected(ValueError):
    def __init__(self, category: str, evidence: str, *, retry: bool = True):
        super().__init__(evidence)
        self.category = category
        self.evidence = evidence
        self.retry = retry


def parse(raw: str) -> Proposal:
    if len(raw.encode(errors="replace")) > 512_000:
        raise Rejected("schema", "proposal exceeds payload limit")
    try:
        return Proposal.model_validate_json(raw)
    except (ValidationError, UnicodeError, ValueError) as error:
        raise Rejected("schema", "proposal did not match the strict edit schema") from error


def check_scope(
    repo: Repository,
    task: Task,
    proposal: Proposal,
    catalog: dict[str, Blob],
    protected_paths: list[str] | None = None,
) -> None:
    existing = {path.casefold(): path for path in catalog}
    directories = {
        parent.as_posix().casefold(): parent.as_posix()
        for path in catalog
        for parent in Path(path).parents
        if parent != Path(".")
    }
    targets = {edit.path.casefold() for edit in proposal.edits}
    reserved = {name.casefold() for name in protected_paths or []}
    for edit in proposal.edits:
        path = edit.path
        folded = path.casefold()
        if path not in task.writes or protected(path) or folded in reserved:
            raise Rejected("unauthorized_action", f"write outside authorized scope: {path}")
        if (
            (folded in existing and existing[folded] != path)
            or folded in directories
            or any(
                parent.as_posix().casefold() in (existing.keys() | targets)
                or directories.get(parent.as_posix().casefold(), parent.as_posix())
                != parent.as_posix()
                for parent in Path(path).parents
                if parent != Path(".")
            )
        ):
            raise Rejected("unauthorized_action", f"path collides with committed source: {path}")
        blob = catalog.get(path)
        if blob:
            if blob.size > 512_000:
                raise Rejected("unauthorized_action", f"existing file exceeds text limit: {path}")
            try:
                original = repo.read(blob).decode()
            except UnicodeError as error:
                raise Rejected("unauthorized_action", f"existing file is binary: {path}") from error
            if any(ord(ch) < 32 and ch not in "\n\t\r" or ord(ch) == 127 for ch in original):
                raise Rejected("unauthorized_action", f"existing file is binary: {path}")
        elif edit.content is None:
            raise Rejected("no_progress", f"cannot delete absent file: {path}")
        if edit.content is not None and path.endswith(".py"):
            try:
                parsed = ast.parse(edit.content, filename=path)
                compile(parsed, path, "exec")
            except (SyntaxError, ValueError, RecursionError) as error:
                line = getattr(error, "lineno", None)
                raise Rejected("syntax", f"{path}:{line or 1}: invalid Python") from error


async def verify(
    source: Path, config: Config, store: Store, actor: str, phase: str, image: str
) -> None:
    for argv in config.verification.commands:
        started = time.monotonic()
        outcome = "pass"
        name = Path(argv[0]).name
        category = "static_analysis" if name in {"ruff", "mypy"} else "behavior"
        try:
            result = await docker_runner.run(
                source,
                argv,
                config.sandbox,
                config.verification.timeout,
                image=image,
                name=docker_runner.container_name(actor),
            )
            if result.code == 137:
                raise Rejected("resource_exhaustion", "verifier exited after a forced stop")
            if result.code:
                raise Rejected(category, f"{name} exit {result.code}\n{result.output}")
        except TimeoutError as error:
            outcome = "timeout"
            raise Rejected(outcome, f"{name} timed out") from error
        except ProcessLimit as error:
            outcome = "resource_exhaustion"
            raise Rejected(outcome, f"{name} exceeded its output budget") from error
        except docker_runner.SandboxError as error:
            outcome = "infrastructure"
            raise Rejected(outcome, str(error), retry=False) from error
        except Rejected as error:
            outcome = error.category
            raise
        finally:
            store.verification(actor, phase, name, outcome, time.monotonic() - started)
