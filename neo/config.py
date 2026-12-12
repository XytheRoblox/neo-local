"""Operator-owned, validated settings. No credentials are stored here."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from neo.schemas import Strict, safe_path


class ContextConfig(Strict):
    input_tokens: int = Field(default=8000, ge=256, le=128000)
    max_vaccines: int = Field(default=5, ge=0, le=20)
    vaccine_tokens: int = Field(default=500, ge=0, le=4000)
    ast: bool = True


class VerificationConfig(Strict):
    commands: list[list[str]] = Field(
        default_factory=lambda: [
            ["python", "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            ["ruff", "check", "."],
        ],
        min_length=1,
        max_length=20,
    )
    timeout: int = Field(default=60, ge=1, le=600)
    protected_paths: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("protected_paths")
    @classmethod
    def valid_protected_paths(cls, paths: list[str]) -> list[str]:
        return [safe_path(path) for path in paths]

    @field_validator("commands")
    @classmethod
    def valid_commands(cls, commands: list[list[str]]) -> list[list[str]]:
        if any(
            not cmd
            or len(cmd) > 64
            or not cmd[0]
            or any("\x00" in arg or len(arg) > 4096 for arg in cmd)
            for cmd in commands
        ):
            raise ValueError("invalid verification command argv")
        return commands


class SandboxConfig(Strict):
    image: str = Field(
        default="neo-local-verifier:local",
        max_length=251,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_./:@-]*$",
    )
    memory_mb: int = Field(default=512, ge=64, le=8192)
    cpu: float = Field(default=1.0, ge=0.1, le=8)
    pids: int = Field(default=64, ge=8, le=1024)
    output_bytes: int = Field(default=65536, ge=1024, le=1_000_000)


class ProviderConfig(Strict):
    name: Literal["mock", "ollama", "openai", "codex"] = "ollama"
    url: str = "http://localhost:11434/v1"
    model: str = "auto"
    planning_model: str | None = None
    coding_model: str | None = None
    analysis_model: str | None = None
    extraction_model: str | None = None
    timeout: int = Field(default=90, ge=1, le=600)
    max_output_tokens: int = Field(default=4096, ge=64, le=32000)
    transport_retries: int = Field(default=1, ge=0, le=3)

    @field_validator("url")
    @classmethod
    def safe_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or (
                url.scheme != "https"
                and (url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"})
            )
        ):
            raise ValueError("use HTTPS or a loopback HTTP provider URL")
        return value.rstrip("/")


class Config(Strict):
    concurrency: int = Field(default=3, ge=1, le=12)
    max_attempts: int = Field(default=4, ge=1, le=12)
    max_run_attempts: int = Field(default=24, ge=1, le=288)
    max_seconds: int = Field(default=600, ge=1, le=3600)
    max_tokens: int = Field(default=50000, ge=128, le=2_000_000)
    apply_verified_patches: bool = False
    quarantine_days: int = Field(default=14, ge=0, le=365)
    context: ContextConfig = Field(default_factory=ContextConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    provider: ProviderConfig = Field(default_factory=ProviderConfig)


def load_config(path: Path | None = None) -> Config:
    if path is None:
        path = Path("neo.toml")
        if not path.exists():
            return Config()
    with path.open("rb") as stream:
        return Config.model_validate(tomllib.load(stream))


def data_dir() -> Path:
    return Path(os.environ.get("NEO_HOME", "~/.local/share/neo-local")).expanduser().resolve()
