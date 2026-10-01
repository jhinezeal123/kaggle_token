"""Pure compatibility verdict for two persisted run snapshots."""
from __future__ import annotations
import json

def _stable(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)

def compare_runs(left,right):
    a=left.spec_snapshot.get("execution_spec",{});b=right.spec_snapshot.get("execution_spec",{})
    ae=a.get("evaluation",{});be=b.get("evaluation",{})
    reasons=[]
    if left.status.value!="SUCCEEDED" or right.status.value!="SUCCEEDED":reasons.append("Both runs must have verified success")
    if a.get("notebook_type")!=b.get("notebook_type") or a.get("task_subtype")!=b.get("task_subtype"):reasons.append("Notebook type or task subtype differs")
    if (a.get("data_path_sha256"),a.get("data_spec"))!=(b.get("data_path_sha256"),b.get("data_spec")):reasons.append("Pinned input bytes or data interpretation differs")
    if a.get("notebook_type")=="TRAINING":
        keys=("schema","version","metric","direction","dataset","split","scope","seed","synthetic_data_policy")
        if any(ae.get(key)!=be.get(key) for key in keys):reasons.append("Evaluation schema, metric, direction, data, split, scope or seed differs")
        if left.primary_metric_name!=right.primary_metric_name:reasons.append("Primary metric differs")
    comparable=not reasons and a.get("notebook_type")=="TRAINING"
    return {"comparable":comparable,"reason":("Same evaluation and pinned input; code/config variants remain comparable" if comparable else ("ETC outputs have no registered metric for score comparison" if not reasons else "; ".join(reasons))),
        "left_run_id":left.id,"right_run_id":right.id,"metric":left.primary_metric_name if comparable else None,
        "source_changed":a.get("source_sha256")!=b.get("source_sha256"),
        "config_changed":_stable(a.get("config",{}))!=_stable(b.get("config",{})),
        "helpers_changed":_stable(a.get("source_hashes",{}))!=_stable(b.get("source_hashes",{})),
        "data_identity_changed":(a.get("data_path_sha256"),a.get("data_spec"))!=(b.get("data_path_sha256"),b.get("data_spec")),
        "evaluation_changed":_stable(ae)!=_stable(be)}
