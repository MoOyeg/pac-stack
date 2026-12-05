"""Dispatch enforcement: operator controls decide which routes an attempt may start on, for
workflows already in flight, for activities already queued, and when the router cannot be
read. Real Router and real router_gate/admission on Temporal's time-skipping test server;
fake providers and a fake CLI launch. Skipped (not passed) where the test server cannot start.
"""

import asyncio
import dataclasses
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

pytest.importorskip("temporalio")
from temporalio import activity  # noqa: E402
from temporalio.exceptions import ActivityError, ApplicationError  # noqa: E402
from temporalio.service import RPCError, RPCStatusCode  # noqa: E402
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from pac import activities as acts  # noqa: E402
from pac import route_control as rc  # noqa: E402
from pac.config import CONTROL_QUEUE, load_routes, pool_queue  # noqa: E402
from pac.router import ROUTER_ID, Router  # noqa: E402
from pac.workflows import Attempt, AttemptParams, RouteCandidate  # noqa: E402

real_utcnow = acts.utcnow
ROOT = Path(__file__).resolve().parents[1]
ROUTES = load_routes(Path(__file__).parent / "fixtures/routes.yaml")
ARGON, CLAUDE, CODEX = "agy/a/gemini", "claude/a/standard", "codex/a/default"   # pools in fixtures/routes.yaml
CANDS = {ARGON: RouteCandidate(ARGON, "agy", "a", "g"), CLAUDE: RouteCandidate(CLAUDE, "claude", "a", "opus"),
         CODEX: RouteCandidate(CODEX, "codex", "a", "luna")}


@pytest.fixture(scope="module")
def server_available():
    async def probe():
        env = await WorkflowEnvironment.start_time_skipping()
        await env.shutdown()

    try:
        asyncio.run(probe())
    except Exception as exc:
        pytest.skip(f"Temporal test server unavailable: {exc}")


def command(route, mode, rev, cid, **kw):
    return rc.RouteCommand(command_id=cid, route=route, mode=mode, expected_revision=rev, actor="alice", **kw)


def attempt_params(routes, role="implementer"):
    return AttemptParams(run_id="r1", stage="implement", role=role, candidates=[CANDS[r] for r in routes],
                         workdir="/w", prompt_path="/p/x.md", read_only=False, max_turns=5, timeout=600)


class Harness:
    """A control worker (Attempt + Router + the real router activities), an agent worker per
    pool with a fake run_agent, and a handle on the router."""

    def __init__(self, env, launches, behaviours=None, gate=None):
        self.env, self.launches, self.behaviours = env, launches, behaviours or {}
        self.gate_calls = 0
        self.audit = []

        @activity.defn(name="route_audit_append")
        def audit(event: dict) -> bool:
            self.audit.append(event)
            return True

        @activity.defn(name="router_gate")
        async def counting_gate(args: dict) -> dict:
            self.gate_calls += 1
            virtual = await self.env.get_current_time()   # cooldown expiry is judged on the server's clock
            acts.utcnow = lambda: virtual
            try:
                return await (gate or acts.router_gate)(args)
            finally:
                acts.utcnow = real_utcnow

        self.control = Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[Attempt, Router],
                              activities=[counting_gate, acts.router_report, audit],
                              activity_executor=ThreadPoolExecutor(4))
        self.pools = [Worker(env.client, task_queue=pool_queue(r), activities=[self._agent(r)]) for r in CANDS]

    def _agent(self, route):
        @activity.defn(name="run_agent")
        async def run_agent(p: acts.AgentParams) -> acts.AgentResult:
            behaviour = self.behaviours.get(route)
            if behaviour is not None:
                return await behaviour()
            self.launches.append(route)
            return acts.AgentResult(status="ok", message="done")
        return run_agent

    async def __aenter__(self):
        acts.CLIENT = self.env.client
        await self.control.__aenter__()
        for p in self.pools:
            await p.__aenter__()
        await acts.sync_router_inventory(self.env.client, ROUTES)
        self.router = self.env.client.get_workflow_handle(ROUTER_ID)
        return self

    async def __aexit__(self, *exc):
        for p in self.pools:
            await p.__aexit__(*exc)
        await self.control.__aexit__(*exc)
        acts.CLIENT = None

    async def query(self, name):
        """A router query. The test server skips time while a test awaits a result, so the Router's
        24-hour timer can fire and continue it as new; a query landing in that handover can go
        unanswered. Ask again (the real Router never jumps a day mid-test)."""
        for attempt in range(3):
            try:
                return await self.router.query(name, rpc_timeout=timedelta(seconds=10))
            except RPCError as exc:
                if exc.status != RPCStatusCode.DEADLINE_EXCEEDED or attempt == 2:
                    raise

    async def revision(self, route):
        return (await self.query("route_state"))["controls"].get(route, {}).get("revision", 0)

    async def set(self, route, mode, cid, **kw):
        return await self.router.execute_update(
            "set_availability", command(route, mode, await self.revision(route), cid, **kw), result_type=dict)

    async def start(self, routes, wid="a1"):
        return await self.env.client.start_workflow(Attempt.run, attempt_params(routes), id=wid, task_queue=CONTROL_QUEUE)


