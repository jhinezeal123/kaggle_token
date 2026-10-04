# AI Experiment Workspace

Team workspace for reproducible AI experiments, evolving from the multi-account Kaggle manager.

The accepted implementation target is
[ARCHITECTURE_PROPOSAL.md](agent_platform/docs/ARCHITECTURE_PROPOSAL.md).
The executable checkpoint checklist is
[IMPLEMENTATION_PLAN.md](agent_platform/docs/IMPLEMENTATION_PLAN.md).
The platform is developed in [PR #1](https://github.com/jhinezeal123/kaggle_token/pull/1).
Current implementation and setup instructions are in [agent_platform/README.md](agent_platform/README.md).
The operator runbook — setup, start/stop, status, accounts and policies, troubleshooting, and
backup/restore — is [OPERATIONS.md](agent_platform/docs/OPERATIONS.md).
Legacy Kaggle account management instructions remain in [PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md).

The accepted target is a Python modular monolith with FastAPI, React, one SQLite catalog plus a
file per workspace, and a single in-app scheduler on one existing coordinator PC. Runtime
adapters for notebook execution, research agents and external integrations are later checkpoints.
Check the implementation checklist for completed work and manual setup gates; the target is not a
claim that those future features are already implemented.
