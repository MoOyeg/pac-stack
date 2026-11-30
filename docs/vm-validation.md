# Disposable-VM validation sequence

The condensed, runnable version is [vm-handoff.md](vm-handoff.md).

Validation for the Phase 1 closeout and the Phase 2 prerequisites on branch
`phase1-check-sandbox`. The [2026-11-30 run](vm-validation-results-2026-11-30.md)
stopped at handoff step 3 after 16 failed host mount checks. Retry the rootless suite
and the mount checks from a fresh VM snapshot. Continue to the remaining probes only
after both pass. Each stage names the evidence required to close its acceptance criteria.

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
| 2.4 | the egress proxy candidates (dummy credentials only; discovery mode only here): Squid (peek-and-splice) and `pac.egress`, each in a container on an `--internal` network with a client container; run the cases of `tests/pac/test_pac_egress.py` as black-box checks | record which candidate meets each requirement; keep `pac.egress` only for a requirement Squid fails |
| 2.5 | on the internal network: does `aardvark-dns` answer external names? Can the client reach the VM, `pac-stack`, or another internal network? | no external names; nothing but the proxy reachable |
| 2.6 | dispatch the timeout and cancellation fixture workflows through Temporal | timeout returns 124, Temporal records cancellation, and both containers are gone |
| 2.7 | kill `pac-sandbox` during a Temporal-dispatched check and wait for the worker to restart | the check activity fails with a heartbeat timeout and the restarted worker removes any leftover container |
| 2.8 | reboot during a Temporal-dispatched check, then resume the fixture workflow worker | the check activity fails with a heartbeat timeout and its container is gone |
| 2.9 | after stage 2: `podman ps -a`, `podman network ls`, `podman volume ls`, disk use | no probe containers, networks or volumes remain |

Closes, for the VM:
- the offline network criterion (2.1). Repeat the probe on the deployment host.
- the cleanup behavior (2.6–2.9).
- evidence for choosing the Phase 2 egress proxy (2.4–2.5).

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
| Login validation per mode | the accounts stage, and disposable accounts | Claude `/login` and setup-token, Codex ChatGPT, agy personal; each through the egress proxy (compatibility currently unverified) |
