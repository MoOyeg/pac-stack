"""CI feedback: what a failed CI run on a PAC pull request said, kept and reported.

A pull request PAC opened is a *submission*: repository, item, pull request number, branch and
the head commit it was opened at. Submissions are recorded explicitly (the run registers its
pull request; Intake adopts an open ``<prefix><item>/<run>`` pull request with no record once)
and watched until they are merged or closed, independent of the item's readiness.

When the required status on a submission's head is a failure, the CI run it links to is read
through the CI's read-only API (the Tekton Dashboard proxy) while its records and logs still
exist (tekton-ci deletes the pods of all but its newest 8 finished runs every 30 minutes;
its test-verdict and lint tasks also keep a compact ``summary`` result on the TaskRun record,
which stays 14 days and is read first), and a
*failure packet* is written under the coordinator's state directory: what was tested (head,
base and merge commits, the pipeline run, the test environment and baseline identity), which
tasks failed and why, the failing test ids and lint lines, and bounded, sanitized excerpts.

Each CI execution is processed once: the key is head commit + pipeline run + state, so the
same head failing, being rerun and passing is three observations, not one.

Classes (what phase 1 does with them is in activities.ci_reconcile; nothing here repairs):

- ``pending``: no result yet, or CI will retry an infrastructure failure on its own;
- ``passed``;
- ``regression``: lint or tests demonstrably newly fail on the merge, with ids to show;
- ``shared``: every newly failing test also fails newly on another open submission tested
  in the same environment, baseline and base commit: correlation, to compare before one fix;
- ``infrastructure``: CI could not run the code at all (image pull, pod creation, checkout
  fetch), after CI's own retry;
- ``inconclusive``: anything else, including timeouts, evictions, a test process that died
  (exit 255) and "did not complete": those can come from the code too, so they are diagnosed
  before anyone changes code; and any failure whose evidence is missing.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PENDING, PASSED = "pending", "passed"
REGRESSION, SHARED = "regression", "shared"
INFRASTRUCTURE, INCONCLUSIVE = "infrastructure", "inconclusive"
FAILURES = (REGRESSION, SHARED, INFRASTRUCTURE, INCONCLUSIVE)

PACKET_SCHEMA = "pac.ci-failure/1"
EXCERPT_BYTES = 6000   # per step log kept in the packet
LOG_BYTES = 256 * 1024  # read at most this much of a step's log
SHOW = 25              # ids named in a tracker comment

# The poller's own retry (ci/scripts/poller.py): it reruns a head once when the
# newest run failed for one of these. PAC waits for that retry instead of reporting.
RETRIED_TASK_REASONS = {"PodEvicted", "TaskRunTimeout", "ExceededNodeResources", "TaskRunImagePullFailed",
                        "CreateContainerConfigError", "PodCreationFailed", "TaskRunCancelled"}
RETRIED_RUN_REASONS = {"PipelineRunTimeout", "CouldntGetTask", "CouldntGetPipeline", "InvalidWorkspaceBindings",
                       "PipelineRunCouldntCancel"}
# Of those, the ones where no repository code ran: these alone are "infrastructure". A timeout,
# an eviction (ephemeral storage) or a dead test process can be the code's doing.
NO_CODE_TASK_REASONS = {"TaskRunImagePullFailed", "CreateContainerConfigError", "PodCreationFailed",
                        "ExceededNodeResources"}
NO_CODE_RUN_REASONS = {"CouldntGetTask", "CouldntGetPipeline", "InvalidWorkspaceBindings"}
RETRY_GRACE_MINUTES = 120  # after this long without CI's retry, stop waiting for it
VERDICT_TASK, LINT_TASK = "test-verdict", "lint"


class CIError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---- reading the CI ----------------------------------------------------------------------------
def run_of(target_url: str, dashboard: str) -> tuple[str, str] | None:
    """(namespace, pipeline run) from a status's target URL, only when it is under the
    configured dashboard: ``<dashboard>/#/namespaces/<ns>/pipelineruns/<name>``."""
    if not dashboard or not target_url:
        return None
    base = dashboard.rstrip("/")
    if not (target_url == base or target_url.startswith(base + "/")):
        return None
    m = re.search(r"#/namespaces/([a-z0-9-]+)/pipelineruns/([a-z0-9.-]+)$", target_url)
    return (m.group(1), m.group(2)) if m else None


