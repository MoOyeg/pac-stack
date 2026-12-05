# Disposable-VM validation sequence

The Phase 1 handoff, now complete, is [vm-handoff.md](vm-handoff.md). The Phase 2 steps below have no handoff yet.

Validation on a disposable VM. Stage 1, stage 2.1 and 2.6–2.9, and stage 3 closed Phase 1.
The owner signed it off on 2026-12-01 for Codex
([results](vm-validation-results-2026-11-30.md)). What remains here is Phase 2 evidence:
stages 2.4–2.5 (the egress comparison) and 2.10 (attempts under root Podman). Run them from a
fresh VM snapshot of `main`, after stage 1 passes again on that VM. Each stage names the
evidence required to close its acceptance criteria.

## The VM

- **Disposable.** Snapshot it before stage 1, and destroy it at the end.
- **The deployment OS**: Fedora 45, as on the host reported in improvements.md. Root Podman 6.x,
  SELinux enforcing, 8 vCPU, 24 GB RAM, 100 GB disk.
- **No real credentials.** Dummy tracker and forge tokens from the deployer; no vendor login
  until stage 3.
- **Deploy** this branch with `./deploy.sh` and a VM-only inventory, `pac_sandbox_network:
  none` (default) and `enable_tekton: false` until stage 3.
- **Record for every step:** the command, its full output, PASS or FAIL, and the versions
  (`podman version`, `getenforce`, `uname -r`, `rpm -q container-selinux crun netavark`). Keep
  the record under `docs/` as `vm-validation-results-<date>.md`. Test-suite runs keep their
  full log and JUnit XML (`pytest -rA --junitxml=…`), never only the summary line.

Container experiments go here, not on the development workstation. The workstation's Podman
is shared with other services, and its disk is nearly full.

## Stage 1: root Podman and SELinux, mounts (first)

| Step | Command / action | Pass when |
|---|---|---|
| 1.1 | `sudo pac-stack status` | `pac-control-worker`, `pac-sandbox`, an agent worker and `podman.socket` are active |
| 1.2 | copy `tools/validate-sandbox-host.sh` to the VM; `sudo bash validate-sandbox-host.sh </dev/null` | every check PASSes, including the new ones: the guard accepts this host's container mounts; a check's and an agent's `/run/secrets` are empty; `mounts.conf` mounts nothing outside `/run/secrets` |
| 1.3 | only if 1.2 says the guard refused: `sudo podman run --rm --read-only --network none --tmpfs /run/secrets:ro,size=4k --user 2001:2000 -v <a run>/repo:<same>:z,nosuid,nodev <pac_sandbox_image> cat /proc/self/mountinfo` | the extra mount is identified; the guard's table changes in a reviewed commit; 1.2 is repeated |
| 1.4 | add a temporary entry outside `/run/secrets` to root Podman's effective mounts file, then run the dedicated probe in the handoff | the guard returns 126, identifies the test mount, and the check's start marker is absent |
| 1.5 | remove the entry; rerun 1.2 | all PASS again |
| 1.6 | `podman-remote` path: 1.2 runs it already (the worker uses `CONTAINER_HOST`); confirm with `sudo pac-stack logs pac-sandbox` that checks ran through the socket | yes |
| 1.7 | (optional) the same on a FIPS-enabled VM | the guard accepts the FIPS crypto-policy mount |

Closes, for the VM:
- *No host default mounts* (the Phase 1 criterion);
- the mount-guard behavior under root Podman and SELinux.

A run on the deployment host itself is still required to close the criterion as written.

## Stage 2: network boundaries and cleanup

