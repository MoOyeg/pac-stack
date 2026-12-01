# Phase 1 disposable VM results, 2026-11-30

**VM validation passed for steps 0–6. Stage 3 sign-off is pending.** The final suite run
had two skips (Playwright is not installed, and this host has no `mounts.conf` secrets to
mask). Stage 3 ran with Tekton disabled, so no pull request was checked by CI.

Revision tested was `49ec761` plus the uncommitted Phase 1 handoff changes, including
`tools/validate-sandbox-temporal.py`. The operator verified the bundle and patch checksums.
The VM ran Fedora 45, Podman 6.1.3 and crun 1.29.1 with SELinux enforcing.

| Handoff step | Result |
|---|---|
| 0–1, platform and deploy | Deployed on the second try with the deployer reaching the VM through `host.containers.internal`. The control, sandbox and two agent workers and Podman socket were active. |
| 2, rootless suite | 366 passed, 3 failed, 2 skipped. The legacy Git ownership test failed on Git 2.56.1. The mount-options case and one Temporal route-dispatch RPC timeout passed when rerun with pytest temporary storage under the home directory. |
| 3, host mounts | 16 failed checks. The first mount refusal was the read-only `/crun/.empty-directory` mount on `/proc/acpi`. The diagnostic mount table also showed null masks from the container's `/dev` tmpfs. |
| 4–6, injected mount, offline networking and cleanup | Pending. The operator stopped at step 3. |

Rerun the rootless suite and handoff step 3 with the revised guard and Git ownership
check. If step 3 passes, continue through steps 4–6 on the disposable VM and export the evidence.

For any legacy runs exposed to the earlier adoption code, restart items from a trusted
checkout before resuming them. Review any branches already published by those runs.
The new adoption path prevents future partial publication of the sidecar. Existing
sidecars lack a record of whether adoption completed under the old code.

The local evidence archive is `results/pac-vm-evidence-20261130T142449Z.tgz`.
Its SHA-256 is `c3f09764b1e907e1abca487b50f904500240210800f74e83a26b30e6654fc5df`.

## Rerun at `a47198d`

The rerun tested commit `a47198d` on the same VM. The bundle's SHA-256 was
`b6b52d8fb2110872e0b526006eef15ae36a31ba8d11995b85ef11617e7daf4c2` on both machines.
The VM ran Git 2.56.1. The run started at 01:05 UTC on 2026-12-01 by the VM's clock.

| Handoff step | Result |
|---|---|
| 0–1, platform and deploy | Pass. `failed=0`, `changed=0`. The deployed images already carried this code. The control and sandbox workers ran the same `sandbox_guard.sh` and `forge.py` as the checkout. The control worker, the sandbox worker, both agent workers and `podman.socket` were active. |
| 2, rootless suite | Pass. 376 passed, 0 failed, 2 skipped: Playwright is not installed, and this host's `mounts.conf` has nothing in `/run/secrets` to mask. The Git ownership test now passes on Git 2.56.1. |
| 3, host mounts | Pass, 46/46 checks. These include "the mount guard accepts this host's container mounts" and "/run/secrets is empty" for a check and for an agent. |
| 4, injected `mounts.conf` entry | Pass. The check exited 126: `unexpected mount at /etc/pki/pac-vm-test`. No container remained. `/etc/containers/mounts.conf` was absent again afterwards, and the baseline rerun passed 46/46. |
| 5, network `none` | Pass. The host reached its own listener on `192.168.4.91:18480` (HTTP 200). The check saw only loopback and got "Network is unreachable". |
| 6, timeout | Pass. The check exited 124 after 15 s, and no container remained. |
| 6, cancellation | Pass. The workflow was canceled. The check's container was gone about 22 s later, within the 60 s window. |
| 6, worker killed | Pass. The workflow ended with an activity heartbeat timeout. The restarted worker logged "removed 1 leftover container(s)". |
| 6, reboot mid-check | Pass. The workflow ended with an activity heartbeat timeout, and no container, volume or extra network remained. libvirt turned the guest's `systemctl reboot` into a power-off (`reason=shutdown` in the QEMU log, although `on_reboot` is `restart`). The domain was started again with `virsh start`, so the check was interrupted by a full power cycle. |
| 7–8, connected-network investigation and Squid | Not run. They are optional or Phase 2 evidence, not Phase 1 criteria. |

