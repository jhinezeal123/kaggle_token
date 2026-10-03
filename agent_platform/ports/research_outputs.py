"""Small, shared output contracts for the three research roles."""
from __future__ import annotations

import ast
import json
from typing import Any


EDITABLE_WORKLOAD_RUNNER_REFERENCE: dict[str, Any] = {
    "context_fields": [
        "config", "input_dir", "output_dir", "run_id", "source_sha256", "data_sha256", "inputs",
        "task_subtype", "result_schema", "evaluation_sha256", "compatibility_sha256", "environment",
        "resume_state",
    ],
    "environment_fields": ["python", "device", "amp"],
    "output_directory": {
        "run": "context['output_dir'] is already the bundle/output directory; write files directly there.",
        "preflight": "preflight(context) receives the same context fields plus preflight=True, with temporary input_dir/output_dir paths rather than final bundle paths.",
        "pinned_path_rule": "For pinned output/NAME, write NAME under context['output_dir'] and return path NAME; the runner adds the output/ prefix when recording the artifact.",
        "artifact_paths": "Each artifacts item uses a safe relative path under context['output_dir']; never return an absolute path or append another output/ directory.",
    },
    "preflight_result": {
        "required": {"passed": True},
        "optional_fields": {"scope": "object", "checks": "object"},
    },
    "run_result": {
        "required_fields": {"measurements": "object", "payload": "object", "artifacts": "array of {kind, path} objects"},
        "etc_processing_example": {
            "measurements": {},
            "payload": {"rows": 3, "synthetic": False},
            "artifacts": [
                {"kind": "dataset", "path": "processed.csv"},
                {"kind": "summary", "path": "summary.json"},
                {"kind": "report", "path": "report.json"},
            ],
        },
        "etc_processing_rules": "ETC Processing requires dataset, summary and report artifacts plus integer payload.rows and boolean payload.synthetic. Measurements stay empty; do not report metrics or an official score. Preserve the request's pinned expected_outputs; the normal request pins output/processed.csv and output/report.json, and summary.json is also required by result_schema.",
    },
    "proposal_validation": "The research proposal path performs Python syntax and AST structure checks only; it does not execute proposed source or establish runtime acceptance.",
}


# Self-contained contract for a proposed TRAINING workload. It is deliberately
# separate from the ETC reference: a training proposal must know its registered
# metric, its explicitly synthetic scope and its hash-pinned checkpoint shape,
# and the reviewed ETC prompt contract stays byte-for-byte unchanged.
TRAINING_WORKLOAD_RUNNER_REFERENCE: dict[str, Any] = {
    "context_fields": [
        "config", "input_dir", "output_dir", "run_id", "source_sha256", "data_sha256", "inputs",
        "task_subtype", "result_schema", "evaluation_sha256", "compatibility_sha256", "environment",
        "resume_state",
    ],
    "environment_fields": ["python", "device", "amp"],
    "output_directory": {
        "run": "context['output_dir'] is already the bundle/output directory; write files directly there.",
        "preflight": "preflight(context) receives the same context fields plus preflight=True with temporary input_dir/output_dir paths; keep preflight scratch files there and never write them into the final bundle.",
        "pinned_path_rule": "For a pinned output/NAME, write NAME under context['output_dir'] and return path NAME; the runner adds the output/ prefix when recording the artifact.",
        "artifact_paths": "Each artifacts item uses a safe relative path under context['output_dir']; never return an absolute path or append another output/ directory.",
    },
    "preflight_result": {
        "required": {"passed": True},
        "optional_fields": {"scope": "object", "checks": "object"},
        "rule": "Exercise at most the first 5 steps in the isolated preflight scope, including one atomic checkpoint round-trip; return passed False instead of raising when the pinned configuration cannot run.",
    },
    "run_result": {
        "required_fields": {"measurements": "object", "payload": "object", "artifacts": "array of {kind, path} objects"},
        "training_example": {
            "measurements": {"mse": 0.032},
            "payload": {"steps": 40, "seed": 17, "history": [{"step": 1, "loss": 1.21}]},
            "artifacts": [
                {"kind": "checkpoint", "path": "checkpoint.json"},
                {"kind": "report", "path": "report.json"},
            ],
        },
        "training_rules": "measurements must carry exactly the pinned evaluation metric as one finite number: no other metric, no official score. This contract is explicitly synthetic, so never read a dataset file, install or download anything, or call a network service; stay CPU-only, stdlib-only and deterministic for the pinned seed.",
        "data_scope": "context['inputs'] describes synthetic data; context['config'] carries the pinned steps/seed/learning_rate/step_delay_seconds only.",
    },
    "checkpoint_record": {
        "required": True,
        "path": "checkpoint.json under context['output_dir']",
        "minimum_steps_before_first_write": 5,
        "json_shape": {"state": "object", "sha256": "sha256 of the canonical state JSON, json.dumps(state, sort_keys=True, separators=(',', ':'))"},
        "state_fields": ["schema_version", "step", "epoch", "model", "optimizer", "sampler_position", "config",
                         "code_sha256", "data_sha256", "evaluation_sha256", "compatibility_sha256", "environment"],
        "pin_rule": "state.code_sha256, state.data_sha256, state.evaluation_sha256 and state.compatibility_sha256 must be copied from context['source_sha256'], context['data_sha256'], context['evaluation_sha256'] and context['compatibility_sha256']; a checkpoint that disagrees with those pins is refused and can never be resumed.",
        "frequency": "write the checkpoint at least every 5 steps and at the final step",
        "resume_contract": "An owner-approved attempt that stopped FAILED or CANCELLED may be resumed only inside this same bounded local CPU contract: read context['resume_state'], verify its pins, continue from exactly state['step'] keeping the same state shape, and stay within the same total step limit. Saved source is not resume-compatible by itself and no other recipe may be mixed in; the resumed attempt runs the parent's frozen source and pinned inputs, never a later edit of research-proposals/ or of current resources.",
    },
    "proposal_validation": "The research proposal path performs Python syntax and AST structure checks only; it does not execute proposed source or establish runtime acceptance. A measured metric exists only after the owner-approved run actually executes.",
}


