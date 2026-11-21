"""prune.py: terminal-only selection and guarded deletion, with no cluster."""
import io
import urllib.error

import prune
import pytest


def run(n, state="True", completion=True):
    item = {"metadata": {"name": f"run-{n:03}", "uid": f"uid-{n}", "resourceVersion": str(n),
                         "creationTimestamp": "2026-11-01T00:00:00Z"},
            "status": {"conditions": [{"type": "Succeeded", "status": state}]}}
    if completion:
        item["status"]["completionTime"] = f"2026-11-15T00:{n:02}:00Z"
    return item


def test_latest_five_completed_including_failure_independent_of_creation():
    records = [run(i, "False" if i % 2 else "True") for i in range(10)]
    records[0]["metadata"]["creationTimestamp"] = "2026-11-15T23:59:59Z"
    kept, old, protected, _ = prune.plan_runs(records, 5)
    assert [r["metadata"]["name"] for r in kept] == [f"run-{n:03}" for n in range(9, 4, -1)]
    assert len(old) == 5 and protected == []


def test_active_missing_and_conflicting_completion_are_never_candidates():
    uncertain = [run(20, "Unknown"), run(21, completion=False), run(22, "Unknown", False)]
    conflict = run(23)
    conflict["status"]["conditions"].append({"type": "Succeeded", "status": "False"})
    naive = run(24)
    naive["status"]["completionTime"] = "2026-11-15T00:24:00"
    uncertain += [conflict, naive, {"metadata": {"name": "no-status", "uid": "empty"}}]
    kept, old, protected, _ = prune.plan_runs([run(i) for i in range(8)] + uncertain, 5)
    assert (len(kept), len(old), len(protected)) == (5, 3, len(uncertain))


def test_small_population_pending_deletions_and_keep_values():
    pending = run(4)
    pending["metadata"]["deletionTimestamp"] = "2026-11-15T01:00:00Z"
    kept, old, _, deleting = prune.plan_runs([run(1), run(2), pending], 5)
    assert (len(kept), old, deleting) == (2, [], [pending])
    kept, old, _, _ = prune.plan_runs([run(1), run(2)], 0)
    assert kept == [] and len(old) == 2
    kept, old, _, _ = prune.plan_runs([run(1), run(2)], -3)
    assert kept == [] and len(old) == 2


class FakeKube:
    def __init__(self, runs=(), error=None):
        self.runs, self.error, self.calls = list(runs), error, []

    def tekton(self, kind, name="", selector=None):
        return f"/apis/tekton.dev/v1/namespaces/pac-ci/{kind}/{name}"

    def pipelineruns(self, selector=None):
        return self.runs

    def call(self, path, method="GET", body=None, content_type="application/json"):
        self.calls.append((path, method, body))
        if self.error:
            raise urllib.error.HTTPError(path, self.error, "x", {}, io.BytesIO())


def test_deletion_sends_preconditions_and_background_cascade():
    kube = FakeKube()
    assert prune.delete_run(kube, run(1))
    path, method, body = kube.calls[0]
    assert (path, method) == ("/apis/tekton.dev/v1/namespaces/pac-ci/pipelineruns/run-001", "DELETE")
    assert body["preconditions"] == {"uid": "uid-1", "resourceVersion": "1"}
    assert body["propagationPolicy"] == "Background"


@pytest.mark.parametrize("code", [404, 409])
def test_changed_or_missing_run_is_skipped(code):
    assert prune.delete_run(FakeKube(error=code), run(1)) is False


def test_other_errors_fail():
    with pytest.raises(urllib.error.HTTPError):
        prune.delete_run(FakeKube(error=403), run(1))


def test_dry_run_deletes_nothing_apply_deletes_old(capsys):
    kube = FakeKube([run(i) for i in range(8)])
    prune.main(["--keep", "5"], kube=kube)
    assert kube.calls == []
    prune.main(["--keep", "5", "--apply"], kube=kube)
    assert sorted(c[0].rsplit("/", 1)[1] for c in kube.calls) == ["run-000", "run-001", "run-002"]
