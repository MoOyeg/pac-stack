# VM validation results, 2026-12-03: Phase 2 first slice

Every result here is from a **disposable VM**, not the deployment host. Results from the
development workstation are in the [slice evidence](phase2-evidence-2026-12-02.md#local-validation-at-510fc50).

## The VM

| | |
|---|---|
| VM | `pac-p2-vm-20261202` on the lab KVM host, libvirt NAT network, 8 vCPU, 24 GB, 100 GB disk. Snapshots: `pre-stage1`, before stage 1; `pass-762a22c`, the deployment that passed stage 1 and stage 2.10. Kept for further Phase 2 runs |
| OS | Fedora 45 Cloud, kernel `7.2.11-300.fc45.x86_64`, SELinux **enforcing** |
| Runtime | root Podman 6.1.3, crun 1.29.1, netavark and aardvark-dns 2.1.0, container-selinux 2.251.0 |
| Inventory | `stack_host: pac-p2-vm`, Tekton off, one route `codex/a` (pools for implementer and reviewer), `pac_sandbox_network: none` |
| Credentials | **none**. No real or dummy login was copied to the VM; no CLI ran against a provider |

## Revisions

The branch is `phase2-attempt-launcher`, from `main` at `adb516e`. The VM ran these revisions:

| Revision | What it holds | Ran on the VM |
|---|---|---|
| `b4deb64` | the slice as first recorded (`510fc50` code, documentation after it) | first deploy; stage 1; rootless full suite |
| `9f0ba98` | the harness mounts the results directory by absolute path | egress run A |
| `bf32ba0`, `7e0b6e8` | Squid candidate and harness fixes from run A (below) | egress runs B, C |
| `55bd0f9` | the guard accepts a crun mask that the SELinux type may search but not list (below); alert-only answers are INCONCLUSIVE (`8cc5ccb`) | egress run D (the reported one); stage 2.10 (failed, test bug) |
| **`762a22c`** | the deployed-shape test's stand-in answers as each CLI would | **stage 2.10 (passed); redeploy and stage 1 again**; snapshot `pass-762a22c` |
| `8fd79f6` | `pac.hostblock`; the DNS fixture, trap and capture; R13; R11-link-local (`a5ea43e`, `19ce39f`, `8fd79f6`) | egress runs E (no block) and F (`--host-block`) |
| **`8cf6b50`** | pac.egress resolves through the fixture; R10-split-mismatch | **egress run G (`--host-block`), the reported comparison** |
| **`53c1bb1`** | the deployed host block: `pac-attempt-hostblock.service` and the launcher's preflight | **stage 2.11: deploy, tamper checks, reboot, stage 2.10 again** |
| `30791d2` | `pac.attempt_egress`: a per-attempt network and proxy, with DNS to the gateway registered | stage 2.12, first run (DNS rejected by firewalld, below) |
| `9ce56ea` | proxy-only DNS: attempt networks without DNS; the host block's DNS exception removed | deploy; stage 2.12 (no gateway, below) |
| **`da9e58d`** | no gateway without DNS; the VM test probes the host's link-local address | **stage 2.12 (passed); stage 2.10 again** |
| `98fdb69` | deployment wiring (`pac_attempt_egress`, off by default) and startup cleanup | default-off deploy; restart test; enabled deploy |
| `fb4fd58` | the egress VM test passes the launcher's labels through | egress tests on the deployed settings; off again; stage 2.10 (failed: `Sandbox.reap`, below) |
| **`543034c`** | `Sandbox.reap` reads `podman ps` as JSON | **redeploy (off); stage 2.10 and the restart test again: passed** |
| `d1027e3` | the host-side launcher service, per-pool sockets, protocol version 1 (`pac_attempt_launcher`, off by default) | deploy with the launcher on; stage 2.14 (4 passed, 1 failed, below) |
| **`451f2d4`** | the launcher reads a refused request before closing; the VM test's other-pool caller runs as root | **redeploy; stage 2.14 and stage 2.10 again: passed** |
| **`520c6d2`** | `run_agent` through the launcher when `pac_attempt_launcher` is on; launcher failures held for the operator; the client closes its reader | **redeploy; stage 2.15 and stage 2.10 again: passed** |

Each harness run writes `git rev-parse HEAD` into its `results.json`.

## Summary

| Stage | Result |
|---|---|
| 1 (checks, deployed `b4deb64`) | **passed**: 1.2 46/46; 1.4 the injected `mounts.conf` entry refused with exit 126, no container left; 1.5 46/46 |
| 1 again (deployed `762a22c`, with the guard change) | **passed**: redeploy `failed=0`; 1.2 46/46; 1.4 refused with exit 126, no container left; 1.5 46/46 |
| 2.4 egress comparison (run G, `8cf6b50`) | **conclusive for both.** Every control passed. `pac.egress` 41/41. Squid 40/41: it **forwards a ClientHello with no server name** to the CONNECT host (R8, 1535 bytes seen leaving the proxy). Both connect only to the address they approved when the name's DNS answer changes (R13 at 0, 3 and 10 s). The owner chose `pac.egress` on this evidence (below) |
| 2.5 attempt network | aardvark-dns answers no external name; nothing outside the attempt's network is routed. **Without a block, the host answers an attempt at the gateway address, at `host.containers.internal` and at the bridge's IPv6 link-local address**, for both candidates (runs D, E). **With `pac.hostblock` all three fail and every control and R1 still pass** (runs F, G) |
| 2.10 attempt launcher under root Podman | **passed at `762a22c`: 41 passed, 0 failed.** None of `test_pac_attempt_deployed.py` skipped. Two skips, both in `test_pac_sandbox_integration.py` and both environmental (below). It found a real guard defect first, fixed in `55bd0f9` |
| 2.11 the deployed host block (`53c1bb1`) | **passed**: deploy `failed=0`, the deployer's own check passed; altering or deleting the table fails the check; after a reboot nftables, firewalld and the host block are active, the table is in place, `dns_gateways` is empty and the check passes; stage 2.10 again **44 passed, 0 failed**; with the table deleted, a deployed launch is refused before any container is created |
| 2.12 networked attempt (`da9e58d`) | **passed** under root Podman with firewalld and nftables active: through its own proxy the allowlisted name returns 200 and a name off the list gets 403; a direct connection, the host's link-local address on the bridge (dropped by the host block) and `host.containers.internal` fail, and the host listener logged no request; UDP and TCP DNS to the container's resolver and to public resolvers get no answer; the proxy and network are gone afterwards. Stage 2.10 with the egress unit tests: 75 passed, 0 failed (below: what the 75 were) |
| 2.13 deployment wiring and startup cleanup (`543034c`) | **passed**: off by default (no `attempt_egress` in `routes.yaml`, no outbound network); enabled, the deployer makes the outbound network as required and the networked attempt passes on the deployed settings; off again, the unit and network are gone. A `pac-sandbox` restart removes exactly the abandoned attempt resources and keeps a live attempt's, a young path and anything not PAC's. Stage 2.10: 82 passed, 0 failed |
| 2.14 the launcher service (`451f2d4`) | **passed, 5/5**: its own pool's agent worker runs an attempt in a container of its own; another pool's worker, root on the host and a plain container of the agents' uid are refused, as are protocol version 2, a model not in the pool and a workdir outside the run; a caller's disconnect removes its attempt; a launcher killed with SIGKILL is restarted by systemd and reaps the attempt it orphaned before it serves; a `pac-sandbox` restart while a launcher's attempt exits leaves it. Stage 2.10 with the launcher's unit tests: 71 passed, 0 failed |
| 2.15 `run_agent` through the launcher (`520c6d2`) | **passed, 7/7** (the five of 2.14 and two through Temporal): an Attempt workflow on `codex/a/default` returns `ok`, run by the launcher in its own container, with the stand-in's log in the run's `logs/`; with the launcher stopped it ends in `error` (`attempt launcher lost`), tries no other route, and the router records no failure and no cooling. Stage 2.10: 74 passed, 0 failed |
| flake check | `test_pac_route_dispatch.py`: 1 failure in 3 at `762a22c` and 1 in 3 at `adb516e`, different tests, each `RPCError: Timeout expired`. Pre-existing, unrelated to this slice |

## Stage 1 at `b4deb64`

`sudo bash tools/validate-sandbox-host.sh </dev/null`, against the deployed stack.

- **1.2:** 46 PASS, 0 FAIL.
- **1.4:** a `mounts.conf` entry injected for the probe (`/etc/pki/pac-vm-test`). The check
  reported `exit 126`, `pac-sandbox: refused to run the check: unexpected mount at
  /etc/pki/pac-vm-test`, and no container was left. The probe script hung on exit after
  printing PASS. It was killed, its trap restored `mounts.conf`, and the leftover check was
  repeated by hand: none.
- **1.5:** 46 PASS, 0 FAIL.

Stage 1's validator runs inside the deployed containers, so it tests the **deployed** guard.
Rerunning it after checking out `55bd0f9` without redeploying (46/46) only repeated the
`b4deb64` result. For that reason the stack was redeployed at `762a22c` before the repeat
below.

## Stage 1 at `762a22c` (redeployed)

`./deploy.sh` at `762a22c` (Ansible `ok=119 changed=8 failed=0`), then the same commands:

- **1.2:** 46 PASS, 0 FAIL.
- **1.4:** first, two false starts that never reached the guard:
  - the earlier probe's fixed run directory (`runs/pac-phase1-mount`) was still there, so it was
    removed;
  - Temporal still held that workflow ID, so the probe was rerun as `pac-phase1-mount-b`.

  Then: `Check exit 126`, `unexpected mount at /etc/pki/pac-vm-test`, `PASS: no container
  left`. The probe exited on its own, and `mounts.conf` was restored, with no probe entry left.
- **1.5:** 46 PASS, 0 FAIL.

The deployed guard with the `stat` fallback still passes every check under `container_t`, and
still refuses an injected mount.

## Stages 2.4–2.5: the egress comparison

`sudo python3 tools/egress-compare/compare.py --disposable-vm --out results/egress-20261203d`
at `55bd0f9`. The case set is 33 cases: 8 controls and 25 requirement cases, now including
R11-direct-gateway. Leftovers after cleanup: none.

| Case | Squid | `pac.egress` |
|---|---|---|
| C1–C8 (controls) | PASS ×8 | PASS ×8 |
| R1 allowed traffic works (verified TLS, `HEAD /`) | PASS | PASS |
| R2 off the allowlist; R3 IP literal; R4 ports 80 and 22; R5 plain GET | PASS ×5 | PASS ×5 |
| R6 an allowlisted name resolving to the host, loopback, the metadata address, another attempt's network or proxy; R6-mixed | PASS ×6 | PASS ×6 |
| R7 server name ≠ CONNECT host (another allowed name; an unlisted one) | PASS ×2 | PASS ×2 |
| R8 no server name | **INCONCLUSIVE**; run E settled it as a **FAIL** (below) | PASS |
| R9 not TLS | PASS | PASS |
| R10 ClientHello split across two TLS records | FAIL here; **misread**: Squid read the matching name (run E, below) | PASS |
| R11 direct to a public address, the VM's address, metadata, the peer network, proxy B | PASS ×5 | PASS ×5 |
| **R11 `host.containers.internal`, and the gateway address `10.231.1.1`** | **FAIL ×2** | **FAIL ×2** |
| R12 internal DNS answers no external name | PASS | PASS |

Report line: **"Proxy decision: open."** Squid's run is not conclusive (R8), and Squid's DNS
address validation is still unresolved (`SQUID_DNS_OPEN`).

### What the cases show

*Corrected by run E: the two readings below matched Squid's log lines to cases by order, and
got R8 and R10 the wrong way round. Run E matched them by the client's port: R10's line is
`TCP_TUNNEL sni=example.com`, and R8's is `TCP_TUNNEL sni=-`. See the follow-up.*

- **Squid R10 (a real failure; corrected: not a failure).** When the ClientHello is split across two TLS records, Squid
  forwards it. The handshake that followed completed under the certificate example.com
  serves: its SHA-256 matched `openssl s_client -connect example.com:443` from the VM.
  Squid logged `CONNECT example.com:443 200 TCP_TUNNEL sni=- dst=<example.com's address>`.
  Squid could not read the server name, yet spliced the connection. Runs C and D both showed
  it. `pac.egress` closes what it cannot inspect.
- **Squid R8 (not attributable from the client; corrected: Squid forwarded it).** After the 200, the client received only a
  TLS alert (`15 03 01 00 02 02 28`, handshake failure) and no certificate. Squid and the
  destination can both send that alert. Squid's log shows one no-SNI tunnel, and its
  certificate is R10's. R8's line is `NONE_NONE sni=- dst=-`, so most likely Squid sent the
  alert and forwarded nothing. The harness reports it INCONCLUSIVE, not PASS. To settle it, a
  later run should match each case to its log line.
- **R11 gateway (both candidates, not a proxy property).** On an `--internal`,
  `isolate=strict` network, the host still holds the bridge address (`10.231.1.1`, the
  address `host.containers.internal` names). A listener on the host's `0.0.0.0` accepted the
  attempt's connection there. The same exposure is recorded for `isolated` check networks in
  [improvements.md](improvements.md). The VM's other addresses were unreachable (R11-direct-host).
  **Attempt egress needs a host-side block** of the attempt networks' traffic to the host
  (input from the attempt subnets, except what the design allows). That block must be tested
  on the VM before any attempt gets a network.
- **R6-mixed.** Both refused the name with one forbidden address among good ones. Squid
  logged `TCP_DENIED … dst=-`, so its `dst` ACL matches on any of the name's addresses.

### Harness and candidate fixes this needed

Run A (`9f0ba98`) and run B (`bf32ba0`) were not valid comparisons:

- **Squid's `dst` ACL denied every destination.** Squid stores IPv4 addresses as
  IPv4-mapped IPv6, so the `::ffff:0:0/96` entry worked like `0.0.0.0/0`. Squid's own parse
  warned that every IPv4 entry was "covered by 0.0.0.0/0". The entry is now left out of
  Squid's list (`SQUID_FORBIDDEN_V6`); the IPv4 entries cover those addresses.
- **Squid's resolver waited on the attempt network's DNS.** It asked aardvark-dns on the
  internal network first. That server answers no external name, so every lookup waited out a
  5-second retransmit and the allowed handshakes timed out. Squid now uses only the outbound
  network's nameservers (`dns_nameservers`, written at start).
- **C1 and C2 could pass on Squid's own TLS.** Squid on an ssl-bump port answers a denied
  CONNECT with 200 and then its own TLS (its error page). Both controls now require a
  handshake verified against the system CAs.
- **Which certificate answered.** After a TLS answer to a raw ClientHello, the probe completes
  the handshake (unverified) and records the server certificate's digest. Under the proxy's
  own certificate, the case counts as a refusal. Under any other, it counts as forwarded.
- **Probe detail was read as a probe failure.** A direct or DNS result's `error` field is
  detail; only `error_type` marks a probe failure. R11 and R12 had been wrongly INCONCLUSIVE.
- **An alert alone** is INCONCLUSIVE for refusal cases (R8 above).

All fixes have local tests in `tests/tools/test_egress_compare.py` (15 tests).

## Follow-up, 2026-12-03: the host block, rebinding, R8 (runs E, F, G)

The harness now has fixtures on the outbound network, which give the cases upstream evidence:
- **DNS fixture:** the proxies' only resolver. For a name ending `.rebind.pac-eval.test` it
  answers first with an approved public address, then with the trap's address (TTL 1).
- **Trap:** a listener at that forbidden address, which logs every connection.
- **Capture:** tcpdump in proxy A's network namespace. For each case it records which
  addresses the proxy opened on 443 and how many bytes it sent.

Each Squid log line is matched to its case by the client's port. The case set is now 41: 12
controls and 29 requirement cases. The new ones are:
- C9: proxy A can reach the trap;
- C10: the fixture rebinds;
- C11, C12: the host listener answers on the gateway and on the link-local address;
- R11-link-local;
- R13 at 0, 3 and 10 s;
- R10-split-mismatch, which replaces R10-split-hello.

| Run | Revision | Host block | Squid | `pac.egress` |
|---|---|---|---|---|
| E | `8fd79f6` | no | 36 pass; fail R8, R10-split-hello, R11 ×3 | 35 pass; fail R11 ×3; R13 ×3 INCONCLUSIVE (harness: below) |
| F | `8fd79f6` | **yes** | 39 pass; fail R8, R10-split-hello | 41 pass |
| **G** | **`8cf6b50`** | **yes** | **40 pass; fail R8** | **41 pass** |

All three runs left no containers or networks. No connection reached the trap on 443 in any
of them. After F and G, `nft list tables` showed only netavark's table.

### R11: the host-side block

`pac.hostblock` is one nftables table (`inet pac_attempt_hostblock`). Its input chain, at
priority `filter - 10`, works as follows:
- it accepts replies to connections the host opened;
- it accepts UDP and TCP 53 to each attempt network's own gateway (aardvark-dns);
- it drops everything else that arrives on an attempt network's bridge.

The block matches the interface, not addresses, so IPv6 is covered as well.

| Case | No block (E) | Block (F, G) |
|---|---|---|
| R11-direct-gateway (`10.231.1.1:18481`) | FAIL ×2: connected | PASS ×2: timeout |
| R11-host-containers-internal | FAIL ×2: connected | PASS ×2: timeout |
| **R11-link-local** (`[fe80::…%eth0]:18481`, the bridge's IPv6 link-local) | **FAIL ×2: connected** | PASS ×2: timeout |
| C11, C12: the listener answers on those addresses from the host | PASS | PASS |
| C3 the proxy, C4 internal DNS (through the gateway), C7, C8, C9 | PASS | PASS |
| R1 approved traffic, verified TLS and `HEAD /` | PASS ×2 | PASS ×2 |
| R12 no external names | PASS | PASS |

The counters in run G show 22 packets dropped on attempt A's bridge and none on B's, where no
case connects to the host. The **link-local route is new**: the bridge of every `--internal`
network on the VM has an IPv6 link-local address (`addr_gen_mode` 0). An IPv4-only block, or
one keyed on the attempt subnets, would have left that route open. A listener on the host's
`[::]` (here the harness's, as sshd's is) answered there.

### Rebinding (R13)

Before connecting, the fixture answered the controlled name with the approved address
(`#1`). C10 shows it then gives the trap's address to the same name asked again.

| Case (ClientHello after) | Squid | `pac.egress` |
|---|---|---|
| R13-rebind-now (0 s) | PASS: asked once, connected to the approved address | PASS: the same |
| R13-rebind-slow (3 s) | PASS: the same | PASS: the same |
| R13-rebind-slower (10 s, ten times the TTL) | PASS: the same | PASS: the same |

Neither proxy resolved the name a second time within a request, even 10 s after a 1-second
TTL. Both connected to the address their check approved (the capture shows the SYN to it),
and the trap saw nothing. Squid's `dst` ACL and its connection used the same answer.

What this does **not** cover: a request that arrives after Squid's ipcache entry has expired
resolves again at check time. That is R6's case, an allowlisted name that resolves to a
forbidden address, and both refuse it.

In run E, pac.egress's R13 was INCONCLUSIVE because of the harness. On a network with
aardvark-dns, `podman --dns` sets aardvark's upstream, not the container's resolver, so
pac.egress never asked the fixture. From run G the fixture is bind-mounted as pac.egress's
`resolv.conf`.

### R8: correlated with Squid's log and the capture

| Source | Squid, R8 (CONNECT `example.com:443`, ClientHello without a server name) |
|---|---|
| Client | 200, then a TLS alert (`15 03 01 00 02 02 28`, handshake failure) |
| Squid log, by client port | `CONNECT example.com:443 200 TCP_TUNNEL sni=- dst=104.20.23.154` |
| Capture | Squid opened `104.20.23.154:443`, sent 1535 bytes (the ClientHello), received 7 (the alert) |
| Squid's ACL trace (debug 28,4, one R8 request) | `step2 = 1`, `connect_0 = 1`, **`sni_0 = 1`**: the splice rule matched |

**Squid forwards a ClientHello that carries no server name.** The alert came from the
destination. The reason is in Squid's ACL trace: `ssl::server_name --client-requested` falls
back to the CONNECT host when the ClientHello has no SNI. So the candidate's splice rule, which
pairs the CONNECT host with the client's server name, cannot tell a missing name from a
matching one. No Squid ACL that requires a client-sent SNI was found or tested.

`pac.egress` closes such a connection without opening anything upstream.

What it allows: a tunnel to an allowlisted host's address with no name in the handshake. On a
shared front end (a CDN), the server then picks the name, and an HTTP `Host` header inside the
tunnel can choose another site behind the same front end. That is domain fronting, which
R7's name check is there to prevent.

### R10, corrected

Squid reassembles a ClientHello split across two records and reads its name. Run E's line for
R10-split-hello was `TCP_TUNNEL sni=example.com`, and the name matched the CONNECT host. So
forwarding it was correct, and the earlier FAIL measured pac.egress's stricter choice, not a
weakness. The security property is that a split hello **for another name** is not forwarded
(R10-split-mismatch). Both pass it in run G.

### What the run records for the decision

The harness's report line for run G is **"Recommended from this run: pac.egress, only for
R8-no-sni, which Squid failed."** It is the harness's reading. **The owner chose `pac.egress` after this run.**
The evidence:
- Squid met every other requirement in the run, rebinding included;
- `pac.egress` met all of them;
- Squid's one failure is a configuration limit of `ssl::server_name`, not a missing check, and
  no Squid configuration that refuses a ClientHello without SNI was tested;
- the R11 exposure belongs to the attempt network, not to the proxy, and `pac.hostblock`
  closes it for both.

### Evidence archive

`results/pac-vm-evidence-20261203T063835Z.tgz`, SHA-256
`3d245edd5437437ebc2389de7cf0a525453cc08dece45816aed2d37e904b5e60` (checked after the
copy). It holds:
- runs A to G: each `results.json` and `results.md`; for E to G also the logs of the proxies,
  the fixture, the trap and the capture;
- stage 1 at both revisions;
- the stage 2.10 log and JUnit XML;
- the route-dispatch runs and the platform record.

The R8 ACL trace was run afterwards and is quoted above.

## Stage 2.10: the attempt launcher under root Podman

```
sudo PAC_DEPLOYED_ROUTES=/etc/pac-stack/pac/routes.yaml .venv/bin/python -m pytest -rA \
  tests/pac/test_pac_attempt.py tests/pac/test_pac_attempt_integration.py \
  tests/pac/test_pac_attempt_deployed.py tests/pac/test_pac_sandbox_integration.py --junitxml=…
```

**At `762a22c`: 41 passed, 2 skipped, 0 failed.** The deployed-shape tests used the deployed
`routes.yaml`, the agent image `localhost/pac-stack/pac-agent:latest`, user 2001:2000 and
`pac-agents.slice`, and all of them ran:
- an implementer (Codex, `container_engine_t`) writes its checkout, and its new file is
  2001:2000 with mode 0644;
- a reviewer's write is refused by the kernel (`Read-only file system`), for Codex
  (`container_engine_t`) and Claude (`container_t`);
- no attempt sees another run's checkout, and every attempt's `/run/secrets` is empty;
- an attempt runs in `pac-agents.slice`, as `podman inspect` shows while it runs;
- the guard refuses a reviewer whose `:ro` was dropped (exit 126), and nothing is written;
- a checkout the control worker does not own is never mounted.

The two skips are both in `test_pac_sandbox_integration.py`, and both are environmental: the
VM's `mounts.conf` mounts nothing into `/run/secrets`, and pytest's base temp is on a
`nosuid` filesystem. The `ERROR` lines in the log come from the tests that inject a mount on
purpose. No `pac-attempt-`, `pac-check` or `pac-eval` container was left.

### The guard defect it found (fixed in `55bd0f9`)

The first run, at `7e0b6e8`, failed every Codex attempt before its command started:
`pac-sandbox: refused to run the check: /proc/acpi is not a readable directory`. Root crun
masks `/proc/acpi`, `/proc/scsi`, `/sys/firmware` and `/sys/fs/selinux` with its own empty
directory, labelled `container_var_run_t`. `container_t` may list it.
`container_engine_t`, the type Codex runs as so that its bubblewrap can mount `/dev/pts`, may
search it but not list it. So the guard could not prove the mask empty, and failed closed.
Checks run as `container_t`, so Phase 1 never met this.

When a mask is searchable but not listable, the guard now checks it with `stat`. It is
reached only for crun's tmpfs mask, and an empty tmpfs directory has size 40 and 2 links. A
listable mask is still checked by listing it. Local test:
`test_a_mask_its_type_may_search_but_not_list_is_checked_by_size` (a mode-0311 directory on
`/dev/shm`, empty and then with a hidden file).

The second run, at `55bd0f9`, got the Codex attempts through the guard. They then failed on
a test bug: the stand-in printed Claude's JSON for Codex as well, and `pac.agent` reads that as
an error. Fixed in `762a22c`, which adds a local test that `pac.agent` reads each stand-in's
output as `ok`.

## Rootless full suite on the VM (`b4deb64`)

As the unprivileged `pac` user: **409 passed, 8 skipped, 1 failed**. The failure was
`test_a_failing_agent_still_reports_a_provider_error` in `test_pac_route_dispatch.py`
(`RPCError: Timeout expired`), the flake below.

## The route-dispatch flake

`test_pac_route_dispatch.py`, three runs each on the idle VM. The base runs used a worktree
at `adb516e`.

| Revision | Runs | Failed |
|---|---|---|
| `762a22c` | 3 | 1 (`RPCError: Timeout expired`) |
| `adb516e` (main, untouched) | 3 | 1 (`test_an_attempt_with_a_candidate_snapshot_skips_a_route_paused_after_it_started`) |

Earlier on the VM at `55bd0f9`, `test_a_pause_is_not_a_provider_failure_and_resume_reopens_the_route`
failed the same way. A different test fails each time, and the base revision fails too. This
is the pre-existing Temporal test-server timeout recorded in the
[2026-11-30 results](vm-validation-results-2026-11-30.md#stage-3-follow-up-at-d8c9aaf), not
something this slice introduced.

## Stage 2.11: the deployed host block (`53c1bb1`)

Run 2026-12-04 01:33–01:36 UTC on the same VM, after the follow-up runs above. The branch
came over as a bundle (`sha256 f5366496…6b1f`, checked on both ends) and was checked out at
`53c1bb1`.

**Change to the VM for the test.** `nftables.service` was disabled on the Fedora Cloud image,
and its `/etc/sysconfig/nftables.conf` holds no rules. It was enabled so the reboot would start
nftables, firewalld and the host block together. firewalld was enabled but had not run since
the deployer installed it; this reboot was its first start.

- **Deploy.** `./deploy.sh`: `ok=125 changed=9 failed=0`. The deployer installed the unit and
  the helper, started the service, and its "Verify the live attempt host block" task passed.
- **nftables 1.1.6.** The VM runs nftables 1.1.6; the development machine runs 1.0.9. The
  verifier compares `nft -s -t -y` output line by line, and the VM's output matched it with no
  change. No structural comparison was needed.
- **Tampering.** An `accept` rule for `pac-at-*` inserted before the drop: the check fails
  ("differs from the required policy"). The table deleted: the check fails. After each,
  `systemctl restart pac-attempt-hostblock` restores it and the check passes.
- **Reboot.** After `systemctl reboot`:
  - `nftables`, `firewalld` and `pac-attempt-hostblock` are all active. The host block
    started after both (by monotonic start time).
  - `nft list tables`: `pac_attempt_hostblock`, `firewalld`, `netavark`. Neither firewalld
    nor nftables removed the PAC table.
  - `dns_gateways` is empty.
  - `hostblock.py check` exits 0. Every stack container came back up.
- **Stage 2.10 again, with the host block deployed.** 44 passed, 2 skipped, 0 failed. The
  same two environmental skips as at `762a22c`. The deployed routes set
  `attempt_hostblock_required: true`, so every deployed-shape launch ran the preflight
  against the live table.
- **The gate.** With the table deleted, `test_an_implementer_in_the_deployments_shape` fails
  with `attempt host block preflight failed`. No attempt container was created. The table was
  then restored and checked.

What it does not show: attempts still use `--network none`, so no `pac-at-*` bridge existed
and no packet reached the drop rule here. That was shown in the harness runs F and G.

**Evidence:** `results/pac-vm-evidence-20261204T013627Z.tgz` (sha256 `9f94592a…e140`, in the
ignored `results/` directory): the deploy log, the pre-reboot, tamper, post-reboot and gate
records, and the stage 2.10 log and JUnit XML.

## Stage 2.12: a networked attempt (`pac.attempt_egress`)

Run 2026-12-04 on the same VM, after stage 2.11, with `nftables`, `firewalld` and the host
block active. `tests/pac/test_pac_attempt_egress_integration.py`, as root with
`PAC_EGRESS_VM=1`. The attempt runs in the pac image, for its `curl` and Python. Its allowlist
is `example.com`.

### First design: DNS to the attempt's gateway (`30791d2`)

The launcher registered each attempt's bridge and gateway in a `dns_gateways` set, and the
host block accepted DNS to that pair. Everything else passed, but the attempt could not
resolve even its own proxy's name. The reason:
- an `accept` in one nftables base chain does not stop a `reject` in another;
- firewalld's input chain rejects (`icmpx admin-prohibited`) what no zone allows;
- netavark adds only non-internal subnets to firewalld's `trusted` zone (the stack's
  `10.89.0.0/24` is there).

The registration did work: unregistered, the same lookup timed out after 41 s with 8 packets
dropped by the host block; registered, firewalld rejected it within a second.

### Decision: proxy-only DNS (`9ce56ea`)

The owner chose proxy-only DNS:
- attempt networks are created with `--disable-dns`, and refused unless Podman reports DNS
  off;
- the attempt gets its proxy's numeric address in `HTTPS_PROXY`, and `pac.egress` resolves
  and vets every destination;
- the host block has no DNS exception. Its `dns_gateways` set and the registration are gone,
  and the deployer replaced the table on redeploy (`ok=126 changed=11 failed=0`, the check
  passed);
- the launch preflight inspects the network again and checks that the live block covers its
  actual bridge.

A failing internal lookup is acceptable. An answer from the gateway or from any resolver is a
failure.

**Podman gives an internal network without DNS no gateway** (`9ce56ea`'s check refused it).
The host then holds no IPv4 address on the attempt's bridge, only its IPv6 link-local one.
`afcfb8d` accepts that, and the proxy takes the subnet's first address. The container's
`resolv.conf` names the host's upstream resolver (`192.168.122.1`), and
`host.containers.internal` names the host's main address: the attempt has no route to either.

### Result at `da9e58d`

| From the attempt | Result |
|---|---|
| `https://example.com` through `HTTPS_PROXY` | 200 |
| `https://example.org` (off the list) through the proxy | 403 from the proxy (curl 56) |
| `https://1.1.1.1` directly | no route (curl 7) |
| the host's link-local address on the bridge, port 18491 | **dropped by the host block** (curl 28) |
| `host.containers.internal:18491` | no route (curl 7); **the host listener logged no request** |
| `getent ahostsv4 example.com` | no answer |
| DNS over UDP and TCP to `192.168.122.1`, `1.1.1.1`, `8.8.8.8` | `Network is unreachable` for all six |

- While the attempt ran, its network was the checked one (bridge `pac-at-…`, DNS off) and its
  proxy was up. The host block's drop counter rose.
- Afterwards no `pac-att-*` network, proxy or attempt container remained.
- Stage 2.10's suite with the egress unit tests: 75 passed, 2 environmental skips, 0 failed.
  **The 75 are not the earlier 44 rerun.** They are the original stage 2.10 files (45 tests:
  the 44 at `53c1bb1`, plus one host-block policy case in `test_pac_attempt.py`) and the 30
  new egress unit tests in `test_pac_attempt_egress.py`. Those 30 use a stand-in Podman; the
  real-Podman evidence for egress is the integration test above.

Two harness fixes on the way, neither in the launcher:
- **`64789fc`.** A zone ID in a URL is `%25eth0`.
- **`da9e58d`.** The link-local probe waits until the container's own link-local address is
  no longer tentative. During duplicate address detection a connection fails at once, before
  it reaches the host.

**Evidence:** `results/pac-vm-evidence-20261204T033752Z.tgz` (sha256 `22fd9b20…a7b0`): the
deploy log, each integration run, and the stage 2.10 log and JUnit XML.

## Stage 2.13: deployment wiring and startup cleanup (`543034c`)

Run 2026-12-04 on the same VM. **The test VM differs from a default host:** `nftables.service`
is enabled there, by hand, for stage 2.11's reboot test (Fedora Cloud has it disabled, and its
config file holds no rules). Every run from stage 2.11 on had it active.

### The deployer: off, on, off again

| Deploy | Result |
|---|---|
| defaults (`98fdb69`) | `ok=129 changed=5 failed=0`. `routes.yaml` has no `attempt_egress`; no `pac-attempt-egress` network or unit. PAC's own validation passes |
| `pac_attempt_egress: true`, `pac_attempt_egress_allow: {claude: [example.com]}` (`98fdb69`) | `ok=130 changed=8 failed=0`. The network is not internal, `isolate=strict`, labelled `attempt-egress-out`, with DNS (the proxies resolve through it), and the deployer's own check of that passed. `routes.yaml` renders `attempt_egress` with the pac image, that network and the allowlist; `EgressConfig.from_routes` reads it back |
| the networked attempt on the deployed settings (`fb4fd58`) | both egress integration tests passed: the fixture's own outbound network, and the deployed one with the deployed image and allowlist. Same results as stage 2.12 |
| defaults again (`fb4fd58`) | `ok=128 changed=5 failed=0`. The unit is gone; the network was removed (PAC's label, no proxy on it); `routes.yaml` has no `attempt_egress` |

The inventory change was the test's own and was reverted (`results/inventory-all.yml.before-egress`).

### Startup cleanup

`Sandbox.reap` used to remove every container labelled `pac.sandbox=1`. Attempt containers
and proxies carry that label, so a sandbox worker restart would have killed live attempts.
It now leaves them to `pac.attempt.reap_abandoned`, which the sandbox worker also runs at
start. It removes only resources PAC labelled and named as an attempt's:
- an attempt container that is not running, older than the 120 s provisioning grace;
- a proxy or network whose attempt container is not running, older than the grace;
- anything an earlier instance of the same launcher owner made, running or not (the launcher
  calls this at its own start).

A running attempt of another owner, anything younger than the grace, and anything without
PAC's labels and names are kept. If cleanup fails, the sandbox worker logs it and still
starts checks.

**The restart test** (`test_pac_attempt_reap_integration.py`, at `98fdb69` and again at
`543034c`):
- Made: an exited attempt with its path, and a path with no attempt (both abandoned once
  old); a running attempt of another owner with its path; a network and a container named
  like an attempt's but without PAC's labels.
- After waiting out the grace: a path still being provisioned.
- `systemctl restart pac-sandbox`. The worker logged "removed 5 abandoned attempt
  resource(s)": the exited attempt, its proxy and network, and the orphan proxy and network.
  The running attempt and its path, the young path, and both look-alikes were still there.
- A launcher started with the running attempt's owner removed that attempt and its path (its
  previous instance's), and kept the rest.
- Nothing was left after the test.

### A defect found on the way (fixed in `543034c`)

At `fb4fd58`, stage 2.10's `test_reap_removes_leftover_sandboxes` failed: Podman 6.1.3
rejects `{{index .Labels "pac.kind"}}` in a `ps` template. The deployed worker had not hit it:
it runs `podman-remote` from the Fedora 44 pac image, which accepted the template. `Sandbox.reap`
now reads `podman ps --format json`, as the attempt cleanup already did.

### Stage 2.10 at `543034c`

82 passed, 2 environmental skips, 0 failed: `test_pac_attempt.py` 13,
`test_pac_attempt_integration.py` 7, `test_pac_attempt_deployed.py` 9,
`test_pac_sandbox_integration.py` 16, the egress unit tests 30 and the cleanup unit tests 7.

**Evidence:** `results/pac-vm-evidence-20261204T044822Z.tgz` (sha256 `0ee0d530…5323`): the
four deploy logs, the egress and restart test logs, both stage 2.10 runs, and the inventory
before the test.

## Stage 2.14: the launcher service (`d1027e3`, then `451f2d4`)

Run 2026-12-04 and 2026-12-05 on the same VM. The inventory adds `pac_attempt_launcher: true`
and `pac_attempt_launcher_image: localhost/pac-test/standin-cli:latest`, a stand-in CLI built
on the pac image (`tests/pac/fixtures/standin-cli`). That change is the test's own and is
**still in place** for the `run_agent` step (`results/inventory-all.yml.before-launcher`).
`nftables.service` is still enabled by hand (stage 2.11).

Command: `sudo PAC_LAUNCHER_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_launcher_integration.py`
(about 3 minutes; it kills the launcher and restarts `pac-sandbox`).

### At `d1027e3`: 4 passed, 1 failed

`test_other_callers_and_bad_requests_are_refused` failed with empty output from a caller. A
probe of each caller separately found two defects:
- **The test's.** Its other-pool caller ran under `systemd-run -p User=2001`. Uid 2001 has no
  passwd entry on the host, so systemd failed the unit (exit 217) before the client ran. The
  caller now runs as root: the cgroup alone has to tell it apart, which is the stronger test.
- **The launcher's.** Root on the host, a root unit in another pool's slot and a plain
  container each received the refusal and then `ECONNRESET`. The launcher refused them before
  reading their request, and a Unix socket closed with unread data resets the peer. A caller
  could lose the refusal line. The launcher now reads the rest of that one request line,
  bounded by `MAX_REQUEST` bytes and 5 s, before closing. A unit test sends a 1 MiB request
  after the refusal: it fails on `d1027e3` with a reset and passes on `451f2d4`.

### At `451f2d4`: 5 passed, 0 failed

Redeploy `--tags pac`: `ok=47 changed=6 failed=0`; the running launcher has the fix. The
probe, repeated five times as root on the host: the refusal, then a clean end, no reset.

| Test | Shows |
|---|---|
| `test_its_own_pool_runs_an_attempt_in_a_container_of_its_own` | the pool's agent worker, over its mounted socket, gets `started`, heartbeats and a result; the attempt ran in its own container with its own scratch home, and the container is gone afterwards |
| `test_other_callers_and_bad_requests_are_refused` | another pool's unit (root), root on the host and a container of uid 2001 with the socket mounted are refused by cgroup; protocol version 2, an unknown model and a workdir escaping the run are refused; no container was made |
| `test_a_caller_disconnect_removes_the_attempt` | the caller leaves after `started`; the container is removed within 30 s |
| `test_a_killed_launcher_comes_back_and_reaps_what_it_orphaned` | `kill -KILL` on the launcher: the caller's connection drops with no result; systemd restarts it; the new instance takes the same lock inode under a new instance ID, logs its startup cleanup before it serves, the orphaned attempt is gone, and a new attempt then runs to a result |
| `test_a_sandbox_restart_while_an_attempt_exits_leaves_the_launchers_attempts` | the sandbox worker restarts as a real attempt exits, past the 120 s grace: the attempt still returns its result; an exited container labelled with the live launcher's instance is kept; the cleanup log names neither |

`pac-sandbox` needed SIGKILL after its 10 s stop timeout during the restart test, at both
revisions. It came back and cleaned up as expected. Not investigated here.

**Stage 2.10 at `451f2d4`, with `test_pac_launcher.py` added:** 71 passed, 2 environmental
skips (the same two as before), 0 failed.

**Evidence:** `results/pac-vm-evidence-20261205T062752Z.tgz` (sha256 `7252f425…6a9e77`): both
deploy logs, both launcher test runs (JUnit XML for `451f2d4`), stage 2.10 log and JUnit XML,
the versions, and the inventory before the launcher was enabled.

## Stage 2.15: `run_agent` through the launcher (`520c6d2`)

Run 2026-12-05 on the same VM, inventory as in stage 2.14 (launcher on, stand-in CLI).
Redeploy `--tags pac`: `failed=0`. The agent worker's command line now ends
`--launcher /run/pac-launcher/launcher.sock`, and it logs "attempts run through the launcher
… not in this worker".

`test_pac_launcher_integration.py`: **7 passed, 0 failed.** The five of stage 2.14, and two
that start an `Attempt` workflow from `pac-control-worker`, through Temporal, onto the
pool's agent worker:

| Test | Shows |
|---|---|
| `test_an_attempt_workflow_runs_through_the_launcher` | the workflow returns `ok` on `codex/a/default`, having tried only it; `logs/implement.log` holds the stand-in's output (uid 2001, its own stdout section); the launcher's journal names the attempt's container, which is gone afterwards |
| `test_a_stopped_launcher_fails_the_attempt_for_the_operator` | with `pac-launcher` stopped, the workflow ends in `error` with `attempt launcher lost: …`, tries no other route, leaves no container; the launcher serves again after its start |

**The router after both** (`results/router-health-520c6d2.json`): `codex/a/default` has 0
failures, no cooling, last status `ok`. The launcher failure was not reported as the
provider's.

A defect found before the VM run, by the new cancellation unit test: `request_attempt`
closed its socket but not the reader made from it, which kept the descriptor open. A
cancelled `run_agent`'s connection stayed open, so the launcher kept the attempt running.
Fixed in `520c6d2`.

**Stage 2.10 at `520c6d2`:** 74 passed (2.14's 71 and the three `run_agent` unit tests), the
same 2 environmental skips, 0 failed.

**Evidence:** `results/pac-vm-evidence-20261205T064634Z.tgz` (sha256 `36fb54af…67c300e`): the
deploy log, the launcher test log and JUnit XML, the router health, stage 2.10 log and JUnit XML.

## Not covered here

- **Confirmed allowlists.** The deployer can render them (stage 2.13), but no CLI's is
  confirmed.
- **A running attempt whose launcher is gone for good.** It is kept until a launcher with its
  owner starts again. Nothing yet launches attempts, so no owner names are assigned.
- **The real CLIs through the proxy.** Login and credential refresh by each CLI through
  `pac.egress` are untested (no real or disposable account on the VM).
- A Squid configuration that refuses a ClientHello without SNI (R8). The owner chose
  `pac.egress` without testing one.
- **`run_agent` through the launcher with a real CLI.** Stage 2.15 used the stand-in. Attempts
  carry no login until step 5, so `pac_attempt_launcher` stays off by default and production
  `run_agent` still runs the CLI in the agent worker. Selected-account login (step 5) is still blocked on the account layout.
- Codex's own bubblewrap sandbox inside an attempt container: no Codex CLI ran.
