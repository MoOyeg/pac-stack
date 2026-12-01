"""Dispatch fixed Phase 1 probes through the deployed sandbox activity on a disposable VM.

Run via podman exec in pac-control-worker as uid 2000, with this file on stdin. The
fixture workflow polls a private test queue only while this command runs. Its history
and the sandbox activity survive the client exiting between start and wait.
"""

import argparse
import asyncio
import ipaddress
from datetime import timedelta
from pathlib import Path

from temporalio import workflow
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, TimeoutError, TimeoutType
from temporalio.worker import Worker

from pac.activities import run_checks, secure_run_dir
from pac.config import SANDBOX_QUEUE, load_routes
from pac.verify import CheckResult
from pac.workflows import ONCE


@workflow.defn(sandboxed=False)
class SandboxValidation:
    @workflow.run
    async def run(self, args: dict) -> list[CheckResult]:
        return await workflow.execute_activity(
            run_checks, args, task_queue=SANDBOX_QUEUE, retry_policy=ONCE,
            schedule_to_start_timeout=timedelta(minutes=10),
            start_to_close_timeout=timedelta(seconds=args["timeout"] + 300),
            heartbeat_timeout=timedelta(minutes=3),
        )


NETWORK_PROBE = r'''
set -eu
[ "$(ls -A /sys/class/net)" = lo ] || { echo 'unexpected network interfaces'; exit 1; }
status=0
timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' probe "$1" "$2" || status=$?
case "$status" in
    0) echo 'host listener was reachable'; exit 1 ;;
    1|124) ;;
    *) echo "network probe failed to run (exit $status)"; exit 1 ;;
esac
echo 'loopback only; host listener unreachable'
'''
LONG_CHECK = ["sh", "-ec", "touch started; exec sleep 480"]


def verify_result(args, result, marker):
    (check,) = result
    print(f"Check exit {check.returncode}\n{check.output}")
    if args.mode == "network":
        passed = check.returncode == 0 and "loopback only; host listener unreachable" in check.output
    elif args.mode == "mount-guard":
        passed = (check.returncode == 126 and "unexpected mount at /etc/pki/pac-vm-test" in check.output
                  and "SENTINEL-VM" not in check.output and not marker.exists())
    else:
        passed = check.returncode == 124 and marker.is_file()
    if not passed:
        raise SystemExit(f"FAIL: unexpected {args.mode} result")


async def main(args):
    routes = load_routes("/etc/pac/routes.yaml")
    client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
    base = Path(routes.runs_dir) / args.run_id
    checkout = base / "repo"
    marker = checkout / "started"
    queue = f"{args.run_id}-workflow"
    if args.action == "start":
        base.mkdir()
        secure_run_dir(base)
        checkout.mkdir()
        checkout.chmod(0o2775)
        if args.mode == "network":
            command = ["bash", "-c", NETWORK_PROBE, "probe", str(args.address), str(args.port)]
        elif args.mode == "mount-guard":
            command = ["sh", "-ec", "touch started; cat /etc/pki/pac-vm-test/token"]
        else:
            command = LONG_CHECK
        timeout = 15 if args.mode == "timeout" else 600
        params = {"run_id": args.run_id, "stage": args.mode, "workdir": str(checkout),
                  "checks": [command], "timeout": timeout}
    else:
        current = await client.get_workflow_handle(args.run_id).describe()
        handle = client.get_workflow_handle_for(SandboxValidation.run, args.run_id, run_id=current.run_id)

    # Each invocation exits after its part of the probe. Keep workflow tasks on the
    # fixture queue so the next invocation can pick them up immediately.
    async with Worker(client, task_queue=queue, workflows=[SandboxValidation], max_cached_workflows=0):
        if args.action == "start":
            handle = await client.start_workflow(
                SandboxValidation.run, params, id=args.run_id, task_queue=queue,
                execution_timeout=timedelta(minutes=20), id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
            if args.mode in ("cancel", "worker-loss"):
                async with asyncio.timeout(60):
                    while not marker.is_file():
                        await asyncio.sleep(0.5)
                print(f"Check started for {args.run_id}")
                return
        if args.mode == "cancel":
            await handle.cancel()
        async with asyncio.timeout(300):
            description = await handle.describe()
            while description.status == WorkflowExecutionStatus.RUNNING:
                await asyncio.sleep(1)
                description = await handle.describe()
            try:
                result = await handle.result()
            except WorkflowFailureError as exc:
                if args.mode == "cancel" and description.status == WorkflowExecutionStatus.CANCELED:
                    print("Workflow canceled")
                elif (args.mode == "worker-loss" and isinstance(exc.cause, ActivityError)
                      and isinstance(exc.cause.cause, TimeoutError) and exc.cause.cause.type == TimeoutType.HEARTBEAT):
                    print("Workflow failed with an activity heartbeat timeout after worker loss")
                else:
                    raise
            else:
                if args.mode in ("cancel", "worker-loss"):
                    raise SystemExit(f"FAIL: workflow completed during {args.mode} probe")
                verify_result(args, result, marker)
    print(f"PASS: {args.mode} ({args.run_id})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "wait"])
    parser.add_argument("mode", choices=["network", "mount-guard", "timeout", "cancel", "worker-loss"])
    parser.add_argument("run_id", help="unique test workflow ID, also used for the checkout and container label")
    parser.add_argument("--address", type=ipaddress.IPv4Address)
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if not args.run_id.startswith("pac-phase1-") or not args.run_id.isascii() or not args.run_id.replace("-", "").isalnum():
        parser.error("use a run ID beginning with pac-phase1- and containing only ASCII letters, digits and hyphens")
    if args.action == "start" and args.mode == "network" and (args.address is None or not 1 <= (args.port or 0) <= 65535):
        parser.error("the network probe needs --address and --port for the disposable VM listener")
    if args.action == "wait" and args.mode not in ("cancel", "worker-loss"):
        parser.error("wait is for the cancel and worker-loss probes")
    asyncio.run(main(args))
