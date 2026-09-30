# Incremental migration plan

The goal is to preserve the working Kaggle manager while moving stable responsibilities into
the new architecture.

## Phase 0 — this draft

- add domain/ports/application boundaries;
- keep root Kaggle files untouched;
- wrap `kaggle_pool` with KaggleComputeProvider;
- add in-memory API/worker/event flow;
- add telemetry/comment UI concepts;
- define PostgreSQL schema and external integration ports.

Exit criterion: unit tests pass and current Kaggle UI/MCP still start unchanged.

## Phase 1 — durable workspace/run history

Implement PostgreSQL repositories + JobQueue + EventStore.

Order:

1. WorkspaceRepository;
2. ExperimentRepository;
3. RunRepository;
4. Event store;
5. job queue with SKIP LOCKED;
6. comments/artifacts/agent tasks.

Switch composition root from in-memory to PostgreSQL via configuration. Application services
must not change.

Exit criterion: API restart does not lose experiment/run history.

## Phase 2 — make new run path production-safe

- resolve Kaggle submit response into exact session ID;
- periodic status reconciliation;
- robust retry/idempotency keys;
- orphan-run recovery after worker restart;
- explicit provider timeout/backoff;
- notebook artifact snapshot before submit;
- secret references rather than raw credentials.

Exit criterion: a run can be launched/cancelled/recovered entirely through the new API.

## Phase 3 — GitHub + W&B

GitHub adapter:

- create experiment branch;
- commit agent-produced notebook/source;
- persist commit SHA to Experiment.code_ref;
- link PR/review where useful.

W&B adapter:

- start tracker run using platform run ID;
- log summary + high-volume metric history;
- attach model/dataset artifacts;
- keep dashboard summary in PostgreSQL.

Exit criterion: every run is reproducible from source revision + dataset/config metadata.

## Phase 4 — natural-language agent flow

Implement concrete CoordinatorAgent and CodeAgent.

Guardrails:

- coordinator emits validated ExperimentPlan only;
- code agent works on a branch/worktree, never main;
- source diff is stored before execution;
- compute budget/provider constraints are explicit fields;
- deterministic services perform launch/cancel;
- agent cannot bypass workspace/provider permissions.

Then enable `POST /v1/commands`.

Exit criterion: request such as "replace attention with Gated DeltaNet" creates a reviewable
experiment and run without hidden state.

## Phase 5 — migrate frontend

Replace the old account-centric screen gradually:

1. Overview / running runs;
2. Run detail + logs + comments;
3. Experiment history/comparison;
4. Compute account/quota page;
5. command bar;
6. team/RBAC;
7. data/artifact pages.

Keep old UI available until account/login/recovery parity exists.

## Phase 6 — additional compute

Add providers independently:

```text
providers/colab/provider.py
providers/vastai/provider.py
```

No change to RunService/ExperimentService/MCP public commands.

## Legacy decomposition after parity

Only after the new Kaggle adapter has coverage:

- split account registry/auth from `kaggle_pool.py`;
- split session transport;
- split notebook submission;
- remove duplicated HTTP/UI wrappers;
- keep proxy optimizations that remain necessary.

Do not rewrite the legacy core first.

## Explicit non-goals for the first versions

- microservices;
- Kafka/RabbitMQ;
- Kubernetes;
- generic DAG workflow engine;
- plugin marketplace;
- vector database without a concrete retrieval requirement;
- fake Colab/Vast implementations;
- automatic model-selection magic that is not reproducible.
