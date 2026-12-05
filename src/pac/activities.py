"""Activities. Control activities (tracker, git, forge, scope) run on the control queue as
the user that holds the credentials. run_agent runs on a pool's queue as the agent user,
which holds nothing but the CLI logins. run_checks runs on the sandbox queue: a worker
without credentials that puts each check in a container of its own (pac.sandbox).

Module state (CONFIG) is set by the worker at start from the routes file and the app
contracts; activities are otherwise stateless.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml
from temporalio import activity
from temporalio.exceptions import ApplicationError

from pac import agent as pac_agent, ci_feedback, closing
from pac import summary
from pac import forge as pac_forge
from pac import prompts, runs, sandbox, verify
from pac import router as pac_router
from pac.config import CONTROL_QUEUE, App, Routes
from pac.tracker import (
    CRITERIA_FIELD,
    DECISION_FIELD,
    READINESS_FIELD,
    RUN_FIELD,
    STATUS_FOR,
    Tracker,
    mention,
)



@dataclass
class Config:
    routes: Routes
    apps: dict[str, App]
    tracker_url: str = ""
    tracker_key: str = ""
    tracker_project: str = ""
    publisher_credentials: str = ""  # git-credentials file of the publisher account
    group: str = "pac"
    owner_id: int | None = None
    owner_name: str = ""
    git_author: str = "pac <pac@localhost>"  # commits PAC makes
    tracker_names: dict = field(default_factory=dict)  # routes.yaml tracker: section


CONFIG: Config | None = None
CLIENT = None  # the Temporal client, for activities that start, query or signal workflows
_TRACKER: Tracker | None = None


def configure(config: Config, client=None):
    global CONFIG, CLIENT, _TRACKER
    CONFIG, CLIENT, _TRACKER = config, client, None


def set_client(client):
    """The agent worker's Temporal client: run_agent asks the router to admit each attempt."""
    global CLIENT
    CLIENT = client


def tracker() -> Tracker:
    global _TRACKER
    if _TRACKER is None:
        _TRACKER = Tracker(CONFIG.tracker_url, CONFIG.tracker_key, CONFIG.tracker_project, **CONFIG.tracker_names)
    return _TRACKER


def app_of(name: str) -> App:
    try:
        return CONFIG.apps[name]
    except KeyError:
        raise ValueError(f"no app contract for repository {name!r}") from None


def run_dir(run_id: str) -> Path:
    """The run's directory under runs_dir."""
    return Path(CONFIG.routes.runs_dir) / run_id


# A run's subdirectories (beside repo/ and git/, which pac.forge.clone makes). The agents
# write in logs/, tmp/ and the checkout; the rest of a run's directory (the checkout's git
# metadata, the workflow marker, prompts, outputs) is the control worker's alone.
RUN_SUBDIRS = ("prompts", "out", "logs", "tmp")


def secure_runs_dir(runs_dir: str) -> None:
    """At the control worker's start: the runs directory is this worker's and not the agents'
    (with write access there an agent could rename a run's checkout or its git metadata and
    put its own in their place). Deployments before the git metadata moved out had it
    group-writable."""
    path = Path(runs_dir)
    path.mkdir(parents=True, exist_ok=True)
    st = os.lstat(path)
    if st.st_uid == os.geteuid() and st.st_mode & 0o022:
        os.chmod(path, (st.st_mode & 0o7777) & ~0o022)


def secure_run_dir(base: Path) -> None:
    """A run's directory: readable by the agent group, writable by this worker only, with the
    subdirectories the agents do write (logs, tmp; the checkout is the clone's). Idempotent:
    a run directory made before this (group-writable, possibly with a link an agent put in
    place of a subdirectory) is brought into line, first by closing the directory itself."""
    st = os.lstat(base)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise RuntimeError(f"run directory {base} is not this worker's own directory")
    os.chmod(base, 0o2755)
    for sub in RUN_SUBDIRS:
        path = base / sub
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            path.unlink()
        path.mkdir(exist_ok=True)
        if os.lstat(path).st_uid == os.geteuid():
            os.chmod(path, 0o2775)


def checkout_of(args: dict) -> Path:
    """args["workdir"], once it is known to be a run's checkout (runs/<run>/repo) in a run
    directory only this worker can write."""
    workdir = Path(args["workdir"])
    runs = Path(CONFIG.routes.runs_dir)
    if workdir.name != "repo" or workdir.parent.parent != runs or ".." in workdir.parts:
        raise ValueError(f"{workdir} is not a run's checkout under {runs}")
    secure_run_dir(workdir.parent)
    return workdir


def claim_run_dir(base: Path, workflow_id: str) -> None:
    """Mark the run directory as this workflow's. A second workflow landing on the same
    directory (a run id collision) fails here instead of clobbering the first one's
    checkout; a retried activity of the same workflow passes."""
    base.mkdir(parents=True, exist_ok=True)
    marker = base / "workflow"
    if marker.is_file():
        owner = marker.read_text().strip()
        if owner and owner != workflow_id:
            raise RuntimeError(f"run directory {base} belongs to {owner}")
    marker.write_text(workflow_id + "\n")


# ---- data -------------------------------------------------------------------------------------
@dataclass
class Item:
    wp_id: int
    work_item: str
    subject: str
    description: str
    next_step: str
    status: str
    readiness: str
    repository: str
    base_commit: str
    exit_criteria: str
    scope: list[str]
    checks: str
    run: bool
    decision_needed: bool
    criteria_status: str = ""


@dataclass
class Prepared:
    workdir: str
    branch: str
    scope: list[str]
    plan_only: bool
    criteria: list[list[str]]
    checks: list[list[str]]
    instructions: dict[str, list[str]]
    spec: str
    dispositions: list[str] = field(default_factory=list)


@dataclass
class AgentParams:
    run_id: str
    stage: str
    cli: str
    model: str
    workdir: str
    prompt_path: str
    read_only: bool
    max_turns: int
    timeout: int
    environment: dict[str, str] = field(default_factory=dict)


@dataclass
class AgentResult:
    status: str
    message: str = ""
    detail: str = ""
    seconds: float = 0.0
    usage: dict = field(default_factory=dict)
    reset_in_seconds: int | None = None
    log_path: str = ""


# ---- tracker ----------------------------------------------------------------------------------
@activity.defn
def tracker_read(wp_id: int) -> Item:
    data = tracker().item(wp_id)
    return Item(**{k: data[k] for k in Item.__dataclass_fields__})


