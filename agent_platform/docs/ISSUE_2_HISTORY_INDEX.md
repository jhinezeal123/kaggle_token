# Issue #2 history index

Historical record of the checklist in [issue #2](https://github.com/jhinezeal123/kaggle_token/issues/2), "Implement the lean AI Experiment
Workspace for a small team", as it stood on 2026-10-04. It documents the accepted local platform work and
the items that were open at that time. It is history, not live status: the accepted target is
[ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md) and current evidence lives in
[IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

The complete original body is preserved byte-exact in [ISSUE_2_HISTORY.md](ISSUE_2_HISTORY.md): 63611
UTF-8 bytes, sha256 `fa96a86b5be6cabff18795b4f6f90462cc6f8028ad089e1367bcd3b2b7010ca7`. Its original line endings are mixed (234 CRLF / 180 LF)
and are intentionally not normalized; `.gitattributes` marks that path `-text` so Git keeps those bytes on
Windows.

- Source: https://github.com/jhinezeal123/kaggle_token/issues/2 — body fetched 2026-10-04T01:41:50Z (UTC), last updated by the author
  2026-10-04T01:20:03Z; byte-identity re-verified at that fetch.
- Checklist at that revision: 67 rows — 54 checked, 13 unchecked.
- Line ranges below are 1-based into [ISSUE_2_HISTORY.md](ISSUE_2_HISTORY.md) and cover the row's own
  line(s), including continuation lines.
- Scope: historical. A checked row records the evidence accepted at that time and is not a claim about
  later revisions; unchecked rows were open then.
- The last column is only the start of the row's label; the full text is in [ISSUE_2_HISTORY.md](ISSUE_2_HISTORY.md)
  at the line range in the third column.

| ordinal | state | lines in ISSUE_2_HISTORY.md | label start (shortened at a word boundary) |
| --- | --- | --- | --- |
| 1 | checked | 26-26 | Publish owner constraints, revision 4 specification/checklist, KRun/multi-agent source research |
| 2 | unchecked | 27-27 | Review revision 4 technical details. |
| 3 | checked | 28-28 | M1: durable SQLite files, atomic run/job/event transactions, one app and restart/isolation |
| 4 | checked | 29-29 | M2: integrated GUI, scoped CLI, real local template/preflight/checkpoint/Training/ETC execution. |
| 5 | unchecked | 30-30 | M3: Kaggle/accounts parity, exact lifecycle, persisted delta logs, measured provider |
| 6 | unchecked | 31-31 | M4: real agent-driven code change, controlled run and evidence-based report; two actual agent |
| 7 | unchecked | 32-32 | M5 overall: private team access, W&B/Notion, conflicts/history, and remaining operator docs |
| 8 | unchecked | 33-34 | Optional: real SSH/Colab bridge/Vast targets and verified resume chains after access/budget |
| 9 | checked | 65-65 | Offline backup snapshots real SQLite catalog and per-workspace databases plus a versioned |
| 10 | checked | 66-66 | Restore requires a destination path that does not exist (even an existing empty directory is |
| 11 | checked | 67-67 | The copied catalog drops sessions and oauth_flows using secure-delete and VACUUM; source |
| 12 | checked | 68-68 | Restore rebases only validated local run bundle references. Run/request/workspace/account |
| 13 | checked | 69-69 | python -m pytest agent_platform/tests/test_backup.py -q: 3 passed, 1 skipped. python -m pytest |
| 14 | unchecked | 70-71 | Host-level symlink/junction test remains unverified: symlink creation was unavailable on the |
| 15 | checked | 78-78 | `python -m agent_platform.apps.export_report --data-dir <coordinator> --workspace-id <ws-id> |
| 16 | checked | 79-79 | Catalog and workspace use separate query-only SQLite read transactions; the report states the |
| 17 | checked | 80-80 | Safe history/pin projections preserve recorded IDs/statuses, known attribution, Training |
| 18 | checked | 81-81 | Temporary SQLite tests cover two-workspace isolation, export while a coordinator lock is held, |
| 19 | checked | 101-101 | Owner-only immutable W&B run binding and explicit refresh; authorized workspace members read |
| 20 | checked | 102-102 | Optional wandb==0.30.0 child is disabled by default. Explicit reads use bounded sparse-history |
| 21 | checked | 103-103 | Local validation: python -m pytest agent_platform/tests -q — 185 passed, 4 skipped, 1 warning; |
| 22 | checked | 104-105 | Bounded live W&B private-project/run reader acceptance (details below). |
| 23 | checked | 107-108 | Local GUI consumer and cached-history pagination have the verified local checkpoint below; live |
| 24 | checked | 113-113 | Workspace membership role is server-derived. Owners can bind an immutable remote run reference |
| 25 | checked | 114-114 | 401/403/404 clear inaccessible data. Same-selection transport/5xx failures show retry feedback |
| 26 | checked | 115-115 | Full platform validation after backend changes: `python -m pytest agent_platform/tests -q` — |
| 27 | checked | 116-116 | `npm.cmd ci` — 26 packages installed, 0 vulnerabilities. Final `npm.cmd run build` after the |
| 28 | checked | 117-117 | Temporary Playwright 1.59 Chromium smoke at 1440×1000 with all API calls intercepted and |
| 29 | checked | 186-186 | Processing-only request validates outputs without inventing a score. |
| 30 | checked | 208-209 | Cached Notion run-mirror GUI: member read/owner actions/workspace Sync, versions/states/links |
| 31 | checked | 220-221 | The Kaggle SDK boundary requires the pinned `kagglesdk==0.1.37` before any real vendor import, |
| 32 | checked | 223-223 | **Independent CP1 storage slice — 2026-10-03.** Durable workspace-account grant storage is |
| 33 | checked | 316-319 | Healthy empty bootstrap: once the identity read and the workspace-list read both succeed, the |
| 34 | checked | 320-323 | Global Refresh has immediate pending feedback and an independent single flight: pending is set |
| 35 | checked | 324-325 | The selected workspace is read after the awaits, so a workspace selected while the list was in |
| 36 | checked | 326-329 | Failure paths stay visible and fail closed: 503 and 401 on the identity read and 403 on the |
| 37 | checked | 360-360 | Bounded automatic log-delta producer on the single existing fair Notion lane. No new lane, |
| 38 | checked | 361-361 | Cached scoped status plus `logs-sync` and `logs-confirm-absent` through the real API and the |
| 39 | checked | 362-362 | Collapsed scoped desktop panel nested inside the existing run-mirror panel, with immediate |
| 40 | checked | 363-363 | Accepted N1 behaviour preserved: redaction of mirrored deltas, durable pending pins, readback |
| 41 | checked | 364-364 | Combined backend suite, run once on the frozen source: `python -m pytest agent_platform/tests |
| 42 | checked | 365-365 | Legacy mock self-checks: `python test_sessions.py` -> OK (0 fail) and `python |
| 43 | checked | 366-366 | Combined React build: `npm run build` -> exit 0 (`dist/assets/index-BIjFOm34.js` sha256 |
| 44 | checked | 367-367 | Full-app headless smoke, run once on that build: 94 checks (owner 30 / roles 45 / switch 19), 0 |
| 45 | checked | 368-368 | Composition proven from the live DOM: the log section is nested inside the run-mirror panel and |
| 46 | checked | 369-369 | The 32 isolated component/race checks from the earlier panel run were not repeated because the |
| 47 | unchecked | 370-370 | Live Notion log-delta round trip: not performed and not claimed - the provider adapter is an |
| 48 | unchecked | 371-371 | Two-device Tailscale proof and narrow/mobile layout: still open; the second-device gate remains |
| 49 | unchecked | 372-372 | Inbound Notion comments/Notes handling and general training-proposal completion: not claimed. |
| 50 | unchecked | 373-374 | Macro milestones M3, M4 and M5 and the frozen live-Kaggle cancellation/checkpoint gates: |
| 51 | checked | 379-379 | Owner-approved TRAINING proposals run end to end on the existing `training.linear_synthetic` |
| 52 | checked | 380-380 | Training contract fields (schema, version, metric, dataset, split, scope, direction, synthetic |
| 53 | checked | 381-381 | Every declared checkpoint record is verified structurally before success and again at |
| 54 | checked | 382-382 | Full platform suite on the rebased source: 555 passed, 4 skipped, 1 warning, 414.97 s, OS exit |
| 55 | checked | 383-383 | Regression falsifications kept: missing `state`, forged pins, runtime mismatch and |
| 56 | unchecked | 384-384 | Proposal-sourced checkpoint resume stays deferred; direct declared-workload resume is intact. |
| 57 | unchecked | 385-385 | Real competition-data training, dependency installation, remote/generated execution and real |
| 58 | checked | 391-391 | Real local CPU run run_fa8256cc5b66410eaac735f570293f81 reached terminal SUCCEEDED; root |
| 59 | checked | 392-392 | Five jobs done at attempts=1; batch 1 (run logs 1-3) and batch 2 (one disclosed post-terminal |
| 60 | checked | 393-393 | Owned collection and run page created under a positively read parent; no-new-data probe: 0 HTTP |
| 61 | unchecked | 395-395 | Full live-procedure acceptance is NOT complete: non-cumulative attempt cap, non-durable |
| 62 | checked | 400-403 | Local proposal Training resume (local synthetic CPU only): 576 passed / 4 env-gated unpassed. |
| 63 | checked | 404-406 | Local Notion human Notes backend/API/CLI (cached read-only imported history plus manual bounded |
| 64 | checked | 408-408 | Owner proposal approval GUI integrated into latest main and verified: 288/288 browser checks on |
| 65 | checked | 409-409 | Measured request results API: evidence and metric pins verified; 669 passed, 4 environment |
| 66 | checked | 411-411 | Scoped `request executions` CLI published as a17479a: one GET, owned API + real SQLite full-row |
| 67 | checked | 412-412 | Cached Notion team notes in the run inspector published as 389a352 (docs/NOTION_NOTES_UI.md): |
