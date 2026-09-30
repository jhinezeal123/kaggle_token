from agent_platform.application.errors import ProviderNotFoundError
from agent_platform.ports.compute import ComputeProvider


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, ComputeProvider] = {}

    def register(self, provider: ComputeProvider) -> None:
        key = provider.name.strip().lower()
        if not key:
            raise ValueError("provider name cannot be empty")
        self._providers[key] = provider

    def get(self, name: str) -> ComputeProvider:
        try:
            return self._providers[name.strip().lower()]
        except KeyError as exc:
            raise ProviderNotFoundError(f"compute provider not registered: {name}") from exc

    def names(self) -> list[str]:
        return sorted(self._providers)