@activity.defn
def tracker_claim(args: dict) -> dict:
    """Lock the item for this run. Returns {"claimed": bool, "reason": str}.
    by_hand: the owner started the run explicitly (phase 1), so the tick is not required."""
    item = tracker().item(args["wp_id"])
    runnable = item["readiness"] in ("LOCAL_READY", "RECONCILE") or (
        item["readiness"] in ("BLOCKED_OWNER", "RECOVERY_GATED") and item["decision_needed"]
    )
    if not runnable:
        return {"claimed": False, "reason": f"readiness {item['readiness']} is not runnable"}
    if not item["run"] and not args.get("by_hand"):
        return {"claimed": False, "reason": "Run with agents is not ticked"}
    if item["status"] == "In progress":
        return {"claimed": False, "reason": "already In progress (another run?)"}
    tracker().update(item["wp_id"], {RUN_FIELD: False, DECISION_FIELD: False}, status="In progress", notify=False)
    tracker().comment(item["wp_id"], args["comment"])
    return {"claimed": True, "reason": ""}


@activity.defn
def tracker_comment(args: dict) -> None:
    tracker().comment(args["wp_id"], args["text"])


@activity.defn
def tracker_criteria(args: dict) -> None:
    """Write the Criteria status table after a review. args: wp_id, criteria, recorded."""
    table = prompts.status_table(args["criteria"], args["recorded"])
    tracker().update(args["wp_id"], {CRITERIA_FIELD: table}, notify=False)


@activity.defn
def tracker_decide(args: dict) -> dict:
    """The run needs the owner: readiness, the flag, and a comment that mentions them.
    Returns the comment's id: Intake relays the owner's comments after it as rulings."""
    who = mention(CONFIG.owner_id, CONFIG.owner_name) if CONFIG.owner_id else "owner"
    readiness = args["readiness"]
    tracker().update(args["wp_id"], {READINESS_FIELD: readiness, DECISION_FIELD: True},
                     status=STATUS_FOR[readiness], notify=False)
    posted = tracker().comment(args["wp_id"], f"{who} decision needed: {args['text']}")
    return {"comment_id": int((posted or {}).get("id") or 0)}


@activity.defn
def tracker_resume(args: dict) -> None:
    """After a ruling or a retry: the run goes on, so the item is In progress again, no
    longer flagged, and back at the readiness it had when the run claimed it (the decision
    had set RECOVERY_GATED or BLOCKED_OWNER)."""
    values = {DECISION_FIELD: False, RUN_FIELD: False}
    if args.get("readiness"):
        values[READINESS_FIELD] = args["readiness"]
    tracker().update(args["wp_id"], values, status="In progress", notify=False)


@activity.defn
def tracker_finish(args: dict) -> None:
    """End of run write-back: untick, set readiness/status by outcome, comment with links."""
    values = {RUN_FIELD: False}
    status = None
    readiness = args.get("readiness")
    if readiness:
        values[READINESS_FIELD] = readiness
        status = STATUS_FOR.get(readiness)
    if args.get("decision_needed") is not None:
        values[DECISION_FIELD] = bool(args["decision_needed"])
    tracker().update(args["wp_id"], values, status=status, notify=False)
    tracker().comment(args["wp_id"], args["text"])


@activity.defn
def tracker_attach(args: dict) -> None:
    """Attach a run file (a transcript) to the item."""
    path = Path(args["path"])
    if not path.is_file() and args.get("run_id"):  # the workflow's guess of runs_dir may be stale
        path = run_dir(args["run_id"]) / "logs" / path.name
    data = read_agent_file(path, 4 * 1024 * 1024)
    if data is not None:
        tracker().attach(args["wp_id"], args["filename"], data)


def read_agent_file(path: Path, limit: int) -> bytes | None:
    """A file an agent wrote (a transcript in logs/), read without following a link: an agent
    could otherwise point it at a file only this worker can read (the publisher's credentials)
    and have it attached to the item. None when it is not a regular file."""
    if path.parent.is_symlink():
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        return f.read(limit)


@activity.defn
def tracker_rulings(args: dict) -> list[dict]:
    """Owner comments newer than activity `after_id` (phase 2's Intake relays these)."""
    return tracker().comments_since(args["wp_id"], args["after_id"], by_user=CONFIG.owner_id)


# ---- checkout, verify, publish --------------------------------------------------------------------
@activity.defn
def prepare(args: dict) -> Prepared:
    """Clone at the base commit on a new branch, shared with the agent group; derive scope,
    checks and criteria. args: run_id, item (Item as dict), branch."""
    item = args["item"]
    app = app_of(item["repository"])
    base = run_dir(args["run_id"])
    workdir = base / "repo"
    claim_run_dir(base, args.get("workflow_id", ""))
    secure_run_dir(base)
    # The checkout and, beside it, its git metadata (pac.forge): both replaced on a retry.
    pac_forge.clone(app.mirror, app.remote, item["base_commit"], workdir, args["branch"],
                    CONFIG.publisher_credentials, CONFIG.group)
    subprocess.run(["chgrp", "-R", CONFIG.group, str(base)], check=False)
    # The repository's own pac.yaml, when it has one, overrides the host's app-level settings.
    contract = workdir / "pac.yaml"
    if contract.is_file():
        app = app.merged(yaml.safe_load(contract.read_text()) or {})
    plan_only = bool(prompts.PLAN_ONLY.match(item["next_step"] or ""))
    scope = list(item["scope"])
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    if not scope and plan_only and app.plan_root:
        scope = [prompts.plan_folder(app.plan_root, item["work_item"], today)]
    if not scope:
        raise ValueError("Scope is empty and the Next step is not Plan only")
    checks = prompts.parse_checks(item["checks"])
    if not checks and plan_only:
        checks = prompts.plan_checks(scope[0])
    criteria = prompts.criteria_of(item["exit_criteria"])
    instructions = {role: [f for f in files if (workdir / f).is_file()]
                    for role, files in app.instructions.items()}
    spec = prompts.item_spec(item["subject"], item["description"])
    return Prepared(str(workdir), args["branch"], scope, plan_only, criteria, checks, instructions, spec,
                    list(app.dispositions))


@activity.defn
def write_prompt(args: dict) -> str:
    """Render and store the prompt for a stage. Returns its path."""
    item, prepared = args["item"], args["prepared"]
    app = app_of(item["repository"])
    role = args["role"]
    objective = prompts.objectives(item["work_item"], prepared["scope"], receipts=prepared["plan_only"],
                                   ruling=args.get("ruling", ""))[args["objective"]]
    text = prompts.render(
        role=role, work_item=item["work_item"], base_commit=item["base_commit"], objective=objective,
        item_spec=prepared["spec"], criteria=[tuple(c) for c in prepared["criteria"]], scope=prepared["scope"],
        instructions=prepared["instructions"].get(role, []),
        dispositions=tuple(prepared.get("dispositions") or app.dispositions),
        verify=prepared["checks"], findings=args.get("findings", ""), prior_review=args.get("prior_review", ""),
        checks_run=args.get("checks_run", ""), context_map=args.get("context_map", ""),
        scout_tool_calls=app.scout_tool_calls, branch=prepared.get("branch", ""),
    )
    base = run_dir(args["run_id"])
    secure_run_dir(base)
    path = base / "prompts" / f"{args['stage']}.md"
    path.write_text(text)
    os.chmod(path, 0o664)
    return str(path)


