"""verdict.py: JUnit parsing, the decision, and the bounded summary result."""
import json

import pytest
import verdict

SHA = "a" * 40


def junit(tmp_path, name, cases):
    body = "".join(
        f'<testcase classname="{c}" name="{n}">' + {"passed": "", "failed": "<failure/>", "error": "<error/>",
                                                     "skipped": "<skipped/>"}[o] + "</testcase>"
        for c, n, o in cases)
    path = tmp_path / name
    path.write_text(f'<testsuites><testsuite name="s">{body}</testsuite></testsuites>')
    return str(path)


def facts(**over):
    f = {"repo": "o/r", "pr": "7", "head_sha": SHA, "base_ref": "main",
         "statuses": {"checkout": "Succeeded", "config": "Succeeded", "lint": "None",
                      "tests-merge": "Succeeded", "tests-base": "None"},
         "checkout": {"ok": True, "base_sha": "b" * 40, "merge_sha": "c" * 40, "detail": "", "conflicts": []},
         "config": {"image": "img", "setup": "", "lint": "", "test": "pytest", "junit": "", "compare_base": False},
         "config_error": None,
         "lint": {"setup_exit": None, "exit": None, "log": None},
         "merge": {"setup_exit": None, "exit": 0, "junit": None, "junit_error": None},
         "base": None}
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(f.get(k), dict):
            f[k] = {**f[k], **v}
        else:
            f[k] = v
    return f


def test_parse_junit_worst_outcome_wins(tmp_path):
    a = junit(tmp_path, "a.xml", [("t.m", "x", "passed"), ("t.m", "y", "failed"), ("t.m", "z", "skipped")])
    b = junit(tmp_path, "b.xml", [("t.m", "x", "error")])
    results, error = verdict.parse_junit([a, b])
    assert error is None
    assert results == {"t.m::x": "error", "t.m::y": "failed", "t.m::z": "skipped"}


def test_parse_junit_missing_or_invalid(tmp_path):
    assert verdict.parse_junit([])[0] is None
    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuite>")
    results, error = verdict.parse_junit([str(bad)])
    assert results is None and "not valid XML" in error


def test_pass_without_junit():
    s, gate = verdict.decide(facts())
    assert (s["verdict"], s["state"], gate) == ("pass", "passed", 0)
    assert s["base_sha"] == "b" * 40 and s["merge_sha"] == "c" * 40 and s["head_sha"] == SHA


def test_fail_without_junit_names_no_tests():
    s, gate = verdict.decide(facts(merge={"exit": 1}))
    assert (s["verdict"], gate) == ("fail", 1)
    assert s["new_failures"] == [] and s["exit_codes"]["test"] == 1


def test_fail_with_junit_lists_failing_ids():
    f = facts(config={"junit": "report.xml"},
              merge={"exit": 1, "junit": {"t::a": "failed", "t::b": "passed", "t::c": "error"}})
    s, gate = verdict.decide(f)
    assert (s["verdict"], s["state"], gate) == ("fail", "failed", 1)
    assert s["new_failures"] == ["t::a", "t::c"] and s["new_failures_total"] == 2
    assert s["merge"] == {"passed": 1, "failed": 1, "error": 1, "skipped": 0}


def test_compare_base_regression_and_preexisting():
    f = facts(config={"junit": "r.xml", "compare_base": True},
              merge={"exit": 1, "junit": {"t::old": "failed", "t::new": "failed", "t::fixed": "passed"}},
              base={"setup_exit": None, "exit": 1, "junit": {"t::old": "failed", "t::fixed": "failed"},
                    "junit_error": None})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("regression", 1)
    assert s["new_failures"] == ["t::new"]
    assert s["already_failing_on_base"] == 1 and s["fixed"] == 1
    assert s["exit_codes"]["base_test"] == 1


def test_compare_base_only_preexisting_failures_pass():
    f = facts(config={"junit": "r.xml", "compare_base": True},
              merge={"exit": 1, "junit": {"t::old": "failed"}},
              base={"setup_exit": None, "exit": 1, "junit": {"t::old": "failed"}, "junit_error": None})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("pass", 0)
    assert s["already_failing_on_base"] == 1


