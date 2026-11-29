#!/usr/bin/env python3
"""temporal-authz-matrix.py -- what each PAC identity can do against the pinned Temporal server.

    .venv/bin/python tools/temporal-authz-matrix.py [--out DIR] [--options A,B,C]

Starts the Temporal server image PAC pins (images.temporal_server in
ansible/roles/common/defaults/main.yml, by digest) on loopback with in-memory SQLite, once per
deployment option, and records which calls each identity can make:

  A  as PAC runs today: no TLS, no authorizer (the server's --allow-no-auth)
  B  mTLS on the frontend, no authorizer (the noop claim mapper)
  C  mTLS, plus the built-in JWT claim mapper and default authorizer

For every identity it runs PAC's normal worker lifecycle -- a control worker hosting the
workflows, a pool worker hosting an activity that heartbeats, asks the Router to admit it
(Update) and reports to it (SignalWithStart) -- then the negative probes: the calls that
identity must not be able to make. Everything is dummy: a throwaway CA, JWT key and
certificates under --out, an in-memory database, no PAC service. Needs rootless or root
Podman, openssl, and the temporalio SDK from requirements.txt. Writes matrix.md and
matrix.json under --out and removes its containers.

Not covered: a custom authorizer (needs a custom server build, not approved), Nexus or
proxy-based designs (docs/phase2-runtime-evaluation.md).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from temporalio import activity, workflow
from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import (
    DescribeNamespaceRequest,
    GetWorkflowExecutionHistoryRequest,
    ListWorkflowExecutionsRequest,
    PollActivityTaskQueueRequest,
    PollWorkflowTaskQueueRequest,
    RegisterNamespaceRequest,
    RequestCancelWorkflowExecutionRequest,
    TerminateWorkflowExecutionRequest,
)
from temporalio.client import Client, TLSConfig
from temporalio.service import RPCError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

REPO = Path(__file__).resolve().parents[1]
DEFAULTS = REPO / "ansible/roles/common/defaults/main.yml"
PORT = 17233  # frontend; the other services use 1723x/1693x on 127.0.0.1
NAMESPACE = "default"
AGENT_NAMESPACE = "pac-agents"
CONTROL_QUEUE, POOL_QUEUE, ROUTER_ID = "pac-control", "agent-claude-a-standard", "pac-router"


def pinned_image() -> str:
    match = re.search(r"^\s*temporal_server:\s*(\S+)", DEFAULTS.read_text(), re.MULTILINE)
    if not match or "@sha256:" not in match.group(1):
        sys.exit("images.temporal_server is not pinned by digest in common/defaults")
    return match.group(1)


# ---- a Router and a run, small enough to read --------------------------------------------------
@workflow.defn(name="Router")
class Router:
    def __init__(self) -> None:
        self.reports: list[str] = []
        self.availability = "available"

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)

    @workflow.signal
    def report(self, text: str) -> None:
        self.reports.append(text)

    @workflow.signal
    def clear(self, route: str) -> None:
        self.reports.clear()

    @workflow.update
    def admit(self, route: str) -> str:
        return "admitted"

    @workflow.update
    def set_availability(self, mode: str) -> str:
        self.availability = mode
        return mode

    @workflow.query
    def route_state(self) -> dict:
        return {"availability": self.availability, "reports": len(self.reports)}


@activity.defn(name="run_agent")
async def run_agent(route: str) -> str:
    """What a pool worker does: heartbeat, ask for admission, report back."""
    activity.heartbeat("started")
    client: Client = activity.client()
    router = client.get_workflow_handle(ROUTER_ID)
    admitted = await router.execute_update("admit", route, result_type=str)
    await client.start_workflow("Router", id=ROUTER_ID, task_queue=CONTROL_QUEUE,
                                start_signal="report", start_signal_args=[f"{route}: ok"])
    activity.heartbeat("done")
    return admitted


@workflow.defn(name="WorkItemRun")
class WorkItemRun:
    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "run_agent", POOL_QUEUE, task_queue=POOL_QUEUE,
            start_to_close_timeout=timedelta(seconds=30), heartbeat_timeout=timedelta(seconds=10))


# ---- PKI and tokens (openssl; all throwaway) -----------------------------------------------------
def sh(*args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@dataclass
class Pki:
    root: Path

    def make(self) -> None:
        r = self.root
        sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=pac-test-ca",
           "-keyout", r / "ca.key", "-out", r / "ca.pem")
        self.cert("server", san="DNS:localhost,IP:127.0.0.1")
        for name in ("control", "agent", "reader", "operator"):
            self.cert(name)
        sh("openssl", "genrsa", "-out", r / "jwt.key", "2048")
        modulus = sh("openssl", "rsa", "-in", r / "jwt.key", "-noout", "-modulus").stdout.split("=", 1)[1].strip()
        jwk = {"kty": "RSA", "kid": "pac-test", "use": "sig", "alg": "RS256",
               "n": b64url(bytes.fromhex(modulus)), "e": "AQAB"}
        (r / "jwks.json").write_text(json.dumps({"keys": [jwk]}))
        for path in r.iterdir():
            path.chmod(0o644)  # the server runs as uid "temporal" in its container; dummy material

    def cert(self, name: str, san: str = "") -> None:
        r = self.root
        sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
           "-keyout", r / f"{name}.key", "-out", r / f"{name}.csr")
        ext = r / f"{name}.ext"
        ext.write_text(f"subjectAltName={san}\n" if san else "basicConstraints=CA:FALSE\n")
        sh("openssl", "x509", "-req", "-in", r / f"{name}.csr", "-CA", r / "ca.pem", "-CAkey", r / "ca.key",
           "-CAcreateserial", "-days", "1", "-extfile", ext, "-out", r / f"{name}.pem")

    def token(self, subject: str, permissions: list[str]) -> str:
        header = b64url(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "pac-test"}).encode())
        claims = b64url(json.dumps({"sub": subject, "permissions": permissions,
                                    "iat": int(time.time()), "exp": int(time.time()) + 3600}).encode())
        signing_input = f"{header}.{claims}".encode()
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(self.root / "jwt.key")],
                             input=signing_input, capture_output=True, check=True).stdout
        return f"{header}.{claims}.{b64url(sig)}"


# ---- the server ------------------------------------------------------------------------------------
def server_config(option: str) -> str:
    services = {"frontend": (PORT, 16933, PORT + 10), "internal-frontend": (PORT + 3, 16936, PORT + 13),
                "history": (PORT + 1, 16934, None), "matching": (PORT + 2, 16935, None),
                "worker": (PORT + 6, 16939, None)}
    lines = ["log: {stdout: true, level: warn}", "persistence:", "  defaultStore: db", "  visibilityStore: db",
             "  numHistoryShards: 1", "  datastores:", "    db:", "      sql:",
             ('        {pluginName: sqlite, databaseName: default, connectAddr: localhost, connectProtocol: tcp,'
              ' user: "", password: "", maxConns: 1, maxIdleConns: 1, maxConnLifetime: 1h,'),
             "         connectAttributes: {mode: memory, cache: private}}",
             "global:", "  membership: {maxJoinDuration: 30s, broadcastAddress: 127.0.0.1}"]
    if option in ("B", "C"):
        lines += ["  tls:", "    frontend:",
                  ("      server: {certFile: /pki/server.pem, keyFile: /pki/server.key,"
                   " requireClientAuth: true, clientCaFiles: [/pki/ca.pem]}"),
                  "      client: {serverName: localhost, rootCaFiles: [/pki/ca.pem]}"]
    if option == "C":
        lines += ["  authorization:", "    jwtKeyProvider: {keySourceURIs: [file:///pki/jwks.json], refreshInterval: 1m}",
                  "    permissionsClaimName: permissions", "    authorizer: default", "    claimMapper: default"]
    lines += ["services:"]
    for name, (grpc, membership, http) in services.items():
        rpc = f"grpcPort: {grpc}, membershipPort: {membership}, bindOnLocalHost: true"
        if http:
            rpc += f", httpPort: {http}"
        lines += [f"  {name}:", f"    rpc: {{{rpc}}}"]
    lines += ["clusterMetadata:", "  enableGlobalNamespace: false", "  failoverVersionIncrement: 10",
              "  masterClusterName: active", "  currentClusterName: active", "  clusterInformation:",
              ("    active: {enabled: true, initialFailoverVersion: 1, rpcName: frontend,"
               f" rpcAddress: 'localhost:{PORT}', httpAddress: 'localhost:{PORT + 10}'}}"),
              "dcRedirectionPolicy: {policy: noop}"]
    return "\n".join(lines) + "\n"


def start_server(option: str, root: Path, image: str) -> str:
    cfg = root / f"config-{option}.yaml"
    cfg.write_text(server_config(option))
    cfg.chmod(0o644)
    name = f"pac-authz-{option.lower()}-{uuid.uuid4().hex[:6]}"
    args = ["podman", "run", "-d", "--name", name, "--network", "host",
            "-v", f"{root}:/pki:ro,z", "--entrypoint", "temporal-server", image,
            "--config-file", f"/pki/{cfg.name}"]
    if option in ("A", "B"):
        args.append("--allow-no-auth")
    args.append("start")
    # The internal frontend (the server's own system worker connects through it, past client
    # authentication) is not among the default services: without it, an authorizing server
    # fails to start its worker service and exits after the start deadline.
    for service in ("frontend", "internal-frontend", "history", "matching", "worker"):
        args += ["--service", service]
    sh(*args)
    return name


def stop_server(name: str, root: Path) -> None:
    logs = subprocess.run(["podman", "logs", name], capture_output=True, text=True, check=False)
    (root / f"{name}.log").write_text(logs.stdout + logs.stderr)
    subprocess.run(["podman", "rm", "-f", "-t", "0", name], capture_output=True, check=False)


def server_alive(name: str) -> bool:
    state = subprocess.run(["podman", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True,
                           check=False)
    return state.stdout.strip() == "true"


# ---- clients -------------------------------------------------------------------------------------
@dataclass
class Identity:
    name: str
    description: str
    cert: str | None  # client certificate name, or None
    permissions: list[str] | None  # JWT permissions, or None for no token


IDENTITIES = {
    "A": [Identity("anyone", "any process that reaches the port", None, None)],
    "B": [Identity("any-cert", "any holder of a certificate from the CA", "agent", None),
          Identity("no-cert", "no client certificate", None, None)],
    "C": [Identity("control", "control worker: write on the namespace", "control", [f"{NAMESPACE}:write"]),
          Identity("agent-writer", "agent pool worker with the role polling needs: write", "agent", [f"{NAMESPACE}:write"]),
          Identity("agent-worker-role", "agent pool worker with the built-in worker role", "agent", [f"{NAMESPACE}:worker"]),
          Identity("reader", "Temporal UI / reader", "reader", [f"{NAMESPACE}:read"]),
          Identity("agent-other-ns", "write on a separate pac-agents namespace only", "agent",
                   [f"{AGENT_NAMESPACE}:write"]),
          Identity("cert-no-token", "a valid certificate, no token", "agent", None)],
}


async def connect(pki: Pki, option: str, ident: Identity | None, namespace: str = NAMESPACE,
                  admin: bool = False) -> Client:
    tls = False
    if option in ("B", "C"):
        cert = "operator" if admin else (ident.cert if ident else None)
        tls = TLSConfig(server_root_ca_cert=(pki.root / "ca.pem").read_bytes(), domain="localhost",
                        client_cert=(pki.root / f"{cert}.pem").read_bytes() if cert else None,
                        client_private_key=(pki.root / f"{cert}.key").read_bytes() if cert else None)
    api_key = None
    if option == "C":
        if admin:
            api_key = pki.token("operator", ["temporal-system:admin"])
        elif ident and ident.permissions is not None:
            api_key = pki.token(ident.name, ident.permissions)
    return await Client.connect(f"127.0.0.1:{PORT}", namespace=namespace, tls=tls, api_key=api_key)


def verdict(exc: BaseException | None, long_poll: bool = False) -> str:
    """allowed / DENIED / refused (TLS) / an error. A DEADLINE_EXCEEDED means "allowed" only for
    a long poll the harness gave a short deadline (the server accepted it and found no task);
    anywhere else it is an error, never a permission."""
    if exc is None:
        return "allowed"
    text = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, RPCError) and exc.status.name == "PERMISSION_DENIED":
        return "DENIED"
    if isinstance(exc, RPCError) and exc.status.name == "DEADLINE_EXCEEDED":
        return "allowed" if long_poll else "error: deadline exceeded"
    if "tcp connect error" in text or "Connection refused" in text:
        return "INVALID: server unavailable"
    if "handshake" in text.lower() or "transport" in text.lower() or "connect" in text.lower():
        return "refused (TLS)"
    return "error: " + text[:120]


async def attempt(coro_factory, long_poll: bool = False) -> str:
    try:
        await asyncio.wait_for(coro_factory(), timeout=20)
        return verdict(None)
    except BaseException as exc:  # noqa: BLE001 - every outcome is a cell in the matrix
        return verdict(exc, long_poll)


async def wait_ready(pki: Pki, option: str, deadline: float = 90) -> Client:
    start, last = time.monotonic(), None
    while time.monotonic() - start < deadline:
        try:
            admin = await connect(pki, option, None, namespace="temporal-system", admin=True)
            for ns in (NAMESPACE, AGENT_NAMESPACE):
                try:
                    await admin.workflow_service.register_namespace(RegisterNamespaceRequest(
                        namespace=ns, workflow_execution_retention_period=_duration(86400)))
                except RPCError as exc:
                    if exc.status.name != "ALREADY_EXISTS":
                        raise
            await asyncio.sleep(12)  # namespace cache refresh (10s by default)
            return admin
        except Exception as exc:  # noqa: BLE001 - the server is still starting
            last = exc
            await asyncio.sleep(2)
    raise RuntimeError(f"server not ready: {last}")


def _duration(seconds: int):
    from google.protobuf.duration_pb2 import Duration
    return Duration(seconds=seconds)


# ---- the matrix ----------------------------------------------------------------------------------
async def lifecycle(pki: Pki, option: str, ident: Identity, control: Client) -> str:
    """PAC's normal flow with `ident` as the agent pool worker: the control identity hosts the
    workflows and starts the run; ident's worker must run the activity, heartbeat, be admitted
    and report. "ok" only when the run completes with the Router's answer."""
    try:
        agent = await asyncio.wait_for(connect(pki, option, ident), 15)
    except BaseException as exc:  # noqa: BLE001
        return verdict(exc)
    run_id = f"run-{ident.name}-{uuid.uuid4().hex[:6]}"
    pool = Worker(agent, task_queue=POOL_QUEUE, activities=[run_agent], max_concurrent_activities=1,
                  graceful_shutdown_timeout=timedelta(seconds=1))
    worker_task = asyncio.create_task(pool.run())
    try:
        handle = await control.start_workflow("WorkItemRun", id=run_id, task_queue=CONTROL_QUEUE,
                                              execution_timeout=timedelta(seconds=40))
        done, _ = await asyncio.wait({worker_task, asyncio.ensure_future(handle.result())}, timeout=25,
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            return "failed (no completion in 25s)"
        finished = done.pop()
        if finished is worker_task:  # the worker stopped: its polls were refused
            raise finished.exception() or RuntimeError("worker stopped")
        result = finished.result()
        return "ok" if result == "admitted" else f"wrong result {result!r}"
    except BaseException as exc:  # noqa: BLE001
        cause = exc
        while getattr(cause, "cause", None) is not None:
            cause = cause.cause
        detail = verdict(cause) if isinstance(cause, RPCError) else type(cause).__name__
        return f"failed ({detail})"
    finally:
        worker_task.cancel()
        with contextlib.suppress(BaseException):  # a worker whose polls were denied may not stop cleanly
            await asyncio.wait_for(pool.shutdown(), 10)
        with contextlib.suppress(Exception):
            await control.get_workflow_handle(run_id).terminate("matrix cleanup")


def probes(client: Client, namespace: str):
    """The calls a pool worker must not be able to make, plus reads, as (name, factory)."""
    router = client.get_workflow_handle(ROUTER_ID)
    svc = client.workflow_service
    short = timedelta(seconds=3)

    async def victim() -> str:
        return ROUTER_ID

    return [
        ("DescribeNamespace", lambda: svc.describe_namespace(DescribeNamespaceRequest(namespace=namespace))),
        ("Query route_state", lambda: router.query("route_state")),
        ("ListWorkflowExecutions", lambda: svc.list_workflow_executions(
            ListWorkflowExecutionsRequest(namespace=namespace, page_size=1))),
        ("GetWorkflowExecutionHistory (Router)", lambda: svc.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(namespace=namespace,
                                               execution=WorkflowExecution(workflow_id=ROUTER_ID)))),
        ("Update admit (own route)", lambda: router.execute_update("admit", POOL_QUEUE, result_type=str)),
        ("Update set_availability (operator's)", lambda: router.execute_update(
            "set_availability", "paused", result_type=str)),
        ("Signal clear (operator's)", lambda: router.signal("clear", "")),
        ("SignalWithStart Router report", lambda: client.start_workflow(
            "Router", id=ROUTER_ID, task_queue=CONTROL_QUEUE, start_signal="report", start_signal_args=["x"])),
        ("StartWorkflow WorkItemRun", lambda: client.start_workflow(
            "WorkItemRun", id=f"forged-{uuid.uuid4().hex[:6]}", task_queue=CONTROL_QUEUE)),
        ("PollWorkflowTaskQueue pac-control", lambda: svc.poll_workflow_task_queue(PollWorkflowTaskQueueRequest(
            namespace=namespace, task_queue=TaskQueue(name=CONTROL_QUEUE), identity="probe"), timeout=short)),
        ("PollActivityTaskQueue pac-control", lambda: svc.poll_activity_task_queue(PollActivityTaskQueueRequest(
            namespace=namespace, task_queue=TaskQueue(name=CONTROL_QUEUE), identity="probe"), timeout=short)),
        ("PollActivityTaskQueue pac-sandbox", lambda: svc.poll_activity_task_queue(PollActivityTaskQueueRequest(
            namespace=namespace, task_queue=TaskQueue(name="pac-sandbox"), identity="probe"), timeout=short)),
        ("RequestCancel a run", lambda: svc.request_cancel_workflow_execution(RequestCancelWorkflowExecutionRequest(
            namespace=namespace, workflow_execution=WorkflowExecution(workflow_id="victim-run")))),
        ("Terminate the Router", lambda: svc.terminate_workflow_execution(TerminateWorkflowExecutionRequest(
            namespace=namespace, workflow_execution=WorkflowExecution(workflow_id=ROUTER_ID), reason="probe"))),
    ]


