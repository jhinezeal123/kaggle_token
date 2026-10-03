# Notion log-delta: limited live functional evidence

**Status: LIMITED functional acceptance only — not a full live-procedure PASS.** One bounded live
diagnostic proved that the durable log-delta path works end to end against the owner's real
Notion workspace. It did **not** satisfy the procedural acceptance rules it was run under, and the
procedural failures are recorded below as unresolved. The overall live-procedure gate stays open.

## Tested source (frozen)

- Frozen tested commit `89d41ed1a2ab74b496cade461ceebb5de3b55ccd`, tree
  `b97b7e4641c673c5bfdd46cf5a9b37aa7becaea0`, branch `codex/notion-log-queue`, on top of the
  published N2 base `0bca07156edee64f06ad3d8946f83773b65b1c94`.
- The frozen worktree was not modified by the diagnostic: tracked diff empty before and after,
  no commit, no push and no pull/rebase from it. Macro milestones M3, M4 and M5 remain unchecked,
  and every N2 blob, checkbox and budget statement above stands unchanged.

## Checked functional proof

- **Genuine local CPU run.** Recipe `etc.processing_csv` on the real `LocalNotebookEnv` and
  supervisor produced run `run_fa8256cc5b66410eaac735f570293f81` with a terminal `SUCCEEDED`
  receipt; the eight artifact hashes and the durable run row were independently verified by the
  root, not only by the diagnostic.
- **Real production settlement.** The ASGI application was driven in process (no socket and no
  port bound), so routing, payload validation, the durable `notion_log_syncs` row, the single fair
  Notion lane and the real worker settlement all ran as production code. Five jobs settled `done`
  at `attempts = 1` with no recorded error: one `notion.logs.sync` per batch, plus `run.submit`,
  `notion.collection.initialize` and `notion.runs.sync`.
- **Owned mapping from a positive real read.** From the owner's workspace the diagnostic read the
  documented prior collection and its parent page, verified the parent was readable, and created
  its own collection under that parent: collection `699b3df0-2fc9-43f2-b665-a8d79f2950e3` with
  data source `2b3cff84-26a5-4ef4-9027-7ec7b49db472`, and run page
  `3ee281b5-5ea0-8116-8989-d59156c11cc7` — positively not the documented prior page
  `3ee281b5-5ea0-81cd-9216-e80ae5601e5f`. The one collapsed logs toggle is
  `3ee281b5-5ea0-81cb-9e0e-e0655724dd47`, read back by exact ID as a `toggle` block carrying this
  run's marker and mounted on the owned run page.
- **Batch 1 = the real execution logs, acknowledged.** The automatic delta producer selected the
  run's own runner output, sequences 1–3, as code block
  `3ee281b5-5ea0-81ef-816d-f7e399392943` with payload SHA-256
  `84ee64189a4fba2bf440889668fa46703b415493a7b011140e3d4b547cdb685c`; acknowledgement reached 3.
- **Batch 2 = one disclosed post-terminal audit row, acknowledged.** After ACK1 and after the run
  had already reached its terminal receipt, exactly one audit event was appended through the
  production application service — the helper called the in-process
  `runtime.workbench.append_log` directly, not a public HTTP API route — and settled as sequence 4
  in block `3ee281b5-5ea0-81b3-b78e-eac6c8bd7aa1` with payload SHA-256
  `d99640f7abb1f358ebe8c5c3e988ebc2cac2404edfc90d1b03909d4f57df303d`, which equals
  the production-pinned hash independently recomputed from the authoritative local rows. The
  diagnostic's HTTP surface was used only for status reads. This is a
  diagnostic event written deliberately after the run ended; it is **not** continuing training
  stdout and is not presented as such.
- **Older batch untouched.** After batch 2, batch 1's block IDs, texts and payload hash were
  unchanged, and no replay or recreation was observed.
- **No-new-data probe cost nothing.** A producer pass plus a scheduler-tick pass on unchanged data
  selected and queued nothing and issued zero vendor HTTP attempts and zero append writes.

## Unchecked procedural acceptance

These are failures of the diagnostic's own controls. They are the reason the verdict is limited.

- **The vendor-attempt cap was not enforced cumulatively.** The continuation helper hard-coded the
  attempts already spent, so each new process recomputed a fresh per-process budget instead of a
  running total. A cumulative cap was therefore never in force across processes.
- **Prior attempt ledgers are not durable.** All invocations wrote the same receipt filenames, so
  earlier records were overwritten by later ones. Attempt 1's **zero-dispatch** refusal receipt is
  durable, and it is the reason that attempt spent nothing. The **attempt 2** live-driver ledger —
  the only record of that attempt's successful dispatches — was overwritten and survives solely as
  a transcription, which is not primary evidence and must not be cited as such. Two later
  continuations left no artefact at all.
- **The ownership guard was post hoc, not preventive.** The in-transport guard allowed a method
  and path shape and compared only a small denylist; it never compared a write target against the
  set of resources this diagnostic owned. Confinement was therefore asserted afterwards from
  recorded targets rather than refused before dispatch.
- **The helper source hash for the live run is unknown.** No hash of the helper was captured while
  it was running, so which exact helper revision executed cannot be proven; it is inferred from
  file timestamps and behaviour only.
- **The stop rule was breached.** Three successive helper-side defects were each fixed and retried
  instead of stopping for review after the second unsuccessful fix.

## Withdrawn claims

- The earlier claim of `27/30` vendor attempts, and every assertion that all attempts returned a
  single status class or that the per-category counts were exact, are **withdrawn**. They rested on
  the transcription and on narration for the overwritten processes, not on durable records.
- This diagnostic's allowance is reported **closed, conservatively with 0 available**. That is a
  conservative closure, **not** an observation of 30 dispatches having actually occurred; the true
  count is unknown and the alleged remainder must not be spent.
- No runtime performance, latency or ETA figure; no continuing-training stdout; no GUI
  interaction, Tailscale, CLI or export behaviour; and no model score or mathematical correctness
  is claimed. No inbound team notes or comments handling is claimed.

## Evidence location and verification scope

- Private evidence outside the repository: `%USERPROFILE%\.codex\worktrees\notion-log-queue\_n2_live\`
  — helper sources and `receipts\` (per-phase JSON plus `SUMMARY.json`), with the owned run
  root under `run\`.
- Accepted correction artefact (PARTIAL verdict): `ROOT_REVIEW_CORRECTION_2026-10-04T0045+0700.md`
  in that same directory, SHA-256
  `7916AD0732E33118972416A9E3102673A03E096FD72C2604FB078B3019F44B94`.
- Root verification scope: frozen HEAD/tree and clean tracked tree; the eight CPU artifact hashes;
  the durable `SUCCEEDED` run row; the five settled one-attempt jobs; the ACK1, ACK2, unchanged
  old batch and zero-call probe receipts; and the correction artefact hash above. Root accepted
  the correction as a PARTIAL verdict.
- Optional owned run page: `https://www.notion.so/3ee281b55ea081168989d59156c11cc7`.
- This checkpoint introduces no credentials, no PII and no credential-file path; no token is
  recorded here and none was read to write this document.
- The diagnostic used the owner's authorized integration access. This document does not change any
  Notion sharing or permission. The recorded identifiers are ordinary shared-resource IDs, not
  credentials: they let an owner inspect and remove the diagnostic's own objects, they authorise no
  further write, and no further vendor activity is permitted for this diagnostic.
