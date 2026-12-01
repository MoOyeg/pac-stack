"""Unit tests for the pac package's pure parts: routes, contract, prompts, agent output, verify."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import agent, config, prompts, tracker, verify  # noqa: E402

ROUTES = """
temporal: {address: 127.0.0.1:19233}
runs_dir: /tmp/runs
environment: {HOME: /h}
routes:
  claude/a:
    cli: claude
    pools:
      fable: {models: [claude-fable-5-1], cap: 2}
      standard: {models: [claude-opus-5-5, claude-haiku-5-5], cap: 4}
  codex/a:
    pools:
      default: {models: [gpt-6-luna], cap: 3}
  claude/b:
    cli: claude
    pools:
      standard: {models: [claude-opus-5-5], cap: 1}
"""


def test_routes_resolve_models_to_pools(tmp_path):
    path = tmp_path / "routes.yaml"
    path.write_text(ROUTES)
    routes = config.load_routes(path)
    assert set(routes.pools) == {"claude/a/fable", "claude/a/standard", "codex/a/default", "claude/b/standard"}
    assert routes.pools["claude/a/standard"].queue == "pac-agent/claude/a/standard"
    opus = routes.resolve("claude:claude-opus-5-5")
    assert [(p.route, m) for p, m in opus] == [("claude/a/standard", "claude-opus-5-5"), ("claude/b/standard", "claude-opus-5-5")]
    assert [p.route for p, _ in routes.resolve("claude:claude-opus-5-5", exclude_logins=("claude/a",))] == ["claude/b/standard"]
    assert routes.resolve("claude/a/fable") == [(routes.pools["claude/a/fable"], "claude-fable-5-1")]
    assert routes.resolve("claude/a/fable:claude-opus-5-5") == []
    with pytest.raises(ValueError):
        routes.resolve("claude")


def test_app_contract_roundtrip(tmp_path):
    path = tmp_path / "example-app.yaml"
    path.write_text(Path(__file__).parent.joinpath("fixtures/example-app.yaml").read_text())
    app = config.load_app(path)
    assert app.plan_root == "docs/plans" and app.ci_status == "pac-ci/example-app"
    assert app.agents["reviewer"][0] == "codex:gpt-6-luna"
    assert config.App.from_dict(app.to_dict()) == app


def test_plan_folder_and_checks():
    folder = prompts.plan_folder("docs/evidence", "EX-140", "20261106")
    assert folder == "docs/evidence/ex140_plan_20261106/"
    checks = prompts.plan_checks(folder)
    assert checks[1] == ["sha256sum", "--check", "--strict", "--quiet", "docs/evidence/ex140_plan_20261106/receipts/local_reads.txt"]
    assert prompts.PLAN_ONLY.match("**Plan only.** Do not edit source") and not prompts.PLAN_ONLY.match("Implement X")


def test_prompt_and_review_contract():
    criteria = prompts.criteria_of("- EC one\n- EC two")
    text = prompts.render(role="reviewer", work_item="EX-1", base_commit="a" * 40, objective="Review it",
                          item_spec="# EX-1\n\n### Next step\nPlan only.", criteria=criteria, scope=["docs/x/"],
                          instructions=["reviewer-model.md"], dispositions=("GO", "CHANGES_REQUESTED", "NO_GO", "BLOCKED"),
                          verify=[["true"]], checks_run="exit 0")
    assert "CRITERIA:" in text and "DISPOSITION: <value>" in text and "reviewer-model.md" in text
    report = "Looks fine.\n\nCRITERIA:\nEC-1: MET — PLAN.md covers it\nEC-2: NOT_YET — later step\n\nDISPOSITION: GO"
    verdict = prompts.assess(report, criteria, ("GO", "CHANGES_REQUESTED"))
    assert verdict["disposition"] == "GO" and verdict["problem"] is None
    assert verdict["verdicts"]["EC-1"][0] == "MET"
    bad = prompts.assess("CRITERIA:\nEC-1: NOT_MET — no\nEC-2: MET — yes\nDISPOSITION: GO", criteria, ("GO",))
    assert bad["problem"] == "criteria_inconsistent"
    assert prompts.assess("no block", criteria, ("GO",))["problem"] == "disposition_missing"


def test_agent_classification_and_messages():
    assert agent.classify("", "Error: You've hit your usage limit · resets 3pm", 1, False, False)[0] == "quota"
    assert agent.classify("", "HTTP 429 too many requests", 1, False, False)[0] == "quota"
    assert agent.classify("", "Please run /login", 1, False, False)[0] == "login"
    assert agent.classify('{"subtype":"error_max_turns"}', "", 0, False, False)[0] == "max_turns"
    assert agent.classify("", "", 0, True, True) == ("error", "timed out")
    assert agent.classify("fine", "", 0, False, True) == ("ok", "")
    # A clean run whose reply talks about rate limits and quotas is still ok (EX-140 review, 2026-11-07).
    review = json.dumps({"type": "turn.completed"}) + "\n"
    assert agent.classify("the adapter hits IBKR rate limits and market-data quota", "", 0, False, True) == ("ok", "")
    assert not agent.reported_error("codex", review)
    assert agent.reported_error("codex", "no completion event")
    assert agent.reported_error("claude", json.dumps({"is_error": True, "result": "usage limit"}))
    assert not agent.reported_error("claude", json.dumps({"is_error": False, "result": "done"}))
    assert agent.final_message("claude", json.dumps({"result": "done"})) == "done"
    codex = '\n'.join([json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first"}}),
                       json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "last"}})])
    assert agent.final_message("codex", codex) == "last"
    assert agent.final_message("agy", json.dumps({"response": "map"})) == "map"
    assert agent.usage_of("claude", json.dumps({"modelUsage": {"claude-opus-5-5": {"inputTokens": 5, "outputTokens": 7}}}))["claude-opus-5-5"]["outputTokens"] == 7
    assert agent.reset_seconds("usage limit, resets in 2 hours") == 7200
    assert agent.reset_seconds("nothing here") is None


def test_argv_per_cli():
    a = agent.argv("codex", "gpt-6-luna", "do it", "/w", 60, read_only=True, max_turns=5)
    assert a[0] == "codex" and "--sandbox" in a and a[a.index("--sandbox") + 1] == "read-only" and a[-1] == "do it"
    c = agent.argv("claude", "claude-opus-5-5", "p", "/w", 60, read_only=False, max_turns=9)
    assert c[:3] == ["claude", "-p", "p"] and c[c.index("--max-turns") + 1] == "9"
    g = agent.argv("agy", "gemini-4-argon-medium", "p", "/w", 60, read_only=False, max_turns=1)
    assert g[0] == "agy" and "--print-timeout" in g
    with pytest.raises(ValueError):
        agent.argv("other", "m", "p", "/w", 1, read_only=False, max_turns=1)


def test_verify_scope_and_checks():
    assert verify.scope_violations(["docs/x/a.md", "src/y.py"], ["docs/x/"]) == ["src/y.py"]
    assert verify.scope_violations(["docs/x"], ["docs/x/"]) == []
    # Checks run only in the sandbox (pac.sandbox; the conventional umask there is checked by
    # test_pac_sandbox_integration.py): here, how their results decide and read.
    results = [verify.CheckResult(["true"], 0, ""), verify.CheckResult(["sh", "-c", "exit 3"], 3, "")]
    r = verify.VerifyResult(changed=["a"], violations=[], checks=results)
    assert not r.ok and "exit 3" in r.summary()
    assert verify.VerifyResult(changed=["a"], checks=results[:1]).ok
    assert prompts.parse_checks("python -m pytest -q 'tests/a b.py'\n\n") == [["python", "-m", "pytest", "-q", "tests/a b.py"]]


def test_tracker_helpers():
    desc = "### Status and evidence\nnone\n### Condition\nnothing\n### Next step\nPlan only. Do X.\nmore"
    assert tracker.sections(desc)["Next step"] == "Plan only. Do X.\nmore"
    assert tracker.field_lines(" a \n\nb\n") == ("a", "b")
    assert 'data-id="4"' in tracker.mention(4, 'Owner <x>') and "<x>" not in tracker.mention(4, "Owner <x>")


def test_router_policy():
    from datetime import datetime, timezone

    from pac import router, runs

    now = datetime(2026, 11, 7, 2, 0, tzinfo=timezone.utc)
    state = router.RouterState()
    h = router.apply_report(state, "claude/a/standard", "quota", 7200, "usage limit, resets in 2 hours", None, now)
    assert h.failures == 1 and h.cooling_until.startswith("2026-11-07T04:01") and router.is_cooling(h, now)
    h = router.apply_report(state, "codex/a/default", "quota", None, "429", None, now)
    assert router.cooldown_seconds("quota", 1, None) == 900 and h.cooling_until.startswith("2026-11-07T02:15")
    h = router.apply_report(state, "codex/a/default", "quota", None, "429", None, now)
    assert h.failures == 2 and h.cooling_until.startswith("2026-11-07T02:30")  # doubling
    assert router.cooldown_seconds("quota", 20, None) == router.BACKOFF_CAP
    assert router.cooldown_seconds("login", 1, 5) == 3600
    h = router.apply_report(state, "codex/a/default", "ok", None, "", 42.0, now)
    assert h.failures == 0 and not h.cooling_until and h.used_percent == 42.0
    h = router.apply_report(state, "agy/a/gemini", "ok", None, "", 98.0, now)
    assert h.cooling_until and "98%" in h.reason  # nearly out: rest for a while
    order = router.order_candidates(["claude/a/standard", "codex/a/default", "agy/a/gemini", "claude/a/fable"], state.routes, now)
    assert order == ["claude/a/fable", "codex/a/default"]  # claude standard cooling, agy resting; least used first
    assert runs.scopes_overlap(["docs/evidence/x/"], ["docs/evidence/x/sub/"]) and not runs.scopes_overlap(["docs/a/"], ["docs/b/"])
    assert runs.scopes_overlap(["src/main.py"], ["src/main.py"]) and not runs.scopes_overlap([], ["src/"])


def test_app_merged_with_repo_pac_yaml():
    app = config.load_app(Path(__file__).parent / "fixtures/example-app.yaml")
    merged = app.merged({"version": 1, "plan_root": "evidence", "review_rounds": 2,
                         "dispositions": ["GO", "NO_GO"], "ci": {"required_status": "ci/x"}})
    assert merged.plan_root == "evidence" and merged.review_rounds == 2 and merged.dispositions == ("GO", "NO_GO")
    assert merged.ci_status == "ci/x" and merged.mirror == app.mirror and merged.agents == app.agents
    with pytest.raises(ValueError):
        app.merged({"version": 2})


def test_claim_run_dir_refuses_another_workflows_directory(tmp_path):
    from pac import activities

    base = tmp_path / "01a1b633-b947"
    activities.claim_run_dir(base, "pac/app/EX-1")
    activities.claim_run_dir(base, "pac/app/EX-1")  # a retried activity of the same run passes
    with pytest.raises(RuntimeError, match="belongs to pac/app/EX-1"):
        activities.claim_run_dir(base, "pac/app/EX-2")
    assert (base / "workflow").read_text().strip() == "pac/app/EX-1"


def test_prompts_describe_the_coordinators_commit_handoff():
    """Both roles are told that the coordinator commits each attempt on the run's branch
    before review, so a report without a commit id is not an identity finding."""
    kw = dict(work_item="EX-1", base_commit="a" * 40, objective="Do it", item_spec="", criteria=[(1, "x")],
              scope=["docs/p/"], instructions=[], dispositions=("GO", "CHANGES_REQUESTED"), verify=[],
              branch="pac/ex-1/01a1b637-9bef")
    implementer = prompts.render(role="implementer", **kw)
    assert "Do not commit." in implementer and "on branch `pac/ex-1/01a1b637-9bef`" in implementer
    assert "submission commit is the coordinator's commit" in implementer
    reviewer = prompts.render(role="reviewer", **kw)
    assert f"git diff {'a' * 12}..HEAD" in reviewer and "the working tree is clean" in reviewer
    assert "not a finding" in reviewer
    revise = prompts.render(role="implementer", findings="P1 fix it", **kw)
    assert "committed on branch `pac/ex-1/01a1b637-9bef`" in revise and "uncommitted" not in revise


def test_ui_summaries_read_plainly():
    from pac import summary

    assert summary.describe_stage("implement") == "implementer carrying out the Next step"
    assert summary.describe_stage("revise-2") == "implementer revising after review 2"
    assert summary.describe_stage("review-1") == "reviewer judging the change, review 1"
    assert summary.describe_stage("ci") == "waiting for CI on the pull request"
    assert summary.agent_label("claude", "claude-opus-5-5", "claude/a/standard") == "claude claude-opus-5-5 via claude/a/standard"
    assert summary.item_label("EX-142", "EX-142 OPTIONS-SIGNALS-1 — truthful inputs") == "EX-142 — OPTIONS-SIGNALS-1 — truthful inputs"
    m = summary.memo("EX-1 — S", "waiting for CI on the pull request", "", round=2, branch="pac/ex-1/x", ci="")
    assert m == {"item": "EX-1 — S", "doing": "waiting for CI on the pull request", "agent": "coordinator",
                 "round": 2, "branch": "pac/ex-1/x"}
    meta = summary.start_metadata("EX-1", "S", "Plan only. " + "x" * 600, ["claude/a/standard:claude-opus-5-5"], [], "the owner")
    assert meta["static_summary"] == "EX-1 — S" and meta["memo"]["started_by"] == "the owner"
    assert "Plan only. xxx" in meta["static_details"] and "..." in meta["static_details"]
    text = summary.details("EX-1 — S", "waiting for CI on the pull request", "", 1, 3, "pac/ex-1/x", "http://pr/9", "pending")
    assert "- Round: 1 of 3" in text and "CI pending" in text and "coordinator step" in text


def test_a_merged_pull_request_closes_the_item_and_flags_freed_dependents(monkeypatch):
    from types import SimpleNamespace
    from pac import activities, closing

    items = {
        97: {"wp_id": 97, "work_item": "EX-136", "readiness": "REVIEW_READY", "status": "In review",
             "repository": "example-app", "decision_needed": False},
        13: {"wp_id": 13, "work_item": "EX-13", "readiness": "REVIEW_READY", "status": "In review",
             "repository": "example-app", "decision_needed": False},
        50: {"wp_id": 50, "work_item": "EX-050", "readiness": "REVIEW_READY", "status": "In review",
             "repository": "example-app", "decision_needed": False},
        120: {"wp_id": 120, "work_item": "EX-120", "readiness": "BLOCKED_DEP", "status": "Blocked",
              "repository": "example-app", "decision_needed": False},
        121: {"wp_id": 121, "work_item": "EX-121", "readiness": "BLOCKED_DEP", "status": "Blocked",
              "repository": "example-app", "decision_needed": False},
    }
    writes, comments = [], []

    class FakeTracker:
        def in_status(self, status):
            assert status == "In review"
            return [items[97], items[13], items[50]]
        def item(self, wp):
            return items[wp]
        def update(self, wp, values=None, status=None, notify=True):
            writes.append((wp, values, status))
        def comment(self, wp, text):
            comments.append((wp, text))
        def dependents(self, wp):
            return [120, 121] if wp == 97 else []
        def blockers(self, wp):
            return {120: [97], 121: [97, 99]}[wp]
        def is_closed(self, wp):
            return wp == 97

    pulls = [
        {"number": 21, "url": "u/21", "head": "pac/ex-136/01a1b66f-2e51", "state": "closed", "merged": True,
         "merged_at": "2026-11-08T03:00:00Z", "merge_commit": "abcdef1234567890", "merged_by": "team",
         "created_at": "2026-11-07T17:07:00Z"},
        {"number": 5, "url": "u/5", "head": "pac/ex-136/00000000-0000", "state": "open", "merged": False,
         "merged_at": "", "merge_commit": "", "merged_by": "", "created_at": "2026-11-01T00:00:00Z"},
        {"number": 30, "url": "u/30", "head": "pac/ex-13/01a1b738-95d2", "state": "open", "merged": False,
         "merged_at": "", "merge_commit": "", "merged_by": "", "created_at": "2026-11-07T20:00:00Z"},
        {"number": 31, "url": "u/31", "head": "pac/ex-050/01a1b738-0000", "state": "closed", "merged": False,
         "merged_at": "", "merge_commit": "", "merged_by": "", "created_at": "2026-11-07T20:00:00Z"},
    ]

    class FakeForge:
        def __init__(self, *a):
            pass
        def pulls(self, state="all"):
            return pulls

    app = SimpleNamespace(name="example-app", forge_api="x", forge_owner="o", forge_repo="r", branch_prefix="pac/")
    monkeypatch.setattr(activities, "tracker", lambda: FakeTracker())
    monkeypatch.setattr(activities.pac_forge, "Forge", FakeForge)
    monkeypatch.setattr(activities, "CONFIG", SimpleNamespace(apps={"example-app": app}, publisher_credentials="c"))

    # The newest pull request of the item's own branches decides; EX-13's prefix must not match EX-136.
    assert closing.latest_pull(pulls, "pac/ex-136/")["number"] == 21
    assert closing.latest_pull(pulls, "pac/ex-13/")["number"] == 30

    out = activities.close_merged({})
    assert out["done"] == [{"item": "EX-136", "pull": 21}]
    assert out["waiting"] == [{"item": "EX-13", "pull": 30}]
    assert out["flagged"] == [{"item": "EX-050", "pull": 31}]
    assert out["unblocked"] == [{"item": "EX-120", "after": "EX-136"}]      # EX-121 still waits for 99
    assert (97, {tracker.RUN_FIELD: False, tracker.DECISION_FIELD: False}, "Done") in writes
    assert (120, {tracker.DECISION_FIELD: True}, None) in writes
    assert (50, {tracker.DECISION_FIELD: True}, None) in writes
    assert not any(wp == 121 for wp, _, _ in writes)
    done_text = next(t for wp, t in comments if wp == 97)
    assert "u/21" in done_text and "by team" in done_text and "abcdef1234" in done_text and "Done" in done_text
    assert any(wp == 120 and "EX-136 is Done" in t for wp, t in comments)
    assert any(wp == 50 and "closed without being merged" in t for wp, t in comments)


def test_router_wait_seconds_names_the_first_route_to_open():
    from datetime import datetime, timedelta, timezone
    from pac import router
    now = datetime(2026, 11, 8, 17, 0, tzinfo=timezone.utc)
    health = {
        "claude/a": router.RouteHealth(cooling_until=(now + timedelta(minutes=40)).isoformat()),
        "agy/a": router.RouteHealth(cooling_until=(now + timedelta(minutes=10)).isoformat()),
        "codex/a": router.RouteHealth(),
    }
    assert router.wait_seconds(["claude/a", "agy/a"], health, now) == 10 * 60 + 1
    assert router.wait_seconds(["codex/a"], health, now) is None
    assert router.wait_seconds(["claude/a", "unknown"], health, now) == 40 * 60 + 1


def test_an_error_rests_the_route_briefly_and_a_success_reopens_it():
    from datetime import datetime, timezone
    from pac import router
    now = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    st = router.RouterState()
    h = router.apply_report(st, "claude/a/standard", "error", None, "timed out", None, now)
    assert h.cooling_until == "2026-11-09T12:15:00+00:00" and h.failures == 0
    h = router.apply_report(st, "claude/a/standard", "ok", None, "", None, now)
    assert h.cooling_until == ""


def test_overview_names_cooling_routes_and_logins_needed():
    from datetime import datetime, timezone
    from pac import router
    now = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    st = router.RouterState()
    router.apply_report(st, "codex/a/default", "ok", None, "", 40.0, now)
    router.apply_report(st, "claude/a/standard", "login", None, "not logged in", None, now)
    router.apply_report(st, "agy/a/gemini", "quota", 3600, "limit", None, now)
    view = router.overview(st, now)
    assert view["needs_login"] == ["claude/a/standard"]
    assert view["cooling"] == ["agy/a/gemini", "claude/a/standard"]
    assert view["routes"]["codex/a/default"].startswith("open; last ok") and "40% of window" in view["routes"]["codex/a/default"]
    assert "LOGIN NEEDED" in router.details(view)


def test_a_pm_reset_in_the_final_reply_is_read_whole():
    from datetime import datetime, timezone
    from pac import agent
    reply = "You've hit your 5-hour limit · resets 7:30pm (UTC)"
    now = datetime(2026, 11, 9, 16, 15, tzinfo=timezone.utc)
    assert agent.reset_seconds(reply, now) == 3 * 3600 + 15 * 60
    stdout = '{"is_error":true,"api_error_status":429,"api_error":"usage_limit_reached","result":"' + reply + '"}'
    assert agent.quota_reset("quota", reply, stdout, "") is not None
    assert agent.readable_detail("quota", '},"safety_stops":0,"is_error":true', reply) == reply
    assert agent.readable_detail("error", "exit 1: boom", reply) == "exit 1: boom"


def test_an_attempt_over_its_scratch_budget_or_the_disk_floor_is_stopped(tmp_path):
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "big").write_bytes(b"x" * 300_000)
    budget = agent.Budget(scratch=[str(tmp_path / "scratch")], max_bytes=100_000, floor_path=str(tmp_path),
                          floor_bytes=0, marker="t", every=300)
    why, at = agent.over_budget(budget, last_du=0.0, now=1000.0)
    assert "over its" in why and at == 1000.0
    assert agent.over_budget(budget, last_du=900.0, now=1000.0) == ("", 900.0)  # du only every 300 s
    floor = agent.Budget(scratch=[], max_bytes=1, floor_path=str(tmp_path), floor_bytes=2**62, marker="t")
    assert "below the" in agent.over_budget(floor, 0.0, 0.0)[0]


def test_processes_an_attempt_left_running_are_ended(tmp_path):
    import os
    import subprocess
    import time

    marker = f"test/{os.getpid()}/{time.time()}"
    child = subprocess.Popen(["sleep", "300"], env={**os.environ, "PAC_ATTEMPT": marker}, start_new_session=True)
    try:
        assert child.pid in agent.marked_pids(marker)
        assert agent.kill_marked(marker) == 0
        assert child.wait(timeout=10) != 0
    finally:
        if child.poll() is None:
            child.kill()


def test_prompts_scope_the_tests_and_the_scratch():
    text = prompts.render(role="implementer", work_item="EX-1", base_commit="a" * 40, objective="x", item_spec="s",
                          criteria=[], scope=["src/"], instructions=[], dispositions=(), verify=[],
                          findings="", prior_review="", checks_run="", context_map="", scout_tool_calls=40)
    assert "Never run the repository's whole test suite" in text and "$TMPDIR" in text



def test_routes_environment_is_a_schema_of_non_secret_settings(tmp_path):
    """routes.yaml `environment` goes into every run's Temporal history (runs.build_run_params). It
    takes only the settings in config.ENVIRONMENT_SCHEMA, each a path, paths, a flag or a locale;
    the values the deployer renders (ansible/roles/pac/templates/routes.yaml.j2) pass."""
    import yaml

    data = yaml.safe_load((Path(__file__).parent / "fixtures" / "routes.yaml").read_text())
    path = tmp_path / "routes.yaml"
    rendered = {"HOME": "/home/agent", "PATH": "/opt/pac-cli/bin:/usr/local/bin:/usr/bin:/bin",
                "CODEX_HOME": "/home/agent/.codex", "CLAUDE_CONFIG_DIR": "/home/agent/.claude",
                "DISABLE_AUTOUPDATER": "1", "LANG": "C.UTF-8", "TMPDIR": "/var/lib/pac/tmp",
                "CLAUDE_CODE_TMPDIR": "/var/lib/pac/tmp"}
    path.write_text(yaml.safe_dump({**data, "environment": rendered}))
    assert config.load_routes(path).environment == rendered
    for key, value, msg in [
        ("ANTHROPIC_API_KEY", "x", "not a known setting"),       # not in the schema, whatever its value
        ("CLAUDE_CODE_OAUTH_TOKEN", "x", "not a known setting"),
        ("PIP_INDEX_URL", "https://mirror/simple", "not a known setting"),
        ("HOME", "relative/home", "must be a path"),
        ("HOME", "/home/../etc", "must be a path"),
        ("PATH", "/usr/bin:$(curl x)", "must be a paths"),
        ("PATH", "/opt/x/..:/usr/bin", "must be a paths"),
        ("DISABLE_AUTOUPDATER", "yes", "must be a flag"),
        ("LANG", "C.UTF-8; rm", "must be a locale"),
        ("TMPDIR", "/tmp/sk-ant-oat01-dummy", "must be a path"),  # shaped like a token: refused anyway
    ]:
        path.write_text(yaml.safe_dump({**data, "environment": {**rendered, key: value}}))
        with pytest.raises(ValueError, match=msg):
            config.load_routes(path)


def test_credentials_are_references_resolved_by_the_launcher(tmp_path):
    """A login's credential is configured as a reference, never a value: the Podman secret named
    after that login, the variable it becomes, and the apps whose attempts may receive it. Only
    attempt and login containers get one, only for a listed app; checks never. References stay
    on the launcher's host: a run's parameters (Temporal history) don't carry them."""
    import dataclasses

    import yaml

    from pac import runs, sandbox

    fixture = (Path(__file__).parent / "fixtures" / "routes.yaml").read_text()
    data = yaml.safe_load(fixture)
    ref = {"secret": "pac-account-claude-a", "env": "CLAUDE_CODE_OAUTH_TOKEN", "apps": ["app"]}
    data["routes"]["claude/a"]["credentials"] = [ref]
    path = tmp_path / "routes.yaml"
    path.write_text(yaml.safe_dump(data))
    routes = config.load_routes(path)
    expected = (config.CredentialRef("pac-account-claude-a", "CLAUDE_CODE_OAUTH_TOKEN", ("app",)),)
    assert routes.credentials == {"claude/a": expected}
    assert routes.credentials_for("claude/a/standard", "app", "attempt") == expected
    assert routes.credentials_for("claude/a/fable", "app", "login") == expected
    assert routes.credentials_for("codex/a/default", "app", "attempt") == ()  # no credential configured
    for args, why in [(("claude/a/standard", "app", "check"), "never receives"),
                      (("claude/a/standard", "other-app", "attempt"), "may not receive pac-account-claude-a"),
                      (("claude/b/standard", "app", "attempt"), "unknown route")]:
        with pytest.raises(PermissionError, match=why):
            routes.credentials_for(*args)
    assert sandbox.Sandbox.secret_args(expected) == [
        "--secret", "pac-account-claude-a,type=env,target=CLAUDE_CODE_OAUTH_TOKEN"]
    app = config.App(name="app", mirror="/m", remote="http://g/a.git", forge_api="http://g/api/v1", forge_owner="o",
                     forge_repo="a", agents={"implementer": ["claude:claude-opus-5-5"], "reviewer": ["codex:gpt-6-luna"]})
    params = runs.build_run_params(routes, app, 1, by_hand=True)
    assert "pac-account" not in json.dumps(dataclasses.asdict(params))
    for login, item, msg in [
        ("claude/a", {**ref, "env": "ANTHROPIC_API_KEY"}, "no credential as ANTHROPIC_API_KEY"),
        ("codex/a", {**ref, "secret": "pac-account-codex-a", "env": "OPENAI_API_KEY"}, "no credential as OPENAI_API_KEY"),
        ("agy/a", {**ref, "secret": "pac-account-agy-a", "env": "GEMINI_API_KEY"}, "no credential as GEMINI_API_KEY"),
        ("claude/a", {**ref, "value": "x"}, "never a value"),
        ("claude/a", {"secret": ref["secret"], "env": ref["env"]}, "never a value"),           # apps missing
        ("claude/a", {**ref, "apps": "app"}, "list of app names"),
        ("claude/a", {**ref, "secret": "pac-account-claude-b"}, "not this login's"),          # another login's
        ("claude/a", {**ref, "secret": "pac-gitea_publisher_credentials"}, "not this login's"),  # any other secret
    ]:
        bad = yaml.safe_load(fixture)
        bad["routes"][login]["credentials"] = [item]
        path.write_text(yaml.safe_dump(bad))
        with pytest.raises(ValueError, match=msg):
            config.load_routes(path)
    # Names that normalisation would have collapsed together are refused instead.
    for account in ("team--a", "Team-A", "-ab", "a_b", "a.b"):
        bad = yaml.safe_load(fixture)
        bad["routes"][f"claude/{account}"] = {"cli": "claude", "pools": {"p": {"models": ["claude-opus-5-5"]}},
                                              "credentials": [{**ref, "secret": f"pac-account-claude-{account}"}]}
        path.write_text(yaml.safe_dump(bad))
        with pytest.raises(ValueError, match="lower-case letters"):
            config.load_routes(path)
    # An entry whose `cli:` differs from its key is stored as the pools see it, and found.
    aliased = yaml.safe_load(fixture)
    aliased["routes"]["alias/work"] = {"cli": "claude", "pools": {"p": {"models": ["claude-opus-5-5"]}},
                                       "credentials": [{**ref, "secret": "pac-account-claude-work", "apps": ["app3"]}]}
    path.write_text(yaml.safe_dump(aliased))
    routes = config.load_routes(path)
    assert [r.secret for r in routes.credentials_for("alias/work/p", "app3", "attempt")] == ["pac-account-claude-work"]
    with pytest.raises(PermissionError):
        routes.credentials_for("alias/work/p", "app", "attempt")
    # Two entries for the same login (claude/work and alias/work with cli: claude) are refused.
    aliased["routes"]["claude/work"] = {"cli": "claude", "pools": {"q": {"models": ["claude-opus-5-5"]}},
                                        "credentials": [{**ref, "secret": "pac-account-claude-work"}]}
    path.write_text(yaml.safe_dump(aliased))
    with pytest.raises(ValueError, match="configured twice"):
        config.load_routes(path)


def test_the_control_worker_syncs_the_route_inventory_at_every_start(monkeypatch):
    """A router that kept its inventory from the last deploy still learns a route added since."""
    import asyncio

    from pac import activities, worker

    state = {"inventory": {"codex/a/default": {}}}     # the previous deploy's routes

    class Handle:
        async def query(self, name):
            return state

    class Client:
        def get_workflow_handle(self, wid):
            return Handle()

    synced = []

    async def fake_sync(client, routes):
        synced.append(routes)
        return {"routes": 2, "historical": []}

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(activities, "sync_router_inventory", fake_sync)
    monkeypatch.setattr(worker.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker._sync_inventory(Client(), "routes"))
    assert synced == ["routes"]          # once at start, not again while the inventory is present

    state["inventory"] = None             # a recreated router: synced again
    sleeps.clear()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker._sync_inventory(Client(), "routes"))
    assert synced == ["routes", "routes", "routes", "routes"]
