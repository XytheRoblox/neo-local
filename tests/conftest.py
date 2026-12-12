from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from neo.config import Config
from neo.sandbox.docker_runner import SandboxError, check


@pytest.fixture
def config() -> Config:
    return Config.model_validate(
        {
            "provider": {"name": "mock", "transport_retries": 0, "timeout": 3},
            "verification": {
                "commands": [
                    ["python", "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
                ],
                "timeout": 10,
            },
            "max_seconds": 60,
        }
    )


@pytest.fixture(scope="session")
def docker_image() -> str:
    if not shutil.which("docker"):
        pytest.skip("Docker unavailable")
    try:
        return asyncio.run(check(Config().sandbox))
    except SandboxError as error:
        pytest.skip(str(error))


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"
