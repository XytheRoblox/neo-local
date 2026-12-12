from neo.providers.base import ProviderError
from neo.providers.openai_provider import OpenAIProvider


class OllamaProvider(OpenAIProvider):
    async def model(self, phase: str) -> str:
        override = self.config.planning_model if phase == "planning" else self.config.coding_model
        model = override or self.config.model
        if model != "auto":
            return model
        reply = await self.json("GET", "/models")
        choices = sorted(
            item["id"]
            for item in reply.get("data", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        )
        if not choices:
            raise ProviderError("Ollama reports no installed models")
        return choices[0]