RESEARCH_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "planner": {
        "type": "object",
        "properties": {
            "objective": {"type": "string"},
            "scope": {"type": "string"},
            "change_summary": {"type": "string"},
        },
        "required": ["objective", "scope", "change_summary"],
        "additionalProperties": False,
    },
    "coder": {
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "minItems": 1,
                "maxItems": 100,
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "pattern": r"^(?:workload\.py|source/.+\.py)$"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["files"],
        "additionalProperties": False,
    },
    "analyst": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "recommendations": {
                "type": "array",
                "items": {"type": "string"},
            },
            "metrics": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
        "required": ["summary", "recommendations", "metrics"],
        "additionalProperties": False,
    },
}

_ROLE_INSTRUCTIONS = {
    "planner": (
        "Return exactly one JSON object with required string fields objective, scope, and change_summary. "
        "Do not add other fields, Markdown, or prose. Keep each field non-empty and within 4000 characters."
    ),
    "coder": (
        "Return exactly one JSON object with a required files object. Include the complete UTF-8 source for "
        "the root workload.py module and only optional Python helpers under source/. The workload module must "
        "define preflight(context) and run(context). Do not return a notebook, documentation, or other non-Python "
        "file. Each key is a relative proposed file path and each value is its complete source as a plain string, "
        "not base64. For Processing requests, follow the supplied runner_contract reference for the exact runner "
        "context, output directory, preflight response and run-result envelope. Do not claim the proposed source "
        "was executed or runtime-verified. "
        "Do not add other fields, Markdown, or prose."
    ),
    "analyst": (
        "Return exactly one JSON object with required fields summary (non-empty string), recommendations "
        "(array of at most 50 strings), and metrics (an empty object). Do not invent or report metric values: "
        "there is no measured run evidence. Do not add other fields, Markdown, or prose."
    ),
}

_ROLE_FIELDS = {
    "planner": {
        "required": ("objective", "scope", "change_summary"),
        "types": {"objective": "string", "scope": "string", "change_summary": "string"},
    },
    "coder": {
        "required": ("files",),
        "types": {"files": "array"},
    },
    "analyst": {
        "required": ("summary", "recommendations", "metrics"),
        "types": {"summary": "string", "recommendations": "array", "metrics": "object"},
    },
}


