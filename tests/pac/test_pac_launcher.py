"""pac.launcher with real Unix sockets and a stand-in launcher: who may launch (the socket's
pool and the caller's cgroup), protocol version 1, each pool validated on its own, a caller's
disconnect and the service stopping ending the attempt, and startup cleanup before any socket.
On the VM with root Podman and a stand-in CLI: test_pac_launcher_integration.py."""

import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import agent as pac_agent
from pac import attempt, attempt_egress, config, launcher
from pac.sandbox import Sandbox, SandboxError

RUNS = "/var/lib/pac/runs"
ROUTES = """
runs_dir: /var/lib/pac/runs
environment: {LANG: C.UTF-8}
routes:
  claude/a: {pools: {default: {models: [m1, m2], cap: 1}}}
  codex/b: {pools: {default: {models: [g1]}}}
  nope/c: {pools: {x: {models: [z1]}}}
"""
CLAUDE = "claude-a-default"


def request(**over):
    values = {"run_id": "r1", "stage": "implement", "role": "implementer", "model": "m1",
              "workdir": f"{RUNS}/r1/repo", "prompt": "ok", "max_turns": 5, "timeout": 60}
    values.update(over)
    return values


class FakeLauncher:
    """AttemptLauncher.run's contract. The prompt says what the attempt does: ok, wait (until
    its heartbeat raises), or fail."""

    def __init__(self):
        self.sandbox = Sandbox(image="i", runs_dir=RUNS, runs_host_dir="/srv/runs")
        self.started, self.ended, self.specs = threading.Event(), [], []
        self.reaps = []

    def run(self, spec, *, heartbeat=None, budget=None, on_log=None):
        self.specs.append(spec)
        self.started.set()
        if spec.prompt == "fail":
            raise SandboxError("podman rm failed")
        if spec.prompt == "wait":
            began = time.monotonic()
            try:
                while True:
                    heartbeat(time.monotonic() - began)
                    time.sleep(0.02)
            except BaseException as exc:
                self.ended.append(type(exc).__name__)  # the real one removes the container here
                raise
        on_log("the log")
        return pac_agent.Result(status="ok", message="done", seconds=1.5, usage={"in": 3})

    def reap(self):
        self.reaps.append(time.monotonic())
        if len(self.reaps) < 3:
            raise SandboxError("a network would not go")
        return []


@pytest.fixture
def routes(tmp_path):
    path = tmp_path / "routes.yaml"
    path.write_text(ROUTES)
    return config.load_routes(path)


@pytest.fixture
def proc(tmp_path):
    """A /proc where this process is in the agent worker named by `as_pool(slug)`."""
    root = tmp_path / "proc"
    (root / str(os.getpid())).mkdir(parents=True)

    def as_pool(slug, cgroup=None):
        text = cgroup or f"0::/pac.slice/pac-agents.slice/pac-agent-{slug}.service/libpod-payload-abc\n"
        (root / str(os.getpid()) / "cgroup").write_text(text)
    as_pool(CLAUDE)
    return root, as_pool


@pytest.fixture
def service(routes, proc, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "HEARTBEAT_SECONDS", 0.0)
    fake = FakeLauncher()
    svc = launcher.LauncherService(routes, fake, pools_dir=tmp_path / "pools", gid=None, proc_root=str(proc[0]))
    svc.open()
    server = threading.Thread(target=svc.serve, daemon=True)
    server.start()
    yield svc, fake
    svc.stopping.set()
    server.join(10)


def sock_path(svc, slug=CLAUDE):
    return str(svc.pools_dir / slug / launcher.SOCKET_NAME)


def raw(path, line):
    s = socket.socket(socket.AF_UNIX)
    s.connect(path)
    s.sendall(line)
    s.settimeout(10)
    return s, s.makefile("r")


