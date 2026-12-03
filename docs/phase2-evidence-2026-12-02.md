# Phase 2, first slice: evidence, 2026-12-02

**Revision for the VM tests: `510fc508ffe60c7457fc6ef3c4cf6f28c9bdfe07`** (branch
`phase2-attempt-launcher`, from `main` at `adb516e`). It holds the attempt launcher, the
deployment-shaped attempt tests and the egress comparison harness. Later commits on the branch
change documentation only. Record the SHA the VM actually ran in its results file: the harness
writes `git rev-parse HEAD` into `results.json`.

The runtime is PAC's Podman launcher, provisionally selected for Phase 2.
[Design and sequence](phase2-runtime-evaluation.md#implementation-sequence)

**Update, 2026-12-03: the VM stages have run.** A disposable Fedora 45 VM with root Podman
and SELinux enforcing ran stage 1, stages 2.4–2.5 and stage 2.10. That run needed fixes, and
the VM-tested revision is now **`762a22c`**. Later follow-up runs, recorded in the same
results, tested the host block, rebinding and R8 at `8cf6b50`. The VM results and the fixes are recorded in
[vm-validation-results-2026-12-03.md](vm-validation-results-2026-12-03.md). The sections below
were written before the VM run: every result in them is local, and the "Pending" table is
kept as it was planned.

## What changed

| Step | Change | Status |
|---|---|---|
| 3, attempt launcher (account-independent) | `src/pac/attempt.py`: `AttemptSpec` from `run_agent`'s unchanged parameters, and `AttemptLauncher` on the existing `Sandbox`. Implementers get the checkout read-write; reviewers and scouts get it read-only, and the guard enforces that. Scratch is the container's own tmpfs, the network is `none` only, and nothing is mounted but the checkout | **tested locally, not wired**: `run_agent` is unchanged |
| 3, shared mechanism | `Sandbox.container_argv` and `Sandbox.supervise` serve checks and attempts alike. A check's `podman run` arguments are unchanged | tested locally |
| 3, mount guard | `sandbox_guard.sh`: run as `pac-sandbox-ro`, it refuses to start anything unless the checkout is mounted `ro`. As `pac-sandbox`, the name every check uses, its behaviour is unchanged | tested locally |
| 3, deployment-shaped tests | `tests/pac/test_pac_attempt_deployed.py`: the deployed `routes.yaml`, root Podman, SELinux enforcing, user 2001:2000, `pac-agents.slice`, the agent image, and run directories owned and moded as deployed | **root-only: skipped here**, VM stage 2.10. Only its template-consistency test ran |
| 2, egress comparison | `tools/egress-compare/`: Squid and `pac.egress` through the same 32 cases (8 controls, 24 requirement cases, R1–R12) on per-attempt internal networks; 33 since the VM run added R11-direct-gateway | prepared here; **run on the VM 2026-12-03** |
| 2, egress controls | Positive controls gate every negative case. A case whose control did not pass is INCONCLUSIVE. A probe error never passes, and a TCP reset counts as a route. A name with one forbidden address among good ones is a case of its own | tested locally against `pac.egress` |
| 2, the report | The proxy decision stays open while Squid's DNS address validation is unresolved (`SQUID_DNS_OPEN`): whether the address Squid's `dst` ACL checks is the one it connects to | tested locally |

## Local validation, at `510fc50`

Host: the development workstation, RHEL 9.6, kernel `5.14.0-570.28.1.el9_6`, rootless Podman
5.4.0, SELinux enforcing. This is *tested locally*, not proven isolation.

| Command | Result |
|---|---|
| `.venv/bin/python -m pytest -q -rA tests --junitxml=…` | **411 passed, 7 skipped**. The skips: Playwright is absent (1), and `test_pac_attempt_deployed.py` needs root Podman (6) |
| `.venv/bin/python -m pytest -q tests/tools/test_egress_compare.py tests/pac/test_pac_attempt_deployed.py` | 12 passed, 6 skipped |
| `.venv/bin/ruff check src tests tools` | 201 findings, all pre-existing (201 at `adb516e`); the new files are clean |
| `python3 tools/egress-compare/compare.py --dry-run` | exit 0; prints the plan, runs nothing |
| `podman ps -a --filter label=pac.sandbox=1` and `label=pac-eval=1` afterwards | empty |

Earlier in the day, before the controls were added, the full suite had one intermittent failure:
`test_a_lost_agent_worker_waits_for_the_operator_and_cools_nothing` in
`test_pac_route_dispatch.py`, with `RPCError: Timeout expired`. It failed 2 of 3 times with the
changes and 1 of 3 on the untouched `adb516e`. This is the pre-existing flake in the
[VM results](vm-validation-results-2026-11-30.md#stage-3-follow-up-at-d8c9aaf). The test uses a
stand-in `run_agent`.

## Pending on a disposable VM

Fedora 45, root Podman, SELinux enforcing, and no real credential. Deploy `510fc50` (or a
docs-only descendant) first. [vm-validation.md](vm-validation.md)

| Stage | Command | Pending result |
|---|---|---|
| 1 | `sudo bash tools/validate-sandbox-host.sh </dev/null`, and the injected-mount probe | every check passes again on this revision; the guard change matters only to the `pac-sandbox-ro` name |
| 2.4–2.5 | `sudo python3 tools/egress-compare/compare.py --disposable-vm --out results/egress-<date>` | PASS, FAIL or INCONCLUSIVE for each case and candidate; every control must pass. The decision stays open (rebinding) |
| 2.10 | `sudo PAC_DEPLOYED_ROUTES=/etc/pac-stack/pac/routes.yaml .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt.py tests/pac/test_pac_attempt_integration.py tests/pac/test_pac_attempt_deployed.py tests/pac/test_pac_sandbox_integration.py --junitxml=…` | all pass, and nothing in `test_pac_attempt_deployed.py` is skipped |

What the black-box run cannot answer:
- whether Squid connects to the address its `dst` ACL checked when DNS changes between the
  two. This keeps the decision open. A test that settles it (for example, a controlled
  resolver that answers differently on the second query) is still to be written;
- for R6-mixed, control C5 shows what glibc returns in the proxy container. Squid parses
  `/etc/hosts` itself, so read its access log's `dst=` field for that case.

## Still outside this slice

- **`run_agent` stays unchanged** until three things are ready:
  - VM validation (above);
  - attempt egress on a chosen proxy;
  - selected-account login (step 5, blocked on the account layout).
- Codex's own bubblewrap sandbox inside an attempt container is unverified. That container has
  no capabilities, has `no-new-privileges` and runs as `container_engine_t`.
- The Temporal authorization decision, live deployment, login state and account migration are
  unchanged.
