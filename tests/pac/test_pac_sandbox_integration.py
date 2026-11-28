"""The sandbox boundary against a real Podman: what a check can see, write, reach and do,
and that timeout, cancellation and reaping remove its container. Skipped without Podman or
the test image (PAC_SANDBOX_TEST_IMAGE, default fedora:44; it needs sh, bash and coreutils).

Rootless Podman maps the test user to the container's root, so the sandbox runs with
--userns=keep-id and no --user here; the production settings (user 2001:2000, the agents'
slice) are the deployer's and are checked by the rendered routes.yaml, not by this file.
"""

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import sandbox  # noqa: E402

IMAGE = os.environ.get("PAC_SANDBOX_TEST_IMAGE", "registry.fedoraproject.org/fedora:44")


def podman(*args, timeout=120):
    return subprocess.run(["podman", *args], capture_output=True, text=True, timeout=timeout, check=False)


def _available():
    if not shutil.which("podman"):
        return "no podman"
    info = podman("info", "--format", "{{.Host.Security.Rootless}}")
    if info.returncode != 0:
        return f"podman info failed: {info.stderr.strip()[:200]}"
    if podman("image", "exists", IMAGE).returncode != 0:
        return f"image {IMAGE} not present (podman pull it, or set PAC_SANDBOX_TEST_IMAGE)"
    return ""


REASON = _available()
pytestmark = pytest.mark.skipif(bool(REASON), reason=REASON)
ROOTLESS = not REASON and podman("info", "--format", "{{.Host.Security.Rootless}}").stdout.strip() == "true"


@pytest.fixture
def runs(tmp_path, monkeypatch):
    """A runs directory with this run's checkout and, beside it, things a check must not see."""
    monkeypatch.setattr(sandbox, "POLL_SECONDS", 0.5)
    monkeypatch.setenv("PAC_OPENPROJECT_API_KEY", "SENTINEL-TRACKER-KEY")  # as if the launcher held it
    root = tmp_path / "runs"
    repo = root / "run1" / "repo"
    repo.mkdir(parents=True)
    (repo / "README").write_text("the checkout\n")
    other = root / "run2" / "repo"
    other.mkdir(parents=True)
    (other / "secret.txt").write_text("SENTINEL-OTHER-RUN\n")
    (root / "publisher.credentials").write_text("SENTINEL-PUBLISHER\n")
    return root


def make(runs, **over):
    settings = {"image": IMAGE, "runs_dir": str(runs), "runs_host_dir": str(runs), "network": "none", "user": "",
                "memory": "256m", "pids": 64, "tmp_size": "16m", "podman": "podman",
                "podman_args": ("--userns=keep-id",) if ROOTLESS else ()}
    settings.update(over)
    return sandbox.Sandbox(**settings)


def check(sb, runs, script, timeout=60, heartbeat=None, index=0):
    return sb.run("run1", "t", index, str(runs / "run1" / "repo"), ["bash", "-c", script], timeout, heartbeat)


def test_a_check_sees_its_checkout_and_nothing_of_the_launcher(runs):
    sb = make(runs)
    result = check(sb, runs, f"""
        env | grep -E 'SENTINEL|KEY|PAC_|HOME='
        echo ---files; ls "{runs}" "{runs}/run1"
        echo ---others; cat "{runs}/run2/repo/secret.txt" "{runs}/publisher.credentials" 2>&1
        ls /run/secrets 2>&1
        echo ---procs; cat /proc/1/comm; ls /proc | grep -c '^[0-9]'
        cat README""")
    assert result.returncode == 0, result.output
    assert "SENTINEL" not in result.output  # not the launcher's key, not the other run's file, not the credentials
    assert "PAC_SANDBOX=1" in result.output and "HOME=/tmp/home" in result.output
    assert result.output.count("No such file or directory") == 2  # the other run's secret and the credentials
    files = result.output.split("---files")[1].split("---others")[0]
    assert "run1" in files and "run2" not in files and "publisher.credentials" not in files, files
    # /run/secrets holds what the host's containers mounts.conf gives every container (on RHEL
    # the subscription certificates), nothing of PAC's.
    assert "the checkout" in result.output
    # Its own pid namespace: pid 1 is the check itself (the wrapper execs it), the launcher is
    # not there to signal or read.
    procs = result.output.split("---procs")[1].strip().splitlines()
    assert procs[0] == "bash" and int(procs[1]) < 10, procs


