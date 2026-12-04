"""Attempts in the deployment's shape: root Podman, SELinux enforcing, the deployed routes.yaml's
sandbox settings (user 2001:2000, pac-agents.slice, the agent image, its limits), and run
directories owned and moded as the deployer and the control worker leave them. VM stage 2.10.

The real-container tests run only as root on a deployed host (the disposable VM):

    sudo PAC_DEPLOYED_ROUTES=/etc/pac-stack/pac/routes.yaml \\
      .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_deployed.py

and are skipped elsewhere, saying why. They use the deployed image with a stand-in CLI (bash,
printing the CLI's final reply as it would): no login, no network, no vendor CLI runs. What they add to
test_pac_attempt_integration.py (rootless, --userns=keep-id, no --user): the attempt's mount
table under root Podman passes the guard for a read-write and a read-only checkout; the attempt
runs as 2001:2000 in the agents' slice (seen from the host) with an empty /run/secrets; Codex attempts run as
container_engine_t and others as container_t; group-writable checkouts work for an implementer
and refuse a reviewer; and a checkout the control worker does not own is never mounted.

The test without a container checks that this file's routes match the deployer's template.
"""

import dataclasses
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pac import attempt, config, sandbox

ROUTES = Path(os.environ.get("PAC_DEPLOYED_ROUTES", "/etc/pac-stack/pac/routes.yaml"))
CONTROL_UID, AGENT_UID, AGENT_GID = 2000, 2001, 2000  # ansible/roles/pac: runs owner, the agent user
# Each CLI's final reply as pac.agent.outcome reads it: Claude's JSON result, Codex's JSONL.
CLI_OK = {"claude": """printf '%s\\n' '{"result": "done", "is_error": false}' >&3""",
          "codex": """printf '%s\\n' '{"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}' \
                      '{"type": "turn.completed"}' >&3"""}
# The deployer's sandbox section, rendered with ansible/roles/common/defaults (pac_network none).
RENDERED_SANDBOX = {"image": "localhost/pac-stack/pac-agent:latest", "runs_host_dir": "/var/lib/pac-stack/pac/runs",
                    "network": "none", "user": "2001:2000", "memory": "4G", "pids": 1024, "tmp_size": "2G",
                    "cgroup_parent": "pac-agents.slice", "podman": "podman-remote", "concurrency": 4,
                    "attempt_hostblock_required": True}


def _run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)


def _deployed() -> str:
    """Why the real-container tests cannot run here, or "" when they can."""
    if os.geteuid() != 0:
        return "needs root Podman, the deployment's shape: run as root on the disposable VM (stage 2.10)"
    if not ROUTES.is_file():
        return f"no deployed routes at {ROUTES} (set PAC_DEPLOYED_ROUTES)"
    if not shutil.which("podman") or _run("podman", "info").returncode != 0:
        return "root Podman is not usable"
    if _run("getenforce").stdout.strip() != "Enforcing":
        return "SELinux is not enforcing"
    return ""


REASON = _deployed()
deployed = pytest.mark.skipif(bool(REASON), reason=REASON)


def launcher_for(routes_path: Path, runs: Path) -> attempt.AttemptLauncher:
    """The deployed sandbox settings, with only the runs directory moved to the test's own (the
    same path on the host and for the launcher, as the sandbox worker sees it read-only) and
    Podman reached directly rather than through the socket when CONTAINER_HOST is unset."""
    sb = sandbox.Sandbox.from_routes(config.load_routes(routes_path))
    podman = sb.podman if os.environ.get("CONTAINER_HOST") else "podman"
    sb = dataclasses.replace(sb, runs_dir=str(runs), runs_host_dir=str(runs), podman=podman)
    return attempt.AttemptLauncher(sb, sb.image)


