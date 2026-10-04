"""Editable example workload for an owner-declared local Python project.

This is a **user workload**, not platform machinery. The runner copies it verbatim
into the immutable run bundle and imports it, then calls ``preflight(context)`` and
``run(context)``. Copy or edit this file to declare your own pinned CSV column,
finite transform and declared outputs; the protected notebook cells, the bundle
manifest and the harness stay frozen and are never edited here.

Contract notes that this module demonstrates honestly:

* it reads **only** the pinned data file bundled from the workspace data resource
  (``context["inputs"]["files"]`` + ``context["input_dir"]``) and refuses to run
  when no file was pinned - it never substitutes generated or synthetic data;
* ``preflight(context)`` runs the same validation on a bounded sample and writes
  its own outputs only into the disposable preflight directory;
* ``run(context)`` processes the full pinned file, writes bounded declared outputs
  and reports its own scope (rows in file vs rows used) instead of implying that a
  sampled subset competed;
* ``measurements`` stays empty: a processing task has no registered metric, and no
  score, checkpoint or training claim is invented.
"""
from __future__ import annotations

import csv
import json
import math
import os
import tempfile
import time
from pathlib import Path

TRANSFORMS = ("normalize", "running_total")
MAX_ROWS = 100_000
PREFLIGHT_ROWS = 5
MAX_DELAY_SECONDS = 60.0


