"""Finite CPU CSV processing recipe; no invented training metric."""
import csv, json, tempfile, os, time
from pathlib import Path

def _telemetry(context,progress):
    value={"schema_version":1,"run_id":context["run_id"],"source_sha256":context["source_sha256"],"progress":progress,"metrics":{},"observed_at":time.time()}
    target=Path(context["output_dir"])/"telemetry.jsonl";data=(json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    try:
        if os.write(fd,data)!=len(data):raise OSError("Short write while recording workload telemetry")
    finally:os.close(fd)

def preflight(context):
    files=context.get("inputs",{}).get("files",[])
    if files:
        path=Path(context["input_dir"])/files[0]["path"].split("/",1)[1]
        if not path.is_file():return {"passed":False,"scope":{"rows":0,"device":"cpu"},"reason":"pinned input missing"}
        with path.open(encoding="utf-8",newline="") as f:
            reader=csv.DictReader(f)
            if "value" not in (reader.fieldnames or []):return {"passed":False,"scope":{"rows":0,"device":"cpu"},"reason":"required value column missing"}
            rows=[]
            for row in reader:
                try:rows.append(int(row["value"]))
                except (ValueError,TypeError):return {"passed":False,"scope":{"rows":len(rows),"device":"cpu"},"reason":"value column must contain integers"}
                if len(rows)>=3:break
    else:rows=[1,2,3]
    return {"passed":len(rows)==3,"scope":{"rows":len(rows),"device":"cpu","data":"first three pinned input rows"},"checks":{"row_count":len(rows)==3,"finite_values":all(isinstance(v,int) for v in rows)}}

def run(context):
    out=Path(context["output_dir"]); files=context.get("inputs",{}).get("files",[]); subtype=context.get("task_subtype","Processing")
    if files:
        inp=Path(context["input_dir"])/files[0]["path"].split("/",1)[1]
        if not inp.is_file():raise ValueError("Pinned processing input is missing")
        with inp.open(encoding="utf-8",newline="") as f: values=[int(row["value"]) for row in csv.DictReader(f)]
    elif context.get("inputs",{}).get("kind")=="synthetic": values=list(range(1,101))
    else: raise ValueError("No declared processing input was bundled")
    if not values or len(values)>100000: raise ValueError("Processing input must contain 1–100000 rows")
    if max(values)<=0:raise ValueError("Processing input maximum must be positive for normalization")
    out.mkdir(parents=True,exist_ok=True)
    summary={"rows":len(values),"minimum":min(values),"maximum":max(values),"mean":sum(values)/len(values),"synthetic":context.get("inputs",{}).get("kind")=="synthetic"}
    artifacts=[]
    if subtype=="Processing":
        target=out/"processed.csv";fd,tmp=tempfile.mkstemp(dir=target.parent,prefix=target.name,suffix=".tmp");os.close(fd)
        try:
            with open(tmp,"w",encoding="utf-8",newline="") as f:
                writer=csv.writer(f);writer.writerow(["value","normalized"]);maximum=max(values)
                for index,value in enumerate(values):
                    writer.writerow([value,f"{value/maximum:.6f}"])
                    if index%1000==0 or index+1==len(values):_telemetry(context,0.2+0.8*(index+1)/len(values))
            os.replace(tmp,target)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
        artifacts.append({"kind":"dataset","path":"processed.csv"});(out/"summary.json").write_text(json.dumps(summary,sort_keys=True),encoding="utf-8");artifacts.append({"kind":"summary","path":"summary.json"});payload={"rows":len(values),"synthetic":summary["synthetic"]}
        detail={"operation":"normalized each pinned value by the positive maximum","rows":len(values),"summary":summary}
    elif subtype=="EDA":
        (out/"summary.json").write_text(json.dumps(summary,sort_keys=True),encoding="utf-8");artifacts.append({"kind":"summary","path":"summary.json"})
        payload={key:summary[key] for key in ("rows","minimum","maximum","mean")};detail={"summary":summary}
    elif subtype=="Testing":
        checks={"non_empty":bool(values),"finite_integers":all(type(value) is int for value in values),"positive_normalization_maximum":max(values)>0}
        test_results={"checks":checks,"checks_passed":sum(checks.values()),"checks_failed":sum(not value for value in checks.values())}
        (out/"test-results.json").write_text(json.dumps(test_results,sort_keys=True),encoding="utf-8");artifacts.append({"kind":"test-results","path":"test-results.json"})
        payload={"checks_passed":test_results["checks_passed"],"checks_failed":test_results["checks_failed"]};detail=test_results
    elif subtype=="Other":
        task_output={"description":"Finite local summary of the pinned input.","summary":summary}
        (out/"task-output.json").write_text(json.dumps(task_output,sort_keys=True),encoding="utf-8");artifacts.append({"kind":"task-output","path":"task-output.json"})
        payload={"description":task_output["description"]};detail=task_output
    else:raise ValueError("Unsupported ETC task subtype")
    report={"task_subtype":subtype,"input":context.get("inputs",{}).get("label"),"result":detail}
    (out/"report.json").write_text(json.dumps(report,sort_keys=True),encoding="utf-8");artifacts.append({"kind":"report","path":"report.json"})
    return {"measurements":{},"payload":payload,"artifacts":artifacts}
