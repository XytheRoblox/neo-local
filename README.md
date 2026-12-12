# Neo Local

Neo Local turns scoped coding tasks into reviewable Git patches. A supervisor owns scheduling,
budgets, retries, tests, and publication. Providers return a JSON document containing proposed
text edits. They receive a bounded view of committed source and have no access to the target
checkout. Each attempt has a new worktree, and Docker runs operator-configured verification
commands against a read-only source snapshot.

## Quick start

Use Python 3.11+, Git, Docker with a local daemon, and uv. The verifier image includes Python,
pytest, Ruff, and Mypy.

```sh
make setup
make image
NEO_HOME=./data uv run neo doctor
make check
make test
make demo
uv run neo benchmark
```

The calculator demo creates a standalone Git repository under `data/calculator-demo-*/`.
It runs Neo in separate CLI processes, retains the SQLite database and reports, and fast-forwards
the fixture repository only after acceptance and integration checks pass. The first scripted edit
fails `test_divide_zero`, which produces a version-scoped constraint. The second attempt starts
from a fresh snapshot with that constraint. A third provider call belongs to a separate run
that attempts to edit the test and is rejected before execution. No model account is required.

## Run against a repository

Commit the source and choose an operator-owned TOML file. List the exact writable paths and
any read-only files the provider needs. Verification commands only see committed files and the
candidate's scoped changes. The default leaves the checked-out branch unchanged.

```sh
export NEO_HOME="$PWD/data"
uv run neo init --repo /path/to/repo --config neo.toml
uv run neo plan --task "Handle zero denominators" --write calculator.py --read test_calculator.py
uv run neo run --repo /path/to/repo --config neo.toml \
  --task "Handle zero denominators" --write calculator.py --read test_calculator.py \
  --criterion "Division by zero raises ValueError" \
  --provider mock --mock-script /path/to/script.json
```

A mock script maps task IDs to arrays of proposals. For example, a deterministic one-task plan
uses ID `main` and reads the following script in attempt order.

```json
{"main":[{"edits":[{"path":"calculator.py","content":"def divide(a, b):\n    if b == 0:\n        raise ValueError('division by zero')\n    return a / b\n"}]}]}
```

Each edit contains the complete replacement text, or `null` to delete an authorized existing
file. Neo computes the Git patch. `--plan-file` accepts an operator-authored envelope with a
`tasks` list. Each task has an `id`, `objective`, nonempty `criteria`, exact `writes`, optional
`reads`, optional `depends_on`, and optional `max_attempts`, `max_tokens`, and
`max_seconds` bounded by the run limits. Add
`--model-plan` to let the selected provider propose the graph within the same write and read
allowlists. Models cannot propose verification commands.

Use `--apply` to request a fast-forward after all tasks pass. Publication can be blocked by
an advanced branch, a dirty checkout, or an ignored file that would be overwritten. If it is
safe to proceed after resolving a dirty checkout, `neo resume RUN_ID` will retry publication.
Review-only runs keep a patch per task and retain their final revision under
`refs/neo/runs/RUN_ID`.

```sh
uv run neo status RUN_ID
uv run neo inspect RUN_ID
uv run neo logs RUN_ID
uv run neo metrics RUN_ID
uv run neo quarantine list RUN_ID
uv run neo vaccines list
uv run neo resume RUN_ID
uv run neo cancel RUN_ID
```

`neo vaccines inspect ID`, `disable ID`, and `delete ID` manage stored constraints.
`neo clean` removes expired quarantine files from terminal runs. SQLite defaults to
`~/.local/share/neo-local/neo.db`. Set `NEO_HOME` to keep independent stores or project-local
data. Keep the same store across invocations of `status`, `resume`, and other inspection
commands.

## Providers and verification

- **Mock** needs a script and runs without external inference.
- **Ollama** uses the OpenAI-compatible URL in `neo.toml`. With `model = "auto"`, it selects
  the first available model reported by the service and does not pull one.
- **OpenAI-compatible** uses `provider.url`, an explicit `provider.model`, and optionally
  `OPENAI_API_KEY`. Remote URLs must use HTTPS. Select the provider explicitly on `run`.
