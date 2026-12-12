"""Bound subprocess runtime and output, including cancellation of a process group."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Result:
    code: int
    output: str


class ProcessLimit(ValueError):
    pass


async def capture(
    argv: Sequence[str],
    timeout: float,
    ceiling: int,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: bytes | None = None,
    split_stderr: bool = False,
) -> Result:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if split_stderr else asyncio.subprocess.STDOUT,
    )

    async def read(stream: asyncio.StreamReader, limit: int) -> bytearray:
        output = bytearray()
        while block := await stream.read(8192):
            output.extend(block)
            if len(output) > limit:
                raise ProcessLimit("output byte limit exceeded")
        return output

    async def write() -> None:
        if proc.stdin is not None and stdin is not None:
            proc.stdin.write(stdin)
            try:
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    assert proc.stdout is not None
    output = asyncio.create_task(read(proc.stdout, ceiling))
    tasks = [
        output,
        asyncio.create_task(write()),
        asyncio.create_task(proc.wait()),
    ]
    if proc.stderr is not None:
        tasks.append(asyncio.create_task(read(proc.stderr, ceiling)))
    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(*tasks)
            assert proc.returncode is not None
            return Result(proc.returncode, output.result().decode(errors="replace"))
    finally:
        if not all(
            task.done() and not task.cancelled() and task.exception() is None for task in tasks
        ):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await proc.communicate()
