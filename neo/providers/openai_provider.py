"""Bounded, cancellable OpenAI-compatible requests."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

from neo.config import ProviderConfig
from neo.providers.base import ProviderError, Request, Response
from neo.schemas import Usage


class OpenAIProvider:
    def __init__(self, config: ProviderConfig):
        self.config = config
        self.key = os.environ.get("OPENAI_API_KEY") if config.name == "openai" else None

    async def json(self, method: str, path: str, data: dict[str, Any] | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        try:
            async with (
                httpx.AsyncClient(timeout=self.config.timeout, trust_env=False) as client,
                client.stream(
                    method, self.config.url + path, json=data, headers=headers
                ) as response,
            ):
                if response.is_error:
                    code = response.status_code
                    raise ProviderError(
                        f"provider returned HTTP {code}", code in {429, 500, 502, 503, 504}
                    )
                if response.is_redirect:
                    raise ProviderError("provider returned an unexpected redirect")
                payload = bytearray()
                async for block in response.aiter_bytes():
                    payload.extend(block)
                    if len(payload) > 1_000_000:
                        raise ProviderError("provider response exceeds byte limit")
            result = json.loads(payload)
        except (httpx.TimeoutException, httpx.TransportError) as error:
            raise ProviderError("provider transport failed", retry=True) from error
        except (UnicodeError, ValueError) as error:
            if isinstance(error, ProviderError):
                raise
            raise ProviderError("provider returned malformed JSON") from error
        if not isinstance(result, dict):
            raise ProviderError("provider returned an invalid response envelope")
        return result

    async def model(self, phase: str) -> str:
        override = self.config.planning_model if phase == "planning" else self.config.coding_model
        model = override or self.config.model
        if model == "auto":
            raise ProviderError("configure an explicit model for the OpenAI-compatible provider")
        return model

    async def complete(self, request: Request) -> Response:
        model = await self.model(request.phase)
        reply = await self.json(
            "POST",
            "/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": request.prompt}],
                "max_tokens": request.max_output,
                "temperature": 0,
            },
        )
        try:
            content = reply["choices"][0]["message"]["content"]
            tokens = reply.get("usage")
            usage = (
                Usage(
                    input=tokens["prompt_tokens"],
                    output=tokens["completion_tokens"],
                    cached=(tokens.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                    estimated=False,
                )
                if tokens and "prompt_tokens" in tokens and "completion_tokens" in tokens
                else None
            )
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ProviderError("provider returned an invalid completion") from error
        if not isinstance(content, str):
            raise ProviderError("provider completion was not text")
        return Response(content, usage)
