"""Building a run: route candidates from an app's order, RunParams, scope overlap."""

from __future__ import annotations

import os

from pac.config import App, Routes


def candidates(routes: Routes, specs, exclude_logins=()):
    """RouteCandidate list for a role's route order (imported lazily: workflows pull in the SDK)."""
    from pac.workflows import RouteCandidate

    out = []
    for spec in specs:
        for pool, model in routes.resolve(spec, exclude_logins):
            out.append(RouteCandidate(route=pool.route, cli=pool.cli, account=pool.account, model=model))
    return out


def build_run_params(routes: Routes, app: App, wp_id: int, *, by_hand: bool, started_by: str = "",
                     implementer=None, reviewer=None, scout=None):
    """RunParams for one item. implementer/reviewer/scout override the app's route orders
    (lists of route specs), e.g. to force a failover on purpose."""
    from pac.workflows import RunParams

    orders = {
        "implementer": implementer or app.agents.get("implementer", []),
        "reviewer": reviewer or app.agents.get("reviewer", []),
        "scout": scout if scout is not None else app.agents.get("scout", []),
    }
    params = RunParams(
        wp_id=wp_id, repository=app.name, by_hand=by_hand, started_by=started_by,
        implementer_routes=candidates(routes, orders["implementer"]),
        reviewer_routes=candidates(routes, orders["reviewer"]),
        scout_routes=candidates(routes, orders["scout"]),
        review_rounds=app.review_rounds, max_turns=app.max_turns, agent_timeout=routes.agent_timeout,
        reviewer_timeout=routes.reviewer_timeout, check_timeout=routes.check_timeout,
        environment={**routes.environment, "PAC_RUNS_DIR": routes.runs_dir},
        ci_wait_minutes=app.ci_wait_minutes, branch_prefix=app.branch_prefix, pr_title=app.pr_title,
        search_attributes=routes.search_attributes, ui_url=os.environ.get("PAC_TEMPORAL_UI", ""),
    )
    if not params.implementer_routes or not params.reviewer_routes:
        raise ValueError("no implementer or reviewer route resolves against routes.yaml")
    return params


def workflow_id(app_name: str, work_item: str) -> str:
    return f"pac/{app_name}/{work_item}"


def scopes_overlap(a, b) -> bool:
    """Two Scope lists overlap when any path of one contains or equals a path of the other."""
    for x in a:
        for y in b:
            x, y = x.strip().strip("/"), y.strip().strip("/")
            if not x or not y:
                continue
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False
