"""WorkItemRun end to end on Temporal's time-skipping test server, with fake activities:
quota failover between routes, the reviewer on another login, GO → publish → CI, and the
owner-decision path. Skipped when the test server cannot start (it is downloaded on first use).
"""

import asyncio
import dataclasses
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

temporalio = pytest.importorskip("temporalio")
from temporalio import activity  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from pac import activities as acts  # noqa: E402
from pac import verify  # noqa: E402
from pac.config import CONTROL_QUEUE, pool_queue  # noqa: E402
from pac.workflows import Attempt, RouteCandidate, RunParams, WorkItemRun  # noqa: E402

ITEM = acts.Item(wp_id=1, work_item="EX-1", subject="S", description="### Next step\nPlan only. Do it.",
                 next_step="Plan only. Do it.", status="New", readiness="LOCAL_READY", repository="r",
                 base_commit="a" * 40, exit_criteria="- one", scope=[], checks="", run=True, decision_needed=False,
                 criteria_status="**1 of 1 met** (latest review verdict per criterion)")
PREPARED = acts.Prepared(workdir="/w", branch="pac/ex-1/x", scope=["docs/p/"], plan_only=True,
                         criteria=[["EC-1", "one"]], checks=[["true"]], instructions={}, spec="spec")
ROUTES = [RouteCandidate("agy/a/gemini", "agy", "a", "g"), RouteCandidate("claude/a/standard", "claude", "a", "opus")]
REVIEWERS = [RouteCandidate("codex/a/default", "codex", "a", "luna")]


CI_PASSED = {"state": "success", "class": "passed"}


def make_fakes(calls, review_report, ci=CI_PASSED, fake_gate=True):
    def fake(name, fn):
        @activity.defn(name=name)
        def _f(args=None):
            calls.append(name if not isinstance(args, dict) or "stage" not in args else f"{name}:{args['stage']}")
            return fn(args)
        return _f

    fakes = [
        fake("tracker_read", lambda a: ITEM), fake("tracker_claim", lambda a: {"claimed": True, "reason": ""}),
        fake("tracker_comment", lambda a: None), fake("tracker_criteria", lambda a: None),
        fake("tracker_decide", lambda a: None), fake("tracker_resume", lambda a: None),
        fake("tracker_finish", lambda a: calls.extend([("finish", a.get("readiness")),
                                                       ("finish_decision", a.get("decision_needed"))])),
        fake("tracker_attach", lambda a: None), fake("prepare", lambda a: PREPARED),
        fake("write_prompt", lambda a: f"/p/{a['stage']}.md"),
        fake("run_verify", lambda a: verify.VerifyResult(changed=["docs/p/PLAN.md"], violations=[],
                                                        checks=[verify.CheckResult(["true"], 0, "")])),
        fake("commit_push", lambda a: "b" * 40),
        fake("publish", lambda a: {"number": 9, "url": "http://pr/9", "existing": False}),
        fake("ci_status", lambda a: "success"),
        fake("submission_register", lambda a: calls.append(("register", dict(a))) or {"pull": a["pull"]}),
        fake("ci_reconcile", lambda a: {"ci": dict(ci)}),
        fake("assess_review", lambda a: review_report(a["report"])),
        fake("save_output", lambda a: "/o"), fake("cleanup_checkout", lambda a: None),
        # The router's verdict: every candidate open. (Without it the attempt would now wait
        # rather than fall back to the static order: tests/test_pac_route_dispatch.py.)
    ]
    if fake_gate:
        fakes.append(fake("router_gate", lambda a: {"open": list(a["candidates"]), "blocked": {}, "wait_seconds": None,
                                                    "indefinite": False, "operator_held": False,
                                                    "nothing_configured": False, "reason": ""}))

    @activity.defn(name="run_agent")
    async def run_agent(p: acts.AgentParams) -> acts.AgentResult:
        calls.append(f"run_agent:{p.stage}:{p.cli}")
        if p.cli == "agy":
            return acts.AgentResult(status="quota", detail="usage limit")
        return acts.AgentResult(status="ok", message=f"report {p.stage}\nDISPOSITION: GO")

    return fakes, run_agent


async def run_one(calls, review_report, params, ci=CI_PASSED):
    fakes, run_agent = make_fakes(calls, review_report, ci)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        control = Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[WorkItemRun, Attempt], activities=fakes,
                         activity_executor=ThreadPoolExecutor(4))
        pools = [Worker(env.client, task_queue=pool_queue(q), activities=[run_agent])
                 for q in ("agy/a/gemini", "claude/a/standard", "codex/a/default")]
        async with control, pools[0], pools[1], pools[2]:
            handle = await env.client.start_workflow(WorkItemRun.run, params, id="pac/r/EX-1", task_queue=CONTROL_QUEUE,
                                                     static_summary="EX-1 — S")
            result = await handle.result()
            desc = await handle.describe()
            calls.append(("memo", await desc.memo()))
            return result


