"""Router: one long-lived workflow that remembers route health.

Signals: `report(route, status, reset_in_seconds, detail, usage)` from every attempt.
Query: `health()` → per route: cooling_until (ISO), reason, failures, used_percent, last
status. The same, readable, is published as the workflow's memo (`routes`, `needs_login`,
`cooling`) and current details (a table) in the Temporal UI, refreshed on every report. The policy (how long to cool) lives in pure functions so it is testable; the
activities that consult the router compare cooling_until with real time.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

from pac import route_control as rc
from pac.config import CONTROL_QUEUE

ROUTER_ID = "pac-router"
NO_WORK = ("quota", "login", "model_unavailable", "tool_unavailable")
BACKOFF_FIRST = 15 * 60
BACKOFF_CAP = 5 * 3600
WEEKLY_HINT = 24 * 3600  # a reset further away than this reads as a weekly limit
ERROR_COOL = 15 * 60     # a timeout or crash: the route rests briefly, the attempt moves on


@dataclass
class RouteHealth:
    cooling_until: str = ""  # ISO 8601 UTC, empty = not cooling
    reason: str = ""
    failures: int = 0  # consecutive no-work failures
    used_percent: float | None = None
    last_status: str = ""
    last_seen: str = ""
    weekly: bool = False


@dataclass
class RouterState:
    routes: dict[str, RouteHealth] = field(default_factory=dict)
    events: int = 0
    # Operator control, kept apart from provider health. Every field below defaults, so state
    # carried by an older run (continue-as-new) loads unchanged.
    controls: dict[str, rc.OperatorControl] = field(default_factory=dict)
    inventory: dict[str, dict] | None = None   # configured routes; None until a control worker syncs
    inventory_at: str = ""
    commands: dict[str, dict] = field(default_factory=dict)  # command_id -> {digest, at, result}; bounded
    audit_seq: int = 0
    outbox: list[dict] = field(default_factory=list)  # audit events not yet written to the audit log; bounded


def cooldown_seconds(status: str, failures: int, reset_in_seconds: int | None) -> int:
    """How long to cool a route after a no-work failure. A stated reset wins (plus a
    minute); otherwise 15 minutes doubling per consecutive failure, capped at five hours.
    A login failure cools for an hour: it needs a human, not time."""
    if status == "login":
        return 3600
    if reset_in_seconds is not None and reset_in_seconds > 0:
        return int(reset_in_seconds) + 60
    return min(BACKOFF_FIRST * (2 ** max(failures - 1, 0)), BACKOFF_CAP)


def apply_report(state: RouterState, route: str, status: str, reset_in_seconds: int | None,
                 detail: str, used_percent: float | None, now: datetime) -> RouteHealth:
    """Update the route's health for one attempt's outcome. Pure."""
    if status == "not_admitted":
        # A refused launch says nothing about the provider: no counter, no cooldown, and above
        # all not the success branch below, which would clear a cooldown.
        return state.routes.get(route) or RouteHealth()
    h = state.routes.setdefault(route, RouteHealth())
    h.last_status, h.last_seen = status, now.isoformat()
    if used_percent is not None:
        h.used_percent = float(used_percent)
    if status in NO_WORK:
        h.failures += 1
        seconds = cooldown_seconds(status, h.failures, reset_in_seconds)
        h.cooling_until = (now + timedelta(seconds=seconds)).isoformat()
        h.reason = f"{status}: {detail[:160]}" if detail else status
        h.weekly = bool(reset_in_seconds and reset_in_seconds > WEEKLY_HINT)
    elif status == "error":
        # A timeout or a crash says little about the route's quota: a short, fixed rest so the
        # attempt moves on to the next route, without the quota backoff's doubling.
        h.cooling_until = (now + timedelta(seconds=ERROR_COOL)).isoformat()
        h.reason = f"error: {detail[:160]}" if detail else "error"
    else:
        h.failures = 0
        h.cooling_until, h.reason, h.weekly = "", "", False
    if used_percent is not None and used_percent >= 97 and not h.cooling_until:
        h.cooling_until = (now + timedelta(minutes=30)).isoformat()
        h.reason = f"used {used_percent:.0f}% of the window"
    state.events += 1
    return h


def is_cooling(h: RouteHealth | None, now: datetime) -> bool:
    if not h or not h.cooling_until:
        return False
    return datetime.fromisoformat(h.cooling_until) > now


def wait_seconds(candidates: list[str], health: dict[str, RouteHealth], now: datetime) -> int | None:
    """Seconds until the first of the cooling candidates is open again; None when none is cooling."""
    ends = [datetime.fromisoformat(health[c].cooling_until) for c in candidates
            if is_cooling(health.get(c), now)]
    if not ends:
        return None
    return max(1, int((min(ends) - now).total_seconds()) + 1)


def order_candidates(candidates: list[str], health: dict[str, RouteHealth], now: datetime) -> list[str]:
    """Candidates that aren't cooling, busiest (highest used_percent) last."""
    live = [c for c in candidates if not is_cooling(health.get(c), now)]
    return sorted(live, key=lambda c: ((health.get(c) or RouteHealth()).used_percent or 0.0))