class ResearchOutputValidationError(ValueError):
    """A safe, structured diagnostic for a malformed role output."""

    def __init__(self, role: str, code: str, field: str, *,
                 expected_type: str | None = None, actual_type: str | None = None,
                 decode_position: int | None = None):
        self.role = role
        self.code = code
        self.field = field
        self.expected_type = expected_type
        self.actual_type = actual_type
        self.decode_position = decode_position
        super().__init__(f"{role} output validation failed ({code})")

    def diagnostic(self) -> dict[str, Any]:
        value: dict[str, Any] = {"role": self.role, "code": self.code, "field": self.field}
        if self.decode_position is not None:
            value["decode_position"] = self.decode_position
        else:
            value["expected_type"] = self.expected_type
            value["actual_type"] = self.actual_type
        return value


def research_output_schema(role: str) -> dict[str, Any] | None:
    """Return the typed schema for a research role, or None for other runtime roles."""
    return RESEARCH_OUTPUT_SCHEMAS.get(role)


def research_role_instruction(role: str) -> str:
    return _ROLE_INSTRUCTIONS.get(role, "")


def structured_role_instruction(role: str) -> str:
    """Describe the native structured-output wire shape without changing role semantics."""
    if role == "coder":
        return (
            "Return exactly one JSON object with a required files array. Include exactly one root workload.py "
            "module and only optional Python helper modules beneath source/. The workload.py module must define "
            "preflight(context) and run(context); do not return a notebook, documentation, or other non-Python file. "
            "Each item must contain exactly "
            "path (a non-empty relative path string) and content (the complete UTF-8 file content string); "
            "both fields are required and no other item fields are allowed. Return 1 to 100 items with unique paths. "
            "For Processing requests, follow the supplied runner_contract reference for the exact runner context, "
            "output directory, preflight response and run-result envelope. Do not claim the proposed source was "
            "executed or runtime-verified. "
            "This array is the native wire form for the existing RuntimeResult.files path-to-bytes map; do not "
            "return a files object or base64 content. Do not add other top-level fields, Markdown, or prose."
        )
    return research_role_instruction(role)


def structured_role_prompt(role: str, prompt: str) -> str:
    """Replace the generic role instruction with its native structured-output wire form."""
    generic = research_role_instruction(role)
    structured = structured_role_instruction(role)
    if not structured:
        return prompt
    if generic and prompt.startswith(generic):
        return structured + prompt[len(generic):]
    return f"{structured}\n\n{prompt}"


def coder_wire_files(value: dict[str, Any]) -> dict[str, str]:
    """Normalize the strict native Coder array into the shared semantic file mapping."""
    return {item["path"]: item["content"] for item in value["files"]}


def validate_editable_workload_files(files: dict[str, bytes]) -> None:
    """Check the generated workload source interface without importing or executing proposed code."""
    if "workload.py" not in files:
        raise ResearchOutputValidationError(
            "coder", "required_module_missing", "$.files",
            expected_type="root workload.py module", actual_type="missing",
        )

    for path in files:
        helper = (
            path.startswith("source/") and path.endswith(".py") and "\\" not in path
            and all(part not in {"", ".", ".."} for part in path.split("/"))
        )
        if path != "workload.py" and not helper:
            raise ResearchOutputValidationError(
                "coder", "unsupported_proposal_path", "$.files.path",
                expected_type="workload.py or source/*.py", actual_type="unsupported path",
            )

    for path, content in files.items():
        field = "$.files.workload.py" if path == "workload.py" else "$.files.source"
        try:
            source = content.decode("utf-8")
        except UnicodeDecodeError:
            raise ResearchOutputValidationError(
                "coder", "invalid_python_encoding", field,
                expected_type="UTF-8 Python source", actual_type="invalid encoding",
            ) from None
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError:
            raise ResearchOutputValidationError(
                "coder", "invalid_python_syntax", field,
                expected_type="valid Python syntax", actual_type="syntax error",
            ) from None
        if path != "workload.py":
            continue

        functions = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name, signature in (("preflight", "preflight(context)"), ("run", "run(context)")):
            function = functions.get(name)
            if not isinstance(function, ast.FunctionDef):
                raise ResearchOutputValidationError(
                    "coder", "missing_required_entrypoint", "$.files.workload.py",
                    expected_type="preflight(context) and run(context)", actual_type=f"missing {name}",
                )
            positional = function.args.posonlyargs + function.args.args
            required_positional = len(positional) - len(function.args.defaults)
            required_keyword_only = any(default is None for default in function.args.kw_defaults)
            accepts_one_context = bool(positional) or function.args.vararg is not None
            if not accepts_one_context or required_positional > 1 or required_keyword_only:
                raise ResearchOutputValidationError(
                    "coder", "invalid_entrypoint_signature", "$.files.workload.py",
                    expected_type=signature, actual_type="entrypoint cannot accept one context argument",
                )