@pytest.fixture(scope="module")
def server_available():
    async def probe():
        env = await WorkflowEnvironment.start_time_skipping()
        await env.shutdown()

    try:
        asyncio.run(probe())
    except Exception as exc:  # no network, no binary
        pytest.skip(f"Temporal test server unavailable: {exc}")


def test_go_path_publishes_and_marks_review_ready(server_available):
    calls = []
    go = lambda report: {"disposition": "GO", "verdicts": {"EC-1": ["MET", "ok"]}, "problem": None}  # noqa: E731
    result = asyncio.run(run_one(calls, go, RunParams(wp_id=1, repository="r", by_hand=True,
                                                      implementer_routes=ROUTES, reviewer_routes=REVIEWERS)))
    out = dataclasses.asdict(result)
    assert out["outcome"] == "accepted" and out["pull_request"] == "http://pr/9" and out["ci"] == "success"
    assert "run_agent:implement:agy" in calls and "run_agent:implement:claude" in calls  # quota → next route
    assert "run_agent:review-1:codex" in calls  # reviewer on another login
    assert ("finish", "REVIEW_READY") in calls and ("finish_decision", False) in calls
    registered = [c[1] for c in calls if isinstance(c, tuple) and c[0] == "register"]
    assert registered[0]["pull"] == 9 and registered[0]["head_sha"] == "b" * 40 and registered[0]["wp_id"] == 1
    assert registered[-1] == {"repository": "r", "pull": 9, "criteria_met": True}
    memo = next(c[1] for c in calls if isinstance(c, tuple) and c[0] == "memo")  # the UI's memo at the end
    assert memo["item"] == "EX-1 — S" and memo["doing"] == "writing the result back to the item"
    assert memo["pull_request"] == "http://pr/9" and memo["ci"] == "success" and memo["agent"] == "coordinator"


def test_changes_requested_then_go(server_available):
    calls = []
    seen = {"n": 0}

    def verdict(report):
        seen["n"] += 1
        if seen["n"] == 1:
            return {"disposition": "CHANGES_REQUESTED", "verdicts": {"EC-1": ["NOT_YET", "later"]}, "problem": None}
        return {"disposition": "GO", "verdicts": {"EC-1": ["MET", "ok"]}, "problem": None}

    result = asyncio.run(run_one(calls, verdict, RunParams(wp_id=1, repository="r", by_hand=True,
                                                           implementer_routes=ROUTES, reviewer_routes=REVIEWERS)))
    assert result.outcome == "accepted" and result.rounds == 2
    assert "run_agent:revise-1:claude" in calls and "run_agent:review-2:codex" in calls


def test_no_go_waits_for_the_owner_then_times_out(server_available):
    calls = []
    no = lambda report: {"disposition": "NO_GO", "verdicts": {"EC-1": ["NOT_MET", "wrong"]}, "problem": None}  # noqa: E731
    result = asyncio.run(run_one(calls, no, RunParams(wp_id=1, repository="r", by_hand=True,
                                                      implementer_routes=ROUTES, reviewer_routes=REVIEWERS)))
    assert result.outcome == "decision_timeout"
    assert "tracker_decide" in calls and ("finish", None) in calls


def test_retry_after_a_failed_review_redoes_the_review(server_available):
    """A reviewer attempt that errors sends the run to decide; a retry signal redoes the
    review (no new implementer pass) and the run goes on to publish."""
    calls = []
    go = lambda report: {"disposition": "GO", "verdicts": {"EC-1": ["MET", "ok"]}, "problem": None}  # noqa: E731
    fakes, _ = make_fakes(calls, go)
    reviews = {"n": 0}

    @activity.defn(name="run_agent")
    async def run_agent(p: acts.AgentParams) -> acts.AgentResult:
        calls.append(f"run_agent:{p.stage}:{p.cli}")
        if p.cli == "codex":
            reviews["n"] += 1
            if reviews["n"] == 1:
                return acts.AgentResult(status="error", detail="sandbox crashed")
        return acts.AgentResult(status="ok", message=f"report {p.stage}\nDISPOSITION: GO")

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            control = Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[WorkItemRun, Attempt], activities=fakes,
                             activity_executor=ThreadPoolExecutor(4))
            pools = [Worker(env.client, task_queue=pool_queue(q), activities=[run_agent])
                     for q in ("agy/a/gemini", "claude/a/standard", "codex/a/default")]
            async with control, pools[0], pools[1], pools[2]:
                handle = await env.client.start_workflow(
                    WorkItemRun.run, RunParams(wp_id=1, repository="r", by_hand=True, implementer_routes=ROUTES,
                                               reviewer_routes=REVIEWERS), id="pac/r/EX-1", task_queue=CONTROL_QUEUE)
                for _ in range(200):  # queries don't unlock time skipping, so the 7-day wait stays put
                    state = await handle.query(WorkItemRun.status)
                    if state["stage"] == "decide":
                        break
                    await asyncio.sleep(0.1)
                assert state["stage"] == "decide"
                await handle.signal(WorkItemRun.retry)
                return await handle.result()

    result = asyncio.run(scenario())
    assert result.outcome == "accepted"
    assert calls.count("run_agent:review-1:codex") == 2  # the review was redone, under the same name
    assert sum(1 for c in calls if isinstance(c, str) and c.startswith("run_agent:implement:")) == 1  # one implementer pass
    assert "tracker_decide" in calls and "tracker_resume" in calls