def run(coro_fn, **kw):
    async def scenario():
        launches = []
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Harness(env, launches, **kw) as h:
                return await coro_fn(env, h, launches)
    return asyncio.run(scenario())


# ---- workflows already in flight respect current controls --------------------------------------
def test_an_attempt_with_a_candidate_snapshot_skips_a_route_paused_after_it_started(server_available):
    async def body(env, h, launches):
        await h.set(ARGON, "paused", "cmd-pause-0001")
        result = await (await h.start([ARGON, CLAUDE])).result()    # the snapshot lists ARGON first
        assert result.status == "ok" and result.route == CLAUDE and launches == [CLAUDE]
        return await h.query("health")
    health = run(body)
    assert ARGON not in health      # a paused route was neither tried nor reported as failing


def test_a_pause_is_not_a_provider_failure_and_resume_reopens_the_route(server_available):
    async def body(env, h, launches):
        await h.set(CLAUDE, "paused", "cmd-pause-0001")
        assert (await (await h.start([CLAUDE, CODEX], "a1")).result()).route == CODEX
        await h.set(CLAUDE, "available", "cmd-resume-001")
        assert (await (await h.start([CLAUDE, CODEX], "a2")).result()).route == CLAUDE
        return await h.query("health")
    health = run(body)
    assert health[CLAUDE]["failures"] == 0 and health[CLAUDE]["last_status"] == "ok"


# ---- queued activities are checked at the door -------------------------------------------------
def test_a_route_not_admitted_at_launch_moves_on_without_a_provider_failure(server_available):
    """The pause arrived after the activity was queued: the agent worker's admission check
    answers not_admitted; the attempt tries the next route and reports nothing about the first."""
    async def denied():
        return acts.AgentResult(status="not_admitted", detail="operator_paused: operator paused (alice)")

    async def body(env, h, launches):
        result = await (await h.start([ARGON, CLAUDE])).result()
        assert result.status == "ok" and result.route == CLAUDE and launches == [CLAUDE]
        assert ARGON not in result.cooled
        return await h.query("health")
    health = run(body, behaviours={ARGON: denied})
    assert ARGON not in health


def test_repeated_denials_end_the_attempt_instead_of_looping(server_available):
    calls = []

    async def denied():
        calls.append(1)
        return acts.AgentResult(status="not_admitted", detail="operator_paused: x")

    async def body(env, h, launches):
        return await (await h.start([ARGON])).result()
    result = run(body, behaviours={ARGON: denied})
    assert result.status == "exhausted" and "not admitted" in result.detail
    assert len(calls) == 3      # ADMISSION_DENIALS, then the route is left alone


