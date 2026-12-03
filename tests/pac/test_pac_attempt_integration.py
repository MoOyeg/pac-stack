"""The attempt boundary against a real Podman (pac.attempt): an implementer writes its checkout,
a reviewer cannot, attempts running at once see neither each other's checkout nor scratch, and
a timeout, a cancellation or an earlier try's leftover leaves no container behind. Skipped
without Podman or the test image, as test_pac_sandbox_integration.py is.

The CLI is a stand-in (a bash script printing Claude's JSON result): no agent CLI, login or
network is involved. Rootless here, so the evidence is *tested locally*; the same tests on the
disposable VM, under root Podman with SELinux enforcing, are what the switch of run_agent waits for.
"""

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_sandbox_integration as base

from pac import attempt, sandbox

IMAGE, REASON, make, podman, runs = base.IMAGE, base.REASON, base.make, base.podman, base.runs

pytestmark = pytest.mark.skipif(bool(REASON), reason=REASON)
CLAUDE_OK = """printf '%s\\n' '{"result": "done", "is_error": false}'"""


def launch(runs, run="run1", role="implementer", stage=None, script="true", timeout=60, heartbeat=None, **over):
    launcher = attempt.AttemptLauncher(make(runs, **over), IMAGE)
    spec = attempt.AttemptSpec(run_id=run, stage=stage or role, role=role, cli="claude", model="m",
                               workdir=str(runs / run / "repo"), prompt="p", max_turns=1, timeout=timeout)
    result = launcher.run(spec, heartbeat=heartbeat, command=["bash", "-c", f"{script}\n{CLAUDE_OK}"])
    return result, launcher.container_name(spec)


def output(log):
    """What the attempt printed, from its log: not the `$ command` header, which quotes the script."""
    return log.read_text().split("--- stdout ---", 1)[1]


def gone(name):
    return podman("container", "exists", name).returncode == 1


def test_an_implementer_writes_its_checkout(runs):
    repo = runs / "run1" / "repo"
    wrote, name = launch(runs, script='echo changed > README && echo new > added && echo "HOME=$HOME TMPDIR=$TMPDIR" >&2')
    assert wrote.status == "ok", wrote.detail
    assert (repo / "README").read_text() == "changed\n" and (repo / "added").read_text() == "new\n"
    assert gone(name)


def test_a_reviewers_write_is_refused_by_the_kernel(runs, tmp_path):
    repo = runs / "run1" / "repo"
    log = tmp_path / "reviewer.log"
    launcher = attempt.AttemptLauncher(make(runs), IMAGE)
    spec = attempt.AttemptSpec(run_id="run1", stage="review", role="reviewer", cli="claude", model="m",
                               workdir=str(repo), prompt="p", max_turns=1, timeout=60)
    result = launcher.run(spec, log_path=str(log), command=["bash", "-c", f"""
        exec 3>&1 1>&2   # the probe's lines to stderr; stdout is the CLI's JSON result
        echo review > README || echo README-REFUSED
        touch planted || echo NEW-REFUSED
        echo notes > "$TMPDIR/notes" && echo SCRATCH-OK
        {CLAUDE_OK} >&3"""])
    out = output(log)
    assert result.status == "ok", out
    assert "README-REFUSED" in out and "NEW-REFUSED" in out and "SCRATCH-OK" in out, out
    assert "Read-only file system" in out, out
    assert (repo / "README").read_text() == "the checkout\n" and not (repo / "planted").exists()


def test_a_read_only_role_never_runs_on_a_writable_checkout(runs):
    """If the launcher lost :ro, the guard (pac-sandbox-ro) refuses before the CLI starts: the
    stand-in's write would have succeeded, and it never happens."""
    repo = runs / "run1" / "repo"
    sb = make(runs)
    launcher = attempt.AttemptLauncher(sb, IMAGE)
    spec = attempt.AttemptSpec(run_id="run1", stage="review", role="reviewer", cli="claude", model="m",
                               workdir=str(repo), prompt="p", max_turns=1, timeout=60)
    name = launcher.container_name(spec)
    argv = launcher.argv(spec, name, ["bash", "-c", "echo WROTE > planted"])
    argv = [a.replace(":ro,z,", ":z,") for a in argv]  # the fault: a writable mount for a reviewer
    done = sb.supervise(name, argv, 60, split=True)
    assert done.code == 126 and "is not mounted ro" in done.err, done
    assert not (repo / "planted").exists()
    assert gone(name)


