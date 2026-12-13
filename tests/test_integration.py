from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from examples.dispatch.demo import RECORDING_QUEUE_RULES, DispatchRecordingSupervisor
from examples.progress import run_with_progress
from neo.config import Config
from neo.memory.database import Store
from neo.metrics.fixtures import BROKEN, FIRST, GOOD, git_seed, proposal
from neo.metrics.fixtures import tests_for as calculator_tests
from neo.metrics.retry_fixtures import FIXTURES
from neo.providers.mock import MockProvider
from neo.sandbox.worktree import Repository
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor


def setup(
    tmp_path: Path,
    config: Config,
    script: dict,
    *,
    files: dict[str, str] | None = None,
    tasks: list[Task] | None = None,
    worker_type: type[Supervisor] = Supervisor,
):
    path = tmp_path / "repo"
    git_seed(
        path,
        files or {"calculator.py": BROKEN, "test_calculator.py": calculator_tests("calculator")},
    )
    repo = Repository(path)
    store = Store(tmp_path / "state")
    spec = Plan(
        tasks=tasks
        or [
            Task(
                id="main",
                objective="Fix division",
                criteria=["Pass tests"],
                writes=["calculator.py"],
                reads=["test_calculator.py"],
            )
        ]
    )
    run = store.create(repo.path, repo.head(), spec, config)
    return repo, store, run, worker_type(store, repo, run, MockProvider(script))


@pytest.mark.docker
def test_retry_verify_publish_and_quarantine(tmp_path, config, docker_image, capsys):
    settings = config.model_copy(update={"apply_verified_patches": True})
    repo, store, run, agent = setup(
        tmp_path,
        settings,
        {
            "main": [proposal("calculator.py", FIRST), proposal("calculator.py", GOOD)],
        },
    )
    original = repo.head()
    assert asyncio.run(run_with_progress(agent, store, run)) == "COMPLETE"
    terminal = capsys.readouterr().out
    failure = "Failed test · test_calculator.py::test_divide_zero"
    hint = (
        "Retry prompt hint · calculator.py\n"
        "    Preserve the required behavior under the trusted tests (test_divide_zero)."
    )
    assert terminal.index(failure) < terminal.index(hint)
    assert terminal.index(hint) < terminal.index("Attempt 2 · Requesting a patch from Codex")
    assert store.run(run)["published"] == 1
    assert repo.head() != original and repo.clean()
    assert (repo.path / "calculator.py").read_text() == GOOD
    assert (repo.path / "test_calculator.py").read_text() == calculator_tests("calculator")
    assert Store(store.root).one("SELECT status FROM vaccines") == {"status": "active"}
    assert store.one("SELECT status FROM merge_transactions") == {"status": "DONE"}
    record = store.one("SELECT category,quarantine FROM attempts WHERE category IS NOT NULL")
    assert record["category"] == "behavior"
    assert (Path(record["quarantine"]) / "candidate.patch").exists()
    hashes = store.all("SELECT worktree FROM actors")
    assert len(hashes) == 2 and all(not Path(row["worktree"]).exists() for row in hashes)


@pytest.mark.docker
@pytest.mark.parametrize("proposes_queue_fix_early", [False, True])
def test_dispatch_recording_retries_with_both_files(
    tmp_path, config, docker_image, capsys, proposes_queue_fix_early
):
    label_edit = proposal("inventory_labels.py", "MAX_KEY_LENGTH = 24\n")["edits"][0]
    queue_edit = proposal(
        "queue_rules.py", RECORDING_QUEUE_RULES.replace(" and exact is None", "")
    )["edits"][0]
    retry = {"edits": [label_edit, queue_edit]}
    first = retry if proposes_queue_fix_early else {"edits": [label_edit]}
    task = Task(
        id="dispatch",
        objective="Repair dispatch",
        criteria=["Latest exact rule wins"],
        writes=["inventory_labels.py", "queue_rules.py"],
    )
    _, store, run, worker = setup(
        tmp_path,
        config,
        {"dispatch": [first, retry]},
        files={
            "queue_rules.py": RECORDING_QUEUE_RULES,
            "inventory_labels.py": "MAX_KEY_LENGTH = 20\n",
            "test_queue_rules.py": FIXTURES["queue_rules"].tests,
        },
        tasks=[task],
        worker_type=DispatchRecordingSupervisor,
    )
    assert asyncio.run(run_with_progress(worker, store, run)) == "COMPLETE"
    terminal = capsys.readouterr().out
    if proposes_queue_fix_early:
        assert "Failure category · unauthorized_action" in terminal
    else:
        assert "Failed test · test_queue_rules.py::test_last_duplicate_rule_wins" in terminal
        assert "Retry prompt hint · queue_rules.py" in terminal
    assert "Attempt 2 · Accepted the verified patch" in terminal
    assert "Attempt 3" not in terminal


