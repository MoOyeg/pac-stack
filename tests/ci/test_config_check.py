"""config_check.py: the pac.yaml ci: schema."""
import json

import config_check as cc
import gitea_status
import pytest

IMG = "docker.io/library/python:3.12-slim@sha256:" + "0" * 64


def test_minimal_valid():
    cfg, errors, warnings = cc.normalize({"image": IMG, "test": "pytest -q"})
    assert errors == [] and warnings == []
    assert cfg == {"image": IMG, "setup": "", "lint": "", "test": "pytest -q", "junit": "", "compare_base": False}


def test_lists_are_joined_and_pac_keys_ignored_silently():
    cfg, errors, warnings = cc.normalize({"image": IMG, "setup": ["pip install -r r.txt", "pip install ."],
                                          "test": ["pytest"], "required_status": "pac-ci/x", "wait_minutes": 5,
                                          "other": 1})
    assert cfg["setup"] == "pip install -r r.txt\npip install ."
    assert errors == [] and warnings == ["ci.other is not a pac-ci key; ignored"]


@pytest.mark.parametrize("section, message", [
    (None, "no ci: section"),
    ([], "must be a mapping"),
    ({"test": "x"}, "ci.image is required"),
    ({"image": "bad image", "test": "x"}, "ci.image is required"),
    ({"image": IMG}, "ci.test is required"),
    ({"image": IMG, "test": "x", "compare_base": True}, "needs ci.junit"),
    ({"image": IMG, "test": "x", "compare_base": "yes"}, "true or false"),
    ({"image": IMG, "test": "x", "junit": "/abs.xml"}, "relative path"),
    ({"image": IMG, "test": "x", "junit": "../up.xml"}, "relative path"),
    ({"image": IMG, "test": "x", "junit": "a b.xml"}, "relative path"),
    ({"image": IMG, "test": 3}, "string or a list"),
])
def test_errors(section, message):
    _, errors, _ = cc.normalize(section)
    assert any(message in e for e in errors), errors


def test_unpinned_image_warns():
    _, errors, warnings = cc.normalize({"image": "python:3.12", "test": "x"})
    assert errors == [] and "not pinned by digest" in warnings[0]


def test_main_writes_commands_and_results(tmp_path, monkeypatch):
    ci = tmp_path / "ci"
    (ci / "reports").mkdir(parents=True)
    (ci / "pac-ci.json").write_text(json.dumps({"image": IMG, "lint": "ruff check .", "test": "pytest",
                                                "junit": "build/*.xml", "compare_base": True}))
    results = {k: tmp_path / k for k in ("IMAGE_RESULT", "LINT_RESULT", "COMPARE_RESULT")}
    monkeypatch.setenv("W", str(tmp_path))
    for k, v in results.items():
        monkeypatch.setenv(k, str(v))
    assert cc.main() == 0
    assert (ci / "cmd" / "lint.sh").read_text() == "ruff check .\n"
    assert (ci / "cmd" / "setup.sh").read_text() == ""
    assert (ci / "junit-pattern").read_text() == "build/*.xml"
    assert [results[k].read_text() for k in ("IMAGE_RESULT", "LINT_RESULT", "COMPARE_RESULT")] == [IMG, "true", "true"]


def test_main_reports_yq_error(tmp_path, monkeypatch):
    ci = tmp_path / "ci"
    (ci / "reports").mkdir(parents=True)
    (ci / "pac-ci.error").write_text("pac.yaml not found at the repository root\n")
    monkeypatch.setenv("W", str(tmp_path))
    assert cc.main() == 1
    assert "not found" in (ci / "reports" / "config-error.txt").read_text()


@pytest.mark.parametrize("summary, state", [
    ({"verdict": "pass", "reason": "ok"}, "success"),
    ({"verdict": "regression", "reason": "1 test"}, "failure"),
    ({"verdict": "fail", "reason": "lint"}, "failure"),
    ({"verdict": "inconclusive", "reason": "?"}, "failure"),
    ({"verdict": "infrastructure", "reason": "fetch"}, "error"),
    (None, "error"),
])
def test_status_mapping(summary, state):
    assert gitea_status.final_state(summary)[0] == state
