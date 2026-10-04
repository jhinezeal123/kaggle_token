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
* reading is **bounded**: at most ``MAX_ROWS + 1`` values are pulled, so an oversized
  input is refused without iterating the rest of the file, and the reported
  ``rows_in_file`` is the real full count only when the whole file fit the bound;
* ``preflight(context)`` runs the same validation on a bounded sample and writes
  its own outputs only into the disposable preflight directory;
* ``run(context)`` processes the pinned file within the declared bound, validates
  every transformed value and every aggregate as **finite before writing anything**,
  and reports its own scope (rows in file vs rows used) instead of implying that a
  sampled subset competed;
* the file's provenance is the owner's own declaration (``config.synthetic_data``).
  A pinned file proves nothing about where its rows came from, so this module never
  infers it;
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
PROVENANCE = "owner-declared"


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
    # Provenance is the owner's declaration and is required: pinning a file says nothing
    # about where its rows came from, so a default would be an invented claim.
    synthetic_data = config.get("synthetic_data")
    if type(synthetic_data) is not bool:
        raise ValueError("Declare config.synthetic_data as true or false: only the owner can say whether the "
                         "pinned file is real-world data or sample/synthetic data")
    return column.strip(), transform, max_rows, float(delay), synthetic_data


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
    """Read finite numbers from one declared column, stopping at the declared bound.

    ``limit`` bounds how much of the file this call may use: reading stops as soon as
    ``limit + 1`` values were seen. A caller can therefore refuse an oversized input
    without iterating the rest of the file, and a bounded read is never mistaken for
    the whole file. Every malformed row inside the bound is still refused.
    """
    rows = []
    bound = None if limit is None else limit + 1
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
            if bound is not None and len(rows) >= bound:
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


def _ensure_finite(values, label):
    """Refuse a non-finite result with an explanation instead of writing inf or nan."""
    for position, value in enumerate(values, start=1):
        if not math.isfinite(value):
            raise ValueError(f"{label} produced the non-finite value {value!r} at position {position}; "
                             "choose an input and transform whose results stay finite")
    return values


def _aggregates(values, transformed):
    """Every number the summary will report, validated as finite before it is written."""
    return _ensure_finite([min(values), max(values), sum(values) / len(values), min(transformed),
                           max(transformed), sum(transformed)], "Aggregating the processed rows")


def _scope(context, entry, column, transform, synthetic_data, rows_in_file, rows_used):
    return {"pinned_input": entry.get("path"), "input_root": str(context.get("input_dir")),
            "column": column, "transform": transform, "rows_in_file": rows_in_file, "rows_used": rows_used,
            "subset_used": rows_used < rows_in_file, "sampled_subset": False,
            "synthetic_data": synthetic_data, "provenance": PROVENANCE,
            "data_sha256": context.get("data_sha256"), "scope_note": (
                "Full pinned file processed." if rows_used == rows_in_file
                else f"First {rows_used} of {rows_in_file} pinned rows used per config.max_rows.")}


def _write_processed(context, out, column, transform, used, transformed, delay):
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


def preflight(context):
    """Same validation as the main run, bounded to a small sample, isolated outputs."""
    column, transform, _max_rows, _delay, synthetic_data = _config(context)
    path, entry = _pinned_input(context)
    scope = {"column": column, "transform": transform, "pinned_input": entry.get("path"),
             "synthetic_data": synthetic_data, "provenance": PROVENANCE, "rows_checked": 0}
    try:
        sample = _read_rows(path, column, limit=PREFLIGHT_ROWS)
        # The read returns one row more than the bound so an oversized file is detectable;
        # the bounded sample itself stays exactly PREFLIGHT_ROWS rows.
        sample = sample[:PREFLIGHT_ROWS]
        transformed = _ensure_finite(_transform(sample, transform), f"Transform {transform!r} on the bounded sample")
        _aggregates(sample, transformed)
    except ValueError as exc:
        return {"passed": False, "scope": scope, "reason": str(exc)}
    out = Path(context["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    _atomic_json(out / "preflight-summary.json", {"schema_version": 1, "column": column, "transform": transform,
                                                  "rows_checked": len(sample), "finite_transformed_values": len(transformed),
                                                  "synthetic_data": synthetic_data, "provenance": PROVENANCE,
                                                  "pinned_input": entry.get("path")})
    return {"passed": True,
            "scope": {**scope, "rows_checked": len(sample), "bounded_sample": len(sample) <= PREFLIGHT_ROWS},
            "checks": {"pinned_file_present": True, "declared_column_present": True, "finite_values": True,
                       "finite_transformed_values": True, "finite_aggregates": True}}


def run(context):
    """Process the pinned file within the declared bounds and write the declared outputs."""
    column, transform, max_rows, delay, synthetic_data = _config(context)
    path, entry = _pinned_input(context)
    # Bounded read: at most MAX_ROWS + 1 values, so an oversized file is refused without
    # iterating the rest of it, and rows_in_file is the true full count only when the file
    # finished inside the bound.
    values = _read_rows(path, column, limit=MAX_ROWS)
    if len(values) > MAX_ROWS:
        raise ValueError(f"Pinned input exceeds the {MAX_ROWS} row local limit; declare a smaller input file")
    used = values[:max_rows]
    transformed = _ensure_finite(_transform(used, transform), f"Transform {transform!r}")
    minimum, maximum, mean, transformed_minimum, transformed_maximum, transformed_total = _aggregates(used, transformed)
    scope = _scope(context, entry, column, transform, synthetic_data, len(values), len(used))
    summary = {"rows": len(used), "rows_in_file": len(values), "subset_used": scope["subset_used"],
               "column": column, "transform": transform, "synthetic": synthetic_data, "provenance": PROVENANCE,
               "minimum": minimum, "maximum": maximum, "mean": mean,
               "transformed_minimum": transformed_minimum, "transformed_maximum": transformed_maximum,
               "transformed_total": transformed_total, "scope": scope}
    report = {"task_subtype": context.get("task_subtype", "Processing"), "input": entry.get("path"),
              "operation": f"{transform} of the declared column on the pinned file", "result": summary}
    payload = {"rows": len(used), "synthetic": synthetic_data, "column": column, "transform": transform,
               "rows_in_file": len(values), "subset_used": scope["subset_used"],
               "scope_note": scope["scope_note"], "provenance": PROVENANCE}
    # Only now, with every emitted number already validated, are the artifacts written.
    out = Path(context["output_dir"])
    out.mkdir(parents=True, exist_ok=True)
    _write_processed(context, out, column, transform, used, transformed, delay)
    _atomic_json(out / "summary.json", summary)
    _atomic_json(out / "report.json", report)
    artifacts = [{"kind": "dataset", "path": "processed.csv"},
                 {"kind": "summary", "path": "summary.json"},
                 {"kind": "report", "path": "report.json"}]
    return {"measurements": {}, "payload": payload, "artifacts": artifacts}
