"""poller.py: per-head decisions, run construction and one poll cycle, with no cluster or Gitea."""
import types

import pacci
import poller
import pytest

SHA = "a" * 40


def cfg(**env):
    base = {"REPOS": "owner/repo", "DASHBOARD_URL": "http://dash/", "PIPELINE_TIMEOUT": "2h",
            "MAX_ACTIVE": "2", "NAMESPACE": "pac-ci"}
    base.update(env)
    return poller.Config(base)


def pull(number=7, sha=SHA, labels=(), base_ref="main", same_repo=True):
    return {"number": number, "html_url": f"http://gitea/owner/repo/pulls/{number}",
            "head": {"sha": sha, "ref": "feature", "repo_id": 1},
            "base": {"ref": base_ref, "repo_id": 1 if same_repo else 2},
            "labels": [{"id": 30 + i, "name": n} for i, n in enumerate(labels)]}


def run(name, state=None, trigger="poll", reason="", created="2026-11-20T00:00:00Z"):
    conds = [] if state is None else [{"type": "Succeeded", "status": state, "reason": reason}]
    return {"metadata": {"name": name, "creationTimestamp": created,
                         "labels": {"pac-ci.dev/trigger": trigger}},
            "status": {"conditions": conds}}


def taskrun(task, status="False", reason="Failed", exits=()):
    return {"metadata": {"labels": {"tekton.dev/pipelineTask": task}},
            "status": {"conditions": [{"type": "Succeeded", "status": status, "reason": reason}],
                       "steps": [{"name": f"s{i}", "terminated": {"exitCode": e}} for i, e in enumerate(exits)]}}


def no_taskruns(name):
    raise AssertionError("task runs must not be read")


# ---- decide ------------------------------------------------------------------------------------
def test_new_head_starts_once():
    d = poller.decide(cfg(), pull(), None, [], no_taskruns)
    assert (d.action, d.trigger) == ("start", "poll")


def test_active_run_blocks_everything():
    d = poller.decide(cfg(), pull(labels=["pac-ci/rerun"]), {"state": "pending"}, [run("x", "Unknown")], no_taskruns)
    assert d.action == "none"
    d = poller.decide(cfg(), pull(), None, [run("x")], no_taskruns)
    assert d.action == "none"


def test_tested_head_with_pruned_runs_is_not_rerun():
    d = poller.decide(cfg(), pull(), {"state": "success"}, [], no_taskruns)
    assert d.action == "none"


def test_pending_status_without_run_starts():
    d = poller.decide(cfg(), pull(), {"state": "pending"}, [], no_taskruns)
    assert (d.action, d.trigger) == ("start", "poll")


def test_rerun_label_after_pruning_and_after_success():
    p = pull(labels=["pac-ci/rerun"])
    d = poller.decide(cfg(), p, {"state": "failure"}, [], no_taskruns)
    assert (d.action, d.trigger, d.label["id"]) == ("start", "rerun", 30)
    d = poller.decide(cfg(), p, {"state": "success"}, [run("x", "True")], no_taskruns)
    assert (d.action, d.trigger) == ("start", "rerun")


def test_stuck_label_does_not_loop():
    p = pull(labels=["pac-ci/rerun"])
    d = poller.decide(cfg(), p, {"state": "success"}, [run("x", "True", "rerun")], no_taskruns, label_stuck=True)
    assert d.action == "none"


def test_label_prefix_is_configurable():
    c = cfg(LABEL_PREFIX="ci-")
    assert c.rerun_label == "ci-rerun" and c.priority_label == "ci-priority"
    d = poller.decide(c, pull(labels=["pac-ci/rerun"]), {"state": "failure"}, [run("x", "False")], lambda n: [])
    assert d.action == "none"


def test_finished_run_without_final_status_is_reconciled():
    newest = run("x", "False")
    d = poller.decide(cfg(), pull(), {"state": "pending"}, [newest], no_taskruns)
    assert d.action == "reconcile" and d.run is newest


@pytest.mark.parametrize("taskruns, why", [
    ([taskrun("tests-merge", reason="PodEvicted")], "PodEvicted"),
    ([taskrun("test-verdict", exits=(0, 0, 2))], "DID NOT COMPLETE"),
    ([taskrun("checkout", exits=(128,))], "could not fetch"),
    ([taskrun("tests-merge", exits=(255,))], "exit 255"),
    ([taskrun("lint", reason="TaskRunImagePullFailed")], "TaskRunImagePullFailed"),
])
def test_infrastructure_failure_retried_once(taskruns, why):
    runs = [run("x", "False")]
    d = poller.decide(cfg(), pull(), {"state": "failure"}, runs, lambda n: taskruns)
    assert (d.action, d.trigger) == ("start", "infra-retry") and why in d.reason
    runs.append(run("x-r1", "False", "infra-retry", created="2026-11-20T01:00:00Z"))
    d = poller.decide(cfg(), pull(), {"state": "failure"}, runs, no_taskruns)
    assert d.action == "none"


