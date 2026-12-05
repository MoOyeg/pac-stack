# Phase 2: where the attempt launcher runs

*Decided 2026-12-04. The ownership lock and the host-side launcher service with its
per-pool sockets are implemented and passed VM stage 2.14 (`451f2d4`). With
`pac_attempt_launcher` on, `run_agent` calls it (VM stage 2.15). Phase 2 stays open.*

## Decision

- **One host-side launcher service** (`pac-launcher.service`), which `run_agent` calls over
  **one restricted Unix socket per pool**.
- **A restarted launcher reaps the attempts of its previous instance.** It does not adopt
  them. There are no reconnect tokens in this slice.
- **The protocol is versioned**, so that adoption can be added later without breaking callers.
- The owner accepts that **a launcher failure interrupts every pool's in-flight attempts**.

The rejected option, one launcher service per pool, is summarised at the end.

## Why the launcher cannot stay in the agent worker

`pac.attempt.AttemptLauncher` needs three things an agent worker container must not have:
- **the host's Podman API.** Root Podman's socket is root-equivalent: whoever holds it can
  start a privileged container with the host's filesystem.
- **the host's nftables, read.** The launch preflight lists the deployed `pac_attempt_hostblock`
  table, which needs the host's network namespace and `CAP_NET_ADMIN`.
- **the runs directory, read-only,** for `verify_source` before a checkout is mounted.

## Today's facts this builds on

- `run_agent` is started with `retry_policy=ONCE`, `heartbeat_timeout` 180 s, and
  `start_to_close` of the attempt's timeout plus 300 s (`pac.workflows`).
- A lost agent worker already ends the attempt in error, without blaming the provider, and
  waits for an operator: "the interrupted CLI may still be running in the checkout". Nothing
  retries the activity on its own.
- Every agent worker runs as uid 2001 (`pac-agent.container.j2`), so the caller's uid cannot
  tell pools apart. The socket path and the caller's cgroup can.
- VM stage 2.13 used labels alone to identify an earlier instance's resources. The current
  `pac.attempt.reap_abandoned` requires the current process to hold the owner's exclusive
  lock before treating a previous instance's resources as orphaned.

## Who can request a launch

- **One socket per pool:** `/run/pac-launcher/<pool>.sock`, mode 0660, group of uid 2001.
  Each socket is bind-mounted only into that pool's agent worker container. The socket a
  request arrives on names the pool.
- **The host checks the caller's cgroup.** `SO_PEERCRED` gives the caller's pid as the host
  sees it. The launcher reads `/proc/<pid>/cgroup` and requires `pac-agent-<pool>.service`
  for the socket's pool. Where the kernel offers `SO_PEERPIDFD`, the check uses it, so a
  reused pid cannot pass.
- **The request is checked, not trusted.**
  - It carries `"version": 1` and names: run, stage, role, model, workdir, prompt path, max
    turns, timeout. The launcher refuses an unknown version and any field it does not know.
  - The launcher derives everything else from `routes.yaml` for the socket's pool: CLI,
    image, allowlist, SELinux type, and (step 5) the account.
  - It refuses a model not in the pool and a workdir outside the runs directory.
- **Each pool's settings are validated independently.**
  - A pool whose settings are invalid gets no socket, and its refusal is logged.
  - The other pools are served.
  - A bad pool never stops the launcher.
- The sockets are mounted only after the cutover, once no CLI runs inside an agent worker.

### Protocol versioning

Version 1 is a single exchange on one connection:
1. The agent worker sends the request.
2. The launcher streams the attempt's output and outcome back.
3. The connection closing ends the attempt.

Adoption, if it is ever wanted, becomes version 2:
- the launcher hands out a token;
- a caller reconnects with it;
- the attempt's output must survive the launcher (a detached container whose log is read back).

A version 1 caller is unaffected by version 2.

## What authority the launcher holds

- the root Podman socket. This is root-equivalent, as the sandbox worker's access is today.
- the host network namespace and `CAP_NET_ADMIN`, to read nftables;
- the runs directory, read-only;
- **at step 5: credentials by reference only.**
  - For the pool that the socket and cgroup authorised, the launcher selects the account
    and attaches it to that attempt: a Podman secret, or an account mount.
  - Credential values go from storage straight into the selected attempt. They never pass
    through the request, and the launcher does not read them.
  - The storage layout stays open until the accounts' arrangement is known.

## The ownership lock

`pac.attempt.LauncherLock.acquire()` provides the lock. The service will keep this context
open from before startup reaping through shutdown and pass the acquired lock to
`AttemptLauncher`. Owned launches and previous-instance reaping require the lock.

The launcher's owner is `pac-launcher`. Its lock file is `/run/pac-launcher/pac-launcher.lock`.

**The lock file's inode is stable across restarts.**
- The directory comes from `tmpfiles.d`, or from `RuntimeDirectory=` with
  `RuntimeDirectoryPreserve=yes`. The default for `RuntimeDirectory=` would delete the
  directory when the service stops.
- The file is opened `O_RDWR | O_CREAT`, never truncated on open, and never unlinked,
  renamed or replaced.
- So every instance locks the same inode. If the inode changed, a new instance could lock a
  fresh file while an old process still held the old one, and both would believe they were
  alone.
