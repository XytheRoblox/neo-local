"""Paired HumanEval scoring with stock Codex and Neo's verified patch loop."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import random
import tempfile
import time
from pathlib import Path
from typing import Any

from neo.config import Config
from neo.memory.database import Store
from neo.metrics.fixtures import git_seed
from neo.providers.base import ProviderError, Request, Response
from neo.providers.codex import inspect
from neo.providers.codex_meter import (
    EFFORT,
    MODEL,
    TOKEN_FIELDS,
    CallObserver,
    Meter,
    MeteredTurn,
    execute,
    verify_sandbox,
)
from neo.sandbox import docker_runner
from neo.sandbox.worktree import Repository, atomic_save
from neo.schemas import Plan, Task, Usage
from neo.supervisor.orchestrator import Supervisor

DATASET_COMMIT = "b9453e8f1865df0a0057a1383767caa400acfbcf"
DATASET_SHA256 = "b796127e635a67f93fb35c04f4cb03cf06f38c8072ee7cee8833d7bee06979ef"
SAMPLE_SEED = 42
TASK_BUDGET = 200_000
TASK_SECONDS = 600
TURN_SECONDS = 150
GRADE = ["python", "-I", "-B", "test_humaneval.py"]


def grader(problem: dict[str, str]) -> str:
    suffix = "\n" + problem["test"] + "\ncheck(" + problem["entry_point"] + ")\n"
    return (
        "from pathlib import Path\n"
        "path = Path(__file__).with_name('solution.py')\n"
        f"source = path.read_text() + {suffix!r}\n"
        "exec(compile(source, 'solution.py', 'exec'), {})\n"
    )


def detail(turn: MeteredTurn) -> dict[str, Any]:
    return {
        "status": turn.status,
        "calls": list(turn.meter.responses.values()),
        "thread_total": turn.meter.cumulative,
        "reconciled": turn.status
        in {"completed", "token_budget", "verified", "verification_failed"}
        and turn.meter.reconciled(),
        "errors": turn.meter.errors,
    }


class MeteredNeo:
    def __init__(
        self,
        executable: Path,
        checkpoint: Path,
        *,
        budget: int = TASK_BUDGET,
        timeout: float = TURN_SECONDS - 5,
        on_call: CallObserver | None = None,
    ):
        self.executable = executable
        self.checkpoint = checkpoint
        self.budget = budget
        self.timeout = timeout
        self.on_call = on_call
        self.turns: list[dict[str, Any]] = []
        self.replayed: Response | None = None

    async def complete(self, request: Request) -> Response:
        if self.replayed is not None:
            response, self.replayed = self.replayed, None
            return response
        # Prior requests have already paid their measured usage.
        spent = sum(
            call["inputTokens"] + call["outputTokens"]
            for turn in self.turns
            for call in turn["calls"]
            if call is not None
        )
        prior_calls = sum(len(turn["calls"]) for turn in self.turns)

        def observe_call(ordinal: int, usage: dict[str, int] | None) -> None:
            if self.on_call is not None:
                self.on_call(prior_calls + ordinal, usage)

        meter = Meter(
            self.checkpoint.with_name(f"turn-{len(self.turns) + 1}-usage.json"),
            on_call=observe_call if self.on_call is not None else None,
        )
        turn = await execute(
            self.executable,
            request.prompt,
            meter,
            stock=False,
            timeout=self.timeout,
            budget=self.budget - spent,
        )
        self.turns.append(detail(turn))
        atomic_save(self.checkpoint, json.dumps(self.turns).encode())
        if not meter.reconciled():
            raise ProviderError("Codex token ledger incomplete")
        if turn.status not in {"completed", "token_budget"}:
            raise ProviderError(f"Codex benchmark turn ended with {turn.status}")
        usage = meter.usage()
        return Response(
            turn.message,
            Usage(
                input=usage["inputTokens"],
                cached=usage["cachedInputTokens"],
                output=usage["outputTokens"],
                estimated=False,
            ),
        )


async def grade_solution(
    problem: dict[str, str],
    content: str,
    config: Config,
) -> tuple[str, str | None]:
    with tempfile.TemporaryDirectory(prefix="neo-humaneval-grader-") as scratch:
        directory = Path(scratch).resolve()
        (directory / "solution.py").write_text(content)
        (directory / "test_humaneval.py").write_text(grader(problem))
        try:
            result = await docker_runner.run(
                directory,
                GRADE,
                config.sandbox,
                config.verification.timeout,
                image=config.sandbox.image,
            )
        except (TimeoutError, ValueError) as exc:
            return "grader_error", type(exc).__name__
        return ("COMPLETE" if result.code == 0 else "test_failed"), None


async def run_neo(
    problem: dict[str, str],
    provider: MeteredNeo,
    config: Config,
    patch: bytes | None = None,
) -> str:
    with tempfile.TemporaryDirectory(prefix="neo-humaneval-verify-") as scratch:
        runtime = Path(scratch).resolve()
        path = runtime / "repo"
        git_seed(path, {"solution.py": problem["prompt"], "test_humaneval.py": grader(problem)})
        repo = Repository(path)
        store = Store(runtime / "state")
        if patch is not None:
            repo.git("apply", "--include=solution.py", "-", data=patch)
            solution = (path / "solution.py").read_text()
            repo.git("restore", "--", "solution.py")
            calls = provider.turns[0]["calls"]
            provider.replayed = Response(
                json.dumps({"edits": [{"path": "solution.py", "content": solution}]}),
                Usage(
                    input=sum(call["inputTokens"] for call in calls),
                    output=sum(call["outputTokens"] for call in calls),
                    cached=sum(call["cachedInputTokens"] for call in calls),
                    estimated=False,
                ),
            )
        task = Task(
            id="main",
            objective=f"Complete the HumanEval implementation of {problem['entry_point']} in solution.py.",
            criteria=["Follow the existing docstring and preserve the public function."],
            writes=["solution.py"],
        )
        run = store.create(repo.path, repo.head(), Plan(tasks=[task]), config)
        return await Supervisor(store, repo, run, provider).execute()


async def recover_grading(
    record: dict[str, Any],
    executable: Path,
    problem: dict[str, str],
    cell: Path,
    config: Config,
    *,
    stock: bool,
) -> dict[str, Any]:
    if stock and record["status"] == "grader_error" and record["error"] == "SandboxError":
        content = (cell / "verification" / "solution.py").read_text()
        outcome, error = await grade_solution(problem, content, config)
        return {
            **record,
            "status": outcome,
            "passed": outcome == "COMPLETE",
            "error": error,
            "grading_recovered": True,
        }
    if stock or record["status"] != "FAILED" or len(record["turns"]) != 1:
        return record
    patches = list((cell / "neo-state" / "quarantine").glob("*/*/candidate.patch"))
    if len(patches) != 1 or not record["turns"][0]["reconciled"]:
        return record
    evidence = json.loads(patches[0].with_name("evidence.json").read_bytes())
    if (
        evidence["category"] != "infrastructure"
        or evidence["evidence"] != "Docker could not create the verifier"
    ):
        return record
    provider = MeteredNeo(executable, cell / "turns.json")
    provider.turns.extend(record["turns"])
    outcome = await run_neo(problem, provider, config, patches[0].read_bytes())
    return {
        **record,
        "status": outcome,
        "passed": outcome == "COMPLETE",
        "turns": provider.turns,
        "grading_recovered": True,
    }


async def evaluate(
    executable: Path,
    problem: dict[str, str],
    cell: Path,
    config: Config,
    *,
    stock: bool,
    recover: bool = False,
    progress: bool = False,
) -> dict[str, Any]:
    saved = cell / "result.json"
    if saved.is_file():
        previous = json.loads(saved.read_bytes())
        if not recover or previous.get("grading_recovered"):
            return previous
        updated = await recover_grading(previous, executable, problem, cell, config, stock=stock)
        if updated is not previous:
            atomic_save(cell / "result-before-grading-recovery.json", saved.read_bytes())
            atomic_save(saved, (json.dumps(updated, indent=2) + "\n").encode())
            print(problem["task_id"], updated["arm"], updated["status"], "regraded", flush=True)
        return updated
    if recover:
        raise ValueError("grading recovery requires completed inference for every case")
    cell.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    objective = f"Complete the HumanEval implementation of {problem['entry_point']} in solution.py."
    label = "Stock Codex" if stock else "Neo"

    def log_call(ordinal: int, usage: dict[str, int] | None) -> None:
        if usage is None:
            print(f"  {label} call {ordinal} reported no usage", flush=True)
            return
        total = usage["inputTokens"] + usage["outputTokens"]
        print(
            f"  {label} call {ordinal}   {total:>7,} tokens   "
            f"{usage['cachedInputTokens']:>6,} cached input",
            flush=True,
        )

    observer = log_call if progress else None
    if progress:
        print(f"\n{problem['task_id']} · {label} · {problem['entry_point']}", flush=True)
    error = None
    if stock:
        turn = await execute(
            executable,
            objective + " Follow the existing docstring and preserve the public function.",
            Meter(cell / "turn-1-usage.json", on_call=observer),
            stock=True,
            timeout=TURN_SECONDS,
            budget=TASK_BUDGET,
            initial=problem["prompt"],
        )
        turns = [detail(turn)]
        atomic_save(cell / "turns.json", json.dumps(turns).encode())
        outcome = turn.status
        passed = False
        if outcome == "completed" and turn.meter.reconciled() and turn.solution is not None:
            atomic_save(cell / "candidate.py", turn.solution.encode())
            if progress:
                print("  Running the hidden tests in Docker", flush=True)
            outcome, error = await grade_solution(problem, turn.solution, config)
            passed = outcome == "COMPLETE"
    else:
        provider = MeteredNeo(executable, cell / "turns.json", on_call=observer)
        outcome = await run_neo(problem, provider, config)
        passed = outcome == "COMPLETE"
        turns = provider.turns
    record = {
        "task": problem["task_id"],
        "arm": "stock" if stock else "neo",
        "status": outcome,
        "passed": passed,
        "turns": turns,
        "error": error,
        "seconds": round(time.monotonic() - started, 3),
    }
    atomic_save(saved, (json.dumps(record, indent=2) + "\n").encode())
    if progress:
        summary = "Hidden tests PASS" if passed else f"Run status {outcome}"
        print(f"  {summary}", flush=True)
    else:
        print(problem["task_id"], record["arm"], outcome, flush=True)
    return record


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    turns = [turn for record in records for turn in record["turns"]]
    cases_with_complete_metering = sum(
        bool(record["turns"]) and all(turn["reconciled"] for turn in record["turns"])
        for record in records
    )
    calls = [call for turn in turns for call in turn["calls"]]
    totals = {
        field: sum(call[field] for call in calls if call is not None) for field in TOKEN_FIELDS
    }
    count = len(records)
    passes = sum(record["passed"] for record in records)
    return {
        "tasks": count,
        "passed": passes,
        "pass_rate": passes / count,
        "upstream_completions": len(calls),
        "completions_without_usage": sum(call is None for call in calls),
        "cases_with_complete_metering": cases_with_complete_metering,
        "turns": len(turns),
        **totals,
        "total_tokens": totals["inputTokens"] + totals["outputTokens"],
    }


async def benchmark(
    dataset: Path,
    root: Path,
    limit: int,
    jobs: int,
    *,
    recover: bool = False,
    progress: bool = False,
) -> None:
    raw = dataset.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DATASET_SHA256:
        raise ValueError("HumanEval dataset checksum mismatch")
    ordered = sorted(
        (json.loads(line) for line in gzip.decompress(raw).splitlines()),
        key=lambda entry: int(entry["task_id"].split("/")[-1]),
    )
    problems = random.Random(SAMPLE_SEED).sample(ordered, 36)[:limit]
    config = Config.model_validate(
        {
            "max_tokens": TASK_BUDGET,
            "max_seconds": TASK_SECONDS,
            "max_attempts": 4,
            "provider": {
                "name": "codex",
                "model": MODEL,
                "timeout": TURN_SECONDS,
                "transport_retries": 0,
            },
            "verification": {"commands": [GRADE], "timeout": 15},
        }
    )
    config.sandbox.image = await docker_runner.check(config.sandbox)
    executable = await inspect()
    await verify_sandbox(executable)
    manifest = {
        "dataset_commit": DATASET_COMMIT,
        "dataset_sha256": DATASET_SHA256,
        "sample_seed": SAMPLE_SEED,
        "problem_ids": [problem["task_id"] for problem in problems],
        "model": MODEL,
        "effort": EFFORT,
        "service_tier": "default",
        "task_token_limit": TASK_BUDGET,
        "task_seconds": TASK_SECONDS,
        "turn_seconds": TURN_SECONDS,
        "neo_attempt_limit": config.max_attempts,
        "image": config.sandbox.image,
        "grader": GRADE,
    }
    manifest_file = root / "manifest.json"
    if manifest_file.is_file() and json.loads(manifest_file.read_bytes()) != manifest:
        raise ValueError("benchmark directory contains a different manifest")
    atomic_save(manifest_file, (json.dumps(manifest, indent=2) + "\n").encode())
    if progress:
        print(
            f"Live paired run · {len(problems)} HumanEval task(s) · {MODEL} ({EFFORT})", flush=True
        )
        print("Same hidden tests in Docker · Cached input is included in total", flush=True)
    semaphore = asyncio.Semaphore(jobs)

    async def pair(index: int, problem: dict[str, str]) -> list[dict[str, Any]]:
        results = []
        async with semaphore:
            order = (True, False) if index % 2 == 0 else (False, True)
            for stock in order:
                cell = root / problem["task_id"].replace("/", "-") / ("stock" if stock else "neo")
                results.append(
                    await evaluate(
                        executable,
                        problem,
                        cell,
                        config,
                        stock=stock,
                        recover=recover,
                        progress=progress,
                    )
                )
        return results

    groups = await asyncio.gather(*(pair(index, problem) for index, problem in enumerate(problems)))
    records = [record for pair_records in groups for record in pair_records]
    arms = {arm: summarize([r for r in records if r["arm"] == arm]) for arm in ("stock", "neo")}
    denominator = arms["stock"]["total_tokens"]
    report = {
        **manifest,
        "results": arms,
        "cases": records,
        "relative_token_change": (arms["neo"]["total_tokens"] / denominator - 1)
        if denominator
        and all(item["cases_with_complete_metering"] == limit for item in arms.values())
        else None,
    }
    atomic_save(root / "report.json", (json.dumps(report, indent=2) + "\n").encode())
    if progress:
        print(f"\n{'Arm':<13}{'Passed':>8}{'Calls':>8}{'Total tokens':>15}{'Uncached + out':>17}")
        for arm, label in (("stock", "Stock Codex"), ("neo", "Neo")):
            item = arms[arm]
            passed = f"{item['passed']}/{item['tasks']}"
            uncached = item["total_tokens"] - item["cachedInputTokens"]
            print(
                f"{label:<13}{passed:>8}{item['upstream_completions']:>8}"
                f"{item['total_tokens']:>15,}{uncached:>17,}"
            )
        if report["relative_token_change"] is not None:
            print(f"\nNeo total-token change   {report['relative_token_change']:+.1%}")
        else:
            print("\nToken comparison incomplete. See the per-call report.")
    else:
        print(json.dumps(arms, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, choices=range(1, 37), default=36)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=6)
    parser.add_argument("--recover-grading", action="store_true")
    parser.add_argument("--progress", action="store_true", help="Show live model calls and scores")
    args = parser.parse_args()
    asyncio.run(
        benchmark(
            args.dataset,
            args.output.resolve(),
            args.limit,
            args.jobs,
            recover=args.recover_grading,
            progress=args.progress,
        )
    )


if __name__ == "__main__":
    main()
