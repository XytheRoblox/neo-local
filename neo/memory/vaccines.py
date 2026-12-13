"""Build scoped constraints using fixed templates, never arbitrary output instructions."""

from __future__ import annotations

import ast
import hashlib
import re
import time
from pathlib import Path

from neo.memory.database import Store
from neo.sandbox.worktree import Blob, Repository
from neo.schemas import Task, protected

TEMPLATES = {
    "behavior": "Preserve the required behavior under the trusted tests",
    "syntax": "Return syntactically valid Python for the authorized file",
    "static_analysis": "Satisfy the configured static checks for the authorized file",
}

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
VOLATILE = re.compile(
    r"(?:/(?:private/)?(?:tmp|var/folders)/[^\s:'\"]+"
    r"|\b(?:pid|PID)[ =:]\d+|\b[0-9a-fA-F]{16,}\b"
    r"|\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?Z?"
    r"|\b\d+(?:\.\d+)?\s*(?:ms|seconds|s)\b)"
)
TEST = re.compile(
    r"(?m)^FAILED ([^\s:]{1,200})::(?:([A-Za-z0-9_]{1,80})::)?"
    r"(test_[A-Za-z0-9_]{1,80})(?=[\s\[]|$)"
)


def normalize(raw: str) -> str:
    text = ANSI.sub("", raw)
    text = "".join(char if char.isprintable() or char == "\n" else " " for char in text)
    text = VOLATILE.sub("<volatile>", text)
    text = re.sub(r"(?m)^[ .FEsxX]+\[[ 0-9]+%\]\s*$", "", text)
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())


def failure_signature(category: str, task: Task, evidence: str) -> str:
    payload = "\0".join([category, *sorted(task.writes), normalize(evidence)])
    return hashlib.sha256(payload.encode()).hexdigest()


def identified_test_ids(repo: Path, catalog: dict[str, Blob], evidence: str) -> list[str]:
    matches = list(dict.fromkeys(TEST.findall(ANSI.sub("", evidence))))[:8]
    if not matches:
        return []
    source = Repository(repo)
    node_ids = []
    for path, test_class, name in matches:
        entry = catalog.get(path)
        if entry is None or entry.size > 64_000 or not protected(path) or not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(source.read(entry))
        except (SyntaxError, ValueError, RecursionError):
            continue
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
            for node in ast.walk(tree)
        ):
            node_ids.append("::".join(part for part in (path, test_class, name) if part))
    return node_ids


def create(
    store: Store,
    repo: Path,
    task: Task,
    catalog: dict[str, Blob],
    category: str,
    signature: str,
    evidence: str,
) -> list[str]:
    if category not in TEMPLATES:
        return []
    node_ids = identified_test_ids(repo, catalog, evidence) if category == "behavior" else []
    tests = list(dict.fromkeys(node_id.rsplit("::", 1)[-1] for node_id in node_ids))[:3]
    detail = " (" + ", ".join(tests) + ")" if tests else ""
    with store.connect(write=True) as db:
        for path in task.writes:
            blob = catalog[path].oid if path in catalog else ""
            digest = hashlib.sha256(f"{repo}\0{path}\0{blob}\0{signature}".encode()).hexdigest()
            db.execute(
                "INSERT INTO vaccines VALUES (?,?,?,?,?,?,?,?,1,'active',?) "
                "ON CONFLICT(id) DO UPDATE SET occurrences=occurrences+1,expires=excluded.expires,"
                "confidence=min(0.9,vaccines.confidence+0.05)",
                (
                    digest[:20],
                    str(repo),
                    path,
                    blob,
                    signature,
                    TEMPLATES[category] + detail + ".",
                    category + detail,
                    0.65,
                    time.time() + 30 * 86400,
                ),
            )
    return [node_id for node_id in node_ids if node_id.isprintable()]


def retrieve(
    store: Store, repo: Path, task: Task, catalog: dict[str, Blob], limit: int
) -> list[dict[str, str]]:
    rows = store.all(
        "SELECT * FROM vaccines WHERE repo=? AND status='active' AND expires>? "
        "ORDER BY confidence DESC, occurrences DESC, id",
        str(repo),
        time.time(),
    )
    return [
        {"path": row["path"], "constraint": row["constraint_text"]}
        for row in rows
        if row["path"] in task.writes
        and row["blob"] == (catalog[row["path"]].oid if row["path"] in catalog else "")
    ][:limit]