- `/run` is emptied at reboot. That is harmless: no launcher process survives a reboot, so
  every attempt left behind is an orphan.

**Children never inherit the lock.**
- The descriptor is opened `O_CLOEXEC`. The launcher refuses an inheritable descriptor,
  including under `python -O`.
- It is never passed in `pass_fds`.
- The launcher must avoid fork-without-exec while holding the lock. A forked child keeps
  the descriptor until it closes it or execs.
- An `flock` belongs to the open file description. A child that inherited it would keep the
  lock alive after the launcher died, for example a `podman run` client or conmon. The next
  instance would then wait forever, or, worse, a stale holder would vouch for dead attempts.

**Startup order:**
1. **Take the lock.**
   - Use `flock(LOCK_EX | LOCK_NB)`.
   - If it is held, another launcher is alive: exit non-zero, and do not touch anything.
   - Once taken, write this instance's ID into the file (`ftruncate`, then write, through
     the same descriptor) and keep the descriptor open for the process's whole life.
2. **Reap the previous instance's resources while holding the lock.**
   - Reaping covers every container, proxy and network labelled `pac.owner=pac-launcher`
     with a `pac.instance` other than this one, running or not.
   - It selects by owner and instance labels, never by pool. So **a pool that is gone from
     `routes.yaml` is reaped like any other.**
   - What will not go is logged and retried. The launcher does not proceed while anything of
     the previous instance remains.
3. **Only then open the pool sockets and accept launches.**

**Live vs orphan:**
- An attempt labelled `pac.owner=O, pac.instance=I` is live only if O's lock is held, and
  the instance recorded in it is I.
- If the lock is free, or is held by another instance, the attempt is orphaned.
- The owner label locates the attempt. The lock proves its state.

**The sandbox worker's startup cleanup:**
- It keeps its present rules: exited attempts older than the grace are removed; the running
  attempts of any owner are kept.
- It never reaps a running attempt for an owner whose lock is held. The launcher's own
  start does that.

## What a failure interrupts, and how it recovers

**The agent worker dies, and the launcher is alive.**
- The launcher sees the connection close and removes that attempt at once, as on a
  cancellation.
- `run_agent` ends in worker-loss, as today.

**The launcher dies.**
- Every pool's in-flight attempts lose their supervisor.
- Each `run_agent` sees its connection drop. The attempt ends in error as a worker loss, not
  a provider failure, and waits for an operator.
- No new attempt starts anywhere until systemd restarts the launcher (`Restart=always`).
- The new instance takes the lock and reaps every attempt of the previous instance before
  it accepts launches.

**A pool is removed permanently.**
1. The deployer pauses and drains the route.
2. It stops that pool's agent worker and removes the pool's socket.
3. While the launcher is alive, any attempt still running for that pool loses its caller,
   and the launcher removes it on disconnect.
4. If the launcher dies during the removal, the next startup reaps the previous instance's
   resources by owner and instance. That includes the removed pool's, even though the pool
   is no longer in `routes.yaml`.

## The option not taken: one launcher service per pool

`pac-launcher@<pool>.service` would have given:
- failure isolation (a crash stops one pool);
- a narrower credential set per process.

It would not have given privilege isolation: every instance would still be root-equivalent
through the shared root Podman.

It would also have needed a sweeper for a pool whose instance was killed before it cleaned
up. The sweeper would take that owner's lock itself and reap the owner's attempts.

The owner accepted the single launcher's wider failure in exchange for one unit and no sweeper.

## The stage 2.13 state this builds on

From [the VM results](vm-validation-results-2026-12-03.md#stage-213-deployment-wiring-and-startup-cleanup-543034c):
- **Egress is off by default.** When enabled, the deployer creates the proxies' outbound
  network. **Disabling egress removes that network only if PAC labelled it and no proxy is
  attached to it.**
- **`543034c` fixes both sandbox cleanup defects:**
  - `Sandbox.reap` no longer removes attempt containers and proxies, which share its label;
  - it reads `podman ps` as JSON. Podman 6.1.3 rejected the earlier label template.
- On the test VM, `nftables.service` was enabled by hand for the reboot test and is still
  enabled. The VM is back on default settings at `543034c`.

## Next

1. ~~The launcher service, its per-pool sockets, and the version 1 protocol.~~ Done:
   `d1027e3`, `451f2d4`; [VM stage 2.14](vm-validation-results-2026-12-03.md#stage-214-the-launcher-service-d1027e3-then-451f2d4).
2. `run_agent` calling it. With `pac_attempt_launcher` on, the agent worker gets
   `--launcher /run/pac-launcher/launcher.sock` and `run_agent` sends every attempt there,
   never running the CLI itself; a missing socket is an error, not a fallback. A refusal, a
   lost connection or the launcher's own error is a non-retryable `AttemptLauncher` error,
   which `workflows.worker_lost` treats as a lost worker: no provider is blamed and the attempt
   waits for an operator. Attempts still carry no login (step 5), so the setting stays off.

Still waiting on other things:
- per-CLI allowlists and credential refresh, which need disposable accounts;
- selected-account login, which depends on the account layout.