def test_the_launcher_takes_the_deployers_settings(tmp_path):
    """Without a container: the rendered template's sandbox section gives attempts the
    deployment's user, slice, limits and image, read-only for reviewers, Codex as
    container_engine_t. And the template still has exactly the keys rendered here."""
    template = (ROOT / "ansible/roles/pac/templates/routes.yaml.j2").read_text()
    block = template.split("\nsandbox:\n", 1)[1].split("\nsearch_attributes:", 1)[0]
    keys = {m.group(1) for m in re.finditer(r"^  ([a-z_]+):", block, re.MULTILINE)} - {"host_exposure_acknowledged",
                                                                                     "attempt_egress"}
    assert keys == set(RENDERED_SANDBOX)
    # Attempt egress is rendered only when the deployer's flag is on (off by default).
    assert "{% if pac_attempt_egress | bool %}\n  # Each attempt's own network" in block
    assert "pac_attempt_egress: false" in (ROOT / "ansible/roles/common/defaults/main.yml").read_text()
    assert 'user: "2001:2000"' in block and "cgroup_parent: pac-agents.slice" in block
    routes = tmp_path / "routes.yaml"
    routes.write_text(yaml.safe_dump({"temporal": {"address": "t:7233", "namespace": "default"},
                                      "runs_dir": "/var/lib/pac/runs", "sandbox": RENDERED_SANDBOX, "routes": {}}))
    runs = tmp_path / "runs"
    launcher = launcher_for(routes, runs)
    assert "attempt_hostblock_required: true" in block and launcher.sandbox.attempt_hostblock_required
    spec = attempt.AttemptSpec(run_id="r1", stage="review", role="reviewer", cli="codex", model="m",
                               workdir=str(runs / "r1" / "repo"), prompt="p", max_turns=1, timeout=60)
    args = launcher.argv(spec, "n", ["true"])
    pairs = [args[i: i + 2] for i in range(len(args) - 1)]
    for flag in (["--user", "2001:2000"], ["--cgroup-parent", "pac-agents.slice"], ["--memory", "4G"],
                 ["--pids-limit", "1024"], ["--tmpfs", "/tmp:rw,size=2G,mode=1777"], ["--network", "none"],
                 ["--security-opt", "label=type:container_engine_t"]):
        assert flag in pairs, flag
    assert f"{runs}/r1/repo:{runs}/r1/repo:ro,z,nosuid,nodev" in args
    assert args[args.index("localhost/pac-stack/pac-agent:latest") + 3] == sandbox.GUARD_READ_ONLY


@pytest.mark.parametrize("cli", sorted(CLI_OK))
def test_the_stand_in_cli_succeeds_as_pac_agent_reads_it(cli):
    """Without a container: each stand-in's output is a clean reply to pac.agent.outcome (the
    first VM run printed Claude's JSON for Codex attempts too, and read them as errors)."""
    from pac import agent
    out = _run("bash", "-c", f"exec 3>&1 1>&2\n{CLI_OK[cli]}").stdout
    assert agent.outcome(cli, ["stand-in"], out, "", 0, 1.0).status == "ok", out


@pytest.fixture
def runs(tmp_path):
    """Run directories as deployed: the runs directory and the run's directory the control
    worker's (2000:2000, 2755); the checkout group-writable for the agent group (2775, setgid),
    its files 0664, as pac.forge leaves them. Beside it, another run the attempt must not see."""
    root = tmp_path / "runs"
    for run in ("run1", "run2"):
        repo = root / run / "repo"
        repo.mkdir(parents=True)
        (repo / "README").write_text("the checkout\n" if run == "run1" else "SENTINEL-OTHER-RUN\n")
        os.chmod(repo / "README", 0o664)
        os.chown(repo / "README", CONTROL_UID, AGENT_GID)
        for path, mode in ((repo, 0o2775), (repo.parent, 0o2755)):
            os.chown(path, CONTROL_UID, AGENT_GID)
            os.chmod(path, mode)
    os.chown(root, CONTROL_UID, AGENT_GID)
    os.chmod(root, 0o2755)
    tmp_path.chmod(0o755)
    return root


def run_attempt(runs, role, cli, script, log, launcher=None):
    launcher = launcher or launcher_for(ROUTES, runs)
    spec = attempt.AttemptSpec(run_id="run1", stage=role, role=role, cli=cli, model="m",
                               workdir=str(runs / "run1" / "repo"), prompt="p", max_turns=1, timeout=120)
    result = launcher.run(spec, log_path=str(log), command=[
        "bash", "-c", f"exec 3>&1 1>&2\n{script}\n{CLI_OK[cli]}"])
    assert _run("podman", "container", "exists", launcher.container_name(spec)).returncode == 1
    return result, log.read_text().split("--- stdout ---", 1)[1]


PROBE = """
echo "id=$(id -u):$(id -g)"
echo "label=$(tr -d '\\0' < /proc/self/attr/current)"
echo "secrets=$(ls -A /run/secrets | wc -l)"
echo "runs=$(ls -A .. 2>&1 | tr '\\n' ' ')"
echo scratch > "$TMPDIR/s" && echo scratch=ok
"""


