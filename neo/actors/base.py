"""The durable actor state machine."""

NEXT = {
    "CREATED": {"QUEUED"},
    "QUEUED": {"CONTEXT_BUILDING"},
    "CONTEXT_BUILDING": {"RUNNING"},
    "RUNNING": {"PROPOSED"},
    "PROPOSED": {"VERIFYING"},
    "VERIFYING": {"VERIFIED"},
    "VERIFIED": {"MERGED"},
    "QUARANTINED": {"RETRY_PENDING", "FAILED", "CANCELLED"},
    "RETRY_PENDING": set(),
    "MERGED": set(),
    "FAILED": set(),
    "CANCELLED": set(),
}

ACTIVE = {state for state, successors in NEXT.items() if successors and state != "QUARANTINED"}


def validate_transition(previous: str, after: str) -> None:
    if after in NEXT[previous] or (previous in ACTIVE and after in {"QUARANTINED", "CANCELLED"}):
        return
    raise ValueError(f"invalid actor transition {previous} -> {after}")