@pytest.mark.docker
def test_unauthorized_rejected_without_running_source(tmp_path, config, docker_image):
    settings = config.model_copy(update={"max_attempts": 1})
    repo, store, _run, agent = setup(
        tmp_path,
        settings,
        {
            "main": [proposal("test_calculator.py", "raise RuntimeError('must not execute')")],
        },
    )
    previous = repo.head()
    assert asyncio.run(agent.execute()) == "FAILED"
    assert repo.head() == previous
    assert store.all("SELECT outcome,check_name FROM verification_results") == [
        {"outcome": "unauthorized_action", "check_name": "proposal"},
    ]


@pytest.mark.docker
def test_concurrent_edits_are_reverified_at_integration(tmp_path, config, docker_image):
    files = {
        "a.py": "on = False\n",
        "b.py": "on = False\n",
        "test_switches.py": "import a\nimport b\n\ndef test_switches():\n    assert not (a.on and b.on)\n",
    }
    tasks = [
        Task(id=name, objective="Turn on switch", criteria=["Pass tests"], writes=[f"{name}.py"])
        for name in ("a", "b")
    ]
    for item in tasks:
        item.max_attempts = 1
    settings = config.model_copy(update={"apply_verified_patches": True})
    repo, store, run, agent = setup(
        tmp_path,
        settings,
        {name: [proposal(f"{name}.py", "on = True\n")] for name in ("a", "b")},
        files=files,
        tasks=tasks,
    )
    original = repo.head()
    assert asyncio.run(agent.execute()) == "FAILED"
    assert repo.head() == original and store.run(run)["published"] == 0
    assert store.one("SELECT count(DISTINCT revision) AS n FROM attempts") == {"n": 1}
    assert store.all("SELECT phase,outcome FROM verification_results WHERE outcome != 'pass'") == [
        {"phase": "integration", "outcome": "behavior"},
    ]


@pytest.mark.docker
def test_interrupted_actor_is_recovered_and_review_leaves_parent(tmp_path, config, docker_image):
    repo, store, run, agent = setup(tmp_path, config, {"main": [proposal("calculator.py", GOOD)]})
    original = repo.head()
    task = agent.tasks[0]
    actor, number = store.actor(run, task, original, 5000, 10)
    path = agent.worktree(actor)
    path.parent.mkdir(parents=True)
    repo.git("worktree", "add", "--detach", "--no-checkout", str(path), original)
    store.transition(actor, "CONTEXT_BUILDING")
    store.transition(actor, "RUNNING")
    store.run_status(run, "RUNNING")
    assert number == 1
    fresh = Supervisor(
        Store(store.root),
        repo,
        run,
        MockProvider(
            {
                "main": [proposal("calculator.py", FIRST), proposal("calculator.py", GOOD)],
            }
        ),
    )
    assert asyncio.run(fresh.execute()) == "COMPLETE"
    assert not path.exists() and repo.head() == original
    assert store.all("SELECT state FROM actors ORDER BY ordinal") == [
        {"state": "CANCELLED"},
        {"state": "MERGED"},
    ]


@pytest.mark.docker
def test_running_provider_cancellation(tmp_path, config, docker_image):
    repo, store, run, agent = setup(tmp_path, config, {"main": [{"mock_error": "timeout"}]})

    async def scenario():
        running = asyncio.create_task(agent.execute())
        async with asyncio.timeout(5):
            while store.one("SELECT 1 FROM actors WHERE state='RUNNING'") is None:
                await asyncio.sleep(0.02)
        Store(store.root).cancel(run)
        assert await running == "CANCELLED"

    previous = repo.head()
    asyncio.run(scenario())
    assert repo.head() == previous
    assert store.one("SELECT state FROM actors") == {"state": "CANCELLED"}


@pytest.mark.docker
def test_publish_preserves_dirty_parent(tmp_path, config, docker_image):
    settings = config.model_copy(update={"apply_verified_patches": True})
    repo, store, run, agent = setup(tmp_path, settings, {"main": [proposal("calculator.py", GOOD)]})
    old = repo.head()
    pending = repo.path / "calculator.py"
    pending.write_text("# uncommitted user edit\n")
    assert asyncio.run(agent.execute()) == "PUBLISHING"
    assert pending.read_text() == "# uncommitted user edit\n"
    assert repo.head() == old and store.run(run)["published"] == 0
    pending.write_text(BROKEN)
    assert asyncio.run(agent.execute()) == "COMPLETE"
    assert pending.read_text() == GOOD
