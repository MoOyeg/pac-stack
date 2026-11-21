"""Operator route controls: the policy (pure) and the Router workflow's acknowledged commands
on Temporal's time-skipping test server (restart, continue-as-new, duplicates, conflicts).
The Temporal tests are skipped, not passed, where the test server cannot start."""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

pytest.importorskip("temporalio")
from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowUpdateFailedError  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from pac import route_audit  # noqa: E402
from pac import route_control as rc  # noqa: E402
from pac import router  # noqa: E402
from pac.config import CONTROL_QUEUE  # noqa: E402

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
A, B = "agy/a/argon", "claude/a/standard"
INVENTORY = {A: {"models": ["gemini-4-argon-medium"], "cap": 3, "cli": "agy", "account": "a"},
             B: {"models": ["claude-opus-5-5"], "cap": 4, "cli": "claude", "account": "a"},
             "codex/a/default": {"models": ["gpt-6-luna"], "cap": 3, "cli": "codex", "account": "a"}}


def fresh_state():
    st = router.RouterState()
    rc.set_inventory(st, INVENTORY, NOW)
    return st


def cmd(mode="paused", route=A, rev=0, cid="cmd-00000001", **kw):
    return rc.RouteCommand(command_id=cid, route=route, mode=mode, expected_revision=rev, actor="alice", **kw)


# ---- policy: transitions ---------------------------------------------------------------------
def test_pause_then_resume_changes_only_the_operator_record():
    st = fresh_state()
    router.apply_report(st, A, "quota", 3600, "limit", None, NOW)
    provider_before = dict(st.routes[A].__dict__)
    done = rc.apply_command(st, cmd("paused", reason="rotating the login"), NOW)
    assert done["result"]["revision"] == 1 and st.controls[A].mode == "paused" and st.controls[A].changed_by == "alice"
    assert rc.admit(st, A, NOW)["admitted"] is False
    rc.apply_command(st, cmd("available", rev=1, cid="cmd-00000002"), NOW)
    assert st.controls[A].mode == "available" and st.controls[A].revision == 2
    assert st.routes[A].__dict__ == provider_before   # resuming never touches provider health


def test_cooldown_blocks_until_it_expires_without_any_command():
    st = fresh_state()
    rc.apply_command(st, cmd("cooldown", duration_seconds=5 * 3600), NOW)
    ctl = st.controls[A]
    assert ctl.until == (NOW + timedelta(hours=5)).isoformat()
    assert rc.active_mode(ctl, NOW + timedelta(hours=4, minutes=59)) == "cooldown"
    assert rc.admit(st, A, NOW + timedelta(hours=4, minutes=59))["admitted"] is False
    assert rc.active_mode(ctl, NOW + timedelta(hours=5, seconds=1)) == "available"
    assert rc.admit(st, A, NOW + timedelta(hours=5, seconds=1))["admitted"] is True


def test_cooldown_until_a_timestamp_in_another_timezone_is_stored_as_utc():
    st = fresh_state()
    rc.apply_command(st, cmd("cooldown", until="2026-11-15T18:00:00-05:00"), NOW)   # = 23:00 UTC
    assert st.controls[A].until == "2026-11-15T23:00:00+00:00"


def test_provider_report_cannot_clear_an_operator_pause_or_cooldown():
    st = fresh_state()
    rc.apply_command(st, cmd("paused"), NOW)
    rc.apply_command(st, cmd("cooldown", route=B, duration_seconds=7200, cid="cmd-00000002"), NOW)
    for status in ("ok", "quota", "error", "login"):
        router.apply_report(st, A, status, None, "", None, NOW)
        router.apply_report(st, B, status, None, "", None, NOW)
    assert rc.active_mode(st.controls[A], NOW) == "paused"
    assert rc.active_mode(st.controls[B], NOW) == "cooldown"
    assert rc.admit(st, A, NOW)["admitted"] is False
    st.routes[A].cooling_until = ""          # even the router's own clear signal
    assert rc.effective(A, True, st.controls[A], st.routes[A], NOW)["eligible"] is False


