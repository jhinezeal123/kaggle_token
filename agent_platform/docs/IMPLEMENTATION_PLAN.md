# Implementation plan and its actual receipt

This file records what is actually implemented, what was actually executed, and what is
still open. It is a docs-only addition: the served code is pin `9389987` and this file
does not change it.

## Proven leaf (executed, not simulated)

The focused acceptance nodes pass in 11.69 s at pin `b1b6bd4` (pid 18524, exit 0, empty
stderr):

1. Cross-author Processing: an owner approves a different member's frozen module and it runs
   end to end through a real temporary database and two Tailscale actors.
2. A queued custom-Kaggle attempt whose allowance was edited refuses the launch before the
   one save (the approved policy digest travels in the frozen bundle).
3. Every custom-status path carries the bounds a configure form needs, and a bound never
   implies readiness.
4. Replay after a policy edit records one private attempt and reuses the accepted receipt.
5. A GPU allowance asks the provider for a GPU and a CUDA-pinned bundle is refused on a CPU
   machine (fail closed) instead of being stamped as a GPU run.
6. The architecture node holds.

The later commits change frontend source only, so that backend receipt stands. The frontend
is C's own typechecked build (exit 0); the served assets are `assets/index-Dk2w0Qg_.js`
sha256 `2936883d913210739df0dcb0c332c1e327f3864081700d9fcc58ef135d9c96fd` and
`assets/index-DJO5s9i8.css` sha256 `2e3ce4efb9c009930c6b29cfed914f27bfb26ec79c676cb0629d8c3c26a6f516`.

## Fixtures, not native

Those nodes run on fixtures and temporary stores. No native current-AI budget was spent, no
vendor or model call was made, no live GPU attempt was run, and no Save, reservation or
live-cancel mutation was performed.

## Open, and deliberately not claimed as complete

* M3, M4 and M5 macro goals.
* The native current-AI budget question.
* A live GPU attempt (only metadata, unit and fail-closed CPU proof exist).
* Mounted competition or dataset input.
* Custom resume and checkpoints.
* A terminal cancel proof: the acknowledgement stays active.
* The physical second device.

## Two-hour user checkpoint

Within roughly two hours of work from the frozen pin, a user can: configure an owner-declared
custom Kaggle allowance from the GUI using the adapter's own advertised bounds, choose CPU or
GPU where the deployment pin agrees, queue a proposal, have a different workspace owner
approve it, and watch the member-local connector execute it in the foreground with a
recorded approver and launcher - on fixtures. Native provider execution, live GPU runs,
mounted data, resume and the second physical device remain open as listed above.