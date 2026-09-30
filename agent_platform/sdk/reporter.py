"""Tiny notebook-side telemetry client.

No FastAPI/W&B/Kaggle dependency is required in the training notebook.
"""
from __future__ import annotations

import json
import os
import urllib.request


class NotebookReporter:
    def __init__(self, api_url: str, run_id: str, *, actor_id: str | None = None, token: str | None = None) -> None:
        self.api_url = api_url.rstrip("/")
        self.run_id = run_id
        self.actor_id = actor_id
        self.token = token

    @classmethod
    def from_env(cls) -> "NotebookReporter":
        return cls(
            os.environ["AI_LAB_API"],
            os.environ["AI_LAB_RUN_ID"],
            actor_id=os.environ.get("AI_LAB_ACTOR"),
            token=os.environ.get("AI_LAB_RUN_TOKEN"),
        )

    def report(
        self,
        *,
        current: int | None = None,
        total: int | None = None,
        progress: float | None = None,
        eta_seconds: int | None = None,
        metrics: dict[str, float] | None = None,
        primary_metric: str | None = None,
        notes: str | None = None,
    ) -> dict:
        if progress is None and current is not None and total:
            progress = current / total
        body = {
            "actor_id": self.actor_id,
            "progress": progress,
            "eta_seconds": eta_seconds,
            "metrics": metrics or {},
            "primary_metric": primary_metric,
            "notes": notes,
        }
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            f"{self.api_url}/v1/runs/{self.run_id}/heartbeat",
            data=data,
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
