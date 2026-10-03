from pathlib import Path
from agent_platform.execution.bundle import create_bundle, sha256
from agent_platform.ports.workbench import PreparedBundle
from agent_platform.ports.research_proposals import ResearchProposalInputs, canonical_proposal_diff

class LocalBundleStore:
    """Concrete local immutable bundle storage, composed only by apps.bootstrap."""
    def __init__(self, project_root:Path, artifact_root:Path, proposal_inputs:ResearchProposalInputs|None=None):
        self.project_root=project_root.resolve();self.artifact_root=artifact_root.resolve()
        self.proposal_inputs=proposal_inputs
    def create(self,run_id,spec):
        expected=spec.get("source_sha256")
        proposal_source=None;proposal_dataset=None
        proposal=spec.get("research_proposal")
        if proposal is not None:
            if self.proposal_inputs is None or not isinstance(proposal,dict):
                raise ValueError("Research proposal inputs are unavailable")
            files=self.proposal_inputs.read_proposal(proposal.get("request_id"))
            if (spec.get("source_files") != [] or sha256(files.source)!=expected
                    or sha256(files.source)!=proposal.get("source_sha256")
                    or sha256(files.diff)!=proposal.get("diff_sha256")
                    or files.diff!=canonical_proposal_diff({"workload.py":files.source})):
                raise ValueError("Saved proposal source or diff changed after approval")
            proposal_source=files.source
            if spec.get("data_path"):
                proposal_dataset=self.proposal_inputs.read_dataset(spec["data_path"])
                if (sha256(proposal_dataset)!=spec.get("data_path_sha256")
                        or sha256(proposal_dataset)!=proposal.get("data_sha256")):
                    raise ValueError("Pinned proposal dataset changed after owner approval")
            elif proposal.get("data_sha256") is not None or spec.get("data_path_sha256") is not None:
                # A synthetic proposal may never smuggle dataset bytes in through a
                # hash pin while declaring no real pinned dataset path.
                raise ValueError("Explicitly synthetic proposal execution cannot pin dataset bytes")
        bundle,digest=create_bundle(self.artifact_root,run_id,spec,project_root=self.project_root,
                                    proposal_source=proposal_source,proposal_dataset=proposal_dataset)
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