def test_writes_land_in_the_checkout_with_the_conventional_umask(runs):
    sb = make(runs)
    result = check(sb, runs, "umask; mkdir made; echo new > made/file; touch /usr/not-writable 2>&1; echo rc=$?")
    assert result.returncode == 0, result.output
    assert result.output.splitlines()[0] == "0022"
    assert "rc=1" in result.output  # the root filesystem is read-only
    made = runs / "run1" / "repo" / "made"
    assert (made / "file").read_text() == "new\n" and oct(made.stat().st_mode & 0o777) == "0o755"


def test_scratch_is_a_bounded_tmpfs(runs):
    sb = make(runs)
    result = check(sb, runs, "df -P /tmp | tail -1; test -d \"$HOME\" && echo home-ok; "
                             "dd if=/dev/zero of=/tmp/fill bs=1M count=64 2>&1; echo rc=$?; stat -c %s /tmp/fill")
    assert result.returncode == 0, result.output
    assert "home-ok" in result.output and "No space left" in result.output and "rc=1" in result.output
    assert int(result.output.splitlines()[-1]) <= 16 * 2**20  # 64 MiB asked for, the bound held


def test_no_network_by_default(runs):
    sb = make(runs)
    result = check(sb, runs, "ls /sys/class/net")
    assert result.returncode == 0 and result.output.split() == ["lo"], result.output


