# PAC improvements plan

PAC should retain its Temporal coordinator, OpenProject work items, Gitea publishing,
account-aware routing, and Tekton evidence handling. The next improvements should first
strengthen execution isolation, then make repository management explicit, and finally
allow approved repairs to continue an existing pull request.

This plan is based on the repository review dated 2026-11-23, rechecked against the code on
2026-11-24. The Phase 1 and Phase 2 findings are confirmed from the code paths named below,
not from a demonstrated exploit. Recheck them against the current revision before
implementation. All phases are proposed work.

## Scope and priorities

| Phase | Priority | Outcome |
|---|---|---|
| 1 | Critical | Repository checks cannot access coordinator credentials |
| 2 | High | Attempts cannot access other runs or accounts; reviewers cannot edit source |
| 3 | High | Operators can validate and inspect every enrolled repository |
| 4 | Low | Configuration ownership is documented and drift is reported, not reconciled |
| 5 | Medium | Owner-authorized repairs update the existing PR safely |

Phases 1 and 2 are one problem: untrusted code runs beside a Temporal worker. Design one
per-attempt sandbox mechanism and use it for both. Phase 3 is independent of the isolation
work and may land first or in parallel. Phase 4 has been reduced to documentation and
reporting; a reconciliation engine is out of scope. Phase 5 depends on nothing but the
existing submission records, and is ordered last because it adds a new publishing path.

Keep human merging, scope enforcement, independent review, quota failover, and acceptance
bound to the reviewed commit. Do not add GitHub/GitLab adapters, automatic merging, or
Fullsend as a dependency in this work. Do not deploy these changes to a live host as part
of implementation.

## Phase 1 Isolate verification

`src/pac/activities.py:run_verify` runs on the control task queue and calls
`src/pac/verify.py:run_checks` with the control worker's entire environment, so the
OpenProject API key (`PAC_OPENPROJECT_API_KEY`) is present in every check's environment.
The Gitea publisher credentials file is mounted at mode 0400 for uid 2000, and the checks
run as uid 2000 in the same container, so they can read it directly. Scope violations are
computed before the checks but do not stop them: the checks run regardless. Agent-modified
tests therefore execute inside a credential-bearing boundary.

Move checks into an execution environment that has only the current checkout, bounded
scratch storage, and an explicit environment allowlist. Keep tracker updates and git
publishing in the control worker. Scrubbing environment variables alone is insufficient:
the checks must also be unable to read mounted credentials or coordinator state.

Use the same per-attempt sandbox mechanism that Phase 2 uses for agent attempts, so that a
check and an agent attempt are launched, bounded, and torn down the same way. A dedicated
worker may coordinate execution, but repository code must not inherit its orchestration
credentials or unrestricted control-plane connectivity, and must not be able to signal,
inspect, or alter the worker process. Do not mount the host container socket into an
environment that executes repository code.

All stack services today share `pac-stack.network`, including Temporal, OpenProject, and
Gitea. Isolation requires a second Podman network for sandboxes, created by the Ansible
role, that permits documented dependency-download destinations and denies the internal
control services. Treat that network as a deliverable of this phase.

Acceptance criteria:

- A synthetic repository check cannot read sentinel tracker/publisher secrets from its
  environment, filesystem, or another process; use dummy values only.
- Checks cannot access Temporal, OpenProject, Gitea administration, or other private
  services through the sandbox network. Document any required exceptions.
- Scope violations stop execution before checks run; checks cannot expand the publishable
  scope. Revalidate changed paths after commands that can modify the checkout.
- Exit codes, output tails, timeouts, and cancellation remain available to the workflow.
- Timeout and cancellation terminate descendants and clean up resources without masking
  the original failure. Existing checks retain conventional umask behavior.
- The sandbox mechanism is the one Phase 2 adopts, or the plan records why two are needed.

### Phase 1 status, 2026-11-28: validated on a deployment host; not complete (network isolation open)