@activity.defn
def verify_scope(args: dict) -> verify.VerifyResult:
    """What changed in the working tree, and what of it is outside Scope. Before the checks
    (they don't run on a change outside Scope) and after them (a check may change files too).
    args: workdir, scope."""
    changed = pac_forge.changed_paths(checkout_of(args))
    return verify.VerifyResult(changed=changed, violations=verify.scope_violations(changed, args["scope"]))


@activity.defn
def run_verify(args: dict) -> verify.VerifyResult:
    """Verify for runs that reached it before the sandbox existed (workflow patch
    isolated-verify: they keep calling this activity, and only this). It used to run the
    checks here, in the worker that holds the credentials and the git metadata. It no longer
    runs them at all: the scope is still checked, and every check is reported as not run,
    so the verification fails, whatever the operator did or didn't drain before deploying.
    New runs use verify_scope and run_checks. args: workdir, scope, checks."""
    changed = pac_forge.changed_paths(checkout_of(args))
    violations = verify.scope_violations(changed, args["scope"])
    checks = [verify.CheckResult(list(command), verify.EXIT_NOT_RUN, verify.NOT_RUN_OUTSIDE_SANDBOX)
              for command in args["checks"]]
    return verify.VerifyResult(changed=changed, violations=violations, checks=checks,
                               note=verify.NOT_RUN_OUTSIDE_SANDBOX if checks else "")


# ---- the sandbox worker ------------------------------------------------------------------------
SANDBOX: sandbox.Sandbox | None = None


def configure_sandbox(sb: sandbox.Sandbox) -> None:
    global SANDBOX
    SANDBOX = sb


@activity.defn
def run_checks(args: dict) -> list[verify.CheckResult]:
    """An item's Checks, each in its own container holding only the run's checkout
    (pac.sandbox). Heartbeats while a check runs; cancellation removes the container.
    args: run_id, stage, workdir, checks, timeout (seconds per check)."""
    if SANDBOX is None:
        raise RuntimeError("run_checks needs the sandbox worker (python -m pac.worker sandbox)")

    def heartbeat(elapsed: float) -> None:
        # For a synchronous activity, cancellation arrives here: heartbeat raises CancelledError.
        activity.heartbeat({"elapsed": int(elapsed), "stage": args["stage"]})

    return SANDBOX.run_checks(args["run_id"], args["stage"], args["workdir"], args["checks"],
                              int(args["timeout"]), heartbeat=heartbeat)


@activity.defn
def commit_push(args: dict) -> str:
    """Commit the scoped changes and push the branch. args: workdir, scope, message, branch, repository."""
    app = app_of(args["repository"])
    return pac_forge.commit_push(checkout_of(args), args["scope"], args["message"], args["branch"],
                                 app.remote, CONFIG.publisher_credentials, CONFIG.git_author)


@activity.defn
def publish(args: dict) -> dict:
    app = app_of(args["repository"])
    forge = pac_forge.Forge(app.forge_api, app.forge_owner, app.forge_repo, CONFIG.publisher_credentials)
    return forge.open_pull(args["branch"], app.base_branch, args["title"], args["body"])


@activity.defn
def ci_status(args: dict) -> str:
    app = app_of(args["repository"])
    forge = pac_forge.Forge(app.forge_api, app.forge_owner, app.forge_repo, CONFIG.publisher_credentials)
    if app.ci_status:
        return forge.status_of(args["sha"], app.ci_status) or ""
    return forge.combined_status(args["sha"])


# ---- CI feedback: submissions and failure evidence ---------------------------------------------
def store() -> ci_feedback.Store:
    return ci_feedback.Store(CONFIG.routes.state_dir)


def _forge(app: App) -> pac_forge.Forge:
    return pac_forge.Forge(app.forge_api, app.forge_owner, app.forge_repo, CONFIG.publisher_credentials)


@activity.defn
def submission_register(args: dict) -> dict:
    """Record the pull request a run opened (or refresh it): watched until merged or closed.
    args: repository, work_item, wp_id, pull, url, branch, run_id, head_sha (the reviewed commit,
    which becomes the accepted one), [criteria_met]. A new submission makes the item's older open
    ones superseded: only the current one can hold or flag the item."""
    rec = {k: args.get(k) for k in ("repository", "work_item", "wp_id", "pull", "url", "branch", "run_id",
                                    "head_sha", "criteria_met")}
    if args.get("head_sha"):
        rec["accepted_sha"] = args["head_sha"]
    st = store()
    out = st.register(rec)
    if args.get("head_sha"):
        _supersede(st, out)
    return {"pull": out["pull"], "head_sha": out["head_sha"]}


def _supersede(st: ci_feedback.Store, current: dict):
    for other in st.all(current["repository"]):
        if other["wp_id"] == current["wp_id"] and other["pull"] != current["pull"] and not other.get("superseded_by") \
                and (other.get("opened_at", ""), other["pull"]) < (current.get("opened_at", ""), current["pull"]):
            with st.locked(other["repository"], other["pull"]) as rec:
                if rec and rec["state"] == "open" and not rec.get("superseded_by"):
                    rec["superseded_by"], rec["apply"] = current["pull"], ""
                    st.save(rec)


async def _busy_items() -> set[int]:
    """Items a running WorkItemRun holds, whatever their tracker status says (a run parked for
    a decision shows Blocked). Raises when Temporal can't be asked: then nothing is changed."""
    busy: set[int] = set()
    if CLIENT is None:
        return busy
    async for wf in CLIENT.list_workflows('WorkflowType = "WorkItemRun" AND ExecutionStatus = "Running"'):
        state = await CLIENT.get_workflow_handle(wf.id).query("status")
        if state.get("wp_id"):
            busy.add(int(state["wp_id"]))
    return busy


@activity.defn
async def ci_reconcile(args: dict) -> dict:
    """One pass of CI feedback; the same logic for a run's CI wait and for Intake.
    args: {} for every open submission (and adopt unrecorded PAC pull requests), or
    {repository, pull, in_run: true} for one. Returns what it did; for one pull request,
    "ci" is its current CI record (class, state, reason, packet)."""
    busy = set() if args.get("in_run") else await _busy_items()
    return await asyncio.to_thread(_ci_reconcile, args, busy)