def test_operator_cooldown_and_provider_cooldown_overlap_open_at_the_later_end():
    st = fresh_state()
    rc.apply_command(st, cmd("cooldown", duration_seconds=3600), NOW)               # until 13:00
    router.apply_report(st, A, "quota", 7200, "limit", None, NOW)                    # until 14:01
    eff = rc.effective(A, True, st.controls[A], st.routes[A], NOW)
    assert [b["code"] for b in eff["blockers"]] == ["operator_cooldown", "provider_cooldown"]
    assert eff["open_at"] == st.routes[A].cooling_until
    # at 13:30 the operator cooldown has lapsed but the provider cooldown still blocks the route
    later = NOW + timedelta(minutes=90)
    eff = rc.effective(A, True, st.controls[A], st.routes[A], later)
    assert eff["eligible"] is False and eff["reason_code"] == "provider_cooldown"
    # resuming (operator side only) does not lift the provider cooldown either
    rc.apply_command(st, cmd("available", rev=1, cid="cmd-00000002"), NOW)
    assert rc.effective(A, True, st.controls[A], st.routes[A], NOW)["reason_code"] == "provider_cooldown"


def test_unknown_provider_health_is_not_verified_success():
    view = rc.build_view({"health": {}, "controls": {}, "inventory": INVENTORY}, NOW)
    row = next(r for r in view["routes"] if r["route"] == A)
    assert row["provider"]["state"] == "unknown" and row["provider"]["verified"] is False
    assert row["effective"]["eligible"] is True    # configured available...
    st = router.RouterState()
    router.apply_report(st, A, "ok", None, "", None, NOW)
    assert rc.provider_view(st.routes[A], NOW)["verified"] is True
    st.routes[A].last_status = "cleared"
    assert rc.provider_view(st.routes[A], NOW)["verified"] is False


def test_every_configured_route_is_listed_including_unused_and_history_is_separate():
    st = fresh_state()
    router.apply_report(st, "agy/a/gemini", "quota", 3600, "old pool", None, NOW)   # no longer configured
    snap = {"health": {n: h.__dict__ for n, h in st.routes.items()}, "controls": {}, "inventory": st.inventory}
    view = rc.build_view(snap, NOW)
    assert [r["route"] for r in view["routes"]] == sorted(INVENTORY)
    assert [h["route"] for h in view["historical"]] == ["agy/a/gemini"]
    old = view["historical"][0]
    assert old["effective"]["eligible"] is False and old["effective"]["reason_code"] == "not_configured"
    assert rc.admit(st, "agy/a/gemini", NOW)["code"] == "not_configured"
    g = rc.gate(["agy/a/gemini", B], snap, NOW)
    assert g["open"] == [B] and "agy/a/gemini" in g["blocked"]


def test_worker_observations_are_labelled_stale_or_unknown_and_active_attempts_are_unknown():
    snap = {"health": {}, "controls": {}, "inventory": INVENTORY}
    fresh = (NOW - timedelta(seconds=20)).isoformat()
    old = (NOW - timedelta(minutes=10)).isoformat()
    view = rc.build_view(snap, NOW, {A: {"available": True, "observed_at": fresh},
                                     B: {"available": True, "observed_at": old},
                                     "codex/a/default": {"available": None, "observed_at": None, "error": "RPCError"}})
    rows = {r["route"]: r for r in view["routes"]}
    assert rows[A]["worker"]["state"] == "up"
    assert rows[B]["worker"]["state"] == "stale" and rows[B]["worker"]["stale"] is True
    assert rows["codex/a/default"]["worker"]["state"] == "unknown"
    assert all(r["worker"]["active_attempts"] is None for r in rows.values())
    assert rc.build_view(snap, NOW)["routes"][0]["worker"]["state"] == "unknown"   # nothing observed at all


def test_gate_orders_open_routes_and_reports_when_the_rest_open():
    st = fresh_state()
    router.apply_report(st, B, "ok", None, "", 80.0, NOW)
    rc.apply_command(st, cmd("cooldown", duration_seconds=3600), NOW)
    snap = {"health": {n: h.__dict__ for n, h in st.routes.items()},
            "controls": {n: c.__dict__ for n, c in st.controls.items()}, "inventory": st.inventory}
    g = rc.gate([A, B, "codex/a/default"], snap, NOW)
    assert g["open"] == ["codex/a/default", B]       # least used first; the cooling route is not offered
    only = rc.gate([A], snap, NOW)
    assert only["open"] == [] and only["wait_seconds"] == 3601 and only["indefinite"] is False and only["operator_held"]
    rc.apply_command(st, cmd("paused", rev=1, cid="cmd-00000002"), NOW)
    snap["controls"] = {n: c.__dict__ for n, c in st.controls.items()}
    held = rc.gate([A], snap, NOW)
    assert held["wait_seconds"] is None and held["indefinite"] is True     # a pause has no expiry


