from pathlib import Path
from agent_platform.execution.bundle import create_bundle, sha256
from agent_platform.ports.workbench import PreparedBundle

class LocalBundleStore:
    """Concrete local immutable bundle storage, composed only by apps.bootstrap."""
    def __init__(self, project_root:Path, artifact_root:Path):
        self.project_root=project_root.resolve();self.artifact_root=artifact_root.resolve()
    def create(self,run_id,spec):
        expected=spec.get("source_sha256")
        bundle,digest=create_bundle(self.artifact_root,run_id,spec,project_root=self.project_root)
        if digest is None or not expected:raise ValueError("Bundle source pin is missing")
        pinned=[]
        for path in sorted(bundle.rglob("*")):
            if not path.is_file() or "output" in path.relative_to(bundle).parts:continue
            rel=path.relative_to(bundle).as_posix();parts=Path(rel).parts
            kind=("source" if rel=="workload.py" else "source-module" if parts[0]=="source" else "harness" if parts[0]=="harness" or rel=="run_bundle.py" else
                  "notebook" if rel.endswith(".ipynb") else "config" if rel=="config.json" else "manifest" if rel=="manifest.json" else "dependency-lock" if rel=="dependencies.lock.json" else
                  "input" if parts[0]=="input" else "dependency" if parts[0]=="wheelhouse" else "bundle-file")
            raw=path.read_bytes();pinned.append({"kind":kind,"path":rel,"sha256":sha256(raw),"size_bytes":len(raw)})
        return PreparedBundle(str(bundle),digest,tuple(pinned))
