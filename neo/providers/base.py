from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

from neo.config import Config
from neo.memory.database import Store
from neo.metrics.tokens import estimate
from neo.schemas import Usage
from neo.verification.gate import Rejected


@dataclass(frozen=True)
class Request:
    prompt: str
    phase: str
    task_id: str
    attempt: int
    max_output: int


@dataclass(frozen=True)
class Response:
    text: str
    usage: Usage | None = None


class ProviderError(ValueError):
    def __init__(self, message: str, retry: bool = False):
        super().__init__(message)
        self.retry = retry


class Provider(Protocol):
    async def complete(self, request: Request) -> Response: ...


async def call(
    provider: Provider, request: Request, store: Store, run: str, key: str, config: Config
) -> Response:
    input_count = estimate(request.prompt)
    for transport in range(config.provider.transport_retries + 1):
        call_key = f"{key}:{transport}"
        if not store.reserve(
            run, call_key, request.phase, input_count + request.max_output, config.max_tokens
        ):
            raise Rejected("token_budget", "run token budget exhausted", retry=False)
        try:
            async with asyncio.timeout(config.provider.timeout):
                response = await provider.complete(request)
        except (ProviderError, TimeoutError) as error:
            if transport < config.provider.transport_retries and (
                isinstance(error, TimeoutError) or getattr(error, "retry", False)
            ):
                continue
            category = "timeout" if isinstance(error, TimeoutError) else "provider_error"
            evidence = "provider call timed out" if category == "timeout" else str(error)
            raise Rejected(category, evidence) from error
        usage = response.usage or Usage(input=input_count, output=estimate(response.text))
        store.tokens(run, call_key, usage)
        return response
    raise AssertionError("transport loop exhausted without returning")
