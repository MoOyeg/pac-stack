"""The pull request's verdict and the compact `summary` results.

  verdict.py lint-summary   (task lint) the lint step's outcome as the lint task's summary
  verdict.py decide         (task test-verdict, finally) read everything the run left in
                            the workspace, write ci/reports/summary.json, the summary result
                            and ci/reports/verdict.exit (the gate's exit code)

Verdicts: pass, regression (tests fail on the merge that do not fail on the base,
ci.compare_base), fail (lint or tests fail, merge conflict, invalid pac.yaml),
infrastructure (no code ran: checkout could not fetch, a task could not start),
inconclusive (the run cannot be judged: setup failed, the test process was killed,
the report is missing or contradicts the exit code).

Gate exit codes (test-verdict): 0, or 1 when tests fail, or 2 when the test run did
not complete (the poller retries that once). Failures already shown by an earlier
task (checkout, config, lint) do not fail the gate a second time.
"""
import glob
import json
import os
import pathlib
import re
import sys
import xml.etree.ElementTree as ET

RESULT_BYTES = 3000          # Tekton keeps ~4 KB of results per task
ITEM_CHARS = 300
JUNIT_FILE_BYTES = 20 * 1024 * 1024
JUNIT_TOTAL_BYTES = 100 * 1024 * 1024
SHOW = 40
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOCATION = re.compile(r"^\s*([^\s:]+\.[A-Za-z0-9]+|[^\s:]*/[^\s:]+):(\d+)(?::(\d+))?\b")
BAD = ("failed", "error")
RANK = {"passed": 0, "skipped": 0, "failed": 2, "error": 3}


# ---- inputs -------------------------------------------------------------------------------------
def read_int(path):
    try:
        text = pathlib.Path(path).read_text().strip()
    except OSError:
        return None
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def read_text(path, limit=1 << 20):
    try:
        with open(path, "rb") as stream:
            return stream.read(limit).decode(errors="replace")
    except OSError:
        return None


def parse_junit(paths):
    """({test id: passed|skipped|failed|error}, error) from JUnit XML files.
    The id is `classname::name` (or `file::name`, or `name`); the worst outcome wins."""
    results, total = {}, 0
    if not paths:
        return None, "no JUnit report was found"
    for path in paths:
        size = os.path.getsize(path)
        total += size
        if size > JUNIT_FILE_BYTES or total > JUNIT_TOTAL_BYTES:
            return None, f"JUnit report too large ({os.path.basename(path)})"
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as exc:
            return None, f"JUnit report {os.path.basename(path)} is not valid XML ({exc})"
        for case in root.iter("testcase"):
            name = case.get("name") or "?"
            scope = case.get("classname") or case.get("file") or ""
            test_id = f"{scope}::{name}" if scope else name
            tags = {child.tag for child in case}
            outcome = ("error" if "error" in tags else "failed" if "failure" in tags
                       else "skipped" if "skipped" in tags else "passed")
            if RANK[outcome] >= RANK.get(results.get(test_id, "passed"), 0):
                results[test_id] = outcome
    return results, None


def counts(results):
    return {o: sum(1 for v in results.values() if v == o) for o in ("passed", "failed", "error", "skipped")}


def findings(log):
    """(violations, files): lines that name a location (path:line), else the last lines."""
    lines = [ANSI.sub("", line).rstrip() for line in (log or "").splitlines()]
    located, files = [], []
    for line in lines:
        m = LOCATION.match(line)
        if m:
            located.append(line.strip())
            if m.group(1) not in files:
                files.append(m.group(1))
    if located:
        return located, files
    return [line.strip() for line in lines if line.strip()][-20:], []


def tree_facts(reports, tree, junit_pattern):
    setup = read_int(reports / f"{tree}.setup.exit")
    rc = read_int(reports / f"{tree}.exit")
    junit, junit_error = None, None
    if junit_pattern and rc is not None:
        paths = sorted(p for p in glob.glob(str(reports / f"{tree}.junit" / "*")) if os.path.isfile(p))
        junit, junit_error = parse_junit(paths)
    return {"setup_exit": setup, "exit": rc, "junit": junit, "junit_error": junit_error}


