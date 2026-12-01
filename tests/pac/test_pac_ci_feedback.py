"""CI feedback: log parsing, classification, the failure packet and one reconcile pass end to
end with a fake forge, tracker and Tekton (no network)."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import ci_feedback as cf  # noqa: E402
from pac import tracker  # noqa: E402

DASH = "http://ci.example:9097"


def run(activities, args, busy=()):
    """One reconcile pass with `busy` as the items running workflows hold."""
    async def go():
        async def fake_busy():
            return set(busy)
        orig = activities._busy_items
        activities._busy_items = fake_busy
        try:
            return await activities.ci_reconcile(args)
        finally:
            activities._busy_items = orig
    return asyncio.run(go())
HEAD = "a" * 40

VERDICT_LOG = """\x1b[1mmerge: {'passed': 20000, 'failed': 900, 'error': 3, 'skipped': 40} (collected 20943)\x1b[0m
base:  {'passed': 20010, 'failed': 890, 'error': 3, 'skipped': 40} (collected 20943)
already failing on the base (not blocking): 879
fixed by this pull request: 2

FLAKY (failed, then passed on the rerun): 1
  tests/test_x.py::test_flaky

NEW FAILURES: 42
  tests/test_a.py::test_one
  tests/test_b.py::test_two[p1]
  ... and 40 more (ci/reports/verdict.json)

FAIL: 42 test(s) newly failing. Logs: ci/reports/repo.log, rerun.log
"""

REFUSED_LOG = """DID NOT COMPLETE: the test runs cannot be judged.
  - merge: pytest exited 255 (the process died)
  - merge: 812 results, fewer than CI_MIN_TESTS (1000)
"""

LINT_LOG = """src/a.py: 3 -> 5 violations
src/b.py: 2 -> 2 violations

New lint violations (2 lines in rules that grew):
  src/a.py:10:1 F401 `os` imported but unused [F401 0 -> 1]
  src/a.py:22:5 E711 comparison to None [E711 3 -> 4]
"""


def test_the_verdict_log_gives_ids_and_the_base_comparison():
    v = cf.parse_verdict(VERDICT_LOG)
    assert v["new_failures"] == ["tests/test_a.py::test_one", "tests/test_b.py::test_two[p1]"]
    assert v["new_failures_total"] == 42 and v["flaky"] == ["tests/test_x.py::test_flaky"]
    assert v["already_failing_on_base"] == 879 and v["fixed"] == 2
    assert v["merge"].startswith("{'passed': 20000") and "collected 20943" in v["base"]
    refused = cf.parse_verdict(REFUSED_LOG)
    assert refused["new_failures"] == [] and len(refused["did_not_complete"]) == 2


def test_the_lint_log_gives_the_new_violations():
    lint = cf.parse_lint(LINT_LOG)
    assert lint["files"] == ["src/a.py"]
    assert lint["violations"][0].startswith("src/a.py:10:1 F401")


def test_only_runs_under_the_configured_dashboard_are_followed():
    assert cf.run_of(f"{DASH}/#/namespaces/ci/pipelineruns/example-app-pr82-3fc1b2c2b0-r3", DASH) == \
        ("ci", "example-app-pr82-3fc1b2c2b0-r3")
    assert cf.run_of("http://evil.example/#/namespaces/ci/pipelineruns/x", DASH) is None
    assert cf.run_of(f"{DASH}.evil.example/#/namespaces/ci/pipelineruns/x", DASH) is None
    assert cf.run_of(f"{DASH}/#/namespaces/ci/pipelineruns/x", "") is None


def test_sanitize_drops_credentials_and_colour_and_keeps_the_tail():
    text = cf.sanitize("\x1b[31mgit clone http://ci:s3cret@gitea/x\nAuthorization: token abc123\nTOKEN=zzz\nend")
    assert "s3cret" not in text and "abc123" not in text and "zzz" not in text and "\x1b" not in text
    assert text.endswith("end")
    long = cf.sanitize("x" * 10000 + "VERDICT", limit=100)
    assert long.endswith("VERDICT") and long.startswith("[... earlier output cut ...]")


def packet(failed=(), tests=None, lint=None, missing=(), retried="", no_code="", retries=()):
    return {"failed_tasks": list(failed), "tests": tests, "lint": lint, "missing": list(missing),
            "retries": list(retries), "_retried_reason": retried, "_no_code_ran": no_code}


def test_classification_separates_repairable_from_inconclusive():
    tests = cf.parse_verdict(VERDICT_LOG)
    assert cf.classify(packet(["test-verdict"], tests=tests))[0] == cf.REGRESSION
    assert cf.classify(packet(["lint"], lint=cf.parse_lint(LINT_LOG)))[0] == cf.REGRESSION
    # A failed build next to the test failures is not explained by them.
    assert cf.classify(packet(["test-verdict", "build-images"], tests=tests))[0] == cf.INCONCLUSIVE
    # Evidence gone: diagnose, never repair.
    assert cf.classify(packet(["test-verdict"], missing=["log of test-verdict (pod deleted)"]))[0] == cf.INCONCLUSIVE
    assert cf.classify(packet(missing=["pipeline run x (pruned)"]))[0] == cf.INCONCLUSIVE
    # CI retries an infrastructure failure once on its own: wait for it.
    dead = "tests-merge: the test step died (exit 255)"
    assert cf.classify(packet(["tests-merge"], retried=dead))[0] == cf.PENDING
    # After that retry an exit 255 is still not proof of infrastructure.
    retry = [{"name": "r-r2", "trigger": "infra-retry", "reason": "Failed"}]
    assert cf.classify(packet(["tests-merge"], retried=dead, retries=retry))[0] == cf.INCONCLUSIVE
    assert cf.classify(packet(["tests-merge"], retried=dead), waited_minutes=500)[0] == cf.INCONCLUSIVE
    # No code ran at all, twice: infrastructure.
    pulled = "test-env: TaskRunImagePullFailed"
    assert cf.classify(packet(["test-env"], retried=pulled, no_code=pulled, retries=retry))[0] == cf.INFRASTRUCTURE
    assert "merge cleanly" in cf.classify(packet(["checkout"]))[1]


def test_shared_failures_are_found_across_open_pull_requests():
    ctx = {"environment": {"test_env_image": "img@1", "baseline_key": "k"}, "tested": {"base_sha": "b"}}
    mine = {"tests": {"new_failures": ["t::a", "t::b"]}, **ctx}
    others = [(90, {"tests": {"new_failures": ["t::a", "t::z"]}, **ctx}), (91, {"tests": {"new_failures": ["t::b"]}, **ctx})]
    assert cf.shared_with(mine, others) == {"t::a": [90], "t::b": [91]}


def test_item_changes_never_touch_a_running_item_or_the_owners_flag():
    review = {"status": "In review", "readiness": "REVIEW_READY", "decision_needed": False}
    assert cf.item_changes(review, cf.REGRESSION, True) == {"decision": True, "readiness": "LOCAL_READY"}
    assert cf.item_changes({**review, "status": "In progress"}, cf.REGRESSION, True) == {}
    waiting = {"status": "New", "readiness": "LOCAL_READY", "decision_needed": False}
    assert cf.item_changes(waiting, cf.PASSED, True) == {"readiness": "REVIEW_READY"}
    assert cf.item_changes(waiting, cf.PASSED, False) == {}
    owner_flag = {**waiting, "decision_needed": True}
    assert cf.item_changes(owner_flag, cf.PASSED, True) == {}  # the owner's flag stays, no promotion
    assert cf.item_changes(owner_flag, cf.PASSED, True, flagged_by_ci=True) == {"decision": False,
                                                                                  "readiness": "REVIEW_READY"}


def test_adoption_reads_only_pac_branches():
    assert cf.adoptable("pac/ex-136/019a8c1f-2e51", "pac/") == ("EX-136", "019a8c1f-2e51")
    assert cf.adoptable("feature/x", "pac/") is None and cf.adoptable("pac/ex-1", "pac/") is None
    assert cf.criteria_all_met("**3 of 3 met** (latest review verdict per criterion)")
    assert not cf.criteria_all_met("**2 of 3 met**") and not cf.criteria_all_met("")


# ---- one reconcile pass end to end ------------------------------------------------------------
INCORPORATED: set = set()
OWN = {HEAD: "EX-200: implement by claude/a/standard (pac run 019a0000-0001)"}


def taskrun(task, status="True", reason="Succeeded", exits=(0,), results=None, pod=None, steps=("main",)):
    return {"metadata": {"name": f"run-{task}", "labels": {"tekton.dev/pipelineTask": task}},
            "status": {"conditions": [{"type": "Succeeded", "status": status, "reason": reason}],
                       "podName": pod or f"run-{task}-pod",
                       "steps": [{"name": s, "container": f"step-{s}", "terminated": {"exitCode": e}}
                                 for s, e in zip(steps, exits, strict=True)],
                       "results": [{"name": k, "value": v} for k, v in (results or {}).items()]}}


class FakeTekton:
    runs = {}
    logs = {}

    def __init__(self, dashboard, ns):
        assert dashboard == DASH and ns == "ci"
        self.ns = ns

    def pipeline_run(self, name):
        return self.runs.get(name, {}).get("run")

    def task_runs(self, name):
        return self.runs.get(name, {}).get("tasks", [])

    def runs_for(self, labels):
        return [v["run"] for v in self.runs.values()]

    def log(self, pod, container):
        return self.logs.get((pod, container))


def add_run(name, failed_verdict=True):
    FakeTekton.runs[name] = {
        "run": {"metadata": {"name": name, "labels": {"pac-ci.dev/trigger": "poller"}},
                "spec": {"params": [{"name": "head-sha", "value": HEAD}, {"name": "base-ref", "value": "main"}]},
                "status": {"conditions": [{"type": "Succeeded", "status": "False", "reason": "Failed"}]}},
        "tasks": [
            taskrun("checkout", results={"base-sha": "b" * 40, "merge-sha": "c" * 40}),
            taskrun("test-env", results={"image": "reg/test-env@sha256:123", "tag": "env-1"}),
            taskrun("baseline", results={"hit": "true", "key": "k1"}),
            taskrun("test-verdict", status="False", reason="Failed", exits=(1,), steps=("verdict",),
                    pod=f"{name}-verdict-pod") if failed_verdict else taskrun("test-verdict"),
        ]}
    FakeTekton.logs[(f"{name}-verdict-pod", "step-verdict")] = VERDICT_LOG


def test_a_reconcile_pass_reports_a_failure_once_and_promotes_after_a_green_rerun(monkeypatch, tmp_path):
    from pac import activities

    item = {"wp_id": 7, "work_item": "EX-200", "status": "In review", "readiness": "REVIEW_READY",
            "decision_needed": False, "criteria_status": "**2 of 2 met**", "run": False}
    writes, comments, attachments, closed = [], [], [], []

    class FakeTracker:
        def find(self, work_item):
            return dict(item) if work_item == "EX-200" else None
        def item(self, wp):
            return dict(item)
        def update(self, wp, values=None, status=None, notify=True):
            writes.append((wp, values, status))
            for k, v in (values or {}).items():
                key = {tracker.READINESS_FIELD: "readiness", tracker.DECISION_FIELD: "decision_needed"}.get(k)
                if key:
                    item[key] = v
            if status:
                item["status"] = status
        def comment(self, wp, text):
            comments.append(text)
        def attach(self, wp, name, data, content_type="text/plain"):
            attachments.append((name, json.loads(data)))

    pr = {"number": 82, "url": "http://gitea/pulls/82", "head": "pac/ex-200/019a0000-0001", "head_sha": HEAD,
          "base": "main", "state": "open", "merged": False, "created_at": "2026-11-09T08:00:00Z"}
    statuses = {"now": {"state": "failure", "description": "Failed: tests", "id": 5, "context": "tekton-ci/example-app",
                        "target_url": f"{DASH}/#/namespaces/ci/pipelineruns/run1", "updated_at": ""}}

    class FakeForge:
        def __init__(self, *a):
            pass
        def pulls(self, state="all"):
            return [pr, {**pr, "number": 83, "head": "someone/else"}]
        def pull(self, number):
            return pr
        def status_detail(self, sha, context):
            return statuses["now"]
        def close_pull(self, number, comment):
            closed.append(number)

    FakeTekton.runs, FakeTekton.logs = {}, {}
    add_run("run1")
    app = SimpleNamespace(name="example-app", forge_api="x", forge_owner="o", forge_repo="r", branch_prefix="pac/",
                          ci_label_prefix="pac-ci.dev/", ci_status="tekton-ci/example-app", ci_dashboard=DASH, mirror=str(tmp_path / "mirror"),
                          base_branch="main")
    monkeypatch.setattr(activities.pac_forge, "contained", lambda mirror, sha, base: sha in INCORPORATED)
    monkeypatch.setattr(activities.pac_forge, "commit_message", lambda mirror, sha: OWN.get(sha, ""))
    monkeypatch.setattr(activities, "tracker", lambda: FakeTracker())
    monkeypatch.setattr(activities.pac_forge, "Forge", FakeForge)
    monkeypatch.setattr(activities.ci_feedback, "Tekton", FakeTekton)
    monkeypatch.setattr(activities, "CONFIG", SimpleNamespace(
        apps={"example-app": app}, publisher_credentials="c", routes=SimpleNamespace(state_dir=str(tmp_path))))

    out = run(activities, {})
    assert out["adopted"] == [{"item": "EX-200", "pull": 82}]
    assert out["reported"][0]["class"] == cf.REGRESSION and out["reported"][0]["settled"]
    # The item left review, is flagged, and its tick is off; one comment with the evidence.
    assert item["readiness"] == "LOCAL_READY" and item["status"] == "New" and item["decision_needed"]
    assert len(comments) == 1 and "tests/test_a.py::test_one" in comments[0] and "**regression**" in comments[0]
    assert "`cccccccccccc`" in comments[0] and "Already failing on the base (not this change): 879" in comments[0]
    name, attached = attachments[0]
    assert name == "ci-run1.json" and attached["tested"]["base_sha"] == "b" * 40
    assert attached["environment"]["test_env_image"] == "reg/test-env@sha256:123"
    assert attached["tests"]["new_failures_total"] == 42 and attached["class"] == cf.REGRESSION
    packet_file = tmp_path / "ci-evidence" / "example-app" / "pr-82" / "run1.json"
    assert packet_file.is_file()

    # The same execution is not reported twice.
    run(activities, {})
    assert len(comments) == 1 and len(attachments) == 1

    # CI reruns the same head and it passes: a new execution, the incident resolves, and the
    # flag CI feedback set is cleared and the item goes to review (every criterion was met).
    statuses["now"] = {**statuses["now"], "state": "success", "id": 9, "description": "All checks passed",
                       "target_url": f"{DASH}/#/namespaces/ci/pipelineruns/run1-r2"}
    out = run(activities, {})
    assert out["promoted"] == [{"item": "EX-200", "pull": 82}]
    assert item["readiness"] == "REVIEW_READY" and item["status"] == "In review" and not item["decision_needed"]
    assert "resolved" in comments[1] and "REVIEW_READY" in comments[2]
    rec = cf.Store(str(tmp_path)).get("example-app", 82)
    assert rec["incidents"][0]["resolved_at"] and rec["ci"]["class"] == cf.PASSED and not rec["flagged"]

    # Merged: the submission ends and is no longer watched.
    pr.update(state="closed", merged=True)
    out = run(activities, {})
    assert out["ended"] == [{"pull": 82, "state": "merged"}] and cf.Store(str(tmp_path)).all() == []


def test_a_result_seen_while_a_run_holds_the_item_is_applied_after_it(monkeypatch, tmp_path):
    from pac import activities

    item = {"wp_id": 7, "work_item": "EX-200", "status": "In progress", "readiness": "LOCAL_READY",
            "decision_needed": False}
    writes = []

    class FakeTracker:
        def item(self, wp):
            return dict(item)
        def update(self, wp, values=None, status=None, notify=True):
            writes.append((values, status))
        def comment(self, wp, text):
            pass

    pr = {"number": 82, "url": "u", "head": "pac/ex-200/019a0000-0001", "head_sha": HEAD, "state": "open",
          "merged": False}

    class FakeForge:
        def __init__(self, *a):
            pass
        def pull(self, number):
            return pr
        def status_detail(self, sha, context):
            return {"state": "success", "id": 3, "target_url": f"{DASH}/#/namespaces/ci/pipelineruns/run9",
                    "description": "", "context": context}

    app = SimpleNamespace(name="example-app", forge_api="x", forge_owner="o", forge_repo="r", branch_prefix="pac/",
                          ci_label_prefix="pac-ci.dev/", ci_status="tekton-ci/example-app", ci_dashboard=DASH, mirror=str(tmp_path / "mirror"),
                          base_branch="main")
    monkeypatch.setattr(activities.pac_forge, "contained", lambda mirror, sha, base: sha in INCORPORATED)
    monkeypatch.setattr(activities.pac_forge, "commit_message", lambda mirror, sha: OWN.get(sha, ""))
    monkeypatch.setattr(activities, "tracker", lambda: FakeTracker())
    monkeypatch.setattr(activities.pac_forge, "Forge", FakeForge)
    monkeypatch.setattr(activities, "CONFIG", SimpleNamespace(
        apps={"example-app": app}, publisher_credentials="c", routes=SimpleNamespace(state_dir=str(tmp_path))))
    cf.Store(str(tmp_path)).register({"repository": "example-app", "work_item": "EX-200", "wp_id": 7, "pull": 82,
                                      "url": "u", "head_sha": HEAD, "accepted_sha": HEAD, "criteria_met": True})

    run(activities, {"repository": "example-app", "pull": 82})
    assert writes == []  # the tracker says In progress
    item["status"] = "Blocked"  # a run parked for a decision: Temporal still holds the item
    run(activities, {"repository": "example-app", "pull": 82}, busy={7})
    assert writes == []
    run(activities, {"repository": "example-app", "pull": 82})
    assert writes == [({tracker.READINESS_FIELD: "REVIEW_READY"}, "In review")]


def setup_world(monkeypatch, tmp_path, pulls, statuses, item_over=None):
    """A fake forge with several pull requests, a tracker with item 7, no CI run records."""
    from pac import activities

    item = {"wp_id": 7, "work_item": "EX-200", "status": "New", "readiness": "LOCAL_READY",
            "decision_needed": False, "criteria_status": "**1 of 1 met**", **(item_over or {})}
    log = {"writes": [], "comments": [], "closed": []}

    class FakeTracker:
        def find(self, work_item):
            return dict(item)
        def item(self, wp):
            return dict(item)
        def update(self, wp, values=None, status=None, notify=True):
            log["writes"].append((values, status))
        def comment(self, wp, text):
            log["comments"].append(text)
        def attach(self, *a, **k):
            pass

    class FakeForge:
        def __init__(self, *a):
            pass
        def pulls(self, state="all"):
            return [p for p in pulls.values() if p["state"] == "open"]
        def pull(self, number):
            return pulls[number]
        def status_detail(self, sha, context):
            return statuses.get(sha)
        def close_pull(self, number, comment):
            log["closed"].append(number)

    app = SimpleNamespace(name="example-app", forge_api="x", forge_owner="o", forge_repo="r", branch_prefix="pac/",
                          ci_label_prefix="pac-ci.dev/", ci_status="tekton-ci/example-app", ci_dashboard="", mirror="m", base_branch="main")
    monkeypatch.setattr(activities, "tracker", lambda: FakeTracker())
    monkeypatch.setattr(activities.pac_forge, "Forge", FakeForge)
    monkeypatch.setattr(activities.pac_forge, "contained", lambda mirror, sha, base: sha in INCORPORATED)
    monkeypatch.setattr(activities.pac_forge, "commit_message", lambda mirror, sha: OWN.get(sha, ""))
    monkeypatch.setattr(activities, "CONFIG", SimpleNamespace(
        apps={"example-app": app}, publisher_credentials="c", routes=SimpleNamespace(state_dir=str(tmp_path))))
    return activities, item, log


def pull(n, run_id, sha, created):
    return {"number": n, "url": f"u/{n}", "head": f"pac/ex-200/{run_id}", "head_sha": sha, "base": "main",
            "state": "open", "merged": False, "created_at": created}


def test_an_incorporated_pull_request_is_closed_not_rerun(monkeypatch, tmp_path):
    old = "e" * 40
    pulls = {58: pull(58, "01a1bbe7-ef75", old, "2026-11-08T16:33:00Z")}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, {old: {"state": "failure", "id": 1}})
    INCORPORATED.add(old)
    try:
        out = run(activities, {})
    finally:
        INCORPORATED.discard(old)
    assert out["ended"] == [{"pull": 58, "state": "incorporated"}] and log["closed"] == [58]
    assert out["reported"] == [] and log["writes"] == []  # no failure report, no flag
    assert "already on the base branch" in log["comments"][0]


def test_only_the_current_submission_holds_or_flags_the_item(monkeypatch, tmp_path):
    red, green = "1" * 40, "2" * 40
    pulls = {76: pull(76, "01a1bc07-fa2b", red, "2026-11-09T03:54:00Z"),
             96: pull(96, "01a1c0e7-27ca", green, "2026-11-09T21:42:00Z")}
    statuses = {red: {"state": "failure", "id": 1}, green: {"state": "success", "id": 2}}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, statuses)
    out = run(activities, {})
    recs = {r["pull"]: r for r in cf.Store(str(tmp_path)).all()}
    assert recs[76]["superseded_by"] == 96 and not recs[96]["superseded_by"]
    assert out["reported"] == []  # the obsolete red one neither reports nor flags
    assert not any((v or {}).get(tracker.DECISION_FIELD) for v, _ in log["writes"])
    assert list(cf.current_by_item(cf.Store(str(tmp_path)).all())) == [7]
    assert cf.current_by_item(cf.Store(str(tmp_path)).all())[7]["pull"] == 96


def test_acceptance_is_bound_to_the_reviewed_commit(monkeypatch, tmp_path):
    reviewed, pushed = "3" * 40, "4" * 40
    pulls = {90: pull(90, "01a1c0e7-0000", reviewed, "2026-11-09T21:00:00Z")}
    statuses = {pushed: {"state": "success", "id": 5}}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, statuses)
    OWN[reviewed] = "EX-200: implement (pac run 01a1c0e7-0000)"
    try:
        run(activities, {})  # adopted: its head is the run's own commit, so it counts as reviewed
        rec = cf.Store(str(tmp_path)).get("example-app", 90)
        assert rec["accepted_sha"] == reviewed and cf.acceptance_holds(rec)
        pulls[90]["head_sha"] = pushed  # someone pushes; CI passes on the new head
        out = run(activities, {})
    finally:
        OWN.pop(reviewed)
    rec = cf.Store(str(tmp_path)).get("example-app", 90)
    assert rec["head_sha"] == pushed and not cf.acceptance_holds(rec)
    assert out["promoted"] == [] and log["writes"] == []  # green, but the new code was never reviewed


def test_a_stale_deferred_change_is_dropped_when_the_head_moves(monkeypatch, tmp_path):
    a, b = "5" * 40, "6" * 40
    pulls = {91: pull(91, "01a1c0e7-1111", a, "2026-11-09T21:00:00Z")}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, {a: {"state": "failure", "id": 1}},
                                        item_over={"status": "In progress"})
    run(activities, {})
    assert cf.Store(str(tmp_path)).get("example-app", 91)["apply"] == cf.INCONCLUSIVE  # deferred
    pulls[91]["head_sha"] = b
    item["status"] = "New"
    run(activities, {})
    assert log["writes"] == []  # the failure was about the old head: not applied
    assert cf.Store(str(tmp_path)).get("example-app", 91)["apply"] == ""


def test_shared_needs_the_same_environment_and_baseline():
    env = {"environment": {"test_env_image": "img@1", "baseline_key": "k"}, "tested": {"base_sha": "b"}}
    mine = {"tests": {"new_failures": ["t::a"]}, **env}
    same = (90, {"tests": {"new_failures": ["t::a"]}, **env})
    other_env = (91, {"tests": {"new_failures": ["t::a"]}, "environment": {"test_env_image": "img@2",
                      "baseline_key": "k"}, "tested": {"base_sha": "b"}})
    assert cf.shared_with(mine, [same, other_env]) == {"t::a": [90]}
    assert cf.shared_with({"tests": {"new_failures": ["t::a"]}}, [same]) == {}  # no context: no claim


def test_the_summary_result_outlives_the_logs(monkeypatch, tmp_path):
    """tekton-ci's summary result on the TaskRun gives the ids when the pod is gone."""
    FakeTekton.runs, FakeTekton.logs = {}, {}
    add_run("run7")
    verdict = FakeTekton.runs["run7"]["tasks"][-1]
    verdict["status"]["steps"] = [{"name": "verdict", "container": "step-verdict", "terminated": {"exitCode": 0}},
                                  {"name": "gate", "container": "step-gate", "terminated": {"exitCode": 1}}]
    verdict["status"]["results"] = [{"name": "summary", "value": json.dumps({
        "v": 1, "state": "failed", "exit": 1, "new_failures_total": 3, "new_failures": ["t::a", "t::b"],
        "truncated": True, "already_failing_on_base": 879, "merge": {"passed": 9}, "base": {"passed": 9}})}]
    FakeTekton.logs = {}  # pods pruned
    sub = {"repository": "example-app", "work_item": "EX-1", "pull": 5, "head_sha": HEAD}
    packet = cf.capture(FakeTekton(DASH, "ci"), "run7", {"state": "failure"}, sub, [])
    assert packet["tests"]["new_failures"] == ["t::a", "t::b"] and packet["tests"]["new_failures_total"] == 3
    assert packet["missing"] == []  # the summary stands in for the pruned log
    assert cf.classify(packet)[0] == cf.REGRESSION


def test_records_from_the_first_deploy_get_supersession_and_their_reviewed_commit(monkeypatch, tmp_path):
    red, green = "7" * 40, "8" * 40
    pulls = {76: pull(76, "01a1bc07-fa2b", red, "2026-11-09T03:54:00Z"),
             96: pull(96, "01a1c0e7-27ca", green, "2026-11-09T21:42:00Z")}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, {red: {"state": "failure", "id": 1},
                                                                        green: {"state": "success", "id": 2}})
    st = cf.Store(str(tmp_path))
    for n, run_id, sha in ((76, "01a1bc07-fa2b", red), (96, "01a1c0e7-27ca", green)):
        path = st._path("example-app", n)
        path.parent.mkdir(parents=True, exist_ok=True)
        old = {k: v for k, v in cf.new_record().items() if k not in ("accepted_sha", "superseded_by")}
        old.update(repository="example-app", work_item="EX-200", wp_id=7, pull=n, run_id=run_id, head_sha=sha,
                   adopted=True, opened_at=pulls[n]["created_at"], url=f"u/{n}")
        path.write_text(json.dumps(old))
    OWN[green] = "EX-200: revise-1 (pac run 01a1c0e7-27ca)"
    try:
        run(activities, {})
    finally:
        OWN.pop(green)
    recs = {r["pull"]: r for r in st.all()}
    assert recs[76]["superseded_by"] == 96 and recs[96]["accepted_sha"] == green and recs[76]["accepted_sha"] == ""


def test_without_ci_a_closed_or_merged_pull_request_releases_its_item(monkeypatch, tmp_path):
    """An app with no CI status still ends its records, or Intake would hold the item forever."""
    sha_a, sha_b = "5" * 40, "6" * 40
    pulls = {2: pull(2, "01a22fa3-48be", sha_a, "2026-12-01T03:28:00Z"),
             3: pull(3, "01a22fa3-0000", sha_b, "2026-12-01T03:29:00Z")}
    activities, item, log = setup_world(monkeypatch, tmp_path, pulls, {})
    activities.CONFIG.apps["example-app"].ci_status = ""
    st = cf.Store(str(tmp_path))
    for n, sha in ((2, sha_a), (3, sha_b)):
        st.register({"repository": "example-app", "work_item": "EX-200", "wp_id": 7, "pull": n,
                     "url": f"u/{n}", "branch": pulls[n]["head"], "run_id": "r", "head_sha": sha})
    out = run(activities, {})
    assert out["ended"] == [] and [r["pull"] for r in st.all()] == [2, 3]   # both still open
    pulls[2]["state"] = "closed"
    pulls[3]["merged"] = True
    out = run(activities, {})
    assert sorted((e["pull"], e["state"]) for e in out["ended"]) == [(2, "closed"), (3, "merged")]
    assert st.all() == [] and cf.current_by_item(st.all()) == {}           # Intake holds nothing now
    assert out["adopted"] == [] and log["comments"] == []                  # nothing else done without CI