@pytest.mark.parametrize("taskruns", [
    [taskrun("test-verdict", exits=(0, 0, 1))],
    [taskrun("lint", exits=(0, 0, 1))],
    [taskrun("checkout", exits=(1,))],
])
def test_results_are_never_retried(taskruns):
    d = poller.decide(cfg(), pull(), {"state": "failure"}, [run("x", "False")], lambda n: taskruns)
    assert d.action == "none"


def test_run_level_timeout_is_infrastructure():
    d = poller.decide(cfg(), pull(), {"state": "error"}, [run("x", "False", reason="PipelineRunTimeout")],
                      lambda n: [])
    assert d.trigger == "infra-retry"


# ---- eligibility and run construction ----------------------------------------------------------
def test_eligibility():
    assert poller.eligible(cfg(), pull()) is None
    assert "fork" in poller.eligible(cfg(), pull(same_repo=False))
    assert poller.eligible(cfg(BASE_BRANCHES="main"), pull(base_ref="dev"))
    assert poller.eligible(cfg(), pull(sha="xyz"))


def test_pipeline_run_labels_params_and_timeouts():
    name, body = poller.pipeline_run(cfg(), "owner/repo", pull(), "poll")
    assert name == "repo-pr7-aaaaaaaaaa"
    labels = body["metadata"]["labels"]
    assert labels["pac-ci.dev/repo"] == "owner--repo"
    assert labels["pac-ci.dev/pr"] == "7"
    assert labels["pac-ci.dev/sha"] == SHA
    assert labels["pac-ci.dev/trigger"] == "poll"
    params = {p["name"]: p["value"] for p in body["spec"]["params"]}
    assert params["status-context"] == "pac-ci/repo"
    assert params["run-url"] == f"http://dash/#/namespaces/pac-ci/pipelineruns/{name}"
    assert body["spec"]["pipelineRef"] == {"name": "pac-pr"}
    assert body["spec"]["taskRunTemplate"]["serviceAccountName"] == "pac-ci-runner"
    t = body["spec"]["timeouts"]
    assert t == {"pipeline": "2h0m0s", "tasks": "1h50m0s", "finally": "0h10m0s"}
    ws = {w["name"]: w for w in body["spec"]["workspaces"]}
    assert ws["cache"]["persistentVolumeClaim"]["claimName"] == "pac-ci-cache"
    assert "storageClassName" not in ws["source"]["volumeClaimTemplate"]["spec"]


def test_custom_prefixes_and_selinux():
    c = cfg(K8S_LABEL_PREFIX="example.org/", STATUS_PREFIX="ci", SELINUX_LEVEL="s0:c1,c2", STORAGE_CLASS="fast")
    name, body = poller.pipeline_run(c, "owner/repo", pull(), "rerun", entropy=b"\x01\x02\x03")
    assert name == "repo-pr7-aaaaaaaaaa-r010203"
    assert body["metadata"]["labels"]["example.org/trigger"] == "rerun"
    assert {p["name"]: p["value"] for p in body["spec"]["params"]}["status-context"] == "ci/repo"
    assert body["spec"]["taskRunTemplate"]["podTemplate"]["securityContext"]["seLinuxOptions"]["level"] == "s0:c1,c2"
    assert body["spec"]["workspaces"][0]["volumeClaimTemplate"]["spec"]["storageClassName"] == "fast"


def test_unknown_trigger_rejected():
    with pytest.raises(ValueError):
        poller.pipeline_run(cfg(), "owner/repo", pull(), "auto-retry")


def test_label_values_are_valid():
    long = "o" * 40 + "/" + "r" * 40
    value = pacci.repo_label(long)
    assert len(value) <= 63 and pacci.LABEL_VALUE_RE.fullmatch(value)
    assert pacci.repo_label(long) != pacci.repo_label("o" * 40 + "/" + "r" * 39 + "s")
    assert pacci.repo_label("Org.Name/my_repo") == "Org.Name--my_repo"


def test_durations():
    assert pacci.parse_duration("90m") == 5400
    assert pacci.parse_duration("1h30m") == 5400
    assert pacci.parse_duration("") == 7200
    assert pacci.parse_duration("600") == 600
    with pytest.raises(ValueError):
        pacci.parse_duration("two hours")


