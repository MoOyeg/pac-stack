# PAC improvements plan

PAC should retain its Temporal coordinator, OpenProject work items, Gitea publishing,
account-aware routing, and Tekton evidence handling. The next improvements should first
strengthen execution isolation, then make repository management explicit, and finally
allow approved repairs to continue an existing pull request.

This plan began with the repository review dated 2026-11-23.

**Status on 2026-12-01, branch `phase1-check-sandbox`:**

- **Phase 1 is complete for the scope the owner accepted on 2026-12-01.** The scope is
  Codex-only, with the disposable VM as the sole validation target and `container_engine_t`
  for Codex pools only. VM validation passed steps 0–6. Stage 3 passed with Codex: a whole
  item through independent review and PR publication, scope enforcement (with a fixture
  implementer), a check that needs the network, and restart recovery with operator
  intervention. Tekton was disabled. [VM results](vm-validation-results-2026-11-30.md)
- **Rollout gates:** each separate deployment host passes the mount and offline network
  checks before it takes work. A Claude route needs its own Stage 3 run before it is enabled.
  The disposable VM was destroyed on 2026-12-01 after its evidence was archived.
- **Phase 2's runtime evaluation gate** is decided provisionally (owner review,
  2026-11-28): PAC's Podman launcher is the Phase 2 runtime, and OpenShell v0.1.10 is not
  selected on current evidence. The tightened design is in
  [phase2-runtime-evaluation.md](phase2-runtime-evaluation.md). Phase 2 work so far is
  limited to prerequisites that do not depend on the account layout (Phase 1 closeout, part
  2). Migration waits for the current layout.
- **Phases 3–5** remain proposed.
- Keep the branch private until the security fixes are deployed.

### What blocks what, 2026-11-29

Scope is frozen for review. Each open item has one blocker; none blocks everything.

