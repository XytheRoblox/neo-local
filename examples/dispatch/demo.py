"""Run a multi-file dispatch repair with hidden unit and end-to-end tests."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from neo.config import Config, load_config
from neo.memory.database import Store
from neo.metrics.fixtures import git_seed
from neo.metrics.reporting import metrics
from neo.metrics.retry_fixtures import FIXTURES
from neo.providers.codex import CodexProvider
from neo.sandbox.docker_runner import check, run
from neo.sandbox.worktree import Repository, atomic_save
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor

WRITABLE = ["queue_rules.py", "inventory_labels.py"]
LABEL_CRITERIA = [
    (
        "Fold Latin accents to ASCII and lowercase. Run separators such as spaces and "
        "underscores together into single hyphens. Map plus to the word plus and ampersand "
        "to the word and. A colon separates namespaces with a dot."
    ),
    (
        "Canonical keys are at most MAX_KEY_LENGTH characters. Strip trailing separators "
        "after clipping and raise ValueError for labels without any usable alphanumeric text."
    ),
    "Keep the code Ruff-clean, including import order.",
]
RECORDING_QUEUE_RULES = '''def select_queue(destination: str, rules: list[tuple[str, str]]) -> str | None:
    """Return the selected queue or None."""
    destination = destination.strip().casefold()
    exact = None
    prefix_queue = None
    prefix_length = -1
    for pattern, queue in rules:
        pattern = pattern.strip().casefold()
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if destination.startswith(prefix) and len(prefix) >= prefix_length:
                prefix_queue = queue
                prefix_length = len(prefix)
        elif destination == pattern and exact is None:
            exact = queue
    return exact if exact is not None else prefix_queue
'''
DISPATCH = """from inventory_labels import inventory_key
from queue_rules import select_queue


def route_batch(
    items: list[tuple[str, str]], rules: list[tuple[str, str]]
) -> list[tuple[str, str | None]]:
    return [(inventory_key(label), select_queue(destination, rules)) for label, destination in items]
"""
INTEGRATION = """import pytest

from dispatch import route_batch


def test_routes_batch_with_exact_prefix_and_fallback_precedence():
    rules = [
        ("us*", "domestic"),
        (" us-west* ", "west-old"),
        ("*", "fallback"),
        ("US-WEST*", "west"),
        ("us-west-1", "priority"),
    ]
    items = [
        ("Decor:Crème Brûlée", " US-WEST-1 "),
        ("Salt+Pepper & Oil", "us-west-9"),
        ("Desk__Lamp", "eu-north"),
    ]
    assert route_batch(items, rules) == [
        ("decor.creme-brulee", "priority"),
        ("salt-plus-pepper-and-oil", "west"),
        ("desk-lamp", "fallback"),
    ]


def test_preserves_order_and_duplicate_labels():
    items = [("Desk__Lamp", "b"), ("Desk Lamp", "a")]
    assert route_batch(items, [("a", "first"), ("b", "second")]) == [
        ("desk-lamp", "second"),
        ("desk-lamp", "first"),
    ]


def test_unrouted_item_keeps_its_canonical_key():
    assert route_batch([("Office:Desk", "eu-west")], [("eu", "exact")]) == [
        ("office.desk", None),
    ]


def test_punctuation_only_label_is_rejected_in_batch():
    with pytest.raises(ValueError):
        route_batch([("Valid", "eu"), ("!!!", "eu")], [("*", "fallback")])
