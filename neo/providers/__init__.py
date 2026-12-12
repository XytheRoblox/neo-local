from pathlib import Path

from neo.config import ProviderConfig
from neo.providers.base import Provider
from neo.providers.codex import CodexProvider
from neo.providers.mock import MockProvider
from neo.providers.ollama import OllamaProvider
from neo.providers.openai_provider import OpenAIProvider


def load(config: ProviderConfig, script: Path | None = None) -> Provider:
    if config.name == "mock":
        if script is None:
            raise ValueError("--mock-script is required for the mock provider")
        return MockProvider.load(script)
    if config.name == "ollama":
        return OllamaProvider(config)
    if config.name == "openai":
        return OpenAIProvider(config)
    return CodexProvider(config)
