"""WorkItemRun: one workflow per work item, the end-to-end record of a run.

claim → prepare → [scout] → implement → verify → review → (revise → verify → review)* →
publish → wait for CI → finally. Attempt is a child workflow per agent stage: it tries the
role's routes in order, moving to the next pool on a quota or login failure, so the parent's
page shows every attempt as a child. Owner decisions are signals.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError, TimeoutType
from temporalio.exceptions import TimeoutError as TemporalTimeout  # not the builtin TimeoutError the waits catch

with workflow.unsafe.imports_passed_through():
    from pac import activities, summary, verify
    from pac.config import CONTROL_QUEUE, SANDBOX_QUEUE, pool_queue

ONCE = RetryPolicy(maximum_attempts=1)
CONTROL = dict(task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(minutes=15), retry_policy=ONCE)
ACCEPTED = ("GO", "ACCEPT_EVIDENCE_ONLY")
NO_WORK = ("quota", "login", "model_unavailable", "tool_unavailable")
COOL_WAIT_MAX = 3 * 3600    # an attempt waits at most this long, in all, for cooling routes
COOL_WAIT_STEP = 15 * 60    # and re-asks the router at least this often
OPERATOR_HOLD_STEP = 10 * 60  # an operator pause has no expiry: re-ask this often (= the longest wait after a resume)
ROUTER_DOWN_STEP = 60         # the router cannot be read: no route is assumed open; ask again
ADMISSION_DENIALS = 3         # not admitted this many times on one route in a row: leave it for now

SA_ITEM = SearchAttributeKey.for_keyword("PacItem")
SA_REPO = SearchAttributeKey.for_keyword("PacRepo")
SA_STAGE = SearchAttributeKey.for_keyword("PacStage")
SA_ROUTE = SearchAttributeKey.for_keyword("PacRoute")


@dataclass
class RouteCandidate:
    route: str  # cli/account/pool
    cli: str
    account: str
    model: str

    @property
    def login(self) -> str:
        """The subscription this route spends: cli/account."""
        return f"{self.cli}/{self.account}"


@dataclass
class AttemptParams:
    run_id: str
    stage: str
    role: str  # implementer | reviewer | scout
    candidates: list[RouteCandidate]
    workdir: str
    prompt_path: str
    read_only: bool
    max_turns: int
    timeout: int
    environment: dict[str, str] = field(default_factory=dict)
    cooling: list[str] = field(default_factory=list)  # routes to skip
    heartbeat_seconds: int = 180   # an agent worker silent this long is lost


@dataclass
class AttemptResult:
    status: str  # ok | exhausted | error | max_turns | stopped
    route: str = ""
    account: str = ""
    message: str = ""
    detail: str = ""
    seconds: float = 0.0
    tried: list[str] = field(default_factory=list)
    cooled: list[str] = field(default_factory=list)
    log_path: str = ""


@dataclass
class RunParams:
    wp_id: int
    repository: str
    by_hand: bool = False
    started_by: str = ""
    implementer_routes: list[RouteCandidate] = field(default_factory=list)
    reviewer_routes: list[RouteCandidate] = field(default_factory=list)
    scout_routes: list[RouteCandidate] = field(default_factory=list)
    review_rounds: int = 3
    max_turns: int = 60
    agent_timeout: int = 7200
    reviewer_timeout: int = 3600
    check_timeout: int = 1800  # seconds per check, in the sandbox
    environment: dict[str, str] = field(default_factory=dict)
    ci_wait_minutes: int = 60
    decision_timeout_days: int = 7
    branch_prefix: str = "pac/"
    pr_title: str = "{item}: {subject}"
    search_attributes: bool = False
    ui_url: str = ""  # base URL of the Temporal UI for links in comments


@dataclass
class RunResult:
    outcome: str
    branch: str = ""
    pull_request: str = ""
    sha: str = ""
    ci: str = ""
    rounds: int = 0
    detail: str = ""
    ci_class: str = ""  # pending | passed | regression | shared | infrastructure | inconclusive | none


def worker_lost(exc: ActivityError) -> bool:
    """The activity's heartbeat stopped: its agent worker was restarted, killed or lost with
    its host. Or the attempt launcher refused, lost or failed the attempt (run_agent's
    LAUNCHER_ERROR): the same for the workflow, no verdict on the provider. Every other failure
    is the attempt's own (the CLI, the provider). Replay-safe: no history recorded before the
    launcher holds that error type."""
    if isinstance(exc.cause, ApplicationError) and exc.cause.type == activities.LAUNCHER_ERROR:
        return True
    return isinstance(exc.cause, TemporalTimeout) and exc.cause.type == TimeoutType.HEARTBEAT


@workflow.defn
class Attempt:
    """One agent stage: the first route that does work wins; quota and login failures move
    on to the next route. Signals: move(route) cancels the running attempt and continues
    on that route; stop() ends the attempt."""

    def __init__(self):
        self._move: str | None = None
        self._stop = False
        self.ui = False  # UI summaries (memo, details, activity summaries): new runs only

    @workflow.signal
    def move(self, route: str):
        self._move = route

    async def _gate(self, routes: list[str]) -> dict | None:
        """The router's verdict on these routes (operator control, provider cooldown,
        configuration). None when the router cannot be read: the caller holds; it never
        falls back to the static order."""
        try:
            return await workflow.execute_activity(
                activities.router_gate, {"candidates": routes},
                summary="router: which routes are open" if self.ui else None,
                task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3))
        except ActivityError:
            return None

    @staticmethod
    def _hold_step(gate: dict | None) -> tuple[int, bool]:
        """How long to wait when no route is open, and whether it counts against COOL_WAIT_MAX.
        An unreadable router is asked again soon (counted, so an outage ends the attempt in the
        end); an operator pause with no expiry, or an operator cooldown, is the operator's
        decision and is waited out without a budget; a provider cooldown keeps its budget."""
        if gate is None:
            return ROUTER_DOWN_STEP, True
        if gate["indefinite"]:
            return OPERATOR_HOLD_STEP, False
        if gate["wait_seconds"]:
            if gate["operator_held"]:
                return min(gate["wait_seconds"], OPERATOR_HOLD_STEP), False
            return min(gate["wait_seconds"], COOL_WAIT_STEP), True
        return 0, True

    async def _report(self, route: str, status: str, detail: str):
        try:
            await workflow.execute_activity(
                activities.router_report, {"route": route, "status": status, "reset_in_seconds": None,
                                           "detail": detail, "usage": {}},
                summary=f"router: {route} reported {status}" if self.ui else None,
                task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3))
        except ActivityError:
            pass

    @workflow.signal
    def stop(self):
        self._stop = True

    @workflow.run
    async def run(self, p: AttemptParams) -> AttemptResult:
        self.ui = workflow.patched("ui-summaries")
        controls = workflow.patched("operator-controls")  # runs started before it keep the old gate
        tried, cooled = [], list(p.cooling)
        queue = list(p.candidates)
        waited = 0
        errors = []
        denials: dict[str, int] = {}
        skip: set[str] = set()   # routes left alone for this round after repeated denials (not provider cooling)
        blocked_now = ""
        while queue and not self._stop:
            if controls:
                gate = await self._gate([c.route for c in queue if c.route not in cooled and c.route not in skip])
                order = gate["open"] if gate else []
                blocked_now = ("the router could not be read" if gate is None else gate["reason"]) or blocked_now
                if not order:
                    step, counted = self._hold_step(gate)
                    if gate is not None and gate.get("nothing_configured"):
                        break  # none of the remaining routes is configured: nothing to wait for
                    if step and not (counted and waited >= COOL_WAIT_MAX):
                        step = min(step, COOL_WAIT_MAX - waited) if counted else step
                        if self.ui:
                            workflow.upsert_memo({"doing": f"waiting: {blocked_now}"[:300]})
                        try:
                            await workflow.wait_condition(lambda: self._stop, timeout=timedelta(seconds=step))
                        except TimeoutError:
                            pass
                        waited += step if counted else 0
                        cooled, denials, skip = [], {}, set()   # the router decides again what is blocked
                        continue
                    break
            else:
                # Ask the router which of the remaining routes are not cooling, busiest last.
                try:
                    order = await workflow.execute_activity(
                        activities.router_pick, {"candidates": [c.route for c in queue if c.route not in cooled]},
                        summary="router: which routes are open" if self.ui else None,
                        task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=RetryPolicy(maximum_attempts=3))
                except ActivityError:
                    order = [c.route for c in queue if c.route not in cooled]  # router unavailable: static order
                if not order:
                    # Every remaining route is cooling (quota, login, an unavailable model). That is
                    # transient: wait for the first one to open again, up to COOL_WAIT_MAX in all,
                    # instead of ending the attempt and asking the owner.
                    if workflow.patched("wait-for-cooling") and waited < COOL_WAIT_MAX:
                        try:
                            wait = await workflow.execute_activity(
                                activities.router_wait, {"candidates": [c.route for c in queue if c.route not in cooled]},
                                summary="router: how long until a route opens" if self.ui else None,
                                task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(seconds=30),
                                retry_policy=RetryPolicy(maximum_attempts=3))
                        except ActivityError:
                            wait = None
                        if wait:
                            step = min(wait, COOL_WAIT_STEP, COOL_WAIT_MAX - waited)
                            if self.ui:
                                workflow.upsert_memo({"doing": f"waiting {step // 60} min for a provider to cool"})
                            try:
                                await workflow.wait_condition(lambda: self._stop, timeout=timedelta(seconds=step))
                            except TimeoutError:
                                pass
                            waited += step
                            cooled = []   # the router's health decides again what is still cooling
                            continue
                    break
            queue = [c for r in order for c in queue if c.route == r] + [c for c in queue if c.route not in order]
            cand = queue.pop(0)
            if cand.route in cooled or cand.route not in order:
                continue
            if self._move and self._move != cand.route:
                moved = [c for c in queue if c.route == self._move]
                if moved:
                    queue = moved + [cand] + [c for c in queue if c.route != self._move]
                    self._move = None
                    continue
            self._move = None
            tried.append(cand.route)
            agent = summary.agent_label(cand.cli, cand.model, cand.route)
            if self.ui:
                doing = summary.describe_stage(p.stage)
                workflow.upsert_memo({"doing": doing, "agent": agent, "try": len(tried)})
                workflow.set_current_details(f"**{p.stage}** · {agent} · try {len(tried)} of {len(p.candidates)}")
                parent = workflow.info().parent
                if parent is not None:
                    await workflow.get_external_workflow_handle(parent.workflow_id, run_id=parent.run_id).signal(
                        "attempt_progress", {"stage": p.stage, "route": cand.route, "agent": agent, "try": len(tried)})
            handle = workflow.start_activity(
                activities.run_agent,
                activities.AgentParams(
                    run_id=p.run_id, stage=p.stage, cli=cand.cli, model=cand.model, workdir=p.workdir,
                    prompt_path=p.prompt_path, read_only=p.read_only, max_turns=p.max_turns,
                    timeout=p.timeout, environment=p.environment,
                ),
                task_queue=pool_queue(cand.route),
                start_to_close_timeout=timedelta(seconds=p.timeout + 300),
                schedule_to_close_timeout=timedelta(seconds=p.timeout * 3 + 600),
                heartbeat_timeout=timedelta(seconds=p.heartbeat_seconds),
                retry_policy=ONCE,
                summary=f"{p.stage}: {agent}" if self.ui else None,
            )
            await workflow.wait_condition(lambda h=handle: h.done() or self._move is not None or self._stop)
            if not handle.done():
                handle.cancel()
                try:
                    await handle
                except (ActivityError, asyncio.CancelledError):
                    pass
                if self._stop:
                    return AttemptResult(status="stopped", tried=tried, cooled=cooled)
                queue.insert(0, cand)  # retried after the move target
                continue
            try:
                result: activities.AgentResult = await handle
            except ActivityError as exc:
                detail = str(exc.cause or exc)[:400]
                # A lost agent worker is not the provider failing: the route's health is left as
                # it was. And nothing else starts: the interrupted CLI may still be running in the
                # checkout, so the attempt ends in error and an operator retries once it has stopped.
                lost = worker_lost(exc)
                quiet = lost and workflow.patched("worker-loss-not-provider")
                if workflow.patched("failover-on-error") and not quiet:
                    await self._report(cand.route, "error", detail)
                held = quiet and workflow.patched("worker-loss-waits-for-operator")
                if queue and not held:
                    continue
                return AttemptResult(status="error", route=cand.route, account=cand.account, detail=detail,
                                     tried=tried, cooled=cooled)
            if result.status == "not_admitted":
                # The router refused this attempt at the door (the operator paused or cooled the
                # route after the activity was queued, or the router could not answer). Nothing
                # ran, so it is no provider failure and is not reported as one: another route is
                # considered; this one is asked again, and left alone after repeated denials.
                # Not behind the patch: it fires only on this new result, which no recorded
                # history holds, so a run started before operator controls is protected too.
                tried.pop()
                if "router_unavailable" in result.detail and controls:
                    # The agent worker could not reach the router: a shared outage, not a verdict on
                    # this route. Wait a minute (counted in the provider-wait budget), then ask again.
                    waited += ROUTER_DOWN_STEP
                    if waited >= COOL_WAIT_MAX:
                        skip.add(cand.route)
                    queue.append(cand)
                    try:
                        await workflow.wait_condition(lambda: self._stop, timeout=timedelta(seconds=ROUTER_DOWN_STEP))
                    except TimeoutError:
                        pass
                    blocked_now = f"{cand.route} not admitted: {result.detail}"
                    continue
                denials[cand.route] = denials.get(cand.route, 0) + 1
                if denials[cand.route] < ADMISSION_DENIALS:
                    queue.append(cand)
                elif controls:
                    skip.add(cand.route)   # left alone this round; never copied into `cooled`
                    queue.append(cand)
                else:
                    cooled.append(cand.route)
                blocked_now = f"{cand.route} not admitted: {result.detail}"
                continue
            try:
                await workflow.execute_activity(
                    activities.router_report, {"route": cand.route, "status": result.status,
                                               "reset_in_seconds": result.reset_in_seconds, "detail": result.detail,
                                               "usage": result.usage},
                    summary=f"router: {cand.route} reported {result.status}" if self.ui else None,
                    task_queue=CONTROL_QUEUE, start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3))
            except ActivityError:
                pass
            if result.status in NO_WORK:
                cooled.append(cand.route)
                continue
            if result.status == "error" and workflow.patched("failover-on-error"):
                # A timeout or a crash on this route: the router rests it for ERROR_COOL and
                # the attempt moves on to the next route. Only when every route has had its
                # turn does the attempt end with the last error.
                errors.append(f"{cand.route}: {result.detail or result.message or 'error'}"[:300])
                if any(c.route not in cooled for c in queue):
                    continue
                return AttemptResult(status="error", route=cand.route, account=cand.account,
                                     message=result.message, detail="; ".join(errors)[-1200:],
                                     seconds=result.seconds, tried=tried, cooled=cooled, log_path=result.log_path)
            if result.status == "max_turns":
                return AttemptResult(status="max_turns", route=cand.route, account=cand.account,
                                     message=result.message, detail=result.detail, seconds=result.seconds,
                                     tried=tried, cooled=cooled, log_path=result.log_path)
            return AttemptResult(status=result.status, route=cand.route, account=cand.account,
                                 message=result.message, detail=result.detail, seconds=result.seconds,
                                 tried=tried, cooled=cooled, log_path=result.log_path)
        return AttemptResult(status="stopped" if self._stop else "exhausted", tried=tried, cooled=cooled,
                             detail=f"tried {', '.join(tried) or 'nothing'}; cooling: {', '.join(cooled) or 'none'}"
                             + (f"; held: {blocked_now}" if controls and blocked_now else ""))


@workflow.defn
class WorkItemRun:
    def __init__(self):
        self.stage = "starting"
        self.attempt = 0
        self.round = 0
        self.route = ""
        self.branch = ""
        self.pull_request = ""
        self.sha = ""
        self.ci = ""
        self.ci_class = ""
        self.ci_feedback = False  # this run registers its pull request and reads CI through ci_reconcile
        self.pull_number = 0
        self.ruling: str | None = None
        self.rulings: list[str] = []
        self.retry_requested = False
        self.seen_rulings: list[int] = []
        self.decision_after_id: int | None = None
        self.wp_id: int | None = None
        self.move_to: str | None = None
        self.stopped = False
        self.cooled: list[str] = []
        self.child: workflow.ChildWorkflowHandle | None = None
        self.log: list[str] = []
        self.ui = False  # UI summaries (memo, details, activity summaries): new runs only
        self.agent = ""  # who is working right now, for the memo

    # -- signals and queries ----------------------------------------------------------------
    @workflow.signal
    async def ruling(self, text: str, comment_id: int | None = None):
        """The owner's answer. comment_id dedupes relays of the same tracker comment."""
        if comment_id is not None:
            if comment_id in self.seen_rulings:
                return
            self.seen_rulings.append(comment_id)
        self.rulings.append(text)
        self.ruling = text
        self.cooled = []  # a human said try again: forget this run's cooldowns

    @workflow.signal
    async def retry(self):
        """Redo the stage that stopped the run (a tooling failure), without an owner ruling."""
        self.retry_requested = True
        self.cooled = []

    @workflow.signal
    async def move(self, route: str):
        self.move_to = route
        if self.child is not None:
            await self.child.signal(Attempt.move, route)

    @workflow.signal
    async def stop(self):
        self.stopped = True
        if self.child is not None:
            await self.child.signal(Attempt.stop)

    @workflow.signal
    def attempt_progress(self, info: dict):
        """From the Attempt child: which agent it just started, so the memo shows it."""
        self.route = info.get("route") or self.route
        self.agent = info.get("agent", "")
        self._note()

    @workflow.query
    def status(self) -> dict:
        return {"stage": self.stage, "attempt": self.attempt, "round": self.round, "route": self.route,
                "branch": self.branch, "pull_request": self.pull_request, "sha": self.sha, "ci": self.ci, "ci_class": self.ci_class,
                "cooled": self.cooled, "log": self.log[-20:], "wp_id": self.wp_id,
                "scope": list(getattr(self, "prepared", None).scope) if hasattr(self, "prepared") else [],
                "decision_after_id": self.decision_after_id}

    # -- helpers ------------------------------------------------------------------------------
    def _set_stage(self, stage: str, route: str = ""):
        self.stage = stage
        self.log.append(f"{workflow.now().isoformat(timespec='seconds')} {stage}" + (f" on {route}" if route else ""))
        if self.p.search_attributes:
            updates = [SA_STAGE.value_set(stage)]
            if route:
                updates.append(SA_ROUTE.value_set(route))
            workflow.upsert_search_attributes(updates)
        self.agent = ""  # an agent stage reports its agent through attempt_progress
        self._note()

    def _note(self):
        """Memo and Details for the UI: which item, what the run is doing, which agent."""
        if not self.ui:
            return
        item = getattr(self, "item", None)
        label = summary.item_label(item.work_item, item.subject) if item is not None else ""
        doing = summary.describe_stage(self.stage)
        workflow.upsert_memo(summary.memo(label, doing, self.agent, round=self.round, branch=self.branch,
                                          pull_request=self.pull_request, ci=self.ci))
        workflow.set_current_details(summary.details(label, doing, self.agent, self.round, self.p.review_rounds,
                                                     self.branch, self.pull_request, self.ci, self.cooled))

    async def _control(self, fn, args, note: str = ""):
        """A control activity, with a one-line summary for the UI (the activity's name by default)."""
        text = (note or fn.__name__.replace("_", " ")) if self.ui else None
        return await workflow.execute_activity(fn, args, summary=text, **CONTROL)

    async def _verify(self, stage: str) -> verify.VerifyResult:
        """Scope, then the checks, then scope again. The checks run on the sandbox worker, each
        in a container of its own with only this run's checkout; they don't run at all while
        the change is outside Scope, and what they change is held to Scope as well."""
        args = {"workdir": self.prepared.workdir, "scope": self.prepared.scope}
        result = await self._control(activities.verify_scope, args, "scope check")
        if result.violations:
            result.note = "checks not run: the change must be within Scope first"
            return result
        checks = []
        if self.prepared.checks:
            timeout = self.p.check_timeout
            checks = await workflow.execute_activity(
                activities.run_checks,
                {"run_id": self.run_id, "stage": stage, "checks": self.prepared.checks, "timeout": timeout, **args},
                task_queue=SANDBOX_QUEUE, retry_policy=ONCE,
                schedule_to_start_timeout=timedelta(minutes=10),  # no sandbox worker: fail, don't hang
                start_to_close_timeout=timedelta(seconds=timeout * len(self.prepared.checks) + 300),
                heartbeat_timeout=timedelta(minutes=3),
                summary="checks in the sandbox" if self.ui else None)
            result = await self._control(activities.verify_scope, args, "scope check after the checks")
        note = "a check changed paths outside Scope" if result.violations else ""
        return verify.VerifyResult(changed=result.changed, violations=result.violations, checks=checks, note=note)

    def _links(self) -> str:
        info = workflow.info()
        parts = []
        if self.p.ui_url:
            parts.append(f"[workflow]({self.p.ui_url}/namespaces/{info.namespace}/workflows/{info.workflow_id}/{info.run_id})")
        else:
            parts.append(f"workflow `{info.workflow_id}`")
        if self.branch:
            parts.append(f"branch `{self.branch}`")
        if self.pull_request:
            parts.append(f"pull request {self.pull_request}")
        return " · ".join(parts)

    async def _attempt(self, stage: str, role: str, candidates, prompt_path: str, exclude_logins=(),
                       read_only=False, timeout=None) -> AttemptResult:
        self.attempt += 1
        cands = [c for c in candidates if c.login not in exclude_logins]
        if not cands:
            return AttemptResult(status="exhausted", detail="no route left for this role")
        params = AttemptParams(
            run_id=self.run_id, stage=stage, role=role, candidates=cands, workdir=self.prepared.workdir,
            prompt_path=prompt_path, read_only=read_only, max_turns=self.p.max_turns,
            timeout=timeout or self.p.agent_timeout, environment=self.p.environment, cooling=list(self.cooled),
        )
        self._set_stage(stage)
        meta = {}
        if self.ui:
            meta = dict(static_summary=f"{stage}: {summary.describe_stage(stage)}"[:200],
                        static_details="Routes, in order: " + ", ".join(
                            summary.agent_label(c.cli, c.model, c.route) for c in cands))
        self.child = await workflow.start_child_workflow(
            Attempt.run, params, id=f"{workflow.info().workflow_id}/{stage}", task_queue=CONTROL_QUEUE, **meta,
        )
        if self.move_to:
            await self.child.signal(Attempt.move, self.move_to)
        try:
            result: AttemptResult = await self.child
        except ChildWorkflowError as exc:
            result = AttemptResult(status="error", detail=str(exc.cause or exc)[:400])
        finally:
            self.child = None
            self.move_to = None
        for r in result.cooled:
            if r not in self.cooled:
                self.cooled.append(r)
        self.route = result.route or self.route
        if result.message:
            await self._control(activities.save_output, {"run_id": self.run_id, "stage": stage, "text": result.message})
        return result

    async def _wait_ruling(self) -> tuple[str, str | None]:
        """("ruling", text) | ("retry", None) | ("timeout", None) | ("stopped", None)."""
        self.ruling, self.retry_requested = None, False
        self._set_stage("decide")
        try:
            await workflow.wait_condition(
                lambda: self.ruling is not None or self.retry_requested or self.stopped,
                timeout=timedelta(days=self.p.decision_timeout_days))
        except asyncio.TimeoutError:
            return "timeout", None
        if self.stopped:
            return "stopped", None
        if self.ruling is not None:
            return "ruling", self.ruling
        return "retry", None

    # -- the run ------------------------------------------------------------------------------
    @workflow.run
    async def run(self, p: RunParams) -> RunResult:
        self.ui = workflow.patched("ui-summaries")
        self.p = p
        self.wp_id = p.wp_id
        # The run id is a UUIDv7: its first 13 characters are the millisecond it started, so
        # runs are chronological and distinct. (8 characters change only every 65 seconds:
        # three runs started in one minute once shared a directory.)
        self.run_id = workflow.info().run_id[:13]
        item: activities.Item = await self._control(activities.tracker_read, p.wp_id)
        self.item = item
        if p.search_attributes:
            workflow.upsert_search_attributes([SA_ITEM.value_set(item.work_item), SA_REPO.value_set(item.repository)])
        self._set_stage("claim")
        claim = await self._control(activities.tracker_claim, {
            "wp_id": p.wp_id, "by_hand": p.by_hand,
            "comment": f"Run started ({'by hand' if p.by_hand else 'authorized by the tick'}"
                       f"{', ' + p.started_by if p.started_by else ''}): {self._links()}",
        })
        if not claim["claimed"]:
            return RunResult(outcome="not_claimable", detail=claim["reason"])
        outcome, failure = RunResult(outcome="failed"), None
        try:
            outcome = await self._body(item)
        except (ActivityError, ChildWorkflowError) as exc:
            outcome, failure = RunResult(outcome="failed", detail=str(exc.cause or exc)[:400]), exc
        except Exception as exc:  # a bug: fail the run visibly rather than retry the task forever
            outcome = RunResult(outcome="failed", detail=f"{type(exc).__name__}: {exc}"[:400])
            failure = ApplicationError(outcome.detail, non_retryable=True)
        finally:
            await self._finish(item, outcome)
        if failure is not None:
            raise failure
        return outcome

    async def _body(self, item: activities.Item) -> RunResult:
        p = self.p
        self._set_stage("prepare")
        self.branch = f"{p.branch_prefix}{item.work_item.lower()}/{self.run_id}"
        self.prepared: activities.Prepared = await self._control(
            activities.prepare, {"run_id": self.run_id, "item": item.__dict__, "branch": self.branch,
                                 "workflow_id": workflow.info().workflow_id})
        prepared_dict = self.prepared.__dict__
        context_map = ""
        if p.scout_routes:
            path = await self._control(activities.write_prompt, {
                "run_id": self.run_id, "stage": "scout", "role": "scout", "objective": "scout",
                "item": item.__dict__, "prepared": prepared_dict})
            scout = await self._attempt("scout", "scout", p.scout_routes, path, read_only=True,
                                        timeout=p.reviewer_timeout)
            if scout.status == "ok":
                context_map = scout.message
        findings, prior_review, ruling, checks_run = "", "", "", ""
        rounds_left = p.review_rounds
        reviews = 0
        resume = "implement"  # after a decision: redo "implement" (implementer stage) or "review"
        impl_login = ""
        while True:
            if self.stopped:
                return RunResult(outcome="stopped", branch=self.branch, sha=self.sha)
            if resume == "implement":
                self.round += 1
                stage = "implement" if self.round == 1 else f"revise-{self.round - 1}"
                path = await self._control(activities.write_prompt, {
                    "run_id": self.run_id, "stage": stage, "role": "implementer",
                    "objective": "implementer" if self.round == 1 else "revision",
                    "item": item.__dict__, "prepared": prepared_dict, "findings": findings,
                    "context_map": context_map, "ruling": ruling})
                impl = await self._attempt(stage, "implementer", p.implementer_routes, path)
                if impl.status in ("exhausted", "stopped", "error", "max_turns", "budget"):
                    if impl.status == "stopped":
                        return RunResult(outcome="stopped", branch=self.branch, sha=self.sha)
                    kind, ruling_text = await self._decide(
                        item, "RECOVERY_GATED",
                        f"the {stage} attempt ended with {impl.status}: {impl.detail or impl.message[-600:]}")
                    if kind in ("timeout", "stopped"):
                        return RunResult(outcome="decision_timeout" if kind == "timeout" else "stopped",
                                         branch=self.branch, sha=self.sha, rounds=reviews)
                    if kind == "ruling":
                        ruling = ruling_text
                        findings = f"Owner ruling: {ruling}"
                    rounds_left = p.review_rounds
                    self.round -= 1  # the stage is redone under the same name
                    continue
                impl_login = "/".join(impl.route.split("/")[:2])
                self._set_stage("verify")
                if workflow.patched("isolated-verify"):
                    result = await self._verify(stage)
                else:  # runs that reached verify before the sandbox: checks in the control worker
                    result = await self._control(activities.run_verify, {
                        "workdir": self.prepared.workdir, "scope": self.prepared.scope, "checks": self.prepared.checks})
                self.sha = await self._control(activities.commit_push, {
                    "workdir": self.prepared.workdir, "scope": self.prepared.scope, "branch": self.branch,
                    "repository": item.repository,
                    "message": f"{item.work_item}: {stage} by {impl.route} (pac run {self.run_id})"})
                checks_run = result.summary()
                if not result.ok:
                    findings = ("The coordinator's verification failed:\n" + checks_run
                                + "\n\nFix this within the allowed paths.")
                    rounds_left -= 1
                    if rounds_left <= 0:
                        kind, ruling_text = await self._decide(item, "RECOVERY_GATED",
                                                               "verification keeps failing:\n" + checks_run)
                        if kind in ("timeout", "stopped"):
                            return RunResult(outcome="decision_timeout" if kind == "timeout" else "stopped",
                                             branch=self.branch, sha=self.sha, rounds=reviews)
                        if kind == "ruling":
                            ruling = ruling_text
                            findings += f"\n\nOwner ruling: {ruling}"
                        rounds_left = p.review_rounds
                    continue
            resume = "implement"
            review_stage = f"review-{reviews + 1}"
            path = await self._control(activities.write_prompt, {
                "run_id": self.run_id, "stage": review_stage, "role": "reviewer",
                "objective": "reviewer" if not prior_review else "rereview", "item": item.__dict__,
                "prepared": prepared_dict, "prior_review": prior_review, "checks_run": checks_run,
                "context_map": context_map, "ruling": ruling})
            review = await self._attempt(review_stage, "reviewer", p.reviewer_routes, path,
                                         exclude_logins=(impl_login,), read_only=True, timeout=p.reviewer_timeout)
            reviews += 1
            if review.status != "ok":
                if review.status == "stopped":
                    return RunResult(outcome="stopped", branch=self.branch, sha=self.sha)
                kind, ruling_text = await self._decide(
                    item, "RECOVERY_GATED", f"the review ended with {review.status}: {review.detail}")
                if kind in ("timeout", "stopped"):
                    return RunResult(outcome="decision_timeout" if kind == "timeout" else "stopped",
                                     branch=self.branch, sha=self.sha, rounds=reviews)
                reviews -= 1  # the review is redone under the same name
                if kind == "ruling":
                    ruling = ruling_text
                    findings = f"Owner ruling: {ruling}"
                    rounds_left = p.review_rounds
                    continue  # a ruling means another implementer pass
                resume = "review"
                continue
            verdict = await self._control(activities.assess_review, {
                "repository": item.repository, "report": review.message, "criteria": self.prepared.criteria,
                "dispositions": self.prepared.dispositions})
            recorded = [{"statement": s, "verdict": v[0], "evidence": v[1], "task_id": f"{self.run_id}/{review_stage}",
                         "disposition": verdict["disposition"] or "?", "recorded_at": workflow.now().isoformat()}
                        for (i, s) in [tuple(c) for c in self.prepared.criteria]
                        for v in [verdict["verdicts"].get(i)] if v]
            if recorded:
                await self._control(activities.tracker_criteria, {"wp_id": item.wp_id, "criteria": self.prepared.criteria,
                                                                  "recorded": recorded})
            await self._control(activities.tracker_comment, {"wp_id": item.wp_id, "text":
                f"Review {reviews} on {review.route}: **{verdict['disposition'] or 'no disposition'}**"
                + (f" ({verdict['problem']})" if verdict["problem"] else "") + f" · {self._links()}\n\n"
                + review.message[-3000:]})
            disposition = verdict["disposition"]
            if verdict["problem"] or disposition is None:
                findings, prior_review = review.message, review.message
                rounds_left -= 1
                if rounds_left > 0:
                    continue
                kind, ruling_text = await self._decide(
                    item, "RECOVERY_GATED", f"the review is unusable ({verdict['problem']}) after {reviews} review(s)")
                if kind in ("timeout", "stopped"):
                    return RunResult(outcome="decision_timeout" if kind == "timeout" else "stopped",
                                     branch=self.branch, sha=self.sha, rounds=reviews)
                if kind == "ruling":
                    ruling = ruling_text
                    findings += f"\n\nOwner ruling: {ruling}"
                else:
                    resume = "review"
                rounds_left = p.review_rounds
                continue
            if disposition in ACCEPTED:
                return await self._publish(item, verdict, reviews)
            if disposition == "CHANGES_REQUESTED" and rounds_left > 1:
                findings, prior_review = review.message, review.message
                rounds_left -= 1
                continue
            readiness = "BLOCKED_OWNER" if disposition == "BLOCKED" else "RECOVERY_GATED"
            why = (f"review {reviews} said {disposition}" if disposition != "CHANGES_REQUESTED"
                   else f"{reviews} reviews still request changes")
            kind, ruling_text = await self._decide(item, readiness, why + "\n\n" + review.message[-2000:])
            if kind in ("timeout", "stopped"):
                return RunResult(outcome="decision_timeout" if kind == "timeout" else "stopped",
                                 branch=self.branch, sha=self.sha, rounds=reviews)
            if kind == "ruling":
                ruling = ruling_text
                findings, prior_review = review.message + f"\n\nOwner ruling: {ruling}", review.message
            else:
                findings, prior_review = review.message, review.message
                resume = "review"
            rounds_left = p.review_rounds

    async def _decide(self, item, readiness: str, text: str) -> tuple[str, str | None]:
        posted = await self._control(activities.tracker_decide, {"wp_id": item.wp_id, "readiness": readiness,
                                                                 "text": text + f"\n\n{self._links()}"})
        self.decision_after_id = (posted or {}).get("comment_id") or None
        kind, ruling = await self._wait_ruling()
        self.decision_after_id = None
        if kind == "ruling":
            await self._control(activities.tracker_comment, {"wp_id": item.wp_id,
                                                             "text": f"Owner decision, {workflow.now().date()}: {ruling}"})
        elif kind == "retry":
            await self._control(activities.tracker_comment, {"wp_id": item.wp_id,
                                                             "text": f"Retry requested: redoing the stage that stopped run {self.run_id}."})
        if kind in ("ruling", "retry"):
            await self._control(activities.tracker_resume, {"wp_id": item.wp_id, "readiness": item.readiness})
        return kind, ruling

    async def _publish(self, item, verdict, reviews) -> RunResult:
        p = self.p
        self._set_stage("publish")
        title = p.pr_title.format(item=item.work_item, subject=item.subject)
        body = (f"{item.work_item}: {item.subject}\n\nRun {self.run_id}: {reviews} review(s), last disposition "
                f"{verdict['disposition']}. {self._links()}\n\nOpened by the pac pipeline after a GO; "
                "the merge stays with the owner.")
        pull = await self._control(activities.publish, {"repository": item.repository, "branch": self.branch,
                                                        "title": title, "body": body})
        self.pull_request = pull["url"]
        self._note()
        await self._control(activities.tracker_comment, {"wp_id": item.wp_id,
                                                         "text": f"Pull request opened: {pull['url']} · {self._links()}"},
                            note="comment on the item: pull request opened")
        if workflow.patched("ci-feedback"):
            # The pull request is a submission: watched until merged or closed, after this run too.
            self.ci_feedback = True
            self.pull_number = int(pull.get("number") or 0)
            await self._control(activities.submission_register, {
                "repository": item.repository, "work_item": item.work_item, "wp_id": item.wp_id,
                "pull": self.pull_number, "url": pull["url"], "branch": self.branch, "run_id": self.run_id,
                "head_sha": self.sha}, note=f"record pull request #{self.pull_number} for CI feedback")
        deadline = workflow.now() + timedelta(minutes=p.ci_wait_minutes)
        self._set_stage("ci")
        while workflow.now() < deadline and not self.stopped:
            if self.ci_feedback:
                # The same reconciliation Intake runs: it keeps the evidence of a failure and
                # comments once per CI execution, whichever of the two sees it first.
                try:
                    res = await self._control(activities.ci_reconcile, {
                        "repository": item.repository, "pull": self.pull_number, "in_run": True},
                        note=f"CI on pull request #{self.pull_number}")
                    rec = res.get("ci") or {}
                    ci, cls = rec.get("state", ""), rec.get("class", "")
                    if rec.get("head_sha") and rec["head_sha"] != self.sha:
                        # Someone pushed to the branch: no CI result speaks for what was reviewed.
                        ci, cls = rec.get("state", ""), "head_changed"
                except ActivityError:  # forge or CI unreachable for a moment: ask again
                    ci, cls = self.ci, self.ci_class
                if (ci, cls) != (self.ci, self.ci_class):
                    self.ci, self.ci_class = ci, cls
                    self._note()
                if cls and cls != "pending":
                    break
            else:
                ci = await self._control(activities.ci_status, {"repository": item.repository, "sha": self.sha},
                                         note=f"CI status of {self.sha[:10]}")
                if ci != self.ci:
                    self.ci = ci
                    self._note()
                if self.ci in ("success", "failure", "error"):
                    break
            await workflow.sleep(timedelta(seconds=60))
        if self.ci_feedback and not self.ci_class:
            self.ci_class = "pending"
        return RunResult(outcome="accepted", branch=self.branch, pull_request=self.pull_request, sha=self.sha,
                         ci=self.ci or "unknown", rounds=reviews, ci_class=self.ci_class)

    async def _finish(self, item, outcome: RunResult):
        self._set_stage("finally")
        total = 0
        readiness = None
        all_met = False
        ci_failed = False
        accepted_text = ""
        if outcome.outcome == "accepted":
            criteria = self.prepared.criteria if hasattr(self, "prepared") else []
            total = len(criteria)
            # Re-read the criteria table the reviews wrote; all MET (and, with CI feedback, CI
            # green) → REVIEW_READY.
            fresh: activities.Item = await self._control(activities.tracker_read, item.wp_id)
            table = fresh.criteria_status or ""
            all_met = bool(total) and table.startswith(f"**{total} of {total} met**")
            ci_ok = not self.ci_feedback or outcome.ci_class in ("passed", "none")
            ci_failed = self.ci_feedback and outcome.ci_class not in ("passed", "none", "pending", "")
            head_changed = outcome.ci_class == "head_changed"
            readiness = "REVIEW_READY" if all_met and ci_ok else "LOCAL_READY"
            ci_note = f"CI {outcome.ci}" + (f" ({outcome.ci_class})" if self.ci_feedback else "")
            if readiness == "REVIEW_READY":
                then = "Every exit criterion is met: readiness is now REVIEW_READY (In review); merge, then mark Done."
            elif head_changed:
                then = ("The pull request's head changed after the review, so this run's acceptance does not cover "
                        "it: readiness stays LOCAL_READY and Owner decision needed is ticked; the new commits need "
                        "a review of their own.")
            elif ci_failed:
                then = ("CI failed (the CI comment above has the evidence), so readiness stays LOCAL_READY and Owner "
                        "decision needed is ticked: fix it on the pull request's branch, or close the pull request "
                        "to start over from the base.")
            elif all_met:
                then = ("Every exit criterion is met but CI has not passed yet, so readiness stays LOCAL_READY; "
                        "Intake moves the item to REVIEW_READY (In review) when CI passes, and reports a failure.")
            else:
                then = "Criteria remain, so readiness stays LOCAL_READY: update the Next step, then tick Run with agents."
            accepted_text = (f"Run {self.run_id} accepted: {outcome.rounds} review(s); pull request "
                             f"{outcome.pull_request}; {ci_note}. {then}")
        text = {
            "accepted": accepted_text,
            "decision_timeout": f"Run {self.run_id} ended waiting for a decision; the item stays flagged and the branch stays.",
            "stopped": f"Run {self.run_id} was stopped by the owner; the branch stays.",
            "failed": f"Run {self.run_id} failed: {outcome.detail}",
            "not_claimable": f"Run {self.run_id} did not start: {outcome.detail}",
        }.get(outcome.outcome, f"Run {self.run_id} ended: {outcome.outcome} {outcome.detail}")
        args = {"wp_id": item.wp_id, "text": text + f"\n\n{self._links()}"}
        if readiness:
            args["readiness"] = readiness
            args["decision_needed"] = ci_failed
        if outcome.outcome == "decision_timeout":
            args["decision_needed"] = True
        if outcome.outcome == "failed":  # nothing was judged: the item goes back to where it was
            args["readiness"] = item.readiness
            args["decision_needed"] = False
        if self.ci_feedback and self.pull_number:
            # Before the item leaves In progress: Intake may promote it once CI passes.
            try:
                await self._control(activities.submission_register, {
                    "repository": item.repository, "pull": self.pull_number, "criteria_met": all_met},
                    note="record whether every exit criterion was met")
            except ActivityError:
                pass
        try:
            await self._control(activities.tracker_finish, args)
        except ActivityError:
            pass
        for stage in ("implement", "review-1"):
            try:
                await self._control(activities.tracker_attach, {
                    "wp_id": item.wp_id, "filename": f"pac-{self.run_id}-{stage}.log", "run_id": self.run_id,
                    "path": f"{self.p_runs_dir()}/{self.run_id}/logs/{stage}.log"})
            except ActivityError:
                pass
        if outcome.outcome not in ("decision_timeout", "stopped"):  # those may resume from the checkout
            try:
                await self._control(activities.cleanup_checkout, {"run_id": self.run_id})
            except ActivityError:
                pass

    def p_runs_dir(self) -> str:
        return self.p.environment.get("PAC_RUNS_DIR", "/var/lib/pac/runs")


@workflow.defn
class Intake:
    """One intake pass, run by the pac-intake schedule: ticked, independent items become runs;
    the owner's new comments on waiting runs become rulings."""

    @workflow.run
    async def run(self, args: dict | None = None) -> dict:
        result = await workflow.execute_activity(activities.intake_scan, args or {}, **CONTROL)
        if workflow.patched("close-merged"):
            # Items in review whose pull request the owner merged become Done. A failure here
            # (the forge or the tracker unreachable) is reported, not fatal: the pass did its work.
            try:
                result["merged"] = await workflow.execute_activity(
                    activities.close_merged, {}, summary="close items whose pull request was merged", **CONTROL)
            except ActivityError as exc:
                result["merged"] = {"error": str(exc.cause or exc)[:300]}
        if workflow.patched("ci-reconcile"):
            # CI results on every open PAC pull request: failures reported with their evidence,
            # green ones promoted when every exit criterion was met. Not fatal either.
            try:
                result["ci"] = await workflow.execute_activity(
                    activities.ci_reconcile, {}, summary="CI feedback on open pull requests", **CONTROL)
            except ActivityError as exc:
                result["ci"] = {"error": str(exc.cause or exc)[:300]}
        return result