def overview(state: RouterState, now: datetime) -> dict:
    """The memo the Temporal UI shows on pac-router: each route's state in one line, and the
    routes that need someone to log in again (their last no-work report was a login failure)."""
    routes, needs_login, cooling = {}, [], []
    for name, h in sorted(state.routes.items()):  # routes with only operator state are shown below
        until = datetime.fromisoformat(h.cooling_until) if h.cooling_until else None
        if until and until > now:
            line = f"cooling until {until:%a %d %b %H:%M} UTC" + (" (weekly limit)" if h.weekly else "") + f" — {h.reason}"
            cooling.append(name)
        else:
            line = "open"
        last = f"last {h.last_status or '-'} at {h.last_seen[11:16] if h.last_seen else '-'} UTC"
        if h.used_percent is not None:
            last += f", {h.used_percent:.0f}% of window used"
        op = rc.control_of(state.controls, name)
        mode = rc.active_mode(op, now)
        if mode != "available":
            line = f"OPERATOR {mode.upper()}" + (f" until {op.until[:16]} UTC" if mode == "cooldown" else "") + f" ({op.changed_by}) — {line}"
        routes[name] = f"{line}; {last}"
        if h.last_status == "login":
            needs_login.append(name)
    for name, op in sorted(state.controls.items()):  # never reported on, but held by an operator
        mode = rc.active_mode(op, now)
        if name not in state.routes and mode != "available":
            routes[name] = (f"OPERATOR {mode.upper()}" + (f" until {op.until[:16]} UTC" if mode == "cooldown" else "")
                            + f" ({op.changed_by}); no provider reports yet")
    return {"routes": routes, "needs_login": needs_login, "cooling": cooling,
            "updated": now.isoformat(timespec="seconds")}


def details(view: dict) -> str:
    """The same as a Markdown table for the workflow's current details."""
    rows = ["| route | state |", "|---|---|"]
    for name, line in view["routes"].items():
        mark = "🔑 LOGIN NEEDED — " if name in view["needs_login"] else ""
        rows.append(f"| `{name}` | {mark}{line} |")
    head = (f"**Log in again:** {', '.join(view['needs_login'])}\n\n" if view["needs_login"] else "")
    return head + "\n".join(rows) + f"\n\nupdated {view['updated']}"


