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
    assert "the checkout" in result.output
    # Its own pid namespace: pid 1 is the check itself (the wrapper execs it), the launcher is
    # not there to signal or read.
    procs = result.output.split("---procs")[1].strip().splitlines()
    assert procs[0] == "bash" and int(procs[1]) < 10, procs


def test_the_hosts_default_mounts_are_not_in_a_check(runs):
    """Podman's mounts.conf gives every container the host's default mounts in /run/secrets (on
    RHEL the entitlement certificate and its private key). A check gets an empty, read-only
    /run/secrets instead. The control shows what a plain container on this host gets, so the
    test also says whether the host had anything to hide."""
    listing = "find /run/secrets -mindepth 1 2>/dev/null | head -50; echo rc=$?; touch /run/secrets/x 2>&1 | tail -1"
    plain = podman("run", "--rm", "--network", "none", IMAGE, "sh", "-c", listing)
    exposed = [line for line in plain.stdout.splitlines() if line.startswith("/run/secrets/")]
    result = check(make(runs), runs, listing)
    assert result.returncode == 0, result.output
    inside = [line for line in result.output.splitlines() if line.startswith("/run/secrets/")]
    assert inside == [], f"a check sees the host's default mounts: {inside}"
    assert "Read-only file system" in result.output  # a check can't plant anything there either
    if not exposed:
        pytest.skip("this host's mounts.conf mounts nothing in /run/secrets: the mask was not exercised")


def test_a_mount_nobody_asked_for_stops_the_check_before_it_runs(runs, tmp_path):
    """A default mount Podman adds outside /run/secrets (a mounts.conf entry aimed at /etc/pki/…)
    can't be masked by path in advance. The container's first process reads its own mount table
    and refuses anything but the checkout and Podman's own: the check's command never runs.
    Simulated here with an extra volume (this host's rootless Podman ignores a per-process
    default_mounts_file, and its user mounts.conf is shared with other containers);
    tools/validate-sandbox-host.sh covers the real mounts.conf on the deployment host."""
    inherited = tmp_path / "inherited"
    inherited.mkdir()
    (inherited / "token").write_text("SENTINEL-INHERITED\n")
    marker = runs / "run1" / "repo" / "check-ran"
    script = f"touch {marker}; cat /etc/pki/pac-inherited/token"
    extra = ("--volume", f"{inherited}:/etc/pki/pac-inherited:ro,z")
    sb = make(runs, podman_args=make(runs).podman_args + extra)
    result = check(sb, runs, script)
    assert result.returncode == sandbox.EXIT_NOT_RUN, result.output
    assert f"{sandbox.MOUNT_REFUSED} unexpected mount at /etc/pki/pac-inherited" in result.output
    assert "SENTINEL" not in result.output and not marker.exists()
    # Control: without the extra mount the same sandbox runs the check.
    assert check(make(runs), runs, f"touch {marker}").returncode == 0 and marker.exists()


@pytest.mark.parametrize("change, refusal", [
    ("source", "the checkout comes from"),          # the guard is told another host directory
    ("options", "is not mounted nosuid"),           # the checkout without nosuid,nodev
    ("propagation", "is not a private mount"),       # a mount that would see the host's later mounts
])
def test_the_guard_checks_the_checkouts_source_and_options(runs, change, refusal):
    """Not only where things are mounted: the checkout must come from the run's directory on
    the host, be nosuid,nodev, and be private. Each case changes one thing in the launcher's
    own `podman run` and runs it for real; the check never runs."""
    sb = make(runs)
    workdir = str(runs / "run1" / "repo")
    marker = runs / "run1" / "repo" / "check-ran"
    args = sb.argv(sandbox.Sandbox.container_name("run1", f"guard-{change}", 0), "run1", workdir,
                   ["touch", str(marker)])
    volume = args.index("--volume") + 1
    if change == "source":
        args[args.index("pac-sandbox") + 2] = "/srv/elsewhere/run1/repo"  # the guard's HOST_CHECKOUT
    elif change == "options":
        if os.statvfs(workdir).f_flag & os.ST_NOSUID:
            pytest.skip("test checkout is on a nosuid filesystem; use --basetemp on a suid-capable mount")
        args[volume] = args[volume].replace(",nosuid,nodev", "")
    else:
        args[volume] += ",rslave"
    done = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False)
    if change == "propagation" and done.returncode == 125:
        pytest.skip(f"this Podman won't make an rslave volume: {done.stderr.strip()[:200]}")
    assert done.returncode == sandbox.EXIT_NOT_RUN, done.stdout + done.stderr
    assert refusal in done.stderr and not marker.exists(), done.stderr


def test_a_credential_reference_is_resolved_by_podman_not_by_pac():
    """config.CredentialRef -> Sandbox.secret_args: Podman reads the secret from its own store at
    container start. The value is in the container's environment as the target variable and
    nowhere in the arguments PAC builds; a reference to a secret that isn't there stops the
    container before anything runs. A dummy secret, removed afterwards."""
    from pac.config import CredentialRef

    name = f"pac-account-test-{uuid.uuid4().hex[:8]}"
    value = f"DUMMY-TOKEN-{uuid.uuid4().hex}"
    made = subprocess.run(["podman", "secret", "create", name, "-"], input=value, capture_output=True, text=True,
                          check=False)
    assert made.returncode == 0, made.stderr
    try:
        args = sandbox.Sandbox.secret_args([CredentialRef(name, "CLAUDE_CODE_OAUTH_TOKEN", ("app",))])
        assert value not in " ".join(args)
        got = podman("run", "--rm", "--network", "none", *args, IMAGE, "sh", "-c", 'printf %s "$CLAUDE_CODE_OAUTH_TOKEN"')
        assert got.returncode == 0 and got.stdout == value, got.stderr
        missing = sandbox.Sandbox.secret_args([CredentialRef(name + "-gone", "CLAUDE_CODE_OAUTH_TOKEN", ("app",))])
        gone = podman("run", "--rm", "--network", "none", *missing, IMAGE, "true")
        assert gone.returncode == sandbox.EXIT_PODMAN, gone.stdout + gone.stderr
    finally:
        podman("secret", "rm", name)


def test_no_network_reaches_no_listener_of_the_host(runs):
    """A server on every address of the host (0.0.0.0) answers the host itself, and not a check
    with no network: not on the host's address, nor on the names and addresses Podman gives
    containers for the host (host.containers.internal; pasta's 169.254.1.2)."""
    import socket
    import threading

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", 0))
    server.listen(16)
    port = server.getsockname()[1]
    stop = threading.Event()

    def serve():
        server.settimeout(0.5)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            conn.sendall(b"HOST-LISTENER\n")
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        probe = socket.create_connection(("127.0.0.1", port), timeout=5)
        assert probe.recv(64) == b"HOST-LISTENER\n"  # control: the listener answers
        probe.close()
        routes = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True,
                                check=False)
        addresses = [field.split("/")[0] for line in routes.stdout.splitlines()
                     for i, field in enumerate(line.split()) if i > 0 and line.split()[i - 1] == "inet"]
        targets = ["127.0.0.1", "host.containers.internal", "169.254.1.2", *addresses]
        script = "".join(f"timeout 5 bash -c 'exec 3<>/dev/tcp/{t}/{port} && head -1 <&3' 2>&1; " for t in targets)
        result = check(make(runs), runs, script + "echo done", timeout=120)
        assert "done" in result.output, result.output
        assert "HOST-LISTENER" not in result.output, result.output
    finally:
        stop.set()
        server.close()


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
