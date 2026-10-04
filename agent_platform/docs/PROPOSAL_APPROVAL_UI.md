# Proposal approval and local runs

This note describes the approval checkpoint that turns a prepared research proposal into one local
run, and what the screen can and cannot prove about it.

## Where approval appears

- Left navigation **Experiments** → **Overview** → the **Experiment queue** panel. The saved requests
  live in the collapsible **Requests** box at the bottom of that panel (`Requests · N saved`).
- Each row is a saved request. A row that is a prepared proposal also shows its pinned baseline,
  proposal diff and validated files, plus a line stating the static validation it carries
  (`source_executed` / `runtime_verified` exactly as reported).
- The row's action is **Approve & run locally** while nothing has run for that intent, and **View run
  `<run id>`** once this workspace's own run list proves a run for it.
- The approval action is enabled only for a prepared `TRAINING` or `Processing` proposal that passes
  the gates below. Rows for `EDA`/`Testing`, requests still waiting, unpinned or non propose-only
  requests show a one-line reason instead — it is not a control every arbitrary request can use. The
  **Runs** panel beside the queue is the execution list, and a run opens there or from `View run`.
- The request type list labels `EDA`, `Testing` and `Other` as **proposal only**, for the same reason:
  approval is offered for `TRAINING` and `Processing` only, so those kinds are saved as proposals.
  To execute one, create a **New experiment** with Notebook type **ETC** and the matching subtype.

## Proposal, execution and measured result are different things

- **Proposal** — the saved request plus the pins frozen into its execution spec (context, diff,
  source and data digests, request id, approving actor, pinned baseline).
- **Execution** — exactly one run row created by the approval; its spec snapshot carries the
  `research_proposal` block and its badge is the run's own state.
- **Measured result** — the inspector's *Measured results* (metric name, latest sample value and
  age, observed history) and *Artifacts* with sizes and digests. Static validation is not execution
  evidence, and an approved proposal is never shown as succeeded until its own run reaches a
  terminal state.

## Who may approve

All four hold, and the server re-checks the first three:

- the request's creator (the server refuses another actor: `Only the request owner may approve its
  saved proposal`);
- the **workspace owner** role in that workspace;
- the **configured coordinator owner**, because approval spends the machine's shared local compute;
- local execution actually available for the workspace, as the server reports it.

Workspace write access alone is not enough: a member with write access, and a workspace owner who is
not the configured coordinator owner, both see the action disabled with a one-line reason instead of
a request the server would refuse.

## What the local numbers mean

- Training runs the pinned local CPU recipe on a synthetic sample. The metric shown is that run's
  measured value (a finite number), not a competition score, a quality claim or runtime parity with
  any hosted environment.
- Processing declares its output files (`processed.csv`, `report.json`) and has no metric and no
  official score; a missing artifact is a failed run, not a zero.
- Agent/CLI profiles and Kaggle or quota-backed providers are separate, gated capabilities; nothing
  in the approval path implies they are configured, enabled or funded.

## Storage failure and ambiguous answers

- The approval key is stored per (workspace, request, actor, proposal identity) before the request is
  sent. If that store cannot be read or written, the launch is refused with a reason rather than
  risked as a duplicate, and a stored record whose pins do not match the proposal on screen is kept,
  not replaced. No screen advises clearing browser storage to work around a fault.
- When an answer is ambiguous after the server accepted the intent, the row reconciles to the run
  that exists for that intent, matched on the frozen proposal pins and the acting identity, and offers
  `View run`. Retrying reuses the same key, so it resolves to that run, not a second intent.
- The desktop QA harness keeps the raw upstream answer it observed as private test evidence: a test
  artifact, not a product guarantee that every user can later view their original ambiguous answer.

## Late scope changes

A settlement is applied only in the scope that issued it. If the workspace or the acting identity
changes while a launch is in flight, the late answer may not paint its notice, clear a draft, select a
run or enable a control elsewhere; its stored key stays with the scope that owns it.

## Visible history bounds

The page loads runs with `limit=500` and requests with `limit=50` for the selected workspace. The
reconciliation above can only find a run present in that returned history: a run outside those bounds
is not detected, and the screen does not claim otherwise. No unlimited or future history is promised.

## Reproducing the checks

With a checkout of this slice, plus the repository's existing virtual environment and the installed
Playwright Chromium (no installation or download step is needed):

```
npm.cmd run build          # in agent_platform/frontend, before the browser run
<venv>\python.exe -m agent_platform.tests.desktop_qa_proposal_run_ui --shots <empty-directory>
```

The harness starts its own loopback ASGI server over a private temporary SQLite fixture, drives the
installed headless Chromium, executes the training and processing runs on the local CPU lane, and
writes its receipt, upstream answers, screenshots and a retained copy of the fixture data into the
given directory; it exits non-zero if any named check fails. On this integrated slice it reported
**288/288 checks passed** with a real OS exit code of 0 in 232.8 s against a 600 s deadline.

## Non-promises

No real competition result or runtime parity; no guarantee that approval yields a successful run; no
completeness of history beyond the bounds above; no claim that any provider, paid or remote
capability was exercised by these local CPU fixtures.