def test_final_status_from_summary_or_run():
    tr = {"metadata": {"labels": {"tekton.dev/pipelineTask": "test-verdict"}},
          "status": {"results": [{"name": "summary", "value": '{"verdict": "regression", "reason": "2 tests"}'}]}}
    assert poller.final_status(run("x", "False"), [tr]) == ("failure", "regression: 2 tests")
    assert poller.final_status(run("x", "True"), []) == ("success", "Passed")
    state, text = poller.final_status(run("x", "False", reason="Cancelled"), [])
    assert state == "error" and "Cancelled" in text


# ---- one cycle ----------------------------------------------------------------------------------
class FakeKube:
    def __init__(self, runs=(), active=0, create_ok=True):
        self.runs, self.created, self.create_ok = list(runs), [], create_ok
        self.active = [run(f"busy{i}", "Unknown") for i in range(active)]

    def pipelineruns(self, selector=None):
        return self.active if selector is None else list(self.runs)

    def taskruns_of(self, name):
        return []

    def create_run(self, body):
        self.created.append(body)
        return self.create_ok


class FakeGitea:
    def __init__(self, pulls, statuses=None, remove_ok=True):
        self.pulls, self.statuses, self.remove_ok = pulls, statuses or {}, remove_ok
        self.removed, self.posted = [], []

    def open_pulls(self, repo):
        return self.pulls

    def status(self, repo, sha, context):
        return self.statuses.get(sha)

    def post_status(self, *args):
        self.posted.append(args)

    def remove_label(self, repo, number, label_id):
        self.removed.append(label_id)
        return self.remove_ok


def test_cycle_priority_first_and_capacity():
    pulls = [pull(1, "1" * 40), pull(2, "2" * 40, labels=["pac-ci/priority"]), pull(3, "3" * 40)]
    kube, log = FakeKube(), []
    poller.Poller(cfg(MAX_ACTIVE="2"), FakeGitea(pulls), kube, out=log.append).cycle()
    assert [b["metadata"]["labels"]["pac-ci.dev/pr"] for b in kube.created] == ["2", "1"]
    assert any("waiting" in line for line in log)


def test_cycle_idempotent_when_run_exists():
    kube = FakeKube(create_ok=False)
    poller.Poller(cfg(), FakeGitea([pull()]), kube, out=lambda m: None).cycle()
    assert len(kube.created) == 1  # the 409 is absorbed


def test_cycle_rerun_removes_label_and_remembers_failure():
    p = pull(labels=["pac-ci/rerun"])
    kube = FakeKube(runs=[run("x", "True")])
    gitea = FakeGitea([p], {SHA: {"state": "success"}}, remove_ok=False)
    pl = poller.Poller(cfg(), gitea, kube, out=lambda m: None)
    pl.cycle()
    assert len(kube.created) == 1 and gitea.removed == [30]
    assert kube.created[0]["metadata"]["labels"]["pac-ci.dev/trigger"] == "rerun"
    pl.cycle()
    assert len(kube.created) == 1


def test_cycle_capacity_keeps_label():
    p = pull(labels=["pac-ci/rerun"])
    kube = FakeKube(runs=[run("x", "True")], active=2)
    gitea = FakeGitea([p], {SHA: {"state": "success"}})
    poller.Poller(cfg(), gitea, kube, out=lambda m: None).cycle()
    assert kube.created == [] and gitea.removed == []


def test_cycle_reconciles_pending():
    kube = FakeKube(runs=[run("x", "True")])
    gitea = FakeGitea([pull()], {SHA: {"state": "pending"}})
    poller.Poller(cfg(), gitea, kube, out=lambda m: None).cycle()
    assert kube.created == []
    repo, _sha, state, context, url, _ = gitea.posted[0]
    assert (repo, state, context) == ("owner/repo", "success", "pac-ci/repo")
    assert url.endswith("/pipelineruns/x")


def test_forks_are_skipped():
    kube = FakeKube()
    poller.Poller(cfg(), FakeGitea([pull(same_repo=False)]), kube, out=lambda m: None).cycle()
    assert kube.created == []


def test_token_file(tmp_path):
    f = tmp_path / "token"
    f.write_text("abc\n")
    assert poller.read_token(str(f)) == "abc"
    assert poller.read_token(str(tmp_path / "missing")) == ""


def test_config_defaults():
    c = poller.Config({"REPOS": "a/b\nc/d\n"})
    assert c.repos == ["a/b", "c/d"]
    assert (c.status_prefix, c.label_prefix, c.k8s_prefix) == ("pac-ci", "pac-ci/", "pac-ci.dev")
    assert (c.poll_seconds, c.timeout, c.max_active) == (30, 7200, 2)
    assert types  # keep the import used


def test_gitea_combined_status_field_is_named_status():
    # Gitea's /commits/{sha}/status entries carry "status", not "state": a finished run with
    # its final status already posted needs nothing more.
    d = poller.decide(cfg(), pull(), {"status": "success"}, [run("x")], no_taskruns)
    assert d.action == "none"
