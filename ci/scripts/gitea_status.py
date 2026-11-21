"""Post the pull request's commit status to Gitea.

  gitea_status.py pending   "Testing the merge into <base>"
  gitea_status.py final     from ci/reports/summary.json: pass -> success,
                            infrastructure -> error, anything else -> failure;
                            no summary -> error

Environment: GITEA_URL, GITEA_TOKEN, REPO, SHA, CONTEXT, TARGET_URL, BASE_REF, W.
A failed post in `final` mode is reported and the step still ends 0: the poller
posts the status of a finished run whose status is still pending.
"""
import json
import os
import pathlib
import re
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pacci

STATES = {"pass": "success", "infrastructure": "error"}


def final_state(summary):
    if not isinstance(summary, dict) or not summary.get("verdict"):
        return "error", "the verdict did not run; see the pipeline run"
    verdict = summary["verdict"]
    return STATES.get(verdict, "failure"), f"{verdict}: {summary.get('reason', '')}".strip().rstrip(":")


def main(argv):
    mode = argv[1] if len(argv) > 1 else ""
    repo, sha = os.environ.get("REPO", ""), os.environ.get("SHA", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not pacci.SHA_RE.fullmatch(sha):
        print("bad repository or commit parameter")
        return 1
    if mode == "pending":
        state, description = "pending", f"Testing the merge into {os.environ.get('BASE_REF', 'the base')}"
    elif mode == "final":
        path = pathlib.Path(os.environ.get("W", ".")) / "ci" / "reports" / "summary.json"
        try:
            summary = json.loads(path.read_text())
        except (OSError, ValueError):
            summary = None
        state, description = final_state(summary)
    else:
        print(__doc__)
        return 64
    try:
        pacci.Gitea().post_status(repo, sha, state, os.environ["CONTEXT"], os.environ.get("TARGET_URL", ""),
                                  description)
    except (urllib.error.URLError, OSError) as exc:
        print(f"could not post {state} for {sha[:12]}: {exc}")
        return 1 if mode == "pending" else 0
    print(f"posted {state} for {sha[:12]}: {description}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