def gather(w, environ):
    w = pathlib.Path(w)
    ci, reports = w / "ci", w / "ci" / "reports"
    try:
        checkout = json.loads((ci / "checkout.json").read_text())
    except (OSError, ValueError):
        checkout = {}
    checkout["detail"] = (read_text(ci / "checkout.txt") or "").strip()[:1000]
    checkout["conflicts"] = [x for x in (read_text(ci / "checkout-conflicts.txt") or "").splitlines() if x][:50]
    try:
        config = json.loads((ci / "config.json").read_text())
    except (OSError, ValueError):
        config = None
    pattern = (config or {}).get("junit", "")
    lint_log = read_text(reports / "lint.log", 256 * 1024)
    return {
        "repo": environ.get("REPO", ""), "pr": environ.get("PR_NUMBER", ""),
        "head_sha": environ.get("HEAD_SHA", ""), "base_ref": environ.get("BASE_REF", ""),
        "statuses": {k: environ.get(f"{k.upper().replace('-', '_')}_STATUS", "") for k in
                     ("checkout", "config", "lint", "tests-merge", "tests-base")},
        "checkout": checkout,
        "config": config,
        "config_error": (read_text(reports / "config-error.txt") or "").strip()[:1000] or None,
        "lint": {"setup_exit": read_int(reports / "lint.setup.exit"), "exit": read_int(reports / "lint.exit"),
                 "log": lint_log},
        "merge": tree_facts(reports, "merge", pattern),
        "base": tree_facts(reports, "base", pattern) if (reports / "base.exit").exists()
        or (reports / "base.setup.exit").exists() else None,
    }


# ---- decision -----------------------------------------------------------------------------------
def lint_state(f):
    cfg, lint, status = f["config"] or {}, f["lint"], f["statuses"].get("lint", "")
    if not cfg.get("lint"):
        return {"state": "skipped"}
    out = {"setup_exit": lint["setup_exit"], "exit": lint["exit"]}
    if lint["setup_exit"] not in (None, 0):
        return {**out, "state": "error", "problem": f"lint setup exited {lint['setup_exit']}"}
    if lint["exit"] is None:
        return {**out, "state": "error", "problem": f"lint recorded no exit code (task {status or 'not run'})"}
    if lint["exit"] == 0:
        return {**out, "state": "passed"}
    violations, files = findings(lint["log"])
    return {**out, "state": "failed", "violations": violations, "files": files}


def tests_state(f):
    """dict: verdict, state, gate, reason, failing ids, problems and counts of the test run."""
    cfg, m, status = f["config"], f["merge"], f["statuses"].get("tests-merge", "")
    dnc = lambda reason, gate=2: {"verdict": "inconclusive", "state": "did_not_complete",
                                  "gate": gate, "reason": reason, "problems": [reason]}
    if m["setup_exit"] not in (None, 0):
        return dnc(f"setup exited {m['setup_exit']} before the tests ran")
    rc = m["exit"]
    if rc is None:
        if status == "Failed":
            return dnc("the tests-merge task did not finish (evicted, timed out or could not start)", 0)
        return dnc(f"the tests recorded no exit code (tests-merge {status or 'not run'})")
    if rc >= 128 or rc < 0:
        return dnc(f"the test command was killed (exit {rc}; 128+n is signal n)")
    out = {"exit": rc}
    if not cfg.get("junit"):
        if rc == 0:
            return {**out, "verdict": "pass", "state": "passed", "gate": 0, "reason": "tests passed"}
        return {**out, "verdict": "fail", "state": "failed", "gate": 1, "reason": f"the test command exited {rc}",
                "problems": [f"the test command exited {rc}; set ci.junit to name the failing tests"]}
    results = m["junit"]
    if results is None:
        if rc == 0:
            return {**out, "verdict": "pass", "state": "passed", "gate": 0, "reason": "tests passed",
                    "problems": [f"ci.junit: {m['junit_error']}"]}
        return dnc(f"the test command exited {rc} and {m['junit_error']}")
    out["merge"] = counts(results)
    failing = sorted(k for k, v in results.items() if v in BAD)
    if rc == 0:
        if failing:
            return {**out, **dnc(f"the test command exited 0 but the report lists {len(failing)} failure(s)")}
        return {**out, "verdict": "pass", "state": "passed", "gate": 0, "reason": "tests passed"}
    if not failing:
        return {**out, **dnc(f"the test command exited {rc} but the report lists no failing test")}
    if not cfg.get("compare_base"):
        return {**out, "verdict": "fail", "state": "failed", "gate": 1, "failing": failing,
                "reason": f"{len(failing)} test(s) failing"}
    b = f["base"]
    why_not = None
    if b is None:
        why_not = f"the base was not tested (tests-base {f['statuses'].get('tests-base') or 'not run'})"
    elif b["setup_exit"] not in (None, 0):
        why_not = f"setup on the base exited {b['setup_exit']}"
    elif b["exit"] is None or b["exit"] >= 128 or b["exit"] < 0:
        why_not = f"the base test run did not complete (exit {b['exit']})"
    elif b["junit"] is None:
        why_not = f"base: {b['junit_error']}"
    if why_not:
        return {**out, "verdict": "fail", "state": "failed", "gate": 1, "failing": failing,
                "reason": f"{len(failing)} test(s) failing; not compared with the base",
                "problems": [f"base comparison unavailable: {why_not}"]}
    base = b["junit"]
    base_failing = {k for k, v in base.items() if v in BAD}
    new = [t for t in failing if t not in base_failing]
    out.update(base=counts(base), base_exit=b["exit"],
               already_failing_on_base=len(set(failing) & base_failing),
               fixed=sum(1 for t in base_failing if results.get(t) == "passed"))
    if new:
        return {**out, "verdict": "regression", "state": "failed", "gate": 1, "failing": new,
                "reason": f"{len(new)} test(s) newly failing"}
    return {**out, "verdict": "pass", "state": "passed", "gate": 0,
            "reason": f"no new failures ({out['already_failing_on_base']} also failing on the base)"}