class Tekton:
    """Tekton's records and pod logs through the dashboard's read-only API proxy."""

    def __init__(self, dashboard: str, namespace: str, timeout: int = 30):
        self.base = dashboard.rstrip("/")
        self.ns = namespace
        self.timeout = timeout

    def _get(self, path: str, raw=False):
        req = urllib.request.Request(self.base + path, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = r.read(LOG_BYTES if raw else None)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise CIError(f"GET {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise CIError(f"GET {path}: {exc}") from None
        return data.decode(errors="replace") if raw else json.loads(data)

    def pipeline_run(self, name: str) -> dict | None:
        return self._get(f"/apis/tekton.dev/v1/namespaces/{self.ns}/pipelineruns/{urllib.parse.quote(name)}")

    def task_runs(self, run: str) -> list[dict]:
        sel = urllib.parse.quote(f"tekton.dev/pipelineRun={run}")
        return (self._get(f"/apis/tekton.dev/v1/namespaces/{self.ns}/taskruns?labelSelector={sel}") or {}).get("items", [])

    def runs_for(self, labels: dict[str, str]) -> list[dict]:
        sel = urllib.parse.quote(",".join(f"{k}={v}" for k, v in labels.items()))
        items = (self._get(f"/apis/tekton.dev/v1/namespaces/{self.ns}/pipelineruns?labelSelector={sel}") or {}).get("items", [])
        return sorted(items, key=lambda r: r["metadata"].get("creationTimestamp", ""))

    def log(self, pod: str, container: str) -> str | None:
        q = urllib.parse.urlencode({"container": container, "limitBytes": LOG_BYTES})
        return self._get(f"/api/v1/namespaces/{self.ns}/pods/{urllib.parse.quote(pod)}/log?{q}", raw=True)


def _condition(obj: dict) -> dict:
    conds = (obj.get("status") or {}).get("conditions") or []
    return next((c for c in conds if c.get("type") == "Succeeded"), conds[0] if conds else {})


def _task_of(tr: dict) -> str:
    return (tr["metadata"].get("labels") or {}).get("tekton.dev/pipelineTask", "")


def _exits(tr: dict) -> list:
    return [(s.get("terminated") or {}).get("exitCode") for s in (tr.get("status") or {}).get("steps") or []]


def _results(tr: dict) -> dict[str, str]:
    return {r["name"]: str(r.get("value", "")) for r in (tr.get("status") or {}).get("results") or []}


def retried_reason(run: dict, task_runs: list[dict]) -> str:
    """Why CI's poller would retry this failed run on its own, or "" (mirrors its rule)."""
    cond = _condition(run)
    if cond.get("reason") in RETRIED_RUN_REASONS:
        return cond["reason"]
    for tr in task_runs:
        c = _condition(tr)
        if c.get("status") != "False":
            continue
        task, exits = _task_of(tr), _exits(tr)
        if c.get("reason") in RETRIED_TASK_REASONS:
            return f"{task}: {c['reason']}"
        if task == VERDICT_TASK and 2 in exits:
            return f"{VERDICT_TASK}: DID NOT COMPLETE"
        if task == "checkout" and 128 in exits:
            return "checkout: git could not fetch (exit 128)"
        if task.startswith("tests-") and any(e not in (None, 0, 1) for e in exits):
            return f"{task}: the test step died (exit {next(e for e in exits if e not in (None, 0, 1))})"
    return ""


def no_code_ran(run: dict, task_runs: list[dict]) -> str:
    """The reason when the run failed before any repository code ran, or ""."""
    cond = _condition(run)
    if cond.get("reason") in NO_CODE_RUN_REASONS:
        return cond["reason"]
    failed = [tr for tr in task_runs if _condition(tr).get("status") == "False"]
    if not failed:
        return ""
    reasons = []
    for tr in failed:
        task, reason = _task_of(tr), _condition(tr).get("reason", "")
        if reason in NO_CODE_TASK_REASONS:
            reasons.append(f"{task}: {reason}")
        elif task == "checkout" and 128 in _exits(tr):
            reasons.append("checkout: git could not fetch (exit 128)")
        else:
            return ""
    return "; ".join(reasons)


# ---- log parsing ----------------------------------------------------------------------------
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
SECRETS = [
    (re.compile(r"(?i)(://[^/\s:@]+:)[^@\s]+@"), r"\1[redacted]@"),
    (re.compile(r"(?i)\b(authorization:\s*(?:token|bearer|basic)\s+)\S+"), r"\1[redacted]"),
    (re.compile(r"(?i)\b(token|password|passwd|secret|api[_-]?key)(\s*[=:]\s*)['\"]?[^\s'\"]+"), r"\1\2[redacted]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,})\b"), "[redacted]"),
]


def sanitize(text: str, limit: int = EXCERPT_BYTES) -> str:
    """No colour codes, no credentials, at most `limit` bytes (the tail: verdicts end there)."""
    text = ANSI.sub("", text or "").replace("\r", "")
    for pattern, repl in SECRETS:
        text = pattern.sub(repl, text)
    data = text.encode()
    if len(data) > limit:
        text = "[... earlier output cut ...]\n" + data[-limit:].decode(errors="ignore")
    return text


SECTION = re.compile(r"^(FLAKY|ENVIRONMENT-DEPENDENT|NEW FAILURES)\b[^:]*:\s*(\d+)\s*$")
MORE = re.compile(r"^\s+\.\.\. and (\d+) more")


def parse_verdict(log: str) -> dict:
    """The test-verdict step's output: new failures (ids), flaky and environment-dependent
    ids, the base comparison, or the reasons a run could not be judged."""
    out = {"new_failures": [], "new_failures_total": 0, "flaky": [], "environment_dependent": [],
           "already_failing_on_base": None, "fixed": None, "merge": "", "base": "", "did_not_complete": []}
    key = {"FLAKY": "flaky", "ENVIRONMENT-DEPENDENT": "environment_dependent", "NEW FAILURES": "new_failures"}
    section, refused = None, False
    for line in ANSI.sub("", log or "").splitlines():
        m = SECTION.match(line)
        if m:
            section = key[m.group(1)]
            if section == "new_failures":
                out["new_failures_total"] = int(m.group(2))
            continue
        if line.startswith("DID NOT COMPLETE"):
            refused, section = True, None
            continue
        if refused and line.startswith("  - "):
            out["did_not_complete"].append(line[4:].strip())
            continue
        if line.startswith("merge: "):
            out["merge"] = line[7:].strip()
        elif line.startswith("base:"):
            out["base"] = line[5:].strip()
        elif line.startswith("already failing on the base"):
            out["already_failing_on_base"] = int(re.findall(r"\d+", line)[-1])
        elif line.startswith("fixed by this pull request"):
            out["fixed"] = int(re.findall(r"\d+", line)[-1])
        elif section and line.startswith("  ") and line.strip() and not MORE.match(line):
            out[section].append(line.strip())
        elif section and not line.startswith("  "):
            section = None
    return out


LINT_LINE = re.compile(r"^  (\S+?):(\d+|None):(\d+|None) (\S+) (.*)$")


def parse_lint(log: str) -> dict:
    """The ruff ratchet's output: the new violation lines and the files whose count grew."""
    violations, grew, listing = [], [], False
    for line in ANSI.sub("", log or "").splitlines():
        if line.startswith("New lint violations"):
            listing = True
            continue
        m = re.match(r"^(\S+): (\d+) -> (\d+) violations$", line)
        if m and int(m.group(3)) > int(m.group(2)):
            grew.append(m.group(1))
        if listing and LINT_LINE.match(line):
            violations.append(line.strip())
    return {"violations": violations, "files": grew}


# ---- the failure packet ------------------------------------------------------------------------
def capture(tekton: Tekton, run_name: str, status: dict, submission: dict, others: list[dict],
            label_prefix: str = "pac-ci.dev/") -> dict:
    """Everything the failed run can still tell, read now. `others`: the other pipeline runs
    of the same pull request and head (CI's retries)."""
    packet = {
        "schema": PACKET_SCHEMA, "captured_at": now(),
        "repository": submission["repository"], "work_item": submission["work_item"],
        "pull": submission["pull"], "pull_url": submission.get("url", ""), "head_sha": submission["head_sha"],
        "status": status, "pipeline_run": {"name": run_name, "namespace": tekton.ns},
        "tested": {}, "environment": {}, "tasks": [], "failed_tasks": [],
        "lint": None, "tests": None, "excerpts": {}, "missing": [], "retries": [],
    }
    run = tekton.pipeline_run(run_name)
    if run is None:
        packet["missing"].append(f"pipeline run {run_name} (pruned)")
        return packet
    cond, labels = _condition(run), run["metadata"].get("labels") or {}
    params = {p["name"]: str(p.get("value", "")) for p in (run.get("spec") or {}).get("params") or []}
    packet["pipeline_run"].update({
        "reason": cond.get("reason", ""), "message": cond.get("message", ""),
        "start": (run.get("status") or {}).get("startTime", ""),
        "completion": (run.get("status") or {}).get("completionTime", ""),
        "trigger": labels.get(f"{label_prefix}trigger", ""), "pipeline": labels.get("tekton.dev/pipeline", ""),
    })
    if params.get("head-sha") and params["head-sha"] != submission["head_sha"]:
        packet["missing"].append(f"the run tested {params['head-sha'][:12]}, not the head {submission['head_sha'][:12]}")
    task_runs = tekton.task_runs(run_name)
    packet["tested"]["base_ref"] = params.get("base-ref", "")
    for tr in task_runs:
        task, c = _task_of(tr), _condition(tr)
        res = _results(tr)
        packet["tasks"].append({"task": task, "taskrun": tr["metadata"]["name"], "status": c.get("status", ""),
                                "reason": c.get("reason", ""), "exit_codes": _exits(tr)})
        if task == "checkout":
            packet["tested"].update({"base_sha": res.get("base-sha", ""), "merge_sha": res.get("merge-sha", "")})
        elif task == "test-env":
            packet["environment"].update({"test_env_image": res.get("image", ""), "test_env_tag": res.get("tag", "")})
        elif task == "baseline":
            packet["environment"].update({"baseline_hit": res.get("hit", ""), "baseline_key": res.get("key", ""),
                                          "baseline_lookup": res.get("lookup", "")})
        if task in (VERDICT_TASK, LINT_TASK) and res.get("summary"):
            # tekton-ci keeps a compact summary as a task result: it outlives the pod and logs.
            summary = _summary(res["summary"])
            packet.setdefault("ci_summary", {})[task] = summary
            if task == VERDICT_TASK:
                packet["tests"] = tests_from_summary(summary)
            elif summary.get("violations") or summary.get("files"):
                packet["lint"] = {"violations": list(summary.get("violations") or []),
                                  "files": list(summary.get("files") or [])}
        if c.get("status") != "False":
            continue
        packet["failed_tasks"].append(task)
        pod = (tr.get("status") or {}).get("podName", "")
        for step in (tr.get("status") or {}).get("steps") or []:
            exit_code = (step.get("terminated") or {}).get("exitCode")
            if exit_code in (None, 0) and task not in (VERDICT_TASK, LINT_TASK):
                continue
            if step.get("name") == "gate":
                continue  # only carries the verdict's exit code; the verdict step has the output
            container = step.get("container") or f"step-{step.get('name', '')}"
            text = tekton.log(pod, container) if pod else None
            if text is None:
                if not packet.get("ci_summary", {}).get(task):
                    packet["missing"].append(f"log of {task}/{container} (pod deleted)")
                continue
            packet["excerpts"][f"{task}/{container}"] = sanitize(text)
            if task == VERDICT_TASK:
                parsed = parse_verdict(text)
                known = packet.get("tests") or {}
                if len(parsed["new_failures"]) >= len(known.get("new_failures") or []) or not known:
                    packet["tests"] = {**known, **{k: v for k, v in parsed.items() if v not in (None, "", [])}}
            elif task == LINT_TASK:
                parsed = parse_lint(text)
                if parsed["violations"] or not packet.get("lint"):
                    packet["lint"] = parsed
    packet["retries"] = [{"name": r["metadata"]["name"], "trigger": (r["metadata"].get("labels") or {}).get(f"{label_prefix}trigger", ""),
                          "reason": _condition(r).get("reason", "")} for r in others]
    packet["_retried_reason"] = retried_reason(run, task_runs)
    packet["_no_code_ran"] = no_code_ran(run, task_runs)
    return packet


def _summary(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def tests_from_summary(summary: dict) -> dict:
    """The verdict's summary result in the shape parse_verdict gives."""
    return {
        "new_failures": list(summary.get("new_failures") or []),
        "new_failures_total": int(summary.get("new_failures_total") or len(summary.get("new_failures") or [])),
        "flaky": [], "environment_dependent": [],
        "already_failing_on_base": summary.get("already_failing_on_base"), "fixed": summary.get("fixed"),
        "merge": json.dumps(summary["merge"]) if summary.get("merge") else "",
        "base": json.dumps(summary["base"]) if summary.get("base") else "",
        "did_not_complete": list(summary.get("problems") or []) if summary.get("state") == "did_not_complete" else [],
        "truncated": bool(summary.get("truncated")),
    }


def classify(packet: dict, waited_minutes: float = 0.0) -> tuple[str, str]:
    """(class, one-line reason) of a captured failure. Phase 1 reports it; nothing repairs."""
    retried = packet.pop("_retried_reason", "")
    no_code = packet.pop("_no_code_ran", "")
    if packet["missing"] and not packet["failed_tasks"]:
        return INCONCLUSIVE, "the CI run's records are gone; nothing shows what failed"
    if retried:
        auto = any(r["trigger"] == "infra-retry" for r in packet["retries"])
        if not auto and waited_minutes < RETRY_GRACE_MINUTES:
            return PENDING, f"CI retries this once on its own ({retried})"
        if no_code:
            return INFRASTRUCTURE, f"CI could not run the code ({no_code}), also after its retry" if auto else \
                f"CI could not run the code ({no_code})"
        return INCONCLUSIVE, (f"{retried}{', again after CI retried' if auto else ''}: a timeout, an eviction or "
                              "a dead test process can come from the code as well as the machine; diagnose first")
    failed = set(packet["failed_tasks"])
    tests, lint = packet.get("tests") or {}, packet.get("lint") or {}
    explained = set()
    if VERDICT_TASK in failed and tests.get("new_failures"):
        explained.add(VERDICT_TASK)
    if LINT_TASK in failed and lint.get("violations"):
        explained.add(LINT_TASK)
    if explained and failed <= explained | {"report-result"}:
        parts = []
        if VERDICT_TASK in explained:
            parts.append(f"{tests.get('new_failures_total') or len(tests['new_failures'])} test(s) newly failing")
        if LINT_TASK in explained:
            parts.append(f"{len(lint['violations'])} new lint violation(s)")
        return REGRESSION, " and ".join(parts) + " on the merge with the base"
    unexplained = sorted(failed - explained - {"report-result"})
    if "checkout" in failed:
        return INCONCLUSIVE, "checkout failed: the pull request may not merge cleanly into its base any more"
    if packet["missing"]:
        return INCONCLUSIVE, f"{', '.join(unexplained) or 'a task'} failed and its evidence is gone: " + "; ".join(packet["missing"])
    return INCONCLUSIVE, f"{', '.join(unexplained) or 'the run'} failed without a lint or test result to repair against"


def _context(packet: dict) -> tuple:
    env, tested = packet.get("environment") or {}, packet.get("tested") or {}
    return (env.get("test_env_image", ""), env.get("baseline_key", ""), tested.get("base_sha", ""))


def shared_with(packet: dict, others: list[tuple[int, dict]]) -> dict[str, list[int]]:
    """Newly failing test ids that also fail newly on other open pull requests tested in the
    same context (test environment, baseline and base commit): id -> [pull]. The same names
    are correlation, not proof of one cause; a different context isn't even that."""
    mine = set((packet.get("tests") or {}).get("new_failures") or [])
    here = _context(packet)
    if not mine or not all(here):
        return {}
    out: dict[str, list[int]] = {}
    for pull, other in others:
        if _context(other) != here:
            continue
        for test in mine & set((other.get("tests") or {}).get("new_failures") or []):
            out.setdefault(test, []).append(pull)
    return out


# ---- tracker text and field changes ------------------------------------------------------------
def _ids(title: str, ids: list[str], total: int | None = None) -> str:
    if not ids:
        return ""
    more = (total or len(ids)) - min(len(ids), SHOW)
    lines = "\n".join(f"- `{i}`" for i in ids[:SHOW])
    return f"\n\n**{title}**\n{lines}" + (f"\n- … and {more} more (attached packet)" if more > 0 else "")


NEXT = {
    REGRESSION: "Fix it on the pull request's branch. Intake won't start a fresh run for this item while "
                "the pull request is open and red: that would open a second pull request. Close the pull "
                "request to start over from the base instead.",
    SHARED: "The same tests fail newly, in the same environment and against the same baseline, on the "
            "pull requests named above. That is correlation, not proof of one cause: compare the failure "
            "output in the attached packets before choosing one shared fix over one per pull request.",
    INFRASTRUCTURE: "Nothing in the change was tested. Rerun CI when it is healthy again (label `pac-ci/rerun` "
                    "on the pull request), and nothing here needs a code change.",
    INCONCLUSIVE: "Diagnose before changing code: open the CI run, and rerun it (label `pac-ci/rerun`) if it "
                  "looks like the machine. Nothing is repaired automatically on this evidence.",
}


def failure_comment(sub: dict, packet: dict, cls: str, reason: str, shared: dict[str, list[int]]) -> str:
    st, run, tested = packet["status"], packet["pipeline_run"], packet["tested"]
    tests, lint = packet.get("tests") or {}, packet.get("lint") or {}
    head = f"CI **{st.get('state', 'failure')}** on pull request {sub.get('url') or '#' + str(sub['pull'])}: **{cls}**: {reason}."
    facts = [f"head `{packet['head_sha'][:12]}`"]
    if tested.get("base_sha"):
        facts.append(f"tested as the merge `{tested.get('merge_sha', '')[:12]}` into `{tested.get('base_ref') or 'base'}` "
                     f"at `{tested['base_sha'][:12]}`")
    if st.get("target_url"):
        facts.append(f"[CI run {run['name']}]({st['target_url']})")
    if st.get("description"):
        facts.append(f"status: {st['description']}")
    body = head + "\n\n" + " · ".join(facts)
    body += _ids("Newly failing tests", tests.get("new_failures") or [], tests.get("new_failures_total"))
    if lint.get("violations"):
        body += _ids("New lint violations", lint["violations"])
    if tests.get("did_not_complete"):
        body += _ids("Why the tests could not be judged", tests["did_not_complete"])
    if shared:
        pulls = sorted({p for ps in shared.values() for p in ps})
        body += (f"\n\n{len(shared)} of these also fail newly on pull request(s) "
                 f"{', '.join('#' + str(p) for p in pulls)}, tested in the same environment and baseline.")
    if sub.get("accepted_sha") and sub["accepted_sha"] != packet["head_sha"]:
        body += (f"\n\nThe head is no longer the reviewed commit `{sub['accepted_sha'][:12]}`: whatever CI says, "
                 "the changed code needs a review of its own before the item can be accepted.")
    if tests.get("already_failing_on_base") is not None:
        body += f"\n\nAlready failing on the base (not this change): {tests['already_failing_on_base']}."
    if packet["missing"]:
        body += "\n\nNot available: " + "; ".join(packet["missing"]) + "."
    body += f"\n\n{NEXT[cls]}\n\n_pac CI feedback; packet attached as ci-{run['name']}.json_"
    return body


def item_changes(item: dict, cls: str, criteria_met: bool, flagged_by_ci: bool = False) -> dict:
    """What a CI result changes on an item that no run is working on: {readiness, decision}.
    A failure takes the item out of review and flags it; a pass clears a flag CI feedback set
    itself (never the owner's) and, when every exit criterion was met, puts it in review."""
    if item.get("status") == "In progress":
        return {}
    if cls == PASSED:
        out = {"decision": False} if flagged_by_ci and item.get("decision_needed") else {}
        flagged = item.get("decision_needed") and not flagged_by_ci
        if criteria_met and item.get("readiness") == "LOCAL_READY" and not flagged:
            out["readiness"] = "REVIEW_READY"
        return out
    if cls in FAILURES:
        out = {"decision": True}
        if item.get("readiness") == "REVIEW_READY":
            out["readiness"] = "LOCAL_READY"
        return out
    return {}


def acceptance_holds(rec: dict) -> bool:
    """The review's acceptance applies to the head CI tested: every criterion was met, and the
    head is still the commit that was reviewed."""
    return bool(rec.get("criteria_met")) and bool(rec.get("accepted_sha")) and rec.get("accepted_sha") == rec.get("head_sha")


def current_by_item(records: list[dict]) -> dict[int, dict]:
    """Per item, its current submission: the newest open one not superseded."""
    out: dict[int, dict] = {}
    for rec in records:
        if rec.get("state") != "open" or rec.get("superseded_by"):
            continue
        best = out.get(rec["wp_id"])
        if best is None or (rec.get("opened_at", ""), rec["pull"]) > (best.get("opened_at", ""), best["pull"]):
            out[rec["wp_id"]] = rec
    return out


CRITERIA_MET = re.compile(r"^\*\*(\d+) of (\d+) met\*\*")


def criteria_all_met(criteria_status: str) -> bool:
    m = CRITERIA_MET.match(criteria_status or "")
    return bool(m) and m.group(1) == m.group(2) and int(m.group(2)) > 0


# ---- the store ---------------------------------------------------------------------------------
BRANCH = re.compile(r"^(?P<prefix>[A-Za-z0-9._-]+/)(?P<item>[a-z0-9][a-z0-9-]*)/(?P<run>[0-9a-f-]{6,})$")


def adoptable(head: str, prefix: str) -> tuple[str, str] | None:
    """(work item, run id) of a PAC branch ``<prefix><item>/<run>``, or None."""
    m = BRANCH.match(head or "")
    if not m or m.group("prefix") != prefix:
        return None
    return m.group("item").upper(), m.group("run")


class Store:
    """Submission records and failure packets as files under the state directory, written
    atomically, one record per pull request, locked while a pass works on it."""

    def __init__(self, state_dir: str):
        self.root = Path(state_dir)

    def _path(self, repository: str, pull: int) -> Path:
        return self.root / "submissions" / repository / f"pr-{int(pull)}.json"

    def packet_path(self, repository: str, pull: int, run: str) -> Path:
        return self.root / "ci-evidence" / repository / f"pr-{int(pull)}" / f"{run}.json"

    @staticmethod
    def _write(path: Path, data: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)

    def get(self, repository: str, pull: int) -> dict | None:
        path = self._path(repository, pull)
        return json.loads(path.read_text()) if path.is_file() else None

    def all(self, repository: str | None = None, state: str | None = "open") -> list[dict]:
        base = self.root / "submissions"
        dirs = [base / repository] if repository else (sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else [])
        out = []
        for d in dirs:
            for path in sorted(d.glob("pr-*.json")):
                rec = json.loads(path.read_text())
                if state is None or rec.get("state") == state:
                    out.append(rec)
        return out

    def register(self, rec: dict) -> dict:
        """Record a submission, or refresh an existing one's run, branch and head."""
        with self.locked(rec["repository"], rec["pull"]) as current:
            merged = {**new_record(), **(current or {}), **{k: v for k, v in rec.items() if v not in (None, "")}}
            merged["opened_at"] = merged["opened_at"] or now()
            self._write(self._path(rec["repository"], rec["pull"]), merged)
            return merged

    @contextmanager
    def locked(self, repository: str, pull: int):
        """The current record (or None) under an exclusive lock; a pass in the run and one in
        Intake never process the same pull request at once."""
        path = self._path(repository, pull)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield json.loads(path.read_text()) if path.is_file() else None
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def save(self, rec: dict):
        self._write(self._path(rec["repository"], rec["pull"]), rec)

    def save_packet(self, packet: dict) -> Path:
        path = self.packet_path(packet["repository"], packet["pull"], packet["pipeline_run"]["name"])
        self._write(path, packet)
        return path


def new_record() -> dict:
    return {"repository": "", "work_item": "", "wp_id": 0, "pull": 0, "url": "", "branch": "", "run_id": "",
            "head_sha": "", "opened_at": "", "state": "open", "adopted": False, "criteria_met": False,
            "accepted_sha": "", "superseded_by": 0,
            "ci": {"class": "", "state": "", "key": "", "since": "", "reason": "", "packet": ""},
            "processed": [], "incidents": [], "apply": "", "flagged": False}


def execution_key(head_sha: str, status: dict | None, dashboard: str) -> str:
    """One CI execution's result: head + pipeline run (or status id) + state."""
    if not status:
        return f"{head_sha}:none:"
    ref = run_of(status.get("target_url", ""), dashboard)
    return f"{head_sha}:{ref[1] if ref else 'status-' + str(status.get('id', 0))}:{status.get('state', '')}"