def test_admission_is_checked_before_the_cli_launches(server_available, tmp_path, monkeypatch):
    launched = []

    def fake_cli(*args, **kwargs):
        launched.append(args[0])
        return dataclasses.make_dataclass("R", ["status", "message", "detail", "seconds", "usage", "reset_in_seconds"])(
            "ok", "done", "", 0.1, {}, None)
    monkeypatch.setattr(acts.pac_agent, "run", fake_cli)
    prompt = tmp_path / "run" / "prompts" / "implement.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("do it")
    params = acts.AgentParams(run_id="r1", stage="implement", cli="agy", model="g", workdir=str(tmp_path),
                              prompt_path=str(prompt), read_only=False, max_turns=3, timeout=60)

    async def launch(env, queue_route):
        ae = ActivityEnvironment()
        ae.info = dataclasses.replace(ae.info, task_queue=pool_queue(queue_route))
        return await ae.run(acts.run_agent, params)

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Harness(env, []) as h:
                # queued while available, paused before it started: not launched
                await h.set(ARGON, "paused", "cmd-pause-0001")
                refused = await launch(env, ARGON)
                assert refused.status == "not_admitted" and "operator_paused" in refused.detail and launched == []
                assert not (tmp_path / "run" / "tmp").exists()      # no scratch, no CLI
                # a different, unpaused route is admitted
                assert (await launch(env, CLAUDE)).status == "ok" and len(launched) == 1
                # an operator cooldown denies too, and resuming admits again
                await h.set(ARGON, "available", "cmd-resume-001")
                assert (await launch(env, ARGON)).status == "ok" and len(launched) == 2
                await h.set(ARGON, "cooldown", "cmd-cool-00001", duration_seconds=3600)
                assert (await launch(env, ARGON)).status == "not_admitted" and len(launched) == 2
                # a route that left the configuration cannot start either
                assert (await launch(env, "agy/a/retired")).status == "not_admitted"
    asyncio.run(scenario())