| Step | Command / action | Pass when |
|---|---|---|
| 2.1 | with network `none`, confirm the host can reach a test listener at the VM's non-loopback address, then dispatch the network probe through Temporal | the check sees only loopback and the same listener is unreachable |
| 2.2 | optional connected-network investigation: use `isolated` with the acceptance flag and test the VM listener before host blocking | the documented host reachability reproduces |
| 2.3 | optional connected-network investigation: validate any proposed deployed default-deny policy against an allowed dependency destination, a denied public destination, the host and a reachable off-host private listener | only the allowed dependency endpoint answers; return to `none` for Phase 1 |
| 2.4 | the egress proxy candidates, Squid (peek-and-splice) and `pac.egress`, each on an `--internal` network with a client container. No credential is used. `sudo python3 tools/egress-compare/compare.py --disposable-vm --out results/egress-<date>`; first `--dry-run` to read the plan | `results.md` records PASS, FAIL or INCONCLUSIVE for each candidate in all 41 cases: 12 positive controls (C1–C12) and 29 requirement cases (R1–R13, R13 being rebinding through the DNS fixture). Run it once without and once with `--host-block`. Every control passes for both candidates, or the run is repeated. The report leaves the proxy decision open while Squid's DNS address validation (rebinding) is unresolved |
| 2.5 | the same run's R11–R12 cases, each gated by a control that shows the target answers: does `aardvark-dns` answer external names on the internal network (C4: it answers an internal one)? Can the client reach the VM, `host.containers.internal`, the network's gateway address or the bridge's IPv6 link-local address (C11, C12: the host listener answers there), the metadata address, another attempt's network or its proxy (C3, C6–C8: each is up)? | no external names. With `--host-block`, nothing but the attempt's own proxy is reachable (a TCP reset counts as reachable), and the report shows the block applied, its drop counters and its removal. Without it, the three host routes answer: that is the exposure the block closes. `results.md` lists no leftovers |
| 2.6 | dispatch the timeout and cancellation fixture workflows through Temporal | timeout returns 124, Temporal records cancellation, and both containers are gone |
| 2.7 | kill `pac-sandbox` during a Temporal-dispatched check and wait for the worker to restart | the check activity fails with a heartbeat timeout and the restarted worker removes any leftover container |
| 2.8 | reboot during a Temporal-dispatched check, then resume the fixture workflow worker | the check activity fails with a heartbeat timeout and its container is gone |
| 2.9 | after stage 2: `podman ps -a`, `podman network ls`, `podman volume ls`, disk use | no probe containers, networks or volumes remain |
| 2.10 | the attempt launcher under root Podman, after a deploy of the tested revision: `sudo PAC_DEPLOYED_ROUTES=/etc/pac-stack/pac/routes.yaml .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt.py tests/pac/test_pac_attempt_integration.py tests/pac/test_pac_attempt_deployed.py tests/pac/test_pac_sandbox_integration.py --junitxml=…`, with the test image pulled (`PAC_SANDBOX_TEST_IMAGE`, default `fedora:44`) | all pass with SELinux enforcing, **none skipped** in `test_pac_attempt_deployed.py`: in the deployed shape (2001:2000, `pac-agents.slice`, the agent image, run directories as deployed) an implementer writes, and a reviewer's write is refused by the kernel for Codex (`container_engine_t`) and Claude (`container_t`) alike. Root Podman's attempt mounts pass the guard, and a read-only role on a writable checkout fails closed. A checkout the control worker does not own is never mounted. Attempts running at once see neither each other's checkout nor scratch. Timeout, cancellation and an earlier try's leftover leave no container |
| 2.11 | deploy the attempt host block, run `sudo /usr/bin/python3 -I /usr/local/libexec/pac-stack/hostblock.py check`, and repeat the check after reboot. Repeat 2.10 with the host block deployed | the kernel lists the required policy for `pac-at-*` bridges after deployment and after reboot. The deployed launcher checks it before starting a container |
| 2.12 | as root, with the host block deployed: `sudo PAC_EGRESS_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_egress_integration.py` (pulls nothing; uses the deployed pac image) | from the attempt, the allowlisted name works through its proxy; a name off the list, a direct connection, the host's link-local address on the bridge and `host.containers.internal` fail, and the host listener logs nothing; UDP and TCP DNS get no answer from any resolver; no network, proxy or attempt container remains |
| 2.13 | deploy with defaults; with `pac_attempt_egress: true` and an allowlist for claude `example.com`, then 2.12 with `PAC_DEPLOYED_ROUTES=/etc/pac-stack/pac/routes.yaml`; defaults again. Then `sudo PAC_EGRESS_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_reap_integration.py` (restarts `pac-sandbox`, about 3 minutes) | off: no `attempt_egress`, no outbound network. On: the network is not internal, `isolate=strict`, labelled; the attempt passes on the deployed settings. Off again: unit and network gone. The restart removes only abandoned attempt resources and keeps a live attempt's, a young path and anything not PAC's |
| 2.14 | deploy with `pac_attempt_launcher: true` and `pac_attempt_launcher_image` set to the stand-in CLI (`tests/pac/fixtures/standin-cli`, built on the VM), then `sudo PAC_LAUNCHER_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_launcher_integration.py --junitxml=…` (kills the launcher and restarts `pac-sandbox`, about 3 minutes) | the pool's agent worker runs an attempt in its own container; another pool's worker, the host and a plain container are refused by cgroup and read the refusal cleanly; bad requests are refused; a caller's disconnect removes its attempt; a killed launcher is restarted and reaps its orphan before serving; a sandbox restart keeps the launcher's attempts |
| 2.15 | as 2.14, at a revision where `run_agent` calls the launcher; the same test file includes the Attempt workflow cases (started in `pac-control-worker`, through Temporal) | an Attempt workflow on the pool's route returns `ok`; its log is the stand-in's, written to the run's `logs/`; the launcher's journal names the attempt's container, which is gone afterwards. With the launcher stopped, the workflow ends in `error` with `attempt launcher lost`, having tried only that route |

