"""Exercise the full flow using independent CLI processes and a fresh fixture."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from neo.metrics.fixtures import BROKEN, FIRST, GOOD, git_seed, proposal, tests_for
from neo.sandbox.worktree import Repository


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data"))
    options = parser.parse_args()
    options.output.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="calculator-demo-", dir=options.output.resolve()))
    repo_path = root / "calculator"
    trusted = tests_for("calculator")
    git_seed(repo_path, {"calculator.py": BROKEN, "test_calculator.py": trusted})
    repo = Repository(repo_path)
    before = repo.head()
    env = {**os.environ, "NEO_HOME": str(root / "state")}

    def cli(*args: str, exit_code: int = 0) -> dict | list:
        invocation = ["neo", *args]
        process = subprocess.run(invocation, check=False, env=env, capture_output=True, text=True)
        if process.returncode != exit_code:
            raise RuntimeError(
                f"{invocation} exited with {process.returncode}\n{process.stdout}\n{process.stderr}"
            )
        return json.loads(process.stdout)

    config = root / "demo.toml"
    config.write_text("""[verification]
commands = [["python", "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            ["ruff", "check", "."]]
""")
    script = root / "mock.json"
    script.write_text(
        json.dumps(
            {
                "main": [
                    proposal("calculator.py", FIRST),
                    proposal("calculator.py", GOOD),
                ]
            }
        )
    )
    args = [
        "run",
        "--repo",
        str(repo.path),
        "--task",
        "Implement safe division",
        "--write",
        "calculator.py",
        "--read",
        "test_calculator.py",
        "--criterion",
        "Division by zero raises ValueError",
        "--config",
        str(config),
        "--provider",
        "mock",
    ]
    run = cli(*args, "--mock-script", str(script), "--apply")
    assert isinstance(run, dict)
    assert run["status"] == "COMPLETE" and run["published"]
    assert repo.head() != before
    assert (repo.path / "calculator.py").read_text() == GOOD
    assert (repo.path / "test_calculator.py").read_text() == trusted
    durable = cli("vaccines", "list")
    assert isinstance(durable, list) and len(durable) == 1
    assert "test_divide_zero" in durable[0]["constraint_text"]
    quarantine = cli("quarantine", "list", run["run"])
    assert isinstance(quarantine, list) and quarantine[0]["category"] == "behavior"
    events = cli("logs", run["run"])
    assert isinstance(events, list)
    assert [event["data"]["vaccines"] for event in events if event["kind"] == "context_built"] == [
        0,
        1,
    ]

    bad = root / "unauthorized.json"
    bad.write_text(json.dumps({"main": [proposal("test_calculator.py", "")]}))
    rejection = cli(*args, "--mock-script", str(bad), "--max-attempts", "1", exit_code=1)
    assert isinstance(rejection, dict)
    assert rejection["status"] == "FAILED"
    assert rejection["verification"] == [
        {
            "phase": "attempt",
            "outcome": "unauthorized_action",
            "count": 1,
            "seconds": rejection["verification"][0]["seconds"],
        },
    ]
    assert (repo.path / "test_calculator.py").read_text() == trusted
    report = {
        "root": str(root),
        "run": run,
        "persisted_vaccine": durable[0],
        "quarantine": quarantine[0],
        "test_tampering": rejection,
    }
    output = json.dumps(report, indent=2)
    (root / "demo-results.json").write_text(output + "\n")
    print(output)


if __name__ == "__main__":
    main()
