"""Build a JSON Lines deduplication CLI from scratch with real Codex."""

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
from neo.sandbox.docker_runner import check, run
from neo.sandbox.worktree import Repository, atomic_save
from neo.schemas import Plan, Task
from neo.supervisor.orchestrator import Supervisor

SAMPLE = '''{"id":"build-01","status":"running"}
{"id":"build-02","status":"queued"}
{"id":"build-01","status":"passed"}
'''

TESTS = r'''import json
import re
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name("event_log.py")


def invoke(*args):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )


def process(tmp_path, contents):
    path = tmp_path / "events.jsonl"
    path.write_bytes(contents)
    return invoke(path)


def records(result):
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return [json.loads(line) for line in result.stdout.splitlines()]


def assert_error(result):
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.strip()


def test_latest_event_wins_and_first_seen_order_is_preserved(tmp_path):
    result = process(tmp_path, b'{"id":"a","value":1}\n{"id":"b"}\n{"id":"a","value":2}\n')
    assert records(result) == [{"id": "a", "value": 2}, {"id": "b"}]


def test_distinct_ids_stay_in_input_order(tmp_path):
    result = process(tmp_path, b'{"id":"z"}\n{"id":"a"}\n{"id":"m"}')
    assert records(result) == [{"id": "z"}, {"id": "a"}, {"id": "m"}]


def test_blank_lines_are_ignored(tmp_path):
    assert records(process(tmp_path, b'\n  \t\n{"id":"a"}\n\n')) == [{"id": "a"}]


def test_empty_input_produces_no_output(tmp_path):
    result = process(tmp_path, b"")
    assert records(result) == []
    assert result.stdout == ""


def test_unicode_and_nested_fields_are_preserved(tmp_path):
    event = {"id": "été", "details": ["café", {"ok": True}]}
    result = process(tmp_path, json.dumps(event, ensure_ascii=False).encode("utf-8"))
    assert records(result) == [event]


def test_malformed_json_reports_line_and_emits_no_partial_output(tmp_path):
    result = process(tmp_path, b'{"id":"a"}\n\n{broken}\n')
    assert_error(result)
    assert re.search(r"\bline 3\b", result.stderr, re.IGNORECASE)


def test_missing_or_invalid_ids_and_non_objects_are_rejected(tmp_path):
    for invalid in (b"[]", b"{}", b'{"id":3}', b'{"id":""}', b'{"id":"  "}'):
        result = process(tmp_path, invalid)
        assert_error(result)
        assert re.search(r"\bline 1\b", result.stderr, re.IGNORECASE)


def test_invalid_utf8_is_reported(tmp_path):
    assert_error(process(tmp_path, b'{"id":"a"}\n\xff'))


def test_missing_input_file_is_reported(tmp_path):
    assert_error(invoke(tmp_path / "missing.jsonl"))


def test_input_path_is_required():
    assert_error(invoke())
'''


async def demo() -> str:
    config = load_config(Path("benchmarks/retry.toml"))
    config.apply_verified_patches = True
    config.sandbox.image = await check(config.sandbox)
    output = Path("data").resolve()
    output.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="event-log-demo-", dir=output))
    git_seed(root / "event-log", {"test_event_log.py": TESTS, "sample.jsonl": SAMPLE})
    repo = Repository(root / "event-log")
    task = Task(
        id="event-log-cli",
        objective="Create event_log.py from scratch as a Python CLI that deduplicates JSONL events.",
        criteria=[
            "Use only the standard library and accept one positional path to a UTF-8 JSONL file.",
            (
                "Skip blank lines. Each other line must be an object with a nonblank string id. "
                "Match IDs exactly and preserve all event fields."
            ),
            (
                "Keep the latest event per id in first-seen ID order. On success, exit 0 and write "
                "one JSON object per line to stdout."
            ),
            (
                "For argument, read, or validation errors, exit 2 with a diagnostic on stderr and "
                "leave stdout empty. For malformed JSON or invalid records include 'line N' "
                "with the one-based input line number."
            ),
            "Pass Ruff.",
        ],
        writes=["event_log.py"],
    )
    store = Store(root / "state")
    run_id = store.create(repo.path, repo.head(), Plan(tasks=[task]), config)
    print("Fresh coding task · Build a JSONL deduplication CLI", flush=True)
    print("File to create · event_log.py", flush=True)
    print("Verification · 10 hidden CLI tests and Ruff in Docker", flush=True)
    print(f"Run {run_id}", flush=True)
    supervisor = Supervisor(store, repo, run_id, CodexProvider(config.provider))
    status = await run_with_progress(supervisor, store, run_id)
    report = metrics(store, run_id)
    if status == "COMPLETE":
        with repo.isolated(root / "sample-check", repo.head()) as source:
            result = await run(
                source,
                ["python", "-I", "-B", "event_log.py", "sample.jsonl"],
                config.sandbox,
                config.verification.timeout,
                image=config.sandbox.image,
            )
        if result.code:
            raise RuntimeError(result.output)
        print("Sample · 3 input events", flush=True)
        print(SAMPLE.rstrip(), flush=True)
        print("Verified CLI output", flush=True)
        print(result.output.rstrip(), flush=True)
        report["example_output"] = result.output.strip()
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
