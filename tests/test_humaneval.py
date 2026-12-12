from neo.metrics.humaneval import summarize
from neo.providers.codex_meter import Meter


def test_completed_calls_reconcile_and_cached_input_is_counted_once():
    first = {
        "inputTokens": 900,
        "cachedInputTokens": 800,
        "outputTokens": 20,
        "reasoningOutputTokens": 10,
    }
    second = {
        "inputTokens": 1000,
        "cachedInputTokens": 900,
        "outputTokens": 30,
        "reasoningOutputTokens": 0,
    }
    cumulative = {key: first[key] + second[key] for key in first}
    meter = Meter(responses={"a": first, "b": second}, cumulative=cumulative)
    assert meter.reconciled()
    report = summarize(
        [{"passed": True, "turns": [{"calls": [first, second], "reconciled": True}]}]
    )
    assert report["upstream_completions"] == 2
    assert report["cachedInputTokens"] == 1700
    assert report["total_tokens"] == 1950
    meter.responses["c"] = None
    assert not meter.reconciled()
