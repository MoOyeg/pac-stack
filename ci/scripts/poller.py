"""Start one Tekton PipelineRun of `pac-pr` per pull-request head commit.

Runs as the pac-ci-poller Deployment and polls every POLL_SECONDS. For each
repository in REPOS it lists the open pull requests in Gitea. A pull request
qualifies when it comes from a branch of the same repository (forks are never
run) and, when BASE_BRANCHES is set, targets one of them.

Per qualifying head commit:
  - no status under our context and no run: start a run (trigger `poll`). Run
    names derive from repository, pull request and commit, so a second create
    fails with 409 and each commit runs once; its status outlives the run.
  - a run is active: nothing.
  - the newest run finished but the status is still pending or absent: post the
    final status from the run's test-verdict summary (reconcile).
  - the rerun label (<LABEL_PREFIX>rerun) is on the pull request: start a rerun
    (trigger `rerun`), then remove the label (needs write:issue).
  - the newest run failed for an infrastructure reason (no result: pod evicted,
    image pull, timeout, checkout fetch, test process died, verdict exit 2):
    rerun once per commit (trigger `infra-retry`).

Pull requests carrying <LABEL_PREFIX>priority are considered first. At most
MAX_ACTIVE runs are active in the namespace; the rest start on later polls.
"""
import json
import os
import sys
import time
import traceback
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pacci

PIPELINE = "pac-pr"
RUNNER_SA = "pac-ci-runner"
CACHE_PVC = "pac-ci-cache"
TOKEN_FILE = "/var/run/pac-ci-gitea/token"
FINALLY_SECONDS = 600

INFRA_TASK_REASONS = {"PodEvicted", "TaskRunTimeout", "ExceededNodeResources", "TaskRunImagePullFailed",
                      "CreateContainerConfigError", "PodCreationFailed", "TaskRunCancelled"}
INFRA_RUN_REASONS = {"PipelineRunTimeout", "CouldntGetTask", "CouldntGetPipeline", "InvalidWorkspaceBindings",
                     "PipelineRunCouldntCancel"}


class Config:
    def __init__(self, environ=None):
        e = environ if environ is not None else os.environ
        get = lambda k, d="": (e.get(k) or "").strip() or d
        self.repos = [r.strip() for r in get("REPOS").split() if r.strip()]
        self.base_branches = set(get("BASE_BRANCHES").split())
        self.status_prefix = get("STATUS_PREFIX", "pac-ci").rstrip("/")
        self.label_prefix = get("LABEL_PREFIX", "pac-ci/")
        self.k8s_prefix = get("K8S_LABEL_PREFIX", "pac-ci.dev").rstrip("/")
        self.poll_seconds = int(get("POLL_SECONDS", "30"))
        self.max_active = int(get("MAX_ACTIVE", "2"))
        self.timeout = pacci.parse_duration(get("PIPELINE_TIMEOUT", "2h"))
        self.dashboard = get("DASHBOARD_URL").rstrip("/")
        self.public_url = get("GITEA_PUBLIC_URL").rstrip("/")
        self.workspace_size = get("WORKSPACE_SIZE", "5Gi")
        self.storage_class = get("STORAGE_CLASS")
        self.selinux_level = get("SELINUX_LEVEL")
        self.namespace = get("NAMESPACE", "pac-ci")
        self.rerun_label = self.label_prefix + "rerun"
        self.priority_label = self.label_prefix + "priority"

    def key(self, name):
        return f"{self.k8s_prefix}/{name}"

    def context(self, repo):
        return f"{self.status_prefix}/{repo.split('/', 1)[-1]}"


class Decision:
    def __init__(self, action, reason, trigger="", label=None, run=None):
        self.action, self.reason, self.trigger, self.label, self.run = action, reason, trigger, label, run

    def __repr__(self):
        return f"Decision({self.action!r}, {self.trigger!r}, {self.reason!r})"


def condition(obj):
    conds = (obj.get("status") or {}).get("conditions") or []
    return next((c for c in conds if c.get("type") == "Succeeded"), conds[0] if conds else {})


def infra_failure(run, taskruns):
    """Why a failed run produced no result (an infrastructure reason), or ""."""
    reason = condition(run).get("reason")
    if reason in INFRA_RUN_REASONS:
        return reason
    for tr in taskruns:
        c = condition(tr)
        if c.get("status") != "False":
            continue
        task = (tr.get("metadata", {}).get("labels") or {}).get("tekton.dev/pipelineTask", "")
        if c.get("reason") in INFRA_TASK_REASONS:
            return f"{task}: {c['reason']}"
        exits = [(s.get("terminated") or {}).get("exitCode") for s in (tr.get("status") or {}).get("steps") or []]
        if task == "test-verdict" and 2 in exits:
            return "test-verdict: DID NOT COMPLETE"
        if task == "checkout" and 128 in exits:
            return "checkout: git could not fetch (exit 128)"
        if task.startswith("tests-") and any(x not in (None, 0, 1) for x in exits):
            return f"{task}: the test step died (exit {next(x for x in exits if x not in (None, 0, 1))})"
    return ""


