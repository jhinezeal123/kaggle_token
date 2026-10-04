"""Bounded local worker orchestration over narrow persistence/bundle/environment ports."""
from __future__ import annotations
import time
import math
import json
from copy import deepcopy
from datetime import datetime
from typing import Callable
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.errors import ConflictError, PermissionDeniedError
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.jobs import Job, JobQueue
from agent_platform.ports.launch_access import LaunchAccess
from agent_platform.ports.notebook_env import MonitorPolicy, NotebookEnv
from agent_platform.ports.repositories import RunRepository
from agent_platform.ports.transactions import UnitOfWork
from agent_platform.ports.workbench import BundleStore, LogCursor, RunEvidenceStore

class RunExecutionService:
    def __init__(self, runs: RunRepository, jobs: JobQueue, events: EventPublisher,
                 unit_of_work: UnitOfWork, evidence: RunEvidenceStore, bundles: BundleStore,
                 notebook_env: NotebookEnv, proposal_validator=None, launch_access: LaunchAccess | None = None) -> None:
        self.runs,self.jobs,self.events,self.uow=runs,jobs,events,unit_of_work
        self.evidence,self.bundles,self.notebook_env=evidence,bundles,notebook_env
        self.proposal_validator=proposal_validator
        self.launch_access=launch_access

    def _require_access(self,run):
        """Authorize against the persisted run fields, never a fresh body claim."""
        if self.launch_access is None:
            return
        self.launch_access.require_launch(run.workspace_id,run.requested_by,run.provider,run.account_ref)

    def _require_approval_access(self,run,spec):
        """Re-authorize the pinned approver of an owner-approved proposal at queued execution.

        The frozen spec pins who approved (`approved_by`) and in which role (`approval_scope`). The
        approval marker alone is never trusted here: a queued attempt must still be launched by that
        same pinned actor -- the rebuilt spec can only equal the frozen one then -- and that actor is
        re-authorized through the same existing policy, so a revoked or reduced membership refuses
        the queued attempt instead of riding on the marker. Launching accepts a granted member, so an
        owner approval asks the narrower coordinator-owner question too; the policy is composed only
        where a second actor can exist, and an author approval stays with `_require_access`.
        """
        proposal = spec.get("research_proposal")
        if not isinstance(proposal, dict) or proposal.get("approval_scope") != "owner":
            return
        approved_by = proposal.get("approved_by")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise PermissionDeniedError("Queued owner approval is missing its approving actor")
        if approved_by != run.requested_by:
            raise PermissionDeniedError("Queued owner approval does not belong to the launching actor")
        if self.launch_access is None:
            raise PermissionDeniedError("Queued owner approval cannot be re-authorized here")
        owner_guard = getattr(self.launch_access, "require_owner_approval", None)
        if not callable(owner_guard):
            raise PermissionDeniedError("Queued owner approval cannot be re-authorized here")
        owner_guard(run.workspace_id, approved_by)
        self.launch_access.require_launch(run.workspace_id, approved_by, run.provider, run.account_ref)

    # A proposal resume may add only this linkage/progress envelope to the frozen
    # approved specification. Every other field, and every other config key, stays
    # byte-identical to the persisted parent intent.
    _RESUME_LINK_KEYS=("resume_state","parent_run_id","resume_bundle_ref","resume_manifest_sha256","logical_run_id")
    _PROPOSAL_PINS=("request_id","context_sha256","diff_sha256","source_sha256","data_sha256")
    _PROMOTION_RECEIPT="verified-after-process-tree-termination"
    _MAX_PROPOSAL_STEPS=200
    _ARTIFACT_PAGE=100
    _MAX_DECLARED_RECORDS=500

    def _declared_checkpoints(self,run_id):
        """Every durable promoted checkpoint row of one attempt.

        Pagination is explicit and bounded, so a longer history is refused
        instead of being silently truncated at the store's default page.
        """
        rows=[];after=0
        while True:
            page=self.evidence.artifacts(run_id,after=after,limit=self._ARTIFACT_PAGE)
            rows.extend(page)
            if len(page)<self._ARTIFACT_PAGE:break
            after+=self._ARTIFACT_PAGE
            if after>=self._MAX_DECLARED_RECORDS:
                raise ConflictError("The source checkpoint history exceeds the bounded review limit")
        declared=[]
        for row in rows:
            if row.get("kind")!="checkpoint":continue
            metadata=row.get("metadata")
            if isinstance(metadata,str):
                try:metadata=json.loads(metadata)
                except ValueError:metadata=None
            if not isinstance(metadata,dict) or metadata.get("resume_state")!=self._PROMOTION_RECEIPT:
                raise ConflictError("A declared checkpoint was not promoted by verified process-tree termination")
            declared.append({"path":row.get("relative_path"),"sha256":row.get("sha256"),"size_bytes":row.get("size_bytes")})
        return declared

    def _proposal_resume_parent(self,run,*,actor_id):
        """Fail-closed review of one stopped proposal attempt and its frozen bundle."""
        if run.requested_by!=actor_id:
            raise PermissionDeniedError("Only the owner of the source attempt may resume it")
        if run.provider!="local":
            raise ConflictError("A proposal checkpoint can only be resumed on the local provider")
        spec=run.spec_snapshot.get("execution_spec") if isinstance(run.spec_snapshot,dict) else None
        if not isinstance(spec,dict) or not isinstance(spec.get("research_proposal"),dict):
            raise ConflictError("The source attempt is not a research proposal run")
        if spec.get("notebook_type")!="TRAINING" or spec.get("recipe")!="training.linear_synthetic":
            raise ConflictError("Only the bounded synthetic local CPU training contract can resume")
        if run.status not in {RunStatus.FAILED,RunStatus.CANCELLED}:
            raise ConflictError("Resume requires a stopped FAILED or CANCELLED source run")
        saved=self.evidence.execution(run.id)
        if saved is None or not saved.bundle_ref or not saved.manifest_sha256:
            raise ConflictError("Source run has no pinned bundle to resume")
        if saved.state not in {"FAILED","CANCELLED"}:
            raise ConflictError("Source run has no verified terminal execution receipt")
        declared=self._declared_checkpoints(run.id)
        if not declared:raise ConflictError("Source run has no verified training checkpoint")
        history=self.bundles.load_parent(saved.bundle_ref,saved.manifest_sha256,declared)
        manifest=history.manifest
        if manifest.get("run_id")!=run.id:
            raise ConflictError("The frozen parent bundle belongs to a different run")
        for key,value in (("recipe",spec.get("recipe")),("notebook_type",spec.get("notebook_type")),
                ("task_subtype",spec.get("task_subtype")),("workspace_id",spec.get("workspace_id")),
                ("experiment_id",spec.get("experiment_id")),("config",spec.get("config") or {}),
                ("evaluation",spec.get("evaluation") or {}),("baseline",spec.get("baseline") or {})):
            if manifest.get(key)!=value:
                raise ConflictError("The frozen parent manifest disagrees with the persisted run intent: "+key)
        source=manifest.get("source") if isinstance(manifest.get("source"),dict) else {}
        if source.get("path")!=spec.get("source_path") or source.get("sha256")!=spec.get("source_sha256"):
            raise ConflictError("The frozen parent source disagrees with the persisted run intent")
        if spec.get("result_schema") is not None and manifest.get("result_schema")!=spec.get("result_schema"):
            raise ConflictError("The frozen parent result contract disagrees with the persisted run intent")
        frozen=manifest.get("research_proposal")
        if not isinstance(frozen,dict) or any(spec["research_proposal"].get(key)!=frozen.get(key) for key in self._PROPOSAL_PINS):
            raise ConflictError("The frozen parent proposal disagrees with the persisted run intent")
        if history.result_envelope_present:
            # Collection only records a validated success envelope for an attempt
            # it proved successful, so its presence beside a terminal failure
            # receipt is contradictory: never treat the file as success evidence.
            raise ConflictError("A source attempt holding an uncollected result envelope cannot resume")
        return spec,manifest,saved,self._select_parent_checkpoint(history.checkpoints)

    @staticmethod
    def _select_parent_checkpoint(checkpoints):
        """Deterministic highest-step choice over already validated promoted records."""
        if not checkpoints:raise ConflictError("Source run has no verified training checkpoint")
        best=max(item["state"]["step"] for item in checkpoints)
        highest=[item for item in checkpoints if item["state"]["step"]==best]
        if len({item["state_sha256"] for item in highest})>1:
            raise ConflictError("Conflicting checkpoints share the highest step, so no resume is safe")
        return highest[0]["state"]

    def _derive_proposal_resume_spec(self,parent_spec,manifest,*,parent_run_id,bundle_ref,manifest_sha256,state,target_steps):
        """Copy the frozen approved spec and apply only the resume envelope."""
        child=deepcopy(parent_spec)
        child["resume_state"]=deepcopy(state)
        child["parent_run_id"]=parent_run_id
        child["resume_bundle_ref"]=str(bundle_ref)
        child["resume_manifest_sha256"]=manifest_sha256
        child["logical_run_id"]=manifest.get("logical_run_id") or manifest.get("parent_run_id") or parent_run_id
        child["config"]={**parent_spec["config"],"steps":target_steps}
        changed={key for key in set(child)|set(parent_spec) if child.get(key)!=parent_spec.get(key)}
        frozen_config={key:value for key,value in parent_spec["config"].items() if key!="steps"}
        if (changed-set(self._RESUME_LINK_KEYS)-{"config"}
                or {key:value for key,value in child["config"].items() if key!="steps"}!=frozen_config):
            raise ValueError("Resume derivation changed a field outside the resume envelope")
        return child

    def _bounded_resume_steps(self,state,target_steps):
        step=state.get("step")
        if type(target_steps) is not int or isinstance(target_steps,bool) or type(step) is not int:
            raise ValueError("Resumed training steps must be integers")
        if not step<target_steps<=self._MAX_PROPOSAL_STEPS:
            raise ValueError(f"Resumed training must continue within the bounded local CPU limit of {self._MAX_PROPOSAL_STEPS} total steps")
        return target_steps

    def prepare_proposal_resume(self,source_run,*,actor_id,additional_steps):
        """Owner-authorized child specification for one stopped proposal attempt."""
        if type(additional_steps) is not int or isinstance(additional_steps,bool) or additional_steps<1:
            raise ValueError("additional_steps must be a positive integer")
        parent_spec,manifest,saved,state=self._proposal_resume_parent(source_run,actor_id=actor_id)
        return self._derive_proposal_resume_spec(parent_spec,manifest,parent_run_id=source_run.id,
            bundle_ref=saved.bundle_ref,manifest_sha256=saved.manifest_sha256,state=state,
            target_steps=self._bounded_resume_steps(state,state["step"]+additional_steps))

    def _validate_proposal_resume(self,spec,run):
        """Queued re-derivation: the child must be exactly its frozen parent plus the envelope."""
        parent_id=spec.get("parent_run_id")
        parent=self.runs.get(parent_id) if isinstance(parent_id,str) else None
        if parent is None:raise ValueError("Resumed attempt has no durable parent run")
        if run.requested_by!=parent.requested_by:
            raise PermissionDeniedError("Only the owner of the source attempt may resume it")
        parent_spec,manifest,saved,state=self._proposal_resume_parent(parent,actor_id=run.requested_by)
        config=spec.get("config") if isinstance(spec.get("config"),dict) else {}
        expected=self._derive_proposal_resume_spec(parent_spec,manifest,parent_run_id=parent.id,
            bundle_ref=saved.bundle_ref,manifest_sha256=saved.manifest_sha256,state=state,
            target_steps=self._bounded_resume_steps(state,config.get("steps")))
        if expected!=spec:raise ValueError("The queued resume differs from its frozen parent derivation")

    def _finish_execution(self,run_id,state,prepared,handle):
        """Keep the persisted execution row consistent with a terminal refusal."""
        record=self.evidence.execution(run_id)
        if prepared is not None:
            self.evidence.save_execution(run_id,state,handle if handle is not None else "",manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
        elif record is not None and record.state!=state:
            self.evidence.save_execution(run_id,state,record.handle,manifest_sha256=record.manifest_sha256,bundle_ref=record.bundle_ref)

    # Statuses this worker may still refuse as known-unsent: it holds the claim
    # and has never crossed the provider submission boundary.
    _UNSENT_STATUSES=frozenset({RunStatus.QUEUED,RunStatus.STARTING})

    def _deny_access(self,run_id,job,prepared,handle,reason):
        """Durable refusal under the claim fence; never overrides other outcomes."""
        with self.uow.transaction():
            self.jobs.renew(job)
            current=self.runs.get(run_id)
            if current is None:
                raise ConflictError("Run disappeared while refusing an unauthorized launch")
            if current.status==RunStatus.CANCEL_REQUESTED:
                # Cancellation requested after this worker's earlier snapshot keeps
                # precedence: record the exact proven-unsent cancellation instead
                # of a permission failure.
                current.transition(RunStatus.CANCELLED);self.runs.save(current)
                self._finish_execution(run_id,"CANCELLED",prepared,handle)
                self.jobs.ack(job);self._event(current,"run.cancelled",{"provider_launch":"not sent"})
                return
            if current.status not in self._UNSENT_STATUSES:
                # Something durably advanced this run (accepted, running or
                # ambiguous) after the snapshot: leave state and evidence intact
                # and hand over to the existing conflict/recovery handling.
                raise ConflictError("Run intent changed while refusing an unauthorized launch")
            current.transition(RunStatus.FAILED,error=reason);self.runs.save(current)
            self._finish_execution(run_id,"FAILED",prepared,handle)
            self.evidence.append_log(run_id,reason,"ERROR")
            self.jobs.fail(job,reason,retry=False)
            self._event(current,"run.failed",{"provider_launch":"not sent"})

    def _monitor_policy(self,handle):
        policy=getattr(self.notebook_env,"monitor_policy",None)
        value=policy(handle) if callable(policy) else MonitorPolicy()
        return value if isinstance(value,MonitorPolicy) else MonitorPolicy()

    def _event(self,run,name,extra=None):
        payload={"experiment_id":run.experiment_id,"status":run.status.value,"progress":run.progress,"metrics":dict(run.metrics)}
        if extra:payload.update(extra)
        self.events.publish(DomainEvent(workspace_id=run.workspace_id,event_type=name,aggregate_type="run",aggregate_id=run.id,
            actor_id=run.requested_by,payload=payload))

    @staticmethod
    def _pause(seconds,should_stop):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline and not should_stop():
            time.sleep(min(.2,max(0,deadline-time.monotonic())))

    @staticmethod
    def _observed_identity(observed):
        """Opaque provider identity carried by one observation.

        Returns (True,None) when the observation claims no identity, (True,(ref,run_id))
        when it carries a usable one, and (False,None) when a claimed value cannot be a
        proven identifier. Adapters that predate these fields yield (True,None).
        """
        # An UNKNOWN observation proves no exact attempt, so any identity it carries is
        # unproven too and is dropped rather than persisted. Every other state, and the
        # metric/status handling below, is unaffected.
        if str(getattr(observed,"state","")).upper()=="UNKNOWN":return True,None
        ref=getattr(observed,"remote_ref",None);remote_id=getattr(observed,"remote_run_id",None)
        if ref is None and remote_id is None:return True,None
        for value in (ref,remote_id):
            if value is None:continue
            if not isinstance(value,str) or not value.strip() or len(value)>300:return False,None
        return True,(ref,remote_id)

    @staticmethod
    def _identity_update(current,identity):
        """Classify one proven identity against the identity persisted on the run.

        An identifier that was already persisted is immutable, so a fresh one that
        disagrees is a conflict and never an update. A partial observation cannot
        erase a persisted half either.
        """
        ref,remote_id=identity
        if (current.remote_ref and ref and current.remote_ref!=ref) or (
                current.remote_run_id and remote_id and current.remote_run_id!=remote_id):
            return "conflict",None
        update={}
        if ref and not current.remote_ref:update["remote_ref"]=ref
        if remote_id and not current.remote_run_id:update["remote_run_id"]=remote_id
        return ("changed",update) if update else ("same",None)

    def _identity_conflict(self,run_id):
        self.evidence.append_log(run_id,
            "Provider identity observed for this run disagrees with the identity already persisted; "
            "the persisted identity was kept and this observation was not applied.","ERROR")

    def _save_observation(self,run,observed,job=None):
        progress=observed.progress
        metrics=observed.metrics or {}
        identity_ok,identity=self._observed_identity(observed)
        if not identity_ok:return False
        # Identity and metric freshness are independent concerns. A stale or future
        # sample is discarded here exactly as before, but discarding it must never skip
        # the authoritative transactional identity check below: a proven identity is
        # always reread, checked and updated inside the transaction regardless of how
        # fresh the measurement is. Identity keeps observed_at; metrics keep measurement_at.
        observed_at=observed.observed_at
        measured_at=observed.measurement_at or observed.observed_at
        wall_now=datetime.now(tz=measured_at.tzinfo) if measured_at.tzinfo else datetime.utcnow()
        if (measured_at-wall_now).total_seconds()>5 or (wall_now-measured_at).total_seconds()>60:
            progress=None;metrics={}
        if progress is None and not metrics and identity is None:return True
        spec=run.spec_snapshot.get("execution_spec",{});evaluation=spec.get("evaluation",{})
        registered=evaluation.get("metrics",[evaluation.get("metric")])
        if not isinstance(registered,list):registered=[]
        valid_metrics={}
        for name,value in metrics.items():
            if isinstance(name,str) and name in registered and type(value) in (int,float) and math.isfinite(value):
                valid_metrics[name]=float(value)
        if progress is not None and (type(progress) not in (int,float) or not math.isfinite(progress) or not 0<=progress<=1):progress=None
        if progress is None and not valid_metrics and identity is None:return True
        eta=None
        for _ in range(3):
            try:
                with self.uow.transaction():
                    if job:self.jobs.renew(job)
                    current=self.runs.get(run.id)
                    if current is None:return identity is None
                    identity_kind,identity_update=("same",None)
                    if identity is not None:
                        identity_kind,identity_update=self._identity_update(current,identity)
                        if identity_kind=="conflict":
                            # A proven identifier that disagrees with the persisted one
                            # must never overwrite it, and this observation must not be
                            # allowed to advance the run to a success either. The pinned
                            # identity and the run state stay exactly as they were, and
                            # this monitor cycle ends here; a later cycle may observe the
                            # run again and will be refused again while they disagree.
                            self._identity_conflict(current.id)
                            return False
                    eta=None;measured=False
                    if current.status in {RunStatus.RUNNING,RunStatus.CANCEL_REQUESTED}:
                        if progress is not None:
                            if progress>=1:eta=0
                            elif progress>0 and current.started_at:
                                elapsed=max(0.0,(measured_at-current.started_at).total_seconds())
                                if elapsed>0:eta=max(0,int(elapsed*(1-progress)/progress))
                        before_progress,before_metrics=current.progress,dict(current.metrics)
                        if progress is not None:current.update_progress(float(progress),eta)
                        primary=evaluation.get("metric")
                        for name,value in valid_metrics.items():current.record_metric(name,value,primary=(name==primary))
                        measured=before_progress!=current.progress or before_metrics!=current.metrics
                    if identity_kind=="changed":
                        for key,value in identity_update.items():setattr(current,key,value)
                    if measured or identity_kind=="changed":
                        self.runs.save(current)
                        if identity_kind=="changed":
                            self._event(current,"run.remote_identity",{"observed_at":observed_at.isoformat(),
                                "remote_ref":current.remote_ref,"remote_run_id":current.remote_run_id})
                        if measured:
                            self._event(current,"run.observed",{"observed_at":measured_at.isoformat(),"eta_seconds":current.eta_seconds})
                return True
            except ConflictError:
                if job:
                    try:self.jobs.renew(job)
                    except ConflictError:return False
                continue
        # The retry budget is exhausted without reaching an authoritative decision. A
        # proven identity fails closed here rather than reporting the cycle as accepted,
        # because acceptance is what lets the caller record terminal state and outputs.
        return identity is None

    def execute_submission(self,job,should_stop=lambda:False):
        run_id=job.payload["run_id"];handle=None;started=False;submission_started=False
        try:
            self.jobs.renew(job)
            run=self.runs.get(run_id)
            if run is None:raise ValueError("Queued run no longer exists")
            if run.status==RunStatus.CANCEL_REQUESTED:
                with self.uow.transaction():run.transition(RunStatus.CANCELLED);self.runs.save(run);self.jobs.ack(job);self._event(run,"run.cancelled")
                return
            if run.status!=RunStatus.QUEUED: self.jobs.ack(job);return
            spec=job.payload.get("execution_spec")
            if not isinstance(spec,dict) or spec!=run.spec_snapshot.get("execution_spec"):
                raise ValueError("Queued execution spec differs from immutable run snapshot")
            if spec.get("research_proposal") is not None and spec.get("resume_bundle_ref") is not None:
                self._validate_proposal_resume(spec,run)
            elif spec.get("research_proposal") is not None:
                if self.proposal_validator is None:
                    raise ValueError("Queued research proposal cannot be revalidated")
                self.proposal_validator.validate_proposal_execution_spec(
                    spec, actor_id=run.requested_by, experiment_id=run.experiment_id,
                    workspace_id=run.workspace_id, experiment_snapshot=run.spec_snapshot,
                )
            # Authorization is checked before any bundle or environment work is
            # started, using the durable run intent rather than this claim.
            try:
                self._require_approval_access(run, spec)
                self._require_access(run)
            except PermissionDeniedError as exc:
                self._deny_access(run_id,job,None,None,str(exc))
                return
            bundle_spec={**spec,"provider":run.provider}
            prepared=self.bundles.create(run.id,bundle_spec)
            with self.uow.transaction():
                self.jobs.renew(job)
                current=self.runs.get(run_id)
                if current is None:
                    raise ValueError("Queued run no longer exists")
                if current.status not in {RunStatus.QUEUED,RunStatus.CANCEL_REQUESTED}:
                    raise ConflictError("Run state changed while the immutable bundle was being created")
                # Save the source of truth before potentially slow environment
                # preparation. A failed or cancelled pre-launch attempt must
                # still expose the exact pinned code and configuration.
                self.evidence.save_execution(run_id,"PREPARING","",manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                self.evidence.add_artifact(run_id,"bundle","bundle",prepared.manifest_sha256,0,{"recipe":spec["recipe"],"manifest_sha256":prepared.manifest_sha256})
                for artifact in prepared.artifacts:
                    self.evidence.add_artifact(run_id,artifact["kind"],artifact["path"],artifact["sha256"],artifact["size_bytes"],{"pinned_before_launch":True})
                if current.status==RunStatus.CANCEL_REQUESTED:
                    current.transition(RunStatus.CANCELLED);self.runs.save(current)
                    self.evidence.save_execution(run_id,"CANCELLED","",manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                    self.jobs.ack(job);self._event(current,"run.cancelled");return
            handle=self.notebook_env.prepare(prepared.ref,run.id,prepared.manifest_sha256,{
                "provider":run.provider,"account_ref":run.account_ref,
                "account_username":spec.get("account_username"),"accelerator":run.accelerator,
            })
            with self.uow.transaction():
                self.jobs.renew(job)
                current=self.runs.get(run_id)
                if current is None:
                    raise ValueError("Queued run no longer exists")
                if current.status==RunStatus.CANCEL_REQUESTED:
                    current.transition(RunStatus.CANCELLED);self.runs.save(current)
                    self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                    self.jobs.ack(job);self._event(current,"run.cancelled");return
                if current.status!=RunStatus.QUEUED:
                    raise ConflictError("Run state changed during local environment preparation")
                current.transition(RunStatus.STARTING);self.runs.save(current)
                self.evidence.save_execution(run_id,"SUBMITTING",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                self._event(current,"run.starting")
            # Preparation (including pinned dependency installation) may take
            # a long time. Revalidate both the claim and durable run intent
            # after that work and immediately before crossing the process
            # boundary. A stale handler must never launch after cancellation.
            try:
                with self.uow.transaction():
                    self.jobs.renew(job)
                    current=self.runs.get(run_id)
                    if current is None:
                        raise ValueError("Queued run no longer exists")
                    if current.status==RunStatus.CANCEL_REQUESTED:
                        current.transition(RunStatus.CANCELLED);self.runs.save(current)
                        self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                        self.jobs.ack(job);self._event(current,"run.cancelled");return
                    if current.status!=RunStatus.STARTING:
                        raise ConflictError("Run intent changed while preparing the local environment")
                    # The grant may have been revoked while this claim was
                    # preparing; no submission has been attempted yet.
                    self._require_access(current)
            except PermissionDeniedError as exc:
                self._deny_access(run_id,job,prepared,handle,str(exc))
                return
            monitor_policy=self._monitor_policy(handle)
            def final_launch_guard():
                nonlocal submission_started
                cancelled_before_send=False
                denied_before_send=False
                with self.uow.transaction():
                    self.jobs.renew(job)
                    current=self.runs.get(run_id)
                    if current is None:raise ConflictError("Run disappeared before the provider launch boundary")
                    if current.status==RunStatus.CANCEL_REQUESTED:
                        current.transition(RunStatus.CANCELLED);self.runs.save(current)
                        self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                        self.jobs.ack(job);self._event(current,"run.cancelled",{"provider_launch":"not sent"})
                        cancelled_before_send=True
                    elif current.status!=RunStatus.STARTING:
                        raise ConflictError("Run intent changed before the provider launch boundary")
                    else:
                        try:
                            self._require_access(current)
                        except PermissionDeniedError as exc:
                            # Revoked between preparation and the launch boundary:
                            # nothing was sent, so this is a known-unsent refusal
                            # and never an ambiguous submission.
                            reason=str(exc)
                            current.transition(RunStatus.FAILED,error=reason);self.runs.save(current)
                            self._finish_execution(run_id,"FAILED",prepared,handle)
                            self.evidence.append_log(run_id,reason,"ERROR")
                            self.jobs.fail(job,reason,retry=False)
                            self._event(current,"run.failed",{"provider_launch":"not sent"})
                            denied_before_send=True
                        else:
                            # Set before releasing the transaction lock so a
                            # concurrent cancellation cannot race this boundary.
                            submission_started=True
                if cancelled_before_send:
                    # Raise after commit: raising inside the transaction would
                    # roll back the durable cancellation and job acknowledgement.
                    raise ConflictError("Cancellation won before the provider launch boundary")
                if denied_before_send:
                    # Same reason: the durable refusal above is committed first,
                    # and the provider submission below must not run.
                    raise ConflictError("Account access was revoked before the provider launch boundary")
            receipt=self.notebook_env.submit(handle,before_submit=final_launch_guard);started=True;handle=receipt.handle
            with self.uow.transaction():
                current=self.runs.get(run_id)
                if current.status==RunStatus.STARTING:current.transition(RunStatus.RUNNING);self.runs.save(current)
                self.evidence.save_execution(run_id,"RUNNING",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                self._event(current,"run.running")
                if monitor_policy.detached:
                    # Provider submission is complete. Release the submit
                    # claim; remote observation has its own bounded worker pool.
                    self.jobs.ack(job)
            if monitor_policy.detached:
                return (run_id,handle,prepared.manifest_sha256,prepared.ref)
            self.monitor(run_id,handle,job,prepared.manifest_sha256,prepared.ref,should_stop)
            return None
        except BaseException as exc:
            if isinstance(exc,ConflictError):
                # The current claim owner or startup reconciliation now owns
                # this durable intent. A stale handler must write nothing.
                return
            try:
                current=self.runs.get(run_id)
                if current is None:return
                if current.status==RunStatus.CANCEL_REQUESTED and not submission_started:
                    with self.uow.transaction():
                        current=self.runs.get(run_id)
                        if current and current.status==RunStatus.CANCEL_REQUESTED:
                            current.transition(RunStatus.CANCELLED);self.runs.save(current)
                            if handle is not None:self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                            self.jobs.ack(job);self._event(current,"run.cancelled",{"provider_launch":"not sent"})
                elif started or submission_started or handle is not None and current.status in {RunStatus.STARTING,RunStatus.RUNNING}:
                    self._uncertain(current,"Provider launch outcome is ambiguous: "+str(exc)[:500],job)
                elif not current.status.terminal:
                    with self.uow.transaction():
                        current.transition(RunStatus.FAILED,error=str(exc)[:1000]);self.runs.save(current)
                        self.evidence.append_log(run_id,"Local preparation failed: "+str(exc)[:3000],"ERROR")
                        self.jobs.fail(job,str(exc)[:1000],retry=False);self._event(current,"run.failed")
            except Exception:pass
            return None

    def process_cancel(self, job):
        """Send a durable cancellation intent to the exact saved attempt.

        Acknowledging this job records that the adapter accepted the request;
        the run remains CANCEL_REQUESTED until monitor verifies process-tree exit.
        """
        run_id=job.payload["run_id"]
        try:
            self.jobs.renew(job)
            run=self.runs.get(run_id)
            if run is None or run.status not in {RunStatus.CANCEL_REQUESTED,RunStatus.SUBMISSION_UNCERTAIN}:
                self.jobs.ack(job)
                return
            if run.status==RunStatus.SUBMISSION_UNCERTAIN and self.evidence.cancel_operation_state(run_id) is None:
                self.jobs.ack(job)
                return
            saved=self.evidence.execution(run_id)
            if not saved or not saved.handle:
                # The submit worker owns preparation/launch. Its persisted run
                # status check will stop before launch, or startup recovery will
                # mark an unidentifiable outcome uncertain.
                self.jobs.ack(job)
                return
            cancel_state,created=self.evidence.begin_cancel_operation(run_id)
            if not created:
                # A prior worker may have sent the request and crashed before
                # recording its response. Never repeat a potentially ambiguous
                # provider mutation; the status monitor reconciles the intent.
                if cancel_state=="NOT_SENT":
                    retry_attempt=self.evidence.rearm_cancel_operation(run_id)
                    if retry_attempt is not None:
                        cancel_state,created=self.evidence.begin_cancel_operation(run_id)
                if not created:
                    self.jobs.ack(job)
                    return
            try:
                receipt=self.notebook_env.request_cancel(saved.handle)
                state=("NOT_SENT" if getattr(receipt,"not_sent",False) else
                       "TERMINAL" if receipt.terminal_confirmed else
                       "ACKNOWLEDGED" if receipt.acknowledged else "UNCONFIRMED")
                message=("Cancellation was not sent because the exact provider session is unavailable; reconciliation will retry only after it is safely resolved." if getattr(receipt,"not_sent",False) else
                         "Adapter confirmed termination; monitor will commit terminal status." if receipt.terminal_confirmed else
                         "Adapter acknowledged cancellation; waiting for exact terminal status." if receipt.acknowledged else
                         "Cancellation was not confirmed; exact provider status is still being checked.")
            except Exception:
                # A timeout may occur after Kaggle accepted the operation.
                # Preserve the single intent and rely on exact status polling.
                state="UNCONFIRMED"
                message="Cancellation outcome is unknown; the exact attempt remains under status reconciliation and will not be cancelled twice."
            with self.uow.transaction():
                self.jobs.renew(job)
                self.evidence.finish_cancel_operation(run_id,state,message)
                self.evidence.append_log(run_id,message)
                self.jobs.ack(job)
            # Even a provider acknowledgement never makes the run terminal.
        except ConflictError:
            return None
        except Exception as exc:
            try:self.jobs.fail(job,str(exc)[:1000],retry=False)
            except ConflictError:pass

    def _ingest_logs(self,run_id,handle,*,final=False,max_batches=4):
        cursor=self.evidence.log_cursor(run_id)
        for _ in range(max_batches):
            delta=self.notebook_env.pull_logs(handle,cursor.cursor,100,final=final)
            if not self.evidence.ingest_log_delta(run_id,cursor,delta.generation,delta.next_cursor,list(delta.entries),gap=delta.gap):
                return False,False
            next_cursor=LogCursor(delta.generation,delta.next_cursor)
            if not delta.has_more:return True,True
            if next_cursor==cursor:return True,False
            cursor=next_cursor
        return True,False

    def monitor(self,run_id,handle,job,manifest_sha256,bundle_ref,should_stop=lambda:False):
        policy=self._monitor_policy(handle)
        last_renew=time.monotonic();remote=policy.detached
        while not should_stop():
            run=self.runs.get(run_id)
            if run is None:return
            if remote and run.status==RunStatus.CANCEL_REQUESTED:
                retry_attempt=self.evidence.rearm_cancel_operation(run_id)
                if retry_attempt is not None:
                    # This is permitted only after the adapter durably proved
                    # the prior request was not sent. The attempt number gives
                    # the retry its own bounded, idempotent queue key.
                    with self.uow.transaction():
                        self.jobs.enqueue("run.cancel",{"run_id":run_id},
                                          dedup_key=f"cancel:{run_id}:retry:{retry_attempt}")
            try:log_claim_owned,logs_drained=self._ingest_logs(run_id,handle)
            except Exception:
                if not remote:raise
                # Log transport and exact-version status are independent
                # observations. A temporary output endpoint failure must not
                # hide a healthy status transition; final success still waits
                # for required output collection below.
                log_claim_owned,logs_drained=True,False
            if not log_claim_owned:return
            try:
                observed=self.notebook_env.inspect(handle)
            except Exception:
                if not remote:raise
                return
            if remote and observed.state=="RUNNING" and run.status in {RunStatus.STARTING,RunStatus.SUBMISSION_UNCERTAIN}:
                cancel_state=self.evidence.cancel_operation_state(run_id)
                with self.uow.transaction():
                    current=self.runs.get(run_id)
                    if current and current.status in {RunStatus.STARTING,RunStatus.SUBMISSION_UNCERTAIN}:
                        current.transition(RunStatus.RUNNING)
                        if cancel_state in {"NOT_SENT","RETRY_READY","INTENT","ACKNOWLEDGED","UNCONFIRMED"}:
                            current.transition(RunStatus.CANCEL_REQUESTED)
                        self.runs.save(current)
                        if current.status==RunStatus.CANCEL_REQUESTED and cancel_state in {"NOT_SENT","RETRY_READY"}:
                            retry_attempt=self.evidence.rearm_cancel_operation(run_id)
                            if retry_attempt is not None:
                                self.jobs.enqueue("run.cancel",{"run_id":run_id},
                                    dedup_key=f"cancel:{run_id}:retry:{retry_attempt}")
                        self._event(current,"run.cancel_requested" if current.status==RunStatus.CANCEL_REQUESTED else "run.running",
                                    {"recovered_exact_attempt":True,"cancel_intent_preserved":current.status==RunStatus.CANCEL_REQUESTED})
                run=self.runs.get(run_id)
            if not self._save_observation(run,observed,job):return
            if job and time.monotonic()-last_renew>=20:
                try:self.jobs.renew(job);last_renew=time.monotonic()
                except Exception:
                    return
            if observed.state=="RUNNING":
                if remote:
                    return
                else:self._pause(.2,should_stop)
                continue
            # Drain terminal logs when possible, but transport failure must not
            # hide exact terminal status or prevent checkpoint collection.
            try:log_claim_owned,logs_drained=self._ingest_logs(run_id,handle,final=True,max_batches=64)
            except Exception:
                if not remote:raise
                log_claim_owned,logs_drained=True,False
            if not log_claim_owned:return
            if not logs_drained:
                if remote:
                    if observed.state not in {"SUCCEEDED","CANCELLED","FAILED","TIMED_OUT"}:return
                    self.evidence.append_log(run_id,"Exact provider terminal status is available, but final log replay is pending or unavailable.","WARNING")
                else:
                    time.sleep(.05);continue
            run=self.runs.get(run_id)
            if observed.state=="SUCCEEDED":
                output=self.notebook_env.collect(handle)
                try:
                    with self.uow.transaction():
                        if job:self.jobs.ack(job)
                        else:self.jobs.settle_submission(run_id)
                        run=self.runs.get(run_id)
                        already_succeeded=run.status==RunStatus.SUCCEEDED
                        # A late contradictory provider observation must not
                        # rewrite a different terminal outcome as success.
                        if run.status.terminal and not already_succeeded:
                            raise ConflictError("Run already has a different terminal outcome")
                        if not already_succeeded:
                            primary_metric=(run.spec_snapshot.get("execution_spec",{}).get("evaluation",{}).get("metric"))
                            for key,value in output.result.get("measurements",{}).items():run.record_metric(key,float(value),primary=(key==primary_metric))
                            run.update_progress(1.0,0)
                            if run.status in {RunStatus.STARTING,RunStatus.QUEUED}:run.transition(RunStatus.RUNNING)
                            if not run.status.terminal:run.transition(RunStatus.SUCCEEDED)
                            run.error_message=None
                            self.runs.save(run)
                        for artifact in output.artifacts:self.evidence.add_artifact(run_id,artifact.get("kind","output"),artifact["path"],artifact["sha256"],artifact["size_bytes"],artifact)
                        self.evidence.save_execution(run_id,"SUCCEEDED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        self.evidence.finish_cancel_operation(run_id,"TERMINAL","Exact provider version completed; success won the cancellation race.")
                        if not already_succeeded:self._event(run,"run.succeeded")
                except ConflictError:return
                return
            if observed.state=="CANCELLED":
                checkpoint=None
                try:checkpoint=self.notebook_env.collect_checkpoint(handle)
                except Exception as exc:self.evidence.append_log(run_id,"Stopped checkpoint was not usable for resume: "+str(exc)[:500],"WARNING")
                try:
                    with self.uow.transaction():
                        run=self.runs.get(run_id)
                        if run.status.terminal and run.status!=RunStatus.CANCELLED:
                            raise ConflictError("Exact cancellation conflicts with an existing terminal run outcome")
                        if job:self.jobs.ack(job)
                        elif run.status!=RunStatus.CANCELLED:self.jobs.settle_submission(run_id)
                        already_cancelled=run.status==RunStatus.CANCELLED
                        if not already_cancelled:run.transition(RunStatus.CANCELLED);self.runs.save(run)
                        self.evidence.finish_cancel_operation(run_id,"TERMINAL","Exact provider status confirmed the cancelled attempt.")
                        if checkpoint:self.evidence.add_artifact(run_id,checkpoint["kind"],checkpoint["path"],checkpoint["sha256"],checkpoint["size_bytes"],{"resume_state":"verified-after-process-tree-termination"})
                        self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        if not already_cancelled:self._event(run,"run.cancelled")
                except ConflictError:return
                return
            if observed.state in {"TIMED_OUT","FAILED"}:
                checkpoint=None
                try:checkpoint=self.notebook_env.collect_checkpoint(handle)
                except Exception as exc:self.evidence.append_log(run_id,"Stopped checkpoint was not usable for resume: "+str(exc)[:500],"WARNING")
                try:
                    with self.uow.transaction():
                        run=self.runs.get(run_id)
                        if run.status.terminal and run.status!=RunStatus.FAILED:
                            raise ConflictError("Exact failed status conflicts with an existing terminal run outcome")
                        if job:self.jobs.fail(job,observed.detail or "Local process failed",retry=False)
                        elif not run.status.terminal:self.jobs.settle_submission(run_id)
                        already_failed=run.status==RunStatus.FAILED
                        if not run.status.terminal:run.transition(RunStatus.FAILED,error=observed.detail or "Local process failed");self.runs.save(run)
                        if checkpoint:self.evidence.add_artifact(run_id,checkpoint["kind"],checkpoint["path"],checkpoint["sha256"],checkpoint["size_bytes"],{"resume_state":"verified-after-process-tree-termination"})
                        self.evidence.save_execution(run_id,"FAILED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        if not already_failed:self._event(run,"run.failed")
                except ConflictError:return
                return
            if remote:
                return
            self._uncertain(run,observed.detail or "Local process disappeared without validated completion evidence.",job)
            return

    def _uncertain(self,run,reason,job):
        with self.uow.transaction():
            current=self.runs.get(run.id)
            if current and current.status in {RunStatus.QUEUED,RunStatus.STARTING,RunStatus.RUNNING,RunStatus.CANCEL_REQUESTED}:
                if current.status==RunStatus.CANCEL_REQUESTED:
                    self.evidence.ensure_cancel_not_sent(current.id,"User cancellation retained while launch outcome is reconciled")
                current.transition(RunStatus.SUBMISSION_UNCERTAIN,error=reason);self.runs.save(current)
                self.jobs.quarantine_submission(current.id,reason)
                self.evidence.append_log(current.id,reason,"ERROR")
                self._event(current,"run.submission_uncertain")
            if job:
                try:self.jobs.fail(job,reason,retry=False)
                except ConflictError:pass