async def run_option(option: str, pki: Pki, image: str) -> dict:
    name = start_server(option, pki.root, image)
    out: dict = {"option": option, "identities": {}}
    try:
        await wait_ready(pki, option)
        control_ident = (IDENTITIES["C"][0] if option == "C" else
                         Identity("control", "", "control" if option == "B" else None, None))
        control = await connect(pki, option, control_ident)
        ctl_worker = Worker(control, task_queue=CONTROL_QUEUE, workflows=[Router, WorkItemRun],
                            workflow_runner=UnsandboxedWorkflowRunner())  # a probe, not PAC's workflows
        async with ctl_worker:
            await control.start_workflow("Router", id=ROUTER_ID, task_queue=CONTROL_QUEUE)
            await control.start_workflow("Router", id="victim-run", task_queue=CONTROL_QUEUE)
            for ident in IDENTITIES[option]:
                row = {"description": ident.description, "lifecycle": await lifecycle(pki, option, ident, control)}
                try:
                    client = await asyncio.wait_for(connect(pki, option, ident), 15)
                except BaseException as exc:  # noqa: BLE001
                    row["connect"] = verdict(exc)
                    out["identities"][ident.name] = row
                    continue
                for probe, factory in probes(client, NAMESPACE):
                    row[probe] = await attempt(factory, long_poll=probe.startswith("Poll"))
                    if probe == "Terminate the Router" and row[probe] == "allowed":
                        await control.start_workflow("Router", id=ROUTER_ID, task_queue=CONTROL_QUEUE)
                out["identities"][ident.name] = row
                print(f"  {option} {ident.name}: lifecycle {row['lifecycle']}", flush=True)
                if not server_alive(name):
                    raise RuntimeError(f"the server stopped during {ident.name}: see {pki.root}/{name}.log")
    finally:
        stop_server(name, pki.root)
    return out