Phase 1 is complete only when all of these hold:

- [x] **Validated on the deployment host**, not only rootless here: root Podman running the
      checks as `2001:2000` under `--cgroup-parent pac-agents.slice`; SELinux with the `:z`
      labels (the checkout in a check, `runs/` read-only in `pac-sandbox`); the sandbox
      worker's source check against the real owners (`runs/` 2755 after the deploy, run
      directories 2755, a swapped checkout refused); a check's container removed on timeout
      and cancellation; an agent (uid 2001) moving a submodule, committed and pushed.
      Evidence: "Deployment-host validation, 2026-11-28" below.
- [ ] **The network**: `pac_sandbox_network` stays `none`. `isolated` counts only once the
      host's addresses are blocked from the `pac-sandbox` subnet and that is tested against
      the deployment host's firewall.
- [x] **No checks in the control worker**, for any run: runs on the old verify branch fail
      verify without running checks (below), whether or not they were drained.

What was built: `src/pac/sandbox.py` (the launcher), a third worker kind
(`python -m pac.worker sandbox`) on the `pac-sandbox` task queue, the activities
`verify_scope` (control) and `run_checks` (sandbox), the workflow patch `isolated-verify`,
the quadlets `pac-sandbox.container` and `pac-sandbox.network` (`isolate=strict`),
`podman.socket` enablement, the `sandbox:` section and `check_timeout` in `routes.yaml`, the
`pac_sandbox_*` and `pac_check_timeout` inventory settings, `podman-remote` in the `pac`
image, and the documentation (architecture, configuration, operations).

Design chosen: the sandbox worker is a credential-free container that starts one container
per check through the host's Podman socket. The socket is root-equivalent; the worker runs
only PAC's code, takes its arguments from Temporal, and nothing it starts can reach the
socket, the worker, another run or a credential. The alternative, nested user namespaces
inside a worker container, was rejected: it depends on seccomp, masked `/proc` and SELinux
details that differ by host, and leaves nothing an operator can see in `podman ps`.
`isolate=true` was measured not to block traffic to a network without the option, so the
sandbox network uses `isolate=strict`, which does.

