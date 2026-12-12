"""Operator commands for the local Neo control plane."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from rich.console import Console

from neo.config import Config, data_dir, load_config
from neo.memory.database import Store
from neo.metrics.reporting import metrics
from neo.providers import load
from neo.providers.codex import inspect as inspect_codex
from neo.providers.ollama import OllamaProvider
from neo.sandbox.docker_runner import check
from neo.sandbox.worktree import Repository, atomic_save
from neo.schemas import Plan
from neo.supervisor.dependency_graph import validate_graph
from neo.supervisor.orchestrator import Supervisor
from neo.supervisor.planner import deterministic, file_plan, planning_call
from neo.supervisor.recovery import lock

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
vaccines_app = typer.Typer(no_args_is_help=True)
quarantine_app = typer.Typer(no_args_is_help=True)
app.add_typer(vaccines_app, name="vaccines")
app.add_typer(quarantine_app, name="quarantine")
console = Console(stderr=True)
ConfigOption = Annotated[Path | None, typer.Option("--config", help="Operator-owned TOML")]


def display(value: Any) -> None:
    typer.echo(json.dumps(value, indent=2, ensure_ascii=True))


def bounded(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except (
        ValueError,
        OSError,
        sqlite3.Error,
        TimeoutError,
        subprocess.SubprocessError,
        ExceptionGroup,
    ) as error:
        console.print(f"[red]Error[/red] {type(error).__name__}")
        if not hasattr(error, "errors"):
            console.print(str(error), markup=False)
        else:
            for detail in error.errors(include_input=False, include_url=False):
                console.print(f"{'.'.join(map(str, detail['loc']))} {detail['msg']}", markup=False)
        raise typer.Exit(1) from error


def async_action(action: Coroutine[Any, Any, Any]) -> Any:
    return bounded(lambda: asyncio.run(action))


@app.command()
def init(
    repo: Annotated[Path, typer.Option("--repo")] = Path("."), config: ConfigOption = None
) -> None:
    """Register the repository and confirm its current committed snapshot."""

    def perform() -> None:
        repository = Repository(repo)
        revision = repository.head()
        settings = load_config(config)
        repository.catalog(revision)
        store = Store(data_dir())
        record = (
            store.root
            / "repositories"
            / (hashlib.sha256(str(repository.path).encode()).hexdigest() + ".json")
        )
        state = {
            "repo": str(repository.path),
            "revision": revision,
            "verification": settings.verification.commands,
        }
        atomic_save(record, json.dumps(state).encode())
        display({**state, "database": str(store.root / "neo.db")})

    bounded(perform)


@app.command()
def doctor(config: ConfigOption = None) -> None:
    """Check the local environment without issuing an inference request."""

    async def perform() -> None:
        settings = load_config(config)
        store = Store(data_dir())
        results: dict[str, Any] = {
            "python": sys.version.split()[0],
            "git": shutil.which("git"),
            "sqlite": sqlite3.sqlite_version,
            "database": str(store.root / "neo.db"),
            "database_mode": store.one("PRAGMA journal_mode"),
            "default_provider": settings.provider.name,
            "ollama_cli": shutil.which("ollama"),
            "openai_key_configured": bool(os.environ.get("OPENAI_API_KEY")),
            "isolated_codex_key_configured": bool(os.environ.get("NEO_CODEX_API_KEY")),
            "isolated_codex_session_configured": bool(os.environ.get("NEO_CODEX_AUTH_FILE")),
        }
        try:
            results["docker_image"] = await check(settings.sandbox)
        except ValueError as error:
            results["docker_error"] = str(error)
        try:
            codex = await inspect_codex()
            results["codex"] = str(codex)
        except (ValueError, OSError, TimeoutError) as error:
            results["codex_error"] = str(error)
        if settings.provider.name == "ollama":
            try:
                results["ollama_selected_model"] = await OllamaProvider(
                    settings.provider.model_copy(update={"timeout": 2})
                ).model("coding")
            except ValueError as error:
                results["ollama_error"] = str(error)
        display(results)

    async_action(perform())


@app.command()
def plan(
    task: Annotated[str, typer.Option("--task")],
    write: Annotated[list[str], typer.Option("--write")],
    read: Annotated[list[str] | None, typer.Option("--read")] = None,
    criterion: Annotated[list[str] | None, typer.Option("--criterion")] = None,
) -> None:
    """Generate an operator-scoped plan from a natural-language task."""
    spec = bounded(lambda: deterministic(task, write, read or [], criterion or []))
    display(spec.model_dump())


def select_config(
    path: Path | None,
    provider: str | None,
    apply: bool | None,
    max_attempts: int | None,
    max_tokens: int | None,
) -> Config:
    data = load_config(path).model_dump()
    for name, value in (
        ("apply_verified_patches", apply),
        ("max_attempts", max_attempts),
        ("max_tokens", max_tokens),
    ):
        if value is not None:
            data[name] = value
    if provider:
        data["provider"]["name"] = provider
        if provider == "openai" and data["provider"]["url"] == "http://localhost:11434/v1":
            raise ValueError("configure the OpenAI-compatible URL and model in neo.toml")
    return Config.model_validate(data)


@app.command()
def run(
    repo: Annotated[Path, typer.Option("--repo")] = Path("."),
    task: Annotated[str | None, typer.Option("--task")] = None,
    write: Annotated[list[str] | None, typer.Option("--write")] = None,
    read: Annotated[list[str] | None, typer.Option("--read")] = None,
    criterion: Annotated[list[str] | None, typer.Option("--criterion")] = None,
    plan_path: Annotated[Path | None, typer.Option("--plan-file")] = None,
    config: ConfigOption = None,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    mock_script: Annotated[Path | None, typer.Option("--mock-script")] = None,
    apply: Annotated[bool | None, typer.Option("--apply/--review")] = None,
    model_plan: Annotated[bool, typer.Option("--model-plan")] = False,
    max_attempts: Annotated[int | None, typer.Option("--max-attempts")] = None,
    max_tokens: Annotated[int | None, typer.Option("--max-tokens")] = None,
) -> None:
    """Run the scoped plan and emit a durable run ID."""

    async def perform() -> str:
        if bool(task) == bool(plan_path):
            raise ValueError("provide one of --task or --plan-file")
        if model_plan and task is None:
            raise ValueError("--model-plan requires a natural-language --task")
        settings = select_config(config, provider, apply, max_attempts, max_tokens)
        if settings.provider.name != "mock" and provider is None:
            raise ValueError("select the inference provider explicitly with --provider")
        repository = Repository(repo)
        revision = repository.head()
        store = Store(data_dir())
        agent = load(settings.provider, mock_script)
        spec = (
            file_plan(plan_path)
            if plan_path
            else deterministic(task or "", write or [], read or [], criterion or [])
        )
        validate_graph(
            spec, set(write) if write else {path for item in spec.tasks for path in item.writes}
        )
        run_id = store.create(repository.path, revision, spec, settings)
        if settings.provider.name == "mock" and mock_script is not None:
            atomic_save(store.root / "mock-scripts" / f"{run_id}.json", mock_script.read_bytes())
        console.print(f"Run {run_id}", highlight=False)
        if model_plan and task:
            with lock(store.root, run_id):
                store.run_status(run_id, "PLANNING")
                try:
                    spec = await planning_call(
                        agent,
                        store,
                        run_id,
                        settings,
                        task,
                        write or [],
                        read or [],
                        criterion or [],
                    )
                    replace_plan(store, run_id, spec)
                except BaseException:
                    store.run_status(run_id, "FAILED")
                    raise
        state = await Supervisor(store, repository, run_id, agent).execute()
        display(metrics(store, run_id))
        return state

    if async_action(perform()) != "COMPLETE":
        raise typer.Exit(1)


def replace_plan(store: Store, run_id: str, spec: Plan) -> None:
    with store.connect(write=True) as db:
        db.execute("DELETE FROM tasks WHERE run_id=?", (run_id,))
        db.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'PENDING',NULL)",
            [(run_id, task.id, task.model_dump_json()) for task in spec.tasks],
        )
        db.execute(
            "UPDATE runs SET plan=?,status='READY' WHERE id=?", (spec.model_dump_json(), run_id)
        )


@app.command()
def resume(
    run_id: str, mock_script: Annotated[Path | None, typer.Option("--mock-script")] = None
) -> None:
    """Recover interrupted work and resume within the original budgets."""

    async def perform() -> str:
        store = Store(data_dir())
        record = store.run(run_id)
        if record["status"] == "PLANNING":
            raise ValueError("the model plan did not finish; submit a new run")
        settings = Config.model_validate_json(record["config"])
        script = mock_script
        if settings.provider.name == "mock" and script is None:
            script = store.root / "mock-scripts" / f"{run_id}.json"
        agent = load(settings.provider, script)
        worker = Supervisor(store, Repository(Path(record["repo"])), run_id, agent)
        status = await worker.execute()
        display(metrics(store, run_id))
        return status

    if async_action(perform()) != "COMPLETE":
        raise typer.Exit(1)


@app.command()
def status(run_id: str | None = None) -> None:
    """Show a run or recent runs."""

    def perform() -> None:
        store = Store(data_dir())
        if run_id:
            row = store.run(run_id)
            keys = ("id", "repo", "original", "revision", "status", "published", "deadline")
            display(
                {
                    **{key: row[key] for key in keys},
                    "tasks": store.all(
                        "SELECT id,status,revision FROM tasks WHERE run_id=?",
                        run_id,
                    ),
                }
            )
        else:
            display(
                store.all(
                    "SELECT id,repo,status,published,created FROM runs "
                    "ORDER BY created DESC LIMIT 30"
                )
            )

    bounded(perform)


@app.command("inspect")
def inspect_run(run_id: str) -> None:
    """Inspect the plan, actors, attempts and verified artifacts."""

    def perform() -> None:
        store = Store(data_dir())
        row = store.run(run_id)
        display(
            {
                "plan": json.loads(row["plan"]),
                "actors": store.all(
                    "SELECT a.*,t.category,t.candidate_hash FROM actors a JOIN attempts t "
                    "ON a.id=t.actor_id WHERE a.run_id=? ORDER BY a.created",
                    run_id,
                ),
                "artifacts": store.all(
                    "SELECT * FROM artifacts WHERE run_id=? ORDER BY rowid", run_id
                ),
            }
        )

    bounded(perform)


@app.command()
def cancel(run_id: str) -> None:
    """Request cancellation across processes."""

    def perform() -> None:
        store = Store(data_dir())
        store.run(run_id)
        store.cancel(run_id)
        status(run_id)

    bounded(perform)


@app.command()
def logs(run_id: str, limit: Annotated[int, typer.Option(min=1, max=10000)] = 100) -> None:
    """Show bounded structured events."""

    def perform() -> None:
        store = Store(data_dir())
        store.run(run_id)
        entries = store.all(
            "SELECT * FROM events WHERE run_id=? ORDER BY id DESC LIMIT ?", run_id, limit
        )
        display([{**row, "data": json.loads(row["data"])} for row in reversed(entries)])

    bounded(perform)


@app.command("metrics")
def run_metrics(run_id: str) -> None:
    bounded(lambda: display(metrics(Store(data_dir()), run_id)))


@vaccines_app.command("list")
def vaccine_list() -> None:
    bounded(
        lambda: display(
            Store(data_dir()).all(
                "SELECT id,repo,path,constraint_text,status,occurrences,confidence,expires "
                "FROM vaccines ORDER BY expires DESC"
            )
        )
    )


@vaccines_app.command("inspect")
def vaccine_inspect(id: str) -> None:
    bounded(lambda: display(Store(data_dir()).one("SELECT * FROM vaccines WHERE id=?", id)))


def alter_vaccine(id: str, sql: str) -> None:
    def perform() -> None:
        with Store(data_dir()).connect(write=True) as db:
            if db.execute(sql, (id,)).rowcount != 1:
                raise ValueError("unknown vaccine")
        display({"id": id, "updated": True})

    bounded(perform)


@vaccines_app.command("disable")
def vaccine_disable(id: str) -> None:
    alter_vaccine(id, "UPDATE vaccines SET status='disabled' WHERE id=?")


@vaccines_app.command("delete")
def vaccine_delete(id: str) -> None:
    alter_vaccine(id, "DELETE FROM vaccines WHERE id=?")


@quarantine_app.command("list")
def quarantine_list(run_id: str) -> None:
    bounded(
        lambda: display(
            Store(data_dir()).all(
                "SELECT a.actor_id,a.category,a.quarantine FROM attempts a JOIN actors b "
                "ON a.actor_id=b.id WHERE b.run_id=? AND a.quarantine IS NOT NULL",
                run_id,
            )
        )
    )


@quarantine_app.command("inspect")
def quarantine_inspect(actor_id: str) -> None:
    def perform() -> None:
        row = Store(data_dir()).one(
            "SELECT * FROM attempts WHERE actor_id=? AND quarantine IS NOT NULL",
            actor_id,
        )
        if row is None:
            raise ValueError("quarantine entry unavailable")
        display(row)

    bounded(perform)


@app.command()
def clean() -> None:
    """Expire quarantined files for completed, failed and cancelled runs."""

    def perform() -> None:
        store = Store(data_dir())
        items = store.all(
            "SELECT a.actor_id,b.run_id,r.config,b.updated FROM attempts a "
            "JOIN actors b ON a.actor_id=b.id JOIN runs r ON b.run_id=r.id "
            "WHERE a.quarantine IS NOT NULL AND r.status IN ('COMPLETE','FAILED','CANCELLED')",
        )
        removed = 0
        for row in items:
            config = Config.model_validate_json(row["config"])
            if row["updated"] > time.time() - config.quarantine_days * 86400:
                continue
            path = store.root / "quarantine" / row["run_id"] / row["actor_id"]
            if path.is_dir():
                shutil.rmtree(path)
            with store.connect(write=True) as db:
                db.execute(
                    "UPDATE attempts SET quarantine=NULL WHERE actor_id=?", (row["actor_id"],)
                )
            removed += 1
        display({"expired_quarantine_entries": removed})

    bounded(perform)


@app.command()
def benchmark(
    config: ConfigOption = None,
    provider: Annotated[Literal["mock", "codex"], typer.Option("--provider")] = "mock",
    suite: Annotated[Literal["calculator", "retry"], typer.Option("--suite")] = "calculator",
) -> None:
    """Run the offline ablations or a matched real-Codex comparison."""
    from neo.metrics.benchmark import live_codex, synthetic

    if provider == "mock" and suite == "retry":
        raise typer.BadParameter("the retry suite requires --provider codex")
    display(
        async_action(live_codex(config, suite=suite) if provider == "codex" else synthetic(config))
    )
