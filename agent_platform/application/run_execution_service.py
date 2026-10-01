"""Bounded local worker orchestration over narrow persistence/bundle/environment ports."""
from __future__ import annotations
import time
import math
from datetime import datetime
from typing import Callable
from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.jobs import Job, JobQueue
from agent_platform.ports.notebook_env import NotebookEnv
from agent_platform.ports.repositories import RunRepository
from agent_platform.ports.transactions import UnitOfWork
from agent_platform.ports.workbench import BundleStore, LogCursor, RunEvidenceStore

class RunExecutionService:
    def __init__(self, runs: RunRepository, jobs: JobQueue, events: EventPublisher,
                 unit_of_work: UnitOfWork, evidence: RunEvidenceStore, bundles: BundleStore,
                 notebook_env: NotebookEnv) -> None:
        self.runs,self.jobs,self.events,self.uow=runs,jobs,events,unit_of_work
        self.evidence,self.bundles,self.notebook_env=evidence,bundles,notebook_env

    def _event(self,run,name,extra=None):
        payload={"experiment_id":run.experiment_id,"status":run.status.value,"progress":run.progress,"metrics":dict(run.metrics)}
        if extra:payload.update(extra)
        self.events.publish(DomainEvent(workspace_id=run.workspace_id,event_type=name,aggregate_type="run",aggregate_id=run.id,
            actor_id=run.requested_by,payload=payload))

    def _save_observation(self,run,observed,job=None):
        progress=observed.progress
        metrics=observed.metrics or {}
        if progress is None and not metrics:return True
        measured_at=observed.measurement_at or observed.observed_at
        wall_now=datetime.now(tz=measured_at.tzinfo) if measured_at.tzinfo else datetime.utcnow()
        if (measured_at-wall_now).total_seconds()>5 or (wall_now-measured_at).total_seconds()>60:return True
        spec=run.spec_snapshot.get("execution_spec",{});evaluation=spec.get("evaluation",{})
        registered=evaluation.get("metrics",[evaluation.get("metric")])
        if not isinstance(registered,list):registered=[]
        valid_metrics={}
        for name,value in metrics.items():
            if isinstance(name,str) and name in registered and type(value) in (int,float) and math.isfinite(value):
                valid_metrics[name]=float(value)
        if progress is not None and (type(progress) not in (int,float) or not math.isfinite(progress) or not 0<=progress<=1):progress=None
        if progress is None and not valid_metrics:return True
        eta=None
        for _ in range(3):
            try:
                with self.uow.transaction():
                    if job:self.jobs.renew(job)
                    current=self.runs.get(run.id)
                    if current is None or current.status not in {RunStatus.RUNNING,RunStatus.CANCEL_REQUESTED}:return True
                    eta=None
                    if progress is not None:
                        if progress>=1:eta=0
                        elif progress>0 and current.started_at:
                            elapsed=max(0.0,(measured_at-current.started_at).total_seconds())
                            if elapsed>0:eta=max(0,int(elapsed*(1-progress)/progress))
                    before_progress,before_metrics=current.progress,dict(current.metrics)
                    if progress is not None:current.update_progress(float(progress),eta)
                    primary=evaluation.get("metric")
                    for name,value in valid_metrics.items():current.record_metric(name,value,primary=(name==primary))
                    if before_progress!=current.progress or before_metrics!=current.metrics:
                        self.runs.save(current)
                        self._event(current,"run.observed",{"observed_at":measured_at.isoformat(),"eta_seconds":current.eta_seconds})
                return True
            except ConflictError:
                if job:
                    try:self.jobs.renew(job)
                    except ConflictError:return False
                continue
        return True

    def execute_submission(self,job,should_stop=lambda:False):
        run_id=job.payload["run_id"];handle=None;started=False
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
            prepared=self.bundles.create(run.id,spec)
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
            handle=self.notebook_env.prepare(prepared.ref,run.id,prepared.manifest_sha256)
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
            receipt=self.notebook_env.submit(handle);started=True;handle=receipt.handle
            with self.uow.transaction():
                current=self.runs.get(run_id)
                if current.status==RunStatus.STARTING:current.transition(RunStatus.RUNNING);self.runs.save(current)
                self.evidence.save_execution(run_id,"RUNNING",handle,manifest_sha256=prepared.manifest_sha256,bundle_ref=prepared.ref)
                self._event(current,"run.running")
            self.monitor(run_id,handle,job,prepared.manifest_sha256,prepared.ref,should_stop)
        except BaseException as exc:
            if isinstance(exc,ConflictError):
                # The current claim owner or startup reconciliation now owns
                # this durable intent. A stale handler must write nothing.
                return
            try:
                current=self.runs.get(run_id)
                if current is None:return
                if started or handle is not None and current.status in {RunStatus.STARTING,RunStatus.RUNNING}:
                    self._uncertain(current,"Local launch outcome is ambiguous: "+str(exc)[:500],job)
                elif not current.status.terminal:
                    with self.uow.transaction():
                        current.transition(RunStatus.FAILED,error=str(exc)[:1000]);self.runs.save(current)
                        self.evidence.append_log(run_id,"Local preparation failed: "+str(exc)[:3000],"ERROR")
                        self.jobs.fail(job,str(exc)[:1000],retry=False);self._event(current,"run.failed")
            except Exception:pass

    def process_cancel(self, job):
        """Send a durable cancellation intent to the exact saved attempt.

        Acknowledging this job records that the adapter accepted the request;
        the run remains CANCEL_REQUESTED until monitor verifies process-tree exit.
        """
        run_id=job.payload["run_id"]
        try:
            self.jobs.renew(job)
            run=self.runs.get(run_id)
            if run is None or run.status!=RunStatus.CANCEL_REQUESTED:
                self.jobs.ack(job)
                return
            saved=self.evidence.execution(run_id)
            if not saved or not saved.handle:
                # The submit worker owns preparation/launch. Its persisted run
                # status check will stop before launch, or startup recovery will
                # mark an unidentifiable outcome uncertain.
                self.jobs.ack(job)
                return
            receipt=self.notebook_env.request_cancel(saved.handle)
            if receipt.terminal_confirmed:
                message="Local adapter confirmed process-tree termination; monitor will commit the terminal state."
            elif receipt.acknowledged:
                message="Local adapter acknowledged cancellation; waiting for verified process-tree termination."
            else:
                message="Local adapter did not confirm the cancellation request; run remains CANCEL_REQUESTED while status is reconciled."
            self.evidence.append_log(run_id,message)
            self.jobs.ack(job)
            # Deliberately do not mark the run terminal from this receipt.
            _=receipt
        except ConflictError:
            return
        except Exception as exc:
            try:self.jobs.fail(job,str(exc)[:1000],retry=True)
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
        last_renew=time.monotonic();cancel_confirmed=False
        while not should_stop():
            run=self.runs.get(run_id)
            if run is None:return
            if run.status==RunStatus.CANCEL_REQUESTED and not cancel_confirmed:
                receipt=self.notebook_env.request_cancel(handle);cancel_confirmed=receipt.terminal_confirmed
                message=("Cancellation confirmed; waiting for monitor reconciliation." if receipt.terminal_confirmed else
                         "Cancellation acknowledged; waiting for verified process-tree termination." if receipt.acknowledged else
                         "Cancellation request was not acknowledged; run remains CANCEL_REQUESTED while status is reconciled.")
                self.evidence.append_log(run_id,message)
            log_claim_owned,logs_drained=self._ingest_logs(run_id,handle)
            if not log_claim_owned:return
            observed=self.notebook_env.inspect(handle)
            if not self._save_observation(run,observed,job):return
            if job and time.monotonic()-last_renew>=20:
                try:self.jobs.renew(job);last_renew=time.monotonic()
                except Exception:
                    return
            if observed.state=="RUNNING":time.sleep(.2);continue
            # A terminal adapter state is only committed after every currently
            # available log byte (including a final partial UTF-8 line) is
            # durably ingested. Continue polling if a bounded batch remains.
            log_claim_owned,logs_drained=self._ingest_logs(run_id,handle,final=True,max_batches=64)
            if not log_claim_owned:return
            if not logs_drained:
                time.sleep(.05);continue
            run=self.runs.get(run_id)
            if observed.state=="SUCCEEDED":
                output=self.notebook_env.collect(handle)
                try:
                    with self.uow.transaction():
                        if job:self.jobs.ack(job)
                        run=self.runs.get(run_id)
                        primary_metric=(run.spec_snapshot.get("execution_spec",{}).get("evaluation",{}).get("metric"))
                        for key,value in output.result.get("measurements",{}).items():run.record_metric(key,float(value),primary=(key==primary_metric))
                        run.update_progress(1.0,0)
                        if run.status in {RunStatus.STARTING,RunStatus.QUEUED}:run.transition(RunStatus.RUNNING)
                        if not run.status.terminal:run.transition(RunStatus.SUCCEEDED)
                        self.runs.save(run)
                        for artifact in output.artifacts:self.evidence.add_artifact(run_id,artifact.get("kind","output"),artifact["path"],artifact["sha256"],artifact["size_bytes"],artifact)
                        self.evidence.save_execution(run_id,"SUCCEEDED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        self._event(run,"run.succeeded")
                except ConflictError:return
                return
            if run.status in {RunStatus.CANCEL_REQUESTED,RunStatus.SUBMISSION_UNCERTAIN} and (cancel_confirmed or observed.state=="CANCELLED"):
                checkpoint=None
                try:checkpoint=self.notebook_env.collect_checkpoint(handle)
                except Exception as exc:self.evidence.append_log(run_id,"Stopped checkpoint was not usable for resume: "+str(exc)[:500],"WARNING")
                try:
                    with self.uow.transaction():
                        if job:self.jobs.ack(job)
                        run=self.runs.get(run_id);run.transition(RunStatus.CANCELLED);self.runs.save(run)
                        if checkpoint:self.evidence.add_artifact(run_id,checkpoint["kind"],checkpoint["path"],checkpoint["sha256"],checkpoint["size_bytes"],{"resume_state":"verified-after-process-tree-termination"})
                        self.evidence.save_execution(run_id,"CANCELLED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        self._event(run,"run.cancelled")
                except ConflictError:return
                return
            if observed.state in {"TIMED_OUT","FAILED"}:
                checkpoint=None
                try:checkpoint=self.notebook_env.collect_checkpoint(handle)
                except Exception as exc:self.evidence.append_log(run_id,"Stopped checkpoint was not usable for resume: "+str(exc)[:500],"WARNING")
                try:
                    with self.uow.transaction():
                        if job:self.jobs.fail(job,observed.detail or "Local process failed",retry=False)
                        run=self.runs.get(run_id)
                        if not run.status.terminal:run.transition(RunStatus.FAILED,error=observed.detail or "Local process failed");self.runs.save(run)
                        if checkpoint:self.evidence.add_artifact(run_id,checkpoint["kind"],checkpoint["path"],checkpoint["sha256"],checkpoint["size_bytes"],{"resume_state":"verified-after-process-tree-termination"})
                        self.evidence.save_execution(run_id,"FAILED",handle,manifest_sha256=manifest_sha256,bundle_ref=bundle_ref)
                        self._event(run,"run.failed")
                except ConflictError:return
                return
            self._uncertain(run,observed.detail or "Local process disappeared without validated completion evidence.",job)
            return

    def _uncertain(self,run,reason,job):
        with self.uow.transaction():
            current=self.runs.get(run.id)
            if current and current.status in {RunStatus.QUEUED,RunStatus.STARTING,RunStatus.RUNNING,RunStatus.CANCEL_REQUESTED}:
                current.transition(RunStatus.SUBMISSION_UNCERTAIN,error=reason);self.runs.save(current)
                self.jobs.quarantine_submission(current.id,reason)
                self.evidence.append_log(current.id,reason,"ERROR")
                self._event(current,"run.submission_uncertain")
            if job:
                try:self.jobs.fail(job,reason,retry=False)
                except ConflictError:pass
