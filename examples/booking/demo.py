"""Run a fresh, open-ended booking-window repair with real Codex."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from examples.progress import run_with_progress
from neo.config import load_config
from neo.memory.database import Store
from neo.metrics.fixtures import git_seed
from neo.metrics.reporting import metrics
from neo.providers.codex import CodexProvider
from neo.sandbox.docker_runner import check
from neo.sandbox.worktree import Repository, atomic_save
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor

SOURCE = '''def free_windows(
    window: tuple[int, int], bookings: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return the free time inside the requested window."""
    return [] if bookings else [window]
'''

TESTS = '''import pytest

from booking import free_windows


def test_empty_calendar():
    assert free_windows((0, 60), []) == [(0, 60)]


def test_unsorted_overlaps_and_nested_bookings():
    bookings = [(35, 45), (5, 15), (7, 8), (12, 20)]
    assert free_windows((0, 60), bookings) == [(0, 5), (20, 35), (45, 60)]
    assert bookings == [(35, 45), (5, 15), (7, 8), (12, 20)]


def test_adjacent_bookings_leave_no_gap():
    assert free_windows((0, 60), [(20, 40), (0, 20)]) == [(40, 60)]


def test_bookings_clip_to_window():
    assert free_windows((10, 50), [(5, 15), (40, 60), (70, 80)]) == [(15, 40)]


def test_entire_window_booked():
    assert free_windows((10, 50), [(0, 60)]) == []


def test_zero_length_intervals():
    assert free_windows((5, 5), []) == []
    assert free_windows((0, 60), [(25, 25)]) == [(0, 60)]


def test_reversed_window_is_invalid():
    with pytest.raises(ValueError):
        free_windows((60, 0), [])


def test_reversed_booking_is_invalid_even_outside_window():
    with pytest.raises(ValueError):
        free_windows((0, 60), [(90, 80)])
'''


async def demo() -> str:
    config = load_config(Path("benchmarks/retry.toml"))
    config.apply_verified_patches = True
    config.sandbox.image = await check(config.sandbox)
    output = Path("data").resolve()
    output.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="booking-demo-", dir=output))
    git_seed(root / "booking", {"booking.py": SOURCE, "test_booking.py": TESTS})
    repo = Repository(root / "booking")
    task = Task(
        id="booking-availability",
        objective="Find the free time in a requested booking window without changing the API.",
        criteria=[
            "Return sorted, nonempty half-open gaps in the window after removing booked time.",
            "Bookings can be unsorted, nested, overlapping, adjacent, or outside the window.",
            "Ignore zero-length intervals. Raise ValueError for any interval with end before start.",
            "Preserve caller inputs and pass Ruff.",
        ],
        writes=["booking.py"],
    )
    store = Store(root / "state")
    run_id = store.create(repo.path, repo.head(), Plan(tasks=[task]), config)
    print("Fresh task · Repair room booking availability", flush=True)
    print("Writable file · booking.py", flush=True)
    print("Verification · 8 hidden tests and Ruff in Docker", flush=True)
    print(f"Run {run_id}", flush=True)
    supervisor = Supervisor(store, repo, run_id, CodexProvider(config.provider))
    status = await run_with_progress(supervisor, store, run_id)
    report = metrics(store, run_id)
    path = root / "demo-results.json"
    atomic_save(path, (json.dumps(report, indent=2) + "\n").encode())
    for usage in report["usage"]:
        print(
            f"{usage['calls']} Codex call(s) · {usage['total_tokens']:,} tokens · {usage['basis']}",
            flush=True,
        )
    print(f"{status} · {path}", flush=True)
    return status


if __name__ == "__main__" and asyncio.run(demo()) != "COMPLETE":
    raise SystemExit(1)
