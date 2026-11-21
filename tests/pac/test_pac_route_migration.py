"""Migration of live router state: the plan, the config reconciliation, and an applied migration
against a Router that already holds provider history (Temporal test server; skipped if absent)."""

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

pytest.importorskip("temporalio")
from temporalio import activity  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from pac import activities as acts  # noqa: E402
from pac import route_control as rc  # noqa: E402
from pac import route_migrate as mig  # noqa: E402
from pac import router  # noqa: E402
from pac.config import CONTROL_QUEUE, load_routes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
LIVE_YAML = """
temporal: {address: 127.0.0.1:19233}
routes:
  claude/a:
    cli: claude
    pools:
      standard: {models: [claude-opus-5-5], cap: 4}
  codex/a:
    cli: codex
    pools:
      default: {models: [gpt-6-luna], cap: 3}
  agy/a:
    cli: agy
    pools:
      argon: {models: [gemini-4-argon-medium], cap: 3}
"""


@pytest.fixture()
def live(tmp_path):
    f = tmp_path / "routes.yaml"
    f.write_text(LIVE_YAML)
    return load_routes(f)


def health(NOW=NOW):
    st = router.RouterState()
    manual = (NOW + timedelta(hours=3)).isoformat()
    st.routes["claude/a/standard"] = router.RouteHealth(cooling_until=manual, reason="tool_unavailable: manual cooldown by owner",
                                                        failures=1, last_status="tool_unavailable", last_seen=NOW.isoformat())
    st.routes["codex/a/default"] = router.RouteHealth(cooling_until=(NOW + timedelta(hours=2)).isoformat(),
                                                      reason="tool_unavailable: operator asked", failures=1,
                                                      last_status="tool_unavailable", last_seen=NOW.isoformat())
    st.routes["agy/a/argon"] = router.RouteHealth(last_status="ok", last_seen=NOW.isoformat(), used_percent=12.0)
    st.routes["agy/a/gemini"] = router.RouteHealth(last_status="quota", failures=2, last_seen=NOW.isoformat(),
                                                   cooling_until=(NOW - timedelta(hours=1)).isoformat(), reason="quota: old")
    return {n: h.__dict__ for n, h in st.routes.items()}


def test_plan_converts_only_the_named_unexpired_cooldowns_and_keeps_history(live):
    doc = mig.plan(health(), live, ["claude/a/standard", "codex/a/default", "agy/a/argon", "agy/a/nope"], NOW)
    assert [i["route"] for i in doc["convert"]] == ["claude/a/standard", "codex/a/default"]
    item = doc["convert"][0]
    assert item["until"] == (NOW + timedelta(hours=3)).isoformat() and "manual cooldown" in item["reason"]
    assert {s["route"] for s in doc["skipped"]} == {"agy/a/argon", "agy/a/nope"}
    assert doc["historical_kept_as_state"] == ["agy/a/gemini"]           # not configured here: history only
    only_suggested = mig.plan(health(), live, [], NOW)
    assert only_suggested["convert"] == [] and len(only_suggested["suggested_not_converted"]) == 2   # nothing guessed
    assert mig.command_id("a/b/c", "2026") == mig.command_id("a/b/c", "2026")


def test_reconcile_reports_differences_and_changes_nothing(live, tmp_path):
    source = tmp_path / "source.yaml"
    source.write_text(LIVE_YAML.replace("argon: {models: [gemini-4-argon-medium], cap: 3}",
                                        "gemini: {models: [gemini-4-argon-medium], cap: 3}\n      flash: {models: [f], cap: 3}")
                      .replace("default: {models: [gpt-6-luna], cap: 3}", "default: {models: [gpt-6-luna], cap: 5}"))
    live_file = tmp_path / "routes.yaml"
    before = live_file.read_text()
    out = mig.reconcile(live, load_routes(source))
    assert out["only_live"] == ["agy/a/argon"] and out["only_source"] == ["agy/a/flash", "agy/a/gemini"]
    assert out["differs"]["codex/a/default"]["source"]["cap"] == 5
    assert live_file.read_text() == before and yaml.safe_load(before)


def test_the_source_tree_routes_file_loads_and_keeps_the_argon_cap():
    src = load_routes(Path(__file__).parent / "fixtures/routes.yaml")
    assert src.pools["agy/a/gemini"].cap == 3 and "gemini-4-argon-medium" in src.pools["agy/a/gemini"].models


def test_applied_migration_preserves_history_expiry_and_untouched_routes(live):
    @activity.defn(name="route_audit_append")
    def audit(event: dict) -> bool:
        return True

    async def scenario():
        try:
            env = await WorkflowEnvironment.start_time_skipping()
        except Exception as exc:
            pytest.skip(f"Temporal test server unavailable: {exc}")
        async with env:
            pre = health(await env.get_current_time())       # relative to the server's own clock
            seeded = router.RouterState(routes={n: router.RouteHealth(**h) for n, h in pre.items()})
            async with Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[router.Router], activities=[audit],
                              activity_executor=ThreadPoolExecutor(2)):
                handle = await env.client.start_workflow(router.Router.run, seeded, id=router.ROUTER_ID, task_queue=CONTROL_QUEUE)
                await handle.execute_update("sync_inventory", acts.router_inventory(live), result_type=dict)
                virtual_now = await env.get_current_time()
                doc = mig.plan(await handle.query("health"), live, ["claude/a/standard", "codex/a/default"], virtual_now)
                acks = await mig.apply_plan(env.client, doc["convert"], "migration:test")
                again = await mig.apply_plan(env.client, doc["convert"], "migration:test")      # a re-run
                state = await handle.query("route_state")
                return doc, acks, again, state, virtual_now, pre
    doc, acks, again, state, vnow, pre = asyncio.run(scenario())
    assert [a["revision"] for a in acks] == [1, 1] and all(a["duplicate"] for a in again)    # applied once
    assert state["controls"]["claude/a/standard"]["until"] == pre["claude/a/standard"]["cooling_until"]
    assert state["controls"]["claude/a/standard"]["changed_by"] == "migration:test"
    assert "agy/a/argon" not in state["controls"] and "agy/a/gemini" not in state["controls"]
    assert state["health"] == pre                                    # original provider reports, byte for byte
    assert mig.verify(state, pre, live, doc["convert"], vnow) == []
    # the historical pool cannot receive work; the retained Argon route keeps its three slots
    assert rc.admit(router.RouterState(inventory=state["inventory"]), "agy/a/gemini", vnow)["code"] == "not_configured"
    assert state["inventory"]["agy/a/argon"]["cap"] == 3
    broken = {**state, "controls": {}}
    assert any("operator cooldown missing" in p for p in mig.verify(broken, pre, live, doc["convert"], vnow))