def test_no_answer_from_the_router_means_no_launch(server_available, tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(acts.pac_agent, "run", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(acts, "ADMISSION_TIMEOUT", 3)
    prompt = tmp_path / "run" / "prompts" / "implement.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("x")
    params = acts.AgentParams(run_id="r1", stage="implement", cli="agy", model="g", workdir=str(tmp_path),
                              prompt_path=str(prompt), read_only=False, max_turns=3, timeout=60)

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ae = ActivityEnvironment()
            ae.info = dataclasses.replace(ae.info, task_queue=pool_queue(ARGON))
            acts.CLIENT = env.client                       # a router that is not running
            down = await ae.run(acts.run_agent, params)
            acts.CLIENT = None                             # a worker with no connection at all
            none = await ae.run(acts.run_agent, params)
            return down, none
    down, none = asyncio.run(scenario())
    assert down.status == "not_admitted" and "router_unavailable" in down.detail
    assert none.status == "not_admitted" and launched == []


# ---- a router that cannot be read never opens a route ------------------------------------------
def test_router_outage_does_not_fall_back_to_the_static_order(server_available):
    async def broken(args):
        raise ApplicationError("router unreachable", non_retryable=True)

    async def body(env, h, launches):
        result = await (await h.start([CLAUDE, CODEX])).result()   # waits out its budget, then ends
        return result, list(launches), h.gate_calls
    result, launches, gate_calls = run(body, gate=broken)
    assert launches == [] and result.status == "exhausted"
    assert "router could not be read" in result.detail
    assert gate_calls <= 3 * 3600 // 60 + 2                      # one ask a minute, never a hot loop


# ---- all routes blocked: wait, don't poll; the wait reason is real -----------------------------
def test_all_routes_paused_waits_in_long_steps_and_resumes_on_the_operators_word(server_available):
    async def body(env, h, launches):
        await h.set(ARGON, "paused", "cmd-pause-0001")
        handle = await h.start([ARGON])
        await env.sleep(timedelta(hours=5))
        assert launches == [] and not (await handle.describe()).status == 2
        asked = h.gate_calls
        await h.set(ARGON, "available", "cmd-resume-001")
        result = await handle.result()
        return result, asked, launches
    result, asked, launches = run(body)
    assert result.status == "ok" and result.route == ARGON and launches == [ARGON]
    assert asked <= 5 * 6 + 3     # about one ask per 10 minutes of an indefinite pause


def test_operator_cooldown_wait_ends_at_its_expiry_and_beyond_the_provider_wait_budget(server_available):
    async def body(env, h, launches):
        await h.set(ARGON, "cooldown", "cmd-cool-00001", duration_seconds=5 * 3600)   # longer than COOL_WAIT_MAX
        handle = await h.start([ARGON])
        result = await handle.result()
        return result, h.gate_calls
    result, asked = run(body)
    assert result.status == "ok" and result.route == ARGON   # waited the 5 h out; not handed to the owner
    assert asked <= 5 * 6 + 3


def test_the_blocked_reason_and_earliest_open_time_are_exposed():
    from pac import router

    now = rc.parse_utc("2026-11-15T12:00:00Z")
    st = router.RouterState()
    rc.set_inventory(st, {r: {"models": ["m"], "cap": 1} for r in (ARGON, CLAUDE)}, now)
    rc.apply_command(st, command(ARGON, "paused", 0, "cmd-pause-0001", reason="login rotation"), now)
    rc.apply_command(st, command(CLAUDE, "cooldown", 0, "cmd-cool-00001", duration_seconds=1800), now)
    snap = {"health": {}, "controls": {n: c.__dict__ for n, c in st.controls.items()}, "inventory": st.inventory}
    g = rc.gate([ARGON, CLAUDE], snap, now)
    assert g["open"] == [] and g["wait_seconds"] == 1801 and g["indefinite"] is False   # the pause never opens by itself
    assert "login rotation" in g["reason"] and "alice" in g["reason"]
    assert g["blocked"][ARGON]["until"] is None and g["blocked"][CLAUDE]["until"]


# ---- work in progress is not cancelled ---------------------------------------------------------
def test_an_attempt_admitted_before_a_pause_finishes(server_available):
    started, release, cancelled = asyncio.Event(), asyncio.Event(), []

    async def slow():
        started.set()
        try:
            await asyncio.wait_for(release.wait(), 30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return acts.AgentResult(status="ok", message="finished after the pause")

    async def body(env, h, launches):
        handle = await h.start([ARGON])
        await asyncio.wait_for(started.wait(), 20)
        await h.set(ARGON, "paused", "cmd-pause-0001")          # while it runs
        release.set()
        return await handle.result()
    result = run(body, behaviours={ARGON: slow})
    assert result.status == "ok" and result.message == "finished after the pause" and cancelled == []


# ---- reviewer independence and concurrency stay intact -----------------------------------------
def test_pausing_the_only_independent_route_never_borrows_another_login(server_available):
    """The reviewer's candidates exclude the implementer's login before the attempt starts.
    When the one that remains is paused the attempt waits; it does not reach for CLAUDE."""
    async def body(env, h, launches):
        await h.set(CODEX, "paused", "cmd-pause-0001")
        handle = await h.start([CODEX], "reviewer")
        await env.sleep(timedelta(hours=2))
        assert launches == []                                    # claude's pool is up, and unused
        await h.set(CODEX, "available", "cmd-resume-001")
        return await handle.result()
    result = run(body)
    assert result.route == CODEX


def test_concurrency_caps_reach_the_router_inventory_unchanged():
    inventory = acts.router_inventory(ROUTES)["routes"]
    assert {r: v["cap"] for r, v in inventory.items()} == {r: p.cap for r, p in ROUTES.pools.items()}
    assert inventory[ARGON]["cap"] == 3 and inventory[ARGON]["models"] == list(ROUTES.pools[ARGON].models)


# ---- a router that was recreated or never synced fails closed ----------------------------------
def test_a_router_without_an_inventory_holds_dispatch_and_denies_admission(server_available):
    """A terminated and recreated Router has forgotten every control; it must not look open."""
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            @activity.defn(name="route_audit_append")
            def audit(event: dict) -> bool:
                return True
            async with Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[Router], activities=[audit],
                              activity_executor=ThreadPoolExecutor(2)):
                await env.client.start_workflow(Router.run, id=ROUTER_ID, task_queue=CONTROL_QUEUE)   # empty
                acts.CLIENT = env.client
                try:
                    ae = ActivityEnvironment()
                    with pytest.raises(ApplicationError):
                        await ae.run(acts.router_gate, {"candidates": [ARGON, CLAUDE]})
                    denied = await acts.admit_attempt(ARGON)
                    unconfigured = await acts.admit_attempt("agy/a/retired")
                    nothing = None
                    try:      # and the gate never creates a router
                        await env.client.get_workflow_handle("no-such-router").describe()
                    except Exception as exc:  # noqa: BLE001
                        nothing = exc
                    return denied, unconfigured, nothing
                finally:
                    acts.CLIENT = None
    denied, unconfigured, nothing = asyncio.run(scenario())
    assert denied["admitted"] is False and denied["code"] == "inventory_unsynced"
    assert unconfigured["admitted"] is False and nothing is not None


def test_the_gate_does_not_start_a_router_when_none_exists(server_available):
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts.CLIENT = env.client
            try:
                with pytest.raises(Exception):
                    await ActivityEnvironment().run(acts.router_gate, {"candidates": [ARGON]})
                return [w async for w in env.client.list_workflows()] if False else await _exists(env)
            finally:
                acts.CLIENT = None

    async def _exists(env):
        try:
            await env.client.get_workflow_handle(ROUTER_ID).describe()
            return True
        except Exception:  # noqa: BLE001
            return False
    assert asyncio.run(scenario()) is False


def test_an_admission_outage_is_waited_out_not_exhausted_in_a_minute(server_available):
    """The agent worker cannot reach the router (control side reads fine): the attempt waits
    and asks again, rather than counting three quick denials against the route."""
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] <= 5:
            return acts.AgentResult(status="not_admitted", detail="router_unavailable: the router did not answer")
        return acts.AgentResult(status="ok", message="done")

    async def body(env, h, launches):
        return await (await h.start([ARGON])).result()
    result = run(body, behaviours={ARGON: flaky})
    assert result.status == "ok" and calls["n"] == 6 and result.cooled == []


# ---- a lost agent worker is not a provider failure ---------------------------------------------
def test_only_a_heartbeat_timeout_counts_as_a_lost_worker():
    """A lost agent worker (restarted mid-attempt) leaves the route's health alone; the attempt
    still ends in error for an operator retry. Any other failure is reported as the route's."""
    from temporalio.exceptions import TimeoutError as TemporalTimeout
    from temporalio.exceptions import TimeoutType

    from pac.workflows import worker_lost

    def failed(cause):
        exc = ActivityError("activity failed", scheduled_event_id=1, started_event_id=2, identity="w",
                            activity_type="run_agent", activity_id="1", retry_state=None)
        exc.__cause__ = cause
        return exc

    def timeout(kind):
        return TemporalTimeout("timeout", type=kind, last_heartbeat_details=[])

    assert worker_lost(failed(timeout(TimeoutType.HEARTBEAT)))
    assert not worker_lost(failed(timeout(TimeoutType.START_TO_CLOSE)))     # the CLI ran too long
    assert not worker_lost(failed(ApplicationError("the CLI crashed")))
    assert worker_lost(failed(ApplicationError("attempt launcher lost: gone", type=acts.LAUNCHER_ERROR)))


def test_a_failing_agent_still_reports_a_provider_error(server_available):
    async def broken():
        raise ApplicationError("the CLI crashed", non_retryable=True)

    async def body(env, h, launches):
        result = await (await h.start([CODEX])).result()
        assert result.status == "error"
        return await h.query("health")
    health = run(body, behaviours={CODEX: broken})
    assert health[CODEX]["last_status"] == "error" and health[CODEX]["cooling_until"]


def test_a_lost_agent_worker_waits_for_the_operator_and_cools_nothing(server_available):
    """Two eligible routes; the first one's agent worker goes silent. The attempt ends in error
    for an operator retry: the second route never starts (the interrupted CLI may still be
    running in the checkout), and neither route is cooled or counted as failing."""
    async def lost():
        await asyncio.sleep(30)        # no heartbeat

    async def body(env, h, launches):
        params = dataclasses.replace(attempt_params([CODEX, CLAUDE]), heartbeat_seconds=2)
        handle = await env.client.start_workflow(Attempt.run, params, id="lost-1", task_queue=CONTROL_QUEUE)
        result = await handle.result()
        assert result.status == "error" and result.route == CODEX and result.tried == [CODEX]
        assert launches == []          # CLAUDE was eligible and never launched
        return await h.query("health")
    health = run(body, behaviours={CODEX: lost})
    for route in (CODEX, CLAUDE):
        assert route not in health or (not health[route]["cooling_until"] and health[route]["failures"] == 0)


def test_a_launcher_failure_waits_for_the_operator_and_cools_nothing(server_available):
    """The attempt launcher lost or refused the attempt: as for a lost agent worker, no
    provider is blamed and nothing else starts."""
    async def launcher_lost():
        raise ApplicationError("attempt launcher lost: the launcher closed the connection without a result",
                               type=acts.LAUNCHER_ERROR, non_retryable=True)

    async def body(env, h, launches):
        result = await (await h.start([CODEX, CLAUDE])).result()
        assert result.status == "error" and result.route == CODEX and result.tried == [CODEX]
        assert "attempt launcher lost" in result.detail
        assert launches == []
        return await h.query("health")
    health = run(body, behaviours={CODEX: launcher_lost})
    for route in (CODEX, CLAUDE):
        assert route not in health or (not health[route]["cooling_until"] and health[route]["failures"] == 0)