def test_attempts_at_once_see_neither_each_others_checkout_nor_scratch(runs, tmp_path):
    """Two attempts of two runs, running together. A's scratch and checkout hold sentinels
    while B looks for them: B has its own checkout, /tmp and pid namespace, and no runs directory."""
    log = tmp_path / "b.log"
    hold = threading.Event()

    def a():
        result, name = launch(runs, run="run1",
                              script="echo SENTINEL-A-SCRATCH > /tmp/a-scratch; echo SENTINEL-A-REPO > a-repo; sleep 6")
        if result.status == "ok" and gone(name):
            hold.set()

    thread = threading.Thread(target=a)
    thread.start()
    deadline = time.monotonic() + 30
    while not (runs / "run1" / "repo" / "a-repo").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    launcher = attempt.AttemptLauncher(make(runs), IMAGE)
    spec = attempt.AttemptSpec(run_id="run2", stage="implement", role="implementer", cli="claude", model="m",
                               workdir=str(runs / "run2" / "repo"), prompt="p", max_turns=1, timeout=60)
    b = launcher.run(spec, log_path=str(log), command=["bash", "-c", f"""
        exec 3>&1 1>&2
        echo tmp=$(ls -A /tmp | tr '\\n' ' ')
        cat /tmp/a-scratch "{runs}/run1/repo/a-repo" 2>&1
        echo runs=$(ls -A "{runs}" 2>&1 | tr '\n' ' ')
        grep -rl SENTINEL-A /tmp /var/tmp /run 2>/dev/null; echo grep-done
        echo procs=$(ls /proc | grep -c '^[0-9]')
        cat secret.txt
        {CLAUDE_OK} >&3"""])
    thread.join(60)
    out = output(log)
    assert b.status == "ok", out
    assert hold.is_set(), "attempt A did not finish cleanly"
    assert "SENTINEL-A" not in out, out
    assert "SENTINEL-OTHER-RUN" in out, out  # B's own checkout is there
    assert out.count("No such file or directory") == 2, out  # A's scratch, A's checkout
    # The checkout is mounted at its own path: of the runs directory, B sees only its own run.
    assert out.split("runs=")[1].split("\n")[0].split() == ["run2"], out
    procs = int(out.split("procs=")[1].split()[0])
    assert procs < 10, out


def test_a_timeout_removes_the_container(runs):
    result, name = launch(runs, script="sleep 120", timeout=3)
    assert (result.status, result.detail) == ("error", "timed out")
    assert gone(name)


def test_a_cancellation_removes_the_container(runs):
    started = []

    def heartbeat(elapsed):
        started.append(elapsed)
        if elapsed > 2:
            raise KeyboardInterrupt("the activity was cancelled")

    with pytest.raises(KeyboardInterrupt):
        launch(runs, script="sleep 120", heartbeat=heartbeat)
    assert started and gone(attempt.NAME_PREFIX + "run1-implementer")


def test_an_earlier_tries_container_is_gone_before_the_next_starts(runs):
    """A lost worker can leave its attempt's container running in the checkout; the next try
    of the same attempt removes it first."""
    name = attempt.NAME_PREFIX + "run1-implementer"
    left = podman("run", "-d", "--name", name, "--label", f"{sandbox.LABEL}=1", "--network", "none",
                  IMAGE, "sleep", "300")
    assert left.returncode == 0, left.stderr
    result, same = launch(runs)
    assert same == name and result.status == "ok", result.detail
    assert gone(name)
