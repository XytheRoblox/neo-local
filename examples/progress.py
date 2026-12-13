"""Show live verification and retries for the terminal demos."""

from __future__ import annotations

import asyncio
import json

from neo.memory.database import Store
from neo.supervisor.orchestrator import Supervisor

PROGRESS = {
    "RUNNING": "Requesting a patch from Codex",
    "VERIFYING": "Checking patch scope and running trusted Docker checks",
    "QUARANTINED": "Quarantined the failed proposal",
    "VERIFIED": "Candidate passed. Running integration verification",
    "MERGED": "Accepted the verified patch",
}


async def run_with_progress(worker: Supervisor, store: Store, run_id: str) -> str:
    pending = asyncio.create_task(worker.execute())
    after = 0
    try:
        while True:
            await asyncio.wait({pending}, timeout=0.25)
            for event in store.all(
                "SELECT id,kind,data FROM events WHERE run_id=? AND id>? ORDER BY id",
                run_id,
                after,
            ):
                after = event["id"]
                payload = json.loads(event["data"])
                if event["kind"] == "actor_state" and payload["state"] in PROGRESS:
                    print(
                        f"  Attempt {payload['attempt']} · {PROGRESS[payload['state']]}",
                        flush=True,
                    )
                elif event["kind"] == "attempt_rejected":
                    print(f"  Failure category · {payload['category']}", flush=True)
                    for test in payload.get("failed_tests", []):
                        print(f"  Failed test · {test}", flush=True)
                    if payload["retry"]:
                        print(f"  Attempt {payload['attempt']} · Preparing a retry", flush=True)
                elif event["kind"] == "context_built" and payload.get("attempt", 1) > 1:
                    for hint in payload.get("constraints", []):
                        print(
                            f"  Retry prompt hint · {hint['path']}\n"
                            f"    {hint['constraint']}",
                            flush=True,
                        )
            if pending.done():
                return pending.result()
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
