import asyncio

from neo.metrics.humaneval import summarize
from neo.providers.codex_meter import Meter, run_turn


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


def test_call_observer_reports_each_response_once(tmp_path):
    observed = []
    checkpoint = tmp_path / "meter.json"
    meter = Meter(checkpoint, on_call=lambda ordinal, usage: observed.append((ordinal, usage)))
    meter.record("one", None)
    meter.record("one", {"inputTokens": 9})
    meter.record("two", None)
    assert observed == [(1, None), (2, None)]
    assert checkpoint.exists()


def test_second_turn_respects_cumulative_token_limit():
    usage = {
        "inputTokens": 1000,
        "cachedInputTokens": 800,
        "outputTokens": 20,
        "reasoningOutputTokens": 10,
    }

    class Transcript:
        def __init__(self):
            self.sent = []
            self.events = iter(
                [
                    {
                        "method": "rawResponse/completed",
                        "params": {"responseId": "next", "turnId": "turn-2", "usage": usage},
                    },
                    {
                        "method": "thread/tokenUsage/updated",
                        "params": {
                            "tokenUsage": {
                                "total": {key: 2 * value for key, value in usage.items()}
                            }
                        },
                    },
                    {"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}},
                ]
            )

        async def send(self, value):
            self.sent.append(value)

        async def receive(self):
            return next(self.events)

    client = Transcript()
    meter = Meter(responses={"previous": usage})
    status, _ = asyncio.run(run_turn(client, "thread", "Fix the test", meter, 2000, 5))
    assert status == "token_budget"
    assert client.sent[-1]["params"]["turnId"] == "turn-2"
    assert meter.reconciled()
