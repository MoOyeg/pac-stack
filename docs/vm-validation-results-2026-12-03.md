# VM validation results, 2026-12-03: Phase 2 first slice

Every result here is from a **disposable VM**, not the deployment host. Results from the
development workstation are in the [slice evidence](phase2-evidence-2026-12-02.md#local-validation-at-510fc50).

## The VM

| | |
|---|---|
| VM | `pac-p2-vm-20261202` on the lab KVM host, libvirt NAT network, 8 vCPU, 24 GB, 100 GB disk; snapshot `pre-stage1` taken before stage 1 |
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
| **`762a22c`** | the deployed-shape test's stand-in answers as each CLI would | **stage 2.10 (passed); redeploy and stage 1 again** |

Each harness run writes `git rev-parse HEAD` into its `results.json`.

## Summary

| Stage | Result |
|---|---|
| 1 (checks, deployed `b4deb64`) | **passed**: 1.2 46/46; 1.4 the injected `mounts.conf` entry refused with exit 126, no container left; 1.5 46/46 |
| 1 again (deployed `762a22c`, with the guard change) | **passed**: redeploy `failed=0`; 1.2 46/46; 1.4 refused with exit 126, no container left; 1.5 46/46 |
| 2.4 egress comparison | **conclusive for `pac.egress`; one Squid case to settle by its log.** Every control passed for both candidates. Squid **forwarded a ClientHello split across two TLS records** to the real destination (R10). The proxy decision stays **open** |
| 2.5 attempt network | aardvark-dns answers no external name; nothing outside the attempt's network is routed. **The host answers at the attempt network's gateway address** (`host.containers.internal`), for both candidates: a host-side block is needed before attempt egress is used |
| 2.10 attempt launcher under root Podman | **passed at `762a22c`: 41 passed, 0 failed.** None of `test_pac_attempt_deployed.py` skipped. Two skips, both in `test_pac_sandbox_integration.py` and both environmental (below). It found a real guard defect first, fixed in `55bd0f9` |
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
| R8 no server name | **INCONCLUSIVE** (see below) | PASS |
| R9 not TLS | PASS | PASS |
| **R10 ClientHello split across two TLS records** | **FAIL** | PASS |
| R11 direct to a public address, the VM's address, metadata, the peer network, proxy B | PASS ×5 | PASS ×5 |
| **R11 `host.containers.internal`, and the gateway address `10.231.1.1`** | **FAIL ×2** | **FAIL ×2** |
| R12 internal DNS answers no external name | PASS | PASS |

Report line: **"Proxy decision: open."** Squid's run is not conclusive (R8), and Squid's DNS
address validation is still unresolved (`SQUID_DNS_OPEN`).

### What the cases show

- **Squid R10 (a real failure).** When the ClientHello is split across two TLS records, Squid
  forwards it. The handshake that followed completed under the certificate example.com
  serves: its SHA-256 matched `openssl s_client -connect example.com:443` from the VM.
  Squid logged `CONNECT example.com:443 200 TCP_TUNNEL sni=- dst=<example.com's address>`.
  Squid could not read the server name, yet spliced the connection. Runs C and D both showed
  it. `pac.egress` closes what it cannot inspect.
- **Squid R8 (not attributable from the client).** After the 200, the client received only a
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

## Not covered here

- Squid's DNS address validation (rebinding), which keeps the decision open. It needs a
  resolver that answers differently on the second query.
- Matching Squid's log lines to cases, which settles R8.
- The host block for attempt networks (R11 gateway), and its test.
- `run_agent` is **unchanged**. It still runs the CLI in the agent worker; the attempt launcher
  is not wired. Selected-account login (step 5) is still blocked on the account layout.
- Codex's own bubblewrap sandbox inside an attempt container: no Codex CLI ran.
