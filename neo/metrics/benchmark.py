"""Same-fixture mock ablations and a paired Codex comparison."""

from __future__ import annotations

import statistics
import tempfile
from pathlib import Path
from typing import Any

from neo.config import Config, load_config
from neo.memory.database import Store
from neo.metrics.fixtures import BROKEN, FIRST, GOOD, git_seed, proposal, tests_for
from neo.metrics.reporting import metrics
from neo.providers.codex import CodexProvider
from neo.providers.mock import MockProvider
from neo.sandbox.docker_runner import check
from neo.sandbox.worktree import Repository
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor, Variant

VARIANTS: tuple[Variant, ...] = ("baseline", "reset", "minimal", "vaccines", "full")
FIXTURES = ("calculator", "arithmetic")


def percentile(values: list[int], p: float) -> int:
    ordered = sorted(values)
    return ordered[max(0, int((len(ordered) - 1) * p + 0.5))]


def fixture(path: Path, module: str) -> tuple[Repository, Plan]:
    source = f"{module}.py"
    git_seed(
        path,
        {
            source: BROKEN,
            f"test_{module}.py": tests_for(module),
            "unrelated.py": "# deliberately unrelated source\n" * 50,
        },
    )
    task = Task(
        id="main",
        objective="Implement safe division and preserve arithmetic",
        criteria=["Zero denominator raises ValueError"],
        writes=[source],
    )
    return Repository(path), Plan(tasks=[task])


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
            for module, edits in zip(FIXTURES, ([FIRST, GOOD], [GOOD]), strict=True):
                repo, spec = fixture(root / variant / module, module)
                path = f"{module}.py"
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


def summarize_live(samples: list[dict[str, Any]]) -> dict[str, Any]:
    solved = sum(sample["status"] == "COMPLETE" for sample in samples)
    usage = [item for sample in samples for item in sample["usage"]]
    measured = [item for item in usage if item["basis"] == "provider_reported"]
    measured_calls = sum(item["calls"] for item in measured)
    incomplete_calls = sum(item["calls"] for item in usage) - measured_calls
    counts = {
        token: sum(item[token] for item in measured)
        for token in ("input_tokens", "output_tokens", "cached_tokens", "total_tokens")
    }
    return {
        "solved": solved,
        "tasks": len(samples),
        "pass_rate": solved / len(samples),
        **counts,
        "measured_calls": measured_calls,
        "unreported_calls": incomplete_calls,
        "tokens_per_solved_task": counts["total_tokens"] / solved
        if solved and not incomplete_calls
        else None,
    }


async def live_codex(config_path: Path | None = None) -> dict[str, Any]:
    raw = load_config(config_path).model_dump()
    raw["apply_verified_patches"] = False
    raw["provider"]["name"] = "codex"
    config = Config.model_validate(raw)
    model = config.provider.coding_model or config.provider.model
    if model == "auto":
        raise ValueError("configure an explicit Codex model for the benchmark")
    image = await check(config.sandbox)
    config.sandbox.image = image
    orders: tuple[tuple[Variant, Variant], ...] = (("baseline", "full"), ("full", "baseline"))
    samples: dict[Variant, list[dict[str, Any]]] = {"baseline": [], "full": []}
    trees: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="neo-codex-benchmark-") as directory:
        root = Path(directory).resolve()
        for module, order in zip(FIXTURES, orders, strict=True):
            for variant in order:
                cell = root / module / variant
                repo, spec = fixture(cell / "repo", module)
                head = repo.head()
                tree = repo.git("rev-parse", f"{head}^{{tree}}").decode().strip()
                if trees.setdefault(module, tree) != tree:
                    raise ValueError(f"benchmark inputs differ for {module}")
                store = Store(cell / "state")
                run = store.create(repo.path, head, spec, config)
                await Supervisor(
                    store, repo, run, CodexProvider(config.provider), variant=variant
                ).execute()
                samples[variant].append({"fixture": module, "tree": tree, **metrics(store, run)})
    return {
        "provider": "codex",
        "model": model,
        "cache": "fresh local state per run; provider cache measured separately",
        "verification_image": image,
        "verification_commands": config.verification.commands,
        "budgets": {
            "max_attempts": config.max_attempts,
            "max_run_attempts": config.max_run_attempts,
            "max_tokens": config.max_tokens,
            "max_seconds": config.max_seconds,
            "context_input_limit": config.context.input_tokens,
            "output_reservation": config.provider.max_output_tokens,
            "provider_timeout": config.provider.timeout,
            "transport_retries": config.provider.transport_retries,
            "verification_timeout": config.verification.timeout,
        },
        "sequence": [
            {"fixture": module, "variants": order}
            for module, order in zip(FIXTURES, orders, strict=True)
        ],
        "results": [
            {"variant": variant, **summarize_live(runs), "runs": runs}
            for variant, runs in samples.items()
        ],
    }
