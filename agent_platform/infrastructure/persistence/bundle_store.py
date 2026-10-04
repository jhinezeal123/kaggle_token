import json
from pathlib import Path
from agent_platform.execution.bundle import create_bundle, load_verified, sha256
from agent_platform.execution.runner import MAX_CHECKPOINT_BYTES, validate_checkpoint_record
from agent_platform.ports.workbench import ParentHistory, PreparedBundle
from agent_platform.ports.research_proposals import ResearchProposalInputs, canonical_proposal_diff
from agent_platform.ports.research_outputs import module_contract_sha256

class LocalBundleStore:
    """Concrete local immutable bundle storage, composed only by apps.bootstrap."""
    def __init__(self, project_root:Path, artifact_root:Path, proposal_inputs:ResearchProposalInputs|None=None):
        self.project_root=project_root.resolve();self.artifact_root=artifact_root.resolve()
        self.proposal_inputs=proposal_inputs
    def _read_declared_template(self,module_contract):
        """Re-read the owner-declared template through the same port that served the proposal."""
        reader=getattr(self.proposal_inputs,"read_workload_module",None)
        if not callable(reader):
            raise ValueError("The configured proposal input port cannot read the declared owner template")
        try:
            return reader(module_contract["template"]["path"])
        except (ValueError,OSError) as exc:
            raise ValueError("Declared owner template is not readable") from exc
    def load_parent(self,bundle_ref,manifest_sha256,declared):
        """Re-read the declared promoted checkpoints from one frozen parent bundle."""
        root=Path(bundle_ref).resolve()
        manifest=load_verified(root,manifest_sha256)
        checkpoints=[]
        for item in declared:
            relative=item.get("path")
            if (not isinstance(relative,str) or "\\" in relative or Path(relative).is_absolute()
                    or any(part in {"",".",".."} for part in relative.split("/"))):
                raise ValueError("Declared parent checkpoint path is invalid")
            # Bound the read before it happens: a replaced oversized or
            # size-mismatched record is refused from its stored metadata and its
            # real file size, never by allocating its bytes first.
            stored_size=item.get("size_bytes")
            if type(stored_size) is not int or stored_size<0 or stored_size>MAX_CHECKPOINT_BYTES:
                raise ValueError("Declared parent checkpoint size is outside the 20 MB local limit")
            path=(root/relative).resolve()
            if root not in path.parents or not path.is_file():
                raise ValueError("Declared parent checkpoint is missing from its frozen bundle")
            try:actual_size=path.stat().st_size
            except OSError as exc:raise ValueError("Declared parent checkpoint is missing from its frozen bundle") from exc
            if actual_size!=stored_size:
                raise ValueError("Declared parent checkpoint failed its stored hash or size")
            raw=path.read_bytes()
            # Re-check after the read so a record changed between stat and read is
            # refused on the bytes actually used.
            if len(raw)!=stored_size or sha256(raw)!=item.get("sha256"):
                raise ValueError("Declared parent checkpoint failed its stored hash or size")
            state=validate_checkpoint_record(manifest,raw)
            checkpoints.append({"path":relative,"sha256":item.get("sha256"),"size_bytes":len(raw),"state":state,
                "state_sha256":sha256(json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode())})
        return ParentHistory(manifest=manifest,checkpoints=tuple(checkpoints),
                             result_envelope_present=(root/"output"/"result.json").is_file())
    def create(self,run_id,spec):
        expected=spec.get("source_sha256")
        proposal_source=None;proposal_dataset=None;proposal_helpers=None
        proposal=spec.get("research_proposal")
        module_contract=spec.get("module_contract") if isinstance(spec.get("module_contract"),dict) else None
        # A resumed proposal is rebuilt from its frozen parent bundle, so the live
        # proposal directory is never read again and later edits cannot leak in.
        if proposal is not None and not spec.get("resume_bundle_ref"):
            if self.proposal_inputs is None or not isinstance(proposal,dict):
                raise ValueError("Research proposal inputs are unavailable")
            if module_contract is None:
                files=self.proposal_inputs.read_proposal(proposal.get("request_id"))
            else:
                # The helper keyword is only passed when the contract really declares
                # helpers, so an older narrow read_proposal(request_id) port still works.
                helper_paths=tuple(name for name in module_contract["editable_files"]
                                   if name!="workload.py")
                files=(self.proposal_inputs.read_proposal(proposal.get("request_id"),
                                                          helper_paths=helper_paths)
                       if helper_paths else self.proposal_inputs.read_proposal(proposal.get("request_id")))
            declared={"workload.py":files.source}
            declared.update(files.helpers)
            if (spec.get("source_files") != [] or sha256(files.source)!=expected
                    or sha256(files.source)!=proposal.get("source_sha256")
                    or sha256(files.diff)!=proposal.get("diff_sha256")
                    or files.diff!=canonical_proposal_diff(declared)):
                raise ValueError("Saved proposal source or diff changed after approval")
            if module_contract is not None:
                # The owner contract is re-digested from the bytes carried by the
                # frozen intent, and its declared template is re-read through the same
                # port the proposal came from, so an owner contract or template changed
                # after the durable intent exists refuses this launch before any bundle
                # or child exists. This lives here, in the parent-side store, because
                # the frozen harness copy inside a bundle only carries the execution
                # cells and must stay importable on its own.
                digest=module_contract_sha256(module_contract)
                if (digest!=module_contract.get("contract_sha256")
                        or spec.get("module_contract_sha256")!=digest):
                    raise ValueError("Declared module contract changed after its immutable run intent was created")
                template_bytes=self._read_declared_template(module_contract)
                if sha256(template_bytes)!=module_contract["template"]["sha256"]:
                    raise ValueError("Declared owner template changed after its immutable run intent was created")
            proposal_source=files.source
            proposal_helpers=dict(files.helpers) or None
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
                                    proposal_source=proposal_source,proposal_dataset=proposal_dataset,
                                    proposal_helpers=proposal_helpers)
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
