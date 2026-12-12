from neo.schemas import Plan, Task


def validate_graph(plan: Plan, authorized: set[str]) -> list[Task]:
    by_id = {task.id: task for task in plan.tasks}
    if len(by_id) != len(plan.tasks):
        raise ValueError("duplicate task ID")
    for task in plan.tasks:
        if not set(task.writes) <= authorized:
            raise ValueError(f"unauthorized write scope for {task.id}")
        if not set(task.depends_on) <= by_id.keys():
            raise ValueError(f"unknown dependencies for {task.id}")
        if len(set(task.depends_on)) != len(task.depends_on):
            raise ValueError(f"duplicate dependencies for {task.id}")
    ordered: list[Task] = []
    complete: set[str] = set()
    while len(complete) < len(by_id):
        ready = [
            task
            for task in plan.tasks
            if task.id not in complete and set(task.depends_on) <= complete
        ]
        if not ready:
            raise ValueError("dependency cycle")
        ordered.extend(ready)
        complete.update(task.id for task in ready)
    return ordered


def overlaps(first: set[str], second: set[str]) -> bool:
    for left in first:
        for right in second:
            a, b = left.casefold(), right.casefold()
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


def batch(tasks: list[Task], completed: set[str], concurrency: int) -> list[Task]:
    selected: list[Task] = []
    writes: set[str] = set()
    for task in tasks:
        if task.id in completed or not set(task.depends_on) <= completed:
            continue
        if overlaps(set(task.writes), writes):
            continue
        selected.append(task)
        writes.update(task.writes)
        if len(selected) == concurrency:
            break
    return selected