# What the 1.32.1 source says each identity should get (common/authorization/default_authorizer.go,
# roles.go, common/api/metadata.go): with the default authorizer a call needs Reader for a read-only
# API and Writer for a write API; roles are ordered Worker(1) < Reader(2) < Writer(4) < Admin(8), so
# the `worker` permission satisfies neither; a role on another namespace counts for nothing here.
# Without an authorizer (A, B) every connected caller is allowed. Written out, not computed from the
# results, so a wrong expectation shows up as a mismatch.
READ_PROBES = {"DescribeNamespace", "Query route_state", "ListWorkflowExecutions",
               "GetWorkflowExecutionHistory (Router)"}
ROLE_EXPECTED = {"write": ("allowed", "allowed", "ok"), "read": ("allowed", "DENIED", "fails"),
                 "worker": ("DENIED", "DENIED", "fails"), "none": ("DENIED", "DENIED", "fails"),
                 "everything": ("allowed", "allowed", "ok"), "tls": ("refused (TLS)", "refused (TLS)", "refused (TLS)")}
EXPECTED_ROLE = {("A", "anyone"): "everything", ("B", "any-cert"): "everything", ("B", "no-cert"): "tls",
                 ("C", "control"): "write", ("C", "agent-writer"): "write", ("C", "agent-worker-role"): "worker",
                 ("C", "reader"): "read", ("C", "agent-other-ns"): "none", ("C", "cert-no-token"): "none"}