- **Codex CLI** uses JSON event output, a fresh restricted macOS environment, read-only Codex
  mode, and a disabled shell tool. Set `NEO_CODEX_BIN` to override executable discovery and
  `NEO_CODEX_API_KEY` to use an API key. To use an active ChatGPT sign-in, set
  `NEO_CODEX_AUTH_FILE` to the private Codex `auth.json` file. Neo uses the active session in
  a temporary Codex home and omits the refresh token. `doctor` checks command compatibility.

Planning and coding can use distinct models via `planning_model` and `coding_model`.
Vaccine extraction is deterministic. The reserved analyzer and extraction model settings
are currently unused by the supervisor.

Configure `verification.commands` as argv arrays in operator-owned TOML. Use
`verification.protected_paths` to protect custom harness files whose names are not conventionally
recognized. Specify a local `sandbox.image` with your project's tooling. Proposed code never
executes directly on the host. Git snapshots with symlinks or submodules are rejected. Large
snapshots and over-budget contexts fail explicitly, and can be handled by narrowing the task
or using a smaller standalone repository.

Docker disables networking, mounts only the committed source snapshot and scoped edits, uses
a non-root UID and a read-only root, drops capabilities, and enforces process, memory, CPU,
output, and timeout limits. The Docker daemon and verifier image are trusted. Docker does not
provide a complete security boundary against malicious native code. An in-process test can
also be influenced by code that it imports. For adversarial evaluation, use an operator-owned
black-box check that runs the candidate separately and grades its output independently.
Remote providers receive the selected source and task. Keep credentials and sensitive files
outside provider read and write scopes.

## Durability and metrics

SQLite WAL stores plans, actor assignments and acknowledgements, token reservations,
verification outcomes, failure signatures, constraints, artifact hashes, revisions, and
publication intent. Each run pins the verifier image ID so a tag change cannot change
verification on resume. Independent, nonoverlapping tasks can share a verification wave.
Integration reruns commands at the latest accepted revision. Recovery abandons interrupted
actors, removes their worktrees, and resumes with remaining attempt, time, and token budgets.
Intentional cancellation and timeouts terminate subprocess groups and clean up named containers.
Vaccine retrieval is bounded and keyed to the writable file's committed blob version.

Provider-reported counts are separate from conservative UTF-8 byte estimates and outstanding
reservations for failed or interrupted calls. The benchmark compares an accumulating-context
baseline and four Neo variants on two fixed mock tasks with fresh state per fixture. It measures
harness behavior and context size. To compare baseline and full Neo with real inference, set
an explicit `provider.model` in the benchmark TOML and run
`uv run neo benchmark --provider codex --config /path/to/benchmark.toml` with Codex credentials.
The live comparison uses the same pair of fixtures, fresh local state, a pinned verifier image,
and provider-reported counts. It flags calls for which Codex returned no token counts.
Add `--suite retry` to run three legacy compatibility repairs with hidden edge cases.
Use pytest's short tracebacks to keep failure evidence within Neo's bounded diagnostics.
The retry report breaks out first-attempt success, final success, prompt bytes, and
provider-reported tokens, including cached input.
Warm-cache studies and production cost figures require a separate evaluation.

### HumanEval against stock Codex

The HumanEval runner selects 36 task IDs with seed 42 from OpenAI's dataset at commit
`b9453e8f1865df0a0057a1383767caa400acfbcf`. Supply that revision's
`data/HumanEval.jsonl.gz` and a configured Codex sign-in.

```sh
uv run python -m neo.metrics.humaneval \
  --dataset /path/to/HumanEval.jsonl.gz \
  --output data/humaneval-codex-36 --jobs 8
```

Both arms use the same model, reasoning effort, service tier, and held-back HumanEval checks.
Stock Codex uses its normal tool loop within a workspace-only permission profile. Neo uses
its patch-and-verify loop. The runner records usage from each upstream completion and checks
the sum against Codex's cumulative turn usage. Cached input is included in the total.
The output directory retains the manifest, per-task checkpoints, and aggregate report.

Run the same stock Codex comparison on the legacy compatibility fixtures with the
retry-suite TOML used above:

```sh
uv run python -m neo.metrics.stock_retry \
  --config /path/to/retry-benchmark.toml \
  --output data/stock-codex-retry
```

Both arms use the original retry budgets and hidden checks. Stock Codex receives bounded
verifier diagnostics on the same thread after a failed turn. The report includes total
tokens and uncached input plus output.