def test_router_remembers_a_cooling_route_across_runs(server_available):
    """With the real Router in the loop: run 1 hits a quota on agy and reports it; run 2's
    router_gate skips agy, so its first attempt goes straight to Claude."""
    from pac import activities as pac_activities
    from pac.router import Router

    calls = []
    go = lambda report: {"disposition": "GO", "verdicts": {"EC-1": ["MET", "ok"]}, "problem": None}  # noqa: E731
    fakes, run_agent = make_fakes(calls, go, fake_gate=False)
    fakes += [pac_activities.router_gate, pac_activities.router_report]

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            pac_activities.CLIENT = env.client
            control = Worker(env.client, task_queue=CONTROL_QUEUE, workflows=[WorkItemRun, Attempt, Router],
                             activities=fakes, activity_executor=ThreadPoolExecutor(4))
            pools = [Worker(env.client, task_queue=pool_queue(q), activities=[run_agent])
                     for q in ("agy/a/gemini", "claude/a/standard", "codex/a/default")]
            async with control, pools[0], pools[1], pools[2]:
                from pac.config import load_routes
                await pac_activities.sync_router_inventory(      # a router with no inventory holds dispatch
                    env.client, load_routes(Path(__file__).parent / "fixtures/routes.yaml"))
                first = await env.client.execute_workflow(
                    WorkItemRun.run, RunParams(wp_id=1, repository="r", by_hand=True, implementer_routes=ROUTES,
                                               reviewer_routes=REVIEWERS), id="pac/r/EX-1", task_queue=CONTROL_QUEUE)
                health = await env.client.get_workflow_handle("pac-router").query("health")
                second = await env.client.execute_workflow(
                    WorkItemRun.run, RunParams(wp_id=1, repository="r", by_hand=True, implementer_routes=ROUTES,
                                               reviewer_routes=REVIEWERS), id="pac/r/EX-2", task_queue=CONTROL_QUEUE)
                return first, health, second

    first, health, second = asyncio.run(scenario())
    assert first.outcome == "accepted" and second.outcome == "accepted"
    assert health["agy/a/gemini"]["failures"] == 1 and health["agy/a/gemini"]["cooling_until"]
    assert health["claude/a/standard"]["last_status"] == "ok"
    agy_attempts = [c for c in calls if c == "run_agent:implement:agy"]
    assert len(agy_attempts) == 1  # the second run never tried agy


GO = lambda report: {"disposition": "GO", "verdicts": {"EC-1": ["MET", "ok"]}, "problem": None}  # noqa: E731


def test_a_red_ci_keeps_the_item_out_of_review_and_flags_it(server_available):
    """Every criterion met but CI shows a regression: LOCAL_READY with Owner decision needed,
    never REVIEW_READY; the CI evidence comment is ci_reconcile's job."""
    calls = []
    result = asyncio.run(run_one(calls, GO, RunParams(wp_id=1, repository="r", by_hand=True,
                                                      implementer_routes=ROUTES, reviewer_routes=REVIEWERS),
                                 ci={"state": "failure", "class": "regression"}))
    assert result.outcome == "accepted" and result.ci == "failure" and result.ci_class == "regression"
    assert ("finish", "LOCAL_READY") in calls and ("finish_decision", True) in calls


def test_ci_still_pending_at_the_deadline_leaves_promotion_to_intake(server_available):
    calls = []
    result = asyncio.run(run_one(calls, GO, RunParams(wp_id=1, repository="r", by_hand=True, ci_wait_minutes=5,
                                                      implementer_routes=ROUTES, reviewer_routes=REVIEWERS),
                                 ci={"state": "pending", "class": "pending"}))
    assert result.ci_class == "pending"
    assert ("finish", "LOCAL_READY") in calls and ("finish_decision", False) in calls
    registered = [c[1] for c in calls if isinstance(c, tuple) and c[0] == "register"]
    assert registered[-1]["criteria_met"] is True  # Intake promotes it when CI passes
