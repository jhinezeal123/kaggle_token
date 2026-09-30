from dataclasses import asdict
from datetime import datetime
from enum import Enum
import json

from agent_platform.domain.enums import ExperimentStatus, RunStatus


def encode(value):
    def default(item):
        if isinstance(item, datetime):
            return item.isoformat()
        if isinstance(item, Enum):
            return item.value
        raise TypeError(f"Cannot encode {type(item).__name__}")
    return json.loads(json.dumps(asdict(value), default=default, allow_nan=False))


def decode(cls, payload):
    data = json.loads(payload) if isinstance(payload, (str, bytes, bytearray)) else dict(payload)
    for key in ("created_at", "updated_at", "started_at", "finished_at"):
        if data.get(key):
            data[key] = datetime.fromisoformat(data[key])
    if cls.__name__ == "Run":
        data["status"] = RunStatus(data["status"])
    elif cls.__name__ == "Experiment":
        data["status"] = ExperimentStatus(data["status"])
    return cls(**data)
