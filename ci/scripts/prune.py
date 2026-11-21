"""Keep the newest KEEP_COMPLETED completed PipelineRuns; protect active and uncertain runs.

Deleting a PipelineRun cascades (background) to its TaskRuns, pods and workspace
PVCs. Gitea statuses remain. A run is a candidate only when its Succeeded
condition is final and it has a valid completionTime; anything else (running,
pending, malformed) is kept. Each delete carries uid and resourceVersion
preconditions, so a recreated or changed run is skipped until the next pass.

Default is a dry run; the pac-ci-pruner CronJob (concurrencyPolicy Forbid) passes --apply.
"""
import argparse
import datetime
import json
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pacci


def completion(run):
    status = run.get("status") or {}
    states = {c.get("status") for c in status.get("conditions") or [] if c.get("type") == "Succeeded"}
    if states not in ({"True"}, {"False"}):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(status["completionTime"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return stamp if stamp.tzinfo is not None and stamp.utcoffset() is not None else None


def plan_runs(runs, keep):
    """(kept, eligible, protected, deleting); kept are the newest `keep` completed runs."""
    done, protected, deleting = [], [], []
    for run in runs:
        if (run.get("metadata") or {}).get("deletionTimestamp"):
            deleting.append(run)
        elif completion(run) is None:
            protected.append(run)
        else:
            done.append(run)
    done.sort(key=lambda r: (completion(r), r["metadata"].get("creationTimestamp", ""),
                             r["metadata"]["name"], r["metadata"].get("uid", "")), reverse=True)
    keep = max(0, keep)
    return done[:keep], done[keep:], protected, deleting


def delete_options(run):
    meta = run["metadata"]
    return {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Background",
            "preconditions": {"uid": meta["uid"], "resourceVersion": meta["resourceVersion"]}}


def delete_run(kube, run):
    """True when deleted; False when it changed, was recreated or is already gone."""
    path = kube.tekton("pipelineruns", run["metadata"]["name"])
    try:
        kube.call(path, "DELETE", delete_options(run))
        return True
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 409):
            return False
        raise


def main(argv=None, kube=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete; without it, only report the plan")
    parser.add_argument("--keep", type=int, default=int(pacci.setting("KEEP_COMPLETED", "5")))
    args = parser.parse_args(argv)
    kube = kube or pacci.Kube()
    runs = kube.pipelineruns()
    kept, old, protected, deleting = plan_runs(runs, args.keep)
    print(json.dumps({"mode": "apply" if args.apply else "dry-run", "total": len(runs),
                      "keep_completed": [r["metadata"]["name"] for r in kept],
                      "eligible_completed": [r["metadata"]["name"] for r in old][:50],
                      "eligible_count": len(old), "protected_active_or_uncertain": len(protected),
                      "already_deleting": len(deleting)}), flush=True)
    removed = skipped = 0
    if args.apply:
        for run in old:
            if delete_run(kube, run):
                removed += 1
            else:
                skipped += 1
    print(json.dumps({"deleted_completed": removed, "skipped_changed_or_missing": skipped,
                      "keep_completed": args.keep, "active_or_uncertain_preserved": len(protected)}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
