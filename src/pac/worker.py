"""Workers.

  python -m pac.worker control --routes routes.yaml --apps apps/      (as the credentials user)
  python -m pac.worker agent --routes routes.yaml --pool claude/a/standard [--pool ...]
                                                                       (as the agent user)
  python -m pac.worker sandbox --routes routes.yaml                    (no credentials; reaches
                                                                        Podman: CONTAINER_HOST)

The control worker hosts the workflows and the control activities; an agent worker hosts
run_agent for one or more pools, each with the pool's slot cap; the sandbox worker hosts
run_checks and puts each check in a container of its own (pac.sandbox, routes.yaml
`sandbox:`). Tracker settings come from the environment: PAC_OPENPROJECT_URL,
PAC_OPENPROJECT_API_KEY, PAC_OPENPROJECT_PROJECT, PAC_OWNER_ID, PAC_OWNER_NAME,
PAC_GITEA_PUBLISHER_CREDENTIALS, PAC_GROUP.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from pac import activities
from pac.attempt import reap_abandoned
from pac.config import CONTROL_QUEUE, SANDBOX_QUEUE, load_apps, load_routes
from pac.router import Router
from pac.sandbox import Sandbox, SandboxError
from pac.workflows import Attempt, Intake, WorkItemRun

log = logging.getLogger("pac.worker")


async def control(routes, apps_dir):
    apps = load_apps(apps_dir)
    config = activities.Config(
        routes=routes, apps=apps,
        tracker_url=os.environ["PAC_OPENPROJECT_URL"],
        tracker_key=os.environ["PAC_OPENPROJECT_API_KEY"],
        tracker_project=os.environ["PAC_OPENPROJECT_PROJECT"],
        publisher_credentials=os.environ["PAC_GITEA_PUBLISHER_CREDENTIALS"],
        group=os.environ.get("PAC_GROUP", "pac"),
        git_author=routes.git_author, tracker_names=routes.tracker,
        owner_id=int(os.environ["PAC_OWNER_ID"]) if os.environ.get("PAC_OWNER_ID") else None,
        owner_name=os.environ.get("PAC_OWNER_NAME", ""),
    )
    # Only this worker writes the runs directory itself (pac.forge: the checkouts' git metadata).
    activities.secure_runs_dir(routes.runs_dir)
    client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
    activities.configure(config, client)
    log.info("control worker on %s (%s), apps: %s", CONTROL_QUEUE, routes.temporal_address, ", ".join(apps))
    worker = Worker(
        client, task_queue=CONTROL_QUEUE, workflows=[WorkItemRun, Attempt, Router, Intake],
        activities=activities.CONTROL_ACTIVITIES, activity_executor=ThreadPoolExecutor(16),
        max_concurrent_activities=16,
    )
    # The router checks commands against this inventory; a pool removed from routes.yaml
    # stops receiving work from here on, and its old state stays as history. It is an update
    # the Router workflow (hosted by this worker) answers, so it is sent once the worker runs.
    sync = asyncio.create_task(_sync_inventory(client, routes))
    try:
        await worker.run()
    finally:
        sync.cancel()


async def _sync_inventory(client, routes):
    """Sync at start, then keep checking: a Router that was recreated has no inventory (and no
    controls); dispatch holds until this puts the inventory back."""
    handle = client.get_workflow_handle("pac-router")
    needed = True   # at start always: routes.yaml may have changed since the router last synced
    while True:
        try:
            if not needed:
                try:
                    needed = (await handle.query("route_state")).get("inventory") is None
                except Exception:  # noqa: BLE001 - no router yet
                    needed = True
            if needed:
                synced = await activities.sync_router_inventory(client, routes)
                needed = False
                log.info("router inventory synced: %s routes, historical: %s", synced["routes"],
                         ", ".join(synced["historical"]) or "none")
        except Exception:  # noqa: BLE001
            log.exception("router inventory sync failed; retrying")
        await asyncio.sleep(30)


async def agent(routes, pool_names, launcher_socket=None):
    client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
    activities.set_client(client)
    activities.AGENT_LIMITS.update(scratch_gb=routes.attempt_scratch_gb, floor_gb=routes.free_floor_gb)
    activities.LAUNCHER_SOCKET = launcher_socket
    if launcher_socket:
        log.info("attempts run through the launcher at %s, not in this worker", launcher_socket)
    workers = []
    for name in pool_names:
        pool = routes.pools[name]
        log.info("agent worker for %s on %s (cap %d, models %s)", pool.route, pool.queue, pool.cap, ", ".join(pool.models))
        workers.append(Worker(client, task_queue=pool.queue, activities=activities.AGENT_ACTIVITIES,
                              max_concurrent_activities=pool.cap))
    await asyncio.gather(*(w.run() for w in workers))


async def sandbox(routes):
    sb = Sandbox.from_routes(routes)
    client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
    activities.configure_sandbox(sb)
    left = sb.reap()  # containers of checks the previous worker didn't live to finish
    # Abandoned attempts' containers, networks and proxies; a live attempt's are kept.
    # Not a reason to stop checks: what could not be removed is named, and tried again next start.
    try:
        abandoned = reap_abandoned(sb)
    except SandboxError as exc:
        log.error("startup cleanup of abandoned attempts: %s", exc)
        abandoned = []
    log.info("sandbox worker on %s: image %s, %s, %d at once; removed %d leftover container(s) and %d "
             "abandoned attempt resource(s)", SANDBOX_QUEUE, sb.image, sb.isolation(), sb.concurrency, len(left),
             len(abandoned))
    worker = Worker(client, task_queue=SANDBOX_QUEUE, activities=activities.SANDBOX_ACTIVITIES,
                    activity_executor=ThreadPoolExecutor(sb.concurrency), max_concurrent_activities=sb.concurrency)
    await worker.run()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("kind", choices=["control", "agent", "sandbox"])
    parser.add_argument("--routes", required=True)
    parser.add_argument("--apps", help="directory of app contracts (control)")
    parser.add_argument("--pool", action="append", default=[], help="cli/account/pool (agent)")
    parser.add_argument("--launcher", help="this pool's attempt launcher socket (agent): run every attempt "
                        "through it, never the CLI in this worker")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    routes = load_routes(args.routes)
    if args.kind == "control":
        if not args.apps:
            parser.error("--apps is required for the control worker")
        asyncio.run(control(routes, args.apps))
    elif args.kind == "sandbox":
        asyncio.run(sandbox(routes))
    else:
        if not args.pool:
            parser.error("--pool is required for an agent worker")
        unknown = [p for p in args.pool if p not in routes.pools]
        if unknown:
            parser.error(f"unknown pool(s): {', '.join(unknown)}")
        if args.launcher and len(args.pool) > 1:
            parser.error("--launcher serves one pool: its socket names the pool")
        asyncio.run(agent(routes, args.pool, args.launcher))


if __name__ == "__main__":
    main()