def _atomic_json(target, value):
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, allow_nan=False)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _telemetry(context, progress):
    value = {"schema_version": 1, "run_id": context.get("run_id"), "source_sha256": context.get("source_sha256"),
             "progress": progress, "metrics": {}, "observed_at": time.time()}
    target = Path(context["output_dir"]) / "telemetry.jsonl"
    data = (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("Short write while recording workload telemetry")
    finally:
        os.close(fd)


def _config(context):
    """Read the declared configuration. Nothing about the work is guessed."""
    config = context.get("config")
    if not isinstance(config, dict):
        raise ValueError("Workload config must be a JSON object")
    column = config.get("column")
    if not isinstance(column, str) or not column.strip():
        raise ValueError("Declare the pinned CSV column to process as config.column")
    transform = config.get("transform", "normalize")
    if transform not in TRANSFORMS:
        raise ValueError("config.transform must be one of: " + ", ".join(TRANSFORMS))
    max_rows = config.get("max_rows", MAX_ROWS)
    if type(max_rows) is not int or not 1 <= max_rows <= MAX_ROWS:
        raise ValueError(f"config.max_rows must be an integer between 1 and {MAX_ROWS}")
    delay = config.get("delay_seconds", 0)
    if type(delay) not in (int, float) or isinstance(delay, bool) or not 0 <= delay <= MAX_DELAY_SECONDS:
        raise ValueError(f"config.delay_seconds must be a number between 0 and {MAX_DELAY_SECONDS}")
    return column.strip(), transform, max_rows, float(delay)


def _pinned_input(context):
    """The one pinned data file this workload reads. There is no synthetic fallback."""
    inputs = context.get("inputs")
    files = inputs.get("files", []) if isinstance(inputs, dict) else []
    if not files:
        raise ValueError("This project workload requires a pinned data file: declare the workspace data resource path before starting the run")
    entry = files[0]
    relative = entry.get("path") if isinstance(entry, dict) else None
    if not isinstance(relative, str) or not relative.startswith("input/"):
        raise ValueError("The bundled pinned input entry is malformed")
    path = Path(context["input_dir"]) / relative.split("/", 1)[1]
    if not path.is_file():
        raise ValueError("The pinned input file is missing from the run bundle")
    return path, entry


def _read_rows(path, column, limit=None):
    """Read finite numbers from one declared column; every malformed row is refused."""
    rows = []
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        if column not in fields:
            raise ValueError(f"Pinned input is missing the declared column {column!r}; available columns: {', '.join(fields) or 'none'}")
        for index, row in enumerate(reader, start=1):
            text = str(row.get(column, "")).strip()
            if not text:
                raise ValueError(f"Pinned input row {index} has an empty {column!r} value")
            try:
                value = float(text)
            except ValueError as exc:
                raise ValueError(f"Pinned input row {index} has a non-numeric {column!r} value") from exc
            if not math.isfinite(value):
                raise ValueError(f"Pinned input row {index} has a non-finite {column!r} value")
            rows.append(value)
            if limit is not None and len(rows) >= limit:
                break
    if not rows:
        raise ValueError("Pinned input has no data rows")
    return rows


def _transform(values, name):
    """A finite, deterministic transform; no randomness and no framework dependency."""
    if name == "normalize":
        scale = max(abs(value) for value in values)
        if scale == 0:
            raise ValueError("normalize needs at least one non-zero pinned value")
        return [value / scale for value in values]
    total = 0.0
    running = []
    for value in values:
        total += value
        running.append(total)
    return running


def _scope(context, path, entry, column, transform, rows_in_file, rows_used):
    return {"pinned_input": entry.get("path"), "input_root": str(context.get("input_dir")),
            "column": column, "transform": transform, "rows_in_file": rows_in_file, "rows_used": rows_used,
            "subset_used": rows_used < rows_in_file, "sampled_subset": False,
            "data_sha256": context.get("data_sha256"), "scope_note": (
                "Full pinned file processed." if rows_used == rows_in_file
                else f"First {rows_used} of {rows_in_file} pinned rows used per config.max_rows.")}


def preflight(context):
    """Same validation as the main run, bounded to a small sample, isolated outputs."""
    column, transform, _max_rows, _delay = _config(context)
    path, entry = _pinned_input(context)
    try:
        sample = _read_rows(path, column, limit=PREFLIGHT_ROWS)
        transformed = _transform(sample, transform)
    except ValueError as exc:
        return {"passed": False, "scope": {"column": column, "transform": transform,
                                           "pinned_input": entry.get("path"), "rows_checked": 0},
                "reason": str(exc)}
    out = Path(context["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    _atomic_json(out / "preflight-summary.json", {"schema_version": 1, "column": column, "transform": transform,
                                                  "rows_checked": len(sample), "finite_transformed_values": len(transformed),
                                                  "pinned_input": entry.get("path")})
    return {"passed": True, "scope": {"column": column, "transform": transform, "pinned_input": entry.get("path"),
                                     "rows_checked": len(sample), "bounded_sample": len(sample) <= PREFLIGHT_ROWS},
            "checks": {"pinned_file_present": True, "declared_column_present": True, "finite_values": True}}


def run(context):
    """Process the full pinned file and write the declared bounded outputs."""
    column, transform, max_rows, delay = _config(context)
    path, entry = _pinned_input(context)
    out = Path(context["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    values = _read_rows(path, column)
    if len(values) > MAX_ROWS:
        raise ValueError(f"Pinned input exceeds the {MAX_ROWS} row local limit")
    used = values[:max_rows]
    transformed = _transform(used, transform)
    scope = _scope(context, path, entry, column, transform, len(values), len(used))
    target = out / "processed.csv"
    fd, tmp = tempfile.mkstemp(dir=out, prefix=target.name, suffix=".tmp")
    os.close(fd)
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["row", column, f"{column}_{transform}"])
            for index, (value, changed) in enumerate(zip(used, transformed), start=1):
                writer.writerow([index, f"{value:.6f}", f"{changed:.6f}"])
                if index % 1000 == 0 or index == len(used):
                    _telemetry(context, 0.2 + 0.8 * index / len(used))
                if delay:
                    time.sleep(delay / len(used))
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    summary = {"rows": len(used), "rows_in_file": len(values), "subset_used": scope["subset_used"],
               "column": column, "transform": transform, "synthetic": False,
               "minimum": min(used), "maximum": max(used), "mean": sum(used) / len(used),
               "transformed_minimum": min(transformed), "transformed_maximum": max(transformed),
               "transformed_total": sum(transformed), "scope": scope}
    _atomic_json(out / "summary.json", summary)
    report = {"task_subtype": context.get("task_subtype", "Processing"), "input": entry.get("path"),
              "operation": f"{transform} of the declared column on the pinned file", "result": summary}
    _atomic_json(out / "report.json", report)
    payload = {"rows": len(used), "synthetic": False, "column": column, "transform": transform,
               "rows_in_file": len(values), "subset_used": scope["subset_used"], "scope_note": scope["scope_note"]}
    artifacts = [{"kind": "dataset", "path": "processed.csv"},
                 {"kind": "summary", "path": "summary.json"},
                 {"kind": "report", "path": "report.json"}]
    return {"measurements": {}, "payload": payload, "artifacts": artifacts}
