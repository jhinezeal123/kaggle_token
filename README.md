# AI Experiment Workspace

Team workspace for reproducible AI experiments, evolving from the multi-account Kaggle manager.

The accepted implementation target is
[ARCHITECTURE_PROPOSAL.md](agent_platform/docs/ARCHITECTURE_PROPOSAL.md).
The executable checkpoint checklist is
[IMPLEMENTATION_PLAN.md](agent_platform/docs/IMPLEMENTATION_PLAN.md).
Contributor/agent rules are in [AGENTS.md](AGENTS.md).

The platform is developed in [PR #1](https://github.com/jhinezeal123/kaggle_token/pull/1).
Current implementation and setup instructions are in [agent_platform/README.md](agent_platform/README.md).
Legacy Kaggle account management instructions remain in [PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md).

The target is Python + FastAPI, React, PostgreSQL per workspace, a separate deterministic worker,
and Coordinator/Code/Analyst agents. Training providers and integrations are added after their
real lifecycle semantics have contract/integration coverage. Check the implementation checklist
for completed work and manual setup gates; the design is not a claim of production readiness.
