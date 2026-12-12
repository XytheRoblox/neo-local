"""Compare the stock Codex tool loop with Neo on the matched retry fixtures."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from neo.config import Config, load_config
from neo.memory.database import Store
from neo.metrics.benchmark import live_sample, retry_fixture
from neo.metrics.humaneval import MeteredNeo, detail, summarize
from neo.metrics.retry_fixtures import FIXTURES
from neo.providers.codex import inspect
from neo.providers.codex_meter import EFFORT, MODEL, Meter, Verification, execute, verify_sandbox
from neo.sandbox import docker_runner
from neo.sandbox.worktree import atomic_save
from neo.supervisor.orchestrator import Supervisor


async def grade(module: str, content: str | None, config: Config) -> Verification:
    if content is None:
        return Verification("verification_failed", f"Provide a valid Python file at {module}.py.")
    with tempfile.TemporaryDirectory(prefix="neo-stock-retry-grade-") as scratch:
        path = Path(scratch).resolve()
        (path / f"{module}.py").write_text(content)
        (path / f"test_{module}.py").write_text(FIXTURES[module].tests)
        for argv in config.verification.commands:
            try:
                result = await docker_runner.run(
                    path,
                    argv,
                    config.sandbox,
                    config.verification.timeout,
                    image=config.sandbox.image,
                )
            except TimeoutError:
                return Verification("verification_failed", "Trusted verifier timed out.")
            except ValueError as error:
                return Verification("infrastructure", type(error).__name__)
            if result.code:
                evidence = f"{argv[0]} exit {result.code}\n{result.output}"
                return Verification("verification_failed", evidence[:4000])
    return Verification("verified")


async def evaluate(
    executable: Path,
    module: str,
    arm: str,
    root: Path,
    config: Config,
) -> dict[str, Any]:
    cell = root / module / arm
    saved = cell / "result.json"
    if saved.exists():
        return json.loads(saved.read_bytes())
    case = FIXTURES[module]
    with tempfile.TemporaryDirectory(prefix="neo-stock-retry-") as scratch:
        runtime = Path(scratch).resolve()
        repo, plan = retry_fixture(runtime / "repo", module)
        head = repo.head()
        tree = repo.git("rev-parse", f"{head}^{{tree}}").decode().strip()
        if arm == "stock":

            async def verify(content: str | None) -> Verification:
                return await grade(module, content, config)

            turn = await execute(
                executable,
                f"{case.objective}\n{case.criterion}\n"
                f"Edit {module}.py in place. The external trusted verifier runs after each "
                "completed turn and reports failures if another edit is needed.",
                Meter(cell / "raw-usage.json"),
                stock=True,
                timeout=config.provider.timeout,
                task_timeout=config.max_seconds,
                budget=config.max_tokens,
                initial=case.source,
                filename=f"{module}.py",
                verifier=verify,
                max_attempts=config.max_attempts,
            )
            status = turn.status
            passed = status == "verified"
            first_attempt = passed and len(turn.checks) == 1
            turns = [detail(turn)]
            verification = turn.checks
        else:
            store = Store(runtime / "state")
            provider = MeteredNeo(
                executable,
                cell / "turns.json",
                budget=config.max_tokens,
                timeout=config.provider.timeout,
            )
            run = store.create(repo.path, head, plan, config)
            status = await Supervisor(store, repo, run, provider).execute()
            passed = status == "COMPLETE"
            sample = live_sample(store, run)
            first_attempt = bool(sample["first_attempt_passed"])
            turns = provider.turns
            verification = sample["attempt_details"]
            for entry in store.all("SELECT actor_id,category,evidence FROM attempts"):
                if entry["category"] is not None:
                    atomic_save(
                        cell / "failure-evidence" / f"{entry['actor_id']}.json",
                        json.dumps(entry).encode(),
                    )
    record = {
        "fixture": module,
        "arm": arm,
        "tree": tree,
        "status": status,
        "passed": passed,
        "first_attempt_passed": first_attempt,
        "turns": turns,
        "verification": verification,
    }
    atomic_save(saved, (json.dumps(record, indent=2) + "\n").encode())
    print(module, arm, status, flush=True)
    return record


async def benchmark(config_path: Path, root: Path) -> None:
    config = load_config(config_path)
    model = config.provider.coding_model or config.provider.model
    if config.provider.name != "codex" or model != MODEL or config.apply_verified_patches:
        raise ValueError(f"the matched retry benchmark requires review-only Codex with {MODEL}")
    config.sandbox.image = await docker_runner.check(config.sandbox)
    executable = await inspect()
    await verify_sandbox(executable)
    fixtures = tuple(FIXTURES)
    manifest = {
        "fixtures": fixtures,
        "model": MODEL,
        "effort": EFFORT,
        "service_tier": "default",
        "config": config.model_dump(),
        "scoring": "verified candidate within shared budgets",
    }
    normalized = json.loads(json.dumps(manifest))
    path = root / "manifest.json"
    if path.is_file() and json.loads(path.read_bytes()) != normalized:
        raise ValueError("result directory contains an incompatible manifest")
    atomic_save(path, (json.dumps(manifest, indent=2) + "\n").encode())

    async def pair(index: int, module: str) -> list[dict[str, Any]]:
        order = ("stock", "neo") if index % 2 == 0 else ("neo", "stock")
        results = [await evaluate(executable, module, arm, root, config) for arm in order]
        if results[0]["tree"] != results[1]["tree"]:
            raise ValueError(f"benchmark fixtures differ for {module}")
        return results

    pairs = await asyncio.gather(*(pair(i, module) for i, module in enumerate(fixtures)))
    records = [record for pair_records in pairs for record in pair_records]
    results = {}
    for arm in ("stock", "neo"):
        samples = [record for record in records if record["arm"] == arm]
        summary = summarize(samples)
        summary.update(
            first_attempt_passes=sum(record["first_attempt_passed"] for record in samples),
            uncached_input_plus_output_tokens=summary["total_tokens"]
            - summary["cachedInputTokens"],
            verifier_attempts=sum(len(record["verification"]) for record in samples),
        )
        results[arm] = summary
    report = {**manifest, "results": results, "cases": records}
    atomic_save(root / "report.json", (json.dumps(report, indent=2) + "\n").encode())
    print(json.dumps(results, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    asyncio.run(benchmark(arguments.config, arguments.output.resolve()))


if __name__ == "__main__":
    main()
