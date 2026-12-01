# Phase 1 disposable VM results, 2026-11-30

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

Open, or for the owner to decide:
- 3.3 with a real agent: only an owner ruling, or an agent that ignores its Scope, would exercise it.
- In 3.5, a lost agent worker needs an operator retry, and it costs the route a cooldown.
  Decide whether a worker restart should count as a provider failure.
- Claude routes were not signed in or exercised.
- The VM is still the only deployment checked. No other deployment host was named.