@pytest.fixture
def host_elsewhere():
    """A container on an ordinary network, as the stack's services are: (ip, network). It
    listens on nothing: a reachable host refuses a connection at once, a blocked one never
    answers, which tells the two apart without a server program in the image."""
    tag = uuid.uuid4().hex[:8]
    net, name = f"pac-test-svc-{tag}", f"pac-test-srv-{tag}"
    assert podman("network", "create", net).returncode == 0
    run = podman("run", "-d", "--rm", "--name", name, "--network", net, IMAGE, "sleep", "300")
    assert run.returncode == 0, run.stderr
    ip = podman("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name).stdout.strip()
    try:
        yield ip, net
    finally:
        podman("rm", "-f", "-t", "0", name)
        podman("network", "rm", "-f", net)


@pytest.fixture
def isolated_network():
    net = f"pac-test-sandbox-{uuid.uuid4().hex[:8]}"
    assert podman("network", "create", "--opt", "isolate=strict", net).returncode == 0
    try:
        yield net
    finally:
        podman("network", "rm", "-f", net)


def test_the_isolated_network_reaches_no_other_network(runs, host_elsewhere, isolated_network):
    ip, net = host_elsewhere
    probe = f"timeout 8 bash -c 'exec 3<>/dev/tcp/{ip}/8000' 2>&1; echo rc=$?"
    # Control: from the host's own network it answers (refuses), so silence below means something.
    control = podman("run", "--rm", "--network", net, IMAGE, "bash", "-c", probe)
    assert "refused" in control.stdout and "rc=1" in control.stdout, control.stdout + control.stderr
    # From the sandbox network (isolate=strict) it never answers; nor with no network at all.
    result = check(make(runs, network=isolated_network), runs, probe, timeout=30)
    assert "refused" not in result.output and "rc=124" in result.output, result.output
    none = check(make(runs), runs, probe, timeout=30)
    assert "refused" not in none.output and "rc=124" not in none.output and "rc=1" in none.output, none.output


def test_timeout_removes_the_container(runs):
    sb = make(runs)
    beats = []
    result = check(sb, runs, "sleep 120", timeout=3, heartbeat=beats.append)
    assert result.returncode == 124 and result.output.startswith("timed out after 3s")
    assert beats
    name = sandbox.Sandbox.container_name("run1", "t", 0)
    assert podman("ps", "-a", "-q", "--filter", f"name=^{name}$").stdout.strip() == ""


def test_cancellation_removes_the_container(runs):
    sb = make(runs)

    class Cancelled(Exception):
        pass

    def heartbeat(elapsed):
        if elapsed > 1:
            raise Cancelled()

    with pytest.raises(Cancelled):
        check(sb, runs, "sleep 120", timeout=60, heartbeat=heartbeat)
    name = sandbox.Sandbox.container_name("run1", "t", 0)
    assert podman("ps", "-a", "-q", "--filter", f"name=^{name}$").stdout.strip() == ""


def test_exit_codes_and_output_come_back(runs):
    sb = make(runs)
    out, bad, missing = sb.run_checks("run1", "t", str(runs / "run1" / "repo"),
                                      [["sh", "-c", "echo out; echo err >&2"], ["sh", "-c", "exit 3"],
                                       ["no-such-command-xyz"]], timeout=60)
    assert (out.returncode, out.output) == (0, "out\nerr")
    assert bad.returncode == 3 and missing.returncode == 127, (bad, missing)


def test_reap_removes_leftover_sandboxes(runs):
    sb = make(runs)
    name = f"pac-sandbox-leftover-{uuid.uuid4().hex[:8]}"
    assert podman("run", "-d", "--name", name, "--label", f"{sandbox.LABEL}=1", IMAGE, "sleep", "120").returncode == 0
    cid = podman("inspect", "-f", "{{.Id}}", name).stdout.strip()
    assert cid in sb.reap()
    assert podman("ps", "-a", "-q", "--filter", f"name=^{name}$").stdout.strip() == ""


def test_a_checkout_swapped_for_a_link_is_not_mounted(runs, tmp_path):
    """The host's Podman follows a link given as a mount source: a checkout an agent swapped
    for a link would bring whatever it points at into the check. The sandbox refuses it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SENTINEL-OUTSIDE\n")
    repo = runs / "run1" / "repo"
    repo.rename(runs / "run1" / "repo.real")
    repo.symlink_to(outside)
    # Control: a plain podman run with that source mounts what the link points at (labels off
    # here only so SELinux doesn't hide what was mounted).
    keep = ["--userns=keep-id"] if ROOTLESS else []
    plain = podman("run", "--rm", *keep, "--security-opt", "label=disable", "--volume", f"{repo}:/x", IMAGE,
                   "cat", "/x/secret.txt")
    assert "SENTINEL-OUTSIDE" in plain.stdout, plain.stdout + plain.stderr
    sb = make(runs)
    with pytest.raises(sandbox.SandboxError, match="not a directory"):
        check(sb, runs, "cat secret.txt")
    with pytest.raises(sandbox.SandboxError, match="not a directory"):
        sb.run_checks("run1", "t", str(repo), [["cat", "secret.txt"]], timeout=60)
    name = sandbox.Sandbox.container_name("run1", "t", 0)
    assert podman("ps", "-a", "-q", "--filter", f"name=^{name}$").stdout.strip() == ""


def test_a_check_cannot_reach_the_checkouts_git_metadata(runs, monkeypatch):
    """The checkout as pac.forge.clone makes it: its metadata beside it, out of the check's
    reach. What the check does to the checkout's .git changes nothing the control worker reads."""
    import grp

    from pac import forge

    monkeypatch.setattr(forge, "MIN_FREE_BYTES", 0)
    mirror = runs.parent / "mirror"
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    (mirror / "README").write_text("base\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(mirror), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(mirror), "commit", "-qm", "base"], check=True, env=env)
    base = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    (runs / "run3").mkdir(mode=0o755)
    repo = runs / "run3" / "repo"
    forge.clone(str(mirror), f"file://{mirror}", base, repo, "pac/x/3", "/dev/null", grp.getgrgid(os.getgid()).gr_name)
    marker = runs.parent / "ran"
    result = make(runs).run("run3", "t", 0, str(repo), ["bash", "-c", f"""
        ls -d ../git 2>&1; cat "$(sed -n 's/^gitdir: //p' .git)/config" 2>&1
        rm .git; mkdir -p .git/hooks; printf '[core]\\n\\tfsmonitor = touch {marker}\\n' > .git/config
        echo changed > README"""], 60)
    assert result.returncode == 0, result.output
    assert result.output.count("No such file or directory") == 2, result.output  # neither is there
    assert forge.changed_paths(repo) == ["README"]
    assert not marker.exists()
