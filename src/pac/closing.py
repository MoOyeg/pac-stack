"""Closing the loop on the register: an item in review whose change set was merged is Done.

A run that meets every exit criterion leaves its item at REVIEW_READY / In review with an open
pull request; the merge is the owner's acceptance. These are the decisions `Intake` applies
every pass (the activity in activities.py does the reading and writing):

- the newest pull request of the item's own branches (``<prefix><item>/<run>``) decides;
- merged: the item becomes Done, with a comment naming the merge; items it blocked and that
  have no open predecessor left get "Owner decision needed", so the owner reclassifies them;
- closed without a merge: the item gets "Owner decision needed" and a comment, once;
- open, or no pull request: nothing.
"""
from __future__ import annotations

DONE = "done"
CLOSED = "closed"
WAITING = "waiting"
NOTHING = "nothing"


def latest_pull(pulls: list[dict], prefix: str) -> dict | None:
    """The newest pull request whose head branch starts with `prefix` (``pac/nt-136/``: the
    trailing slash keeps EX-13 from matching EX-136)."""
    mine = [p for p in pulls if (p.get("head") or "").startswith(prefix)]
    return max(mine, key=lambda p: (p.get("created_at") or "", p.get("number") or 0)) if mine else None


def outcome(item: dict, pull: dict | None) -> str:
    if item.get("readiness") != "REVIEW_READY" or pull is None:
        return NOTHING
    if pull.get("merged"):
        return DONE
    if pull.get("state") == "closed":
        return NOTHING if item.get("decision_needed") else CLOSED
    return WAITING


def done_comment(item: dict, pull: dict) -> str:
    who = f" by {pull['merged_by']}" if pull.get("merged_by") else ""
    when = f" at {pull['merged_at'][:16].replace('T', ' ')} UTC" if pull.get("merged_at") else ""
    commit = f" (merge commit `{pull['merge_commit'][:10]}`)" if pull.get("merge_commit") else ""
    return (
        f"Pull request {pull['url']} merged{who}{when}{commit}: status **Done**. Every exit criterion "
        f"was met when the run was accepted (see Criteria status), and the change set is on the base "
        f"branch now. Readiness stays REVIEW_READY as the record of how it finished. To reopen, set the "
        f"status back, write the next slice into the Next step and tick Run with agents.\n\n_pac-intake_"
    )


def closed_comment(item: dict, pull: dict) -> str:
    return (
        f"Pull request {pull['url']} was closed without being merged, while this item is REVIEW_READY. "
        f"Nothing is on the base branch. Decide: reopen the pull request, or set the readiness to what "
        f"the next slice needs and write it into the Next step. Owner decision needed is ticked so it "
        f"shows in Needs my decision.\n\n_pac-intake_"
    )


def unblocked_comment(dependent: dict, done_item: dict) -> str:
    return (
        f"{done_item['work_item']} is Done, and no open item blocks this one any more. BLOCKED_DEP "
        f"needs an open predecessor, so this item needs its next class: LOCAL_READY with a Next step "
        f"if the work can start, or the class that names what it still waits for. Owner decision needed "
        f"is ticked until then.\n\n_pac-intake_"
    )