def eligible(cfg, pull):
    """None when the pull request should be tested, else why not."""
    head, base = pull.get("head") or {}, pull.get("base") or {}
    if cfg.base_branches and base.get("ref") not in cfg.base_branches:
        return f"base {base.get('ref')} is not in BASE_BRANCHES"
    if head.get("repo_id") != base.get("repo_id"):
        return "from another repository (forks are not run)"
    if not pacci.SHA_RE.fullmatch(head.get("sha") or ""):
        return "no valid head commit"
    return None


def trigger_of(cfg, run):
    return (run.get("metadata", {}).get("labels") or {}).get(cfg.key("trigger"), "")


def decide(cfg, pull, status, runs, taskruns_of, label_stuck=False):
    """What to do for one pull-request head. `runs`: its PipelineRuns, oldest first;
    `status`: our latest commit status or None; `taskruns_of(name)` is called only
    when a failed run must be inspected; `label_stuck`: a rerun for the current label
    already started but the label could not be removed."""
    label = next((lb for lb in pull.get("labels") or [] if lb.get("name") == cfg.rerun_label), None)
    if any(pacci.finished(r) is None for r in runs):
        return Decision("none", "a run is active")
    state = (status or {}).get("state") or (status or {}).get("status")  # Gitea names it "status"
    if label is not None and label_stuck:
        label = None
    if not runs:
        if label is not None:
            return Decision("start", f"label {cfg.rerun_label}", "rerun", label)
        if state in (None, "pending"):
            return Decision("start", "new head" if state is None else "pending status without a run", "poll")
        return Decision("none", "already tested; its runs were pruned")
    newest = runs[-1]
    if state in (None, "pending"):
        return Decision("reconcile", "finished run without a final status", run=newest)
    if label is not None:
        return Decision("start", f"label {cfg.rerun_label}", "rerun", label)
    if pacci.finished(newest) == "False" and not any(trigger_of(cfg, r) == "infra-retry" for r in runs):
        why = infra_failure(newest, taskruns_of(newest["metadata"]["name"]))
        if why:
            return Decision("start", f"infrastructure failure ({why})", "infra-retry")
    return Decision("none", "up to date")


def run_name(repo, pull, trigger, entropy=None):
    first = f"{pacci.name_slug(repo)}-pr{int(pull['number'])}-{pull['head']['sha'][:10]}"
    if trigger == "poll":
        return first
    # A pruned run's dependents may still be collected: never reuse a name.
    return f"{first}-r{(entropy if entropy is not None else os.urandom(3)).hex()}"


def run_url(cfg, repo, pull, name):
    if cfg.dashboard:
        return f"{cfg.dashboard}/#/namespaces/{cfg.namespace}/pipelineruns/{name}"
    if cfg.public_url:
        return f"{cfg.public_url}/{repo}/pulls/{pull['number']}"
    return pull.get("html_url", "")


