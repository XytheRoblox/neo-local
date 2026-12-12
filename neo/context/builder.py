"""Create bounded, stateless prompts from trusted inputs and labeled source data."""

from __future__ import annotations

import ast
import json
import re
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Any

from neo.config import ContextConfig
from neo.metrics.tokens import estimate
from neo.sandbox.worktree import Blob, Repository
from neo.schemas import Task, protected
from neo.verification.gate import Rejected


def prompt(name: str) -> str:
    return files("neo.prompts").joinpath(f"{name}.txt").read_text().strip()


def render(prefix: str, payload: dict[str, Any]) -> str:
    return prefix + "\n\n" + json.dumps(payload, ensure_ascii=True, sort_keys=True)


def outline(text: str) -> str:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    lines = text.splitlines()
    output: list[str] = []
    referenced: set[str] = set()

    def visit(nodes: list[ast.stmt], prefix: str = "") -> None:
        for node in nodes:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                output.append(f"{node.lineno}: {lines[node.lineno - 1][:180]}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                signature = lines[node.lineno - 1].strip()[:180]
                doc = (ast.get_docstring(node) or "").splitlines()
                description = f" | {doc[0][:120]}" if doc else ""
                output.append(f"{node.lineno}-{node.end_lineno}: {prefix}{signature}{description}")
                if isinstance(node, ast.ClassDef):
                    visit(node.body, prefix + node.name + ".")

    visit(tree.body)
    for referenced_node in ast.walk(tree):
        if isinstance(referenced_node, ast.Name) and isinstance(referenced_node.ctx, ast.Load):
            referenced.add(referenced_node.id)
    if referenced:
        output.append("References: " + ", ".join(sorted(referenced)[:24]))
    return "\n".join(output)


def text_blob(repo: Repository, blob: Blob) -> str:
    if blob.size > 128_000:
        raise Rejected("context_budget", "required file exceeds context size limit", retry=False)
    try:
        return repo.read(blob).decode("utf-8")
    except UnicodeError as error:
        raise Rejected(
            "context_budget", "required context file is not UTF-8", retry=False
        ) from error


def build(
    repo: Repository,
    task: Task,
    catalog: dict[str, Blob],
    config: ContextConfig,
    vaccines: list[dict[str, str]],
    dependencies: list[dict[str, str]],
    *,
    budget: int | None = None,
    minimal: bool = True,
    history: list[dict[str, Any]] | None = None,
) -> str:
    prefix = prompt("coding_agent")
    cap = min(config.input_tokens, budget) if budget is not None else config.input_tokens
    selected = dict.fromkeys(task.writes + task.reads)
    if not minimal:
        selected.update(
            dict.fromkeys(
                path for path in sorted(catalog) if path.endswith(".py") and not protected(path)
            )
        )
    data: dict[str, Any] = {
        "task": task.model_dump(),
        "verified_dependencies": dependencies,
        "files": {
            path: text_blob(repo, catalog[path]) if path in catalog else None for path in selected
        },
    }
    if history is not None:
        data["attempt_history"] = history
    if estimate(render(prefix, data)) > cap:
        raise Rejected(
            "context_budget", "essential context exceeds budget; split the task", retry=False
        )
    chosen_vaccines: list[dict[str, str]] = []
    for vaccine in vaccines[: config.max_vaccines]:
        trial = chosen_vaccines + [vaccine]
        if estimate(json.dumps(trial)) > config.vaccine_tokens:
            continue
        if estimate(render(prefix, {**data, "constraints": trial})) <= cap:
            chosen_vaccines = trial
    if chosen_vaccines:
        data["constraints"] = chosen_vaccines

    if config.ast and minimal:
        terms = set(re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{2,}", task.objective.lower()))
        terms.update(PurePosixPath(path).stem.lower() for path in task.writes)
        candidates = [
            path
            for path, blob in catalog.items()
            if path.endswith(".py")
            and path not in selected
            and blob.size <= 12000
            and not protected(path)
        ]
        candidates.sort(key=lambda path: (-sum(term in path.lower() for term in terms), path))
        summaries: dict[str, str] = {}
        for path in candidates[:12]:
            try:
                summary = outline(text_blob(repo, catalog[path]))
            except Rejected:
                continue
            trial_summaries = {**summaries, path: summary}
            if (
                summary
                and estimate(render(prefix, {**data, "related_symbols": trial_summaries})) <= cap
            ):
                summaries = trial_summaries
        if summaries:
            data["related_symbols"] = summaries
    return render(prefix, data)