| Open item | Blocked by | Not blocked by |
|---|---|---|
| Code review of the changes on this branch | nothing | — |
| Phase 1: the deployment checks listed in [Phase 1 evidence and pending checks](#phase-1-evidence-and-pending-checks-2026-11-29) | **the VM** for most; **disposable accounts** for the full run | account *layout*, authorization |
| Phase 2: egress proxy choice and attempt network | **the VM** (stage 2) | accounts, authorization |
| Phase 2: Temporal access control (implementation) | **the authorization decision**, and attempts running outside the pool workers (no process that runs agent commands may hold a Temporal credential) | accounts; the VM only for acceptance |
| Phase 2: attempt launcher, generic parts (rw/ro mounts, a guard per attempt) | nothing for local work; the VM for acceptance | accounts (except the account mount itself), authorization |
| Phase 2: per-account storage, login, migration, credentials delivered to attempts | **the account details** | authorization |
| Phase 2: login validation per mode | the account work, and disposable accounts | — |

### Status sources, 2026-11-28

The review annotations below were written against `46bee9c`. Two later events changed what
they say:

- Commit `e64737b` committed `tools/validate-sandbox-host.sh` and reported a deployment-host
  run (below).
- The Phase 1 closeout session followed.

Which evidence is which:

| Claim | Source | Rerun in the closeout session? |
|---|---|---|
| Deployment-host validation: 41 checks passed on a Fedora 45 VM with root Podman and SELinux; the `pac-sandbox` SELinux fix | reported in `e64737b` and in [Deployment-host validation](#deployment-host-validation-2026-11-28) | **no**: no deployment-host access in that session |
| "Deployment was attempted but stopped… `inventory/` was absent", "untracked `validate-sandbox-host.sh`" (the annotations below) | the `46bee9c` review, before `e64737b` | superseded: the script is committed, and a host run is reported |
| Baseline suite at `e64737b`: **305 passed, 1 skipped** (playwright absent); the rootless Podman integration tests ran, not skipped | run in the closeout session: RHEL 9.6, Podman 5.4.0 rootless, SELinux enforcing | **yes** |
| After the closeout changes: **307 passed, 1 skipped** | run in the closeout session | **yes** |
| mounts.conf exposure in checks and agents, and its fix; network probes | [Phase 1 closeout](#phase-1-closeout-2026-11-28) | **yes**, with real containers |

## Review annotations, 2026-11-28

These are recommendations, not additional implemented features. Keep the branch and this
review private until affected deployments are patched and verified, as agreed. The
deployment and suite statements in the `46bee9c` version of this paragraph are superseded by
the table above.

### Current design compared with the plan

| Area | Present in the branch | Remaining work / suggestion |
|---|---|---|
| Phase 1 | Per-check containers, trusted Git metadata, scope checks, cleanup handling, legacy verification fails closed | Keep the existing deployment and network gates; `none` remains the supported network choice |
| Phase 2 | Routes identify CLI/account/pool; agent queues and capacity limits exist | Shared account home and broad run mounts remain; implement per-attempt isolation and selected-account credentials |
| Phase 3 | App contracts, configuration parsing, route health and inventory query | Repository validation/status commands and their evidence model remain proposed |
| Phase 4 | Ansible owns deployment configuration; obsolete agent units are removed | Add provenance/drift reporting; include Router inventory convergence, without introducing another desired-state engine |
| Phase 5 | Submission records and normal publish/review flow | Explicit repair authorization, expected-head checks and duplicate handling remain proposed |
| Route operation | Authenticated custom Routes panel/API; Temporal Updates for pause/cooldown/resume and admission | Add a documented standard-tool path and safe add/retire lifecycle; pausing does not cancel admitted attempts |

### Credential handling: extend Phases 1 and 2

Already present: OpenBao or root-only local secret storage, Podman secret injection,
separate Gitea reader/publisher/CI identities, hashed Routes-panel access tokens, and a
check worker without tracker/publisher secrets. Evidence: `docs/configuration.md`,
`ansible/roles/openbao/tasks/main.yml`, the PAC container templates, and
`src/pac/control_api.py`. Keep these mechanisms; another secret store is not needed.

Suggested additions, in priority order:

1. **Protect the orchestration boundary as well as the secret files.** The agent workers
   still share `pac-stack.network` with Temporal, and `Client.connect` currently supplies
   neither TLS nor authentication. Binding the host's gRPC port to loopback does not
   restrict container-to-container access. Phase 2 must keep agent-controlled commands
   away from Temporal and the queue-worker process. Configure authenticated, authorized
   Temporal access for workers/operators and test rejection of unauthorized updates and
   task polling. The Routes API checks identity, but direct Router updates accept an
   `actor` field from their caller; that field alone is not authentication. Temporal's
   self-hosted security configuration supports TLS and authorization; leaving the
   Authorizer unconfigured permits API access. [Temporal security](https://docs.temporal.io/self-hosted-guide/security)
2. **Keep credentials out of workflow history.** `runs.build_run_params` copies
   `routes.environment` into workflow parameters and onward to attempts. Treat it as
   non-secret configuration only; pass credential references and resolve them in the
   authorized worker. Audit activity inputs/results, errors, command output, attachments,
   memo and search attributes with dummy secrets. For sensitive work-item/source content,
   evaluate a PayloadCodec and key rotation across retained histories; the default data
   conversion does not encrypt payloads. Do not assume it protects logs or search
   attributes. [Temporal data handling](https://docs.temporal.io/develop/python/data-handling)
3. **Finish selected-account storage and lifecycle.** Phase 2 already owns this. Specify
   account provisioning, interactive login/refresh, revocation, backup and removal;
   expose only that account's required login files to its attempt. Selected credentials
   remain accessible to that CLI, so minimize their provider privileges and lifetime.
   Removing a route must not silently erase a login still used by another pool.
4. **Make rotation and recovery verifiable.** Document each credential's issuer, readers,
   scope, expiry, rotation/restart behavior and revocation test. The tracker key is an
   environment secret today; consider file delivery to reduce incidental inheritance,
   while retaining process isolation. OpenBao's local unseal key/root token and automatic
   unseal are already documented convenience tradeoffs: decide production custody and
   audit policy explicitly. Test that old tokens fail after rotation.
5. **Close remaining mount exceptions.** Disable or constrain Podman's inherited default
   secret mounts for untrusted containers; the documented `mounts.conf` exception cannot
   satisfy a strict claim that a check sees no host credentials. Treat the sandbox
   launcher's Podman socket as privileged access even though it has no application tokens.
   *Closeout, 2026-11-28:* `/run/secrets` is now masked in checks and agent containers.
   The exposure was reproduced (the RHEL entitlement private key) and the fix tested; see
   [Phase 1 closeout](#phase-1-closeout-2026-11-28). The socket point stands.

### Routes without a custom management client: extend Phases 2–4

Interpret the requirement as ordinary users using a browser or standard CLI, with PAC
retaining its domain policy. No off-the-shelf project knows PAC's independent-review,
account/quota or admission rules; thin playbooks and existing workflow handlers are still
needed. Avoid a second custom UI or configuration database.

| Operation | Reuse | Missing behavior to specify |
|---|---|---|
| Add/change | Edit `pac_routes` in a private Git inventory using a standard editor or Gitea web editor; run Ansible | Validate models, account login, reviewer independence and capacity; synchronize Router inventory and confirm readiness before admitting work |
| Pause/resume | Existing `set_availability` Update; standard Temporal CLI for trusted administrators | Publish validated JSON examples with command ID/revision; preserve authenticated attribution; pause blocks future admission, not already admitted work |
| Stop immediately | Existing work-item stop/cancellation mechanisms | Identify attempts on the selected route, request cancellation and confirm descendants are gone; do not equate stopping a worker with stopping a workflow |
| Retire/remove | Pause, drain, then remove the inventory entry and deploy; Ansible already stops/removes obsolete agent units | Prove zero active attempts before deletion, handle queued work and in-flight route snapshots, retain audit history and revoke unused credentials separately |

**Concrete correctness gap before making this self-service:**
`src/pac/worker.py:_sync_inventory` synchronizes only if Router inventory is `None`.
A Router carrying nonempty inventory through Continue-As-New will not receive changed
routes merely because the worker restarts. Synchronize a validated configuration revision
at startup and compare revisions thereafter; expose desired/applied revisions and fail
readiness on mismatch. Test add, change and removal against an already-running Router,
including restart, Continue-As-New and stale workers. Prevent an older worker from
overwriting a newer inventory revision. Existing runs also carry candidate lists in
their parameters: define whether newly added routes apply only to new runs or require
an explicit refresh, while removed routes must be denied at admission.

**Standard CLI path:** Temporal provides `workflow query`, `workflow signal` and
`workflow update execute`, including JSON input files and acknowledged results. Use them
for trusted administrative access to existing handlers; do not expose unrestricted
Temporal access to ordinary route operators as a shortcut around API authorization.
Document recovery from revision conflict and an unknown result using the same command
ID. [Temporal CLI](https://docs.temporal.io/cli/command-reference/workflow)

**Optional browser path: AWX.** If editing inventory and running Ansible is too technical,
evaluate AWX job templates and surveys for validated forms that run the existing
playbooks. AWX supports survey inputs and delegated job execution; PAC-specific validation
and durable inventory updates still need playbooks. Persist desired routes in the private
inventory rather than leaving one-off survey overrides that the next deployment loses.
Offer narrow add/change, pause/resume, and drain/remove jobs; keep arbitrary extra variables,
shell commands and deployment credentials away from routine operators. AWX adds a service
to operate, so start with Git plus Ansible unless browser delegation justifies it. Do not
install it as part of this review. [AWX job templates and surveys](https://docs.ansible.com/projects/awx/en/24.6.1/userguide/job_templates.html)

Acceptance additions: a user can add, pause, resume and retire a route through the chosen
standard tools; duplicate requests are harmless; concurrent edits fail with a useful
conflict; the audit identifies the authenticated actor; removing an account used by an
active pool is refused; retirement cannot strand admitted work. Route removal must not
rely on the current immediate stop/remove Ansible task as a substitute for draining.

### Temporal: reuse existing capabilities before adding infrastructure

The repository pins server `1.32.1`, UI `2.57.0` and Python SDK `1.34.0`; these are configured
versions, not observations of a running deployment. Verify feature/API support against
those exact versions before implementation. Current documentation is linked below; it
does not establish what is enabled on the target host.

| Problem | Already used | Suggested next step |
|---|---|---|
| Acknowledged route changes | Updates, validators, revisions, command deduplication, audit outbox | Preserve these; a standard client can call them. Validators enforce policy, not caller identity |
| Growing Router history | Continue-As-New and `all_handlers_finished` | Retain carried controls and dedup state; test updates during rollover and failed audit writes |
| Intake recurrence | Temporal Schedule with overlap `SKIP` | Document pause/resume via standard Schedule tooling. Pausing intake does not stop existing runs |
| Cancellation and stuck checks | Activity heartbeats, deadlines, container cleanup | Test end-to-end workflow cancellation and worker death; distinguish cooperative cancellation from termination, which cannot be relied on to run cleanup |
| Safer deployment | Workflow patch markers | Evaluate Worker Deployment Versioning with immutable image/build IDs, pinned runs and a drain procedure; keep replay tests for compatible upgrades |
| Route diagnostics | Queries, memo/current details, search attributes | Use Temporal visibility for queue delay and worker availability; combine with provider health rather than building another scheduler |
| Repair publication | Durable workflow/activity orchestration | Retain Phase 5's explicit authorization, idempotency and expected-SHA push; retries/reset do not undo external pushes or authorize repairs |

Updates can validate requests and return results; handlers must finish before
Continue-As-New. The Router already follows this pattern. Keep application command
deduplication across run boundaries rather than assuming Update IDs alone cover every
retry. [Python message passing](https://docs.temporal.io/develop/python/workflows/message-passing)

Worker Versioning can separate new runs from those pinned to older code. It would improve
rollout/rollback clarity, but needs concurrently available versions and compatible activity
routing. It does not make vulnerable old workers safe: retain fail-closed verification
and an explicit security-upgrade procedure. Current guidance describes versioned workers
and retaining capacity for pinned workflows. [Worker deployment guidance](https://docs.temporal.io/best-practices/worker)

Do not use task-queue routing as a credential boundary, or replace provider account quota
and independent-review policy with Temporal worker version routing. Temporal's workflow
SDK sandbox is also not a security boundary for repository commands; the Podman isolation
work remains necessary. Adding redundant workers is a later availability project: PAC
currently uses host-local checkouts and startup sandbox reaping, which must be made safe
for multiple workers before scaling out.

Suggested order: finish private deployment validation; secure Temporal access and isolate
agent/account credentials in Phase 2; fix inventory convergence and define route retirement;
deliver standard-tool operations (AWX only if needed); then add Phase 3 diagnostics and
Phase 4 provenance, followed by versioned deployment work and Phase 5 repair. This review
does not authorize deployment, publication, or installation of another service.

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

The [2026-11-30 VM run](vm-validation-results-2026-11-30.md) reached the root Podman
mount checks. It identified two crun mount formats that the guard refused and a
legacy Git adoption failure. The fixes need a VM rerun before acceptance.

Historical baseline before this branch: `src/pac/activities.py:run_verify` ran on the control task queue and called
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

Phase 1 verification runs offline with `pac_sandbox_network: none`. Vendor dependencies
in the checkout or preinstall them in the trusted check image. Connected verification is
a separate follow-up. It requires a deployed, default-deny policy that permits documented
dependency destinations and blocks every other destination, including host and off-host
private services.

Acceptance criteria:

- A synthetic repository check cannot read sentinel tracker/publisher secrets from its
  environment, filesystem, or another process; use dummy values only.
- Checks have only loopback and cannot reach a verified listener on the host. Validate
  the deployed `none` setting on the disposable VM and deployment host.
- Scope violations stop execution before checks run; checks cannot expand the publishable
  scope. Revalidate changed paths after commands that can modify the checkout.
- Exit codes, output tails, timeouts, and cancellation remain available to the workflow.
- Timeout and cancellation terminate descendants and clean up resources without masking
  the original failure. Existing checks retain conventional umask behavior.
- Phase 1 uses the launcher selected for Phase 2. Phase 2 verifies reuse.

### Phase 1 status, 2026-11-28: initial deployment-host evidence

### Known test issue: one unidentified intermittent failure, 2026-11-29

While each review commit was checked out on its own and tested without the container tests,
one test failed once, at the docs-only commit `decca9e`. Its name was not captured: only the
summary line was kept. The same suite passed at that commit when rerun, and in later runs.
The failing test, and so its cause, are **unidentified**. Passing reruns do not resolve it.

A candidate was identified on 2026-12-05:
`test_pac_route_dispatch.py::test_a_lost_agent_worker_waits_for_the_operator_and_cools_nothing`
fails intermittently on `main` alone, about one run in three in isolation, with
`RPCError: Timeout expired` from Temporal's test server. It is a timing flake in the test,
not a product failure; it is not yet fixed.

Future suite runs keep full logs and JUnit results, so a failure names itself:

```sh
(
  set -o pipefail
  mkdir -p results || exit 1
  test_stamp=$(date +%Y%m%dT%H%M%S)
  .venv/bin/python -m pytest -rA --junitxml="results/junit-$test_stamp.xml" \
    2>&1 | tee "results/pytest-$test_stamp.log"
)
```

No further repeated runs on the development workstation to chase it.

### Phase 1 evidence and pending checks, 2026-11-29

Evidence levels:
- **T**: tested locally, rootless Podman on the development workstation, in the suite;
- **R**: reported from the deployment-host run in `e64737b`;
- **pending**: a named step in [vm-validation.md](vm-validation.md) that has not run.

Established evidence stays; only the listed checks are outstanding.

| Criterion | Established | Pending deployment checks |
|---|---|---|
| No tracker/publisher secret in a check's environment, files or processes | T (sentinels, `/run/secrets` mask, mount guard with injected mounts); R (no credential in env, no git metadata, no socket) | 1.2 the mask and the guard under root Podman, SELinux and `podman-remote`; 1.4 a real `mounts.conf` entry outside `/run/secrets` refused |
| No access to Temporal, OpenProject, Gitea or other private services | T (`none`: no interface but loopback; no host listener answers); R (loopback only on the host) | 2.1 the offline probe on the VM, then on the deployment host |
| Scope violations stop checks; paths revalidated after them | T (workflow tests on Temporal's test server) | 3.3 end to end with signed-in CLIs |
| Exit codes, output tails, timeouts, cancellation reach the workflow | T; R (timeout returns 124, cancellation propagates) | 2.6 timeout and cancellation through Temporal on the VM |
| Timeout and cancellation end descendants and clean up; umask 022 | T; R (container gone after timeout and cancellation; umask) | 2.7 sandbox worker killed mid-check; 2.8 reboot mid-check; 2.9 nothing left behind |
| No checks in the control worker, for any run | T; R | none |
| Shared launcher | T (Phase 1 uses `Sandbox`, provisionally selected for Phase 2) | Phase 2 validates reuse when it implements per-attempt containers |
| A full work-item run with signed-in CLIs | — | 3.2–3.5, needs disposable accounts |

Phase 1 is complete only when all of these hold:

- [x] **Validated on the deployment host**, not only rootless here: root Podman running the
      checks as `2001:2000` under `--cgroup-parent pac-agents.slice`; SELinux with the `:z`
      labels (the checkout in a check, `runs/` read-only in `pac-sandbox`); the sandbox
      worker's source check against the real owners (`runs/` 2755 after the deploy, run
      directories 2755, a swapped checkout refused); a check's container removed on timeout
      and cancellation; an agent (uid 2001) moving a submodule, committed and pushed.
      Evidence: "Deployment-host validation, 2026-11-28" below.
- [x] **Offline verification**: the positive-control network probe with
      `pac_sandbox_network: none` passed on the disposable VM at `a47198d`
      ([results](vm-validation-results-2026-11-30.md#rerun-at-a47198d)).
- [x] **No host default mounts**: with the revised guard at `a47198d`, the VM baseline passed
      46/46. The sentinel `mounts.conf` probe was refused with 126, and the baseline passed
      again after it.
- [x] **No checks in the control worker**, for any run: runs on the old verify branch fail
      verify without running checks (below), whether or not they were drained.
- [x] **Temporal cleanup**: the timeout, cancellation, worker-loss and reboot probes
      passed on the disposable VM at `a47198d`, with no containers left behind.
- [x] **Full work-item run**, Codex: 3.2–3.5 passed on the VM at `d8c9aaf`. 3.3 used a VM-only
      fixture implementer, and 3.5 recovered with operator intervention. Tekton was disabled
      ([results](vm-validation-results-2026-11-30.md#stage-3-follow-up-at-d8c9aaf)). Since
      `4b297fd`, a lost agent worker also holds the attempt for the operator instead of
      starting the next route. A two-route test verifies this; it was not rerun on the VM.

Acceptance scope (accepted by the owner, 2026-12-01):
- **CLIs:** Codex-only, because Codex is the only CLI in the initial rollout. A Claude route
  needs its own Stage 3 run (3.1–3.5 on a disposable VM) before it is enabled.
- **Target:** the disposable VM is the sole Phase 1 validation target. For any separate
  deployment host, `tools/validate-sandbox-host.sh` and the offline network probe are rollout
  gates for that host.
- **SELinux:** `container_engine_t` is accepted for Codex pools only (`33de176`). Other pools
  and the check containers stay `container_t`.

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
| No tracker/publisher secrets from environment, filesystem or another process | `tests/pac/test_pac_sandbox_integration.py::test_a_check_sees_its_checkout_and_nothing_of_the_launcher`: sentinel key in the launcher's environment, a sibling run's file, a credentials file beside the runs, pid 1 of the container is the check itself; `::test_the_hosts_default_mounts_are_not_in_a_check`: `/run/secrets` empty and read-only although a plain container on the same host gets the entitlement key (closeout) |
| No access to Temporal, OpenProject, Gitea or other private services | `test_no_network_by_default` (loopback only); `test_no_network_reaches_no_listener_of_the_host` (a listener on the host's `0.0.0.0` does not answer at loopback, the host's addresses, `host.containers.internal` or `169.254.1.2`; closeout); `test_the_isolated_network_reaches_no_other_network` (a host on another Podman network answers from its own network and never from the sandbox network); the host's published ports stay reachable with `pac_sandbox_network: isolated`, documented in configuration.md as an open exception |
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

Known limitations: a `mounts.conf` entry outside `/run/secrets` stops check execution at
the mount guard. Long-lived agent containers still receive that mount, and the host script
flags it. The checkout itself has no size bound. The network setting is host-wide, and
the sandbox worker is root-equivalent through the socket.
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

### Phase 1 closeout, 2026-11-28

This session checked the two remaining gaps against the implementation, with real rootless
Podman containers (RHEL 9.6, Podman 5.4.0, SELinux enforcing). No deployment host was used.

**1. Inherited `mounts.conf` credentials: confirmed, fixed locally.**

- *Finding.* `/usr/share/containers/mounts.conf` (`/usr/share/rhel/secrets:/run/secrets`)
  gave every check container, and every agent container, the host's entitlement certificate
  **and its private key**, plus `rhsm/` and `redhat.repo`. The integration test had
  tolerated this.
- *Fix.*
  - `pac.sandbox` now adds `--tmpfs /run/secrets:ro,size=4k,mode=0755`. Podman skips a
    default mount whose destination the container already mounts, so the directory is
    empty and a check cannot plant anything in it.
  - `pac-agent.container.j2` gets the same mask (`Tmpfs=`), since agents run
    agent-controlled commands. Podman's Quadlet generator renders it to that `--tmpfs`
    (dry run).
  - The control worker is unchanged: its Podman secret is mounted under `/run/secrets`.
- *Evidence.*
  - `test_the_hosts_default_mounts_are_not_in_a_check` fails against the previous launcher,
    listing 14 entries including `etc-pki-entitlement/…-key.pem`. It passes with the fix. Its
    control shows what a plain container gets on the same host.
  - `tools/validate-sandbox-host.sh` now also checks that a check's and an agent's
    `/run/secrets` are empty, and flags any `mounts.conf` entry aimed elsewhere. That part
    has **not run on the deployment host** (criterion above).

**2. Network evidence: offline mode tested locally; connected mode requires exposure acknowledgement.**

- `none`: a listener on the host's `0.0.0.0` does not answer a check at loopback, the host's
  addresses, `host.containers.internal` or `169.254.1.2`
  (`test_no_network_reaches_no_listener_of_the_host`). This is regression coverage: `none`
  was already correct.
- `isolated`: with rootless Podman, a container on an `isolate=strict` network *did* reach
  that listener, through `host.containers.internal` and `169.254.1.2`. This is the same class
  of exposure documented for root Podman's gateway address. It confirms `isolated` must not
  count as isolation until the host is blocked and that block is tested on the deployment
  host.
- The pac role now asserts `pac_sandbox_network` is `none`, or `isolated` together with
  `pac_sandbox_network_accept_host_exposure: true`. Before, the documented "not ready" state
  was not enforced. Checked with a local Ansible 2.14 render of the assert in three cases:
  `none` passes, `isolated` fails with the message, and `isolated` with the acceptance flag
  passes.

**Rollback:** deploy the previous revision. The mask and the assert are removed with it;
nothing is migrated.

**Replay:** no workflow or activity interface changed.

**Still open for Phase 1** (deployment-dependent):

- Nothing in the accepted scope. Per-host mount and offline checks, and a Claude Stage 3 run,
  are rollout gates (exit checklist above).

### Phase 1 closeout, part 2, and Phase 2 prerequisites, 2026-11-28

Done after the owner's review of the gate. None of it depends on the account layout.

1. **Every inherited mount, not only `/run/secrets`.**
   - A `mounts.conf` entry can name any destination, and a mask can only cover a path known
     in advance. So the check container's first process (`src/pac/sandbox_guard.sh`) now
     reads its own mount table, and refuses to run the check (exit 126, "refused to run the
     check") unless every mount matches PAC's expectation by destination, filesystem type,
     source root, options and private propagation.
   - The guard uses shell builtins only, and runs as `--entrypoint /bin/sh`, so no image
     entrypoint and nothing on `PATH` runs first.
   - The checkout is now mounted `nosuid,nodev`.
   - `sandbox.environment` may not set dynamic-loader or shell-startup variables, and
     `podman_args` is an allowlist (`--userns=keep-id` only), and the launcher states the
     container's IPC, PID, UTS and cgroup namespaces itself.
   - Real-container tests: an extra volume, a checkout from another source, a checkout
     without `nosuid,nodev`, and an `rslave` checkout each stop the check before it runs.
   - The host script now reads a `default_mounts_file` override, and warns that any entry
     outside `/run/secrets` makes every check fail closed.
   - **Not yet seen under root Podman with SELinux** (criterion above).
2. **Acknowledged exposure, kept apart from isolation, in PAC itself.**
   - `Sandbox.from_routes` refuses any network but `none` unless `routes.yaml` has
     `host_exposure_acknowledged: true`, which the deployer renders from
     `pac_sandbox_network_accept_host_exposure`.
   - The sandbox worker logs either "no network (isolated)" or "NOT isolated … exposure
     acknowledged".
3. **Configuration in history: an explicit non-secret schema; credentials by reference.**
   - `routes.yaml` `environment` is copied into every run's parameters. It now accepts only
     the settings in `config.ENVIRONMENT_SCHEMA` (paths, a path list, a locale, a flag) and
     refuses anything else.
   - A credential can be configured only as a `CredentialRef`: a Podman secret name and the
     variable it becomes. Podman resolves it at container start (`Sandbox.secret_args`), so
     PAC never reads it, and it never enters a run's parameters.
   - Targets that would change a login's billing mode are refused.
   - Authorization: the secret name must be the login's own (`pac-account-<cli>-<account>`).
     Only apps on the credential's `apps` list may receive it, and only attempt and login
     containers; checks never (`Routes.credentials_for`).
   - Tested with a real Podman secret. Not yet used by attempts. The value is readable inside
     the container that receives it: an acknowledged exposure.
   - This covers configuration, not content: work-item text and agent or check output reach
     history as written.
4. **Egress destination enforcement for the future per-attempt proxy** (`pac.egress`, 39
   tests on real loopback sockets, including the fail-closed cases: missing or uninspectable
   server names, malformed and oversized requests, timeouts, slow DNS and the connection
   limit). Squid is to be evaluated on the VM before PAC commits to maintaining its own. It allows allowlisted names on 443 only, resolves once,
   requires global addresses that aren't the host's, connects only to the vetted address, and
   requires a matching TLS server name. It does not decrypt, and claims nothing about what is
   inside TLS.
5. **The Temporal authorization matrix** (`tools/temporal-authz-matrix.py`, against the pinned
   1.32.1 image). Results and the deployment options are in
   [phase2-runtime-evaluation.md](phase2-runtime-evaluation.md#temporal-authentication-and-authorization).
   No authorization option is chosen.

**Replay:** no workflow or activity signature changed.

**Rollback:** deploy the previous revision.

## Phase 2 Isolate attempts and enforce review permissions

### Runtime evaluation gate result, 2026-11-28 (decided provisionally: Podman)

The full record is in [phase2-runtime-evaluation.md](phase2-runtime-evaluation.md):
- the pinned release, with checksums;
- reproducible commands and their results;
- the comparison, with an evidence level for each cell;
- the authentication matrix for each CLI and mode;
- the proposed design and the implementation sequence.

In short:

- **Candidate.** OpenShell **v0.1.10** (`ai-openshell/openshell`, 2026-11-24). It did not
  start a sandbox with rootless Podman on RHEL 9.6 with SELinux. Twice it left the host's
  Podman unresponsive until `podman.service` was stopped, and once it left a container,
  volumes and a network behind after a failed create. Its Podman support is documented for
  rootless workstation use. Bind mounts of PAC's checkout are denied under enforcement.
- **Credentials.** The shipped profiles broker only a Claude **API key**, and nothing for
  agy's personal login. For Codex ChatGPT the only path is an upstream example that writes
  a placeholder `auth.json`. So brokering would not cover the subscription modes PAC must
  keep.
- **Decision** (owner review): the Podman launcher is the provisional Phase 2 runtime and
  the one mechanism for checks and attempts. OpenShell is **not selected on current
  evidence**, which is not a finding that it is incompatible: its isolation was never
  observed here. The evidence that would reopen the decision is listed there. Further
  runtime experiments use a disposable VM.
- **Tightened design** (proposed): Temporal authorization on top of mTLS, with a
  reproducible matrix against the pinned 1.32.1 server and the deployment options with their
  costs. Option C is recommended, with namespace-wide `write` for trusted components as a
  *proposed* tradeoff, not an accepted exposure. It is rolled out in two steps only after
  attempts leave the pool workers, and its residual trusted-worker risk is stated. No custom
  build or namespace-wide `write` is approved; secret-exposure prevention in layers, with output
  scanning only as fail-closed defense in depth; expected inherited and credential mounts
  for each container kind; strict use of *proven isolation*, *tested locally* and
  *acknowledged exposure*; a conservative network policy (attempts reach only their
  provider, through an allowlisting proxy on an internal network).
- **Not done.** No Claude, Codex or agy login was exercised: no real login was available,
  and the live login data was not touched. Every per-CLI authentication claim is marked
  documented or unverified there.

### Evaluate the execution runtime before extending the custom sandbox

Evaluate NVIDIA OpenShell as the sole external runtime candidate before implementing
Phase 2, using the existing Podman launcher as the baseline. This is an evaluation gate,
not a decision to install OpenShell. Keep
Temporal as the coordinator and PAC as the owner of routing, independent review and
publishing policy; a selected runtime supplies execution isolation and credential access.
The existing Phase 1 deployment and publication gates still apply.

OpenShell is a candidate because it attaches explicitly selected credential providers to
a sandbox and supplies eligible credentials as placeholders, resolving them in a proxy
only for authorized requests. That could avoid exposing raw credentials to agent code
for supported integrations. It must be verified for our actual CLI login flows, rather
than assumed to work for every credential file or protocol.
[OpenShell providers and credential injection](https://docs.nvidia.com/openshell/how-it-works/providers/overview)

Evaluate a pinned release with disposable repositories and dummy credentials:

| Requirement | Evidence required before selecting a runtime |
|---|---|
| CLI compatibility | Claude, Codex and Antigravity start, resume and use their required account login/OAuth flows; refresh and expiration behave correctly |
| Account and attempt isolation | Concurrent attempts receive only explicitly authorized providers or login mounts; another account's credentials and another run's files remain inaccessible |
| Credential protection | For brokered credentials, raw values are absent from the agent's environment, files and output; requests to unauthorized destinations fail. Document any flow that still requires readable credentials |
| Reviewer permissions | Source writes fail at the filesystem boundary for reviewers and scouts, with separate writable scratch |
| Network boundaries | Agent-controlled commands cannot reach Temporal, tracker/publisher administration, host services or runtime management sockets; approved provider/dependency access works |
| Temporal lifecycle | Activity cancellation, timeout and worker failure stop descendants and clean resources; retries cannot leave duplicate active attempts |
| Resource controls | CPU, memory, process, scratch and checkout limits work on the target host; capacity and quota failover retain their current behavior |
| Secret lifecycle | Prove how OpenBao supplies or rotates provider credentials, how access is revoked, and which component owns refresh tokens; record any additional secret copies and access rights |
| Operations | Validate deployment, upgrades, audit output, trusted components and rollback on the actual host; compare ongoing operational work with the Podman implementation |

Record the comparison, test evidence, unsupported flows and selected approach in this
plan before further custom sandbox development. If selecting OpenShell, specify how
Phase 1 checks and Phase 2 attempts share the runtime, or document why a temporary split
is needed and how it ends. If retaining Podman, record which requirements make it the
better fit and the remaining implementation work. Prefer brokered credential use where
supported; selected-account file mounts remain an explicit compatibility fallback.

### Login once per account, reuse across OpenShell attempts (proposed)

Product requirement: the operator authenticates once per CLI/account in a trusted setup
session, then subsequent authorized OpenShell attempts use that identity without another
browser prompt until renewal or reauthorization is required. This is not one universal
login for three vendors, and it does not promise an indefinitely valid session.

Today `pac-stack login <cli>` starts a disposable container with the entire persistent
`agent-home` mounted; every pool uses that home. Replace this with an account-selecting
setup flow (for example, `pac-stack login <cli> --account <name>`, proposed syntax), backed
by the vendor's native login. Do not create a new identity provider or browser login UI.
Show account identity, authentication mode, readiness and reauthorization instructions,
never tokens. Keep this setup session separate from repository execution, with no checkout
or repository-controlled hooks/configuration loaded.

| CLI | Documented mechanism | PAC decision / validation needed |
|---|---|---|
| Claude | Separate `CLAUDE_CONFIG_DIR` values isolate account configurations; `claude setup-token` supplies a subscription OAuth token for noninteractive use | Preserve subscription identity if that is the chosen mode. Test a dedicated OpenShell profile for that token and required endpoints; the stock Anthropic API-key profile is not proof of subscription support. A native account store is a compatibility fallback, not secretless operation |
| Codex | Login can use device authentication and a file-backed cache under the account's `CODEX_HOME` | PAC currently forces ChatGPT login in `agent.argv`; Fullsend's custom API provider is not a drop-in replacement. Prove the chosen account-auth adapter or explicitly choose API billing before changing that behavior |
| Antigravity (`agy`) | Native login uses an OS keyring and supports a remote SSH browser flow; enterprise/headless ADC is separately documented | Test persistence with a dedicated account keyring in the target Linux/container environment. Never mount the host's general keyring or D-Bus socket. ADC is an explicit alternative with its own project/entitlements, not an assumed conversion of personal login |

Sources: [Claude authentication](https://code.claude.com/docs/en/authentication),
[Codex authentication](https://learn.chatgpt.com/docs/auth),
[Antigravity authentication](https://antigravity.google/docs/install?tab=cli).

**Preferred delivery:** keep the canonical account credentials in trusted storage outside
attempts. Attach only the selected account's OpenShell provider to each attempt, with
endpoint and executable restrictions. OpenShell supports placeholders and gateway-managed
refresh for configured provider profiles; this does not establish support for proprietary
CLI subscription flows. Its stock Anthropic profile explicitly expects a Console API key.
Prove refresh and CLI compatibility before claiming that raw login credentials stay outside
the sandbox. Keep refresh secrets out of Temporal inputs and provider configuration in Git
free of secret values. [OpenShell provider contracts](https://docs.nvidia.com/openshell/how-it-works/providers/overview)

**Compatibility fallback:** where native credential storage is required, expose only the
selected account's necessary auth material through an isolated adapter, with attempt-local
configuration and scratch. This makes those credentials readable to the attempt; clearly
show that weaker mode and restrict it to the supported trust model. Never copy an entire
personal home into a sandbox or automatically switch from subscription to API billing.
If an adapter cannot safely support a CLI, hold that route as unsupported/needs-login.

**Refresh is stateful, not a one-time copy.** Codex's account-auth automation guidance
requires trusted private infrastructure, persistence of the refreshed `auth.json`, and one
serialized job stream per cache; it explicitly excludes public/open-source repositories.
Do not apply that cache-sharing recipe to PAC's untrusted/public repository jobs. For an
eligible private route, serialize the entire use of a cache across all pools for that
account, preserve native refresh writes atomically, and never restore an old seed over
new credentials. Other CLI adapters need their own refresh/concurrency evidence. Brokered
concurrency is a separate capability to prove, not a reason to fan out refresh tokens.
[Codex account-auth automation constraints](https://learn.chatgpt.com/docs/auth/ci-cd-auth)

Acceptance evidence before enabling reusable logins:

- Authenticate account A once; destroy the setup session; start two fresh attempt sandboxes
  sequentially and confirm A is reused without another login. Repeat after host restart.
- Run account B independently; neither account can read/use the other's credentials, and
  reviewer selection still excludes the implementer's identity across pools.
- Exercise expiration, native refresh, concurrent requests and a crash during credential
  persistence. Confirm the newest valid state survives and stale writers cannot overwrite it.
- Revoke/logout A, deny new admission, and apply a documented policy to existing attempts;
  distinguish local deletion from upstream revocation and access-token expiry.
- For brokered mode, sentinel secrets never appear inside the sandbox or in histories,
  logs or artifacts. For file/keyring mode, test and document the permitted exposure.
- Validate Claude subscription, Codex ChatGPT and agy personal/enterprise modes separately.
  No claim of support based solely on an API-key example or another CLI's success.

### Attempt isolation requirements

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
checkout and scratch directory into an attempt. Authorize only the selected account's
credential providers, or mount only its login storage where the CLI requires files, and
prevent access to other accounts. Use read-only source mounts for reviewers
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

### Phase 3 status, 2026-12-05

Implemented on branch `phase3-repos-diagnostics` (from `main`), awaiting review:
`pac.repos` and `python -m pac.cli repos validate | status | config`. Usage, results, exit
codes, thresholds, timeouts and the JSON schema (`pac.repos/1`) are in
[operations.md](operations.md#repository-diagnostics). Tests: `tests/pac/test_pac_repos.py`
covers offline operation, authentication failure, missing and stale mirrors, insufficient
routes, secret redaction and provenance, and checks that the forge receives only GET.

| Criterion | State |
|---|---|
| One or all repositories; human output; JSON with a schema version | done (T) |
| Invalid, degraded and unknown kept distinct; exit codes, freshness and timeouts documented | done (T) |
| One unavailable service does not stop the other repositories' reports | done (T) |
| No independent reviewer account detected | done (T): per implementer account, as the workflow excludes it |
| No installs, pushes, tracker edits or protection changes | done (T): forge requests are GET only; the mirror is read with `git --git-dir` |
| Tests: offline, auth failure, missing/stale mirror, insufficient routes, redaction | done (T) |

Review of `a8e3559`, 2026-12-06: five changes requested, all addressed with tests:
- cross-origin redirects are refused, so the token is never sent off the forge;
- a malformed setting is reported on its own repository, which no longer stops the report;
- branch protection and push access are reported only from fields the forge returned,
  including `enable_status_check`;
- repository names, mapping keys and the unknown-app error are redacted;
- `--timeout` is a wall-clock limit that includes reading the response body.

Review of `edf5529`, 2026-12-06: three changes requested, all addressed with tests:
- `ci_observed` checks the forge's raw answers; `none_observed` only for an actual empty list;
- a repository `pac.yaml` that is not valid UTF-8 is that repository's invalid contract;
- at the forge deadline, the request's connections are shut down at any stage (connect,
  headers, redirect, body), and its thread is given a second to end.

Review of `501d24e`, 2026-12-07: connection setup was outside cancellation. It is now
covered:
- **name lookup:** waited for on its own thread and abandoned at the deadline, holding no
  socket (documented as the one exception);
- **TCP connect and TLS handshake:** non-blocking, with each socket registered before it
  connects;
- **after any request:** every connection it opened is closed.

Tests cover a stalled name lookup, a stalled TCP connect, a stalled TLS handshake, a
completed HTTPS request, and the refusal of an untrusted certificate.

Open limitations:
- Not yet run against a live Gitea, Temporal or deployment host. The forge fields read
  (`permissions`, `protected`, `status_check_contexts`, `user_can_push`) are the Gitea API
  v1 names, exercised only against a local fake.
- Forge access is checked with the publisher's credentials, the only ones the control
  worker holds. The reader account that `pac-repo-sync` uses is not probed; a failing
  mirror sync shows up as a stale mirror.
- The tracker is not probed.
- `ci_observed` looks at one pull request, the most recently updated.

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

### Follow-up product review, 2026-11-28

The following are PAC proposals informed by Fullsend, not features already implemented
here. Keep Temporal, OpenProject, Gitea and Ansible; no Fullsend dependency is proposed.

| Fullsend idea | Suggested PAC improvement | Placement |
|---|---|---|
| Declarative enrollment, effective settings and drift/status | Extend planned `repos status` with desired/applied configuration revisions, schema compatibility and actionable states such as ready, needs-login, draining, incompatible and unknown | Phases 3–4; complements existing provenance work |
| Validate before changing managed installations; preview changes | Make the standard Git/Ansible route workflow validate its complete proposed inventory and show affected accounts, routes and repositories before applying; invalid selectors must not partially mutate configuration | Route lifecycle work; reuse Ansible preview rather than adding a PAC apply engine |
| Several credential-delivery levels, chosen by need | Prefer prefetched inputs and control-side publication when agents need no service credential; then OpenShell providers; use a narrow host service only for operations providers cannot express, and readable auth files only as an explicit fallback | Phase 2; PAC already keeps publishing in the control worker |
| Runner-controlled inference routes and credential refresh | Keep endpoint/profile selection outside repository control, report authentication mode and billing identity, and fail closed instead of falling back to a broader credential | Phase 2 account onboarding |
| Incremental adoption with evidence | Offer an initial plan/review-only repository mode before implementation and owner-authorized repair; measure useful findings, accepted work, rework, CI failures and operator intervention before expanding permissions | Phase 3 readiness and Phase 5 rollout; human merging remains mandatory |

Fullsend's repository guide provides the enrollment, preview and compatibility patterns;
PAC should adapt them through its existing inventory and diagnostics.
[Repository management](https://fullsend.sh/docs/guides/getting-started/repo-management)
Its architecture describes credential-delivery tiers and keeps endpoint selection under
runner control. Apply that principle without moving PAC's publisher into agent sandboxes.
[Architecture](https://fullsend.sh/docs/architecture)
Its adoption guide starts with advisory work and expands with team confidence; PAC should
make permissions explicit and reversible rather than infer consent from successful runs.
[Incremental adoption](https://fullsend.sh/docs/guides/user/adoption)

Fullsend's Codex integration uses a custom model provider and a runner-controlled credential
handoff for API/gateway routes. That is useful design evidence for OpenShell integration,
but it does not demonstrate reuse of PAC's forced ChatGPT login. Keep subscription and
API/gateway authentication as separate compatibility cases.
[Fullsend Codex runtime](https://fullsend.sh/docs/runtimes/codex)

Fullsend's [repository management guide](https://fullsend.sh/docs/guides/getting-started/repo-management)
provides the inspiration for declarative fleet settings, status, and drift detection. PAC
should adapt the operator-facing status and drift concepts to its existing Ansible and
Temporal architecture, and leave convergence to Ansible. Its
[architecture](https://fullsend.sh/docs/architecture) and
[incremental adoption guide](https://fullsend.sh/docs/guides/user/adoption) provide broader
comparison context; feature parity is not the goal of these phases.
