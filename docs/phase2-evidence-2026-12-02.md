# Phase 2, first slice: evidence, 2026-12-02

Starting revision: `main` at `adb516e` (PR #1 merged, after the 2026-12-01 sign-off).
The runtime is PAC's Podman launcher, provisionally selected for Phase 2.
[Design and sequence](phase2-runtime-evaluation.md#implementation-sequence)

**No disposable VM was available for this slice**, so VM stages 2.4–2.5 and the attempt mount
checks under root Podman did not run. Every result below is local. None of it is
deployment-host or VM validation.

## What changed

| Step | Change | Status |
|---|---|---|
| 3, attempt launcher (account-independent) | `src/pac/attempt.py`: `AttemptSpec` from `run_agent`'s unchanged parameters, and `AttemptLauncher` on the existing `Sandbox`. Implementers get the checkout read-write; reviewers and scouts get it read-only, and the guard enforces that. Scratch is the container's own tmpfs, the network is `none` only, and nothing is mounted but the checkout | **tested locally, not wired**: `run_agent` is unchanged |
| 3, shared mechanism | `Sandbox.container_argv` and `Sandbox.supervise` serve checks and attempts alike. A check's `podman run` arguments are unchanged (the existing argv test still pins them) | tested locally |
| 3, mount guard | `sandbox_guard.sh`: run as `pac-sandbox-ro`, it refuses to start anything unless the checkout is mounted `ro`. As `pac-sandbox`, the name every check uses, its behaviour is unchanged | tested locally (synthetic tables and real Podman) |
| 3, result | `pac.agent.outcome`: one classification of a CLI's output, used by the in-process path and the container path | tested locally |
| 2, egress comparison | `tools/egress-compare/` (`compare.py`, `probe.py`, `Containerfile`): Squid and `pac.egress` against the same 23 black-box cases, R1–R12. The topology is per-attempt internal networks with one proxy each. `python -m pac.egress` now starts the proxy for the comparison; no PAC unit uses it | **prepared, not run** |

The design table lists more attempt mounts than were implemented. The prompt stays an
argument, and the launcher captures the transcript. The tmpfs scratch replaces a host scratch
directory. [Attempts](phase2-runtime-evaluation.md#attempts)

## Validation commands and results (local)

Host: the development workstation, RHEL 9.6, kernel `5.14.0-570.28.1.el9_6`, rootless Podman
5.4.0, SELinux enforcing, test image `registry.fedoraproject.org/fedora:44`. Both are
*tested locally* in this repository's terms. Neither is proven isolation.

| Command | Before (`adb516e`) | After |
|---|---|---|
| `.venv/bin/python -m pytest -q -rA tests/pac/test_pac_sandbox.py tests/pac/test_pac_sandbox_integration.py tests/pac/test_pac_egress.py tests/pac/test_pac_units.py tests/pac/test_pac_workflow.py tests/pac/test_pac_route_dispatch.py --junitxml=…` | 148 passed | the same files plus the three new ones: **173 passed** |
| `.venv/bin/python -m pytest -q -rA tests --junitxml=…` | — | **407 passed, 1 skipped** (Playwright absent). A second run: 406 passed, 1 failed, 1 skipped |
| `.venv/bin/python -m pytest -q tests/pac/test_pac_route_dispatch.py`, 3 runs each | 1 of 3 failed | 2 of 3 failed |
| `.venv/bin/ruff check src tests tools` | 201 findings | 201 (the new files are clean) |
| `podman ps -a --filter label=pac.sandbox=1` after the runs | — | empty; the lab containers sharing this Podman were untouched |

The one failure is `test_a_lost_agent_worker_waits_for_the_operator_and_cools_nothing`, with
`RPCError: Timeout expired` on a router query. It fails the same way on the untouched baseline.
It is the pre-existing flake recorded in the
[VM results](vm-validation-results-2026-11-30.md#stage-3-follow-up-at-d8c9aaf), now seen in this
test too. The test uses a stand-in `run_agent`. It does not touch any code changed here.

New coverage:
- `tests/pac/test_pac_attempt.py` (9, stand-in Podman). These cover arguments per role, the
  environment, refused settings, the `AgentParams`/`AgentResult` field pin, the result matching
  the in-process classification, and timeout, cancellation and budget removing the container.
- `tests/pac/test_pac_attempt_integration.py` (7, real Podman):
  - an implementer writes its checkout;
  - the kernel refuses a reviewer's writes while its scratch stays writable;
  - with `:ro` removed, the guard refuses before a reviewer's command runs;
  - two attempts running at once see neither each other's checkout nor scratch, nor a runs
    directory, and each has its own pid namespace;
  - a timeout, a cancellation and an earlier try's leftover each leave no container.
- `tests/pac/test_pac_sandbox.py`: the read-only guard against synthetic mount tables.
- `tests/tools/test_egress_compare.py` (8): the probe and verdicts against a real `pac.egress` on
  loopback, with DNS and the upstream injected. Also the Squid configuration, case coverage,
  the recommendation rule, and the refusal to run without `--disposable-vm`.

## Proxy comparison

**Not executed.** No VM. The proxy choice remains open, pending the VM results. The harness's
plan can be read without running anything: `python3 tools/egress-compare/compare.py --dry-run`.

Open Squid questions that only the VM run answers:
- whether the paired splice rules make it require SNI equal to the CONNECT host (R7);
- whether `--client-requested` refuses a missing SNI (R8);
- what it does with a ClientHello split across records (R10);
- whether the address its `dst` ACL checks is always the one it connects to. This black-box
  run does not test that (rebinding), so it stays open for Squid.

## Remaining decisions and VM checks

1. **A disposable VM** (Fedora 45, root Podman, SELinux enforcing), for these stages:
   - stage 1 again on `main`;
   - stage 2.4–2.5, `sudo python3 tools/egress-compare/compare.py --disposable-vm --out results/egress-<date>`.
     Then choose the proxy from `results.md`;
   - stage 2.10, the attempt tests under root Podman.

   [vm-validation.md](vm-validation.md)
2. **The `run_agent` switch** waits for three things:
   - the VM checks in item 1;
   - attempt egress built on the chosen proxy;
   - an attempt's way to its account's login (step 5, blocked on the account layout).

   Codex's bubblewrap inside an attempt container is unverified. That container has no
   capabilities, has `no-new-privileges` and runs as `container_engine_t`.
3. **Unchanged and outside this slice:**
   - the Temporal authorization decision;
   - the account layout;
   - live deployment, login state and account migration.
