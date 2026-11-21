"""Validate the tested repository's pac.yaml `ci:` section (task `config`).

The yq step converts `.ci` of repo/pac.yaml to ci/pac-ci.json (or writes
ci/pac-ci.error). This writes:
  ci/config.json                 the normalized section
  ci/cmd/{setup,lint,test}.sh    the commands, run with `sh -e` in the tree's root
  ci/junit-pattern               the JUnit report path or glob (may be empty)
and the task results image, lint and compare-base. An invalid section writes
ci/reports/config-error.txt and exits 1.
"""
import json
import os
import pathlib
import re
import sys

IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}")
JUNIT_RE = re.compile(r"[A-Za-z0-9._/*?\[\]+-]{1,256}")
KNOWN = {"image", "setup", "lint", "test", "junit", "compare_base",
         # read by PAC itself
         "required_status", "wait_minutes", "dashboard"}


def _command(value, key, errors):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return "\n".join(v.strip() for v in value if v.strip())
    errors.append(f"ci.{key} must be a string or a list of strings")
    return ""


def normalize(section):
    """(config, errors, warnings) for the raw `ci:` mapping."""
    errors, warnings = [], []
    if section is None:
        return None, ["pac.yaml has no ci: section"], warnings
    if not isinstance(section, dict):
        return None, ["ci: must be a mapping"], warnings
    for key in sorted(set(section) - KNOWN):
        warnings.append(f"ci.{key} is not a pac-ci key; ignored")
    image = section.get("image")
    if not isinstance(image, str) or not IMAGE_RE.fullmatch(image.strip()):
        errors.append("ci.image is required: a container image reference such as "
                      "docker.io/library/python:3.12-slim@sha256:...")
        image = ""
    image = image.strip()
    if image and "@sha256:" not in image:
        warnings.append("ci.image is not pinned by digest; results may change when the tag moves")
    cfg = {
        "image": image,
        "setup": _command(section.get("setup"), "setup", errors),
        "lint": _command(section.get("lint"), "lint", errors),
        "test": _command(section.get("test"), "test", errors),
        "junit": "",
        "compare_base": False,
    }
    if not cfg["test"]:
        errors.append("ci.test is required: the command that runs the tests")
    junit = section.get("junit")
    if junit not in (None, ""):
        if (not isinstance(junit, str) or not JUNIT_RE.fullmatch(junit) or junit.startswith("/")
                or ".." in junit.split("/")):
            errors.append("ci.junit must be a relative path or glob inside the repository")
        else:
            cfg["junit"] = junit
    compare = section.get("compare_base", False)
    if not isinstance(compare, bool):
        errors.append("ci.compare_base must be true or false")
    elif compare:
        if not cfg["junit"]:
            errors.append("ci.compare_base needs ci.junit: failures are compared by test id")
        cfg["compare_base"] = True
    return cfg, errors, warnings


def main():
    w = pathlib.Path(os.environ["W"])
    ci = w / "ci"
    (ci / "reports").mkdir(parents=True, exist_ok=True)

    def fail(message):
        (ci / "reports" / "config-error.txt").write_text(message + "\n")
        print(f"pac.yaml: {message}")
        return 1

    if (ci / "pac-ci.error").exists():
        return fail((ci / "pac-ci.error").read_text().strip()[:1000] or "could not be read")
    try:
        section = json.loads((ci / "pac-ci.json").read_text())
    except (OSError, ValueError) as exc:
        return fail(f"could not be read ({exc})")
    cfg, errors, warnings = normalize(section)
    for warning in warnings:
        print(f"warning: {warning}")
    if errors:
        return fail("; ".join(errors))
    (ci / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    (ci / "cmd").mkdir(exist_ok=True)
    for key in ("setup", "lint", "test"):
        (ci / "cmd" / f"{key}.sh").write_text(cfg[key] + ("\n" if cfg[key] else ""))
    (ci / "junit-pattern").write_text(cfg["junit"])
    pathlib.Path(os.environ["IMAGE_RESULT"]).write_text(cfg["image"])
    pathlib.Path(os.environ["LINT_RESULT"]).write_text("true" if cfg["lint"] else "false")
    pathlib.Path(os.environ["COMPARE_RESULT"]).write_text("true" if cfg["compare_base"] else "false")
    print(json.dumps(cfg, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