def decide(f):
    """(full summary, gate exit code)."""
    s = {"v": 1, "verdict": "", "reason": "", "state": "not_run", "exit": 0,
         "repo": f["repo"], "pr": f["pr"], "base_ref": f["base_ref"], "head_sha": f["head_sha"],
         "base_sha": "", "merge_sha": "", "exit_codes": {}, "problems": [], "new_failures": [],
         "new_failures_total": 0, "lint": {"state": "not_run"}}
    co, st = f["checkout"], f["statuses"]

    def done(verdict, reason, gate=0, problems=()):
        s.update(verdict=verdict, reason=reason, exit=gate)
        s["problems"] += [p for p in problems if p]
        return s, gate

    if not co.get("ok"):
        kind = co.get("failure") or ""
        detail = co.get("detail", "")
        if kind == "conflict":
            return done("fail", f"does not merge cleanly into {f['base_ref']}",
                        problems=[f"conflicting files: {', '.join(co['conflicts'])}" if co["conflicts"] else detail])
        if kind == "moved":
            return done("inconclusive", "the commit is no longer part of the pull request; its new head gets a run",
                        problems=[detail])
        if kind == "invalid":
            return done("inconclusive", "invalid run parameters", problems=[detail])
        status = st.get("checkout") or "not run"
        return done("infrastructure", f"checkout could not fetch the pull request (checkout {status})",
                    problems=[detail])
    s.update(base_sha=co.get("base_sha", ""), merge_sha=co.get("merge_sha", ""))
    if f["config_error"]:
        return done("fail", "pac.yaml ci: section is invalid", problems=[f["config_error"]])
    if not f["config"]:
        return done("infrastructure", f"the config task did not run (config {st.get('config') or 'not run'})")

    lint = lint_state(f)
    s["lint"] = {k: v for k, v in lint.items() if k != "problem"}
    if lint.get("setup_exit") is not None:
        s["exit_codes"]["lint_setup"] = lint["setup_exit"]
    if lint.get("exit") is not None:
        s["exit_codes"]["lint"] = lint["exit"]
    tests = tests_state(f)
    for key, src in (("setup", "setup_exit"), ("test", "exit")):
        if f["merge"].get(src) is not None:
            s["exit_codes"][key] = f["merge"][src]
    if f["base"]:
        for key, src in (("base_setup", "setup_exit"), ("base_test", "exit")):
            if f["base"].get(src) is not None:
                s["exit_codes"][key] = f["base"][src]
    for key in ("merge", "base", "already_failing_on_base", "fixed"):
        if key in tests:
            s[key] = tests[key]
    s["state"] = tests["state"]
    s["new_failures"] = tests.get("failing", [])
    s["new_failures_total"] = len(s["new_failures"])
    problems = list(tests.get("problems", [])) + ([lint["problem"]] if lint.get("problem") else [])
    if s["state"] == "did_not_complete":
        s["problems"] += problems
        problems = []
    verdict, reason = tests["verdict"], tests["reason"]
    lint_note = ""
    if lint["state"] == "failed":
        lint_note = f"lint failed ({len(lint['violations'])} finding(s))"
    elif lint["state"] == "error":
        lint_note = "lint could not run"
    if verdict == "pass" and lint["state"] == "failed":
        verdict, reason = "fail", lint_note
    elif verdict == "pass" and lint["state"] == "error":
        verdict, reason = "inconclusive", lint_note
    elif lint_note:
        reason = f"{reason}; {lint_note}"
    elif verdict == "pass" and lint["state"] == "passed":
        reason = f"lint passed; {reason}"
    return done(verdict, reason, tests["gate"], problems)