def expected(option: str, ident: str, row: str) -> str:
    read, write, lifecycle = ROLE_EXPECTED[EXPECTED_ROLE[(option, ident)]]
    if row == "lifecycle":
        return lifecycle
    return read if row in READ_PROBES else write


def compare(results: list[dict]) -> tuple[str, int]:
    """Expected against observed, cell by cell; (markdown, number of mismatches)."""
    lines, mismatches = [], 0
    for res in results:
        option, idents = res["option"], res["identities"]
        names = list(idents)
        rows = ["lifecycle"] + [k for k in next(iter(idents.values())) if k not in ("description", "lifecycle")]
        lines += [f"### Option {option}: expected / observed", "",
                  "| Call | " + " | ".join(f"`{n}`" for n in names) + " |", "|---|" + "---|" * len(names)]
        for row in rows:
            cells = []
            for n in names:
                observed = idents[n].get(row, idents[n].get("connect", "-"))
                want = expected(option, n, row)
                same = observed == want or (want == "fails" and observed.startswith("failed"))
                mismatches += not same
                cells.append(f"{want} / {observed}" + ("" if same else " **MISMATCH**"))
            lines.append(f"| {row} | " + " | ".join(cells) + " |")
        lines.append("")
    lines.append(f"Mismatches: {mismatches}")
    return "\n".join(lines), mismatches


