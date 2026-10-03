"""Owner-controlled, durable mirroring of persisted run snapshots to Notion."""

from dataclasses import dataclass
import hashlib
import json
import re
import uuid

from agent_platform.ports.errors import ConflictError, NotFoundError
from agent_platform.ports.notion import NotionTransportError


_PAGE_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_BATCH_SIZE = 3


@dataclass(frozen=True, slots=True)
class JobDisposition:
    retry: bool = False
    retry_after_seconds: int | None = None
    category: str = ""


class NotionMirrorService:
    def __init__(self, workspace_id, store, transport, runs):
        self.workspace_id, self.store, self.transport, self.runs = workspace_id, store, transport, runs

    def status(self):
        binding = self.store.status()
        sync_pending = binding.sync_requested_version > binding.sync_acknowledged_version
        return {
            "enabled": binding.enabled,
            "binding_version": binding.version,
            "parent_page_id": binding.parent_page_id,
            "collection_state": binding.collection_state,
            "database_id": binding.database_id,
            "data_source_id": binding.data_source_id,
            "database_url": binding.database_url,
            "collection_job_id": binding.collection_job_id,
            "sync_state": binding.sync_state,
            "sync_job_id": binding.sync_job_id,
            "desired_sync_version": binding.sync_requested_version,
            "acknowledged_sync_version": binding.sync_acknowledged_version,
            "pending": sync_pending or binding.collection_state in {"QUEUED", "CREATE_INTENT"}
                       or binding.sync_state in {"QUEUED", "RUNNING"},
            "last_sync_at": binding.last_sync_at,
            "error_category": binding.error_category,
            "required_action": binding.required_action,
        }

    def run_status(self, run_id, current_run_version):
        """Project cached mirror state for a run without contacting Notion."""
        binding = self.store.status()
        mirror = self.store.get_run_mirror(run_id)
        same_binding = mirror is not None and mirror.binding_version == binding.version
        raw_page_id = mirror.remote_page_id if same_binding and binding.enabled else None
        # A page handle is only surfaced when it is a well-formed UUID, so the GUI can
        # never render a link or a "current page" action for an unvalidated value.
        page_id = None
        page_url = None
        if raw_page_id is not None and _PAGE_ID.fullmatch(raw_page_id):
            canonical = str(uuid.UUID(raw_page_id))
            page_id = canonical
            page_url = f"https://www.notion.so/{uuid.UUID(raw_page_id).hex}"

        pending = False
        if not binding.enabled:
            state = "DISABLED"
        elif mirror is None:
            state = "UNMAPPED"
        elif not same_binding:
            state = "STALE_BINDING"
        elif mirror.create_state == "UNCERTAIN":
            state = "UNCERTAIN"
        else:
            acknowledged = mirror.acknowledged_version or 0
            # Revision dirtiness is tracked independently of the reported state: a failed or
            # in-flight sync normally leaves desired/current ahead of the acknowledged revision,
            # so dirtiness alone must never be allowed to overwrite a real outcome.
            pending = mirror.desired_version > acknowledged or current_run_version > acknowledged
            if mirror.state in {"ERROR", "WAITING_USER", "RUNNING"}:
                state = mirror.state
            elif mirror.state == "PENDING":
                state = "PENDING"
            else:
                # Only a settled snapshot (for example SYNCED) is re-labelled by dirtiness.
                state = "PENDING" if pending else mirror.state

        return {
            "run_id": run_id,
            "status": state,
            "enabled": binding.enabled,
            "binding_version": binding.version,
            "mirror_binding_version": mirror.binding_version if mirror else None,
            "collection_state": binding.collection_state,
            "collection_url": binding.database_url if binding.enabled and binding.collection_state == "READY" else None,
            "page_id": page_id,
            "page_url": page_url,
            "current_run_version": current_run_version,
            "desired_version": mirror.desired_version if same_binding else None,
            "acknowledged_version": mirror.acknowledged_version if same_binding else None,
            "pending": pending,
            "create_state": mirror.create_state if same_binding else None,
            "last_sync_at": binding.last_sync_at,
            "error_category": mirror.error_category if same_binding else None,
            "required_action": binding.required_action if binding.enabled else None,
        }

    def configure(self, parent_page_id):
        if not isinstance(parent_page_id, str) or not _PAGE_ID.fullmatch(parent_page_id):
            raise ValueError("Notion parent page ID must be a hyphenated UUID")
        try:
            normalized = str(uuid.UUID(parent_page_id))
        except ValueError as exc:
            raise ValueError("Notion parent page ID must be a valid UUID") from exc
        self.store.configure(normalized)
        return self.status()

    def initialize(self, *, confirm_absent=False):
        _, job_id = self.store.queue_collection_init(confirm_absent=confirm_absent)
        return {**self.status(), "job_id": job_id}

    def request_sync(self, *, confirm_absent_run_id=None):
        if confirm_absent_run_id:
            if self.runs.get(confirm_absent_run_id) is None:
                raise NotFoundError("Run not found")
        _, job_id = self.store.queue_sync(confirm_absent_run_id=confirm_absent_run_id)
        return {**self.status(), "job_id": job_id}

    def process_job(self, job):
        try:
            if job.kind == "notion.collection.initialize":
                return self._initialize_collection(job)
            if job.kind == "notion.runs.sync":
                return self._sync_runs(job)
            return JobDisposition(category="NOTION_UNKNOWN_JOB")
        except NotionTransportError as exc:
            binding_version = job.payload.get("binding_version")
            lease_token = job.lease_token
            if job.kind == "notion.collection.initialize":
                if exc.category == "NOTION_COLLECTION_SEARCH_INCOMPLETE":
                    self.store.fail_collection(
                        job.id, binding_version, lease_token, state="WAITING_USER", category=exc.category,
                        action="The bounded Notion search returned more results than it can safely inspect. Narrow the selected page's matching collection names, then retry initialization.",
                    )
                    return JobDisposition(category=exc.category)
                if exc.outcome_unknown:
                    self.store.fail_collection(
                        job.id, binding_version, lease_token, state="WAITING_USER", category=exc.category,
                        action="Inspect the selected Notion page for the collection. If it is absent, run `ailab notion initialize --confirm-absent`.",
                    )
                    return JobDisposition(category=exc.category)
                if exc.retryable:
                    self.store.defer_job(job.id, binding_version, lease_token, job.kind, exc.category)
                    return JobDisposition(True, exc.retry_after_seconds, exc.category)
                self.store.fail_collection(
                    job.id, binding_version, lease_token, state="ERROR", category=exc.category,
                    action="Check the selected page and Notion integration permissions, then run `ailab notion initialize` again.",
                )
                return JobDisposition(category=exc.category)
            if exc.category == "NOTION_RUN_SEARCH_INCOMPLETE":
                self.store.fail_sync(
                    job.id, binding_version, lease_token, category=exc.category,
                    action="The run-marker query returned more pages than the bounded read can verify. Resolve duplicate run markers in Notion, then queue another sync.",
                )
                return JobDisposition(category=exc.category)
            if exc.retryable:
                self.store.defer_job(job.id, binding_version, lease_token, job.kind, exc.category)
                return JobDisposition(True, exc.retry_after_seconds, exc.category)
            self.store.fail_sync(
                job.id, binding_version, lease_token, category=exc.category,
                action="Check the Notion connection and selected collection, then run `ailab notion sync` again.",
            )
            return JobDisposition(category=exc.category)
        except Exception:
            binding_version = job.payload.get("binding_version")
            lease_token = job.lease_token
            if job.kind == "notion.collection.initialize":
                self.store.fail_collection(job.id, binding_version, lease_token, state="ERROR", category="NOTION_INTERNAL",
                                           action="Inspect coordinator health and retry `ailab notion initialize`.")
            else:
                self.store.fail_sync(job.id, binding_version, lease_token, category="NOTION_INTERNAL",
                                     action="Inspect coordinator health and retry `ailab notion sync`.")
            return JobDisposition(category="NOTION_INTERNAL")

    def _initialize_collection(self, job):
        binding_version = job.payload.get("binding_version")
        lease_token = job.lease_token
        binding = self.store.begin_collection(job.id, binding_version, lease_token)
        if binding is None or binding.collection_state == "READY":
            return JobDisposition()
        title = f"AI Experiment Runs · {self.workspace_id}"
        marker = binding.collection_marker
        matches = self.transport.find_collections(binding.parent_page_id, title, marker)
        if len(matches) == 1:
            self.transport.assert_job_active()
            if self.store.save_collection(job.id, binding_version, lease_token, matches[0]):
                return JobDisposition()
            return JobDisposition()
        if len(matches) > 1:
            self.store.fail_collection(
                job.id, binding_version, lease_token, state="WAITING_USER", category="NOTION_DUPLICATE_COLLECTION",
                action="Choose one matching run collection in Notion, then configure that collection's parent page before retrying.",
            )
            return JobDisposition(category="NOTION_DUPLICATE_COLLECTION")
        if binding.collection_create_attempted:
            self.store.fail_collection(
                job.id, binding_version, lease_token, state="WAITING_USER", category="NOTION_CREATE_UNRESOLVED",
                action="Inspect the selected Notion page for the collection. If it is absent, run `ailab notion initialize --confirm-absent`.",
            )
            return JobDisposition(category="NOTION_CREATE_UNRESOLVED")
        if not self.store.mark_collection_create_intent(job.id, binding_version, lease_token):
            return JobDisposition()
        self.transport.assert_job_active()
        if not self.store.owns_active_claim(job.id, lease_token):
            return JobDisposition()
        try:
            remote = self.transport.create_collection(binding.parent_page_id, title, marker)
        except NotionTransportError as exc:
            # A definite rejection (for example 403 or 429) proves the create
            # did not happen. Keep the durable retry safe; only ambiguous
            # outcomes retain CREATE_INTENT for reconciliation.
            if not exc.outcome_unknown:
                self.store.reset_collection_create_intent(job.id, binding_version, lease_token)
            raise
        self.transport.assert_job_active()
        if not self.store.save_collection(job.id, binding_version, lease_token, remote):
            return JobDisposition()
        return JobDisposition()

    @staticmethod
    def _text(value):
        return "" if value is None else str(value)

    def _snapshot(self, run):
        pinned = run.spec_snapshot if isinstance(run.spec_snapshot, dict) else {}
        execution = pinned.get("execution_spec", {}) if isinstance(pinned.get("execution_spec", {}), dict) else {}
        evaluation = execution.get("evaluation") if isinstance(execution.get("evaluation"), dict) else None
        pins = {}
        for key, value in (
            ("code_ref", pinned.get("code_ref")),
            ("code_sha256", execution.get("source_sha256")),
            ("data_version", pinned.get("dataset_version")),
            ("data_sha256", execution.get("data_path_sha256")),
            ("evaluation", evaluation),
        ):
            if value not in (None, ""):
                pins[key] = value
        data_scope = self._text(pinned.get("validation_scope"))
        synthetic_policy = evaluation.get("synthetic_data_policy") if evaluation else None
        if synthetic_policy:
            data_scope = (data_scope + "; " if data_scope else "") + "synthetic: " + str(synthetic_policy)
        return {
            "run_id": run.id,
            "name": self._text(pinned.get("name")),
            "state": run.status.value,
            "notebook_type": self._text(execution.get("notebook_type")),
            "idea": self._text(pinned.get("objective")),
            "launcher": run.requested_by,
            "pins": pins,
            "measurements": dict(run.metrics),
            "data_scope": data_scope,
            "eta_seconds": run.eta_seconds,
        }

    @staticmethod
    def _values(snapshot, marker):
        return {
            "Name": snapshot["name"],
            "AI Lab Run ID": snapshot["run_id"],
            "AI Lab Create Marker": marker,
            "State": snapshot["state"],
            "Notebook Type": snapshot["notebook_type"],
            "Idea": snapshot["idea"],
            "Launcher": snapshot["launcher"],
            "Pins": json.dumps(snapshot["pins"], sort_keys=True, separators=(",", ":"), allow_nan=False),
            "Measurements": json.dumps(snapshot["measurements"], sort_keys=True, separators=(",", ":"), allow_nan=False),
            "Data Scope": snapshot["data_scope"],
            "ETA seconds": snapshot["eta_seconds"],
        }

    @staticmethod
    def _digest(snapshot):
        encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _set_run_failure(self, job, binding_version, mirror, *, state, category, create_state=None, action=None):
        self.store.fail_run(job.id, binding_version, job.lease_token, mirror.run_id, state=state,
                            category=category, create_state=create_state, action=action)
        return JobDisposition(category=category)

    def _provider_failure(self, job, binding_version, mirror, error, *, creating=False, updating=False):
        if creating and error.outcome_unknown:
            return self._set_run_failure(
                job, binding_version, mirror, state="WAITING_USER", category=error.category,
                create_state="UNCERTAIN",
                action=f"Inspect the Notion run collection for marker `{mirror.create_marker}`. If absent, run `ailab notion sync --confirm-absent-run {mirror.run_id}`.",
            )
        if error.retryable or (updating and error.outcome_unknown):
            self.store.defer_job(
                job.id, binding_version, job.lease_token, job.kind, error.category,
                run_id=mirror.run_id if creating else None,
                create_state="PREPARED" if creating and not error.outcome_unknown else None,
            )
            return JobDisposition(True, error.retry_after_seconds, error.category)
        if error.category == "NOTION_NOT_FOUND":
            return self._set_run_failure(
                job, binding_version, mirror, state="WAITING_USER", category=error.category,
                action="The mapped Notion page is missing or no longer shared. Inspect the collection and reconfigure the binding before syncing again.",
            )
        create_state = "PREPARED" if creating and not error.outcome_unknown else None
        return self._set_run_failure(
            job, binding_version, mirror, state="ERROR", category=error.category, create_state=create_state,
            action="Check the Notion connection, page grant and collection schema, then run `ailab notion sync` again.",
        )

    def _sync_one(self, job, binding, run):
        binding_version = binding.version
        snapshot = self._snapshot(run)
        digest = self._digest(snapshot)
        marker = f"ailab:run:{self.workspace_id}:{run.id}"
        mirror = self.store.prepare_run(job.id, binding_version, job.lease_token,
                                        run.id, run.version, marker, snapshot, digest)
        if mirror is None:
            return JobDisposition()
        # If another snapshot version was already recorded, finish that newer desired value.
        snapshot, digest = mirror.desired_snapshot, mirror.desired_hash
        values = self._values(snapshot, marker)
        try:
            if mirror.remote_page_id:
                page = self.transport.get_run_page(mirror.remote_page_id)
                if page.platform_values.get("AI Lab Run ID") != run.id or page.platform_values.get("AI Lab Create Marker") != marker:
                    return self._set_run_failure(
                        job, binding_version, mirror, state="WAITING_USER", category="NOTION_PAGE_IDENTITY_MISMATCH",
                        action="Inspect the mapped Notion page and workspace binding before syncing again.",
                    )
            else:
                pages = self.transport.find_run_pages(binding.data_source_id, marker)
                if len(pages) > 1:
                    return self._set_run_failure(
                        job, binding_version, mirror, state="WAITING_USER", category="NOTION_DUPLICATE_RUN_PAGE",
                        action="Choose one page with this run marker and remove or archive the duplicate before syncing again.",
                    )
                if pages:
                    if not self.store.save_run_page(job.id, binding_version, job.lease_token, run.id, pages[0]):
                        return JobDisposition()
                    page = self.transport.get_run_page(pages[0].page_id)
                elif mirror.create_state in {"CREATE_INTENT", "UNCERTAIN"}:
                    return self._set_run_failure(
                        job, binding_version, mirror, state="WAITING_USER", category="NOTION_CREATE_UNRESOLVED",
                        create_state="UNCERTAIN",
                        action=f"Inspect the Notion run collection for marker `{marker}`. If absent, run `ailab notion sync --confirm-absent-run {run.id}`.",
                    )
                else:
                    if not self.store.mark_run_create_intent(job.id, binding_version, job.lease_token, run.id,
                                                             mirror.desired_version, digest):
                        return JobDisposition()
                    self.transport.assert_job_active()
                    if not self.store.owns_active_claim(job.id, job.lease_token):
                        return JobDisposition()
                    try:
                        created = self.transport.create_run_page(binding.data_source_id, values)
                    except NotionTransportError as exc:
                        return self._provider_failure(job, binding_version, mirror, exc, creating=True)
                    if not self.store.save_run_page(job.id, binding_version, job.lease_token, run.id, created):
                        return JobDisposition()
                    page = self.transport.get_run_page(created.page_id)
            if page.platform_values != values:
                self.transport.assert_job_active()
                if not self.store.owns_active_claim(job.id, job.lease_token):
                    return JobDisposition()
                try:
                    self.transport.update_run_page(page.page_id, values)
                except NotionTransportError as exc:
                    return self._provider_failure(job, binding_version, mirror, exc, updating=True)
                page = self.transport.get_run_page(page.page_id)
            if page.platform_values != values:
                return self._set_run_failure(
                    job, binding_version, mirror, state="ERROR", category="NOTION_READBACK_MISMATCH",
                    action="The Notion page did not retain the platform-owned run fields. Check its schema and retry the sync.",
                )
            self.transport.assert_job_active()
            if not self.store.acknowledge_run(
                job.id, binding_version, job.lease_token, run.id, mirror.desired_version, digest, page,
                run.created_at.isoformat(),
            ):
                # A newer local snapshot may have been committed while Notion
                # was responding. Keep the cursor before this run and queue a
                # continuation so the latest source version is read again.
                self.store.finish_sync_batch(job.id, binding_version, job.lease_token, has_more=True)
                return JobDisposition()
            return JobDisposition()
        except NotionTransportError as exc:
            return self._provider_failure(job, binding_version, mirror, exc, updating=bool(mirror.remote_page_id))

    def _sync_runs(self, job):
        binding_version = job.payload.get("binding_version")
        binding = self.store.begin_sync(job.id, binding_version, job.lease_token)
        if binding is None:
            return JobDisposition()
        after = None
        if binding.sync_cursor_created_at and binding.sync_cursor_run_id:
            after = (binding.sync_cursor_created_at, binding.sync_cursor_run_id)
        runs = self.runs.list_page(after=after, limit=_BATCH_SIZE + 1)
        has_more = len(runs) > _BATCH_SIZE
        for run in runs[:_BATCH_SIZE]:
            outcome = self._sync_one(job, binding, run)
            if outcome.retry or outcome.category:
                return outcome
        self.transport.assert_job_active()
        self.store.finish_sync_batch(job.id, binding_version, job.lease_token, has_more=has_more)
        return JobDisposition()
