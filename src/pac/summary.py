"""Plain-language summaries for the Temporal UI.

The owner reads a run on its workflow page: the static summary (which item), the memo (what
the run is doing now and which agent does it), the live Details panel (Markdown) and one
summary line per activity. No SDK import here, so the wording is unit-testable.
"""

from __future__ import annotations

STAGES = {
    "starting": "starting",
    "claim": "claiming the item in the tracker",
    "prepare": "checking out the base commit on the run's branch",
    "scout": "scout mapping the context, read-only",
    "implement": "implementer carrying out the Next step",
    "verify": "checking scope, running the Checks, committing and pushing",
    "decide": "waiting for the owner's decision",
    "publish": "opening the pull request",
    "ci": "waiting for CI on the pull request",
    "finally": "writing the result back to the item",
}


def describe_stage(stage: str) -> str:
    """What the run is doing in this stage, for a reader who does not know the code."""
    if stage.startswith("revise-"):
        return f"implementer revising after review {stage.split('-', 1)[1]}"
    if stage.startswith("review-"):
        return f"reviewer judging the change, review {stage.split('-', 1)[1]}"
    return STAGES.get(stage, stage)


def agent_label(cli: str, model: str, route: str) -> str:
    """Which agent is running: the CLI, its model and the pool it spends."""
    return f"{cli} {model} via {route}" if cli else ""


def item_label(work_item: str, subject: str) -> str:
    subject = (subject or "").strip()
    if work_item and subject.startswith(work_item):
        subject = subject[len(work_item):].lstrip(" —:-")
    return f"{work_item} — {subject}" if subject else work_item


def memo(item: str, doing: str, agent: str = "", **extra) -> dict:
    """The workflow memo: short strings the UI lists under Memo."""
    out = {"item": item, "doing": doing, "agent": agent or "coordinator"}
    out.update({k: v for k, v in extra.items() if v not in (None, "", 0, [])})
    return out


def details(item: str, doing: str, agent: str, round_: int, rounds: int, branch: str = "",
            pull_request: str = "", ci: str = "", cooled=()) -> str:
    """The live Details panel (Markdown)."""
    lines = [f"**{item}**", "", f"- Doing: {doing}", f"- Agent: {agent or 'none, a coordinator step'}"]
    if round_:
        lines.append(f"- Round: {round_} of {rounds}")
    if branch:
        lines.append(f"- Branch: `{branch}`")
    if pull_request:
        lines.append(f"- Pull request: {pull_request}" + (f" · CI {ci}" if ci else ""))
    if cooled:
        lines.append("- Routes cooling in this run: " + ", ".join(cooled))
    return "\n".join(lines)


def start_metadata(work_item: str, subject: str, next_step: str, implementer, reviewer, started_by: str) -> dict:
    """memo, static_summary and static_details for starting a WorkItemRun; implementer and
    reviewer are the route orders as strings."""
    label = item_label(work_item, subject)
    step = " ".join((next_step or "").split())
    if len(step) > 500:
        step = step[:497] + "..."
    text = "\n".join([
        f"**{label}**", "",
        f"Next step: {step or '(none)'}", "",
        "Implementer routes, in order: " + (", ".join(implementer) or "none"),
        "",
        "Reviewer routes, in order: " + (", ".join(reviewer) or "none"),
        "",
        f"Started by: {started_by or 'unknown'}",
    ])
    return {"memo": memo(label, "starting", started_by=started_by), "static_summary": label[:200],
            "static_details": text}