@workflow.defn
class Router:
    def __init__(self):
        self.state = RouterState()
        self._memo = False
        self._rollover = False

    @workflow.signal
    def refresh(self):
        """Publish the route memo now (and from here on, in this run)."""
        self._memo = self._memo or workflow.patched("route-memo-refresh")
        self._publish()

    def _publish(self):
        # patched() answers once per run: a run that replayed old events first keeps
        # answering False, so `refresh` (its own patch) can switch the memo on mid-run.
        if not (self._memo or workflow.patched("route-memo")):
            return
        view = overview(self.state, workflow.now().astimezone(timezone.utc))
        workflow.upsert_memo(view)
        workflow.set_current_details(details(view))

    @workflow.signal
    def report(self, args: dict):
        apply_report(self.state, args["route"], args.get("status", ""), args.get("reset_in_seconds"),
                     args.get("detail", ""), args.get("used_percent"), workflow.now().astimezone(timezone.utc))
        self._publish()

    @workflow.signal
    def rollover(self):
        """Continue as new now, carrying the state. A rollback to code without operator controls
        needs a run whose history holds no update (docs/pac/route-controls-deploy.md)."""
        self._rollover = True

    @workflow.signal
    def clear(self, route: str = ""):
        """Forget cooldowns (one route, or all)."""
        for name, h in self.state.routes.items():
            if not route or name == route:
                h.cooling_until, h.reason, h.failures, h.weekly = "", "", 0, False
                if h.last_status == "login":
                    h.last_status = "cleared"
        self._publish()

    @workflow.query
    def health(self) -> dict:
        return {name: h.__dict__ for name, h in self.state.routes.items()}

    @workflow.query
    def route_state(self) -> dict:
        """Everything the control panel and the dispatch gate need, raw: they judge expiry
        against the wall clock themselves (a query's workflow time is the last task's)."""
        return {"health": {n: h.__dict__ for n, h in self.state.routes.items()},
                "controls": {n: asdict(c) for n, c in self.state.controls.items()},
                "inventory": self.state.inventory, "inventory_at": self.state.inventory_at,
                "audit_seq": self.state.audit_seq, "events": self.state.events, "audit_pending": len(self.state.outbox),
                "commands_remembered": len(self.state.commands)}

    # ---- operator control: acknowledged, validated, serialized ---------------------------
    def _now(self) -> datetime:
        return workflow.now().astimezone(timezone.utc)

    @workflow.update(name="set_availability")
    async def set_availability(self, cmd: rc.RouteCommand) -> dict:
        """Pause, cool down or resume one route. The state changes synchronously (no await
        between the check and the change), so it is serialized with every other command and with
        `admit`; the ack carries the new revision. The audit write follows; if it cannot be
        made now it waits in the outbox and the ack says so."""
        try:
            done = rc.apply_command(self.state, cmd, self._now())
        except rc.CommandError as exc:
            raise _reject(exc) from None
        self._publish()
        event = done["event"]
        if event is None:
            return done["result"]
        result = dict(done["result"])
        try:
            await workflow.execute_activity(
                "route_audit_append", event, task_queue=CONTROL_QUEUE,
                start_to_close_timeout=timedelta(seconds=20), retry_policy=RetryPolicy(maximum_attempts=3))
            result["audit"] = "recorded"
        except ActivityError:
            if len(self.state.outbox) < rc.OUTBOX_MAX:
                self.state.outbox.append(event)
            result["audit"] = "pending"
        return result

    @set_availability.validator
    def _validate_set_availability(self, cmd: rc.RouteCommand) -> None:
        try:
            rc.validate(self.state, cmd, self._now())
        except rc.CommandError as exc:
            raise _reject(exc) from None

    @workflow.update(name="admit")
    def admit(self, req: dict) -> dict:
        """The last check before an agent starts its CLI. An attempt admitted here before a
        pause may finish; one asking after it is denied."""
        self.state.events += 1
        return rc.admit(self.state, str(req.get("route", "")), self._now())

    @workflow.update(name="sync_inventory")
    def sync_inventory(self, inventory: dict) -> dict:
        """The control worker tells the router which routes the configuration defines."""
        try:
            return rc.set_inventory(self.state, inventory.get("routes"), self._now())
        except rc.CommandError as exc:
            raise _reject(exc) from None

    @workflow.run
    async def run(self, state: RouterState | None = None):
        if state is not None:
            self.state = state
            self.state.events = 0
        self._publish()
        # Live for a day or 1,000 reports and commands, then carry the state into a fresh history.
        while True:
            try:
                await workflow.wait_condition(
                    lambda: self.state.events >= 1000 or bool(self.state.outbox) or self._rollover,
                    timeout=timedelta(hours=24))
            except TimeoutError:
                break
            if self.state.events >= 1000 or self._rollover:
                break
            self.state.events += 1    # each flush pass counts, so a failing audit log still rolls the history over
            await self._flush_outbox()
            if self.state.outbox:   # still failing: look again in a minute, not in a hot loop
                await workflow.sleep(60)
        await workflow.wait_condition(workflow.all_handlers_finished)
        workflow.continue_as_new(self.state)

    async def _flush_outbox(self):
        while self.state.outbox:
            event = self.state.outbox[0]
            try:
                await workflow.execute_activity(
                    "route_audit_append", event, task_queue=CONTROL_QUEUE,
                    start_to_close_timeout=timedelta(seconds=20), retry_policy=RetryPolicy(maximum_attempts=3))
            except ActivityError:
                return
            if self.state.outbox and self.state.outbox[0] is event:
                self.state.outbox.pop(0)


def _reject(exc: "rc.CommandError") -> ApplicationError:
    return ApplicationError(exc.message, exc.details or None, type=exc.code, non_retryable=True)
