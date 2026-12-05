# Phase 2 runtime evaluation: OpenShell v0.1.10 against the Podman launcher

The Phase 2 evaluation gate in [improvements.md](improvements.md#evaluate-the-execution-runtime-before-extending-the-custom-sandbox).
Evaluated on 2026-11-28 against branch `phase1-check-sandbox` at `e64737b`. This document
records evidence. It does not install anything on a deployment host or change any login.

**Decision, 2026-11-28 (owner review):** PAC's Podman launcher (`pac.sandbox`) is the
**provisional** Phase 2 runtime, and the one execution mechanism for checks and agent
attempts. OpenShell v0.1.10 is **not selected on current evidence**. That is not a finding
that it is incompatible with PAC: on this host it never started a sandbox, so its isolation
was not observed at all. The section
[What would reopen the decision](#what-would-reopen-the-decision) lists the evidence that
would justify evaluating it again. Further runtime experiments use a disposable VM, not the
development workstation. The tightened Phase 2 design follows the evidence, in
[Phase 2 design on the Podman launcher](#phase-2-design-on-the-podman-launcher).

**Phase 1 was signed off on 2026-12-01** for a Codex-only scope, with the disposable VM as
the sole validation target, and merged to `main` in PR #1. The revised mount guard passed
46/46 host checks under root Podman with SELinux enforcing. The offline network, timeout,
cancellation, worker-loss and reboot probes passed. [VM results](vm-validation-results-2026-11-30.md)
Any separate deployment host still runs the mount and offline network checks before it takes work.

**Phase 2, first slice (2026-12-02):** steps 1–3 of the
[implementation sequence](#implementation-sequence) moved, without a VM.
[Evidence](phase2-evidence-2026-12-02.md)

Evidence levels in this document:

| Mark | Meaning |
|---|---|
| **T** | tested here, against real containers, with the commands below |
| **S** | read in the source at a pinned release tag (OpenShell v0.1.10, Temporal server v1.32.1) |
| **D** | stated in current primary documentation (linked) |
| **R** | reported in this repository's history, not rerun in this session |
| **U** | unverified: no evidence either way |

## The candidate, pinned

- Repository: `github.com/ai-openshell/openshell`; `NVIDIA/OpenShell` redirects there.
  Apache-2.0.
- Release: **v0.1.10**, published 2026-11-24, tag commit
  `152c59d3178039e3fbb4a5595f9fff7216a6be92`. The previous stable releases came out weekly
  (v0.1.4 on 2026-10-13 through v0.1.9 on 2026-11-17).
- Artifacts used, checked against the release's own `*-checksums-sha256.txt`:
  - `openshell-x86_64-unknown-linux-musl.tar.gz`
    `2467a09d839bb9af43bf1d649d72e77e596578cbd8e567b6e55a0c504c222f5f`
  - `openshell-gateway-x86_64-unknown-linux-gnu.tar.gz`
    `2d609a3fa586aacdd29834f66379bb6ec565549a6dc572285115d2c129d078ac`
- Images the Podman driver pulled: `quay.io/ai-openshell/supervisor:0.1.10` and
  `quay.io/ai-openshell/sandbox:0.1.10`. Both were removed after the experiment.

## Test host

The development workstation, not the deployment host: RHEL 9.6, kernel
`5.14.0-570.28.1.el9_6`, SELinux enforcing, rootless Podman `5.4.0-12.el9_6`, crun 1.21,
netavark 1.14.1, passt `0^20250217`, container-selinux 2.237. Landlock is in the LSM list, at
ABI **5** (RHEL backport; measured with `landlock_create_ruleset(NULL, 0, VERSION)`). That
meets OpenShell's documented requirement of ABI 3 or newer. Only about 4 GB of disk was free,
which limited image-heavy experiments. The same rootless Podman also runs unrelated lab
services, which shaped the stop rule in E2.

The deployment host reported in [improvements.md](improvements.md#deployment-host-validation-2026-11-28)
is different: Fedora 45 with **root** Podman 6.1.3 (R).

## Experiments

All experiments used dummy values and throwaway directories under the session's scratch
directory. No vendor login, real credential or PAC deployment was involved.

### E1: the Phase 1 gaps, against real containers (T)

```sh
# What any container on this host gets from mounts.conf (prints file names; the key's first line only)
podman run --rm --network none registry.fedoraproject.org/fedora:44 \
  sh -c 'find /run/secrets -mindepth 1; head -c 40 /run/secrets/etc-pki-entitlement/*-key.pem'
# The same with the mask the sandbox now adds
podman run --rm --network none --tmpfs /run/secrets:ro,size=4k,mode=0755 \
  registry.fedoraproject.org/fedora:44 find /run/secrets -mindepth 1
# Regression tests: red against the previous launcher, green with the fix
.venv/bin/python -m pytest -q tests/pac/test_pac_sandbox_integration.py \
  -k 'default_mounts or listener_of_the_host'
```

Results:

- A plain container receives the host's entitlement certificate **and its private key**
  (`-----BEGIN PRIVATE KEY-----`), plus `rhsm/` and `redhat.repo`, from
  `/usr/share/containers/mounts.conf` (`/usr/share/rhel/secrets:/run/secrets`).
- With the mask, `/run/secrets` is empty and read-only.
- Against the launcher before this change, `test_the_hosts_default_mounts_are_not_in_a_check`
  failed and listed `/run/secrets/etc-pki-entitlement/…-key.pem` among 14 entries. With the
  change it passes.
- A listener on the host's `0.0.0.0` was probed at `127.0.0.1`, the host's address,
  `host.containers.internal` and `169.254.1.2`. From `--network none`, nothing answered:
  the connection was refused by the container's own loopback, or the network was unreachable.
- From a rootless network created with `isolate=strict`, the same listener **answered** at
  `host.containers.internal` and `169.254.1.2` (pasta's address mapped to the host).

### E2: OpenShell v0.1.10 with rootless Podman (T, failed)

```sh
S=<scratch>/openshell-v0.1.10        # every XDG path below points into it
gh release download v0.1.10 -R ai-openshell/openshell \
  -p openshell-x86_64-unknown-linux-musl.tar.gz -p openshell-gateway-x86_64-unknown-linux-gnu.tar.gz \
  -p openshell-checksums-sha256.txt -p openshell-gateway-checksums-sha256.txt
grep -h -E 'openshell-(x86_64-unknown-linux-musl|gateway-x86_64-unknown-linux-gnu).tar.gz' *checksums* | sha256sum -c -
cat > $S/etc/gateway.toml <<'EOF'
[openshell]
version = 2
[openshell.gateway.auth]
allow_unauthenticated_users = true        # loopback-only experiment
[openshell.gateway.gateway_jwt]           # Ed25519 key made with openssl genpkey, as upstream's e2e does
signing_key_path = "…/signing.pem"
public_key_path = "…/public.pem"
kid_path = "…/kid"
gateway_id = "pac-eval"
[openshell.drivers.podman]
image_pull_policy = "if_not_present"      # second attempt; upstream's e2e config sets the same
EOF
XDG_STATE_HOME=$S/state XDG_CONFIG_HOME=$S/config OPENSHELL_GATEWAY_CONFIG=$S/etc/gateway.toml \
  openshell-gateway --compute-driver podman --disable-tls --bind-address 127.0.0.1 --port 17999 &
openshell gateway add --name exp --local http://127.0.0.1:17999 && openshell gateway select exp
openshell sandbox create --name exp-id2 --from registry.fedoraproject.org/fedora:44 \
  --no-keep --no-tty --timeout 100 -- sh -c 'id; ls /sys/class/net; ls -la /run/secrets; env'
```

What happened, in order:

1. Without any user authentication, the gateway refused to start: "gateway has no user
   authentication configured". Unauthenticated mode needs an explicit opt-in. This is a good
   default.
2. Without `gateway_jwt`, every Podman create failed with "Podman sandbox launch
   authentication is required". The gateway started, but sandboxes could not be launched.
3. With the JWT key, the create ran for 4 minutes and failed: "create sandbox failed: timeout
   after 60s; cleanup after failed create remains pending". The gateway log shows the cause:
   "pull policy is always but image has been referred to by ID", from the driver refreshing
   its runtime image by ID with this Podman. The failure left the `openshell` network, three
   volumes (`…-workspace`, `…-channel`, `…-control`) and a container in `Created` state.
4. After that, **every Podman client on the host hung**, including a plain `podman ps`. They
   recovered only once the socket-activated `podman.service` was stopped.
5. With `image_pull_policy = "if_not_present"`, the driver still logged the same refresh
   failure and fell back to its cached binary. About 30 seconds into creating the container,
   Podman stopped answering again. A watchdog stopped the gateway and `podman.service`, and
   the CLI reported a broken pipe.

No sandbox ever ran, so OpenShell's isolation, credential and lifecycle behavior is
**untested on this host**. The cause of the hang was not isolated further. Upstream tests
rootless Podman on Ubuntu with AppArmor (`.github/actions/setup-e2e-podman`), not on RHEL with
SELinux. Further attempts were stopped because they made a shared Podman unusable.

Cleanup was verified. No `openshell` container, volume, secret or network is left. The two
images and the driver's cache at `~/.local/share/openshell` were removed; that cache was
created outside the scratch directory even though the XDG paths were overridden.
`podman.socket` is back to on-demand.

### E3: what the release actually brokers (S)

The profiles shipped in `providers/` at the v0.1.10 tag are examples. "OpenShell does not
load it; import it explicitly". A new gateway's profile catalog is empty (D).

| Profile | Credential it brokers | Consequence for PAC |
|---|---|---|
| `claude-code` | `ANTHROPIC_API_KEY` / `CLAUDE_API_KEY`, sent as `x-api-key` to `api.anthropic.com` | **API billing only.** It does not handle `/login` subscription credentials or `CLAUDE_CODE_OAUTH_TOKEN` |
| `anthropic` | Console API key. The docs say it is "not a subscription token" (D) | same |
| `codex` | `CODEX_AUTH_ACCESS_TOKEN`, `_REFRESH_TOKEN`, `_ACCOUNT_ID`, `_ID_TOKEN`: ChatGPT OAuth tokens as placeholder environment variables | The Codex CLI reads `auth.json`. Upstream's harness (`scripts/agents/runtime/harnesses/codex/exec.sh`) writes an `auth.json` in the sandbox from the placeholders, with `refresh_token` set to `"gateway-managed-refresh-token"`. `examples/codex-app-server/README.md` moves the real refresh token into gateway-only refresh material (`openshell provider refresh configure … --strategy oauth2-refresh-token`) |
| Antigravity / `agy` | none shipped. The Google profiles are `google-cloud` and `google-vertex-ai`, through ADC (`--from-gcloud-adc`) | no path for the personal keyring login |

`--from-existing` reads environment variables, not credential files (D). Credentials reach
the workload only as HTTP placeholders: there is no documented way to place a credential
file in a sandbox, and injection "does not scrub tokens from upstream responses" (D).

The Podman driver denies bind mounts under enforcement (S, `crates/openshell-driver-podman/README.md`).
The documented exception needs `enable_bind_mounts = true` with resource admission
disabled, and "can bypass workspace isolation and filesystem policy" (D). The workspace is
otherwise filled by upload and download.

### E4: every inherited mount, not only `/run/secrets` (T)

```sh
# The mount points a sandbox-shaped container really has (rootless, --read-only, --network none)
podman run --rm --network none --read-only --tmpfs /tmp:rw,size=16m,mode=1777 \
  --tmpfs /run/secrets:ro,size=4k,mode=0755 --userns=keep-id -v "$PWD/repo:/var/lib/pac/runs/r1/repo:z" \
  registry.fedoraproject.org/fedora:44 sh -c 'while read -r _ _ _ _ mp _; do echo "$mp"; done < /proc/self/mountinfo'
.venv/bin/python -m pytest -q tests/pac/test_pac_sandbox_integration.py -k nobody_asked
```

- **What a container has.** `/`, `/tmp`, `/run`, `/var/tmp`, `/run/.containerenv`,
  `/run/secrets`, `/etc/{hosts,hostname,passwd,group}`, mounts under `/proc`, `/sys` and
  `/dev`, and the checkout. Nothing else.
- **The guard.** A mask can only cover a path known in advance, and a `mounts.conf` entry
  can name any destination. So the check container's first process
  (`src/pac/sandbox_guard.sh`) reads its own mount table and refuses to run the check
  (exit 126) unless every mount matches by destination, filesystem type, source root,
  options and private propagation. The full rules are under
  [Mounts](#mounts-inherited-and-required-per-container).
- **The test.** An extra mount at `/etc/pki/pac-inherited`, holding a sentinel, stops the
  check: it does not run, and the sentinel never appears. The same sandbox without that
  mount runs the check.
- **What the test does not cover.** The mount was injected as an extra volume. This host's
  rootless Podman ignored a `default_mounts_file` set through `CONTAINERS_CONF_OVERRIDE`,
  and its user `mounts.conf` is shared with other containers, so a real `mounts.conf` entry
  elsewhere was not tested. `tools/validate-sandbox-host.sh` covers that on the deployment
  host.
- **Not yet observed under root Podman with SELinux.** If root Podman adds a mount point
  outside this list, every check fails closed with "refused to run the check". Run the host
  script on a disposable VM before deploying.

## Comparison

| Requirement | Podman launcher (baseline) | OpenShell v0.1.10 |
|---|---|---|
| Runs on PAC's deployment model (root Podman, quadlets, uid 2001:2000, `pac-agents.slice`, SELinux) | Checks: yes (R: 41 host checks; T: rootless suite). Agents: not built yet | Podman support is documented as "rootless local and workstation workflows" (D); root Podman is not documented (U). It did not start a sandbox on RHEL 9.6 with SELinux and rootless Podman 5.4 (T) |
| Attempt and account isolation | One container per check, with only the run's checkout, mounted after `verify_source` (T, R). Extending this to attempts and selected-account mounts is Phase 2 work | Per-sandbox containers plus Landlock and seccomp (D); untested (U) |
| Read-only reviewer/scout source | Podman `:ro` volume, enforced by the kernel. Not built yet; the mechanism is the same one Phase 1 uses for the runs directory in `pac-sandbox` (R) | Landlock `read_only` paths (D). The default is `best_effort` and can skip paths unless set to `hard_requirement` (D). Untested (U) |
| PAC's checkout model | Host bind mount of `runs/<run>/repo` with the git metadata kept outside it (Phase 1) | Bind mounts denied under enforcement (S). The upload/download model would need a new copy-back step that the scope checks must then trust; not designed |
| Control-plane and host network denial | `none`: nothing reachable (T, R). Agents need egress, so `isolated` still reaches host listeners (T rootless; documented for root) | Workload `network=none` with all egress through a policy proxy (S, D). Loopback, link-local and `0.0.0.0` are always blocked as destinations (D). Default-deny `network_policies` with per-binary and per-endpoint rules (D). Untested (U). **This is OpenShell's strongest documented advantage** |
| Cancellation and cleanup | Container removal is confirmed or raised; timeout and cancel are tested with real Podman (T, R) | `sandbox delete` (D). Documented gaps: "the pending flag can remain indefinitely"; the supervisor freezes the agent on disconnect (D). Failed-create leftovers and a hung Podman were observed (T) |
| Resource limits | memory, pids, tmpfs size, cgroup parent (T, R) | `--cpu`, `--memory`, pids default 2048 (D); disk limit not documented (U) |
| Secret exposure | No PAC credential in checks (T, R). `/run/secrets` masked, and any other inherited mount refused by the mount guard (T, rootless; not yet under root Podman). Phase 2 selected-account files would be readable by the attempt (fallback) | Placeholders for HTTP credentials (D). Not for files. Tokens returned in upstream responses are not scrubbed (D), so the access token from a Codex refresh would reach the sandbox (U, inferred) |
| Refresh persistence | The CLI's own refresh, writing into the selected account's directory; needs account-level serialization (design below) | Gateway-side refresh strategies (D). Codex only through the example above. Claude subscription and agy have none (S) |
| Operational complexity | Existing quadlets and Ansible role; one privileged worker (socket) | A new service: a gateway with a SQLite database (one process only, D), a JWT signing key, a key-encryption key, TLS/mTLS or OIDC for clients, profile imports, supervisor and sandbox images, and weekly releases. All of it would sit beside Temporal, OpenBao and Podman |

## Authentication, per CLI and mode

Current modes stay as they are: PAC forces Codex's ChatGPT login (`forced_login_method="chatgpt"`
in `pac.agent.argv`), and the Claude and agy routes use whatever subscription login is in the
shared agent home. Nothing below switches a route to API billing.

| CLI and mode | Brokered (secret never in the attempt)? | Readable selected-account fallback | Status |
|---|---|---|---|
| Claude, subscription `/login` | No. OpenShell has no profile for it (S). The docs do not say whether a subscription login can be refreshed through a proxy (D: silent) | `.credentials.json` (mode 0600) under the account's `CLAUDE_CONFIG_DIR` (D). Readable and refreshable by the attempt. Concurrent refresh by several attempts is not documented (U) | **Unverified.** Needs a real-login test (below) |
| Claude, subscription `claude setup-token` | Possibly, with a custom profile that sends `CLAUDE_CODE_OAUTH_TOKEN` as a bearer placeholder. Untested; no such profile ships (U) | `CLAUDE_CODE_OAUTH_TOKEN` in the attempt's environment: a one-year token on the subscription, nothing refreshes it (D). Revocation: not documented (U) | **Candidate preferred mode** for Podman (no shared mutable file). Unverified |
| Codex, ChatGPT login | Only through upstream's example: refresh in the gateway, an `auth.json` with placeholders in the sandbox (S). Unverified for `codex exec` with `forced_login_method="chatgpt"` (U) | `auth.json` under the account's `CODEX_HOME` (D). The vendor scopes this to "trusted private automation", one `auth.json` per serialized job stream, not shared across concurrent jobs, and "Do not use this workflow for public or open-source repositories" (D) | **Supported only for private repositories with one attempt at a time per account**, once tested. Public repositories: unsupported |
| Antigravity, personal Google login | No (S: no profile) | The OS keyring (Secret Service over D-Bus on Linux) (D). Where today's container login stores it is not known (U). Never mount the host's keyring or D-Bus | **Deferred from Phase 2** (owner decision, 2026-12-05). When taken up, first inspect (file names only) what `agy` wrote into the shared agent home on the deployment host |
| Antigravity, enterprise ADC | OpenShell `google-cloud` with `--from-gcloud-adc` keeps the ADC refresh token out of the sandbox (D); untested (U) | The ADC file with `AGY_ADC_AUTH=true` (D); it contains a refresh token | Separate mode with its own project and entitlements. Not a conversion of the personal login. Unverified |

Sources: [Claude Code authentication](https://code.claude.com/docs/en/authentication),
[Claude Code environment variables](https://code.claude.com/docs/en/env-vars),
[Codex authentication](https://learn.chatgpt.com/docs/auth),
[Codex CI/CD authentication](https://learn.chatgpt.com/docs/auth/ci-cd-auth),
[Antigravity authentication](https://antigravity.google/docs/install?tab=cli),
[Antigravity headless](https://antigravity.google/docs/cli/headless/),
[Antigravity enterprise](https://antigravity.google/docs/enterprise),
[OpenShell providers](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/providers/overview.md),
[OpenShell profiles](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/providers/profiles.md),
[OpenShell runtimes](https://docs.nvidia.com/openshell/v0.1.10/how-it-works/sandboxes/runtimes.md),
[OpenShell support matrix](https://docs.nvidia.com/openshell/v0.1.10/about/support-matrix.md),
[OpenShell architecture](https://docs.nvidia.com/openshell/v0.1.10/about/architecture.md).
All were read on 2026-11-28.

## Why Podman is selected provisionally, and OpenShell is not selected

These are reasons on current evidence. None shows that OpenShell cannot work for PAC.

1. **OpenShell's main advantage, brokered credentials, does not cover the modes PAC must
   keep.** Its Claude profile is API-key only. It has nothing for agy's personal login. For
   Codex, the only path is an example that hands the CLI a synthesized `auth.json`. Adopting
   OpenShell would either switch billing modes, which is ruled out, or still rely on readable
   fallbacks.
2. **Its supported deployment shape does not match PAC's.** Podman support is documented for
   rootless workstation use. PAC runs root Podman with fixed uids, a shared cgroup slice and
   SELinux. Bind mounts of the run checkout are denied under enforcement, and PAC's Phase 1
   scope and git-metadata design depends on them.
3. **It did not run here, and it disrupted the host's Podman twice (T).** The cause was not
   isolated. It may be specific to this RHEL 9.6 workstation with rootless Podman 5.4, or to
   the experiment's configuration. A disposable VM of the deployment OS is where to find out.
4. **It adds a stateful service** with its own keys, database and authentication, on a weekly
   release cadence, and none of it replaces Temporal, OpenBao or Podman.

What PAC gives up by this choice is OpenShell's per-binary, per-endpoint egress proxy. Phase 2
still needs egress control of its own, because agents must reach their providers and the
plain `isolated` network reaches the host. The sequence below makes that an explicit step.

## What would reopen the decision

OpenShell (or a later release) is worth evaluating again only with all of the following:

1. A sandbox created and torn down repeatedly with **root** Podman and SELinux enforcing, on
   the deployment OS (Fedora 45 / RHEL 9 or 10), without disturbing other Podman clients.
   Alternatively, a supported driver for that shape.
2. A way to give a sandbox the run checkout read-write (implementer) or read-only (reviewer)
   that does not need `enable_bind_mounts` with admission disabled. Or a copy-in/copy-out
   design that PAC's scope checks can verify.
3. A brokered mode, demonstrated with a real login, for at least Claude subscription
   (`/login` or `setup-token`) and Codex ChatGPT `codex exec`. The demonstration must show
   that no raw token reaches the sandbox's environment, files, output or Temporal history,
   including after a refresh.
4. The egress proxy denying the host's listeners, Temporal and the gateway, with a real probe
   like E1.

## Phase 2 design on the Podman launcher

Proposed unless marked *implemented*. The Phase 2 acceptance criteria in improvements.md
still apply.

### Three words used strictly

Every boundary claim in this design, in the docs and in PAC's own output uses one of these:

| Term | Meaning | Example today |
|---|---|---|
| **Proven isolation** | A real-container test on the deployment host's configuration (root Podman, SELinux) shows the access fails, and the test is in the suite or the host script | none yet for Phase 2; for checks, `network none` (R: host run; T: rootless) |
| **Tested locally** | The same kind of test, run only with rootless Podman (or real loopback sockets, or the pinned Temporal server) on a development host | `/run/secrets` mask, mount guard, `none` against the host's listeners, `CredentialRef` resolution, the egress proxy's destination enforcement, the Temporal authorization matrix |
| **Acknowledged exposure** | A path known to be open, accepted by the operator explicitly, and reported as *not isolated* wherever the setting appears | `pac_sandbox_network: isolated` with `pac_sandbox_network_accept_host_exposure: true`; a readable selected-account login file (below) |

What is *implemented* to keep these apart:

- `Sandbox.from_routes` refuses any network but `none` unless `routes.yaml` says
  `host_exposure_acknowledged: true` (rendered from the inventory flag). Before, only the
  deployer checked it; now a hand-edited `routes.yaml` is refused too.
- `Sandbox.isolation()` reports `network none: no network (isolated)`, or
  `NOT isolated -- the host's listeners are reachable; exposure acknowledged by the operator`.
  The sandbox worker logs it at start.
- An acknowledged exposure never becomes proven isolation just because time passes. Only the
  test named in the plan moves it, run on the deployment host.

### Attempts

- **One container per attempt.** The agent worker keeps its Temporal connection and stops
  executing the CLI in its own process. It asks the launcher (the `pac-sandbox` worker, or a
  sibling with the same socket privilege) to run the attempt in a container, built like a
  check's:
  - mounted only after `verify_source`;
  - read-only root, no capabilities, in `pac-agents.slice`;
  - an empty `/run/secrets`;
  - the mount guard, with the attempt's own expected mounts (next section).
- **The activity interface stays the same.** `run_agent`'s parameters and result are
  unchanged, so workflow history stays replay-compatible. If a field must be added, it gets a
  default. If workflow code changes, it goes behind `workflow.patched`.
- ***Implemented, not wired* (2026-12-02): `pac.attempt`.** `AttemptLauncher` builds the
  attempt's container through the same `Sandbox.container_argv` and `Sandbox.supervise` as a
  check. `AttemptSpec.from_agent_params` takes `run_agent`'s parameters unchanged, and a test
  pins the fields of `AgentParams` and `AgentResult`. `pac.agent.outcome` classifies a CLI's
  output on both paths. It differs from the table below in three ways, each narrower than the
  table:
  - **Scratch** is the container's own `/tmp` tmpfs, bounded by `tmp_size`. It is not a host
    directory. HOME and the temp-file variables point there. No other attempt can see it, and
    it goes with the container. The du budget still covers the checkout, and the free-space
    floor still applies.
  - **The prompt** stays a CLI argument, as today. It is not a mounted file.
  - **The transcript** is the CLI's stdout and stderr, which the launcher captures and writes
    to the run's log. The attempt has no writable transcript mount.

  So an attempt's only host mount is its checkout: read-write for an implementer, read-only
  (`:ro`) for a reviewer or scout. The guard then runs as `pac-sandbox-ro`, and it refuses to
  start anything unless the checkout's mount really is `ro`. The network is `none`, and the
  launcher refuses any other until attempt egress exists. The route's `CODEX_HOME` and
  `CLAUDE_CONFIG_DIR` are dropped: they name the shared agent home, which is never mounted. A
  leftover container from an earlier try of the same attempt is removed before the next try
  starts.

### Mounts: inherited and required, per container

*Implemented for checks* (`src/pac/sandbox_guard.sh`, run by `pac.sandbox`):
- the `/run/secrets` mask;
- the checkout mounted `nosuid,nodev`;
- the mount guard, below;
- in the host script, the `mounts.conf` entries and any `default_mounts_file` override.

**Execution order.**
1. The launcher calls `verify_source` on the run directory, then runs `podman run`.
2. Podman, crun and the host's configuration (`containers.conf`, `mounts.conf`, OCI hooks)
   create the container with every mount it will ever have.
3. The image's `/bin/sh` starts as the container's process. `--entrypoint /bin/sh` makes sure
   no image entrypoint runs first.
4. The guard reads `/proc/self/mountinfo` and decides.
5. Only then: the umask, `mkdir` for HOME, and `exec` of the check.

Nothing from the checkout runs before step 5. The container's working directory is the
checkout, but `sh -c` reads nothing from it.

**Trusted dependencies.**

| Dependency | Why it is trusted, or how it is constrained |
|---|---|
| the kernel's `/proc/self/mountinfo` | written by the kernel; `/proc` itself is validated as a `proc` filesystem |
| the image's `/bin/sh`, as a POSIX shell | the deployer builds `pac_sandbox_image`, and the root filesystem is read-only. The guard uses builtins only (`read`, `case`, `test`, `printf`, `exit`, `for`), nothing from `PATH` |
| the environment `sh` starts with | the launcher's allowlist plus the operator's `sandbox.environment`. Dynamic-loader and shell-startup names are refused there (`LD_*`, `GLIBC_*`, `MALLOC_*`, `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `PS4`, `IFS`, `CDPATH`, `GCONV_PATH`, `NLSPATH`, `HOSTALIASES`, `LOCALDOMAIN`, `RES_OPTIONS`, `BASH_FUNC_*`) |
| Podman, crun, conmon, SELinux policy, `containers.conf`, `mounts.conf`, OCI hooks | host configuration, root-owned, trusted and not verified. The guard sees the mounts present when it runs. It cannot see what a hook does otherwise, or anything a poststart hook does after the guard has looked |
| `podman_args` from `routes.yaml` | an allowlist: only `--userns=keep-id`. A denylist missed `-v/src:/dst`, `--ipc=host`, `--privileged` and `--env LD_PRELOAD=…` (review finding) |
| the container's namespaces | stated by the launcher (`--ipc`, `--pid`, `--uts`, `--cgroupns` `private`), so `containers.conf` `ipcns=host` or `pidns=host` cannot give a check the host's `/dev/shm` or processes |

**Why nothing inside the container can change the mounts after the guard looks.** The
container has no capabilities and `no-new-privileges`. Every mount must be private: a
`shared:` or `master:` propagation field is refused, so a mount made on the host later cannot
propagate into the container. Host-side actors (hooks, root on the host) are trusted, not
excluded.

**What it validates, for each mount** (destination, filesystem type, source root, options):

| Destination | Must be |
|---|---|
| `/` | `overlay`, `ro` |
| `/tmp`, `/run`, `/var/tmp`, `/dev/shm` | `tmpfs` from its own root, `nosuid,nodev` |
| `/run/secrets` | `tmpfs`, `ro`, empty |
| the checkout | its source root is a suffix of the host path the launcher mounted (`…/<run>/<dir>`); `nosuid,nodev` |
| `/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf`, `/run/.containerenv`, `/etc/passwd`, `/etc/group` | from Podman's own `overlay-containers/<id>/userdata/<same name>` |
| `/proc`, `/sys`, `/sys/fs/cgroup`, `/dev`, `/dev/pts`, `/dev/mqueue` | `proc`, `sysfs` (ro), `cgroup2` (ro), `tmpfs`, `devpts`, `mqueue` |
| `/dev/null`, `/dev/zero`, `/dev/full`, `/dev/tty`, `/dev/random`, `/dev/urandom` | a `devtmpfs` bind of that same device; `/dev/console` a `devpts` |
| Podman's masked paths (`/proc/acpi`, `/proc/kcore`, `/proc/keys`, `/proc/scsi`, `/proc/timer_list`, `/sys/firmware`, `/sys/fs/selinux`, and the rest of its list) | `ro`, and an empty `tmpfs` (root `/`) or `/dev/null` |
| Podman's read-only paths (`/proc/asound`, `/proc/bus`, `/proc/fs`, `/proc/irq`, `/proc/sys`, `/proc/sysrq-trigger`) | `ro`, the same `proc` subtree bound over itself |
| anything else under `/proc` or `/sys` | refused |
| `/etc/crypto-policies/back-ends` (FIPS hosts) | from `…/crypto-policies/back-ends/FIPS`, `ro` |
| anything else, or a path with escaped characters | refused |

**Tests:**
- (T, rootless) each kind of unexpected mount stops the check, which never runs: an extra
  volume, a checkout from another source, a checkout without `nosuid,nodev`, a checkout
  mounted `rslave`. All 18 sandbox integration tests pass with the guard in place.
- (Unit, no container) the guard script against synthetic mount tables:
  - the mount table a rootless check really had passes;
  - each of these is refused: a host tmpfs at `/sys/kernel/x`, a `proc` mount with another
    root, a masked path with a source, a device bind from `xfs`, a shared mount, a checkout
    from elsewhere or without `nosuid,nodev`, a `/run/secrets` with a source or contents, and
    an escaped path.

**Known residual, by design of a destination check.** A whole host tmpfs mounted by
`containers.conf` `volumes=` at `/tmp`, `/run`, `/var/tmp` or `/dev/shm` would look like
Podman's own. The launcher's `--tmpfs /tmp` and the explicit namespaces cover the common
cases, and the host script reports any `volumes=` entry and any host namespace setting in
`containers.conf`.

**Not yet seen:** root Podman with SELinux, `podman-remote`, a FIPS host. The first run of
`tools/validate-sandbox-host.sh` on the disposable VM shows whether root Podman's mounts pass
the guard. If they don't, every check fails closed until the table is corrected.

For attempts and the other containers, this table is the expected set the guard (or, for the
long-lived quadlets, the host script) must enforce:

| Container | Required mounts | Required credential mounts | Never |
|---|---|---|---|
| check (implemented) | the checkout (rw, `nosuid,nodev`) | none | anything else: Podman socket, git metadata, another run, any account, `/run/secrets` content |
| attempt, implementer | checkout (rw), attempt scratch (rw), prompt (ro), transcript directory (rw) | the selected account only: its directory at that CLI's home path, or Podman secrets from `credentials_for(route, app, "attempt")` (environment, not a mount) | another account, the shared `agent-home`, the host keyring or D-Bus, the Podman socket, the runs directory, git metadata, `/etc/pac` |
| attempt, reviewer or scout | checkout (**ro**), scratch (rw), prompt (ro), transcript (rw) | the same, selected account only | the same, plus any writable source |
| login (`pac-stack login --account`) | none | that one account's directory (rw) | checkout, runs, other accounts, keyring or D-Bus |
| agent queue worker (quadlet) | `/etc/pac` (ro) | its Temporal client credential (after step 3) | account directories (after migration), runs and tmp (after attempts move out) |
| sandbox launcher (quadlet) | `runs/` (ro), Podman socket | its Temporal client credential | any account, any PAC application secret |
| control worker (quadlet) | runs, state, mirrors, tmp | tracker key, publisher credentials, Temporal client credential | account directories |

The agent queue worker still mounts `runs`, `tmp` and the shared `agent-home` until attempts
move into their own containers. That is the current, unproven state, not an exposure the
operator acknowledged.

### Secret exposure: prevention first, output scanning last

Each layer below must hold on its own. The last layer exists only for when one above fails.

1. **Not present.** An attempt never receives:
   - PAC's credentials (tracker, publisher, Temporal, OpenBao);
   - another account's login;
   - the host's credentials.

   Enforced by:
   - the per-container expected mounts above (the guard refuses anything else);
   - the environment allowlist;
   - no network path to the stack's services.
2. **Configuration in history: an explicit non-secret schema; credentials only by reference**
   (*implemented*).
   - `routes.yaml` `environment` is copied into every run's parameters, and so into history.
     It is no longer a free-form map. It accepts only the settings in
     `config.ENVIRONMENT_SCHEMA`, each of a kind that holds no credential:
     - a path: `HOME`, `TMPDIR`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_TMPDIR`;
     - a list of paths: `PATH`;
     - a locale: `LANG`;
     - a 0/1 flag: `DISABLE_AUTOUPDATER`.

     Unknown names are refused. Values are checked against their kind, and a value shaped like
     a token is refused even where its kind would allow it.
   - A credential is configured only as a reference, `config.CredentialRef`, on its login in
     `routes.yaml`: `{secret, env, apps}`. A `value` field is refused. Only targets that keep
     the login's billing mode are accepted: today `CLAUDE_CODE_OAUTH_TOKEN` for Claude.
     `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `GEMINI_API_KEY` are refused.
   - **Which containers may receive one** (`Routes.credentials_for`, the launcher's only way
     to them): attempt and login containers. A check is refused (`PermissionError`), and the
     check's `podman run` has no way to add a `--secret` (tested).
   - **Who authorizes the secret name: the operator, never a repository.**
     - `routes.yaml` is rendered by the deployer from the inventory.
     - The name is not a free choice: it must be `pac-account-<cli>-<account>` of the login it
       is configured on. So no entry can name another login's secret, or any other Podman
       secret (publisher, tracker, database). Tested with both.
     - A repository's `pac.yaml` may choose among configured routes (an existing, permitted
       override). But an attempt receives a login's credential only when its app is on that
       credential's `apps` list; otherwise `credentials_for` refuses.
   - References stay on the launcher's host. A run's parameters carry the route, and the
     launcher looks up that login's references itself; the test shows a run's parameters
     don't contain them.
   - **What "PAC never reads the value" does not mean.** The value is in the receiving
     container's environment. Anything that runs there can read it and print it to output that
     reaches history, the tracker or a commit. That is the acknowledged exposure of layer 3,
     narrowed by layer 4, not prevented.
   - **Resolved by Podman, not by PAC.** `Sandbox.secret_args` produces
     `--secret <name>,type=env,target=<variable>`. Podman reads its own store at container
     start. A real-Podman test shows:
     - the value arrives in the container's environment;
     - the value appears nowhere in PAC's arguments;
     - a missing secret stops the container with exit 125 before anything runs.
   - **Not wired into attempts yet** (step 4). Checks get no credentials.
   - **What this covers.** Credentials from PAC's configuration. It does not cover content:
     work-item text, agent replies and check output reach history as written. A credential
     someone pastes into a work item, or one an attempt can read and then echoes, is covered
     only by layers 3 and 4. The 29 control activities that take plain dicts carry run data
     built from those sources; they have no field schema of their own.
3. **Present, but scoped.** The CLI's own login is readable inside its attempt; this is an
   acknowledged exposure, one per mode in the authentication table. It is limited to:
   - the selected account;
   - the shortest lifetime the mode allows (setup-token is a year, not refreshed; Codex
     refresh tokens are long-lived);
   - private repositories, where the vendor requires it (Codex);
   - one attempt per account, for modes that write a refreshed file;
   - egress to that CLI's provider names only (network policy below), which limits where a
     token can be sent, not what is sent to the provider.
4. **Output gates, as defense in depth.** Fail-closed checks on the channels PAC controls. They
   match **token formats** (`sk-ant-`, `eyJ…` JWTs, private-key blocks and the like), not
   exact values: PAC never holds the values (layer 2), and that matters more.
   - Before `commit_push`, the control worker refuses to publish a diff that contains a token
     format.
   - The launcher checks every result, transcript and error tail. A match fails the attempt
     with "credential in output" instead of redacting and carrying on.
   - Logs are redacted as a last resort.
   - Formats miss tokens that don't look like tokens. That is why this layer is last.

### Temporal: authentication and authorization

**Not decided.** The owner has approved neither a custom server build nor namespace-wide
Writer permissions. This section gives the evidence for that decision.

**Reproducible matrix (T, real server).**

```sh
.venv/bin/python tools/temporal-authz-matrix.py --out <dir>                 # ~10 minutes, containers
.venv/bin/python tools/temporal-authz-matrix.py --compare <dir>/matrix.json   # re-check a saved run
```

- **What it runs.** The server image PAC pins
  (`temporalio/server:1.32.1@sha256:acecbab5…`, read from `common/defaults`), on loopback with
  in-memory SQLite, on the development workstation. All PKI and tokens are throwaway. The
  exact configuration, commands, versions, and expected versus observed results (0
  mismatches) are in [temporal-authz-matrix.md](temporal-authz-matrix.md). Every finding
  below holds for that configuration, not for Temporal in general.
- **Provisional.** The harness's reading of `DEADLINE_EXCEEDED` changed after the recorded
  run. Until the revised harness runs again, every "allowed" cell outside the three poll rows
  is provisional. `DENIED` and refused cells are not affected by that change.
- **The deployment options it compares:**
  - A: no TLS, no authorizer (PAC today);
  - B: frontend mTLS only;
  - C: mTLS plus the built-in JWT claim mapper and default authorizer.
- **For each identity:**
  - PAC's normal worker lifecycle: a control worker hosts the workflows; a pool worker polls,
    heartbeats, sends the Router its `admit` Update and its `report` SignalWithStart, and
    completes the run;
  - 14 single calls, including the negative probes.
- **Full output:** [temporal-authz-matrix.md](temporal-authz-matrix.md).

| Identity (option) | Lifecycle | Reads | `admit`, `report` | Operator Update/Signal, Start, Cancel, Terminate | Poll `pac-control`, `pac-sandbox` |
|---|---|---|---|---|---|
| anyone who reaches the port (A, PAC today) | ok | allowed | allowed | **allowed** | **allowed** |
| any certificate holder (B) | ok | allowed | allowed | **allowed** | **allowed** |
| no client certificate (B) | refused (TLS) | refused | refused | refused | refused |
| `default:write`: control worker, and what a pool worker needs (C) | ok | allowed | allowed | **allowed** | **allowed** |
| `default:worker`, the built-in worker role (C) | fails | DENIED | DENIED | DENIED | DENIED |
| `default:read`: Temporal UI (C) | fails | allowed | DENIED | DENIED | DENIED |
| write on another namespace only (C) | fails | DENIED | DENIED | DENIED | DENIED |
| certificate, no token (C) | fails | DENIED | DENIED | DENIED | DENIED |

**What the matrix shows, in the tested configuration:**
- **B authenticates but does not authorize.** Every holder of a certificate can make every
  call.
- **Under C, the pool worker's lifecycle needed `write`, and `write` covers the whole
  namespace.** The same token that let it complete its activities let it:
  - terminate the Router;
  - pause routes with `set_availability`;
  - start runs;
  - poll the control and sandbox queues, taking their tasks.
- **The `worker` permission was denied every call tried,** `DescribeNamespace` included,
  with the built-in JWT claim mapper and default authorizer. That matches the source's role
  order. Other authorization modes were not tested.
- **A role on another namespace gave nothing in `default`.**
- **Two deployment observations, each limited to this configuration:**
  - With frontend mTLS and authorization, and the default services only, the server's worker
    service could not reach a frontend, and the server exited about three minutes after
    starting. Starting `internal-frontend` as well avoided that. Other ways to give the
    system worker access were not tried.
  - Without an authorizer and without `--allow-no-auth`, 1.32.1 starts, with a warning that
    future versions will require the flag. PAC's unit starts it this way today.

**What each PAC identity calls** (from the code; the allowlist any narrowing option has to
express):

| Identity | Temporal calls |
|---|---|
| control worker | everything on `pac-control` (workflows, activities); starts and updates the Router; lists runs |
| sandbox launcher | poll, heartbeat and respond on `pac-sandbox` only |
| agent pool worker | poll, heartbeat and respond on its own pool queues; Update `admit` and SignalWithStart `report` on `pac-router`; read its update's result |
| control API | Query `route_state`; Update `set_availability` |
| `pac-stack pac`, operators | start `WorkItemRun`; signal `ruling`, `move`, `stop`, `retry`; Router `refresh` and `clear`; queries |
| Temporal UI | read-only |
| maintenance pruner | list and delete closed workflows |

**Deployment options compared.**

| Option | What it constrains | Supported as | PAC changes | Ongoing maintenance |
|---|---|---|---|---|
| A: as today | nothing | built in (deprecated without `--allow-no-auth`) | none | add `--allow-no-auth` before an upgrade requires it |
| B: mTLS | who can connect | built in | TLS settings in every `Client.connect`; certificates for every process and the UI | a CA (OpenBao PKI is a candidate); issuing, rotating and revoking certificates (no CRL check found: rely on short lifetimes); the UI's TLS |
| C: B + JWT roles | outsiders; read-only UI; nothing among PAC's own components, which all need `write` | built in; needs `--service internal-frontend` | B, plus a token for every process, refreshed before expiry (the SDK's `api_key`; rotation without reconnecting is unverified) | B, plus a signing key and JWKS, token issuance and refresh, and the internal frontend |
| C + separate namespaces | pool workers get `write` only on an agents namespace; the Router, control queue and runs stay out of reach | built in (namespaces); crossing them needs Temporal Nexus or a control-side relay | **large**: attempts become work in the agents namespace; admission and reports move to the control side; patched workflow changes and replay tests | C, plus a second namespace and the Nexus endpoint or relay. Nexus on 1.32.1 with Python SDK 1.34 is unverified |
| Custom authorizer and claim mapper | exactly the per-identity allowlist (API, queue, workflow ID, update and signal name) | **a custom server build** | B, or B + identity from the certificate | **highest**: a Go build of Temporal for every upgrade and security patch, its own image supply chain, tests of the policy against each release. Not approved |
| gRPC proxy (e.g. Envoy) with mTLS identity and RBAC on method names | method per identity only: it cannot tell `admit` from `set_availability`, or `pac-control` from a pool queue, without reading the request (external authorization: custom code again) | off-the-shelf proxy | B, and clients connect through the proxy | a proxy and its RBAC policy, on Temporal's API surface for each upgrade. Untested |

**Recommendation: option C, adopted in two steps (B, then C). Not implemented; it awaits the
owner's decision.**

- **What it gives:**
  - clients without a certificate from PAC's CA are refused (tested);
  - the Temporal UI and other readers get read-only access (tested);
  - identities are attributable;
  - no server fork.
- **What it does not give: least privilege among PAC's own components.** The control worker,
  the agent pool workers, the sandbox launcher, the control API and operator tools would each
  hold namespace `write`. In the tested configuration that allowed every operator call.
  - **This is a proposed tradeoff, not an accepted exposure.** The owner has not approved
    namespace-wide `write`. If approved, it is recorded as an acknowledged exposure *then*.
  - **Residual risk, even with every attempt isolated.** Isolating attempts lowers the chance
    that a trusted component is compromised. It does not narrow what one can do if it is.
    A compromised control worker, sandbox launcher, pool worker or control API can, in the
    namespace:
    - start, signal, cancel, terminate or reset any run;
    - change the Router's routes and admission;
    - take tasks from any queue and answer them with forged results.

    The sandbox launcher is root-equivalent through the Podman socket regardless.
- **Rollout, two steps, after attempts leave the pool workers.** Today a pool worker runs the
  agent CLI in its own process, with the agent's commands. So no Temporal credential may be
  issued to it until attempts run in their own containers (sequence step 4). After that, the
  pool worker runs only PAC's code; the attempt container has no credential and no route to
  Temporal.
  1. **B, mTLS.** Certificates for the control worker, the sandbox launcher, the control API,
     operator tools, the UI, the pruner, and the pool workers (only once attempts leave them);
     then the frontend requires them.

     mTLS is authentication only. It refuses a client without a certificate, but it cannot
     stop a certificate from being issued to, or mounted into, the wrong process. The
     ordering is therefore enforced by deployment checks (proposed, not implemented):
     - the deployer fails, before issuing or mounting any Temporal credential, if any agent
       pool worker still runs attempts in its own process. That is a single setting naming
       the attempt runtime, asserted like the sandbox network today;
     - the units it renders give Temporal credentials only to the components listed above;
     - `tools/validate-sandbox-host.sh` gains a check: no container that runs agent or
       repository commands (attempts, checks, pool workers while they still run CLIs) has a
       Temporal certificate, key or token in its mounts, secrets or environment;
     - a rejection test: a client presenting no certificate is refused (the matrix harness,
       option B).
  2. **C, roles.** Tokens: `read` for the UI; `write` for each PAC component; the
     `internal-frontend` service; rejection tests from the matrix harness.

  Each step is its own deployment, with rollback to the previous one.
- **Cost:**
  - a CA, plus issuing, rotating and revoking certificates, relying on short lifetimes (no
    revocation check was found);
  - a JWT signing key and JWKS, with token issuance and refresh in every PAC process;
  - TLS and token settings in every `Client.connect` and in the UI;
  - the `internal-frontend` service, and an `--allow-no-auth`-free unit;
  - a rerun of the matrix harness on every Temporal upgrade.
- **Why not the alternatives now:**
  - a custom authorizer would give exact per-identity rules, but adds a server build to
    maintain for every Temporal release;
  - separate namespaces would narrow pool workers without a fork, but need a large workflow
    redesign;
  - a method-level gRPC proxy cannot distinguish the calls that matter.

  Any of them can follow later if the tradeoff is not accepted. None is being explored now.
- **Not yet known:** whether the Python SDK can rotate a token without reconnecting. That is
  checked when the option is implemented, not before the decision.

### Network policy for Phase 2 (conservative)

**Checks** keep `none`. Nothing changes for them: no dependency downloads, no service calls.
Dependencies come from the checkout or the image.

**Attempts: one proxy per attempt, on a network of its own.**
- **Topology.** For each attempt the launcher creates and removes, together:
  - an **internal** Podman network, `pac-att-<attempt>` (`--internal`, `isolate=strict`,
    `--disable-dns`: no gateway, no NAT, no DNS, no route to any other network), its bridge
    named `pac-at-<8 hex>` so the deployed host block drops everything it sends to the host;
  - the attempt's container, on that network only;
  - one proxy container for that attempt, on that network and on the outbound network.
- **Why one proxy per attempt rather than a shared one.**
  - Attempts share no network, so they cannot reach each other, or another attempt's proxy.
  - Each proxy holds only its own attempt's allowlist, and its log is that attempt's.
  - Removing the attempt removes its whole path out.
  - The cost is one more short-lived container and network per attempt. Cleanup follows the
    same confirmed-removal rules as check containers. An earlier try's network and proxy are
    removed before the next try. At start, the sandbox worker and the launcher remove only
    abandoned attempts' containers, proxies and networks, never a live attempt's (VM stage 2.13).
- **Proxy configuration.** Fixed at start from the launcher's `routes.yaml`: the attempt ID,
  its CLI's name allowlist, and the host's own addresses. Nothing in the attempt can change it.
- **Attempt environment.** `HTTPS_PROXY` holds its proxy's numeric address. Without the proxy
  there is no route at all, so a client that ignores the variable simply fails.
- **DNS is the proxy's only** (owner's decision, 2026-12-04). The attempt resolves nothing; it
  sends names in `CONNECT`, and the proxy resolves and vets them. A DNS answer reaching the
  attempt from its network or any resolver is a failure. A host-side DNS exception was tried
  and dropped: firewalld rejects DNS from internal networks whatever another table accepts
  (VM stage 2.12).
- **Implemented:** `pac.attempt_egress`, off unless `routes.yaml` sets
  `sandbox.attempt_egress`. *VM stage 2.12 passed at `da9e58d`.*

**Connection-time destination enforcement.** This is the requirement. `pac.egress` is one
implementation of it, *tested locally* and not deployed in any container. For each
`CONNECT host:443`:
1. The host must be a name on the attempt CLI's allowlist (exact). IP literals, other ports,
   other methods and plain HTTP are refused, and a name off the list is never resolved.
2. The proxy resolves the name once. Every address must be global unicast and none of the
   host's own. Loopback, private, link-local (the cloud metadata address included), CGNAT,
   ULA, multicast, reserved and IPv4-mapped forms are refused, and one bad address refuses
   the whole name.
3. It connects to the vetted address only, without resolving again. A rebinding DNS answer
   cannot redirect the connection (tested: the second answer, `127.0.0.1`, is never used).
4. After `200 Connection Established`, the client's first bytes must be a TLS ClientHello
   whose server name is that same name. Otherwise the connection is closed before anything
   reaches the destination (tested with a ClientHello from Python's `ssl`).
5. Every decision is logged with the attempt's ID.
6. A discovery mode, for finding each CLI's real endpoints, relaxes only the name allowlist
   and the server-name match. Ports, IP literals and forbidden addresses are refused in every
   mode (tested).
   - **Disposable evaluation only.** Relaxing the allowlist lets a readable login token go to
     any public name, even though private addresses stay blocked. So discovery is used only
     in a disposable evaluation environment, with dummy or disposable credentials, never with
     an account that matters.
   - `pac.egress` requires an explicit declaration: a policy refuses `discovery=True` without
     `disposable_evaluation=True`, and nothing in PAC sets either (tested). The declaration
     guards against accidental use. It does not prove that the environment is disposable or
     that its credentials are dummies; that rests on the person running the evaluation.
   - A Squid evaluation follows the same rule.

**Fail-closed behavior** (each tested; `tests/pac/test_pac_egress.py`, 39 cases on real
loopback sockets, DNS and upstream injected, no internet). The connection is refused or closed,
and nothing reaches the destination, when:
- the server name is missing;
- the ClientHello is split across TLS records (legal TLS, refused rather than reassembled);
- the ClientHello is truncated, has trailing bytes or has an inconsistent length (the parser
  checks every declared length);
- the request line is malformed, or the request exceeds 8 KiB;
- the request, or the ClientHello after `200`, takes longer than 15 s;
- DNS takes longer than 5 s. Resolution runs off the event loop, so one slow lookup doesn't
  stall other connections (tested);
- 64 connections are already open (`503`).

A ClientHello split across TCP writes is read whole. Tunnels end after 900 s with no traffic
either way, and half-close correctly.

**Proxy choice: `pac.egress`.** Run G satisfied all 41 checks with `pac.egress`, including
R8, which requires refusing a ClientHello without SNI. The Squid configuration under test
forwarded that ClientHello. A Squid configuration that refuses missing SNI remains untested.
- **Squid** (packaged and supported on RHEL and Fedora) is the first candidate:
  - CONNECT and port ACLs;
  - `dstdomain` allowlists;
  - `dst` ACLs on resolved addresses;
  - peek-and-splice at step 1, to require an allowlisted SNI without decrypting.
- **What to check against Squid on the VM:**
  - whether it can require the SNI to equal the CONNECT host, rather than merely be on the
    allowlist;
  - whether the address its `dst` ACL checks is always the one it connects to;
  - how it handles a missing SNI and a fragmented ClientHello;
  - that the ssl-bump setup it needs carries no CA key it could use to decrypt.
- **Tinyproxy** checks names and ports only (no address rules, no SNI) and does not meet the
  requirements.
- **Envoy** can probably meet them, but with considerably more configuration to own.
- **The plan:**
  - run the cases in `test_pac_egress.py`, as black-box requirements, against Squid on the VM;
  - keep `pac.egress` only for a requirement Squid fails, and say which;
- **The comparison is repeatable** (*prepared 2026-12-02, run on the VM 2026-12-03*):
  `tools/egress-compare/compare.py` runs both candidates on the VM through the same 41 cases.
  - **VM result** (run G, `8cf6b50`, with the host block;
    [results](vm-validation-results-2026-12-03.md#follow-up-2026-12-03-the-host-block-rebinding-r8-runs-e-f-g)):
    every control passed for both. `pac.egress` met all 29 requirement cases. Squid met 28
    of them, rebinding included. It fails R8: it forwards a ClientHello without a server name,
    because `ssl::server_name --client-requested` falls back to the CONNECT host. Without the
    host block, both candidates' attempt networks reach the host (R11: the gateway,
    `host.containers.internal`, and the bridge's IPv6 link-local address). With
    `pac.hostblock`, none of them does.
  - **Upstream evidence.** The proxies' only resolver is a DNS fixture that rebinds controlled
    names to a trap address. A capture in the proxy's namespace records what each case sent
    upstream. Squid's log lines are matched to cases by the client's port. A refusal case that
    sent bytes upstream fails, whatever the client saw.
  - **Positive controls.** Twelve controls (C1–C12) show that a refusal could have been
    otherwise: the destination's answer to a forwarded handshake is visible, the second
    allowed name is forwarded by itself, the proxy and the internal DNS answer, the host,
    peer and proxy-B listeners are up, and the proxy's resolver returns both addresses of the
    mixed name. A case whose control did not pass is INCONCLUSIVE, never PASS.
  - **Strict outcomes.** A probe error passes nothing. A TCP reset on a direct connection
    counts as a route. A name with one forbidden address among good ones (R6-mixed) is a case
    of its own.
  - **Squid's configuration** requires the server name to equal the CONNECT host: each
    allowed name has its own splice rule, pairing `dstdomain` with
    `ssl::server_name --client-requested`. It is a candidate until the VM run shows it holds.
  - **Squid's DNS address validation** is tested by R13: the fixture gives the approved
    address and then the trap's (TTL 1), and the ClientHello comes 0, 3 or 10 s after the 200.
    Squid resolved once per request and connected to the address its `dst` ACL checked. Until
    Squid's R13 cases are conclusive, the report keeps the decision open (`SQUID_DNS_OPEN`).

  The harness's probe, controls and verdicts are tested against `pac.egress` on loopback
  (`tests/tools/test_egress_compare.py`).

**What can be claimed about HTTPS without decrypting it, and nothing more:**
- the TCP connection goes to an address that an allowlisted name resolved to at connection
  time;
- that address is not the host, a private network or the metadata service;
- the TLS handshake asks for that name.

**What is not enforced:**
- the HTTP `Host` header, paths, methods or bodies inside TLS;
- which account a request authenticates as;
- domain fronting: another name served by the same CDN or front end at that address;
- the real server name under Encrypted Client Hello (only the outer, public name is checked).

The allowed provider remains a channel for anything the attempt sends it.

**Allowlists.**
- Starting points:
  - Codex: `chatgpt.com`, `auth.openai.com`, `api.openai.com`;
  - Claude: `api.anthropic.com`, plus its subscription refresh endpoint;
  - agy: its Google endpoints. Not confirmed in Phase 2: agy is deferred (owner decision, 2026-12-05).
- Confirmed per CLI in discovery mode on the disposable VM, with dummy or disposable credentials only, then enforced.
- Telemetry and experiment endpoints are denied unless a CLI fails without them.

| Permitted | Blocked |
|---|---|
| The CLI's HTTPS connections to its provider's allowlisted names; tools the provider runs on its side (provider-hosted web search) | Package installs by the agent (`npm`, `pip`, `cargo`, `go get`), `git clone` or `fetch` from the internet, `curl` or `wget` to other names, client-side web-fetch tools, MCP servers, telemetry |
| | Temporal, OpenProject, Gitea, OpenBao, k3s and the Tekton Dashboard; any listener on the host; cloud metadata; other attempts and their proxies; stack containers |
| | SSH, UDP, plain HTTP, any port but 443, connections to IP addresses |
| | Pushing anywhere: PAC publishes from the control worker, as today |

**Workflows this changes:**
- An implementer can no longer fetch a dependency the checkout lacks. It must use vendored
  or image-provided dependencies, as checks already do.
- An allowlisted package mirror is a later, separate decision, recorded as an acknowledged
  exposure (it is an exfiltration and supply-chain channel).

**Login and CLI compatibility: unverified.** For each CLI the following is untested:
- whether it sends all of its traffic through `HTTPS_PROXY`, login and token refresh included;
- whether it works with no direct DNS (the attempt has none: VM stage 2.12);
- whether its refresh endpoint is on the allowlist above.

Until each is shown on the VM, with real disposable accounts, an attempt that cannot reach its
provider counts as a failure to investigate, not as proof of isolation. Login sessions
(`pac-stack login --account`) get their own sign-in allowlist through the same kind of proxy;
also unverified.

**Proven only by tests on the disposable VM:**
- from an attempt container, the host's listeners, Temporal, the stack network, the metadata
  address, another attempt and its proxy, and a name off the allowlist all fail;
- an allowlisted name works;
- whether `aardvark-dns` answers external names on an internal network (it did not;
  attempt networks now have no DNS at all).

Until then this policy is a design with a locally tested enforcement core, not isolation. The
plain `isolated` network stays an acknowledged exposure.

### Accounts and login (blocked on the current layout)

**Today (checked 2026-12-05).** Every agent worker mounts the shared
`/var/lib/pac-stack/pac/agent-home` at `/home/agent` (`pac-agent.container.j2`), and
`pac-stack login <cli>` signs in into that same directory (`pac-stack.sh.j2`). A route's
account (`codex/a`, `codex/b`) is a label only: every route of a CLI uses whichever login is
active there. Stage 3 on the earlier VM ran `codex/a` and `codex/b` on one device-code login,
so its "review on another login" was two labels over one identity. The launcher VM has run
only the stand-in CLI.

**Open, for the deployment host's operator:** for each CLI, which route label inherits the
current login, and is the identity behind that label switched by hand today? The mapping stays
open until that operator confirms it. Stage 3 shows that `codex/a` and `codex/b` shared one
identity; it does not show which label should inherit it. Migration code waits for this answer.

**Per CLI (2026-12-05).** Claude and Codex: recommended, not yet decided. agy: decided, deferred.

| CLI | Recommended mode | Concurrency | Validation |
|---|---|---|---|
| Claude | `claude setup-token`. One Podman secret per account (`pac-account-claude-<account>`), given to that account's attempts as `CLAUDE_CODE_OAUTH_TOKEN` through `CredentialRef`. `/login` deferred unless an operator needs it | Attempts share no writable credential file, so they run within the route's existing caps | A real attempt through the proxy; replacing the token before expiry |
| Codex | ChatGPT login, for explicitly approved, trusted **private** target repositories only. One persistent `CODEX_HOME` per account | One active attempt per account **across all pools** | A second attempt uses the `auth.json` the first one refreshed |
| agy | **Deferred from Phase 2** (owner decision, 2026-12-05) | — | When taken up: identify the current credential backend from file names and configuration metadata only, then a disposable account logs in and persists across containers in an isolated keyring |

Codex eligibility is decided **before PAC mounts any credential**: a public target (such as
`pac-stack` itself), or one whose visibility is unknown, is ineligible for a ChatGPT-logged-in
route. Nothing in PAC knows a target's visibility today; this needs a check, approved per
app, that fails closed.

The layout below stands, subject to the answers:

- **Layout:** `/var/lib/pac-stack/pac/accounts/<cli>/<account>/`, root-owned 0700 on the
  host, mounted only into that account's attempts at the CLI's home path. The uid stays
  2001: accounts are separated by which directory is mounted.
- **Login:** `pac-stack login <cli> --account <name>`. It runs the vendor's native login in
  the login container above. Afterwards it shows identity, mode and expiry
  (`claude auth status --text` for Claude), never a token. A setup-token goes into a Podman
  secret, `pac-account-<cli>-<account>`, never into a file under `/etc/pac` or the inventory.
  Its login in `routes.yaml` names it as a `CredentialRef` (*implemented*: the schema and
  Podman-side resolution; not yet used by attempts). Login compatibility through the egress
  proxy is unverified.
- **Refresh.** Modes that write a refreshed file (Claude `/login`, Codex `auth.json`) get an
  account-level admission lease in the Router: one attempt per account across all pools.
  This is a new admission dimension, behind `workflow.patched`. It is backed by a lock file in
  the account directory. The CLI's own write is the only writer, and PAC never restores a
  seed over a refreshed file.
- **Revocation.**
  - Local: `pac-stack account disable` sets `needs-login` in the Router, so admission stops,
    applies a documented policy to running attempts, and moves the directory to
    `accounts/.revoked/<timestamp>/`.
  - Upstream: done by the vendor's logout, run in the login container, or in the vendor's
    console. The two are reported separately.
- **Migration.**
  - Copy, never move. Each CLI's files in `agent-home` are copied to the first account's
    directory, and the original is left in place, read-only, with a checksum list.
  - Rollback is a deploy of the previous revision, which mounts `agent-home` again. A CLI
    that rotated its refresh token after migration may need a new login; the runbook says so.
  - Authentication and billing modes are unchanged: Codex keeps
    `forced_login_method="chatgpt"`, and no route moves to an API key.

### Implementation sequence

| Step | Content | Depends on |
|---|---|---|
| 0 *(done, tested locally)* | For checks: the mount guard (destination, filesystem, source, options, propagation; builtins only; no image entrypoint) and the `/run/secrets` mask. Exposure acknowledgement in `routes.yaml` and the worker log. The non-secret `environment` schema and `CredentialRef`, resolved by Podman. The egress proxy's destination enforcement (`pac.egress`). The Temporal authorization matrix harness | — |
| 1 | Repeat `validate-sandbox-host.sh` with the revised guard under root Podman and SELinux. Continue to the network probes after the mount checks pass. *Done for checks on the VM (46/46, 2026-12-01). For attempts: the attempt tests under root Podman passed (VM stage 2.10, 41/41 at `762a22c`, 2026-12-03), after a guard fix for Codex's `container_engine_t`* | a fresh VM snapshot |
| 2 | Attempt egress: a per-attempt internal network and `pac.egress` proxy, with allowlists discovered on the VM with dummy credentials and then enforced. The deployer installs `pac-attempt-hostblock.service`, which applies the host input policy at boot for the reserved `pac-at-*` bridge names. Deployed routes require the host-side launcher to verify the live policy before each launch. *Deployed and verified on the VM at `53c1bb1` (stage 2.11, 2026-12-04): the policy survives a reboot alongside nftables and firewalld, tampering fails the check, and a deployed launch is refused without it. The per-attempt network and proxy (`pac.attempt_egress`, proxy-only DNS, no DNS exception in the block) passed VM stage 2.12 at `da9e58d`. The deployer's wiring (`pac_attempt_egress`, off by default) and startup cleanup passed VM stage 2.13 at `543034c`.* Next: confirmed allowlists, and each real CLI's login and refresh through the proxy (both need disposable accounts) | step 1 |
| 3 | Attempt launcher: attempt spec, expected mounts per role (rw/ro), the guard per attempt, scratch budget, transcript; `run_agent` through it with its interface unchanged; real-Podman tests that a reviewer cannot write and attempts cannot see each other, plus cancel, timeout and budget. *Account-independent part implemented and tested locally (`pac.attempt`), not wired: `run_agent` switches after steps 1–2 pass on the VM and an attempt can reach its account's login (step 5)* | steps 1–2; account mounts wait for step 5 |
| 4 | Temporal, if approved: B (mTLS), then C (roles, `internal-frontend`), each its own deployment, rejection tests from the matrix harness. Only after step 3, so no process that runs agent commands ever holds a Temporal credential | **the authorization decision**; step 3 |
| 5 | Accounts: layout, login, copy migration with a dry run, leases, revocation, output gates | **the current layout (asked)** |
| 6 | Validation of each mode with real, disposable accounts: Claude `/login` and setup-token, Codex ChatGPT. agy personal is deferred from Phase 2 (owner decision, 2026-12-05) | the operator |
| 7 | Deployment-host rehearsal: upgrade, migration, rollback | all |

## Decisions still open

1. **Temporal authorization.** The recommendation is option C, rolled out in two steps after
   attempts leave the pool workers, with namespace `write` for PAC's trusted components
   proposed as a tradeoff. Neither it nor any alternative is approved. See [Temporal: authentication and authorization](#temporal-authentication-and-authorization).
2. **The current account layout.** For each CLI: which route label inherits the current
   login, and whether its identity is switched by hand today. Open until the deployment
   host's operator confirms it. Migration code waits for it.
   Recommendations per CLI are in [Accounts and login](#accounts-and-login-blocked-on-the-current-layout).
3. ~~agy's scope in Phase 2.~~ **Decided (owner decision, 2026-12-05): agy personal login is deferred from
   Phase 2.** It is not among Phase 2's validation criteria: no agy login, refresh or allowlist
   is validated before Phase 2 closes, and no disposable Google account is provisioned for it.
   Taken up after Phase 2, starting from the checks in [Accounts and login](#accounts-and-login-blocked-on-the-current-layout).
4. **The disposable VM**, for steps 1–2 and any later runtime experiment, OpenShell included.
   The sequence is [vm-validation.md](vm-validation.md). Which open item waits for which
   blocker is in [improvements.md](improvements.md#what-blocks-what-2026-11-29).
