"""Deterministic CPU linear regression on explicitly synthetic data."""
import hashlib, json, os, random, tempfile, time
from pathlib import Path

def _atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def _telemetry(context, progress, metrics):
    payload={"schema_version":1,"run_id":context["run_id"],"source_sha256":context["source_sha256"],
        "progress":progress,"metrics":metrics,"observed_at":time.time()}
    path=Path(context["output_dir"])/"telemetry.jsonl";data=(json.dumps(payload,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode()
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    try:
        if os.write(fd,data)!=len(data):raise OSError("Short write while recording workload telemetry")
    finally:os.close(fd)

def preflight(context):
    # Execute the same optimizer/configuration in isolated output and validate
    # that its atomic checkpoint can be read back before main execution.
    config=context["config"];rate=float(config.get("learning_rate",0.08))
    weight,moment,loss=0.0,0.0,None
    for step in range(min(5,max(1,int(config.get("steps",40))))):
        x = ((step * 37) % 101) / 100.0; target = 2.0 * x + 1.0
        prediction = weight * x; loss = (prediction-target) ** 2
        gradient=2.0*(prediction-target)*x;moment=0.9*moment+0.1*gradient;weight-=rate*moment
    state={"schema_version":1,"step":step+1,"epoch":0,"model":{"weight":weight},
        "optimizer":{"name":"MomentumSGD","learning_rate":rate,"moment":moment},"sampler_position":step+1,
        "code_sha256":context["source_sha256"],"data_sha256":context["data_sha256"],
        "evaluation_sha256":context["evaluation_sha256"],"config":config}
    raw=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    _atomic(Path(context["output_dir"])/"preflight-checkpoint.json",raw)
    digest=hashlib.sha256(raw).hexdigest()
    if hashlib.sha256((Path(context["output_dir"])/"preflight-checkpoint.json").read_bytes()).hexdigest()!=digest:
        return {"passed":False,"scope":{"steps":step+1,"device":"cpu"},"reason":"checkpoint hash mismatch"}
    restored=json.loads((Path(context["output_dir"])/"preflight-checkpoint.json").read_text())
    passed=(isinstance(loss,float) and loss>=0 and weight==weight and restored["sampler_position"]==restored["step"] and restored["optimizer"]["name"]=="MomentumSGD")
    return {"passed":passed,"scope":{"steps":step+1,"device":"cpu","data":"synthetic deterministic subset"},"loss":loss,"checkpoint_sha256":digest}

def run(context):
    config, out = context["config"], Path(context["output_dir"])
    steps = max(1, min(int(config.get("steps", 40)), 10000))
    seed = int(config.get("seed", 17)); random.seed(seed)
    code_hash, data_hash, eval_hash = context["source_sha256"], context["data_sha256"], context["evaluation_sha256"]
    checkpoint = context.get("resume_state")
    if checkpoint:
        for key, expected in (("code_sha256",code_hash),("data_sha256",data_hash),("evaluation_sha256",eval_hash)):
            if checkpoint.get(key) != expected: raise ValueError("Resume checkpoint does not match pinned "+key)
        weight, moment, start, sampler = checkpoint["model"]["weight"], checkpoint["optimizer"]["moment"], checkpoint["step"], checkpoint["sampler_position"]
        if sampler != start: raise ValueError("Checkpoint sampler position does not match step")
        old_config=checkpoint.get("config",{})
        if old_config.get("seed",17)!=seed or old_config.get("learning_rate",0.08)!=float(config.get("learning_rate",0.08)):
            raise ValueError("Resume seed/optimizer settings differ from the pinned checkpoint")
    else: weight, moment, start, sampler = 0.0, 0.0, 0, 0
    rate = float(config.get("learning_rate", 0.08)); outputs=[]
    for step in range(start, steps):
        x = ((step * 37) % 101) / 100.0; target = 2.0 * x + 1.0
        prediction = weight*x; gradient = 2.0*(prediction-target)*x
        moment = 0.9*moment + 0.1*gradient
        weight -= rate*moment
        delay=float(config.get("step_delay_seconds",0))
        if delay<0 or delay>0.1: raise ValueError("step_delay_seconds must be between 0 and 0.1")
        if delay: time.sleep(delay)
        if step % max(1, steps//10) == 0: outputs.append({"step":step+1,"loss":(prediction-target)**2})
        if (step+1)%max(1,steps//100)==0 or step+1==steps:
            _telemetry(context,(step+1)/steps,{"mse":(weight*0.5-2.0)**2})
        if (step+1) % 5 == 0 or step+1 == steps:
            state = {"schema_version":1,"step":step+1,"epoch":0,"model":{"weight":weight},
                "optimizer":{"name":"MomentumSGD","learning_rate":rate,"moment":moment},
                "scheduler":None,"amp_scaler":None,"amp_state":"not applicable: stdlib CPU recipe",
                "rng_state":None,"rng_state_note":"not applicable: deterministic index-generated sample order",
                "sampler_position":step+1,"config":config,"code_sha256":code_hash,"data_sha256":data_hash,
                "evaluation_sha256":eval_hash,"compatibility_sha256":context["compatibility_sha256"],"environment":context["environment"]}
            raw=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
            checkpoint=json.dumps({"state":state,"sha256":hashlib.sha256(raw).hexdigest()},sort_keys=True,separators=(",",":"),allow_nan=False).encode()
            _atomic(out/"checkpoint.json",checkpoint)
    pred=weight*0.5; mse=(pred-2.0)**2
    return {"measurements":{"mse":mse},"payload":{"weight":weight,"mse":mse,"steps":steps,"history":outputs},
        "artifacts":[{"kind":"checkpoint","path":"checkpoint.json"}]}
