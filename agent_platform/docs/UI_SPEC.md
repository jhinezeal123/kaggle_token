# UI information architecture

Keep navigation shallow:

```text
Overview
Experiments
Runs
Data
Compute
Team
```

A global **Ask Agent** command bar stays visible on primary workspace pages.

## Overview

Primary card for each live run:

- idea/experiment name and concise change summary;
- status + progress;
- ETA;
- primary metric and selected secondary metrics;
- provider/account/accelerator;
- member who launched it;
- validation scope;
- dataset/synthetic-data note;
- cancel action.

Never hide an action in a menu when it is a common operation.

## Interaction feedback

Every click must enter one of these states immediately:

```text
idle -> pending -> success
                -> error(with actionable message)
```

Buttons disable while the request is in flight. Long operations return a queued resource
rather than keeping HTTP open.

## Run detail

Sections:

1. Summary: idea, owner, status, ETA.
2. Metrics: current summary + tracker deep-link.
3. Diff from baseline: config/source/data/validation.
4. Logs.
5. Artifacts/notebook/source commit.
6. Notes.
7. Team comments.
8. Event history.

## Experiment history

Table/grid columns:

- experiment;
- baseline relation;
- change summary;
- validation scope;
- best/current metric;
- run status;
- owner;
- code revision;
- created time.

Filters should be fixed and discoverable, not a generic query-builder in v1.

## Compute

Provider grouped view:

- Kaggle accounts;
- auth/profile health;
- GPU/TPU quota;
- active session count;
- later: Colab SSH and Vast machines.

Provider-specific recovery actions may appear here, but should not leak into the main
experiment workflow.

## Error display

Show three layers:

- concise user-facing message;
- provider/code/category;
- expandable technical detail/log excerpt.

Never fail silently and never leave a spinner without a terminal/error state.