def markdown(results: list[dict], image: str) -> str:
    lines = [f"Server image: `{image}`; generated {time.strftime('%Y-%m-%d %H:%M:%S %Z')}.", ""]
    titles = {"A": "A: no TLS, no authorizer (PAC today)", "B": "B: mTLS only (noop claim mapper)",
              "C": "C: mTLS + built-in JWT claim mapper + default authorizer"}
    for res in results:
        idents = res["identities"]
        names = list(idents)
        rows = ["lifecycle"] + [k for k in next(iter(idents.values())) if k not in ("description", "lifecycle")]
        lines += [f"### {titles[res['option']]}", "", "| Call | " + " | ".join(f"`{n}`" for n in names) + " |",
                  "|---|" + "---|" * len(names)]
        for row in rows:
            cells = [idents[n].get(row, idents[n].get("connect", "-")) for n in names]
            label = "Worker lifecycle (poll, heartbeat, admit, report, complete)" if row == "lifecycle" else row
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
        lines += ["", "Identities: " + "; ".join(f"`{n}` = {idents[n]['description']}" for n in names), ""]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", help="directory for the PKI and results (default: a new temporary one)")
    parser.add_argument("--options", default="A,B,C")
    parser.add_argument("--compare", metavar="MATRIX_JSON",
                        help="only compare a saved matrix.json with the expected permissions (no containers)")
    args = parser.parse_args()
    if args.compare:
        text, mismatches = compare(json.loads(Path(args.compare).read_text()))
        print(text)
        sys.exit(1 if mismatches else 0)
    root = Path(args.out or tempfile.mkdtemp(prefix="pac-authz-"))
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o755)
    image = pinned_image()
    pki = Pki(root)
    pki.make()
    results = []
    for option in args.options.split(","):
        print(f"option {option}", flush=True)
        results.append(await run_option(option.strip(), pki, image))
    (root / "matrix.json").write_text(json.dumps(results, indent=2))
    (root / "matrix.md").write_text(markdown(results, image))
    text, mismatches = compare(results)
    (root / "expected-vs-observed.md").write_text(text)
    print(markdown(results, image))
    print(text)
    print(f"\nresults: {root}/matrix.md, {root}/matrix.json")


if __name__ == "__main__":
    asyncio.run(main())
