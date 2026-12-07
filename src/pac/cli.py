"""Start, watch and steer runs; manage the intake schedule; read route health.

  python -m pac.cli start --apps A --item 299 --by-hand [--implementer claude:claude-fable-5-1,codex:gpt-6-luna]
  python -m pac.cli status pac/example-app/EX-12
  python -m pac.cli signal pac/example-app/EX-12 ruling "Use the narrower schema."
  python -m pac.cli signal pac/example-app/EX-12 move claude/a/fable
  python -m pac.cli signal pac/example-app/EX-12 retry      # redo the stage that stopped the run
  python -m pac.cli signal pac/example-app/EX-12 stop
  python -m pac.cli list
  python -m pac.cli intake                                      # one intake pass now
  python -m pac.cli schedule install [--every 5] | remove | status
  python -m pac.cli router health | clear [route] | refresh
  python -m pac.cli repos validate --all | --app NAME [--json]   # local configuration (pac.repos)
  python -m pac.cli repos status --all | --app NAME [--json]     # plus bounded, read-only probes
  python -m pac.cli repos config --app NAME [--effective] [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.common import WorkflowIDConflictPolicy

from pac import repos as pac_repos
from pac import router as pac_router
from pac import runs, summary
from pac.config import CONTROL_QUEUE, load_apps, load_routes
from pac.workflows import Intake, WorkItemRun

SCHEDULE_ID = "pac-intake"


def _specs(text):
    return [s.strip() for s in (text or "").split(",") if s.strip()] or None


async def _client(args):
    routes = load_routes(args.routes)
    return routes, await Client.connect(routes.temporal_address, namespace=routes.namespace)


async def start(args):
    routes, client = await _client(args)
    app = load_apps(args.apps)[args.app]
    from pac.tracker import Tracker  # to learn the item's Legacy ID for the workflow id

    tracker = Tracker(os.environ["PAC_OPENPROJECT_URL"], os.environ["PAC_OPENPROJECT_API_KEY"],
                      os.environ["PAC_OPENPROJECT_PROJECT"], **load_routes(args.routes).tracker)
    item = tracker.item(args.item)
    if item["repository"] != app.name:
        raise SystemExit(f"item {args.item} is for repository {item['repository']!r}, not {app.name!r}")
    params = runs.build_run_params(routes, app, args.item, by_hand=args.by_hand, started_by=args.started_by,
                                   implementer=_specs(args.implementer), reviewer=_specs(args.reviewer),
                                   scout=_specs(args.scout))
    workflow_id = runs.workflow_id(app.name, item["work_item"] or str(args.item))
    meta = summary.start_metadata(item["work_item"], item.get("subject", ""), item.get("next_step", ""),
                                  [c.route + ":" + c.model for c in params.implementer_routes],
                                  [c.route + ":" + c.model for c in params.reviewer_routes],
                                  args.started_by or "the owner, by hand")
    handle = await client.start_workflow(WorkItemRun.run, params, id=workflow_id, task_queue=CONTROL_QUEUE,
                                         id_conflict_policy=WorkflowIDConflictPolicy.FAIL, **meta)
    print(json.dumps({"workflow_id": workflow_id, "run_id": handle.result_run_id,
                      "implementer": [c.route + ":" + c.model for c in params.implementer_routes],
                      "reviewer": [c.route + ":" + c.model for c in params.reviewer_routes],
                      "scout": [c.route + ":" + c.model for c in params.scout_routes]}))


async def status(args):
    _, client = await _client(args)
    handle = client.get_workflow_handle(args.workflow_id)
    desc = await handle.describe()
    out = {"status": desc.status.name if desc.status else None, "run_id": desc.run_id}
    if desc.status and desc.status.name == "RUNNING":
        out["state"] = await handle.query(WorkItemRun.status)
    print(json.dumps(out, indent=1))


async def signal(args):
    _, client = await _client(args)
    handle = client.get_workflow_handle(args.workflow_id)
    if args.name == "ruling":
        await handle.signal(WorkItemRun.ruling, args=[args.value or "", None])
    elif args.name == "move":
        await handle.signal(WorkItemRun.move, args.value or "")
    elif args.name == "stop":
        await handle.signal(WorkItemRun.stop)
    elif args.name == "retry":
        await handle.signal(WorkItemRun.retry)
    print("sent", args.name)


async def list_runs(args):
    _, client = await _client(args)
    async for wf in client.list_workflows('WorkflowType = "WorkItemRun"'):
        print(wf.status.name if wf.status else "?", wf.id, wf.start_time.isoformat(timespec="minutes"))


async def intake(args):
    _, client = await _client(args)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    result = await client.execute_workflow(Intake.run, {}, id=f"pac-intake/manual-{stamp}", task_queue=CONTROL_QUEUE,
                                           static_summary="Intake pass, by hand: start ticked items, relay rulings, close merged items")
    print(json.dumps(result, indent=1))


async def schedule(args):
    _, client = await _client(args)
    if args.action == "install":
        await client.create_schedule(
            SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(Intake.run, {}, id="pac-intake/scheduled", task_queue=CONTROL_QUEUE,
                                                   static_summary="Intake: start ticked items, relay rulings, close merged items"),
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(minutes=args.every))]),
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            ),
        )
        print(f"schedule {SCHEDULE_ID}: every {args.every} min")
    elif args.action == "remove":
        await client.get_schedule_handle(SCHEDULE_ID).delete()
        print(f"schedule {SCHEDULE_ID} removed")
    else:
        desc = await client.get_schedule_handle(SCHEDULE_ID).describe()
        info = desc.info
        print(json.dumps({"paused": desc.schedule.state.paused, "last_runs": len(info.recent_actions),
                          "next": [n.isoformat(timespec="minutes") for n in info.next_action_times[:3]]}, indent=1))


async def router(args):
    _, client = await _client(args)
    if args.action == "health":
        try:
            raw = await client.get_workflow_handle(pac_router.ROUTER_ID).query("health")
        except Exception as exc:
            raise SystemExit(f"router not running yet ({type(exc).__name__}); it starts with the first attempt") from None
        now = datetime.now(timezone.utc)
        for route, h in sorted((raw or {}).items()):
            cooling = h.get("cooling_until") and datetime.fromisoformat(h["cooling_until"]) > now
            print(f"{route:28s} {'COOLING until ' + h['cooling_until'][:16] if cooling else 'ok':32s} "
                  f"last {h.get('last_status') or '-':16s} failures {h.get('failures', 0)} "
                  f"used {h.get('used_percent') if h.get('used_percent') is not None else '-'} "
                  f"{'LOGIN NEEDED ' if h.get('last_status') == 'login' else ''}{h.get('reason', '')[:60]}")
    elif args.action == "refresh":
        await client.get_workflow_handle(pac_router.ROUTER_ID).signal("refresh")
        print("asked the router to publish its route memo")
    else:
        await client.get_workflow_handle(pac_router.ROUTER_ID).signal("clear", args.route or "")
        print("cleared", args.route or "all routes")


async def repos(args):
    """Exit code: pac.repos.EXIT. Never writes anything."""
    opts = pac_repos.Options(apps=args.apps, routes=args.routes, app=None if args.all else args.app,
                             effective=getattr(args, "effective", False),
                             stale_minutes=getattr(args, "stale_minutes", pac_repos.STALE_MINUTES),
                             timeout=getattr(args, "timeout", pac_repos.PROBE_TIMEOUT),
                             credentials=getattr(args, "credentials", None),
                             router=not getattr(args, "no_router", False))
    try:
        if args.action == "validate":
            doc = pac_repos.validate(opts)
        elif args.action == "config":
            doc = pac_repos.config_cmd(opts)
        else:
            snapshot, why = (await pac_repos.router_snapshot(opts.routes, opts.timeout)) if opts.router \
                else (None, "not queried (--no-router)")
            doc = pac_repos.status(opts, snapshot, why)
    except LookupError as exc:
        print(pac_repos.redact(exc.args[0]), file=sys.stderr)
        return 2
    print(json.dumps(doc, indent=1) if args.json else pac_repos.render(doc))
    return doc["exit_code"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--routes", default=os.environ.get("PAC_ROUTES", "/etc/pac/routes.yaml"))
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("start")
    s.add_argument("--apps", default=os.environ.get("PAC_APPS", "/etc/pac/apps"))
    s.add_argument("--app", required=True, help="repository name (the app contract's `repository`)")
    s.add_argument("--item", type=int, required=True, help="OpenProject work package id")
    s.add_argument("--by-hand", action="store_true", help="the owner starts this run explicitly (no tick needed)")
    s.add_argument("--started-by", default="")
    s.add_argument("--implementer", help="route order override, comma-separated specs (cli:model or cli/account/pool)")
    s.add_argument("--reviewer", help="route order override")
    s.add_argument("--scout", help="route order override; '' for no scout")
    s.set_defaults(fn=start)
    s = sub.add_parser("status")
    s.add_argument("workflow_id")
    s.set_defaults(fn=status)
    s = sub.add_parser("signal")
    s.add_argument("workflow_id")
    s.add_argument("name", choices=["ruling", "move", "stop", "retry"])
    s.add_argument("value", nargs="?")
    s.set_defaults(fn=signal)
    s = sub.add_parser("list")
    s.set_defaults(fn=list_runs)
    s = sub.add_parser("intake")
    s.set_defaults(fn=intake)
    s = sub.add_parser("schedule")
    s.add_argument("action", choices=["install", "remove", "status"])
    s.add_argument("--every", type=int, default=5, help="minutes")
    s.set_defaults(fn=schedule)
    s = sub.add_parser("router")
    s.add_argument("action", choices=["health", "clear", "refresh"])
    s.add_argument("route", nargs="?")
    s.set_defaults(fn=router)
    s = sub.add_parser("repos", help="validate and inspect enrolled repositories (read-only)")
    s.add_argument("action", choices=["validate", "status", "config"])
    which = s.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true", help="every enrolled repository")
    which.add_argument("--app", help="one repository (the app contract's `repository`)")
    s.add_argument("--apps", default=os.environ.get("PAC_APPS", "/etc/pac/apps"))
    s.add_argument("--json", action="store_true", help=f"stable JSON ({pac_repos.SCHEMA})")
    s.add_argument("--effective", action="store_true", help="config: apply the repository's pac.yaml from the mirror")
    s.add_argument("--stale-minutes", type=int, default=pac_repos.STALE_MINUTES,
                   help="status: a mirror fetched longer ago than this is stale")
    s.add_argument("--timeout", type=float, default=pac_repos.PROBE_TIMEOUT, help="status: seconds per probe")
    s.add_argument("--credentials", default=pac_repos.default_credentials(),
                   help="status: git-credentials file for the forge (default $PAC_GITEA_PUBLISHER_CREDENTIALS)")
    s.add_argument("--no-router", action="store_true", help="status: skip the route-availability query")
    s.set_defaults(fn=repos)
    args = parser.parse_args(argv)
    code = asyncio.run(args.fn(args))
    if isinstance(code, int):
        sys.exit(code)


if __name__ == "__main__":
    main()