# ---- policy: validation ----------------------------------------------------------------------
@pytest.mark.parametrize("kwargs, code", [
    (dict(route="agy/a/nope"), "unknown_route"),
    (dict(route="not a route"), "unknown_route"),
    (dict(mode="sleeping"), "bad_mode"),
    (dict(mode="cooldown"), "bad_duration"),                                    # neither duration nor until
    (dict(mode="cooldown", duration_seconds=60 * 60 * 24 * 31), "bad_duration"),   # excessive
    (dict(mode="cooldown", duration_seconds=5), "bad_duration"),
    (dict(mode="cooldown", duration_seconds=3600, until="2026-11-16T00:00:00Z"), "bad_duration"),   # both
    (dict(mode="cooldown", until="2026-11-16T00:00:00"), "bad_timestamp"),      # naive
    (dict(mode="cooldown", until="2026-11-15T11:00:00Z"), "bad_timestamp"),     # past
    (dict(mode="cooldown", until="2027-06-01T00:00:00Z"), "bad_duration"),      # too far
    (dict(mode="cooldown", until="tomorrow"), "bad_timestamp"),
    (dict(mode="paused", duration_seconds=3600), "bad_duration"),
    (dict(mode="available", until="2026-11-16T00:00:00Z"), "bad_duration"),
    (dict(reason="x" * 501), "bad_reason"),
    (dict(reason="bad\x00reason"), "bad_reason"),
    (dict(cid="short"), "bad_command_id"),
    (dict(actor=""), "bad_actor"),
    (dict(rev=-1), "bad_revision"),
    (dict(rev=3), "revision_conflict"),
])
def test_invalid_commands_are_rejected_without_changing_state(kwargs, code):
    st = fresh_state()
    base = dict(command_id="cmd-00000001", route=A, mode="paused", expected_revision=0, actor="alice")
    rename = {"cid": "command_id", "rev": "expected_revision"}
    c = rc.RouteCommand(**{**base, **{rename.get(k, k): v for k, v in kwargs.items()}})
    with pytest.raises(rc.CommandError) as err:
        rc.apply_command(st, c, NOW)
    assert err.value.code == code
    assert st.controls == {} and st.audit_seq == 0 and st.commands == {}


def test_a_duplicate_command_id_applies_once_and_a_reused_id_is_rejected():
    st = fresh_state()
    first = rc.apply_command(st, cmd("paused"), NOW)
    again = rc.apply_command(st, cmd("paused"), NOW + timedelta(minutes=1))   # a client retry
    assert again["duplicate"] is True and again["result"]["revision"] == first["result"]["revision"] == 1
    assert st.controls[A].revision == 1 and st.audit_seq == 1
    with pytest.raises(rc.CommandError) as err:
        rc.apply_command(st, cmd("available", rev=1), NOW)                     # same id, different command
    assert err.value.code == "command_id_reused"


def test_inventory_must_be_synced_before_commands_are_accepted():
    with pytest.raises(rc.CommandError) as err:
        rc.apply_command(router.RouterState(), cmd(), NOW)
    assert err.value.code == "inventory_unsynced"


def test_command_memory_is_bounded_by_age_and_count():
    st = fresh_state()
    for i in range(rc.DEDUP_MAX + 25):
        st.commands[f"old-{i:06d}"] = {"digest": "x", "at": (NOW - timedelta(minutes=i)).isoformat(), "result": {}}
    rc.prune_commands(st, NOW)
    assert len(st.commands) == rc.DEDUP_MAX
    st.commands["ancieex-0000"] = {"digest": "x", "at": (NOW - rc.DEDUP_TTL - timedelta(seconds=1)).isoformat(), "result": {}}
    rc.prune_commands(st, NOW)
    assert "ancieex-0000" not in st.commands


def test_route_identifiers_round_trip_and_reject_anything_else():
    assert rc.route_id("agy/a/argon") == "agy~a~argon"
    assert rc.route_from_id("agy~a~argon") == "agy/a/argon"
    for bad in ("agy~a", "agy/a/argon", "..~a~b", "agy~a~argon~x", "AGY~a~b", ""):
        with pytest.raises(rc.CommandError):
            rc.route_from_id(bad)


