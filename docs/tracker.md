# The tracker

PAC reads its work from one OpenProject project (`openproject_project`, default `pac`, shown
as **PAC work**). Each piece of work is a work package of type **Work item**. The deployer
creates the type, the fields, the statuses, a coordinator account with its API key and the
project. It also creates a shared view, **Needs my decision**.

## Fields

| Field | Format | Who writes it | Meaning |
|---|---|---|---|
| Item ID | text | you | a short ID, e.g. `EX-12`; it names the run (`pac/<app>/EX-12`) and its branch |
| Repository | text | you | the app's `name` in `pac_apps` |
| Base ref | text | you | the full 40-character commit the work starts from |
| Exit criteria | long text | you | a markdown list; each top-level bullet is one criterion (`EC-1`, `EC-2`, …, at most 12) |
| Readiness | text | you, PAC | `LOCAL_READY` or `RECONCILE` = runnable; PAC sets `REVIEW_READY`, `BLOCKED_OWNER`, `RECOVERY_GATED` |
| Scope | long text | you | the paths the run may change, one per line (`src/cli/`, `tests/test_cli.py`) |
| Checks | long text | you | commands that must pass in the checkout, one per line |
| Criteria status | long text | PAC | the reviewer's latest verdict on each criterion, as a table |
| Run with agents | checkbox | you, PAC | your go-ahead for **one** run; PAC unticks it when it claims the item |
| Owner decision needed | checkbox | PAC | ticked when a run needs you; cleared when the next run starts |

The description may have three sections PAC reads: `## Status and evidence`,
`## Condition` and `## Next step`. The next step is shown on the run's page.

An item whose subject starts with **Plan only** asks for a plan, not code: the agent writes
`PLAN.md` and `RESULT.md` under the app's `plan_root`.

## Statuses

| Status | When |
|---|---|
| New | filed, or back after a run whose criteria aren't all met |
| In progress | a run holds the item (this is the lock) |
| In review | reviewed, CI green, every criterion met: waiting for your merge |
| Blocked | a run waits for your decision |
| Done | the pull request PAC opened for it was merged |

PAC never closes an item any other way. A merge is your acceptance.

## What Intake starts

Every `pac_intake_minutes`, Intake starts a run for each open Work item that meets all of
these:
- **Run with agents** is ticked.
- The readiness is runnable: `LOCAL_READY` or `RECONCILE`, or a blocked readiness while
  **Owner decision needed** is ticked.
- The repository has an app contract.
- Its Scope doesn't overlap a running item, and it isn't linked to one (except by
  *relates to*).
- It has no open PAC pull request that is still pending or red.

Use *blocks* / *blocked by* relations to order work. When a merged item unblocks others,
PAC ticks **Owner decision needed** on them, so you can decide what runs next.

## When PAC needs you

PAC ticks **Owner decision needed**, sets a blocked readiness and posts a comment that
mentions you. That happens when:
- a reviewer says NO_GO or BLOCKED;
- the review rounds run out;
- every route has failed;
- CI fails.

Answer in a comment on the item: Intake relays your comment to the waiting run as a ruling,
and the run continues with it. From the host you can also:

```sh
sudo pac-stack pac signal pac/<app>/<item> ruling "Use the narrower schema."
sudo pac-stack pac signal pac/<app>/<item> retry       # redo the stage that stopped
sudo pac-stack pac signal pac/<app>/<item> move codex/a/default
sudo pac-stack pac signal pac/<app>/<item> stop
```

## Writing an item that runs well

- **Make each criterion checkable** from the diff and the checks: "running `app --version`
  prints the version and exits 0", not "version support works".
- **Keep the Scope tight.** A run that changes a path outside it fails verification.
- **Give Checks that finish in minutes**: the tests for the code in scope, not the whole
  suite. CI runs the whole suite on the pull request.
- **Pin the Base ref** to a commit on the base branch that already passes CI.
