"""Bounded cleanup of closed PAC workflows overdue for native Temporal retention.

  python -m pac_tools.temporal_prune --address HOST:7233 [--namespace default] [--apply]
                                     [--receipt FILE] [--prefix pac/ --prefix pac-]

Native namespace retention remains authoritative; this only catches closed runs it left
behind. It adds a 24 h grace, deletes by exact run ID, only workflows whose ID starts with
one of the prefixes, at most 100 per pass, and never terminates a running workflow or
touches database tables. Without --apply it prints what it would delete.
"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.workflowservice.v1 import (
    DeleteWorkflowExecutionRequest, DescribeNamespaceRequest,
)
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

CLOSED = frozenset({WorkflowExecutionStatus.COMPLETED, WorkflowExecutionStatus.FAILED,
                   WorkflowExecutionStatus.CANCELED, WorkflowExecutionStatus.TERMINATED,
                   WorkflowExecutionStatus.CONTINUED_AS_NEW, WorkflowExecutionStatus.TIMED_OUT})


PREFIXES = ('pac/', 'pac-')


def eligible(run, cutoff, prefixes=PREFIXES):
    return (bool(run.run_id) and run.id.startswith(tuple(prefixes))
            and run.status in CLOSED and run.close_time is not None
            and run.close_time < cutoff)


def cutoff_for(retention_seconds, now):
    if retention_seconds < 3600:
        raise ValueError('Refusing invalid namespace retention below one hour')
    return now - timedelta(seconds=retention_seconds, days=1)


async def sweep(client, apply=False, prefixes=PREFIXES):
    ns = await client.workflow_service.describe_namespace(
        DescribeNamespaceRequest(namespace=client.namespace))
    retention = ns.config.workflow_execution_retention_ttl.ToTimedelta().total_seconds()
    cutoff = cutoff_for(retention, datetime.now(timezone.utc))
    query = 'ExecutionStatus != "Running" AND CloseTime < "' + cutoff.isoformat() + '"'
    summary = dict(at=datetime.now(timezone.utc).isoformat(), namespace=client.namespace,
                   retention_seconds=retention, grace_seconds=86400,
                   cutoff=cutoff.isoformat(), apply=apply, scanned=0, eligible=0,
                   deleted=0, skipped=0, capped=False)
    async for run in client.list_workflows(query=query, page_size=100):
        if summary['scanned'] >= 1000:
            summary['capped'] = True
            break
        summary['scanned'] += 1
        if eligible(run, cutoff, prefixes):
            try:
                current = await client.get_workflow_handle(run.id, run_id=run.run_id).describe()
                if (current.id != run.id or current.run_id != run.run_id
                        or not eligible(current, cutoff, prefixes)):
                    summary['skipped'] += 1
                    continue
                summary['eligible'] += 1
                if apply:
                    await client.workflow_service.delete_workflow_execution(
                        DeleteWorkflowExecutionRequest(namespace=client.namespace,
                            workflow_execution=WorkflowExecution(workflow_id=run.id, run_id=run.run_id)))
                    summary['deleted'] += 1
                print(json.dumps(dict(action='deleted' if apply else 'would_delete',
                                      workflow_id=run.id, run_id=run.run_id)), flush=True)
                await asyncio.sleep(0.2)
            except RPCError as exc:
                if exc.status != RPCStatusCode.NOT_FOUND:
                    raise
                summary['skipped'] += 1  # Native retention won the race.
        else:
            summary['skipped'] += 1
        if summary['eligible'] >= 100 or summary['scanned'] >= 1000:
            summary['capped'] = True
            break
    print(json.dumps(summary, sort_keys=True), flush=True)
    return summary


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', default='127.0.0.1:7233')
    parser.add_argument('--namespace', default='default')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--receipt')
    parser.add_argument('--prefix', action='append', help='workflow ID prefix (default: pac/ and pac-)')
    args = parser.parse_args()
    client = await Client.connect(args.address, namespace=args.namespace)
    summary = await sweep(client, apply=args.apply, prefixes=tuple(args.prefix or PREFIXES))
    if args.receipt:
        target = Path(args.receipt)
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps(summary, indent=2) + '\n')
        temporary.replace(target)


if __name__ == '__main__':
    asyncio.run(main())