Closes, for the VM:
- the offline network criterion (2.1). Repeat the probe on the deployment host.
- the cleanup behavior (2.6–2.9).
- evidence for choosing the Phase 2 egress proxy (2.4–2.5);
- the attempt mounts and lifecycle under root Podman (2.10), one prerequisite for running
  `run_agent` through `pac.attempt`. Codex's own bubblewrap sandbox inside an attempt
  container (no capabilities, `no-new-privileges`, `container_engine_t`) is not covered here:
  it needs the agent image and a Codex login, so it waits for the account stage.

## Stage 3: a complete work-item run (once authentication is available)

Needs disposable vendor accounts, one per mode to be validated (the owner's call), and a test
project in OpenProject and Gitea on the VM. Tekton is optional.

| Step | Action | Pass when |
|---|---|---|
| 3.1 | `sudo pac-stack login <cli>` for each disposable account (today's shared-home login: no migration yet) | each CLI reports signed in |
| 3.2 | file an item with Scope and Checks; tick it | claim, implement, review on another account, scope check, checks in the sandbox, a PR in Gitea, and a report on the item |
| 3.3 | an item whose implementer changes a path outside Scope | checks don't run; it goes back to the implementer |
| 3.4 | an item whose check needs the network | the check fails (network `none`); the report says why |
| 3.5 | restart the control worker and the agent worker mid-run | the run resumes; no duplicate attempt or PR |
| 3.6 | sign the accounts out; delete the VM | — |

Closes: *a full work-item run with signed-in CLIs* (Phase 1).

It does not close any Phase 2 login criterion: those need per-account storage, which is
blocked on the account layout.

## Later stages, each behind its own blocker

| Stage | Blocked by | Content |
|---|---|---|
| Temporal matrix rerun with the revised harness (evidence only) | the VM ([vm-handoff.md](vm-handoff.md#pending-vm-task-outside-this-sequence)) | its result makes the provisional cells final; it does not decide authorization |
| Temporal access control | **the authorization decision**, and attempts running in their own containers | the chosen option on the VM (B, then C, if C is chosen), each step its own deployment; check that no container running agent or repository commands holds a Temporal certificate or token; the matrix harness (current version: its `DEADLINE_EXCEEDED` handling changed after the recorded run) against the VM's server; rejection tests; an upgrade with and without `--allow-no-auth` |
| Accounts | **the account details**, then the VM | the migration dry run, copy and rollback rehearsal; `pac-stack login --account`; credential references delivered to attempts |
| Login validation per mode | the accounts stage, and disposable accounts | Claude `/login` and setup-token, Codex ChatGPT; each through the egress proxy (compatibility currently unverified) |

agy personal login is **deferred from Phase 2** (owner decision, 2026-12-05) and is not among
its validation criteria. See [phase2-runtime-evaluation.md](phase2-runtime-evaluation.md#decisions-still-open).