# ---- the bounded result -------------------------------------------------------------------------
def compact(summary, limit=RESULT_BYTES):
    """The summary within `limit` bytes of JSON: lists are filled item by item (each item at
    most ITEM_CHARS), problems first, then new failures, then lint findings; `truncated` is
    set when anything was left out."""
    body = json.loads(json.dumps(summary))
    lint = body.get("lint") or {}
    pools = [("problems", body.get("problems") or [], body),
             ("new_failures", body.get("new_failures") or [], body),
             ("violations", lint.get("violations") or [], lint),
             ("files", lint.get("files") or [], lint)]
    if "violations" in lint:
        lint["violations_total"] = len(lint["violations"])
    for key, _, owner in pools:
        if key in owner:
            owner[key] = []
    if len(json.dumps(body)) > limit:      # scalars alone too big: keep only the essentials
        body = {k: body.get(k) for k in ("v", "verdict", "state", "exit", "head_sha", "base_sha", "merge_sha")}
        body.update(reason=str(summary.get("reason", ""))[:ITEM_CHARS], truncated=True)
        return body
    truncated = False
    for key, items, owner in pools:
        for item in items:
            item = str(item)[:ITEM_CHARS]
            owner[key].append(item)
            if len(json.dumps(body)) > limit - 20:
                owner[key].pop()
                truncated = True
                break
    if truncated:
        body["truncated"] = True
    return body


def report(summary):
    """Human-readable output in the shape PAC's log parser reads."""
    print(f"verdict: {summary['verdict']}: {summary['reason']}")
    if summary.get("merge"):
        print(f"merge: {json.dumps(summary['merge'])}")
    if summary.get("base"):
        print(f"base:  {json.dumps(summary['base'])}")
    if summary.get("already_failing_on_base") is not None:
        print(f"already failing on the base (not blocking): {summary['already_failing_on_base']}")
    if summary.get("fixed") is not None:
        print(f"fixed by this pull request: {summary['fixed']}")
    if summary.get("state") == "did_not_complete":
        print("DID NOT COMPLETE: the test run cannot be judged.")
        for p in summary.get("problems") or []:
            print(f"  - {p}")
    elif summary.get("problems"):
        print("notes:")
        for p in summary["problems"]:
            print(f"  * {p}")
    failing = summary.get("new_failures") or []
    if failing:
        print(f"\nNEW FAILURES: {len(failing)}")
        for t in failing[:SHOW]:
            print(f"  {t}")
        if len(failing) > SHOW:
            print(f"  ... and {len(failing) - SHOW} more (ci/reports/summary.json)")
    lint = summary.get("lint") or {}
    if lint.get("state") == "failed":
        print(f"\nlint: {len(lint.get('violations') or [])} finding(s)")
        for v in (lint.get("violations") or [])[:SHOW]:
            print(f"    {v}")


def lint_summary(w, result_path):
    reports = pathlib.Path(w) / "ci" / "reports"
    setup, rc = read_int(reports / "lint.setup.exit"), read_int(reports / "lint.exit")
    body = {"v": 1, "exit": rc}
    if setup not in (None, 0):
        body.update(state="error", problems=[f"lint setup exited {setup}"])
        body["exit"] = setup
    elif rc is None:
        body.update(state="error", problems=["lint recorded no exit code"])
    elif rc == 0:
        body.update(state="passed")
    else:
        violations, files = findings(read_text(reports / "lint.log", 256 * 1024))
        body.update(state="failed", new=len(violations), files=files[:20], violations=[],
                    violations_total=len(violations))
        for v in violations:
            body["violations"].append(v[:ITEM_CHARS])
            if len(json.dumps(body)) > RESULT_BYTES - 20:
                body["violations"].pop()
                body["truncated"] = True
                break
    pathlib.Path(result_path).write_text(json.dumps(body))
    print(json.dumps(body)[:2000])
    return 0


def main(argv):
    mode = argv[1] if len(argv) > 1 else ""
    w = os.environ.get("W", ".")
    result = os.environ.get("SUMMARY_RESULT", "/dev/null")
    if mode == "lint-summary":
        return lint_summary(w, result)
    if mode != "decide":
        print(__doc__)
        return 64
    reports = pathlib.Path(w) / "ci" / "reports"
    try:
        reports.mkdir(parents=True, exist_ok=True)
        summary, gate = decide(gather(w, os.environ))
    except Exception as exc:  # noqa: BLE001 - the result must always be written
        summary = {"v": 1, "verdict": "inconclusive", "reason": "the verdict could not be computed",
                   "state": "did_not_complete", "exit": 2, "head_sha": os.environ.get("HEAD_SHA", ""),
                   "problems": [f"{type(exc).__name__}: {exc}"[:ITEM_CHARS]]}
        gate = 2
    try:
        (reports / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        (reports / "verdict.exit").write_text(str(gate))
    except OSError as exc:
        print(f"could not write the reports: {exc}")
    pathlib.Path(result).write_text(json.dumps(compact(summary)))
    report(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
