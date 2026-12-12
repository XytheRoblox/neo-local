"""Reproducible same-fixture comparison across the five mock ablations."""

from __future__ import annotations

import statistics
import tempfile
from pathlib import Path
from typing import Any

from neo.config import Config, load_config
from neo.memory.database import Store
from neo.metrics.fixtures import BROKEN, FIRST, GOOD, git_seed, proposal, tests_for
from neo.metrics.reporting import metrics
from neo.providers.mock import MockProvider
from neo.sandbox.worktree import Repository
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor, Variant

VARIANTS: tuple[Variant, ...] = ("baseline", "reset", "minimal", "vaccines", "full")


def percentile(values: list[int], p: float) -> int:
    ordered = sorted(values)
    return ordered[max(0, int((len(ordered) - 1) * p + 0.5))]


async def synthetic(config_path: Path | None = None) -> list[dict[str, Any]]:
    raw = load_config(config_path).model_dump()
    raw["apply_verified_patches"] = False
    raw["provider"]["name"] = "mock"
    config = Config.model_validate(raw)
    results = []
    with tempfile.TemporaryDirectory(prefix="neo-benchmark-") as directory:
        root = Path(directory).resolve()
        for variant in VARIANTS:
            samples = []
            store = Store(root / variant / "state")
            # One retrying task and one first-pass task, each seeded at a fresh Git revision.
            for module, edits in (("calculator", [FIRST, GOOD]), ("arithmetic", [GOOD])):
                repo_path = root / variant / module
                git_seed(
                    repo_path,
                    {
                        f"{module}.py": BROKEN,
                        f"test_{module}.py": tests_for(module),
                        "unrelated.py": "# deliberately unrelated source\n" * 50,
                    },
                )
                repo = Repository(repo_path)
                path = f"{module}.py"
                task = Task(
                    id="main",
                    objective="Implement safe division and preserve arithmetic",
                    criteria=["Zero denominator raises ValueError"],
                    writes=[path],
                )
                spec = Plan(tasks=[task])
                run = store.create(repo.path, repo.head(), spec, config)
                mock = MockProvider({"main": [proposal(path, content) for content in edits]})
                await Supervisor(store, repo, run, mock, variant=variant).execute()
                samples.append(metrics(store, run))
            estimates = [sum(row["total_tokens"] for row in sample["usage"]) for sample in samples]
            solved = sum(sample["status"] == "COMPLETE" for sample in samples)
            attempts = sum(row["count"] for sample in samples for row in sample["attempts"])
            repeated = sum(
                row["count"]
                for sample in samples
                for row in sample["attempts"]
                if row["category"] == "repeated_patch"
            )
            results.append(
                {
                    "variant": variant,
                    "provider": "mock",
                    "cache": "cold per fixture",
                    "solved": solved,
                    "tasks": len(samples),
                    "pass_rate": solved / len(samples),
                    "token_basis": "utf8_byte_estimate",
                    "total": sum(estimates),
                    "per_solved_task": sum(estimates) / solved if solved else None,
                    "median": statistics.median(estimates),
                    "p95": percentile(estimates, 0.95),
                    "attempts": attempts,
                    "repeated_failure_rate": repeated / attempts if attempts else 0,
                    "seconds": round(sum(sample["elapsed_seconds"] for sample in samples), 3),
                    "cost_per_solved_task": None,
                }
            )
    return results
