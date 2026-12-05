"""The deployed attempt launcher (pac-launcher.service) on the disposable VM, with a stand-in CLI:
an agent worker's own pool runs an attempt in a container of its own; another pool's worker,
another container and the host are refused; a caller's disconnect removes the attempt; a
launcher killed with SIGKILL comes back, keeps its lock's inode and reaps the attempt it
orphaned before serving again; a sandbox-worker restart while an attempt exits leaves the
launcher's attempts alone; and an Attempt workflow, through Temporal and the pool's agent
worker's run_agent, runs in the launcher's container, or ends in error for the operator when
the launcher is stopped.

DISPOSABLE VM ONLY: it kills and stops pac-launcher and restarts pac-sandbox. Root, PAC_LAUNCHER_VM=1,
the stack deployed with pac_attempt_launcher: true and pac_attempt_launcher_image set to the
stand-in (tests/pac/fixtures/standin-cli, built here if missing), and a pool's agent worker
(PAC_LAUNCHER_POOL, default codex-a-default). About six minutes:

    sudo PAC_LAUNCHER_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_launcher_integration.py
"""

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

POOL = os.environ.get("PAC_LAUNCHER_POOL", "codex-a-default")
MODEL = os.environ.get("PAC_LAUNCHER_MODEL", "gpt-6-luna")
WORKER = f"pac-agent-{POOL}"
HOST_SOCK = f"/run/pac-launcher/pools/{POOL}/launcher.sock"
WORKER_SOCK = "/run/pac-launcher/launcher.sock"
LOCK = Path("/run/pac-launcher/pac-launcher.lock")
RUNS, RUNS_HOST = "/var/lib/pac/runs", Path("/var/lib/pac-stack/pac/runs")
STANDIN = "localhost/pac-test/standin-cli:latest"
FIXTURE = Path(__file__).parent / "fixtures" / "standin-cli"
GRACE = 120  # pac.attempt.PROVISION_GRACE

# The caller, stdlib only: runs in an agent worker, on the host, or in a transient unit.
CLIENT = r'''
import json, socket, sys
path, request = sys.argv[1], sys.argv[2]
leave = sys.argv[3:] == ["leave-after-started"]
s = socket.socket(socket.AF_UNIX)
try:
    s.connect(path)
except OSError as exc:
    print(json.dumps({"event": "connect-failed", "error": str(exc)}), flush=True)
    sys.exit(0)
s.sendall((request + "\n").encode())
for line in s.makefile("r"):
    print(line.strip(), flush=True)
    if leave and json.loads(line).get("event") == "started":
        sys.exit(0)
print(json.dumps({"event": "eof"}), flush=True)
'''


def sh(*args, timeout=120, check=False):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, check=check)


def _why_skip():
    if os.environ.get("PAC_LAUNCHER_VM") != "1":
        return "VM only: set PAC_LAUNCHER_VM=1 on the disposable VM"
    if os.geteuid() != 0:
        return "needs root (root Podman, systemctl)"
    for unit in ("pac-launcher.service", f"{WORKER}.service"):
        if sh("systemctl", "is-active", "--quiet", unit).returncode != 0:
            return f"{unit} is not running (deploy with pac_attempt_launcher: true)"
    return ""


REASON = _why_skip()
pytestmark = pytest.mark.skipif(bool(REASON), reason=REASON)


@pytest.fixture(scope="module", autouse=True)
def standin():
    if sh("podman", "image", "exists", STANDIN).returncode != 0:
        done = sh("podman", "build", "-t", STANDIN, str(FIXTURE), timeout=600)
        assert done.returncode == 0, done.stderr[-2000:]


@pytest.fixture
def run():
    """A run's checkout as the control worker makes it: owned by uid 2000, the run directory
    closed, the checkout group-writable."""
    run_id = f"lt-{uuid.uuid4().hex[:8]}"
    base = RUNS_HOST / run_id
    (base / "repo").mkdir(parents=True)
    for path, mode in ((base, 0o2755), (base / "repo", 0o2775)):
        os.chown(path, 2000, 2000)
        os.chmod(path, mode)
    yield run_id
    shutil.rmtree(base, ignore_errors=True)


def request(run_id, prompt="hello", **over):
    values = {"version": 1, "run_id": run_id, "stage": "implement", "role": "implementer", "model": MODEL,
              "workdir": f"{RUNS}/{run_id}/repo", "prompt": prompt, "max_turns": 5, "timeout": 600}
    values.update(over)
    return json.dumps(values)


def container(run_id, stage="implement"):
    return f"pac-attempt-{run_id}-{stage}"


def exists(name):
    return sh("podman", "container", "exists", name).returncode == 0