def test_cgroup_names_the_agent_worker_only():
    ok = "0::/pac.slice/pac-agents.slice/pac-agent-claude-a-default.service/libpod-payload-0039cc\n"
    assert launcher.cgroup_slug(ok) == "claude-a-default"
    assert launcher.cgroup_slug("0::/pac-agents.slice/pac-agent-x.service\n") == "x"
    for bad in ("0::/machine.slice/libpod-ba34.scope/container\n",  # a plain podman run
                "0::/pac.slice/pac-agents.slice/libpod-payload-x\n",  # under the slice, not a worker
                "0::/user.slice/user-1000.slice/session-3.scope/pac-agents.slice/pac-agent-x.service\n",
                "0::/pac-agents.slice/pac-agent-x.scope\n", "1:name=systemd:/pac-agents.slice/pac-agent-x.service\n",
                ""):
        assert launcher.cgroup_slug(bad) is None, bad


def test_each_pool_is_validated_on_its_own(routes):
    problems = launcher.pool_problems(routes, None)
    assert problems["claude/a/default"] == [] and problems["codex/b/default"] == []
    assert "unknown cli" in problems["nope/c/x"][0]
    egress = attempt_egress.EgressConfig(image="p", outbound_network="out", allow={"claude": frozenset({"x.com"})})
    assert "no allowlist for codex" in launcher.pool_problems(routes, egress)["codex/b/default"][0]
    assert launcher.pool_problems(routes, egress)["claude/a/default"] == []


def test_two_routes_with_one_socket_name_are_both_refused(tmp_path):
    path = tmp_path / "routes.yaml"
    path.write_text("routes:\n  claude/a-b: {pools: {c: {models: [m]}}}\n  claude/a: {pools: {b-c: {models: [m]}}}\n")
    problems = launcher.pool_problems(config.load_routes(path), None)
    assert all("also another pool's" in p[0] for p in problems.values()) and len(problems) == 2


@pytest.mark.parametrize("over, why", [
    ({"version": 2}, "protocol version 2"),
    ({"extra": 1}, "unknown fields ['extra']"),
    ({"model": "g1"}, "not one of pool claude/a/default's"),
    ({"workdir": "/etc/repo"}, "not under the runs directory"),
    ({"workdir": f"{RUNS}/r2/repo"}, "not run r1's checkout"),
    ({"workdir": f"{RUNS}/r1/../r2/repo"}, "not a clean absolute path"),
    ({"role": "admin"}, "unknown role"),
    ({"stage": "a b"}, "not a stage"),
    ({"timeout": True}, "timeout must be"),
    ({"max_turns": 0}, "max_turns must be"),
    ({"prompt": " "}, "prompt is empty"),
])
def test_requests_are_checked_not_trusted(routes, over, why):
    req = {"version": 1, **request(**over)}
    with pytest.raises(launcher.Refused, match=re.escape(why)):
        launcher.attempt_spec(routes.pools["claude/a/default"], routes, FakeLauncher().sandbox, req)


def test_the_pool_decides_the_cli_and_the_environment(routes):
    spec = launcher.attempt_spec(routes.pools["claude/a/default"], routes, FakeLauncher().sandbox,
                                 {"version": 1, **request()})
    assert (spec.cli, spec.model, spec.environment) == ("claude", "m1", {"LANG": "C.UTF-8"})


def test_a_valid_pool_gets_a_socket_and_a_wrong_one_none(service):
    svc, _ = service
    assert set(svc.listeners) == {CLAUDE, "codex-b-default"}
    assert not (svc.pools_dir / "nope-c-x").exists()
    mode = os.stat(sock_path(svc)).st_mode & 0o777
    assert mode == 0o660 and os.stat(svc.pools_dir / CLAUDE).st_mode & 0o777 == 0o750


def test_its_own_agent_worker_runs_an_attempt(service):
    svc, fake = service
    result, text = launcher.request_attempt(sock_path(svc), request())
    assert (result.status, result.message, result.usage, text) == ("ok", "done", {"in": 3}, "the log")
    assert fake.specs[0].cli == "claude"


def test_another_pools_worker_is_refused_on_this_socket(service, proc):
    svc, fake = service
    proc[1]("codex-b-default")
    with pytest.raises(launcher.LauncherRefused, match="pool claude/a/default's agent worker only"):
        launcher.request_attempt(sock_path(svc), request())
    proc[1]("", cgroup="0::/machine.slice/libpod-x.scope/container\n")
    with pytest.raises(launcher.LauncherRefused):
        launcher.request_attempt(sock_path(svc), request())
    assert fake.specs == []


