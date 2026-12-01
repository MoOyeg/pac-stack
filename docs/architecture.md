# How PAC works

PAC is a set of Temporal workflows plus small adapters: the tracker (OpenProject), the
forge (Gitea), the agent CLIs and the CI (Tekton's Dashboard API). Temporal holds all of
PAC's run state, so a restart loses nothing, and every run appears in the Temporal UI.

```
 OpenProject ──Intake (schedule)──▶ WorkItemRun ──▶ claim → prepare → implement → verify → review ─┐
     ▲                                  │                       ▲  (revise, up to 3 rounds) ◀────────┤
     │ comments, fields, evidence       │                       │                                     ▼
     └──────────────────────────────────┴── decide ◀── NO_GO / blocked                     publish (PR) → CI → finally
                                                                                               │
 Gitea ◀── push pac/<item>/<run>, open PR ─────────────────────────────────────────────────────┘
 Tekton ── tests the PR, posts pac-ci/<app> ──▶ PAC reads the result and the evidence
```

## Containers and users

| Container | User | Holds | Reaches |
|---|---|---|---|
| `pac-control-worker` | `pac` (2000) | the OpenProject API key, the publisher's git credentials | Temporal, OpenProject, Gitea, the Tekton Dashboard |
| `pac-agent-<cli>-<account>-<pool>` | `agent` (2001); SELinux `container_t`, or `container_engine_t` for Codex pools (Codex's bubblewrap sandbox mounts a devpts, which `container_t` forbids; MCS separation stays) | the agent CLIs' logins only | Temporal, the CLI vendors |
| `pac-control-api` | `pac-control` (2002) | session key, token hashes | Temporal (route commands only) |
| `pac-repo-sync` (timer) | `pac` | the reader's git credentials | Gitea |
| `pac-sandbox` | root, no capabilities, not SELinux-confined (`spc_t`: a confined container can't reach Podman's socket) | the host's Podman socket, nothing of PAC's | Temporal, Podman |
| `pac-sandbox-<run>-<stage>-<n>` (one per check, disposable) | `agent` (2001) | the run's checkout only | nothing (`pac_sandbox_network: none`), or the internet |

The control worker and the agents share one thing: the runs directory, group `pac`. The
control worker clones a run's checkout there (`runs/<run>/repo`, group-writable) and the
agent works in it; the agents also write the run's `logs/` and `tmp/`. Everything else is
the control worker's alone: the runs directory and each run's directory are not
group-writable, so no agent can rename a checkout or put something else in its place. The
agent never sees a credential. A run's commits are made and pushed by the control worker.

Nothing in a checkout is trusted, its `.git` included: an agent or a check could have
written any of it, and git configuration can run programs (`core.fsmonitor`, filters,
hooks). So the checkout's git metadata lives beside it, in `runs/<run>/git`, which the agents
can read but not write; the checkout holds only a `.git` file pointing there. The control
worker's git never discovers a repository from the checkout: each command names the
metadata and the work tree, after checking no one else can have replaced them or a directory
above them, with fsmonitor and hooks off, and without ever looking inside a submodule's
work tree: a submodule counts by the commit its HEAD names, read through `git upload-pack`
(`pac.forge`). A checkout made
before this layout (a run in flight across the upgrade) is moved to it the first time the
control worker uses it, reading the old `.git` only through `git upload-pack`, which git
keeps safe against an untrusted repository.

An item's Checks are repository code too, so they run in neither of those containers. The
sandbox worker starts one container per check through Podman: a read-only root filesystem,
only that run's checkout mounted, a bounded tmpfs for `/tmp` and `HOME`, no capabilities, a
pids and memory limit inside `pac-agents.slice`, an allowlisted environment, and the
network the operator chose (none by default, see [configuration.md](configuration.md#the-check-sandbox)).
Before mounting a checkout, the sandbox worker checks, through its own read-only view of the
runs directory, that the checkout and the directories above it are the control worker's real
directories, not links an agent put in their place; the permissions above make that check
hold until Podman mounts. A timeout or a cancellation removes the container, and with it
every process the check started; so does the end of every check. A container Podman fails
to remove fails the check's activity, because it may still be running; a cancellation
stays the error, with the failed removal noted on it. The sandbox worker itself is the only container that holds the Podman socket; it
runs nothing but PAC's code, and nothing it starts can reach the socket, the worker, another
run or a credential. The boundary is Podman's, not an environment scrub.

All agent containers run in the `pac-agents.slice` systemd slice and share its memory and
process limits. Each has a private, size-limited `/tmp`. An attempt is also stopped when its
checkout and scratch space pass `pac_attempt_scratch_gb`, or when free disk falls below
`pac_free_floor_gb`.

## Routes, pools and the Router

A **route** is `cli/account/pool`, and a pool is one quota bucket. One login can have
several: Claude's Fable limit is separate from its Opus/Sonnet one. Each pool has a Temporal
task queue, served by its own agent container with `cap` slots.

Each app lists route orders per role, e.g. implementer `[claude:claude-opus-5-5,
codex:gpt-6-luna]`. The long-lived **Router** workflow keeps route health:
- When an attempt reports a usage limit, a login problem or an unavailable model, the Router
  cools that route until its reset time.
- The run then moves on to the next healthy route, keeping its branch and findings.
- When every route is cooling, the run waits up to 3 hours for the first one to reopen.
- Operators can pause or resume a route from the Routes panel (`pac-control-api`).

## A run, stage by stage

| Stage | What happens |
|---|---|
| claim | Re-reads the item, checks it is ticked and runnable, sets In progress and unticks it (the lock), comments with the run's link. |
| prepare | A shallow checkout of Base ref from the local mirror, on branch `pac/<item>/<run>`; reads the repository's `pac.yaml`; renders the prompts (spec, numbered exit criteria, scope, checks). |
| scout | Optional read-only pass on a cheap route; its reply is context for the implementer. |
| implement → verify | The implementer edits the checkout. Verify checks the changed paths are within Scope; only then do the item's Checks run, each in a sandbox container of its own; then the scope is checked again, because a check can change files too. A failure goes back to the implementer, or to the next route. |
| review | A reviewer on a **different account** reads the change read-only and ends with a `CRITERIA:` block (MET / NOT_MET / NOT_YET per criterion) and a disposition. PAC writes Criteria status and a comment. |
| revise | On CHANGES_REQUESTED, the implementer gets the findings: verify and review again, up to `review_rounds`. |
| publish | On GO, the control worker commits, pushes and opens the pull request. |
| CI | The run waits for the required status (`ci.required_status`) on the pull request's head. |
| decide | On NO_GO, BLOCKED, exhausted rounds or failed routes: PAC asks you (Owner decision needed and a mention), then waits for a ruling. |
| finally | Unticks the item, writes the outcome: **In review** only when CI passed and every criterion is MET, otherwise back to New. Attaches the transcripts and removes the checkout. |

## Intake

Intake runs on a Temporal Schedule every `pac_intake_minutes`. Each pass:
- starts a run for every eligible ticked item ([tracker.md](tracker.md));
- relays your new comments to waiting runs as rulings;
- marks items Done when their pull request was merged, and flags those it unblocks;
- runs CI feedback for every pull request PAC opened.

## CI feedback

PAC records every pull request it opens as a **submission** under its state directory,
which outlives the run. It watches each one until it is merged or closed.

When CI fails on a submission's head, PAC reads the run through the Tekton Dashboard's
read-only API. It first reads the compact `summary` result the CI stores on its TaskRuns,
which survives the pruning of pods and logs. From that it builds a **failure packet**:
- the commits;
- the pipeline run;
- the failed tasks;
- the failing test IDs;
- lint findings;
- the comparison with the base branch;
- short excerpts.

The packet is attached to the item with one comment per CI execution. The failure gets one
of these classes:

| Class | Meaning |
|---|---|
| regression | lint or tests newly fail on the merge, with names: the change needs work |
| shared | the same tests also newly fail on another open pull request with the same base and environment: compare before acting (correlation, not proof) |
| infrastructure | no code ran (eviction, image pull, timeout), even after CI's own retry |
| inconclusive | the evidence doesn't say: diagnose first |
| pending | CI's automatic retry of an infrastructure failure hasn't finished |

A failure takes the item out of review. It ticks Owner decision needed and unticks Run with
agents, because a new run would open a second pull request. A later pass clears the flags it
set and puts the item in review. Several rules protect this:
- **One current submission per item.** A newer pull request supersedes older ones.
- **Incorporated pull requests close.** One whose head is already on the base branch is
  closed, never rerun.
- **Acceptance is bound to the reviewed commit.** If the head moves after the review, a
  green CI doesn't promote the item.
- **Temporal decides who holds an item.** Nothing changes an item while a run holds it.

Nothing is repaired automatically: after a failure you decide, usually by ticking the item
again with a ruling.

## The app contract

An app's contract has two parts:
- the deployer's sidecar in `/etc/pac-stack/pac/apps/<name>.yaml`: where PAC pushes, the
  forge and the CI host;
- the repository's own `pac.yaml`: instructions, route orders, review rounds, CI settings.

Keys that decide what PAC may reach come only from the sidecar.
