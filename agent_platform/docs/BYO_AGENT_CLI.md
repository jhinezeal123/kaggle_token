# BYO local agent CLI profile

The coordinator can authorize its own local agent CLI through the existing `HeadlessCliRuntime`
adapter. Opt-in: with no `AGENT_CLI_*` value set nothing changes.

## Configuration (coordinator environment)

- `AGENT_CLI_ENABLED` (`false`) — authorize this profile.
- `AGENT_CLI_PROFILE` (`local-cli`) — id of 1-120 letters, digits, `.`, `-`, `_`.
- `AGENT_CLI_EXECUTABLE` (empty) — absolute path, required when enabled.
- `AGENT_CLI_ARGS` (empty) — JSON array of strings, at most 64 parts of at most 4096 chars.
- `AGENT_CLI_ENV_PASSTHROUGH` (empty) — comma-separated names.
- `AGENT_CLI_MAX_MINUTES` (`5`, 1-120) and `AGENT_CLI_MAX_REPAIRS` (`0`, 0-3) — owner caps.

`codex-local` is reserved for the existing Codex composition, and enabling it together with
`AGENT_CLI_ENABLED` is refused: one coordinator process composes one authorized runtime. Invalid
argv JSON, a relative executable, a bad profile id or environment name and out-of-contract caps
fail closed at startup; a disabled profile launches nothing.

## Launch contract

Values are exec'd as argv, never through a shell. On Windows the executable must be an existing
absolute native `.exe`: a `.cmd`/`.bat`/`.ps1` shim, bare `PATH` name or relative path is
refused. For a script-based vendor CLI (node or python), name the interpreter in
`AGENT_CLI_EXECUTABLE` and the script plus its flags in `AGENT_CLI_ARGS`, e.g.
`["C:\\tools\\vendor-agent\\cli.js","--headless"]`.

The child environment is a fixed OS allowlist (`PATH`, `PATHEXT`, `SystemRoot`, `WINDIR`,
`SystemDrive`, `TEMP`, `TMP`, `HOME`, `USERPROFILE`, `LANG`, `LC_ALL`) plus exactly the names in
`AGENT_CLI_ENV_PASSTHROUGH`; ambient provider tokens are not inherited, and the child cwd is the
request `workdir`.

stdin receives one JSON request (`request_id`, `role`, `prompt`, `workdir`); stdout must return one
JSON result `{"text": str, "files": {relative_path: base64}, "session_id": str}` with **strict
base64** values whose decoded total is bounded at 2 MB. Non-zero exit, non-JSON or missing `text`,
malformed base64 and timeouts are truthful failures; the child is reaped.

## Limits

An argv/JSON contract adapter, not automatic vendor-protocol support: a vendor CLI with its own
flags, streaming or authentication handshake needs an adapter script you supply. Role outputs stay
typed and are validated by the unchanged `ResearchService`; proposal validation and execution
limits are unaffected.

## Shared mode

`agent_profile` selects the authorized profile on both `POST /requests` and `POST /commands`; when
it selects the coordinator's runtime the call is coordinator-owner only, and `runtime_kind` is
inferred for that check, so a plain request cannot bypass the credential-owner guard. The CLI
exposes it as `ask "..." --agent-profile <id>`.

## GUI request runtime choice

`GET /v1/me` adds a plain `runtime` descriptor — `profile`, `kind`, `configured`, `owner_allowed`,
`max_minutes`, `max_repairs`, `unavailable_reason` — projected from the one runtime decision the
coordinator froze at startup; it never carries a path, argv, model, environment value, token,
cookie or session, and reading it does no executable, subprocess or research work. `configured`
means a local executable resolved, not that the profile logged in or answered.

The request form offers exactly two choices beside the task type and budget: *Save request only*
(available to every workspace writer, sends `agent_profile`/`runtime_kind` empty) and *Use
coordinator agent · \<profile\>* (only when the descriptor resolved a local `cli` profile, publishes
well-formed policy caps -- whole positive minutes and nonnegative whole repairs -- and this actor is
the coordinator owner). A descriptor whose caps are missing, fractional, negative or of the wrong type
offers no shared runtime, while a neutral save stays available on the server's own enforced cap. The budget field's maximum is the descriptor's real `max_minutes`
and it takes whole minutes only; an over-cap or fractional entry is refused inline instead of being
rewritten, and a non-owner never posts the shared profile, so the coordinator-owner guard answers
`403` only for hand-made calls.

The choice is fenced like the descriptor itself. A save whose response lands after the descriptor,
the Save/Shared selection, the task kind, the budget, the actor or the workspace changed --
including moving that selection away and back -- still publishes the row the server persisted, but
it does not clear the typed draft and does not write a success notice for a runtime the user no
longer has selected. A descriptor read that fails withdraws shared use until a read succeeds again:
a previously configured descriptor in memory is never treated as standing authority, and that
withdrawal fences a save already in flight -- the row such a save created is still published, but it
cannot clear the draft or announce the profile that was just withdrawn.

Operator note: a browser keeps one idempotency key per unsent intent for the page lifetime only —
up to 12 unsent intents per actor and workspace, 24 per page. Unknown intents are never evicted; at
the bound a new distinct intent is refused with a hint to review the saved requests and retry an
existing exact intent, while every known intent keeps working. Those keys do not survive a page
reload, so an intent retried after a reload is a new save. That is the honest limit of a
page-lifetime map, not a way to clear intents.

See also [RUNTIME_AND_INTEGRATIONS.md](RUNTIME_AND_INTEGRATIONS.md) and
[TAILSCALE_ACCESS.md](TAILSCALE_ACCESS.md). No live vendor CLI was executed here: the exercised
path is a local Python fixture child; no API-framework or ACP composition and no member connector is
claimed.
