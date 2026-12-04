"""pac.sandbox with a stand-in podman: the command it builds (what is and isn't mounted,
passed or inherited), path mapping, settings, exit codes, timeout, cancellation and reaping.
The boundary itself is tested against a real Podman in test_pac_sandbox_integration.py."""

import dataclasses
import json
import subprocess
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import config, sandbox  # noqa: E402

STUB = r'''#!/bin/bash
# A podman stand-in: logs every call under $HOME, runs a `run` command's check in place.
# $HOME/rm.sh, when present, decides what `rm` does; $HOME/exists, whether a container is there.
log="$HOME/podman.log"
printf '%s\n' "$*" | tr '\n' ' ' >> "$log"; echo >> "$log"   # one line per call (the guard has newlines)
case "$1" in
  run)
    # After the image: sh -c WRAPPER sh WORKDIR COMMAND... The wrapper's mount guard is for a
    # container's mount table, not this host's (it is tested with a real Podman): run the rest
    # of the wrapper, umask and HOME, as the container would.
    while [ "$1" != "stub-image" ]; do shift; done; shift 6
    umask 022; exec "$@" ;;
  rm) [ -f "$HOME/rm.sh" ] && exec bash "$HOME/rm.sh" "$@"; exit 0 ;;
  container) [ -f "$HOME/exists" ] && exit 0; exit 1 ;;
  ps) cat "$HOME/ps.txt" 2>/dev/null; exit 0 ;;
esac
exit 1
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    """HOME is one of the few variables the launcher passes to podman: the stub logs there."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sandbox, "POLL_SECONDS", 0.1)
    return tmp_path


@pytest.fixture
def runs(home):
    """A runs directory as the control worker leaves it: its own, closed to others, with one
    run's checkout (the checkout itself group-writable, as agents need it)."""
    root = home / "runs"
    (root / "abc123" / "repo").mkdir(parents=True)
    for path, mode in ((root, 0o755), (root / "abc123", 0o2755), (root / "abc123" / "repo", 0o2775)):
        path.chmod(mode)
    return root


@pytest.fixture
def sb(home, runs, monkeypatch):
    stub = home / "podman"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(sandbox, "REMOVE_RETRY_SECONDS", 0)
    return sandbox.Sandbox(image="stub-image", runs_dir=str(runs), runs_host_dir="/srv/pac/runs",
                           network="none", user="2001:2000", cgroup_parent="pac-agents.slice", podman=str(stub),
                           environment={"PIP_INDEX_URL": "http://mirror/simple"})


@pytest.fixture
def workdir(runs):
    return str(runs / "abc123" / "repo")


def calls(home):
    log = home / "podman.log"
    return [line.split() for line in log.read_text().splitlines()] if log.exists() else []


def test_host_path_maps_only_a_runs_checkout():
    sb = sandbox.Sandbox(image="i", runs_dir="/var/lib/pac/runs", runs_host_dir="/srv/pac/runs")
    assert sb.host_path("/var/lib/pac/runs/abc123/repo") == "/srv/pac/runs/abc123/repo"
    for bad in ["/var/lib/pac/runs", "/var/lib/pac/runs/abc", "/var/lib/pac/runs/abc/repo/sub",
                "/var/lib/pac/runs/../etc/pac", "/var/lib/pac/runs/abc/../../x/repo", "var/lib/pac/runs/abc/repo",
                "/etc/pac/apps/repo", "/var/lib/pac/runs2/abc/repo"]:
        with pytest.raises(ValueError):
            sb.host_path(bad)


def test_argv_mounts_the_checkout_and_nothing_else(sb, workdir, monkeypatch):
    monkeypatch.setenv("PAC_OPENPROJECT_API_KEY", "SENTINEL-KEY")
    monkeypatch.setenv("CONTAINER_HOST", "unix:///run/podman/podman.sock")
    args = sb.argv("pac-sandbox-x-1", "abc123", workdir, ["--privileged", "pytest", "-q"])
    flags = args[: args.index("stub-image")]
    volumes = [flags[i + 1] for i, a in enumerate(flags) if a == "--volume"]
    assert volumes == [f"/srv/pac/runs/abc123/repo:{workdir}:z,nosuid,nodev"]
    assert not any("podman.sock" in a or a == "--mount" or a.startswith("--mount") for a in flags)
    pairs = [flags[i: i + 2] for i in range(len(flags) - 1)]
    for flag in (["--network", "none"], ["--cap-drop", "ALL"], ["--security-opt", "no-new-privileges"],
                 ["--user", "2001:2000"], ["--cgroup-parent", "pac-agents.slice"], ["--umask", "0022"],
                 ["--workdir", workdir], ["--label", "pac.sandbox=1"], ["--label", "pac.run=abc123"],
                 ["--pids-limit", "1024"], ["--memory", "4g"], ["--tmpfs", "/tmp:rw,size=2g,mode=1777"],
                 ["--tmpfs", "/run/secrets:ro,size=4k,mode=0755"]):
        assert flag in pairs, flag
    assert "--read-only" in flags
    env = sorted(flags[i + 1] for i, a in enumerate(flags) if a == "--env")
    assert env == ["HOME=/tmp/home", "LANG=C.UTF-8", "PAC_SANDBOX=1", "PIP_INDEX_URL=http://mirror/simple", "TMPDIR=/tmp"]
    # The check's command is positional after the image: it can't become a podman flag.
    # Its namespaces are PAC's, whatever containers.conf says (ipcns=host would share /dev/shm).
    for flag in (["--ipc", "private"], ["--pid", "private"], ["--uts", "private"], ["--cgroupns", "private"]):
        assert flag in pairs, flag
    # A check's container gets no credential: argv has no way to add one.
    assert "--secret" not in args and not any(a.startswith("--secret") for a in args)
    # No image entrypoint: /bin/sh runs the mount guard, given the checkout and where it comes
    # from on the host, then execs the check.
    assert ["--entrypoint", "/bin/sh"] in pairs
    after = args[args.index("stub-image") + 1:]
    assert after[0] == "-c" and after[1] == sandbox.MOUNT_GUARD
    assert after[2:] == ["pac-sandbox", workdir, "/srv/pac/runs/abc123/repo", "--privileged", "pytest", "-q"]
    # The launcher's own environment for podman: how to reach it, nothing of PAC's.
    launcher = sb.launcher_env()
    assert launcher["CONTAINER_HOST"] == "unix:///run/podman/podman.sock" and "PAC_OPENPROJECT_API_KEY" not in launcher


def test_settings_from_routes(tmp_path):
    base = (Path(__file__).parent / "fixtures" / "routes.yaml").read_text()
    routes = config.load_routes(Path(__file__).parent / "fixtures" / "routes.yaml")
    assert routes.check_timeout == 1800 and routes.sandbox == {}
    with pytest.raises(ValueError, match="image is required"):
        sandbox.Sandbox.from_routes(routes)

    def load(extra):
        path = tmp_path / "routes.yaml"
        path.write_text(base + extra)
        return config.load_routes(path)

    sb = sandbox.Sandbox.from_routes(load(
        "check_timeout: 600\nsandbox:\n  image: localhost/pac-stack/pac-agent:latest\n  runs_host_dir: /var/lib/pac-stack/pac/runs\n"
        "  network: pac-sandbox\n  host_exposure_acknowledged: true\n  memory: 2G\n  pids: 512\n  podman: podman-remote\n  podman_args: ['--userns=keep-id']\n"
        "  environment: {PIP_INDEX_URL: http://m/simple}\n  concurrency: 2\n"))
    assert sb.image == "localhost/pac-stack/pac-agent:latest" and sb.runs_dir == "/var/lib/pac/runs"
    assert sb.runs_host_dir == "/var/lib/pac-stack/pac/runs" and sb.network == "pac-sandbox"
    assert sb.memory == "2G" and sb.pids == 512 and sb.podman == "podman-remote" and sb.concurrency == 2
    assert sb.podman_args == ("--userns=keep-id",) and sb.check_env()["PIP_INDEX_URL"] == "http://m/simple"
    assert sb.user == "2001:2000" and sb.cgroup_parent == ""
    for bad, msg in [("sandbox: {image: i, runs_host_dir: /r, extra: 1}\n", "unknown keys"),
                     ("sandbox: {image: i, runs_host_dir: relative}\n", "absolute"),
                     ("sandbox: {image: i, runs_host_dir: /r, memory: lots}\n", "memory"),
                     ("sandbox: {image: i, runs_host_dir: /r, network: 'a b'}\n", "network"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['-v', '/:/host']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--volume=/:/host']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['-v/:/host']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--ipc=host']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--env', 'LD_PRELOAD=/x']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--privileged']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, concurrency: 0}\n", "out of range"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--entrypoint=/x']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, podman_args: ['--tmpfs', '/run/secrets']}\n", "may only be"),
                     ("sandbox: {image: i, runs_host_dir: /r, environment: {LD_PRELOAD: /x.so}}\n", "LD_PRELOAD"),
                     ("sandbox: {image: i, runs_host_dir: /r, environment: {BASH_ENV: /x}}\n", "BASH_ENV"),
                     ("sandbox: {image: i, runs_host_dir: /r, environment: {'A-B': x}}\n", "A-B"),
                     ("sandbox: {image: i, runs_host_dir: /r, network: pac-sandbox}\n", "host_exposure_acknowledged"),
                     ("sandbox: {image: i, runs_host_dir: /r, network: pac-sandbox, host_exposure_acknowledged: 'yes'}\n",
                      "host_exposure_acknowledged")]:
        with pytest.raises(ValueError, match=msg):
            sandbox.Sandbox.from_routes(load(bad))


def test_only_no_network_is_called_isolated(tmp_path):
    """none is isolation; any other network is an exposure the operator acknowledged, and is
    named so wherever the setting is reported."""
    base = (Path(__file__).parent / "fixtures" / "routes.yaml").read_text()
    path = tmp_path / "routes.yaml"
    path.write_text(base + "sandbox: {image: i, runs_host_dir: /r}\n")
    assert sandbox.Sandbox.from_routes(config.load_routes(path)).isolation() == "network none: no network (isolated)"
    path.write_text(base + "sandbox: {image: i, runs_host_dir: /r, network: pac-sandbox, host_exposure_acknowledged: true}\n")
    words = sandbox.Sandbox.from_routes(config.load_routes(path)).isolation()
    assert "NOT isolated" in words and "acknowledged" in words


def test_container_names():
    name = sandbox.Sandbox.container_name("pac/app/EX-1", "revise-2", 3)
    assert name == "pac-sandbox-pac-app-EX-1-revise-2-3"
    assert len(sandbox.Sandbox.container_name("x" * 100, "y" * 100, 12)) <= 63


def test_run_passes_exit_codes_and_output(sb, home, workdir):
    ok, bad, missing = sb.run_checks("abc123", "implement", workdir,
                                     [["sh", "-c", "echo out; echo err >&2"], ["sh", "-c", "exit 3"],
                                      ["no-such-command-xyz"]], timeout=10)
    assert (ok.returncode, ok.output) == (0, "out\nerr") and ok.command == ["sh", "-c", "echo out; echo err >&2"]
    assert bad.returncode == 3 and missing.returncode == 127
    runs = [c for c in calls(home) if c[0] == "run"]
    assert len(runs) == 3 and [c[c.index("--name") + 1] for c in runs] == [
        "pac-sandbox-abc123-implement-0", "pac-sandbox-abc123-implement-1", "pac-sandbox-abc123-implement-2"]
    # Each check's container is removed before it starts (a retried activity's leftover) and
    # after it ends (a client can exit while its container runs on): two `rm` per check.
    assert [c[:4] for c in calls(home) if c[0] == "rm"] == [["rm", "--force", "--time", "0"]] * 6
    assert [c[0] for c in calls(home)] == ["rm", "run", "rm"] * 3


def test_podman_failure_is_told_apart(sb, workdir):
    result = sb.run("abc123", "implement", 0, workdir, ["sh", "-c", "exit 125"], timeout=10)
    assert result.returncode == 125 and result.output.startswith("the sandbox could not start")


def test_a_bad_workdir_starts_nothing(sb, home):
    with pytest.raises(ValueError):
        sb.run_checks("abc123", "implement", "/etc", [["true"]], timeout=10)
    assert calls(home) == []


def test_timeout_removes_the_container(sb, home, workdir, monkeypatch):
    monkeypatch.setattr(sandbox.Sandbox, "_end", lambda self, name, proc: (self.remove(name), proc.kill(), proc.wait()))
    beats = []
    result = sb.run("abc123", "implement", 0, workdir, ["sleep", "30"], timeout=1,
                    heartbeat=beats.append)
    assert result.returncode == 124 and result.output.startswith("timed out after 1s")
    assert beats and all(0 < b < 1 for b in beats)
    assert calls(home)[-1][:5] == ["rm", "--force", "--time", "0", "--ignore"]


def test_cancellation_removes_the_container(sb, home, workdir, monkeypatch):
    monkeypatch.setattr(sandbox.Sandbox, "_end", lambda self, name, proc: (self.remove(name), proc.kill(), proc.wait()))

    class Cancelled(Exception):
        pass

    def heartbeat(elapsed):
        raise Cancelled()

    with pytest.raises(Cancelled):
        sb.run("abc123", "implement", 0, workdir, ["sleep", "30"], timeout=60, heartbeat=heartbeat)
    assert calls(home)[-1][-1] == "pac-sandbox-abc123-implement-0" and calls(home)[-1][0] == "rm"


def test_reap_removes_every_leftover_check_and_no_attempt(sb, home):
    """Attempts' containers and proxies share the label but may be live: they are
    pac.attempt.reap_abandoned's to decide. A check container has no pac.kind (<no value>)."""
    (home / "ps.txt").write_text(json.dumps([
        {"Id": "aaa", "Labels": {"pac.sandbox": "1", "pac.run": "r1"}},
        {"Id": "bbb", "Labels": {"pac.sandbox": "1", "pac.kind": "attempt"}},
        {"Id": "ccc", "Labels": {"pac.sandbox": "1", "pac.kind": "attempt-proxy"}},
        {"Id": "ddd", "Labels": None}]))
    assert sb.reap() == ["aaa", "ddd"]
    assert [c[-1] for c in calls(home) if c[0] == "rm"] == ["aaa", "ddd"]
    assert calls(home)[0][:4] == ["ps", "--all", "--no-trunc", "--filter"]
    assert "label=pac.sandbox=1" in calls(home)[0]



# ---- what is mounted: verify_source ----------------------------------------------------------
def test_a_swapped_or_open_checkout_is_never_mounted(sb, home, runs, workdir):
    """Whatever the path says, the directories it names must be the control worker's, real,
    and (above the checkout) closed to everyone else: or no container starts."""
    base, repo = runs / "abc123", runs / "abc123" / "repo"
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret").write_text("SENTINEL\n")

    def refused(match):
        with pytest.raises(sandbox.SandboxError, match=match):
            sb.run_checks("abc123", "implement", workdir, [["true"]], timeout=10)
        with pytest.raises(sandbox.SandboxError, match=match):
            sb.run("abc123", "implement", 0, workdir, ["true"], timeout=10)

    sb.verify_source(workdir)  # as the control worker leaves it
    repo.rename(base / "repo.real")
    repo.symlink_to(elsewhere)  # an agent's swap: the host's Podman would follow it
    refused("not a directory")
    repo.unlink()
    repo.symlink_to(base / "repo.real")
    refused("not a directory")
    repo.unlink()
    (base / "repo.real").rename(repo)

    base.chmod(0o2775)  # a run directory the agent group could write: its entries could be swapped
    refused("writable by group")
    base.chmod(0o2755)
    runs.chmod(0o777)
    refused("writable by group")
    runs.chmod(0o755)

    other = runs / "other"
    other.mkdir(mode=0o755)
    base.rename(other / "abc123")
    base.symlink_to(other / "abc123")  # the run directory itself a link
    refused("not a directory")
    base.unlink()
    (other / "abc123").rename(base)

    mine = dataclasses.replace(sb, user=f"{os.getuid()}:{os.getgid()}")  # owned by the check user
    with pytest.raises(sandbox.SandboxError, match="owned by uid"):
        mine.verify_source(workdir)
    unmounted = dataclasses.replace(sb, runs_dir=str(home / "not-mounted"))
    with pytest.raises(sandbox.SandboxError, match="mounted into the sandbox worker"):
        unmounted.verify_source(str(home / "not-mounted" / "abc123" / "repo"))
    assert not [c for c in calls(home) if c[0] == "run"]  # nothing ever started
    sb.verify_source(workdir)  # and put back, it passes again


# ---- removal: failures are errors, the original error stands ---------------------------------
def _pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _client_check(home):
    """A check whose process (the stand-in client) writes its pid, so a test can see it gone."""
    return ["sh", "-c", f"echo $$ > {home}/pid; exec sleep 30"]


def test_cancellation_survives_a_failed_removal(sb, home, workdir):
    class Cancelled(Exception):
        pass

    def heartbeat(elapsed):  # the check started (its first rm succeeded); now Podman can't remove it
        (home / "rm.sh").write_text("echo 'Error: cannot remove container: device busy' >&2; exit 2\n")
        (home / "exists").touch()
        raise Cancelled()

    with pytest.raises(Cancelled) as raised:  # the cancellation, not the cleanup's error
        sb.run("abc123", "implement", 0, workdir, _client_check(home), timeout=60, heartbeat=heartbeat)
    notes = " ".join(getattr(raised.value, "__notes__", []))
    assert "was not removed" in notes and "device busy" in notes and "may still be running" in notes
    assert [c[0] for c in calls(home)].count("rm") == 1 + sandbox.REMOVE_ATTEMPTS
    assert not _pid_running(int((home / "pid").read_text()))  # the client went anyway


def test_cancellation_survives_a_removal_that_hangs(sb, home, workdir, monkeypatch):
    monkeypatch.setattr(sandbox, "REMOVE_TIMEOUT", 1)
    monkeypatch.setattr(sandbox, "REMOVE_ATTEMPTS", 1)

    class Cancelled(Exception):
        pass

    def heartbeat(elapsed):
        (home / "rm.sh").write_text("exec sleep 30\n")
        (home / "exists").touch()
        raise Cancelled()

    started = time.monotonic()
    with pytest.raises(Cancelled) as raised:
        sb.run("abc123", "implement", 0, workdir, _client_check(home), timeout=60, heartbeat=heartbeat)
    assert "did not finish in 1s" in " ".join(raised.value.__notes__)
    assert time.monotonic() - started < 20
    assert not _pid_running(int((home / "pid").read_text()))


def test_a_timeout_whose_container_stays_is_an_error_not_a_result(sb, home, workdir):
    def heartbeat(elapsed):
        (home / "rm.sh").write_text("exit 125\n")
        (home / "exists").touch()

    with pytest.raises(sandbox.SandboxError, match="may still be running"):
        sb.run("abc123", "implement", 0, workdir, _client_check(home), timeout=0.3, heartbeat=heartbeat)
    assert not _pid_running(int((home / "pid").read_text()))


def test_a_finished_check_whose_container_stays_is_an_error(sb, home, workdir):
    script = f"printf 'exit 125\\n' > {home}/rm.sh; touch {home}/exists; echo done"
    with pytest.raises(sandbox.SandboxError, match="exit 125"):
        sb.run("abc123", "implement", 0, workdir, ["sh", "-c", script], timeout=10)


def test_a_failed_rm_of_a_container_that_is_gone_is_fine(sb, home, workdir):
    (home / "rm.sh").write_text("exit 1\n")  # and no $HOME/exists: Podman says it isn't there
    result = sb.run("abc123", "implement", 0, workdir, ["sh", "-c", "echo ok"], timeout=10)
    assert (result.returncode, result.output) == (0, "ok")


def test_reap_tries_every_leftover_and_names_the_ones_it_could_not_remove(sb, home):
    (home / "ps.txt").write_text(json.dumps([{"Id": i, "Labels": {"pac.sandbox": "1"}} for i in ("aaa", "bbb", "ccc")]))
    (home / "rm.sh").write_text('for a; do :; done; [ "$a" = bbb ] && { echo busy >&2; exit 2; }; exit 0\n')
    (home / "exists").touch()
    with pytest.raises(sandbox.SandboxError, match="bbb") as raised:
        sb.reap()
    assert "aaa" not in str(raised.value) and "ccc" not in str(raised.value)
    assert [c[-1] for c in calls(home) if c[0] == "rm"] == ["aaa"] + ["bbb"] * sandbox.REMOVE_ATTEMPTS + ["ccc"]


# ---- the mount guard itself, against synthetic mount tables (no container) --------------------------
W, H = "/var/lib/pac/runs/r1/repo", "/var/lib/pac-stack/pac/runs/r1/repo"
CONTAINER = "/containers/overlay-containers/abc/userdata"
GOOD = [  # what a check's container showed under rootless Podman 5.4 (docs/phase2-runtime-evaluation.md, E4)
    "1 0 0:1 / / ro,relatime - overlay overlay rw", "2 1 0:2 / /proc rw,nosuid,nodev,noexec - proc proc rw",
    "3 1 0:3 / /sys ro,nosuid,nodev,noexec - sysfs sysfs ro", "4 1 0:4 / /run rw,nosuid,nodev - tmpfs tmpfs rw",
    "5 1 0:5 / /tmp rw,nosuid,nodev - tmpfs tmpfs rw", "6 1 0:6 / /dev rw,nosuid - tmpfs tmpfs rw",
    "7 6 0:7 / /dev/mqueue rw,nosuid - mqueue mqueue rw", "8 1 0:8 / /var/tmp rw,nosuid,nodev - tmpfs tmpfs rw",
    "9 6 0:9 / /dev/pts rw,nosuid - devpts devpts rw", "10 4 0:10 / /run/secrets ro,nosuid,nodev - tmpfs tmpfs ro",
    f"11 4 0:11 {CONTAINER}/.containerenv /run/.containerenv ro,nosuid - tmpfs tmpfs rw",
    f"12 1 0:11 {CONTAINER}/hosts /etc/hosts ro,nosuid - tmpfs tmpfs rw",
    "13 6 0:12 / /dev/shm rw,nosuid,nodev,noexec - tmpfs shm rw",
    "14 3 0:13 / /sys/fs/cgroup ro,nosuid,nodev,noexec - cgroup2 cgroup2 rw",
    f"15 1 253:4 {H} {W} rw,nosuid,nodev,relatime - xfs /dev/vda4 rw",
    "16 6 0:14 /null /dev/null rw,nosuid,noexec - devtmpfs devtmpfs rw",
    "17 2 0:15 / /proc/acpi ro,relatime - tmpfs tmpfs ro", "18 2 0:14 /null /proc/kcore ro,nosuid - devtmpfs devtmpfs rw",
    "19 3 0:16 / /sys/firmware ro,relatime - tmpfs tmpfs ro", "20 2 0:2 /sys /proc/sys ro,nosuid - proc proc rw",
]


def run_guard(tmp_path, lines, secrets_files=(), mask_files=(), guard=sandbox.GUARD_NAME, mask=None):
    """The guard script, reading `lines` instead of its own mount table and a stand-in
    /run/secrets: (exit code, stderr). The command it execs is `true`."""
    table = tmp_path / "mountinfo"
    table.write_text("\n".join(lines) + "\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for name in secrets_files:
        (secrets / name).write_text("x")
    mask = mask or tmp_path / "crun-mask"
    mask.mkdir(exist_ok=True)
    for name in mask_files:
        (mask / name).write_text("x")
    script = (sandbox.MOUNT_GUARD.replace("/proc/self/mountinfo", str(table))
              .replace("empty_dir /run/secrets", f'empty_dir "{secrets}"')
              .replace('empty_dir "$mp"', f'empty_dir "{mask}"'))
    done = subprocess.run(["sh", "-c", script, guard, W, H, "true"], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home")}, timeout=10)
    return done.returncode, done.stderr


def test_the_guard_accepts_the_mounts_podman_makes(tmp_path):
    assert run_guard(tmp_path, GOOD) == (0, "")


def test_the_guard_accepts_root_podman_crun_masks(tmp_path):
    # crun 1.29.1 on the Fedora 45 VM: the file masks share the container's /dev
    # filesystem ID (0:6 in this fixture). The directory mask is from host /run.
    lines = [line for line in GOOD if line.split()[4] not in {"/proc/acpi", "/proc/kcore", "/sys/firmware"}]
    lines += [
        "17 2 0:28 /crun/.empty-directory /proc/acpi ro,nosuid,nodev - tmpfs tmpfs rw",
        "18 2 0:6 /null /proc/kcore ro,nosuid - tmpfs tmpfs rw",
        "19 3 0:28 /crun/.empty-directory /sys/firmware ro,nosuid,nodev - tmpfs tmpfs rw",
    ]
    assert run_guard(tmp_path, lines) == (0, "")
    code, err = run_guard(tmp_path, lines, mask_files=[".hidden"])
    assert code == 126 and "crun-mask is not empty" in err


@pytest.mark.skipif(os.geteuid() == 0 or not Path("/dev/shm").is_dir(), reason="needs a non-root user and a tmpfs")
def test_a_mask_its_type_may_search_but_not_list_is_checked_by_size(tmp_path):
    """Root Podman on the VM, Codex's container_engine_t: crun's mask is searchable, not listable
    (stage 2.10, 2026-12-03). The guard then needs an empty tmpfs directory: size 40, 2 links."""
    lines = [line for line in GOOD if line.split()[4] != "/proc/acpi"]
    lines.append("17 2 0:28 /crun/.empty-directory /proc/acpi ro,nosuid,nodev - tmpfs tmpfs rw")
    with tempfile.TemporaryDirectory(dir="/dev/shm") as shm:
        mask = Path(shm) / "crun-mask"  # run_guard's stand-in, on a tmpfs
        mask.mkdir()
        try:
            mask.chmod(0o311)
            assert run_guard(tmp_path, lines, mask=mask) == (0, "")
            mask.chmod(0o711)
            (mask / ".hidden").write_text("x")
            mask.chmod(0o311)
            code, err = run_guard(tmp_path, lines, mask=mask)
            assert code == 126 and "is not empty (unlistable" in err
        finally:
            mask.chmod(0o755)


@pytest.mark.parametrize("line, why", [
    ("30 1 0:30 / /etc/pki/x ro - xfs /dev/vda4 ro", "unexpected mount at /etc/pki/x"),
    ("30 3 0:30 /pac-secrets /sys/kernel/x ro,nosuid,nodev - tmpfs tmpfs rw", "unexpected mount at /sys/kernel/x"),
    ("30 3 0:30 / /sys/kernel/x ro,nosuid,nodev - tmpfs tmpfs rw", "unexpected mount at /sys/kernel/x"),
    ("30 2 0:2 /pac /proc/sys ro,nosuid - proc proc rw", "/proc/sys is proc /pac"),
    ("30 2 0:30 /secret /proc/acpi ro - tmpfs tmpfs ro", "/proc/acpi masks with tmpfs /secret"),
    ("30 2 0:28 /crun/.empty-directory /proc/acpi rw,nosuid,nodev - tmpfs tmpfs rw", "is not mounted ro"),
    ("30 2 0:28 /crun/.empty-directory /proc/acpi ro,nosuid - tmpfs tmpfs rw", "is not mounted nodev"),
    ("30 2 0:28 /null /proc/kcore ro,nosuid - tmpfs tmpfs rw", "do not use the container's /dev"),
    ("30 6 253:4 /null /dev/null rw,nosuid - xfs /dev/vda rw", "/dev/null is xfs"),
    ("30 1 0:30 / /mnt shared:5 ro - tmpfs tmpfs ro", "not a private mount"),
    (f"30 1 253:4 /elsewhere/r1/repo {W} rw,nosuid,nodev - xfs /dev/vda4 rw", "the checkout comes from"),
    (f"30 1 253:4 {H} {W} rw,relatime - xfs /dev/vda4 rw", "is not mounted nosuid"),
    ("30 4 0:30 /x /run/secrets ro,nosuid,nodev - tmpfs tmpfs ro", "not the empty tmpfs"),
    ("30 1 0:30 / /a\\040b ro - tmpfs tmpfs ro", "escaped characters"),
])
def test_the_guard_refuses_what_it_does_not_expect(tmp_path, line, why):
    """Each line is added to (or replaces the same mount point in) the good table."""
    mount_point = line.split()[4]
    lines = [g for g in GOOD if g.split()[4] != mount_point] + [line]
    code, err = run_guard(tmp_path, lines)
    assert code == 126 and why in err, err


def test_the_guard_refuses_a_non_empty_secrets_dir_and_a_missing_checkout(tmp_path):
    assert run_guard(tmp_path, GOOD, secrets_files=[".hidden"])[1].endswith("/secrets is not empty\n")
    code, err = run_guard(tmp_path, [g for g in GOOD if W not in g])
    assert code == 126 and "is not mounted" in err


def test_a_read_only_guard_refuses_a_checkout_it_could_write(tmp_path):
    """A reviewer's or scout's container (pac.attempt) runs the guard as pac-sandbox-ro: its
    checkout must be mounted ro, or nothing runs. The check's guard is unchanged."""
    assert any(g.split()[4] == W and g.split()[5].startswith("rw,") for g in GOOD)
    code, err = run_guard(tmp_path, GOOD, guard=sandbox.GUARD_READ_ONLY)
    assert code == 126 and f"{W} is not mounted ro" in err, err
    read_only = [g if g.split()[4] != W else g.replace(f"{W} rw,", f"{W} ro,", 1) for g in GOOD]
    assert read_only != GOOD
    assert run_guard(tmp_path, read_only, guard=sandbox.GUARD_READ_ONLY) == (0, "")
    assert run_guard(tmp_path, read_only) == (0, "")  # a check's guard accepts either, as before