def parse_research_output(role: str, text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ResearchOutputValidationError(role, "invalid_json", "$", decode_position=exc.pos) from None
    return validate_research_output(role, value)


def validate_research_output(role: str, value: Any) -> dict[str, Any]:
    """Validate only the known, narrow Planner/Coder/Analyst contracts."""
    contract = _ROLE_FIELDS.get(role)
    if contract is None:
        if not isinstance(value, dict):
            raise ResearchOutputValidationError(role, "wrong_type", "$", expected_type="object",
                                                actual_type=_type_name(value))
        return value
    if not isinstance(value, dict):
        raise ResearchOutputValidationError(role, "wrong_type", "$", expected_type="object",
                                            actual_type=_type_name(value))
    required = contract["required"]
    types = contract["types"]
    for key in required:
        if key not in value:
            raise ResearchOutputValidationError(role, "missing_field", _field_path(role, key),
                                                expected_type=types[key], actual_type="missing")
    allowed = set(types)
    if set(value) - allowed:
        raise ResearchOutputValidationError(role, "unexpected_field", "$",
                                            expected_type="object with declared fields", actual_type="object")
    for key, expected in types.items():
        if key not in value:
            continue
        item = value[key]
        if _type_name(item) != expected:
            raise ResearchOutputValidationError(role, "wrong_type", _field_path(role, key),
                                                expected_type=expected, actual_type=_type_name(item))
    if role == "coder":
        files = value["files"]
        if len(files) < 1 or len(files) > 100:
            raise ResearchOutputValidationError(role, "invalid_file_count", "$.files",
                                                expected_type="array with 1 to 100 entries",
                                                actual_type="empty array" if not files else "array")
        seen_paths: set[str] = set()
        for index, entry in enumerate(files):
            entry_path = f"$.files[{index}]"
            if not isinstance(entry, dict):
                raise ResearchOutputValidationError(role, "wrong_type", entry_path,
                                                    expected_type="object", actual_type=_type_name(entry))
            for key in ("path", "content"):
                if key not in entry:
                    raise ResearchOutputValidationError(role, "missing_field", f"{entry_path}.{key}",
                                                        expected_type="string", actual_type="missing")
            if set(entry) - {"path", "content"}:
                raise ResearchOutputValidationError(role, "unexpected_field", entry_path,
                                                    expected_type="object with declared fields", actual_type="object")
            for key in ("path", "content"):
                if not isinstance(entry[key], str):
                    raise ResearchOutputValidationError(role, "wrong_type", f"{entry_path}.{key}",
                                                        expected_type="string", actual_type=_type_name(entry[key]))
            if not entry["path"]:
                raise ResearchOutputValidationError(role, "invalid_path", f"{entry_path}.path",
                                                    expected_type="non-empty string", actual_type="empty string")
            if entry["path"] in seen_paths:
                raise ResearchOutputValidationError(role, "duplicate_file_path", "$.files",
                                                    expected_type="unique paths", actual_type="duplicate path")
            seen_paths.add(entry["path"])
    elif role == "analyst":
        for index, recommendation in enumerate(value["recommendations"]):
            if not isinstance(recommendation, str):
                raise ResearchOutputValidationError(role, "wrong_type", f"$.recommendations[{index}]",
                                                    expected_type="string", actual_type=_type_name(recommendation))
        if value["metrics"]:
            raise ResearchOutputValidationError(role, "metrics_not_allowed", "$.metrics",
                                                expected_type="empty object", actual_type="non-empty object")
    return value


def _field_path(role: str, key: str) -> str:
    if role == "planner" and key in {"objective", "scope", "change_summary"}:
        return f"$.{key}"
    if role == "coder" and key == "files":
        return "$.files"
    if role == "analyst" and key in {"summary", "recommendations", "metrics"}:
        return f"$.{key}"
    return "$"


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "unknown"
