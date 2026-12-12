"""Per-response token accounting from the Codex app-server protocol."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from neo.providers.base import ProviderError
from neo.providers.codex import isolated_auth
from neo.sandbox.process import capture
from neo.sandbox.worktree import atomic_save

MODEL = "gpt-6.2-sol"
EFFORT = "low"
TOKEN_FIELDS = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")


@dataclass
class Meter:
    checkpoint: Path | None = None
    responses: dict[str, dict[str, int] | None] = field(default_factory=dict)
    cumulative: dict[str, int] | None = None
    errors: list[str] = field(default_factory=list)

    def usage(self) -> dict[str, int]:
        return {
            key: sum(call[key] for call in self.responses.values() if call is not None)
            for key in TOKEN_FIELDS
        }

    def reconciled(self) -> bool:
        return (
            bool(self.responses)
            and all(call is not None for call in self.responses.values())
            and self.cumulative is not None
            and all(self.cumulative[key] == value for key, value in self.usage().items())
        )

    def persist(self) -> None:
        if self.checkpoint is not None:
            atomic_save(
                self.checkpoint,
                json.dumps(
                    {
                        "calls": self.responses,
                        "thread_total": self.cumulative,
                    }
                ).encode(),
            )


@dataclass
class MeteredTurn:
    meter: Meter
    status: str
    message: str
    solution: str | None


class AppServer:
    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process

    async def send(self, value: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **value}) + "\n").encode())
        await self.process.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        data = await self.process.stdout.readline()
        if not data:
            raise ProviderError("Codex app-server exited unexpectedly")
        return json.loads(data)

    async def request(self, id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        await self.send({"id": id, "method": method, "params": params})
        while True:
            entry = await self.receive()
            if entry.get("id") == id:
                if "error" in entry:
                    raise ProviderError(f"Codex rejected {method}: {entry['error'].get('code')}")
                return entry["result"]


def permission_config(stock: bool) -> str:
    mode = "write" if stock else "read"
    return f'''model = "{MODEL}"
model_reasoning_effort = "{EFFORT}"
default_permissions = "benchmark"
approval_policy = "never"
web_search = "disabled"
[features]
shell_tool = {str(stock).lower()}
multi_agent = false
multi_agent_v2 = false
[permissions.benchmark.filesystem]
":root" = "deny"
":minimal" = "read"
[permissions.benchmark.filesystem.":workspace_roots"]
"." = "{mode}"
[permissions.benchmark.network]
enabled = false
'''


async def verify_sandbox(executable: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="neo-humaneval-sandbox-check-") as directory:
        home = Path(directory).resolve()
        workspace = home / "workspace"
        workspace.mkdir()
        sentinel = home / "auth.json"
        sentinel.write_text("benchmark probe")
        (home / "config.toml").write_text(permission_config(True))
        result = await capture(
            [
                str(executable),
                "sandbox",
                "--permission-profile",
                "benchmark",
                "--",
                "/bin/sh",
                "-c",
                'test ! -r "$1" && test ! -w "$1" && touch sandbox-probe',
                "probe",
                str(sentinel),
            ],
            15,
            5000,
            cwd=workspace,
            env={"HOME": str(home), "CODEX_HOME": str(home), "PATH": "/usr/bin:/bin"},
        )
        if result.code or not (workspace / "sandbox-probe").exists():
            raise ProviderError(
                "Codex sandbox did not isolate credentials and permit workspace edits"
            )


async def execute(
    executable: Path,
    instruction: str,
    meter: Meter,
    *,
    stock: bool,
    timeout: float,
    budget: int,
    initial: str | None = None,
) -> MeteredTurn:
    with tempfile.TemporaryDirectory(prefix="neo-humaneval-codex-") as directory:
        home = Path(directory).resolve()
        scratch, workspace = home / "tmp", home / "workspace"
        scratch.mkdir()
        workspace.mkdir()
        solution = workspace / "solution.py"
        if initial is not None:
            solution.write_text(initial)
        auth = home / "auth.json"
        fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(isolated_auth(), stream)
        (home / "config.toml").write_text(permission_config(stock))
        with (home / "process-stderr").open("wb") as stderr:
            process = await asyncio.create_subprocess_exec(
                str(executable),
                "app-server",
                "--listen",
                "stdio://",
                cwd=workspace,
                start_new_session=True,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                limit=4_000_000,
                env={
                    "HOME": str(home),
                    "CODEX_HOME": str(home),
                    "TMPDIR": str(scratch),
                    "PATH": "/usr/bin:/bin",
                    "LANG": "en_US.UTF-8",
                },
            )
        client = AppServer(process)
        message, status = "", "provider_error"
        try:
            async with asyncio.timeout(timeout):
                await client.request(
                    1,
                    "initialize",
                    {
                        "clientInfo": {"name": "neo_humaneval", "version": "1"},
                        "capabilities": {"experimentalApi": True, "requestAttestation": False},
                    },
                )
                await client.send({"method": "initialized"})
                start = await client.request(
                    2,
                    "thread/start",
                    {
                        "model": MODEL,
                        "allowProviderModelFallback": False,
                        "cwd": str(workspace),
                        "runtimeWorkspaceRoots": [str(workspace)],
                        "approvalPolicy": "never",
                        "permissions": "benchmark",
                        "experimentalRawEvents": True,
                        "ephemeral": True,
                    },
                )
                if start["model"] != MODEL:
                    raise ProviderError("Codex selected a different benchmark model")
                thread = start["thread"]["id"]
                await client.send(
                    {
                        "id": 3,
                        "method": "turn/start",
                        "params": {
                            "threadId": thread,
                            "input": [{"type": "text", "text": instruction, "text_elements": []}],
                            "model": MODEL,
                            "effort": EFFORT,
                            "serviceTierForTurn": "default",
                        },
                    }
                )
                interrupted = False
                while True:
                    entry = await client.receive()
                    method, params = entry.get("method"), entry.get("params") or {}
                    if entry.get("id") == 3 and "error" in entry:
                        raise ProviderError("Codex rejected the benchmark turn")
                    if method == "rawResponse/completed":
                        meter.responses[params["responseId"]] = params["usage"]
                        meter.persist()
                        usage = meter.usage()
                        if (
                            usage["inputTokens"] + usage["outputTokens"] > budget
                            and not interrupted
                        ):
                            interrupted = True
                            await client.send(
                                {
                                    "id": 4,
                                    "method": "turn/interrupt",
                                    "params": {
                                        "threadId": thread,
                                        "turnId": params["turnId"],
                                    },
                                }
                            )
                    elif method == "thread/tokenUsage/updated":
                        meter.cumulative = params["tokenUsage"]["total"]
                        meter.persist()
                    elif method == "item/completed" and params["item"]["type"] == "agentMessage":
                        message = params["item"]["text"]
                    elif method == "turn/completed":
                        status = "token_budget" if interrupted else params["turn"]["status"]
                        break
                    elif method and "id" in entry:
                        await client.send(
                            {
                                "id": entry["id"],
                                "error": {
                                    "code": -32601,
                                    "message": "Interactive requests disabled for benchmark",
                                },
                            }
                        )
        except TimeoutError:
            status = "timeout"
        except (ProviderError, ValueError, OSError, KeyError) as error:
            meter.errors.append(
                str(error) if isinstance(error, ProviderError) else type(error).__name__
            )
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await process.communicate()
        content = None
        if (
            stock
            and solution.is_file()
            and not solution.is_symlink()
            and solution.stat().st_size <= 128_000
        ):
            content = solution.read_text()
        return MeteredTurn(meter, status, message, content)