| Criterion | Evidence |
|---|---|
| No tracker/publisher secrets from environment, filesystem or another process | `tests/pac/test_pac_sandbox_integration.py::test_a_check_sees_its_checkout_and_nothing_of_the_launcher`: sentinel key in the launcher's environment, a sibling run's file, a credentials file beside the runs, `/run/secrets`, pid 1 of the container is the check itself |
| No access to Temporal, OpenProject, Gitea or other private services | `test_no_network_by_default` (loopback only); `test_the_isolated_network_reaches_no_other_network` (a host on another Podman network answers from its own network and never from the sandbox network); the host's published ports stay reachable with `pac_sandbox_network: isolated`, documented in configuration.md as an open exception |
| Scope violations stop execution before checks; changed paths revalidated after | `tests/pac/test_pac_workflow.py::test_a_change_outside_scope_skips_the_checks_and_goes_back_to_the_implementer`, `::test_a_check_that_changes_paths_outside_scope_fails_verification`, `::test_checks_run_in_the_sandbox_between_two_scope_checks` |
| Exit codes, output tails, timeouts, cancellation available to the workflow | `test_pac_sandbox.py` (stand-in podman) and `test_pac_sandbox_integration.py::test_exit_codes_and_output_come_back`, `::test_timeout_removes_the_container`, `::test_cancellation_removes_the_container` |
| Timeout and cancellation terminate descendants and clean up without masking the original failure; umask 022 | the same two tests check the container is gone; `test_reap_removes_leftover_sandboxes`; `test_writes_land_in_the_checkout_with_the_conventional_umask`; with a stand-in Podman that fails or hangs on `rm`, `test_pac_sandbox.py::test_cancellation_survives_a_failed_removal`, `::test_cancellation_survives_a_removal_that_hangs` (the cancellation is raised, the failed removal noted on it, the client process gone), `::test_a_timeout_whose_container_stays_is_an_error_not_a_result`, `::test_a_finished_check_whose_container_stays_is_an_error`, `::test_reap_tries_every_leftover_and_names_the_ones_it_could_not_remove` |
| A check cannot get the control worker to run a program through the checkout's git metadata | `tests/pac/test_pac_checkout_git.py::test_nothing_in_the_checkout_runs_a_program_in_the_control_worker` (the checkout's `.git` replaced by a repository with fsmonitor, a clean filter and a hook; a nested repository with the same; scope check, commit and push run none of it), `::test_a_submodules_own_config_is_never_run`, `::test_a_submodule_only_update_is_committed_and_published`, `::test_a_submodule_update_by_another_user_is_published`, `::test_a_submodule_whose_commit_cant_be_read_fails_the_commit`, `::test_metadata_someone_else_could_have_replaced_is_refused`, `::test_a_checkout_from_before_is_adopted_without_trusting_its_metadata`; with Podman, `test_pac_sandbox_integration.py::test_a_check_cannot_reach_the_checkouts_git_metadata` |
| Only the run's own checkout is mounted, never what a link points at | `test_pac_sandbox.py::test_a_swapped_or_open_checkout_is_never_mounted`; with Podman, `test_pac_sandbox_integration.py::test_a_checkout_swapped_for_a_link_is_not_mounted` (a plain `podman run` mounts the link's target; the sandbox refuses before starting anything) |
| One mechanism for Phase 2 | `Sandbox` takes image, mounts, network, environment and limits as settings; Phase 2 adds the login mount and the CLI flags. Open until Phase 2 lands |

Validation, in a virtual environment from `requirements-dev.txt`, with rootless Podman 5.4
and the image `registry.fedoraproject.org/fedora:44` present:

```sh
.venv/bin/python -m pytest -q          # 305 passed, 1 skipped (playwright absent)
podman run --rm -v "$PWD:/stack:ro" -v inventory:/inventory localhost/pac-stack-deployer:<tag> --syntax-check
ansible -m ansible.builtin.template …  # routes.yaml.j2, pac-sandbox.container.j2 render with the defaults
```

Not verified here, because the development host is not the deployment host: root Podman
with `--user 2001:2000` and `--cgroup-parent pac-agents.slice` (rendered, not executed),
`podman.socket` on the target, the image build with `podman-remote`, and the firewall's
view of the `pac-sandbox` network. The integration tests ran rootless with
`--userns=keep-id`.