def test_a_refused_caller_reads_the_refusal_and_a_clean_end(service, proc):
    # Refused before its request is read, and the request arrives late and large: the launcher
    # reads it before closing, so the caller is not reset (VM: ECONNRESET after the refusal).
    svc, _ = service
    proc[1]("codex-b-default")
    s = socket.socket(socket.AF_UNIX)
    s.connect(sock_path(svc))
    s.settimeout(10)
    time.sleep(0.3)
    s.sendall((json.dumps({"version": 1, **request(prompt="x" * 2**20)}) + "\n").encode())
    data = b""
    while chunk := s.recv(65536):  # ConnectionResetError here is the defect
        data += chunk
    s.close()
    assert [json.loads(line)["event"] for line in data.splitlines()] == ["refused"]


def test_a_caller_disconnect_ends_the_attempt(service):
    svc, fake = service
    s, reader = raw(sock_path(svc), (json.dumps({"version": 1, **request(prompt="wait")}) + "\n").encode())
    assert json.loads(reader.readline())["event"] == "started"
    assert json.loads(reader.readline())["event"] == "heartbeat"
    reader.close()
    s.close()  # both: the reader holds the socket open too
    deadline = time.monotonic() + 5
    while not fake.ended and time.monotonic() < deadline:
        time.sleep(0.02)
    assert fake.ended == ["CallerGone"]
    # The slot is free again.
    assert launcher.request_attempt(sock_path(svc), request())[0].status == "ok"


def test_the_cap_and_a_duplicate_attempt_are_refused(service):
    svc, _ = service
    s, reader = raw(sock_path(svc), (json.dumps({"version": 1, **request(prompt="wait")}) + "\n").encode())
    try:
        assert json.loads(reader.readline())["event"] == "started"
        with pytest.raises(launcher.LauncherRefused, match="already running"):
            launcher.request_attempt(sock_path(svc), request())
        with pytest.raises(launcher.LauncherRefused, match="cap of 1"):
            launcher.request_attempt(sock_path(svc), request(stage="review", role="reviewer"))
    finally:
        reader.close()
        s.close()


def test_a_launcher_error_and_a_garbled_request_are_answered(service):
    svc, _ = service
    with pytest.raises(SandboxError, match="podman rm failed"):
        launcher.request_attempt(sock_path(svc), request(prompt="fail"))
    _s, reader = raw(sock_path(svc), b"not json\n")
    assert json.loads(reader.readline()) == {"version": 1, "event": "refused", "reason": "the request is not JSON"}


def test_stopping_ends_the_attempts_in_flight(routes, proc, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "HEARTBEAT_SECONDS", 0.0)
    fake = FakeLauncher()
    svc = launcher.LauncherService(routes, fake, pools_dir=tmp_path / "pools", gid=None, proc_root=str(proc[0]))
    svc.open()
    server = threading.Thread(target=svc.serve, daemon=True)
    server.start()
    _s, reader = raw(sock_path(svc), (json.dumps({"version": 1, **request(prompt="wait")}) + "\n").encode())
    assert json.loads(reader.readline())["event"] == "started"
    svc.stopping.set()
    server.join(10)
    assert not server.is_alive() and fake.ended == ["Stopping"]
    events = [json.loads(line) for line in reader if line.strip()]
    assert events[-1]["event"] == "error" and "stopping" in events[-1]["message"]


def test_no_socket_until_the_previous_instance_is_reaped():
    fake, stopping = FakeLauncher(), threading.Event()
    assert launcher.reap_until_clean(fake, stopping, retry=0.01) is True
    assert len(fake.reaps) == 3  # two failures retried, then clean
    stopping.set()
    assert launcher.reap_until_clean(FakeLauncher(), stopping) is False


