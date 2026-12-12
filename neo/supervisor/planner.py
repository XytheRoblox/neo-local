from pathlib import Path

from neo.config import Config
from neo.context.builder import prompt, render
from neo.memory.database import Store
from neo.metrics.tokens import estimate
from neo.providers.base import Provider, Request, call
from neo.schemas import Plan, Task
from neo.supervisor.dependency_graph import validate_graph
from neo.verification.gate import Rejected


def deterministic(objective: str, writes: list[str], reads: list[str], criteria: list[str]) -> Plan:
    task = Task(
        id="main", objective=objective, criteria=criteria or [objective], writes=writes, reads=reads
    )
    return Plan(tasks=[task])


async def planning_call(
    provider: Provider,
    store: Store,
    record: str,
    config: Config,
    objective: str,
    writes: list[str],
    reads: list[str],
    criteria: list[str],
) -> Plan:
    data = render(
        prompt("supervisor"),
        {
            "objective": objective,
            "allowed_writes": writes,
            "allowed_reads": reads,
            "requested_criteria": criteria or [objective],
        },
    )
    if estimate(data) > config.context.input_tokens:
        raise Rejected("context_budget", "planning prompt exceeds context budget", retry=False)
    response = await call(
        provider,
        Request(data, "planning", "plan", 1, config.provider.max_output_tokens),
        store,
        record,
        "planning",
        config,
    )
    if len(response.text.encode()) > 512_000:
        raise ValueError("planner response too large")
    plan = Plan.model_validate_json(response.text)
    validate_graph(plan, set(writes))
    if any(not set(task.reads) <= set(reads) for task in plan.tasks):
        raise ValueError("planner proposed unauthorized read scopes")
    return plan


def file_plan(path: Path) -> Plan:
    if path.stat().st_size > 256_000:
        raise ValueError("plan file too large")
    return Plan.model_validate_json(path.read_text())
