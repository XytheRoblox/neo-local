"""Synthetic fixture shared by the offline benchmark and the calculator demo."""

from __future__ import annotations

import subprocess
from pathlib import Path

GOOD = """def add(a, b):
    return a + b


def subtract(a, b):
    return a - b


def multiply(a, b):
    return a * b


def divide(a, b):
    if b == 0:
        raise ValueError("division by zero")
    return a / b
"""
BROKEN = GOOD.replace("return a / b", "return a * b")
FIRST = GOOD.replace('raise ValueError("division by zero")', "return 0")


def tests_for(module: str) -> str:
    return f"""import pytest

from {module} import add, divide, multiply, subtract


def test_add():
    assert add(-3, 5) == 2
    assert add(0, 0) == 0


def test_subtract():
    assert subtract(-3, 5) == -8
    assert subtract(0, -7) == 7


def test_multiply():
    assert multiply(-2, -3) == 6
    assert multiply(0, 10**40) == 0


def test_divide():
    assert divide(8, -4) == -2
    assert divide(0, 3) == 0
    assert divide(1, 2) == 0.5


def test_divide_zero():
    with pytest.raises(ValueError, match="division by zero"):
        divide(2, 0)
"""


def proposal(path: str, content: str) -> dict:
    return {"edits": [{"path": path, "content": content}]}


def git_seed(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True)
    for name, text in files.items():
        file = repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "Trusted fixture")):
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Neo fixture",
                "-c",
                "user.email=fixture@localhost",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            check=True,
            capture_output=True,
        )