@deployed
def test_an_implementer_in_the_deployments_shape(runs, tmp_path):
    result, out = run_attempt(runs, "implementer", "codex", PROBE + """
        echo changed > README && echo readme=written
        echo new > added && echo added=written""", tmp_path / "impl.log")
    assert result.status == "ok", out
    assert f"id={AGENT_UID}:{AGENT_GID}" in out and ":container_engine_t:" in out, out
    assert "secrets=0" in out and "scratch=ok" in out, out
    assert "readme=written" in out and "added=written" in out, out
    repo = runs / "run1" / "repo"
    added = (repo / "added").stat()
    assert (added.st_uid, added.st_gid) == (AGENT_UID, AGENT_GID)  # the setgid checkout's group
    assert added.st_mode & 0o777 == 0o644  # the conventional umask
    assert (repo / "README").read_text() == "changed\n"


@deployed
@pytest.mark.parametrize("cli, label", [("codex", ":container_engine_t:"), ("claude", ":container_t:")])
def test_a_reviewer_in_the_deployments_shape_cannot_write(runs, tmp_path, cli, label):
    result, out = run_attempt(runs, "reviewer", cli, PROBE + """
        cat README
        echo review > README || echo readme=refused
        touch planted || echo planted=refused""", tmp_path / f"{cli}.log")
    assert result.status == "ok", out
    assert label in out and f"id={AGENT_UID}:{AGENT_GID}" in out and "secrets=0" in out, out
    assert "readme=refused" in out and "planted=refused" in out and "Read-only file system" in out, out
    assert "scratch=ok" in out and "the checkout" in out, out
    assert "run2" not in out.split("runs=")[1].split("\n")[0], out  # only its own run's path
    repo = runs / "run1" / "repo"
    assert (repo / "README").read_text() == "the checkout\n" and not (repo / "planted").exists()


@deployed
def test_an_attempt_runs_in_the_agents_slice(runs, tmp_path):
    """Seen from the host while it runs: its cgroup namespace is private, so the container can't
    show its own place in the hierarchy."""
    launcher = launcher_for(ROUTES, runs)
    name = attempt.NAME_PREFIX + "run1-implementer"
    seen = {}

    def watch():
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and "parent" not in seen:
            done = _run("podman", "inspect", "--format", "{{.HostConfig.CgroupParent}} {{.State.Running}}", name)
            if done.returncode == 0 and done.stdout.split()[-1:] == ["true"]:
                seen["parent"] = done.stdout.split()[0]
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    result, out = run_attempt(runs, "implementer", "claude", "sleep 8", tmp_path / "slice.log", launcher)
    watcher.join(70)
    assert result.status == "ok", out
    assert seen.get("parent") == "pac-agents.slice", seen


@deployed
def test_root_podmans_attempt_mounts_pass_the_guard_and_a_lost_ro_fails_closed(runs, tmp_path):
    """The guard's table against root Podman's real mount table for an attempt: both the
    read-write and the read-only checkout pass (the tests above ran), and a reviewer's checkout
    without :ro is refused before the command runs."""
    launcher = launcher_for(ROUTES, runs)
    spec = attempt.AttemptSpec(run_id="run1", stage="review", role="reviewer", cli="codex", model="m",
                               workdir=str(runs / "run1" / "repo"), prompt="p", max_turns=1, timeout=60)
    name = launcher.container_name(spec)
    argv = [a.replace(":ro,z,", ":z,") for a in launcher.argv(spec, name, ["bash", "-c", "echo x > planted"])]
    done = launcher.sandbox.supervise(name, argv, 60, split=True)
    assert done.code == 126 and "is not mounted ro" in done.err, done
    assert not (runs / "run1" / "repo" / "planted").exists()


@deployed
def test_a_checkout_the_control_worker_does_not_own_is_never_mounted(runs, tmp_path):
    repo = runs / "run1" / "repo"
    os.chown(repo, AGENT_UID, AGENT_GID)  # as if the agent user had put its own directory there
    launcher = launcher_for(ROUTES, runs)
    with pytest.raises(sandbox.SandboxError, match="not mounted"):
        run_attempt(runs, "implementer", "codex", "touch planted", tmp_path / "x.log", launcher)
    assert not (repo / "planted").exists()