"""

PROGRESS = {
    "RUNNING": "Requesting a patch from Codex",
    "VERIFYING": "Checking patch scope and running trusted Docker checks",
    "QUARANTINED": "Quarantined the failed proposal",
    "VERIFIED": "Candidate passed. Running integration verification",
    "MERGED": "Accepted the verified patch",
}


class DispatchRecordingSupervisor(Supervisor):
    def task_for_attempt(self, task: Task, number: int) -> Task:
        if number != 1:
            return task
        return task.model_copy(
            update={
                "objective": "Repair inventory label normalization and preserve its public API.",
                "criteria": LABEL_CRITERIA,
                "writes": ["inventory_labels.py"],
            }
        )


async def run_with_progress(worker: Supervisor, store: Store, run_id: str) -> str:
    pending = asyncio.create_task(worker.execute())
    after = 0
    try:
        while True:
            await asyncio.wait({pending}, timeout=0.25)
            for event in store.all(
                "SELECT id,kind,data FROM events WHERE run_id=? AND id>? ORDER BY id",
                run_id,
                after,
            ):
                after = event["id"]
                payload = json.loads(event["data"])
                if event["kind"] == "actor_state" and payload["state"] in PROGRESS:
                    print(
                        f"  Attempt {payload['attempt']} · {PROGRESS[payload['state']]}",
                        flush=True,
                    )
                elif event["kind"] == "attempt_rejected":
                    print(f"  Failure category · {payload['category']}", flush=True)
                    for test in payload.get("failed_tests", []):
                        print(f"  Failed test · {test}", flush=True)
                    if payload["retry"]:
                        print(f"  Attempt {payload['attempt']} · Preparing a retry", flush=True)
                elif event["kind"] == "context_built" and payload.get("attempt", 1) > 1:
                    for hint in payload.get("constraints", []):
                        print(
                            f"  Retry prompt hint · {hint['path']}\n"
                            f"    {hint['constraint']}",
                            flush=True,
                        )
            if pending.done():
                return pending.result()
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def demo(output: Path, *, staged: bool = True) -> str:
    settings = load_config(Path("benchmarks/retry.toml")).model_dump()
    settings["apply_verified_patches"] = True
    config = Config.model_validate(settings)
    config.sandbox.image = await check(config.sandbox)
    output.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="dispatch-demo-", dir=output.resolve()))
    files = {"dispatch.py": DISPATCH, "test_dispatch.py": INTEGRATION}
    for name in ("queue_rules", "inventory_labels"):
        files[f"{name}.py"] = FIXTURES[name].source
        files[f"test_{name}.py"] = FIXTURES[name].tests
    if staged:
        files["queue_rules.py"] = RECORDING_QUEUE_RULES
    git_seed(root / "dispatch", files)
    repo = Repository(root / "dispatch")
    original = repo.head()
    routing_criteria = [
        "Trim and casefold destinations and rule patterns. Exact matches beat prefix rules.",
        (
            "A trailing star marks a prefix. Longest prefix wins and the last tie wins. "
            "A bare star is the catch-all. Return None if no rule matches."
        ),
    ]
    if staged:
        routing_criteria.append("When exact rules match the same destination, the last one wins.")
    task = Task(
        id="repair-dispatch",
        objective=(
            "Repair dispatch routing and inventory keys in both writable modules. "
            "Preserve their function signatures and dispatch.py."
        ),
        criteria=[*routing_criteria, *LABEL_CRITERIA],
        writes=WRITABLE,
        reads=["dispatch.py"],
    )
    store = Store(root / "state")
    run_id = store.create(repo.path, original, Plan(tasks=[task]), config)
    print("Neo dispatch demo · Real Codex inference", flush=True)
    if staged:
        print("Staged demo · First patch can edit inventory_labels.py only", flush=True)
        print("Retry scope · queue_rules.py and inventory_labels.py", flush=True)
    else:
        print("Writable files · queue_rules.py and inventory_labels.py", flush=True)
    print("Verification · 12 hidden unit tests and 4 hidden end-to-end tests", flush=True)
    print(f"Run {run_id}", flush=True)
    worker_type = DispatchRecordingSupervisor if staged else Supervisor
    status = await run_with_progress(
        worker_type(store, repo, run_id, CodexProvider(config.provider)), store, run_id
    )
    report = {**metrics(store, run_id), "staged": staged}
    if status == "COMPLETE":
        assert repo.head() != original and repo.clean()
        assert repo.changed(original, repo.head()) == set(WRITABLE)
        with repo.isolated(root / "final-check", repo.head()) as source:
            result = await run(
                source,
                config.verification.commands[0],
                config.sandbox,
                config.verification.timeout,
                image=config.sandbox.image,
            )
        if result.code:
            raise RuntimeError(result.output)
        print(result.output.strip(), flush=True)
        report["published_check"] = result.output.strip()
    path = root / "demo-results.json"
    atomic_save(path, (json.dumps(report, indent=2) + "\n").encode())
    for usage in report["usage"]:
        print(
            f"{usage['calls']} Codex call(s) · {usage['total_tokens']:,} tokens · {usage['basis']}",
            flush=True,
        )
    print(f"{status} · {path}", flush=True)
    return status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data"))
    parser.add_argument(
        "--open-ended", action="store_true", help="Allow both files to be edited on attempt one."
    )
    args = parser.parse_args()
    if asyncio.run(demo(args.output, staged=not args.open_ended)) != "COMPLETE":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