def pipeline_run(cfg, repo, pull, trigger, entropy=None):
    if trigger not in pacci.TRIGGERS:
        raise ValueError(trigger)
    number, sha = int(pull["number"]), pull["head"]["sha"]
    name = run_name(repo, pull, trigger, entropy)
    finally_s = min(FINALLY_SECONDS, max(60, cfg.timeout // 4))
    claim = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": cfg.workspace_size}}}
    if cfg.storage_class:
        claim["storageClassName"] = cfg.storage_class
    template = {"serviceAccountName": RUNNER_SA}
    if cfg.selinux_level:
        template["podTemplate"] = {"securityContext": {"seLinuxOptions": {"level": cfg.selinux_level}}}
    return name, {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "name": name,
            "namespace": cfg.namespace,
            "labels": {
                cfg.key("repo"): pacci.repo_label(repo),
                cfg.key("pr"): str(number),
                cfg.key("sha"): sha,
                cfg.key("trigger"): trigger,
                "app.kubernetes.io/managed-by": "pac-ci",
            },
            "annotations": {cfg.key("repository"): repo, cfg.key("pull-request"): pull.get("html_url", "")},
        },
        "spec": {
            "pipelineRef": {"name": PIPELINE},
            "params": [
                {"name": "repo", "value": repo},
                {"name": "pr-number", "value": str(number)},
                {"name": "head-sha", "value": sha},
                {"name": "base-ref", "value": pull["base"]["ref"]},
                {"name": "status-context", "value": cfg.context(repo)},
                {"name": "run-url", "value": run_url(cfg, repo, pull, name)},
            ],
            "taskRunTemplate": template,
            "timeouts": {"pipeline": pacci.go_duration(cfg.timeout),
                         "tasks": pacci.go_duration(cfg.timeout - finally_s),
                         "finally": pacci.go_duration(finally_s)},
            "workspaces": [
                {"name": "source", "volumeClaimTemplate": {"spec": claim}},
                {"name": "cache", "persistentVolumeClaim": {"claimName": CACHE_PVC}},
            ],
        },
    }


def final_status(run, taskruns):
    """(state, description) for a finished run, from its test-verdict summary when kept."""
    for tr in taskruns:
        if (tr.get("metadata", {}).get("labels") or {}).get("tekton.dev/pipelineTask") != "test-verdict":
            continue
        for result in (tr.get("status") or {}).get("results") or []:
            if result.get("name") != "summary":
                continue
            try:
                summary = json.loads(result.get("value") or "")
            except ValueError:
                break
            if isinstance(summary, dict) and summary.get("verdict"):
                verdict = summary["verdict"]
                state = {"pass": "success", "infrastructure": "error"}.get(verdict, "failure")
                return state, f"{verdict}: {summary.get('reason', '')}".strip()
    cond = condition(run)
    if pacci.finished(run) == "True":
        return "success", "Passed"
    return "error", f"Pipeline run ended without a verdict ({cond.get('reason', 'unknown')})"


class Poller:
    def __init__(self, cfg, gitea, kube, out=print):
        self.cfg, self.gitea, self.kube, self.out = cfg, gitea, kube, out
        self.stuck = set()   # (repo, pr, sha, label id) reruns whose label could not be removed

    def runs_for(self, repo, number, sha):
        selector = ",".join([f"{self.cfg.key('repo')}={pacci.repo_label(repo)}",
                             f"{self.cfg.key('pr')}={number}", f"{self.cfg.key('sha')}={sha}"])
        runs = self.kube.pipelineruns(selector)
        return sorted(runs, key=lambda r: (r["metadata"].get("creationTimestamp", ""), r["metadata"]["name"]))

    def queue(self):
        priority, ordinary = [], []
        for repo in self.cfg.repos:
            try:
                pulls = self.gitea.open_pulls(repo)
            except urllib.error.HTTPError as exc:
                self.out(f"{repo}: HTTP {exc.code} listing pull requests; skipped")
                continue
            for pull in sorted(pulls, key=lambda p: p["number"]):
                names = {lb.get("name") for lb in pull.get("labels") or []}
                (priority if self.cfg.priority_label in names else ordinary).append((repo, pull))
        return priority + ordinary

    def cycle(self):
        active = sum(1 for r in self.kube.pipelineruns() if pacci.finished(r) is None)
        for repo, pull in self.queue():
            number = pull["number"]
            why_not = eligible(self.cfg, pull)
            if why_not:
                continue
            sha = pull["head"]["sha"]
            context = self.cfg.context(repo)
            status = self.gitea.status(repo, sha, context)
            runs = self.runs_for(repo, number, sha)
            label = next((lb for lb in pull.get("labels") or [] if lb.get("name") == self.cfg.rerun_label), None)
            stuck = label is not None and (repo, number, sha, label.get("id")) in self.stuck
            d = decide(self.cfg, pull, status, runs, self.kube.taskruns_of, stuck)
            tag = f"{repo}#{number} {sha[:10]}"
            if d.action == "reconcile":
                state, description = final_status(d.run, self.kube.taskruns_of(d.run["metadata"]["name"]))
                url = run_url(self.cfg, repo, pull, d.run["metadata"]["name"])
                self.gitea.post_status(repo, sha, state, context, url, description)
                self.out(f"{tag}: reconciled {d.run['metadata']['name']}: {state}")
            elif d.action == "start":
                if active >= self.cfg.max_active:
                    self.out(f"{tag}: {d.reason}; waiting, {active} runs active (limit {self.cfg.max_active})")
                    continue
                name, body = pipeline_run(self.cfg, repo, pull, d.trigger)
                if not self.kube.create_run(body):
                    self.out(f"{tag}: {name} already exists")
                    continue
                active += 1
                self.out(f"{tag}: started {name} ({d.trigger}: {d.reason})")
                if d.label is not None and not self.gitea.remove_label(repo, number, d.label["id"]):
                    self.stuck.add((repo, number, sha, d.label.get("id")))
        return active


def read_token(path=TOKEN_FILE):
    try:
        with open(path) as stream:
            return stream.read().strip()
    except OSError:
        return ""


def main():
    cfg = Config()
    if not cfg.repos:
        print("REPOS is empty; nothing to poll", flush=True)
    kube = pacci.Kube(cfg.namespace)
    poller = None
    while True:
        token = read_token() or pacci.setting("GITEA_TOKEN")
        if not token:
            print("no Gitea token yet (Secret pac-ci-gitea, key token); waiting", flush=True)
        else:
            gitea = pacci.Gitea(pacci.required("GITEA_URL"), token)
            if poller is None:
                poller = Poller(cfg, gitea, kube, out=lambda m: print(m, flush=True))
            poller.gitea = gitea
            try:
                poller.cycle()
            except Exception:  # noqa: BLE001 - one failed poll must not stop the loop
                traceback.print_exc(limit=3)
                sys.stderr.flush()
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    main()
