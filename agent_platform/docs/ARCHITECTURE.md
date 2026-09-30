# Historical architecture draft

This document describes the earlier provider/PostgreSQL draft and is retained as history.
The accepted current target is [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md).

## Decision: modular monolith first

The platform begins as one deployable application with strict internal boundaries.
Microservices, Kafka and Kubernetes are explicitly out of scope until load or organizational
boundaries require them.

```text
Web UI / MCP / CLI
        |
   Application API
        |
+---------------------------+
| application services      |
| orchestrator / worker     |
+-------------+-------------+
              |
        stable ports
              |
+-------------+-------------------------------------+
| Kaggle | future Colab | future Vast | GitHub | W&B|
+---------------------------------------------------+
```

The root Kaggle manager is treated as a legacy adapter source, not as the new domain model.

## Dependency rule

Dependencies point inward:

```text
apps -> application -> domain
providers/infrastructure -> ports <- application
```

Forbidden examples:

- `RunService` importing `kaggle_pool`;
- CoordinatorAgent calling W&B directly;
- UI knowing Kaggle cookie/session IDs;
- MCP exposing browser-cookie recovery as a platform-level command.

Provider-specific behavior lives behind ports.

## Equivalent of .h/.cpp in Python

The requested contract/implementation separation is retained without rewriting the ML stack
in C++:

```text
ports/compute.py                 # contract (.h role)
providers/kaggle/provider.py     # implementation (.cpp role)

ports/repositories.py            # contract
infrastructure/postgres/...      # implementation

ports/tracking.py                # contract
integrations/wandb/...           # implementation
```

Ports contain type contracts only. They do not import provider SDKs.

## SOLID mapping

**SRP** — WorkspaceService, RunService, provider adapters and collaboration each own one
reason to change.

**OCP** — Vast.ai is added by implementing ComputeProvider and registering it. RunService
does not change.

**LSP** — all compute providers must honor submit/status/logs/cancel semantics and map their
native state into ComputeState.

**ISP** — compute submission, monitoring, control and inventory are separate protocols;
tracking, source control and artifact storage are separate ports.

**DIP** — application code depends on ports. SDKs are imported only from outer adapters.

## Domain model

### Workspace

Competition/workshop boundary. Owns members, ideas, experiments, runs, artifacts and events.

### Idea

Human/research-level hypothesis. One idea may produce many experiments.

### Experiment

Immutable intent/configuration as much as possible:

- hypothesis/change summary;
- baseline experiment relation;
- source revision and notebook artifact;
- dataset version;
- validation scope;
- target metrics;
- config/tags/notes.

### Run

One execution attempt of an Experiment on one compute provider/account.

```text
PENDING -> QUEUED -> STARTING -> RUNNING -> SUCCEEDED
                    |            |
                    +-----------> FAILED
                    +-----------> CANCEL_REQUESTED -> CANCELLED
```

Run owns operational state: ETA, progress, current metrics, remote run IDs and errors.

### Event

Append-oriented collaboration/audit feed:

- run.queued / run.started / run.heartbeat / run.updated / run.failed;
- experiment.created / experiment.code_prepared;
- comment.created;
- later: agent.task.*, artifact.*, dataset.*.

The UI should render from current entities and use events for realtime invalidation/audit.

## Agent team

Keep the role count small:

1. **CoordinatorAgent** converts a user request into a structured ExperimentPlan.
2. **CodeAgent** prepares a source revision/notebook and returns CodePreparationResult.
3. **Execution** is deterministic application code (RunService + RunExecutor), not an LLM.
4. **AnalysisAgent** compares completed metrics/artifacts with the baseline and writes a report.

Execution is deliberately not delegated to a free-form agent. Scheduling/cancellation/state
transitions must remain deterministic.

Agent-to-agent communication uses typed objects, not unbounded conversational text.

Example:

```text
"replace attention with Gated DeltaNet"
        |
CoordinatorAgent
        v
ExperimentPlan
        |
CodeAgent
        v
CodePreparationResult
        |
ExperimentService / RunService
        v
ComputeProvider
        |
AnalysisAgent after completion
```

## Compute providers

Required semantics:

- `submit(ComputeRequest) -> ComputeHandle`
- `status(handle) -> ComputeStatus`
- `logs(handle)`
- `cancel(handle)`
- `list_accounts()`

Kaggle is first and wraps the current implementation. Colab SSH and Vast.ai should be added
only when their actual lifecycle semantics are known.

## Team + external platforms

### GitHub

Source-of-truth for source revisions, notebook snapshots, branches, commits, PR review.

Implement `SourceControl`; do not mirror full Git history in PostgreSQL.

### W&B

Source-of-truth for high-volume training curves/model/data artifacts when enabled.
PostgreSQL stores the current summary metrics needed by dashboard/search.

Implement `ExperimentTracker`; RunService remains independent of W&B.

### Notion

Optional documentation sink for research summaries/meeting notes. It should not own run state,
scheduling or experiment identity.

## Persistence

The SQL draft supports one database/schema per competition in production while retaining
`workspace_id` so local development can host multiple workspaces in one database.

Durable production adapters should implement:

- WorkspaceRepository / ExperimentRepository / RunRepository;
- EventPublisher + EventReader;
- JobQueue using `FOR UPDATE SKIP LOCKED`.

No external message broker is required initially.

## Realtime UI

User actions must be acknowledged immediately:

```text
UI -> POST launch -> Run(QUEUED) returned immediately
                         |
                      worker
                         |
                  compute provider
                         |
                  event / heartbeat
                         |
                    WebSocket -> UI
```

A slow Kaggle request must never make the browser look frozen.

## ETA

Preferred sources in order:

1. notebook instrumentation through NotebookReporter;
2. provider-native progress if trustworthy;
3. historical estimator once enough comparable runs exist;
4. unknown.

Do not fabricate ETA from elapsed time alone.

## Security boundaries

Before team deployment:

- API authentication;
- workspace RBAC;
- encrypted/secret-manager-backed provider credentials;
- per-run telemetry tokens;
- audit events for destructive actions;
- never return Kaggle tokens/cookies to clients.

These are required before binding the API beyond localhost.