def test_compare_base_unusable_base_fails_conservatively():
    f = facts(config={"junit": "r.xml", "compare_base": True},
              merge={"exit": 1, "junit": {"t::x": "failed"}},
              base={"setup_exit": 3, "exit": None, "junit": None, "junit_error": None})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("fail", 1)
    assert s["new_failures"] == ["t::x"]
    assert any("base comparison unavailable" in p for p in s["problems"])


@pytest.mark.parametrize("merge, why", [
    ({"setup_exit": 1, "exit": None}, "setup exited 1"),
    ({"exit": 137}, "killed"),
    ({"exit": None}, "no exit code"),
])
def test_did_not_complete_gates_2(merge, why):
    s, gate = verdict.decide(facts(merge=merge))
    assert (s["verdict"], s["state"], gate) == ("inconclusive", "did_not_complete", 2)
    assert any(why in p for p in s["problems"])


def test_junit_contradicting_exit_code_did_not_complete():
    f = facts(config={"junit": "r.xml"}, merge={"exit": 0, "junit": {"t::a": "failed"}})
    assert verdict.decide(f)[1] == 2
    f = facts(config={"junit": "r.xml"}, merge={"exit": 1, "junit": {"t::a": "passed"}})
    assert verdict.decide(f)[1] == 2
    f = facts(config={"junit": "r.xml"}, merge={"exit": 1, "junit": None, "junit_error": "no JUnit report was found"})
    s, gate = verdict.decide(f)
    assert gate == 2 and "no JUnit report" in s["reason"]


def test_crashed_test_task_does_not_fail_the_gate_twice():
    f = facts(statuses={"checkout": "Succeeded", "config": "Succeeded", "lint": "None",
                        "tests-merge": "Failed", "tests-base": "None"}, merge={"exit": None})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("inconclusive", 0)


@pytest.mark.parametrize("checkout, expected", [
    ({"ok": False, "failure": "conflict", "conflicts": ["a.py", "b.py"]}, "fail"),
    ({"ok": False, "failure": "moved"}, "inconclusive"),
    ({"ok": False, "failure": "fetch"}, "infrastructure"),
    ({}, "infrastructure"),
])
def test_checkout_failures(checkout, expected):
    co = {"detail": "", "conflicts": [], **checkout}
    s, gate = verdict.decide(facts(checkout=co, config=None, merge={"exit": None}))
    assert (s["verdict"], gate) == (expected, 0)
    if checkout.get("failure") == "conflict":
        assert "a.py, b.py" in s["problems"][0]


def test_invalid_config_is_fail_missing_config_is_infrastructure():
    s, _ = verdict.decide(facts(config=None, config_error="ci.test is required"))
    assert s["verdict"] == "fail" and "ci.test is required" in s["problems"]
    s, _ = verdict.decide(facts(config=None, config_error=None))
    assert s["verdict"] == "infrastructure"


def test_lint_failure_with_passing_tests_is_fail_but_gate_0():
    log = "src/a.py:3:1: E501 line too long\nFound 1 error.\n"
    f = facts(config={"lint": "ruff check ."}, lint={"setup_exit": None, "exit": 1, "log": log})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("fail", 0)
    assert s["lint"]["state"] == "failed"
    assert s["lint"]["violations"] == ["src/a.py:3:1: E501 line too long"]
    assert s["lint"]["files"] == ["src/a.py"]
    assert s["exit_codes"]["lint"] == 1


def test_lint_and_regression_combined():
    f = facts(config={"lint": "x", "junit": "r.xml"}, lint={"setup_exit": None, "exit": 2, "log": "boom"},
              merge={"exit": 1, "junit": {"t::a": "failed"}})
    s, gate = verdict.decide(f)
    assert (s["verdict"], gate) == ("fail", 1)
    assert "lint failed" in s["reason"]


def test_findings_fall_back_to_last_lines():
    violations, files = verdict.findings("\x1b[31mone\x1b[0m\n\ntwo\n")
    assert violations == ["one", "two"] and files == []


def test_compact_is_bounded_and_marks_truncation():
    f = facts(config={"junit": "r.xml", "lint": "x"},
              lint={"setup_exit": None, "exit": 1, "log": "\n".join(f"pkg/m{i}.py:{i}:1 E1 msg" for i in range(500))},
              merge={"exit": 1, "junit": {f"tests/test_mod.py::test_{i}_" + "x" * 400: "failed" for i in range(500)}})
    s, _ = verdict.decide(f)
    body = verdict.compact(s)
    assert len(json.dumps(body)) <= verdict.RESULT_BYTES
    assert body["truncated"] is True
    assert body["new_failures_total"] == 500
    assert 0 < len(body["new_failures"]) < 500
    assert all(len(x) <= verdict.ITEM_CHARS for x in body["new_failures"])
    assert body["lint"]["violations_total"] == 500