def test_the_memo_shows_operator_state_and_old_state_still_loads():
    st = fresh_state()
    rc.apply_command(st, cmd("paused", reason="x"), NOW)
    assert "OPERATOR PAUSED" in router.overview(st, NOW)["routes"][A]
    old = router.RouterState(routes={}, events=3)          # state carried by a pre-controls run
    assert old.controls == {} and old.inventory is None and old.commands == {}


# ---- the audit log ---------------------------------------------------------------------------
def test_audit_log_is_idempotent_paginated_and_rotates(tmp_path, monkeypatch):
    for seq in range(1, 8):
        assert route_audit.append(tmp_path, {"seq": seq, "route": A if seq % 2 else B, "at": "t"}) is True
    assert route_audit.append(tmp_path, {"seq": 7, "route": A, "at": "t"}) is False        # a retried write
    page = route_audit.read_page(tmp_path, A, limit=2)
    assert [e["seq"] for e in page["events"]] == [7, 5] and page["next_before"] == 5
    rest = route_audit.read_page(tmp_path, A, before=5, limit=10)
    assert [e["seq"] for e in rest["events"]] == [3, 1] and rest["next_before"] is None
    monkeypatch.setattr(route_audit, "ROTATE_BYTES", 10)
    route_audit.append(tmp_path, {"seq": 8, "route": A, "at": "t"})
    route_audit.append(tmp_path, {"seq": 9, "route": A, "at": "t"})
    assert [e["seq"] for e in route_audit.read_page(tmp_path, A, limit=200)["events"]] == [9, 8, 7, 5, 3, 1]
    assert len(list((tmp_path / "route-audit").glob("events.*.jsonl"))) >= 1


# ---- the Router workflow on Temporal ----------------------------------------------------------
@pytest.fixture(scope="module")
def server_available():
    async def probe():
        env = await WorkflowEnvironment.start_time_skipping()
        await env.shutdown()

    try:
        asyncio.run(probe())
    except Exception as exc:
        pytest.skip(f"Temporal test server unavailable: {exc}")


def audit_activity(store: list, fail_times=0):
    seen = {"n": 0}

    @activity.defn(name="route_audit_append")
    def route_audit_append(event: dict) -> bool:
        seen["n"] += 1
        if seen["n"] <= fail_times:
            raise RuntimeError("audit disk unavailable")
        store.append(event)
        return True
    return route_audit_append


