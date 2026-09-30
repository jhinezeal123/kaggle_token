# Repository implementation contract

Read `agent_platform/docs/ARCHITECTURE_PROPOSAL.md` (ACCEPTED) and
`agent_platform/docs/IMPLEMENTATION_PLAN.md` before platform changes. These are the shared
target and checkpoint checklist. Earlier draft architecture/migration documents are historical
when they conflict with the accepted architecture.

## Execution rules

- Implement a modular monolith in Python with narrow Protocol contracts and separate adapters.
- Application/domain code must not import HTTP, SQL or vendor SDK implementations. Compose
  concrete adapters in `agent_platform/apps/bootstrap.py`.
- Owner revised the target for a 3–4 person team with no rented server. Use SQLite files on one
  existing coordinator PC: a catalog file and a separate file per workspace. No Docker/DB service.
  Memory adapters are test fixtures, never a substitute for persistence acceptance tests.
- Commit run/job/event changes in one workspace transaction. Persist submission intent before
  external launch. Never blindly retry an ambiguous launch or infer terminal status from absence
  in an active-session list.
- A cancellation acknowledgement is not terminal confirmation. Collect required outputs before
  reporting success. Pin code/data/evaluation before launch.
- Keep the working legacy Kaggle entrypoints until migration parity is demonstrated. Do not
  expose raw tokens/cookies, replace account identity after submission, or simulate external
  success in production adapters.
- Use small concrete steps; no empty future adapters, generic workflow framework or unnecessary
  base-class hierarchy.
- Repository development workflow: the primary agent writes task instructions and may read files,
  inspect the browser and run independent verification, but does not implement or publish directly.
  Exactly one Luna worker subagent performs implementation, test execution, commits and pushes; it
  must not delegate recursively. This rule governs work on this repository only. It does not limit
  the product's AgentRuntime or BYO-agent support and does not change global app settings.
- Run meaningful local unit/integration checks and record exact results in the implementation
  checklist. Skipped infrastructure tests do not count as passing.
- At a checkpoint requiring a human action that cannot be automated in the authorized scope,
  stop dependent work and report the gate, the exact action and verification command. Finish
  independently reviewable work first. Never bypass a gate with fake data. Team-access setup must
  not block independent local runner work; paid compute/hosting stays opt-in.
- User authorization in this conversation covers implementation, tests, commits and pushing
  updates to the existing draft PR. Merge, paid rentals and external training need their own
  authorization/policy; no secret must be committed.

## Validation

`python -m pytest agent_platform/tests -q` runs platform tests. SQLite integration tests
must use real temporary DB files, never a user's existing database. Run
`python test_sessions.py` and `python test_proxy_pool.py` for legacy regression coverage when
provider interfaces/lifecycle change. Build the React app when frontend code changes.
