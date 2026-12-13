# Stock Codex vs. Neo across retry budgets

The [comparison table](comparison.txt) covers one run of each arm at each budget on `settlement`,
`queue_rules`, and `inventory_labels`. Both arms used `gpt-6.2-sol` with low reasoning effort, the
default service tier, matching source revisions, the same attempt limit, and the same hidden
pytest and Ruff checks in Docker.

| Budget per task | Configuration | Report |
| ---: | --- | --- |
| 100,000 | [TOML](budget-100000.toml) | [JSON](budget-100000.json) |
| 150,000 | [TOML](budget-150000.toml) | [JSON](budget-150000.json) |
| 200,000 | [TOML](budget-200000.toml) | [JSON](budget-200000.json) |

The reports record per-call usage and verification outcomes. Total usage includes cached input.
Uncached usage is uncached input plus all output. The token limit is checked after each model
completion, so a final call can cross the configured cap. Cache hits varied across the runs.

## Reproduce the sweep

From the repository root, with the [local setup](../../../README.md#try-neo-locally) complete,
run each configuration with a fresh output directory.

```sh
export NEO_CODEX_AUTH_FILE="${CODEX_HOME:-$HOME/.codex}/auth.json"
mkdir -p data
for budget in 100000 150000 200000; do
  output=$(mktemp -d "data/retry-$budget.XXXXXX")
  uv run python -u -m neo.metrics.stock_retry \
    --config "benchmarks/results/retry-budget-sweep/budget-$budget.toml" \
    --output "$output"
done
```