Deployment: `./deploy.sh --tags pac`. The role builds the images, writes the two units,
enables `podman.socket`, restarts the workers. A run that verified once before the deploy
keeps the old branch at every later verify (Temporal keeps a run's answer to a patch), and
that branch fails verify without running checks; the owner stops it and starts the item
again. Drain where practical; safety doesn't depend on it. Rollback: deploy
the previous revision; the role does not remove `pac-sandbox.container` and
`pac-sandbox.network`, so remove them from `/etc/containers/systemd` by hand and reload
systemd; a run that already took the `isolated-verify` branch must finish on the new code
first (Temporal's rule for patches).

Known limitations: Podman's `mounts.conf` still puts the host's default mounts (on RHEL, the
subscription certificates) in `/run/secrets` of every container, as it does for the agent
containers; the checkout itself is not size-bounded (as before); the network choice is
host-wide, not per repository; the sandbox worker is root-equivalent through the socket.
Checks have no git repository: the checkout's metadata is not mounted into their container
(before, the check user could not use it either: git refused it as owned by another user).
Runs on the old verify branch (`run_verify`) fail verify instead of running their checks:
every run that had verified once before the deploy, not only the one at verify then, because
Temporal keeps a run's answer to a patch. They end at the owner's decision and are restarted.
Nothing in PAC runs checks in-process any more (`verify.run_checks` is gone;
`test_pac_checkout_git.py::test_a_run_from_before_the_sandbox_fails_verify_without_running_its_checks`).

### Deployment-host validation, 2026-11-28

Host: a fresh Fedora 45 VM (8 vCPU, 32 GB, kernel 7.2.11-300.fc45, Podman 6.1.3, root
Podman, SELinux enforcing), deployed with `./deploy.sh` and the default settings except
`enable_tekton: false` (CI is not part of the sandbox). Deployed first at `main` (`ccbf9b2`,
`runs/` 2775 and no sandbox, as an existing installation), then upgraded to this branch.

The upgrade found a defect the rootless tests could not: **`pac-sandbox` crash-looped**.
SELinux does not let a confined container (`container_t`) connect to Podman's socket
(`permission denied`, the socket is `var_run_t`); relabelling the socket with `:z` does not
help, and the deploy still reported success, because systemd had started the unit. The unit
now sets `SecurityLabelDisable=true` (`spc_t`) for that one container. It is root-equivalent
through the socket anyway; the check containers it starts are still labelled and confined
(`container_t`, verified below). After the fix the worker started, reaped nothing and stayed
up.

`tools/validate-sandbox-host.sh` then ran on the host (as root, PAC's own code in the
deployed containers, a throwaway run, mirror and bare remote; nothing pushed to Gitea): **41
checks, all passed**, nothing left behind. What they showed:

| Area | Observed on the host |
|---|---|
| Upgrade | `runs/` went from 2775 to 2755 (2000:2000); a new run directory 2755, its git metadata 2750 beside the checkout, the checkout 2775 with a `.git` pointer file |
| What an agent can't do (uid 2001, in its own container) | write the checkout: yes; rename the checkout or the run directory, add a link beside the checkout, write the git metadata: all refused. The sandbox worker sees `runs/` read-only |
| A check, as deployed | ran as 2001:2000, SELinux `container_t` with its own MCS categories, umask 0022, no git metadata and no Podman socket in the container, no PAC credential in its environment, loopback only, read-only root; its write landed in the checkout as 2001:2000, 644 |
| From the host, while a check runs | its process is 2001:2000, in `pac.slice/pac-agents.slice/libpod-….scope`, with 4 GiB memory and 1024 pids limits |
| What is mounted | a link in place of the checkout: refused ("not a directory"); a group-writable run directory: refused ("writable by group"); no container started for either |
| Cleanup | a timeout returns 124 and its container is gone; a cancellation propagates unchanged and its container is gone |
| Submodule by an agent | the submodule's repository is uid 2001's; the scope check reports `sub`; the control worker's commit records the agent's submodule commit and pushes it; the submodule's planted clean filter ran nothing |
| Old runs | `run_verify` reports the check not run (126) and it did not run |

Not covered here: a full work-item run through Temporal with signed-in agent CLIs (none were
signed in on the test host; the workflow's calls are covered by
`tests/pac/test_pac_workflow.py` on Temporal's test server), and `pac_sandbox_network:
isolated`, which stays open (above).

### Phase 1 review follow-up, 2026-11-28

A review found three gaps, all now closed and tested (rows above):

1. **A check could run code in the control worker.** The sandbox mounted the whole checkout,
   `.git` included; a check set `core.fsmonitor`, and the control worker's next `git status`
   ran it with the worker's environment. Reproduced with a dummy secret before the fix. The
   checkout's metadata now lives beside it (`runs/<run>/git`, group-readable only), the
   control worker's git names it explicitly and never discovers one from the checkout, checks
   that nothing above it is writable by anyone else, and runs with fsmonitor and hooks off.
   Submodules need their own handling: a repository a check puts at a submodule's path has
   its clean filter run by any git that looks inside its work tree (`git status` without
   `--ignore-submodules`, and `git add` on the submodule's path), which no list of `-c`
   overrides covers (both reproduced). The scope check compares a submodule by the commit
   its HEAD names only (`--ignore-submodules=dirty`); the commit never passes a submodule to
   `git add`, records it with `update-index` at the commit `upload-pack` reports for its
   HEAD, and decides there is something to commit by comparing the index's tree with HEAD's.
   Checkouts from before are migrated on first use, reading the old `.git` only through
   `upload-pack`.
2. **A link could make Podman mount something else.** `host_path()` checked only the
   spelling. The runs directory and each run's directory are no longer group-writable
   (deployer: `runs/` 2755; control worker: run directories 2755, and it closes `runs/` at
   start), and the sandbox worker, which now sees the runs directory read-only, checks
   right before each mount that the runs directory, the run directory and the checkout are
   real directories owned by the control worker, the first two writable by it alone. That
   check holds until Podman mounts because no one who could swap an entry can write the
   directory it is in.
3. **A failed removal was ignored, and could mask a cancellation.** `remove()` now raises on
   a Podman failure or timeout; removal is retried and confirmed with `podman container
   exists`; the client process is killed whatever happens; a cancellation stays the raised
   error with the failed removal noted on it; a timeout or a finished check whose container
   could not be removed fails the activity instead of returning a result; the container is
   also removed after every normal exit, since a client can exit while its container runs.

Found on the way and fixed: `tracker_attach` read an agent's transcript through any link
in its place, so an agent could have had the publisher's credentials attached to its item;
it now opens the file with `O_NOFOLLOW` and requires a regular file
(`test_pac_checkout_git.py::test_an_agents_transcript_is_read_without_following_a_link`).

A second review of these fixes found that ignoring submodules entirely
(`diff.ignoreSubmodules=all`) hid a legitimate change: an attempt whose only change moved a
submodule was not committed, and the previous HEAD was pushed. Fixing it showed the first
fix had also missed `git add` on a submodule in Scope, which looks inside the submodule's
work tree whatever the ignore setting; the earlier test had only a submodule whose HEAD had
moved, where git doesn't look. Both are covered by the submodule tests above.

A third review asked for the case where another user owns the submodule (in production the agent
or a check makes it) and for its failures. Testing it found that the first version could not
read such a submodule: git starts `upload-pack` for a local URL without the caller's `-c`
settings, so the `safe.directory` given there never reached it, and the error was taken for "no
repository": the update was dropped without a word. `upload-pack` now gets `safe.directory` on
its own command line (it is the one git command kept safe against an untrusted repository), and
only an empty directory (a submodule never initialized) counts as nothing to record. A link or a
file in its place, files without a repository, a repository that can't be read, or a HEAD that
names no commit fail the commit before anything is pushed
(`test_pac_checkout_git.py::test_a_submodule_update_by_another_user_is_published`,
`::test_a_submodule_another_user_made_unreadable_fails_the_commit`, with the other owner made by
`podman unshare chown` and skipped without rootless Podman;
`::test_a_submodule_whose_commit_cant_be_read_fails_the_commit`,
`::test_a_submodule_never_initialized_is_left_as_recorded`). A checkout from before whose `.git`
someone other than the control worker owns is likewise refused, not adopted
(`::test_a_checkout_from_before_whose_git_someone_else_owns_is_refused`).

## Phase 2 Isolate attempts and enforce review permissions

`ansible/roles/pac/templates/pac-agent.container.j2` mounts all runs, scratch directories,
and the shared agent home into each pool container under the same user. In
`src/pac/agent.py:argv`, Codex gets a read-only sandbox for reviews, while Claude and
Antigravity rely on prompting and use permissions-bypass flags.

The routing model names an account in every route (`cli/account/pool`), but the code has
no per-account login storage: the account is a routing label, and every attempt uses
whatever login is in the single shared home at `/var/lib/pac-stack/pac/agent-home`. Two
accounts for the same CLI therefore cannot be logged in at once today. Scoping login
storage to the selected account introduces a per-account layout rather than hardening an
existing one. Confirm with the operator how multiple accounts per CLI are used today
before designing the layout and migration.

Separate the long-lived queue worker from the environment executing agent-controlled
commands, using the sandbox mechanism shared with Phase 1. Mount only the selected run's
checkout and scratch directory into an attempt. Mount only the selected account's login
storage, and prevent access to other accounts. Use read-only source mounts for reviewers
and scouts, with separate writable scratch if needed. Apply these boundaries consistently
across supported CLIs.

Acceptance criteria:

- Concurrent attempts cannot read or modify each other's checkout, scratch, prompts, or
  transcripts, including through symlinks and path traversal.
- An attempt cannot read another account's authentication files; required credentials
  for its own selected CLI remain usable without being copied into artifacts.
- Reviewer and scout write attempts fail at the filesystem boundary for every CLI.
- Queue workers and control services remain inaccessible to agent-controlled commands.
- Existing capacity, quota cooldown, fallback, timeout, cancellation, and disk-budget
  behavior survives. Resuming an attempt preserves intended work without sharing it with
  unrelated runs.
- The per-account login layout is documented, including how `pac-stack login` selects
  the account. Migration moves the existing shared login into the first account's
  storage, preserves it, and has a documented backup and rollback; do not silently delete
  the shared home.

## Phase 3 Add repository validation and status

PAC has declarative enrollment through `pac_apps`, host-side app contracts, and repository
`pac.yaml`, but its CLI (`start`, `status`, `signal`, `list`, `intake`, `schedule`,
`router`) focuses on runs and routes. Add repository-focused diagnostics without replacing
the existing configuration system. This phase does not depend on Phases 1 and 2 and may
be delivered first.

Proposed command surface, adjustable to existing CLI conventions:

```sh
python -m pac.cli repos validate --all
python -m pac.cli repos status --all
python -m pac.cli repos status --app example-app --json
python -m pac.cli repos config --app example-app --effective
```

Validation checks local configuration and route compatibility. Status performs bounded,
read-only service probes. Show effective configuration with provenance for each setting,
without printing secrets. Check mirror freshness and base-ref availability, forge access,
branch protection and required status contexts, eligible implementer/reviewer accounts,
and CI configuration. An idle repository need not have a recent CI run: distinguish
configuration readiness from observed execution health.

Acceptance criteria:

- Commands support one repository or all enrolled repositories, human-readable output,
  and stable JSON with a documented schema version.
- Invalid configuration, degraded service health, and unavailable/unknown evidence are
  distinguishable. Document exit codes, freshness thresholds, and probe timeouts.
- An unavailable service does not prevent reporting other repositories.
- Validation detects when no independent reviewer account can satisfy the route policy.
- Commands perform no installs, pushes, tracker edits, or branch-protection changes.
- Tests cover offline operation, authentication failure, missing mirrors, stale mirrors,
  insufficient routes, and secret redaction.

## Phase 4 Document ownership and report drift

Ansible is already PAC's desired-state engine: inventory declares the deployment, the role
renders the quadlets, `/etc/pac/apps/*.yaml`, and `routes.yaml`, and `ansible-playbook
--check --diff` shows what would change. PAC does not manage Gitea branch protection; the
operator sets it by hand. A second reconciliation engine is not justified. This phase is
documentation plus reporting, and adds no apply command.

Document configuration precedence: inventory as the operator's desired state for managed
deployment resources, host sidecars for trusted service destinations, and repository
configuration for permitted behavior overrides. Preserve the current rule that repository
content cannot redirect publishing or CI evidence retrieval to another host.

Extend `repos status` from Phase 3 to report the observed branch protection and required
status contexts beside what the repository's `pac.yaml` CI section expects, and to report
when a rendered app contract no longer matches its inventory entry. Report declared,
effective, and observed values separately: a legitimate repository override is not drift.

Acceptance criteria:

- Documentation covers precedence and field ownership, including missing values, explicit
  empty values, unknown keys, and incompatible versions.
- Drift reporting covers rendered app contracts, repository enrollment, and observed
  branch protection and status requirements. Unsupported observations are reported as
  unknown; credentials are never printed.
- No command in this phase changes a service, a file under `/etc/pac`, or a repository.
- Tests cover a converged repository, a permitted override, a mismatched app contract,
  missing branch protection, and an attempted repository override of a trusted destination.

Reconciliation beyond Ansible, if ever wanted, is a separate plan with its own review.

## Phase 5 Repair an existing pull request

PAC retains submission records and CI failure evidence after the original run ends.
Today the owner must intervene after a failure; starting another ordinary run opens
another PR and supersedes the first. Introduce an explicit owner-authorized repair
operation bound to an existing submission, PR, and expected head SHA.

Reuse implementation, verification, independent review, and CI stages. Reconstruct the
checkout from the current authorized PR head; preserve human changes; publish with a
compare-and-swap push that succeeds only if the remote head still equals the expected
SHA. Git's `--force-with-lease=<branch>:<sha>` is the standard primitive for this. Never
overwrite a head that differs from the expected one, and never use an unconditional force
push. Clear prior acceptance when the head changes and bind new acceptance to the newly
reviewed commit.

Acceptance criteria:

- A repair updates the same PR and work item without opening a duplicate PR.
- Eligibility and owner authorization are checked server-side, not only by UI controls.
- Closed, merged, incorporated, superseded, or unrecognized submissions cannot be repaired.
- Existing item ownership prevents concurrent normal and repair runs. Duplicate delivery
  or Temporal activity retries do not create duplicate commits or submissions.
- A concurrent human push stops publication and requests reconciliation without losing
  human work. CI for an older SHA cannot approve the new head.
- Repair attempts and review rounds have explicit limits; exhausted limits return control
  to the owner. CI failure alone does not authorize another repair.
- Test successful repair, denied authorization, duplicate requests, interrupted execution,
  concurrent pushes, stale CI, closed PRs, and exhausted limits.

## Delivery and validation

Implement one phase per working session, in reviewable changes, and stop for review after
each phase; Phases 1 and 2 share a design that must be agreed before Phase 1 is built.
Update deployment templates, configuration examples, operations/architecture documentation,
and tests alongside each phase. Preserve in-flight Temporal workflow compatibility with
`workflow.patched` markers as the workflows already do, or a documented drain-and-upgrade
procedure; never assume changing workflow code is replay-safe.

Use unit tests for decision logic and real container integration tests for isolation.
Mocked subprocess arguments cannot prove a filesystem or network boundary. Use a disposable
environment and dummy credentials for all security tests. Verify deployment rendering and
resource cleanup, and run the existing suite after relevant changes.

Development prerequisites: a virtual environment with `requirements-dev.txt` installed
(the review environment lacked `pytest`), and rootless Podman available to the developer
for the Phase 1 and 2 integration tests. Record a baseline test run before changing code.

Completion requires implemented acceptance criteria, reproducible test commands and
results, migration/rollback instructions, and an explicit list of any unresolved limitations.
Mark work complete only with evidence; leave blocked criteria visibly open.

## Fullsend reference

Fullsend's [repository management guide](https://fullsend.sh/docs/guides/getting-started/repo-management)
provides the inspiration for declarative fleet settings, status, and drift detection. PAC
should adapt the operator-facing status and drift concepts to its existing Ansible and
Temporal architecture, and leave convergence to Ansible. Its
[architecture](https://fullsend.sh/docs/architecture) and
[incremental adoption guide](https://fullsend.sh/docs/guides/user/adoption) provide broader
comparison context; feature parity is not the goal of these phases.
