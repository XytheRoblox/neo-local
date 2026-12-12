"""Container-only execution for proposed source."""

from __future__ import annotations

import asyncio
import csv
import io
import os
import uuid
from pathlib import Path

from neo.config import SandboxConfig
from neo.sandbox.process import ProcessLimit, Result, capture


class SandboxError(ValueError):
    pass


def container_name(owner: str) -> str:
    return "neo-local-" + owner


async def cleanup(name: str) -> None:
    try:
        await capture(["docker", "rm", "-f", name], 10, 2048)
    except (FileNotFoundError, TimeoutError, ProcessLimit):
        pass


async def check(config: SandboxConfig) -> str:
    try:
        host = os.environ.get("DOCKER_HOST")
        if os.environ.get("DOCKER_CONTEXT") or not host:
            context = await capture(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                10,
                4096,
            )
            host = context.output.strip() if context.code == 0 else ""
        if not host.startswith("unix://"):
            raise SandboxError("verification requires a local Docker Unix socket")
        result = await capture(
            ["docker", "image", "inspect", "--format", "{{.Id}}", config.image], 10, 4096
        )
    except (FileNotFoundError, TimeoutError, ProcessLimit) as error:
        raise SandboxError("Docker or local verifier image is unavailable") from error
    image = result.output.strip()
    if result.code or not image.startswith("sha256:") or len(image) != 71:
        raise SandboxError("Docker or local verifier image is unavailable")
    return image


async def run(
    source: Path,
    argv: list[str],
    config: SandboxConfig,
    timeout: float,
    *,
    image: str | None = None,
    name: str | None = None,
) -> Result:
    image = image or await check(config)
    name = name or container_name(uuid.uuid4().hex)
    mount = io.StringIO()
    csv.writer(mount, lineterminator="").writerow(
        [
            "type=bind",
            f"source={source}",
            "target=/workspace",
            "readonly",
        ]
    )
    command = [
        "docker",
        "create",
        "--init",
        "--pull=never",
        "--name",
        name,
        "--label",
        "org.neo-local.verification=1",
        "--network=none",
        "--read-only",
        "--user",
        "65534:65534",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        f"{config.memory_mb}m",
        "--memory-swap",
        f"{config.memory_mb}m",
        "--cpus",
        str(config.cpu),
        "--pids-limit",
        str(config.pids),
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--ulimit",
        "nofile=256:256",
        "--log-driver",
        "none",
        "--mount",
        mount.getvalue(),
        "--workdir",
        "/workspace",
        "--env",
        "HOME=/tmp",
        "--env",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "RUFF_NO_CACHE=true",
        "--entrypoint",
        argv[0],
        image,
        *argv[1:],
    ]
    try:
        async with asyncio.timeout(timeout):
            created = await capture(command, timeout, 8192)
            if created.code:
                raise SandboxError("Docker could not create the verifier")
            result = await capture(
                ["docker", "start", "--attach", name], timeout, config.output_bytes
            )
        if result.code == 125:
            raise SandboxError("Docker could not start the verifier")
        if result.code in {126, 127}:
            raise SandboxError("configured verifier command could not be executed")
        return result
    finally:
        await asyncio.shield(cleanup(name))
