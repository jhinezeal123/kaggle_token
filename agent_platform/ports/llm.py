from typing import Any, Protocol


class StructuredLLM(Protocol):
    """Minimal LLM dependency for Coordinator/Analysis agents.

    Adapters are responsible for provider-specific tool calling and validation.
    """

    def generate_json(
        self,
        *,
        system: str,
        user: str,
        json_schema: dict[str, Any],
    ) -> dict[str, Any]: ...
