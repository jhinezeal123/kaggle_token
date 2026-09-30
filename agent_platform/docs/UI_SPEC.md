# Interface proposal — GUI, CLI and MCP

Revision 4, proposed for review. Canonical target: ARCHITECTURE_PROPOSAL.md.
Interfaces use one API, identity/policy and history. Transports do not start their own scheduler
or implement provider lifecycle. Target commands below are not yet implemented.

## GUI navigation

```text
Experiments
  workspace selector + Ask Agent
  live / history / compare
  workspace data + baseline + evaluation tabs
  run detail: metrics + W&B / notebook template / preflight / checkpoints + resume / outputs
  notes + comments synced with Notion; logs collapsed with cursor-based expansion
Resources
  accounts / auth / quota / sessions / refresh + recovery
Settings
  team / model + budget + policy / health / backup + restore
```

Three top-level sections, shallow tabs/details and fixed discoverable search/filters.
No duplicate Overview/Runs/Data/Team navigation. Common action buttons on their natural page.
Desktop-first operational workspace for the team's developer workflow. Graphite canvas and a muted
mint action color, with a complete light theme through the same tokens. Geist for interface text,
Geist Mono for metrics, source revisions and identifiers. Official Primer controls, Phosphor icons
and short GSAP feedback transitions; no pinned marketing sections or decorative background video.
Main view pairs the selected run's chart with its execution context, then a compact searchable run
list. Both active example runs remain visible at 1366 × 900. The sidebar stays accessible while
scrolling. Integrated account records show quota/auth/session freshness and per-action feedback.
Ask form: agent profile, Notebook Type Training/ETC, task subtype, preflight ON, budget, resume policy.
UI prototype: [ui-prototype.html](design/ui-prototype.html), open directly from the repository in a browser.
Keep workbench.css, workbench.js and the vendor directory beside it; fonts, controls and motion assets
are local, so the preview needs no CDN or development server. Design audit and asset provenance:
[DESIGN_REVIEW.md](design/DESIGN_REVIEW.md).
Explicit illustrative data; no production/API success simulation. Pending/demo interactions are local only.
Desktop verification covers 1366 × 900 and 1440 × 1000 in both themes. Navigation, metric switching,
type-specific fields, immediate pending/error feedback, collapsed logs, keyboard/focus and comments
are independently verified as prototype interactions. Exact current evidence is in IMPLEMENTATION_PLAN.md.
Mobile implementation and acceptance are excluded at the owner's request. Earlier responsive evidence
belongs to the preceding prototype. This preview is a proposal, not the running React application.

![Desktop experiment view with illustrative data](design/desktop-preview.png)

![Integrated account view with illustrative data](design/resources-preview.png)

## Run views, feedback and history

Selected run and list row: idea/change, launcher, phase/progress, evidence-based ETA, metrics, account/provider,
scope/subset/full, synthetic-data/extra notes, last observation and error.
Cancel ack/verified termination remain distinct. History retains source/notebook/diff, result,
logs, report, comments and authors. Comparison gives evaluation-compatibility verdict.

Pending immediately, persisted job ID for slow actions, idempotency for duplicate clicks.
GET reads snapshots; provider/LLM/refresh in background. Poll active run view every 3 seconds by
default, slow other views, pause inactive tabs, tail new log records. No SSE/WebSocket layer initially.
Show observed_at/age/offline. Missing telemetry is not proof of failure. Error: short reason,
category and expandable redacted detail. No indefinite spinner without state/error feedback.

## CLI

```text
ailab status
ailab workspace list
ailab workspace create <name>
ailab workspace use <id>
ailab ask "replace module X with gated DeltaNet" --workspace <id>
ailab runs list --watch
ailab run show <id> --json
ailab run logs <id> --follow
ailab run cancel <id>
ailab run note <id> "validation on a 10% subset"
ailab run comment <id> "try another seed"
ailab accounts list
ailab accounts refresh <id>
ailab backup <workspace-id>
```

Project venv and session-only activation/alias; no global command/PATH/profile/service/autostart.
Argparse/client mỏng; text tables, exit codes and --json for scripts. No TUI framework required.
Watch/follow use bounded polling; Ctrl+C stops watching, not underlying run.
Local config selects API URL/workspace. Member CLI uses team HTTPS API and server-derived identity;
never --actor spoofing or direct network SQLite writes. Common creation/execution/inspection,
annotation and maintenance supported without requiring GUI.

## MCP

Default 7 tools: workspace_list, request_submit, run_list, run_get, run_cancel, account_list,
account_refresh. run_get sections/log tail/pagination are bounded. CLI/MCP share API client;
no raw token-returning tools. Legacy entrypoints retained while parity validated.
Internal agents call services directly, not HTTP/MCP.