def from_worker(req, *extra):
    """A caller inside the pool's agent worker (podman exec joins its cgroup)."""
    return subprocess.Popen(["podman", "exec", WORKER, "python3", "-c", CLIENT, WORKER_SOCK, req, *extra],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def events(proc, until=None, timeout=900):
    """The launcher's events, read until one of kind `until` (or the end)."""
    out, deadline = [], time.monotonic() + timeout
    for line in proc.stdout:
        if line.strip():
            out.append(json.loads(line))
            if until and out[-1]["event"] == until:
                break
        assert time.monotonic() < deadline, out
    return out


def wait_for(predicate, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)
    raise AssertionError(f"not within {seconds}s: {what}")


def journal_cursor(unit):
    out = sh("journalctl", "-u", unit, "-n", "0", "--show-cursor", "--no-pager").stdout
    return out.strip().split("cursor: ")[-1]


def journal_since(unit, cursor):
    return sh("journalctl", "-u", unit, "--no-pager", "-o", "cat", "--after-cursor", cursor).stdout


def lock_state():
    st = LOCK.stat()
    return st.st_ino, LOCK.read_text().strip()


def test_its_own_pool_runs_an_attempt_in_a_container_of_its_own(run):
    proc = from_worker(request(run))
    got = events(proc)
    assert [e["event"] for e in got][:1] == ["started"] and got[-2]["event"] == "result", got
    result = got[-2]["result"]
    assert result["status"] == "ok", result
    assert "stand-in codex: uid 2001" in result["message"] and f"cwd {RUNS}/{run}/repo" in result["message"]
    assert "home /tmp/home" in result["message"]  # the attempt's own scratch, not the shared agent home
    assert "--- stdout ---" in got[-2]["log"]
    assert not exists(container(run))


def test_other_callers_and_bad_requests_are_refused(run):
    # A process in another pool's agent worker (a unit of that name in the agents' slice).
    # Root, so only the cgroup tells it apart (uid 2001 has no passwd entry on the host).
    other = sh("systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--slice=pac-agents.slice",
               f"--unit=pac-agent-zz-other-{run}", "python3", "-c", CLIENT, HOST_SOCK, request(run), timeout=60)
    # Root on the host, and a container of the agents' uid with the socket mounted.
    host = sh("python3", "-c", CLIENT, HOST_SOCK, request(run))
    plain = sh("podman", "run", "--rm", "--user", "2001:2000", "-v", f"/run/pac-launcher/pools/{POOL}:/s:z",
               STANDIN, "python3", "-c", CLIENT, "/s/launcher.sock", request(run))
    for caller, done in (("another pool", other), ("the host", host), ("another container", plain)):
        first = json.loads(done.stdout.splitlines()[0])
        assert first["event"] == "refused" and "agent worker only" in first["reason"], (caller, done.stdout, done.stderr)
    for bad, why in ((request(run, version=2), "protocol version 2"), (request(run, model="x-1"), "is not one of pool"),
                     (request(run, workdir=f"{RUNS}/{run}/../x/repo"), "not a clean absolute path")):
        got = events(from_worker(bad))
        assert got[0]["event"] == "refused" and why in got[0]["reason"], got
    assert not exists(container(run))


def test_a_caller_disconnect_removes_the_attempt(run):
    proc = from_worker(request(run, "sleep 300"), "leave-after-started")
    got = events(proc)
    assert got[-1]["event"] == "started", got
    proc.wait(30)
    wait_for(lambda: not exists(container(run)), 30, "the attempt's container removed after the caller left")


def test_a_killed_launcher_comes_back_and_reaps_what_it_orphaned(run):
    inode, instance = lock_state()
    proc = from_worker(request(run, "sleep 300"))
    assert events(proc, until="started")[-1]["event"] == "started"
    wait_for(lambda: exists(container(run)), 30, "the attempt running")
    cursor = journal_cursor("pac-launcher.service")
    pid = sh("podman", "inspect", "pac-launcher", "--format", "{{.State.Pid}}").stdout.strip()
    assert sh("kill", "-KILL", pid).returncode == 0
    # The caller learns the attempt is lost (no result): run_agent's worker loss.
    rest = events(proc)
    assert rest[-1]["event"] == "eof" and not any(e["event"] == "result" for e in rest), rest
    # Restarted by systemd: a new instance on the same lock file reaps the orphan, then serves.
    wait_for(lambda: lock_state()[1] != instance and "serving" in journal_since("pac-launcher.service", cursor), 90,
             "a new launcher instance serving")
    log = journal_since("pac-launcher.service", cursor)
    print(log)
    assert lock_state()[0] == inode
    assert not exists(container(run))
    assert "startup cleanup: removed" in log and log.index("startup cleanup: removed") < log.index("serving")
    again = events(from_worker(request(run, "after the restart", stage="review", role="reviewer")))
    assert again[-2]["event"] == "result" and again[-2]["result"]["status"] == "ok", again


def test_a_sandbox_restart_while_an_attempt_exits_leaves_the_launchers_attempts(run):
    _inode, instance = lock_state()
    # The deterministic half: an exited attempt of the live launcher, older than the grace, as
    # if its launcher were still collecting the result. The sandbox worker must keep it.
    exited = f"pac-attempt-{run}-exited"
    assert sh("podman", "run", "--name", exited, "--label", "pac.sandbox=1", "--label", "pac.kind=attempt",
              "--label", "pac.owner=pac-launcher", "--label", f"pac.instance={instance}",
              STANDIN, "true").returncode == 0
    try:
        # The timing half: a real attempt that exits just as the sandbox worker restarts.
        started = time.monotonic()
        proc = from_worker(request(run, f"sleep {GRACE + 10}"))
        assert events(proc, until="started")[-1]["event"] == "started"
        time.sleep(max(0.0, GRACE + 8 - (time.monotonic() - started)))
        cursor = journal_cursor("pac-sandbox.service")
        assert sh("systemctl", "restart", "pac-sandbox.service").returncode == 0
        wait_for(lambda: "abandoned attempt resource" in journal_since("pac-sandbox.service", cursor), 120,
                 "the sandbox worker's startup cleanup")
        log = journal_since("pac-sandbox.service", cursor)
        print(log)
        got = events(proc)
        assert got[-2]["event"] == "result" and got[-2]["result"]["status"] == "ok", got
        assert exists(exited) and exited not in log and container(run) not in log
    finally:
        sh("podman", "rm", "-f", "-t", "0", exited)


# ---- run_agent through Temporal: the Attempt workflow, the pool's agent worker, the launcher -----
WORKFLOW = r'''
import asyncio, dataclasses, json, sys
from temporalio.client import Client
from pac.config import CONTROL_QUEUE, load_routes
from pac.workflows import Attempt, AttemptParams, RouteCandidate
run_id, route, model = sys.argv[1:4]
async def main():
    routes = load_routes("/etc/pac/routes.yaml")
    client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
    cli, account, _pool = route.split("/")
    params = AttemptParams(run_id=run_id, stage="implement", role="implementer",
                           candidates=[RouteCandidate(route, cli, account, model)],
                           workdir=f"{routes.runs_dir}/{run_id}/repo",
                           prompt_path=f"{routes.runs_dir}/{run_id}/prompts/implement.md",
                           read_only=False, max_turns=5, timeout=600)
    result = await client.execute_workflow(Attempt.run, params, id=f"wf-{run_id}", task_queue=CONTROL_QUEUE)
    print(json.dumps(dataclasses.asdict(result)))
asyncio.run(main())
'''
ROUTE = POOL.replace("-", "/")


def through_temporal(run_id):
    """An Attempt workflow started from the control worker (which reaches Temporal), as a run would."""
    base = RUNS_HOST / run_id
    for name in ("prompts", "logs"):
        (base / name).mkdir()
        os.chown(base / name, 2000, 2000)
        os.chmod(base / name, 0o2775)
    (base / "prompts" / "implement.md").write_text("hello through temporal")
    os.chmod(base / "prompts" / "implement.md", 0o644)
    done = sh("podman", "exec", "pac-control-worker", "python", "-c", WORKFLOW, run_id, ROUTE, MODEL, timeout=900)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_an_attempt_workflow_runs_through_the_launcher(run):
    cursor = journal_cursor("pac-launcher.service")
    result = through_temporal(run)
    assert result["status"] == "ok" and result["route"] == ROUTE and result["tried"] == [ROUTE], result
    log = (RUNS_HOST / run / "logs" / "implement.log").read_text()
    assert "--- stdout ---" in log and "stand-in codex: uid 2001" in log, log[-2000:]
    assert container(run) in journal_since("pac-launcher.service", cursor)  # the launcher ran it, not the worker
    assert not exists(container(run))


def test_a_stopped_launcher_fails_the_attempt_for_the_operator(run):
    cursor = journal_cursor("pac-launcher.service")
    assert sh("systemctl", "stop", "pac-launcher.service").returncode == 0
    try:
        result = through_temporal(run)
    finally:
        assert sh("systemctl", "start", "pac-launcher.service").returncode == 0
    assert result["status"] == "error" and result["tried"] == [ROUTE], result
    assert "attempt launcher lost" in result["detail"], result
    assert not exists(container(run))
    wait_for(lambda: "serving" in journal_since("pac-launcher.service", cursor), 60, "the launcher serving again")