def test_compact_small_summary_unchanged():
    s, _ = verdict.decide(facts())
    body = verdict.compact(s)
    assert "truncated" not in body
    assert body["verdict"] == "pass"


def test_summary_shape_matches_pac_consumer():
    """The keys PAC's ci_feedback.tests_from_summary reads, with the types it expects."""
    f = facts(config={"junit": "r.xml", "compare_base": True},
              merge={"exit": 1, "junit": {"t::new": "failed"}},
              base={"setup_exit": None, "exit": 0, "junit": {"t::new": "passed"}, "junit_error": None})
    body = verdict.compact(verdict.decide(f)[0])
    assert isinstance(body["new_failures"], list)
    assert int(body["new_failures_total"]) == 1
    assert isinstance(body["merge"], dict) and isinstance(body["base"], dict)
    assert isinstance(body["already_failing_on_base"], int) and isinstance(body["fixed"], int)
    assert body["state"] in ("passed", "failed", "did_not_complete", "not_run")
    assert body["verdict"] in ("pass", "regression", "fail", "infrastructure", "inconclusive")


def test_gather_reads_the_workspace(tmp_path, monkeypatch):
    ci = tmp_path / "ci"
    reports = ci / "reports"
    (reports / "merge.junit").mkdir(parents=True)
    (ci / "checkout.json").write_text(json.dumps({"ok": True, "base_sha": "b" * 40, "merge_sha": "c" * 40}))
    (ci / "config.json").write_text(json.dumps({"image": "i", "setup": "", "lint": "", "test": "t",
                                                "junit": "r.xml", "compare_base": False}))
    (reports / "merge.exit").write_text("1")
    junit(reports / "merge.junit", "1.xml", [("t", "a", "failed")])
    env = {"REPO": "o/r", "PR_NUMBER": "7", "HEAD_SHA": SHA, "BASE_REF": "main", "TESTS_MERGE_STATUS": "Succeeded"}
    f = verdict.gather(tmp_path, env)
    assert f["merge"]["junit"] == {"t::a": "failed"}
    assert f["statuses"]["tests-merge"] == "Succeeded"
    result = tmp_path / "result"
    monkeypatch.setenv("W", str(tmp_path))
    monkeypatch.setenv("SUMMARY_RESULT", str(result))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert verdict.main(["verdict.py", "decide"]) == 0
    assert json.loads(result.read_text())["new_failures"] == ["t::a"]
    assert (reports / "verdict.exit").read_text() == "1"


def test_decide_never_raises_out_of_main(tmp_path, monkeypatch):
    monkeypatch.setenv("W", str(tmp_path))
    result = tmp_path / "result"
    monkeypatch.setenv("SUMMARY_RESULT", str(result))
    monkeypatch.setattr(verdict, "gather", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    assert verdict.main(["verdict.py", "decide"]) == 0
    body = json.loads(result.read_text())
    assert body["verdict"] == "inconclusive" and body["exit"] == 2
    assert (tmp_path / "ci" / "reports" / "verdict.exit").read_text() == "2"


def test_lint_summary_result(tmp_path):
    reports = tmp_path / "ci" / "reports"
    reports.mkdir(parents=True)
    (reports / "lint.exit").write_text("1")
    (reports / "lint.log").write_text("\n".join(f"a/b{i}.py:{i}:2: W1 " + "m" * 100 for i in range(200)))
    out = tmp_path / "summary"
    verdict.lint_summary(tmp_path, out)
    body = json.loads(out.read_text())
    assert body["state"] == "failed" and body["truncated"] is True
    assert body["violations_total"] == 200 and len(json.dumps(body)) <= verdict.RESULT_BYTES
    assert body["files"][0] == "a/b0.py"
    (reports / "lint.exit").unlink()
    (reports / "lint.setup.exit").write_text("2")
    verdict.lint_summary(tmp_path, out)
    body = json.loads(out.read_text())
    assert body["state"] == "error" and not body.get("violations")
