from neo.metrics.benchmark import summarize_live


def test_live_summary_distinguishes_measured_and_unreported_calls():
    reported = {
        "basis": "provider_reported",
        "calls": 1,
        "input_tokens": 100,
        "output_tokens": 5,
        "cached_tokens": 10,
        "total_tokens": 105,
    }
    incomplete = {"basis": "utf8_byte_estimate", "calls": 1, "unreported_reserved": 500}
    passed = {
        "status": "COMPLETE",
        "usage": [reported],
        "first_attempt_passed": False,
        "attempt_details": [
            {"ordinal": 1, "context_bytes": 70, "vaccines": 0, "provider_calls": 1},
            {"ordinal": 2, "context_bytes": 100, "vaccines": 1, "provider_calls": 1},
        ],
    }
    failed = {"status": "FAILED", "usage": [incomplete]}
    assert summarize_live([passed])["tokens_per_solved_task"] == 105
    result = summarize_live([passed, failed])
    assert result["pass_rate"] == 0.5
    assert result["total_tokens"] == 105
    assert result["cached_tokens"] == 10
    assert result["uncached_input_plus_output_tokens"] == 95
    assert result["first_attempt_pass_rate"] == 0
    assert result["retry_attempts_with_vaccines"] == 1
    assert result["context_payload_utf8_bytes"] == 170
    assert result["unreported_calls"] == 1
    assert result["tokens_per_solved_task"] is None