The evidence archive is `results/pac-vm-evidence-20261201T012949Z.tgz`. Its SHA-256 is
`f0b644d4d57c020f66357be4702416aab9ae77e1e71cd03f5a354a42533d6eb2`, and it matched on
both machines.

Still open for Phase 1:
- **The deployment host**: the `tools/validate-sandbox-host.sh` baseline and the offline network
  probe.
- **Stage 3, a full work-item run**: this needs subscription logins. PAC forces Codex onto a
  ChatGPT login (`forced_login_method="chatgpt"`), and the Claude route needs a subscription
  `/login`. The only vendor credential available, an OpenAI API key, cannot drive either
  route without changing PAC's authentication mode.

## Stage 3 attempt at `a35aac0`

Codex was signed in on the VM with a ChatGPT device-code login. A second route, `codex/b`, was
added to the inventory as the reviewer. The fixture repository `pac/example-app` held
`textkit.slug` and its tests at `db2da8a`. Four items were filed (OpenProject #38–#41,
EX-1 to EX-4), and only EX-1 was ticked.

1. **Codex login on a fresh deployment.** `pac-stack login codex` fails with "CODEX_HOME
   points to /home/agent/.codex, but that path does not exist". The deployer creates
   `agent-home` but not `.codex` inside it. The directory was created by hand (owner
   2001:2000, mode 0700) before the login.
2. **A route added to an existing deployment never became eligible.** The control worker
   synced the router's inventory only when the router had none. The review stage was
   refused with "codex/b/default: not in the current configuration (historical state only)".
   This is fixed in `a35aac0`, which syncs at every control-worker start and has a
   regression test. After that deploy, the worker logged "router inventory synced: 3 routes".
3. **Codex cannot run in the agent containers.** Codex 0.172.0 runs its `read-only` and
   `workspace-write` sandboxes through bubblewrap. The agent image has no `bwrap`, so the
   implementer could neither run a command nor write a file, and the reviewer could not read
   one. EX-1 is blocked with `RECOVERY_GATED`. A probe image with `bubblewrap` added
   failed under the default `container_t` label: "Can't mount devpts on /dev/pts:
   Permission denied". It worked with `label=disable`, and with `label=type:container_engine_t`,
   which keeps MCS separation. In both cases a write inside the read-only sandbox was refused.

The run's stages ran: claim, prepare, an implementation that changed nothing, verify (the
scope check, plus the sandboxed check run on the unchanged tree), review on `codex/b`, and
the owner decision. The agents could not do any work, so this does not satisfy 3.2.

4. **A published pull request held its item forever without CI.** `_ci_reconcile` skipped
   apps without a CI status, so a closed or merged pull request's record stayed "open" and
   Intake kept skipping the item. This is fixed in `79d0200`, which has a regression test.

## Stage 3 results at `79d0200`

`e6e524f` put bubblewrap in the agent image and the `container_engine_t` label on the agent
workers, and the deployer now creates `agent-home/.codex`. Each agent worker ran under its
own MCS categories. The host script still passed 46/46, and the checks stayed `container_t`.

