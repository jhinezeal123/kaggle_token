"""Concrete provider selection around the narrow NotebookEnv contracts."""
from __future__ import annotations

import json
from typing import Any
from agent_platform.ports.notebook_env import MonitorPolicy


class NotebookEnvRouter:
    def __init__(self, environments: dict[str, Any]) -> None:
        self._environments = {key.strip().lower(): value for key, value in environments.items()}
        if "local" not in self._environments:
            raise ValueError("A local NotebookEnv is required")

    def _for_provider(self, provider: str):
        try:
            return self._environments[provider.strip().lower()]
        except (AttributeError, KeyError) as exc:
            raise ValueError("No NotebookEnv is configured for this saved provider") from exc

    def _for_handle(self, handle: str):
        try:
            payload = json.loads(handle)
            adapter = payload.get("adapter")
        except (TypeError, ValueError):
            raise ValueError("Saved NotebookEnv handle is malformed")
        provider = {"local-v1": "local", "kaggle-v1": "kaggle"}.get(adapter)
        if provider is None:
            raise ValueError("Saved NotebookEnv handle names an unsupported adapter")
        return self._for_provider(provider)

    def prepare(self, bundle_ref: str, run_id: str, manifest_sha256: str,
                context: dict[str, Any] | None = None) -> str:
        provider = (context or {}).get("provider", "local")
        return self._for_provider(provider).prepare(bundle_ref, run_id, manifest_sha256, context)

    def submit(self, handle: str, before_submit=None): return self._for_handle(handle).submit(handle,before_submit=before_submit)
    def inspect(self, handle: str): return self._for_handle(handle).inspect(handle)
    def pull_logs(self, handle: str, cursor: str, limit: int, *, final: bool = False):
        return self._for_handle(handle).pull_logs(handle, cursor, limit, final=final)
    def request_cancel(self, handle: str): return self._for_handle(handle).request_cancel(handle)
    def collect(self, handle: str): return self._for_handle(handle).collect(handle)
    def collect_checkpoint(self, handle: str): return self._for_handle(handle).collect_checkpoint(handle)
    def monitor_policy(self, handle: str) -> MonitorPolicy:
        adapter=self._for_handle(handle)
        policy=getattr(adapter,"monitor_policy",None)
        return policy(handle) if callable(policy) else MonitorPolicy()