async def with_router(body, audit=None, restarts=False):
    store = [] if audit is None else audit
    from concurrent.futures import ThreadPoolExecutor
    async with await WorkflowEnvironment.start_time_skipping() as env:
        def worker():
            return Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router],
                          activities=[audit_activity(store)], activity_executor=ThreadPoolExecutor(2))
        async with worker():
            handle = await env.client.start_workflow(router.Router.run, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
            await handle.execute_update("sync_inventory", {"routes": INVENTORY}, result_type=dict)
            return await body(env, handle, store, worker)


def update_failure(exc: WorkflowUpdateFailedError) -> ApplicationError:
    assert isinstance(exc.cause, ApplicationError)
    return exc.cause


def test_acknowledged_pause_is_enforced_and_survives_a_worker_restart(server_available):
    from concurrent.futures import ThreadPoolExecutor

    async def scenario():
        store = []
        async with await WorkflowEnvironment.start_time_skipping() as env:
            def worker():   # a new Worker each time; no workflow cache, so state comes from history
                return Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router],
                              activities=[audit_activity(store)], activity_executor=ThreadPoolExecutor(2),
                              max_cached_workflows=0)
            async with worker():
                handle = await env.client.start_workflow(router.Router.run, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
                await handle.execute_update("sync_inventory", {"routes": INVENTORY}, result_type=dict)
                ack = await handle.execute_update("set_availability", cmd("paused", reason="rotating"), result_type=dict)
                assert ack["revision"] == 1 and ack["audit"] == "recorded" and ack["changed_by"] == "alice"
            assert store[0]["to"]["mode"] == "paused" and store[0]["from"]["mode"] == "available"
            async with worker():    # the first worker is gone; state is rebuilt from history
                denied = await handle.execute_update("admit", {"route": A}, result_type=dict)
                assert denied["admitted"] is False and denied["code"] == "operator_paused"
                snap = await handle.query("route_state")
                assert snap["controls"][A]["mode"] == "paused" and snap["controls"][A]["revision"] == 1
                assert (await handle.execute_update("admit", {"route": B}, result_type=dict))["admitted"] is True
    asyncio.run(scenario())


def test_state_survives_continue_as_new(server_available):
    async def body(env, handle, store, worker):
        await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        first_run = (await handle.describe()).run_id
        for _ in range(1000):   # reports count toward the 1,000-event rollover
            await handle.signal("report", {"route": B, "status": "ok", "used_percent": 1.0})
        for _ in range(100):
            if (await handle.describe()).run_id != first_run:
                break
            await asyncio.sleep(0.1)
        assert (await handle.describe()).run_id != first_run
        snap = await handle.query("route_state")
        assert snap["controls"][A]["mode"] == "paused" and snap["inventory"] is not None
        again = await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        assert again["duplicate"] is True and again["revision"] == 1          # dedup memory carried over too
        denied = await handle.execute_update("admit", {"route": A}, result_type=dict)
        assert denied["admitted"] is False
    asyncio.run(with_router(body))


def test_duplicate_and_conflicting_commands_over_temporal(server_available):
    async def body(env, handle, store, worker):
        one = await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        two = await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        assert one["revision"] == two["revision"] == 1 and two["duplicate"] is True and len(store) == 1
        # two operators read revision 1 and both write: exactly one wins
        a = cmd("cooldown", rev=1, cid="cmd-aaaaaaaa", duration_seconds=3600)
        b = cmd("available", rev=1, cid="cmd-bbbbbbbb")
        results = await asyncio.gather(
            handle.execute_update("set_availability", a, result_type=dict),
            handle.execute_update("set_availability", b, result_type=dict), return_exceptions=True)
        wins = [r for r in results if isinstance(r, dict)]
        losses = [r for r in results if isinstance(r, WorkflowUpdateFailedError)]
        assert len(wins) == 1 and len(losses) == 1
        cause = update_failure(losses[0])
        assert cause.type == "revision_conflict" and cause.details[0]["current_revision"] == 2
        assert (await handle.query("route_state"))["controls"][A]["revision"] == 2
    asyncio.run(with_router(body))


def test_rejected_commands_over_temporal_carry_a_stable_error_type(server_available):
    async def body(env, handle, store, worker):
        for bad, code in [(cmd("paused", route="agy/a/nope"), "unknown_route"),
                          (cmd("cooldown", until="2020-01-01T00:00:00Z"), "bad_timestamp"),
                          (cmd("cooldown", duration_seconds=10**9), "bad_duration")]:
            with pytest.raises(WorkflowUpdateFailedError) as err:
                await handle.execute_update("set_availability", bad, result_type=dict)
            assert update_failure(err.value).type == code
        assert (await handle.query("route_state"))["controls"] == {} and store == []
    asyncio.run(with_router(body))


def test_audit_failure_is_acked_as_pending_and_flushed_later(server_available):
    async def body(env, handle, store, worker):
        ack = await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        assert ack["audit"] == "pending" and ack["revision"] == 1            # applied, audit queued
        for _ in range(100):
            if store:
                break
            await env.sleep(timedelta(seconds=30))
            await asyncio.sleep(0.05)
        assert [e["seq"] for e in store] == [1]
        for _ in range(100):    # the outbox entry leaves the state just after the activity returns
            if (await handle.query("route_state"))["audit_pending"] == 0:
                break
            await asyncio.sleep(0.05)
        assert (await handle.query("route_state"))["audit_pending"] == 0
    from concurrent.futures import ThreadPoolExecutor

    async def run():
        store = []
        async with await WorkflowEnvironment.start_time_skipping() as env:
            w = Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router],
                       activities=[audit_activity(store, fail_times=3)], activity_executor=ThreadPoolExecutor(2))
            async with w:
                h = await env.client.start_workflow(router.Router.run, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
                await h.execute_update("sync_inventory", {"routes": INVENTORY}, result_type=dict)
                await body(env, h, store, None)
    asyncio.run(run())


def test_provider_reports_arriving_after_a_pause_do_not_lift_it_over_temporal(server_available):
    async def body(env, handle, store, worker):
        await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        for status in ("ok", "quota", "ok"):
            await handle.signal("report", {"route": A, "status": status, "reset_in_seconds": None})
        await handle.signal("clear", A)
        assert (await handle.execute_update("admit", {"route": A}, result_type=dict))["admitted"] is False
        legacy = await handle.query("health")                    # the old query keeps its shape
        assert set(legacy[A]) >= {"cooling_until", "reason", "failures", "last_status"}
    asyncio.run(with_router(body))


def test_expired_operator_cooldown_admits_again_without_a_command(server_available):
    async def body(env, handle, store, worker):
        await handle.execute_update("set_availability", cmd("cooldown", duration_seconds=3600), result_type=dict)
        assert (await handle.execute_update("admit", {"route": A}, result_type=dict))["code"] == "operator_cooldown"
        await env.sleep(timedelta(hours=1, minutes=1))
        assert (await handle.execute_update("admit", {"route": A}, result_type=dict))["admitted"] is True
        assert (await handle.query("route_state"))["controls"][A]["revision"] == 1   # nothing rewrote it
    asyncio.run(with_router(body))


# ---- rollback safety ---------------------------------------------------------------------------
def test_code_without_operator_controls_can_read_the_new_state():
    """Rolling back: the previous RouterState has no controls/inventory fields. State carried
    across continue_as_new by the new code must still load there (extra keys are ignored)."""
    from dataclasses import dataclass, field

    from temporalio import converter

    @dataclass
    class OldHealth:
        cooling_until: str = ""
        reason: str = ""
        failures: int = 0
        used_percent: float | None = None
        last_status: str = ""
        last_seen: str = ""
        weekly: bool = False

    @dataclass
    class OldRouterState:
        routes: dict[str, OldHealth] = field(default_factory=dict)
        events: int = 0

    st = fresh_state()
    router.apply_report(st, A, "quota", 3600, "limit", None, NOW)
    rc.apply_command(st, cmd("paused"), NOW)
    pc = converter.default().payload_converter
    old = pc.from_payloads(pc.to_payloads([st]), [OldRouterState])[0]
    assert old.routes[A].last_status == "quota" and old.routes[A].failures == 1
    back = pc.from_payloads(pc.to_payloads([old]), [router.RouterState])[0]     # and forward again
    assert back.controls == {} and back.inventory is None


def test_rollover_signal_starts_a_fresh_run_that_keeps_the_state(server_available):
    async def body(env, handle, store, worker):
        await handle.execute_update("set_availability", cmd("paused"), result_type=dict)
        first = (await handle.describe()).run_id
        await handle.signal("rollover")
        for _ in range(100):
            if (await handle.describe()).run_id != first:
                break
            await asyncio.sleep(0.1)
        fresh = await env.client.get_workflow_handle(router.ROUTER_ID).fetch_history()
        assert (await handle.describe()).run_id != first
        names = [e.event_type for e in fresh.events]
        assert not any("UPDATE" in str(n) for n in names)                     # no update in the new run's history
        assert (await handle.query("route_state"))["controls"][A]["mode"] == "paused"
    asyncio.run(with_router(body))


def test_a_refused_launch_is_not_a_provider_report():
    """A run that began before operator controls reports whatever its agent returned; a
    not_admitted must not be read as a success that clears a cooldown."""
    st = fresh_state()
    router.apply_report(st, A, "quota", 7200, "limit", None, NOW)
    before = dict(st.routes[A].__dict__)
    router.apply_report(st, A, "not_admitted", None, "operator_paused", None, NOW + timedelta(minutes=1))
    assert st.routes[A].__dict__ == before
    router.apply_report(st, B, "not_admitted", None, "x", None, NOW)
    assert B not in st.routes


def test_unsynced_router_denies_admission():
    assert rc.admit(router.RouterState(), A, NOW)["code"] == "inventory_unsynced"


def test_a_failing_audit_log_counts_toward_the_history_rollover(server_available):
    """Every retry pass of a failing audit write counts as an event, so the 1,000-event
    rollover still arrives (one pass a minute) instead of the history growing for ever."""
    from concurrent.futures import ThreadPoolExecutor

    async def scenario():
        store = []
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router],
                              activities=[audit_activity(store, fail_times=10**6)],
                              activity_executor=ThreadPoolExecutor(2)):
                h = await env.client.start_workflow(router.Router.run, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
                await h.execute_update("sync_inventory", {"routes": INVENTORY}, result_type=dict)
                ack = await h.execute_update("set_availability", cmd("paused"), result_type=dict)
                assert ack["audit"] == "pending"
                before = (await h.query("route_state"))["events"]
                await env.sleep(timedelta(minutes=10))
                await asyncio.sleep(0.5)
                snap = await h.query("route_state")
                assert snap["events"] >= before + 5               # passes were counted
                assert snap["controls"][A]["mode"] == "paused" and snap["audit_pending"] == 1
    asyncio.run(scenario())