def _ci_reconcile(args: dict, busy: set[int]) -> dict:
    out = {"adopted": [], "reported": [], "promoted": [], "ended": [], "pending": [], "errors": []}
    if args.get("pull"):
        app = app_of(args["repository"])
        if not app.ci_status:
            out["ci"] = {"class": "none", "state": "", "reason": "the app requires no CI status"}
            return out
        ci = _reconcile_one(app, int(args["pull"]), bool(args.get("in_run")), busy, out)
        rec = store().get(app.name, int(args["pull"])) or {}
        out["ci"] = {**ci, "head_sha": rec.get("head_sha", "")}  # the commit that result is about
        return out
    for app in CONFIG.apps.values():
        if not app.ci_status:
            # No CI to read, but a record still ends when its pull request is merged or closed:
            # Intake holds the item while it is open.
            for rec in store().all(app.name):
                try:
                    with store().locked(app.name, rec["pull"]) as cur:
                        if cur is not None and cur["state"] == "open":
                            _end_if_closed(store(), cur, _forge(app).pull(cur["pull"]), out)
                except Exception as exc:
                    out["errors"].append({"pull": rec["pull"], "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        try:
            _adopt(app, out)
        except Exception as exc:  # the forge or tracker unreachable: the known submissions still go
            out["errors"].append({"app": app.name, "error": f"adopt: {exc}"[:300]})
        for rec in store().all(app.name):
            try:
                _reconcile_one(app, rec["pull"], False, busy, out)
            except Exception as exc:
                out["errors"].append({"pull": rec["pull"], "error": f"{type(exc).__name__}: {exc}"[:300]})
    return out


def _adopt(app: App, out: dict):
    """Open PAC pull requests without a record (opened before CI feedback existed) get one,
    once, from their branch name ``<prefix><item>/<run>``. The head counts as reviewed only when
    it is the run's own commit; then, per item, the newest is current and the rest superseded."""
    st = store()
    adopted = []  # this pass's
    for pull in _forge(app).pulls(state="open"):
        parsed = ci_feedback.adoptable(pull["head"], app.branch_prefix)
        if not parsed or st.get(app.name, pull["number"]):
            continue
        work_item, run_id = parsed
        item = tracker().find(work_item)
        if item is None:
            continue
        own = f"(pac run {run_id})" in pac_forge.commit_message(app.mirror, pull["head_sha"])
        rec = st.register({"repository": app.name, "work_item": item["work_item"], "wp_id": item["wp_id"],
                           "pull": pull["number"], "url": pull["url"], "branch": pull["head"], "run_id": run_id,
                           "head_sha": pull["head_sha"], "opened_at": pull["created_at"], "adopted": True,
                           "accepted_sha": pull["head_sha"] if own else "",
                           "criteria_met": ci_feedback.criteria_all_met(item["criteria_status"])})
        adopted.append(rec)
        out["adopted"].append({"item": item["work_item"], "pull": pull["number"]})
    # Records adopted before acceptance was bound to a commit: decide it once, from the head.
    for rec in st.all(app.name):
        if rec.get("adopted") and "accepted_sha" not in rec:
            with st.locked(app.name, rec["pull"]) as cur:
                if cur and "accepted_sha" not in cur:
                    own = f"(pac run {cur['run_id']})" in pac_forge.commit_message(app.mirror, cur["head_sha"])
                    cur["accepted_sha"] = cur["head_sha"] if own else ""
                    st.save(cur)
    # Every pass: per item, the newest open submission is current, the older ones superseded.
    for current in ci_feedback.current_by_item(st.all(app.name)).values():
        _supersede(st, current)


def _minutes_since(stamp: str) -> float:
    try:
        then = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return 0.0
    return (datetime.now(timezone.utc) - then).total_seconds() / 60


def _incorporated_text(rec: dict) -> str:
    return (f"Every commit of this pull request (head `{rec['head_sha'][:12]}`) is already on the base branch, "
            "so there is nothing left to merge: closing it. The branch stays; reopen if that is wrong.\n\n"
            "_pac CI feedback_")


def _end_if_closed(st, rec: dict, pr: dict, out: dict) -> bool:
    """End the record of a merged or closed pull request (the caller holds its lock)."""
    if not (pr["merged"] or pr["state"] == "closed"):
        return False
    rec["state"], rec["ended_at"], rec["apply"] = ("merged" if pr["merged"] else "closed"), ci_feedback.now(), ""
    st.save(rec)
    out["ended"].append({"pull": rec["pull"], "state": rec["state"]})
    return True


def _reconcile_one(app: App, pull: int, in_run: bool, busy: set[int], out: dict) -> dict:
    st = store()
    forge = _forge(app)
    with st.locked(app.name, pull) as rec:
        if rec is None:
            return {}
        if rec["state"] != "open":
            return rec["ci"]
        # Refresh first: a deferred change is applied only if it still describes this head.
        pr = forge.pull(pull)
        if _end_if_closed(st, rec, pr, out):
            return rec["ci"]
        if pr["head_sha"] and pr["head_sha"] != rec["head_sha"]:
            # Someone pushed: CI's word on the old head, and anything waiting to be applied from
            # it, no longer applies; the review's acceptance stays with the commit it reviewed.
            rec.setdefault("heads", []).append({"sha": rec["head_sha"], "until": ci_feedback.now()})
            rec["head_sha"], rec["apply"] = pr["head_sha"], ""
        if not in_run and pac_forge.contained(app.mirror, rec["head_sha"], pr.get("base") or app.base_branch):
            forge.close_pull(pull, _incorporated_text(rec))
            rec["state"], rec["ended_at"], rec["apply"] = "incorporated", ci_feedback.now(), ""
            st.save(rec)
            tracker().comment(rec["wp_id"], (
                f"Pull request {rec['url']} was closed by PAC: all of its commits are already on the base branch "
                f"(head `{rec['head_sha'][:12]}`). Its CI result no longer matters for this item.\n\n_pac CI feedback_"))
            out["ended"].append({"pull": pull, "state": "incorporated"})
            return rec["ci"]
        if rec.get("superseded_by") and not in_run:
            st.save(rec)  # watched for merge/close only; the item's current submission decides
            return rec["ci"]
        if not in_run and rec.get("apply") and _settle(rec, busy, out):
            st.save(rec)
        status = forge.status_detail(rec["head_sha"], app.ci_status)
        key = ci_feedback.execution_key(rec["head_sha"], status, app.ci_dashboard)
        if key in rec["processed"]:
            st.save(rec)
            return rec["ci"]
        state = (status or {}).get("state", "")
        same = rec["ci"].get("key") == key
        since = rec["ci"].get("since") if same and rec["ci"].get("since") else ci_feedback.now()
        if state in ("", "pending"):
            rec["ci"] = {"class": ci_feedback.PENDING, "state": state or "absent", "key": key, "since": since,
                         "reason": "CI has not reported on this head yet" if not state else "CI is running",
                         "packet": ""}
            st.save(rec)
            out["pending"].append({"pull": pull, "reason": rec["ci"]["reason"]})
            return rec["ci"]
        if state == "success":
            rec["ci"] = {"class": ci_feedback.PASSED, "state": state, "key": key, "since": since,
                         "reason": (status or {}).get("description", ""), "packet": ""}
            _report_success(rec, in_run, busy, out)
        else:
            packet = _capture(app, rec, status)
            cls, reason = ci_feedback.classify(packet, _minutes_since(since))
            if cls == ci_feedback.PENDING:
                rec["ci"] = {"class": cls, "state": state, "key": key, "since": since, "reason": reason, "packet": ""}
                st.save(rec)
                out["pending"].append({"pull": pull, "reason": reason})
                return rec["ci"]
            others = []
            for other in st.all(app.name):
                path = other["ci"].get("packet")
                if other["pull"] != pull and other["ci"].get("class") in (ci_feedback.REGRESSION, ci_feedback.SHARED) \
                        and path and Path(path).is_file():
                    others.append((other["pull"], json.loads(Path(path).read_text())))
            shared = ci_feedback.shared_with(packet, others)
            failing = set((packet.get("tests") or {}).get("new_failures") or [])
            if cls == ci_feedback.REGRESSION and failing and set(shared) == failing and not (packet.get("lint") or {}).get("violations"):
                cls, reason = ci_feedback.SHARED, (f"{len(failing)} newly failing test(s), all also failing newly on "
                                                   "another open pull request in the same environment and baseline")
            packet["class"], packet["reason"] = cls, reason
            path = st.save_packet(packet)
            rec["ci"] = {"class": cls, "state": state, "key": key, "since": since, "reason": reason, "packet": str(path)}
            _report_failure(rec, packet, cls, reason, shared, path, in_run, busy, out)
        rec["processed"] = (rec["processed"] + [key])[-50:]
        st.save(rec)
        return rec["ci"]


def _capture(app: App, rec: dict, status: dict) -> dict:
    """The failure packet: read from the CI now, or as much as can be said without it."""
    ref = ci_feedback.run_of(status.get("target_url", ""), app.ci_dashboard)
    if ref is None:
        packet = {"schema": ci_feedback.PACKET_SCHEMA, "captured_at": ci_feedback.now(), "repository": rec["repository"],
                  "work_item": rec["work_item"], "pull": rec["pull"], "pull_url": rec["url"], "head_sha": rec["head_sha"],
                  "status": status, "pipeline_run": {"name": f"status-{status.get('id', 0)}", "namespace": ""},
                  "tested": {}, "environment": {}, "tasks": [], "failed_tasks": [], "lint": None, "tests": None,
                  "excerpts": {}, "retries": [],
                  "missing": ["the status links to no CI run under the configured dashboard (ci.dashboard)"]}
        return packet
    tekton = ci_feedback.Tekton(app.ci_dashboard, ref[0])
    try:
        others = [r for r in tekton.runs_for({f"{app.ci_label_prefix}pr": str(rec["pull"]), f"{app.ci_label_prefix}sha": rec["head_sha"]})
                  if r["metadata"]["name"] != ref[1]]
        return ci_feedback.capture(tekton, ref[1], status, rec, others, label_prefix=app.ci_label_prefix)
    except ci_feedback.CIError as exc:
        raise RuntimeError(f"CI unreachable, will retry: {exc}") from None


def _comment_and_attach(wp_id: int, text: str, packet_path: Path | None = None):
    if packet_path is not None:
        data = packet_path.read_bytes()
        if len(data) <= 2 * 1024 * 1024:
            tracker().attach(wp_id, f"ci-{packet_path.name}", data, content_type="application/json")
    tracker().comment(wp_id, text)


def _settle(rec: dict, busy: set[int], out: dict) -> bool:
    """Apply the CI result's field changes to the item (rec["apply"] holds the class), unless a
    run holds it (a running WorkItemRun, also one parked for a decision, or the tracker's In
    progress): then they wait for a later pass. Returns True when settled."""
    cls = rec.get("apply") or ""
    if not cls:
        return True
    if rec["wp_id"] in busy:
        return False
    try:
        return _settle_now(rec, cls, out)
    except Exception as exc:  # the comment is already posted: keep "apply" and retry next pass
        out["errors"].append({"pull": rec["pull"], "error": f"settle: {type(exc).__name__}: {exc}"[:300]})
        return False


def _settle_now(rec: dict, cls: str, out: dict) -> bool:
    item = tracker().item(rec["wp_id"])
    if item.get("status") == "In progress":
        return False
    changes = ci_feedback.item_changes(item, cls, ci_feedback.acceptance_holds(rec), bool(rec.get("flagged")))
    values, status = {}, None
    if "readiness" in changes:
        values[READINESS_FIELD] = changes["readiness"]
        status = STATUS_FOR.get(changes["readiness"])
    if changes.get("decision") is True:
        values[DECISION_FIELD] = True
        values[RUN_FIELD] = False  # a fresh run would open a second pull request
        rec["flagged"] = True
    elif changes.get("decision") is False:
        values[DECISION_FIELD] = False
        rec["flagged"] = False
    if values:
        tracker().update(rec["wp_id"], values, status=status, notify=False)
    if changes.get("readiness") == "REVIEW_READY":
        tracker().comment(rec["wp_id"], (
            f"CI passed on pull request {rec['url']} (head `{rec['head_sha'][:12]}`), and every exit criterion "
            f"was met: readiness is now REVIEW_READY (In review). Merge, then it is Done.\n\n_pac CI feedback_"))
        out["promoted"].append({"item": rec["work_item"], "pull": rec["pull"]})
    rec["apply"] = ""
    return True


def _report_failure(rec, packet, cls, reason, shared, path, in_run, busy, out):
    incident = rec["incidents"][-1] if rec["incidents"] and not rec["incidents"][-1].get("resolved_at") else None
    if incident is None:
        incident = {"opened_at": ci_feedback.now(), "observations": []}
        rec["incidents"].append(incident)
    incident["observations"].append({"key": rec["ci"]["key"], "class": cls, "packet": str(path), "at": ci_feedback.now()})
    _comment_and_attach(rec["wp_id"], ci_feedback.failure_comment(rec, packet, cls, reason, shared), path)
    # In a run, the run's own finish sets the fields (and flags the item); otherwise they are
    # settled now or later.
    rec["apply"] = "" if in_run else cls
    if in_run:
        rec["flagged"] = True
    settled = in_run or _settle(rec, busy, out)
    out["reported"].append({"item": rec["work_item"], "pull": rec["pull"], "class": cls, "settled": settled})


def _report_success(rec, in_run, busy, out):
    incident = rec["incidents"][-1] if rec["incidents"] and not rec["incidents"][-1].get("resolved_at") else None
    if incident is not None:
        incident["resolved_at"] = ci_feedback.now()
    if in_run:
        rec["apply"] = ""
        return
    if incident is not None:
        tracker().comment(rec["wp_id"], (
            f"CI passed on pull request {rec['url']} (head `{rec['head_sha'][:12]}`): the failure reported "
            f"earlier is resolved.\n\n_pac CI feedback_"))
    rec["apply"] = ci_feedback.PASSED
    _settle(rec, busy, out)


@activity.defn
def assess_review(args: dict) -> dict:
    app = app_of(args["repository"])
    dispositions = tuple(args.get("dispositions") or app.dispositions)
    return prompts.assess(args["report"], [tuple(c) for c in args["criteria"]], dispositions)


# ---- the router ---------------------------------------------------------------------------------
ROUTER_SUMMARY = "Router: route health, cooldowns and usage, from every attempt's report"


async def _router_handle():
    """The Router workflow, started if it isn't running."""
    from temporalio.common import WorkflowIDConflictPolicy

    await CLIENT.start_workflow("Router", id=pac_router.ROUTER_ID, task_queue=CONTROL_QUEUE,
                                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                                static_summary=ROUTER_SUMMARY)
    return CLIENT.get_workflow_handle(pac_router.ROUTER_ID)


@activity.defn
async def router_pick(args: dict) -> list[str]:
    """The candidate routes that aren't cooling, in the order to try them."""
    handle = await _router_handle()
    raw = await handle.query("health")
    health = {k: pac_router.RouteHealth(**v) for k, v in (raw or {}).items()}
    return pac_router.order_candidates(list(args["candidates"]), health, datetime.now(timezone.utc))


@activity.defn
async def router_wait(args: dict) -> int | None:
    """Seconds until the first cooling route among the candidates is open again (None: none cooling)."""
    handle = await _router_handle()
    raw = await handle.query("health")
    health = {k: pac_router.RouteHealth(**v) for k, v in (raw or {}).items()}
    return pac_router.wait_seconds(list(args["candidates"]), health, datetime.now(timezone.utc))


def utcnow() -> datetime:
    """Wall-clock time for judging cooldown expiry; a seam so tests can run on a virtual clock."""
    return datetime.now(timezone.utc)


async def _router_snapshot() -> dict:
    """Read-only: never creates a Router (an empty one would have forgotten every operator control)."""
    return await CLIENT.get_workflow_handle(pac_router.ROUTER_ID).query("route_state")


@activity.defn
async def router_gate(args: dict) -> dict:
    """Which of these candidate routes may start now (operator control, provider cooldown and
    configuration together), best first, and when the rest might open. Raises when the router
    cannot be read: the caller must not fall back to the static order."""
    from pac import route_control

    snapshot = await _router_snapshot()
    if snapshot.get("inventory") is None:
        raise ApplicationError("the router has no route inventory yet (recreated or not synced)", non_retryable=True)
    return route_control.gate(list(args["candidates"]), snapshot, utcnow())


@activity.defn
def route_audit_append(event: dict) -> bool:
    """Write one operator action to the durable audit log (idempotent on its seq)."""
    from pac import route_audit

    return route_audit.append(CONFIG.routes.state_dir, event)


def router_inventory(routes: Routes) -> dict:
    return {"routes": {r: {"models": list(p.models), "cap": p.cap, "cli": p.cli, "account": p.account}
                       for r, p in routes.pools.items()}}


async def sync_router_inventory(client, routes: Routes) -> dict:
    """Tell the router which routes the configuration defines (control worker, at start)."""
    from temporalio.common import WorkflowIDConflictPolicy

    await client.start_workflow("Router", id=pac_router.ROUTER_ID, task_queue=CONTROL_QUEUE,
                                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                                static_summary=ROUTER_SUMMARY)
    handle = client.get_workflow_handle(pac_router.ROUTER_ID)
    return await handle.execute_update("sync_inventory", router_inventory(routes), result_type=dict)


ADMISSION_TIMEOUT = 20  # seconds the agent worker waits for the router's answer


async def admit_attempt(route: str) -> dict:
    """The final admission check before a CLI starts, answered by the Router workflow so it is
    serialized with operator commands. Fails closed: no answer is a denial."""
    if CLIENT is None:
        return {"admitted": False, "code": "router_unavailable", "reason": "this worker has no router connection", "until": None}
    try:
        handle = CLIENT.get_workflow_handle(pac_router.ROUTER_ID)
        return await asyncio.wait_for(handle.execute_update("admit", {"route": route}, result_type=dict),
                                      ADMISSION_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - any failure to get an answer denies
        return {"admitted": False, "code": "router_unavailable",
                "reason": f"the router did not answer: {type(exc).__name__}", "until": None}


def route_of_queue(task_queue: str) -> str:
    """The route a pool's task queue serves (pool_queue's inverse); '' for any other queue."""
    prefix = "pac-agent/"
    return task_queue[len(prefix):] if task_queue.startswith(prefix) else ""


@activity.defn
async def router_report(args: dict) -> None:
    """Tell the router how an attempt ended on its route."""
    from temporalio.common import WorkflowIDConflictPolicy

    usage = args.get("usage") or {}
    percent = None
    limits = usage.get("rate_limits") if isinstance(usage, dict) else None
    if isinstance(limits, dict):
        for window in ("primary", "secondary"):
            w = limits.get(window)
            if isinstance(w, dict) and w.get("used_percent") is not None:
                percent = max(percent or 0.0, float(w["used_percent"]))
    report = {"route": args["route"], "status": args["status"], "reset_in_seconds": args.get("reset_in_seconds"),
              "detail": args.get("detail", ""), "used_percent": percent}
    await CLIENT.start_workflow("Router", id=pac_router.ROUTER_ID, task_queue=CONTROL_QUEUE,
                                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                                start_signal="report", start_signal_args=[report], static_summary=ROUTER_SUMMARY)


# ---- intake ---------------------------------------------------------------------------------------
@activity.defn
async def intake_scan(args: dict) -> dict:
    """One pass: start a run for every ticked, independent item; relay the owner's new comments
    on items whose run waits for a decision. Returns what it did."""
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.common import WorkflowIDConflictPolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    out = {"started": [], "skipped": [], "relayed": []}
    running = []
    async for wf in CLIENT.list_workflows('WorkflowType = "WorkItemRun" AND ExecutionStatus = "Running"'):
        try:
            state = await CLIENT.get_workflow_handle(wf.id).query("status")
        except Exception as exc:  # a run mid-replay or just finished
            out["skipped"].append({"workflow": wf.id, "reason": f"status query failed: {exc}"[:200]})
            continue
        state["workflow_id"] = wf.id
        running.append(state)
    # Owner comments after the decision comment become rulings.
    for state in running:
        if state.get("stage") == "decide" and state.get("decision_after_id") and state.get("wp_id"):
            comments = tracker().comments_since(state["wp_id"], state["decision_after_id"], by_user=CONFIG.owner_id)
            if comments:
                latest = comments[-1]
                await CLIENT.get_workflow_handle(state["workflow_id"]).signal("ruling", args=[latest["text"], latest["id"]])
                out["relayed"].append({"workflow": state["workflow_id"], "comment": latest["id"]})
    running_wp = {s.get("wp_id") for s in running}
    # An item whose PAC pull request is open and not green gets no fresh run: CI pending means
    # wait, and a red one is fixed on its branch (a fresh run would open a second pull request).
    held = {wp: rec for wp, rec in ci_feedback.current_by_item(store().all()).items()
            if rec["ci"].get("class") != ci_feedback.PASSED}
    for item in tracker().authorized():
        wp = item["wp_id"]
        if wp in running_wp:
            continue
        if wp in held:
            rec = held[wp]
            out["skipped"].append({"item": item["work_item"], "reason":
                                   f"pull request #{rec['pull']} is open with CI {rec['ci'].get('class') or 'not checked yet'}; "
                                   "close it to start over from the base"})
            continue
        app = CONFIG.apps.get(item["repository"])
        if app is None:
            out["skipped"].append({"item": item["work_item"], "reason": f"no app contract for {item['repository']!r}"})
            continue
        runnable = item["readiness"] in ("LOCAL_READY", "RECONCILE") or (
            item["readiness"] in ("BLOCKED_OWNER", "RECOVERY_GATED") and item["decision_needed"])
        if not runnable:
            out["skipped"].append({"item": item["work_item"], "reason": f"readiness {item['readiness']}"})
            continue
        clash = next((s for s in running if runs.scopes_overlap(item["scope"], s.get("scope") or [])), None)
        if clash is None:
            linked = tracker().relations(wp)
            clash = next((s for s in running if s.get("wp_id") in linked), None)
        if clash is not None:
            out["skipped"].append({"item": item["work_item"], "reason": f"not independent of {clash['workflow_id']}"})
            continue
        try:
            params = runs.build_run_params(CONFIG.routes, app, wp, by_hand=False, started_by="intake")
        except ValueError as exc:
            out["skipped"].append({"item": item["work_item"], "reason": str(exc)})
            continue
        wf_id = runs.workflow_id(app.name, item["work_item"] or str(wp))
        meta = summary.start_metadata(item["work_item"], item.get("subject", ""), item.get("next_step", ""),
                                      [c.route + ":" + c.model for c in params.implementer_routes],
                                      [c.route + ":" + c.model for c in params.reviewer_routes],
                                      "intake, on the owner's tick")
        try:
            await CLIENT.start_workflow("WorkItemRun", params, id=wf_id, task_queue=CONTROL_QUEUE,
                                        id_conflict_policy=WorkflowIDConflictPolicy.FAIL, **meta)
        except WorkflowAlreadyStartedError:
            out["skipped"].append({"item": item["work_item"], "reason": "already running"})
            continue
        running.append({"workflow_id": wf_id, "wp_id": wp, "scope": item["scope"]})
        out["started"].append({"item": item["work_item"], "workflow": wf_id})
    _ = WorkflowExecutionStatus  # imported for clarity of the query above
    return out


@activity.defn
def close_merged(args: dict) -> dict:
    """Items in review whose own pull request was merged become Done; the merge is the owner's
    acceptance of a change set that already met every exit criterion. Items this one blocked
    and that have no open predecessor left are flagged for the owner, as is an item whose pull
    request was closed unmerged. See closing.py for the decisions."""
    out = {"done": [], "unblocked": [], "flagged": [], "waiting": []}
    pulls_by_app: dict[str, list[dict]] = {}
    for item in tracker().in_status("In review"):
        if item["readiness"] != "REVIEW_READY" or not item["work_item"]:
            continue
        app = CONFIG.apps.get(item["repository"])
        if app is None:
            continue
        if app.name not in pulls_by_app:
            forge = pac_forge.Forge(app.forge_api, app.forge_owner, app.forge_repo, CONFIG.publisher_credentials)
            pulls_by_app[app.name] = forge.pulls()
        pull = closing.latest_pull(pulls_by_app[app.name], f"{app.branch_prefix}{item['work_item'].lower()}/")
        verdict = closing.outcome(item, pull)
        if verdict == closing.DONE:
            tracker().update(item["wp_id"], {RUN_FIELD: False, DECISION_FIELD: False}, status="Done", notify=False)
            tracker().comment(item["wp_id"], closing.done_comment(item, pull))
            out["done"].append({"item": item["work_item"], "pull": pull["number"]})
            for dep in tracker().dependents(item["wp_id"]):
                dependent = tracker().item(dep)
                if dependent["readiness"] != "BLOCKED_DEP" or dependent["decision_needed"]:
                    continue
                if any(not tracker().is_closed(b) for b in tracker().blockers(dep)):
                    continue
                tracker().update(dep, {DECISION_FIELD: True}, notify=False)
                tracker().comment(dep, closing.unblocked_comment(dependent, item))
                out["unblocked"].append({"item": dependent["work_item"], "after": item["work_item"]})
        elif verdict == closing.CLOSED:
            tracker().update(item["wp_id"], {DECISION_FIELD: True}, notify=False)
            tracker().comment(item["wp_id"], closing.closed_comment(item, pull))
            out["flagged"].append({"item": item["work_item"], "pull": pull["number"]})
        elif verdict == closing.WAITING:
            out["waiting"].append({"item": item["work_item"], "pull": pull["number"]})
    return out


@activity.defn
def cleanup_checkout(args: dict) -> None:
    """End of run: the checkout and the attempts' scratch are disposable (the branch is on the
    forge); prompts, outputs and logs stay. Only this run's own directory is touched."""
    base = run_dir(args["run_id"])
    for name in ("repo", pac_forge.GIT_DIR, "tmp"):
        pac_forge.remove_checkout(base / name)


@activity.defn
def save_output(args: dict) -> str:
    """Keep a stage's reply under the run's out/ directory. Returns the path."""
    base = run_dir(args["run_id"])
    secure_run_dir(base)
    path = base / "out" / f"{args['stage']}.md"
    path.write_text(args["text"] or "")
    return str(path)


# ---- the agent ---------------------------------------------------------------------------------
AGENT_LIMITS = {"scratch_gb": 20, "floor_gb": 15}  # set by the agent worker from routes.yaml
# This pool's socket of the host-side attempt launcher (pac.launcher), set by the agent worker
# when the deployment turned the launcher on. Then the CLI never runs in the agent worker:
# a missing socket is an error, not a reason to fall back to running it here.
LAUNCHER_SOCKET: str | None = None
# The type of the ApplicationError run_agent raises when the launcher refused the attempt, lost
# it, or failed itself: no verdict on the provider. workflows.worker_lost treats it as a lost worker.
LAUNCHER_ERROR = "AttemptLauncher"


def attempt_scratch(params: AgentParams) -> tuple[Path, dict[str, str]]:
    """The attempt's own TMPDIR (under its run directory, removed with the run) and the
    environment that points every temp-file convention at it."""
    base = Path(params.prompt_path).parent.parent
    tmp = base / "tmp" / params.stage
    tmp.mkdir(parents=True, exist_ok=True)
    env = {k: str(tmp) for k in ("TMPDIR", "TMP", "TEMP", "CLAUDE_CODE_TMPDIR")}
    return tmp, env


@activity.defn
async def run_agent(params: AgentParams) -> AgentResult:
    """One attempt on this pool's CLI. Heartbeats every 20 s; cancellation kills the CLI. The
    attempt writes scratch to its own TMPDIR and runs under a budget (pac.agent.Budget)."""
    # The last gate: an activity scheduled before an operator paused this route must not launch
    # its CLI afterwards. Nothing below (scratch, prompt, CLI) happens unless the router admits it.
    route = route_of_queue(activity.info().task_queue)
    admission = await admit_attempt(route)
    if not admission.get("admitted"):
        return AgentResult(status="not_admitted", detail=f"{admission.get('code')}: {admission.get('reason', '')}"[:400],
                           message=admission.get("until") or "")
    prompt = Path(params.prompt_path).read_text()
    log_path = str(Path(params.prompt_path).parent.parent / "logs" / f"{params.stage}.log")
    if LAUNCHER_SOCKET:
        return await _run_through_launcher(params, prompt, log_path)
    tmp, tmp_env = attempt_scratch(params)
    environment = {**params.environment, **tmp_env}
    budget = pac_agent.Budget(
        scratch=[params.workdir, str(tmp)], max_bytes=AGENT_LIMITS["scratch_gb"] * 2**30,
        floor_path=str(tmp), floor_bytes=AGENT_LIMITS["floor_gb"] * 2**30,
        marker=f"{params.run_id}/{params.stage}/{os.getpid()}")
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()  # the activity context, for heartbeats from the thread
    cancelled = {"flag": False}

    def heartbeat(elapsed):
        if cancelled["flag"]:
            raise asyncio.CancelledError()
        loop.call_soon_threadsafe(context.run, activity.heartbeat, {"elapsed": int(elapsed), "stage": params.stage})

    task = loop.run_in_executor(None, lambda: pac_agent.run(
        params.cli, params.model, prompt, params.workdir, environment, params.timeout,
        read_only=params.read_only, max_turns=params.max_turns, log_path=log_path, heartbeat=heartbeat,
        budget=budget))
    # The attempt's scratch goes when the CLI is done, however it ends (also after a cancel,
    # when the thread finishes): files it made are the agent user's, 0700 dirs included.
    task.add_done_callback(lambda _: shutil.rmtree(tmp, ignore_errors=True))
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled["flag"] = True
        raise
    return AgentResult(status=result.status, message=result.message, detail=result.detail,
                       seconds=result.seconds, usage=json.loads(json.dumps(result.usage)),
                       reset_in_seconds=result.reset_in_seconds, log_path=log_path)



async def _run_through_launcher(params: AgentParams, prompt: str, log_path: str) -> AgentResult:
    """The attempt in a container of its own, started by the host-side launcher over this
    pool's socket. The launcher decides the CLI, image, environment and budget from routes.yaml
    and makes the attempt's scratch; this sends what the workflow decided and relays heartbeats.
    Cancelling closes the connection (at the launcher's next heartbeat), which removes the
    attempt's container."""
    from pac import attempt, launcher

    spec = attempt.AttemptSpec.from_agent_params(params, prompt)
    request = {"run_id": spec.run_id, "stage": spec.stage, "role": spec.role, "model": spec.model,
               "workdir": spec.workdir, "prompt": spec.prompt, "max_turns": spec.max_turns, "timeout": spec.timeout}
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    cancelled = {"flag": False}

    def heartbeat(elapsed):
        if cancelled["flag"]:
            raise asyncio.CancelledError()
        loop.call_soon_threadsafe(context.run, activity.heartbeat, {"elapsed": int(elapsed), "stage": params.stage})

    task = loop.run_in_executor(None, lambda: launcher.request_attempt(LAUNCHER_SOCKET, request, heartbeat=heartbeat))
    try:
        result, text = await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled["flag"] = True
        raise
    except (launcher.LauncherRefused, launcher.LauncherLost, sandbox.SandboxError) as exc:
        what = {launcher.LauncherRefused: "refused", launcher.LauncherLost: "lost"}.get(type(exc), "failed")
        raise ApplicationError(f"attempt launcher {what}: {exc}"[:2000], type=LAUNCHER_ERROR, non_retryable=True) from None
    try:
        Path(log_path).write_text(text)
    except OSError as exc:  # the result stands; the log is the operator's, not the workflow's
        activity.logger.warning("could not keep the attempt's log at %s: %s", log_path, exc)
        log_path = ""
    return AgentResult(status=result.status, message=result.message, detail=result.detail,
                       seconds=result.seconds, usage=json.loads(json.dumps(result.usage)),
                       reset_in_seconds=result.reset_in_seconds, log_path=log_path)

CONTROL_ACTIVITIES = [
    tracker_read, tracker_claim, tracker_comment, tracker_criteria, tracker_decide, tracker_resume, tracker_finish,
    tracker_attach, tracker_rulings, prepare, write_prompt, verify_scope, run_verify, commit_push, publish,
    ci_status, submission_register, ci_reconcile, assess_review, save_output, router_pick, router_wait, router_gate, route_audit_append, router_report, intake_scan, close_merged, cleanup_checkout,
]
AGENT_ACTIVITIES = [run_agent]
SANDBOX_ACTIVITIES = [run_checks]
