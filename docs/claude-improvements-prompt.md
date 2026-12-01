# Claude implementation prompt for PAC improvements

Copy the following prompt into Claude Code with this repository open. Run it once per
phase, replacing `<N>` with the phase number, and review the result before starting the
next phase. Phases 1 and 2 share a sandbox design: run Phase 1 with the design for both
agreed first.

---

Implement Phase <N> of `docs/improvements.md` in this repository. This is an
implementation task: deliver working code, deployment changes, tests, and documentation,
not just a design or recommendations. Do not start the next phase.

First read `README.md`, `docs/improvements.md`, `docs/architecture.md`,
`docs/configuration.md`, `docs/operations.md`, and `ci/README.md`. The repository has no
CLAUDE.md or AGENTS.md; the README and docs are the repository instructions. Inspect the
relevant code and tests before editing. Reconfirm the phase's findings against the current
revision. If a finding is already fixed, show the evidence and retain a regression test
where warranted instead of implementing a duplicate solution.

Preserve PAC's existing product model: Temporal coordination, OpenProject work items,
Gitea PRs, Tekton evidence, account-aware routing, human merging, bounded review rounds,
and acceptance tied to the reviewed commit. Keep the current distinction between trusted
host-side destinations and permitted repository configuration overrides. Do not add
Fullsend as a dependency or implement new forge/tracker adapters.

The phases, for orientation:

1. Move repository verification commands out of the credential-bearing control worker
   into a per-attempt sandbox. Enforce filesystem, environment, process, and network
   isolation, including a separate Podman network for sandboxes. Preserve structured
   results, scope checks, timeouts, cancellation, and cleanup. The sandbox mechanism is
   the one Phase 2 will reuse for agent attempts; design it for both.
2. Isolate each execution attempt from other runs and accounts with the Phase 1 sandbox.
   Introduce per-account login storage (today there is one shared home and the account is
   only a routing label) with a documented migration. Enforce read-only source access for
   reviewers/scouts independently of their CLI. Preserve login usability, capacity limits,
   quota fallback, and resumable work. Separate orchestration authority from
   agent-controlled processes.
3. Implement repository validation, status, and effective configuration inspection with
   bounded read-only probes, setting provenance, stable JSON, and useful exit codes. This
   phase is independent of Phases 1 and 2.
4. Document configuration ownership and precedence, and extend `repos status` with drift
   reporting for app contracts, enrollment, and observed branch protection. Add no apply
   or reconciliation command; Ansible remains the desired-state engine.
5. Implement an owner-authorized repair operation that updates the existing PR. Bind it
   to the expected head, enforce item ownership and independent review, handle retries
   idempotently, reject stale submissions, publish with a compare-and-swap push, and never
   overwrite a head you did not expect or human work.

Use the phase's acceptance criteria in `docs/improvements.md` as the completion checklist.
Keep that document current with implementation status, evidence, and unresolved items.
Choose the smallest coherent design that satisfies the boundaries. Make routine
implementation decisions yourself and explain significant tradeoffs. Ask only if missing
information blocks safe progress; continue independent work when possible.

Important constraints:

- Do not treat environment scrubbing, prompts, CLI flags, or mocked command construction
  as proof of isolation. Test actual denied filesystem access and network reachability
  in disposable containers with dummy secrets.
- Do not expose a host container socket or orchestration credentials to repository code.
- Do not solve read-only review by silently disabling supported CLIs or weakening the
  independent-account review requirement.
- Preserve existing API/configuration behavior where possible. Document schema changes,
  authentication storage migration, rollback, and Temporal workflow replay compatibility
  (the workflows use `workflow.patched` markers; follow that convention).
- Do not delete existing login state, mutate real service credentials, deploy to a live
  host, push commits, or change remote repositories. Implement and validate locally.
- Preserve unrelated user changes. Avoid unrelated refactors or dependency upgrades.

Prerequisites: create a virtual environment and install `requirements-dev.txt`; rootless
Podman must be available for the Phase 1 and 2 integration tests. Run the existing tests
to establish a baseline and record it. Add focused regression tests for the phase, plus
real container integration tests for any isolation requirement. Test failure paths,
duplicate requests, cancellation, concurrent pushes, and stale CI as the phase specifies.
Validate Ansible/templates and documentation examples. Do not change assertions merely to
make regressions disappear.

If the environment prevents a check, record the exact command, error, and what remains
unverified. Finish every unaffected implementation task. Do not claim a security boundary
or migration is validated when only mocks or static inspection were available.

At completion, report:

- What changed and the key files.
- Acceptance criteria satisfied and any still open, with reasons.
- Exact validation commands and results, including baseline failures.
- Migration and rollback steps, plus any deployment prerequisites.
- Material remaining risks and recommended follow-up work outside this phase.

Begin by inspecting the repo and recording a short implementation plan for the phase, then
proceed directly into the implementation.