def test_a_second_launcher_exits_before_podman(tmp_path, monkeypatch):
    routes_path = tmp_path / "routes.yaml"
    routes_path.write_text(ROUTES + "sandbox: {image: i, runs_host_dir: /srv/runs}\n")
    touched = []
    monkeypatch.setattr(attempt, "reap_abandoned", lambda *a, **k: touched.append(1) or [])
    with attempt.LauncherLock(directory=tmp_path).acquire():
        code = launcher.main(["--routes", str(routes_path), "--attempt-image", "img", "--lock-dir", str(tmp_path),
                              "--pools-dir", str(tmp_path / "pools")])
    assert code == 1 and touched == [] and not (tmp_path / "pools").exists()


# ---- run_agent through the launcher (the agent worker's side) ----------------------------------
@pytest.fixture
def through_launcher(service, tmp_path, monkeypatch):
    """run_agent in an activity environment, admitted, with this pool's launcher socket."""
    import asyncio

    pytest.importorskip("temporalio")
    from temporalio.testing import ActivityEnvironment

    from pac import activities as acts
    svc, fake = service

    async def admitted(route):
        return {"admitted": True}
    monkeypatch.setattr(acts, "admit_attempt", admitted)
    monkeypatch.setattr(acts, "LAUNCHER_SOCKET", sock_path(svc))
    base = tmp_path / "r1"
    (base / "prompts").mkdir(parents=True)
    (base / "logs").mkdir()
    beats = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)

    def params(prompt, stage="implement", read_only=False):
        path = base / "prompts" / f"{stage}.md"
        path.write_text(prompt)
        return acts.AgentParams(run_id="r1", stage=stage, cli="claude", model="m1", workdir=f"{RUNS}/r1/repo",
                                prompt_path=str(path), read_only=read_only, max_turns=5, timeout=60,
                                environment={"NOT_SENT": "x"})

    def call(p):
        return asyncio.run(env.run(acts.run_agent, p))
    return acts, svc, fake, env, beats, base, params, call


def test_run_agent_runs_the_attempt_through_the_launcher(through_launcher):
    _acts, _svc, fake, _env, _beats, base, params, call = through_launcher
    result = call(params("ok"))
    assert (result.status, result.message, result.usage) == ("ok", "done", {"in": 3})
    assert result.log_path == str(base / "logs" / "implement.log")
    assert (base / "logs" / "implement.log").read_text() == "the log"
    spec = fake.specs[-1]
    assert (spec.role, spec.cli, spec.environment) == ("implementer", "claude", {"LANG": "C.UTF-8"})  # the pool's
    assert not (base / "tmp").exists()  # the launcher makes the attempt's scratch, not the worker
    call(params("ok", stage="review-1", read_only=True))
    assert fake.specs[-1].role == "reviewer"


def test_run_agent_turns_every_launcher_failure_into_the_launcher_error(through_launcher, proc, monkeypatch):
    from temporalio.exceptions import ApplicationError
    acts, svc, _fake, _env, _beats, _base, params, call = through_launcher
    with pytest.raises(ApplicationError, match="attempt launcher failed: podman rm failed") as failed:
        call(params("fail"))
    assert failed.value.type == acts.LAUNCHER_ERROR and failed.value.non_retryable
    proc[1]("codex-b-default")
    with pytest.raises(ApplicationError, match="attempt launcher refused: .*agent worker only") as refused:
        call(params("ok"))
    assert refused.value.type == acts.LAUNCHER_ERROR
    monkeypatch.setattr(acts, "LAUNCHER_SOCKET", str(svc.pools_dir / "missing.sock"))
    with pytest.raises(ApplicationError, match="attempt launcher lost") as lost:
        call(params("ok"))
    assert lost.value.type == acts.LAUNCHER_ERROR


def test_cancelling_run_agent_ends_the_launchers_attempt(through_launcher):
    import asyncio
    acts, _svc, fake, env, beats, _base, params, _call = through_launcher

    async def scenario():
        task = asyncio.ensure_future(env.run(acts.run_agent, params("wait")))
        await asyncio.get_running_loop().run_in_executor(None, fake.started.wait, 5)
        while not beats:
            await asyncio.sleep(0.02)
        env.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())
    deadline = time.monotonic() + 5
    while not fake.ended and time.monotonic() < deadline:
        time.sleep(0.02)
    assert fake.ended == ["CallerGone"]
    assert beats[0][0]["stage"] == "implement"
