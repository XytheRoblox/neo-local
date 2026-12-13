.PHONY: setup image check test demo demo-dispatch benchmark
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
benchmark:
	uv run neo benchmark
