from typing import Any

from neo.memory.database import Store


def metrics(store: Store, run: str) -> dict[str, Any]:
    record = store.run(run)
    usage = store.all(
        "SELECT coalesce(estimated,1) AS estimated, count(*) AS calls, "
        "coalesce(sum(input_tokens),0) AS input_tokens, coalesce(sum(output_tokens),0) "
        "AS output_tokens, coalesce(sum(cached_tokens),0) AS cached_tokens, "
        "coalesce(sum(CASE WHEN estimated IS NULL THEN reserved ELSE 0 END),0) "
        "AS unreported_reserved FROM token_usage WHERE run_id=? GROUP BY coalesce(estimated,1)",
        run,
    )
    for row in usage:
        row["basis"] = "utf8_byte_estimate" if row.pop("estimated") else "provider_reported"
        row["total_tokens"] = row["input_tokens"] + row["output_tokens"]
    attempts = store.all(
        "SELECT a.state,t.category,count(*) AS count FROM actors a JOIN attempts t "
        "ON a.id=t.actor_id WHERE a.run_id=? GROUP BY a.state,t.category",
        run,
    )
    verification = store.all(
        "SELECT phase,outcome,count(*) AS count,round(sum(duration),3) AS seconds "
        "FROM verification_results WHERE actor_id IN (SELECT id FROM actors WHERE run_id=?) "
        "GROUP BY phase,outcome",
        run,
    )
    events = store.all(
        "SELECT kind,count(*) AS count FROM events WHERE run_id=? GROUP BY kind", run
    )
    duration = store.one("SELECT max(at)-min(at) AS seconds FROM events WHERE run_id=?", run)
    return {
        "run": run,
        "status": record["status"],
        "published": bool(record["published"]),
        "usage": usage,
        "attempts": attempts,
        "verification": verification,
        "events": events,
        "elapsed_seconds": round(duration["seconds"] or 0, 3) if duration else 0,
    }
