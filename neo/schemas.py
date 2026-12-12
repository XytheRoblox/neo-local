"""Validated contracts at model, operator, and persistence boundaries."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def safe_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or not path.parts
        or value != path.as_posix()
        or any(
            part.lower() in {".", "..", ".git", ".neo"}
            or part.startswith("-")
            or part.endswith((" ", "."))
            for part in path.parts
        )
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in "\\:" for ch in value)
        or len(value.encode()) > 512
    ):
        raise ValueError("expected a canonical repository-relative file path")
    return value


def protected(path: str) -> bool:
    parts = PurePosixPath(path.lower()).parts
    protected_names = {
        ".gitattributes",
        ".gitignore",
        ".gitmodules",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        "tox.ini",
        "conftest.py",
        "neo.toml",
        "dockerfile",
        "makefile",
        "agents.md",
        "requirements.txt",
    }
    return any(
        part in protected_names
        or part.startswith((".", "test_", "requirements-", "dockerfile."))
        or part.endswith(("_test.py", ".lock"))
        or part in {"test", "tests", "spec", "specs", "verification"}
        for part in parts
    )


ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Task(Strict):
    id: ID
    objective: Short
    criteria: list[Short] = Field(min_length=1, max_length=20)
    writes: list[str] = Field(min_length=1, max_length=32)
    reads: list[str] = Field(default_factory=list, max_length=32)
    depends_on: list[ID] = Field(default_factory=list, max_length=24)
    max_attempts: int | None = Field(default=None, ge=1, le=12)
    max_tokens: int | None = Field(default=None, ge=128, le=2_000_000)
    max_seconds: int | None = Field(default=None, ge=1, le=3600)

    @field_validator("writes", "reads")
    @classmethod
    def paths(cls, values: list[str]) -> list[str]:
        checked = [safe_path(value) for value in values]
        if len({value.casefold() for value in checked}) != len(checked):
            raise ValueError("duplicate paths")
        return checked

    @model_validator(mode="after")
    def validate_scope(self) -> Task:
        if any(protected(path) for path in self.writes):
            raise ValueError("verification and configuration files are protected")
        return self


class Plan(Strict):
    tasks: list[Task] = Field(min_length=1, max_length=24)


class Edit(Strict):
    path: str
    content: str | None = Field(max_length=128_000)

    @field_validator("path")
    @classmethod
    def path_is_safe(cls, value: str) -> str:
        return safe_path(value)

    @field_validator("content")
    @classmethod
    def text_only(cls, value: str | None) -> str | None:
        if value is not None:
            if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in value) or "\x7f" in value:
                raise ValueError("binary or control data in edit")
            value.encode("utf-8")
        return value


class Proposal(Strict):
    edits: list[Edit] = Field(min_length=1, max_length=32)

    @field_validator("edits")
    @classmethod
    def unique_paths(cls, edits: list[Edit]) -> list[Edit]:
        if len({edit.path.casefold() for edit in edits}) != len(edits):
            raise ValueError("duplicate edit")
        return edits


class Usage(Strict):
    input: int = Field(default=0, ge=0)
    output: int = Field(default=0, ge=0)
    cached: int = Field(default=0, ge=0)
    estimated: bool = True


class Message(Strict):
    kind: Literal["assigned", "retry", "cancel"]
    attempt: int = Field(ge=1)