| Step | Result |
|---|---|
| 3.1 sign in | Pass, Codex only. "Logged in using ChatGPT" from a device-code login. No Claude login was made. |
| 3.2 a whole item (EX-1) | Pass, without CI because Tekton is off. `codex/a` implemented and the check ran in `pac-sandbox-01a22fa1-886d-implement-0`. The review on `codex/b` was GO, with 4 of 4 criteria met. `pac-publisher` opened PR #1, which changes only the two in-scope files, and the item moved to In review / `REVIEW_READY`. |
| 3.3 a change outside Scope (EX-2) | **Not exercised by an agent.** The criteria required a `README.md` change outside the Scope. Over four implement or revise rounds, including a Next step that named the README change, Codex declined, citing the allowed-path list. The reviewer flagged EC-3 as NOT_MET each round, and after 3 reviews the run blocked for an owner decision. The mechanical scope check still has only the workflow-test evidence. An owner ruling telling the agent to edit README anyway was not sent. |
| 3.4 a check that needs the network (EX-3) | Pass. The unit tests passed in the sandbox. The network check failed with `socket.gaierror`, which the report quotes. After three rounds the run blocked for an owner decision. |
| 3.5 restarts mid-run (EX-4) | Pass, with a caveat. Restarting `pac-control-worker` and `pac-agent-codex-a-default` during implement kept the same run (`01a22fb2`). The killed attempt ended with "activity Heartbeat timeout", and the run went to an owner decision instead of retrying itself. The router also cooled `codex/a` for 15 minutes, as if the provider had failed. After `signal retry`, the attempt ran when the cooldown ended, the review was GO, and the run finished with a single PR (#3). There was no duplicate attempt and no second PR. |

Evidence: `results/pac-vm-evidence-stage3-20261201T040916Z.tgz`, SHA-256
`7c2a3253859dcbff64b2efe4cab96ae9017623173b38271c516442e8d49a957b`, matched on both machines.

## Stage 3 follow-up at `d8c9aaf`

| Step | Result |
|---|---|
| 3.3 a change outside Scope (EX-5) | Pass, with a VM-only fixture implementer. A quadlet drop-in put `codex/a` on a derived image whose `codex` wrapper, for EX-5's implementer only, wrote the two in-scope files and also added a line to `README.md`. Every other call went to the real Codex. The wrapper is `results/stage3-3.3-codex-fixture.sh` in the archive. Verify reported "outside scope: README.md" and "checks not run: the change must be within Scope first". The item went back to the implementer twice (revise-1, revise-2), and every verify refused. No review ran, no check container started and no pull request was opened. After three rounds the run blocked for an owner decision. The drop-in and the image were removed afterwards. |
| 3.5 classification | This is recovery with operator intervention. Since `4dec49a`, a heartbeat timeout (a lost agent worker) leaves the route's health unchanged. The attempt still ends in error and waits for an operator retry, until PAC can establish that the interrupted attempt has stopped. A real CLI failure still cools the route. |
| 3.6 sign out | Done. `codex logout` printed "Successfully logged out", `codex login status` printed "Not logged in", and `agent-home/.codex/auth.json` is gone. The VM itself is not yet destroyed. |

Found and fixed during the follow-up:
- `4dec49a` imported Temporal's `TimeoutError`, which shadowed the builtin `TimeoutError` that
  the attempt's timed waits catch. An attempt waiting for a cooling route failed when its
  wait expired. EX-5 hit this when `codex/a`'s cooldown ended. It is fixed in `d8c9aaf`. The
  existing dispatch tests catch it, and I had not run the full file before committing.
- `33de176` limits `container_engine_t` to Codex pools. On the VM, the Codex pools ran as
  `container_engine_t` and `claude/a` as `container_t`. The checks are unchanged.

A test flake predates these changes. The first two tests in `test_pac_route_dispatch.py`
sometimes fail with a router-query `RPCError: Timeout expired`: 3 of 25 runs at both
`9428575` and `d8c9aaf`.

Final evidence: `results/pac-vm-evidence-stage3-final-20261201T053222Z.tgz`, SHA-256
`1811f655ac289544c7ba41b2899b38f2d1a215cbe3adc2c9cafce3d8e239991c`, matched on both machines.

`4b297fd`, after this run: a lost agent worker also holds the attempt for the operator. It
no longer starts the next queued route, because the interrupted CLI may still be running in
the checkout. Neither route cools. A test covers this with two eligible routes and a real
2-second heartbeat timeout. It was not rerun on the VM, where Codex is now signed out.

Review recommendation (2026-12-01), pending the owner's confirmation:
- make Phase 1 Codex-only if Codex is the only CLI in the initial rollout;
- accept `container_engine_t` for Codex pools only;
- accept this VM as the sole Phase 1 validation target, and keep any separate deployment
  host's mount and offline network checks as rollout gates for that host.

For the owner to decide before Stage 3 sign-off:
- Is Phase 1 acceptance Codex-only, or does it require a Claude run? No Claude route was
  signed in or exercised.
- Accept `container_engine_t` for Codex pools before rollout. It is less confined than
  `container_t`, though it keeps MCS separation. Only Codex pools get it.
- Is this VM the sole Phase 1 target? If it is, no separate deployment-host run is pending.
