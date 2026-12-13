.PHONY: setup image check test demo demo-dispatch demo-fresh benchmark benchmark-live
setup:
	uv sync --python 3.11
image:
	docker build --pull=false -t neo-local-verifier:local .
check:
	uv run ruff check .
	uv run mypy
test:
	uv run pytest
demo:
	uv run python -m examples.broken_calculator.demo
demo-dispatch:
	uv run python -u -m examples.dispatch.demo
demo-fresh:
	uv run python -u -m examples.event_log.demo
benchmark:
	uv run neo benchmark
benchmark-live:
	mkdir -p data
	@output=$$(mktemp -d data/stock-codex-retry-live.XXXXXX) && \
		printf 'Stock Codex vs. Neo · Results in %s\n' "$$output" && \
		uv run python -u -m neo.metrics.stock_retry --config benchmarks/retry.toml --output "$$output"
