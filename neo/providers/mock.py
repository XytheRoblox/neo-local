"""Scripted provider for offline tests. Script selection depends on durable attempt number."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from neo.providers.base import ProviderError, Request, Response


class MockProvider:
    def __init__(self, script: dict[str, list[Any]]):
        self.script = script

    @classmethod
    def load(cls, file: Path) -> MockProvider:
        if file.stat().st_size > 2_000_000:
            raise ValueError("mock script too large")
        script = json.loads(file.read_text())
        if not isinstance(script, dict) or any(
            not isinstance(items, list) or not items for items in script.values()
        ):
            raise ValueError("mock script must map task IDs to nonempty response arrays")
        return cls(script)

    async def complete(self, request: Request) -> Response:
        responses = self.script.get(request.task_id)
        if not responses:
            raise ProviderError(f"mock has no scripted response for {request.task_id}")
        result = responses[min(request.attempt - 1, len(responses) - 1)]
        if isinstance(result, dict) and result.get("mock_error") == "timeout":
            await asyncio.sleep(3600)
        if isinstance(result, dict) and result.get("mock_error") == "provider":
            raise ProviderError("scripted provider error")
        return Response(result if isinstance(result, str) else json.dumps(result))
