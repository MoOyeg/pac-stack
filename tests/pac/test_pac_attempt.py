"""pac.attempt with a stand-in podman: the container an attempt gets (its checkout read-write
or read-only by role, its scratch, its environment, no network, no credential), the result
classified as run_agent's is, and timeout, cancellation and budget removing the container.
run_agent's parameters and result are pinned here: the launcher must not change them, or
workflow history no longer replays. The boundary itself: test_pac_attempt_integration.py."""

import dataclasses
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_sandbox as base

from pac import activities, attempt, hostblock, sandbox
from pac import agent as pac_agent

calls, home, runs, sb, workdir = base.calls, base.home, base.runs, base.sb, base.workdir

ROUTE_ENV = {"HOME": "/home/agent", "PATH": "/opt/pac-cli/bin:/usr/bin:/bin", "CODEX_HOME": "/home/agent/.codex",
             "CLAUDE_CONFIG_DIR": "/home/agent/.claude", "DISABLE_AUTOUPDATER": "1", "LANG": "C.UTF-8",
             "TMPDIR": "/var/lib/pac/tmp", "CLAUDE_CODE_TMPDIR": "/var/lib/pac/tmp"}
CLAUDE_OK = json.dumps({"result": "done", "is_error": False})


def spec(workdir, role="implementer", cli="claude", **over):
    values = {"run_id": "abc123", "stage": "implement", "role": role, "cli": cli, "model": "m", "workdir": workdir,
                  "prompt": "do the thing", "max_turns": 5, "timeout": 60, "environment": dict(ROUTE_ENV)}
    values.update(over)
    return attempt.AttemptSpec(**values)


def flags_of(args):
    flags = args[: args.index("stub-image")]
    return flags, [flags[i: i + 2] for i in range(len(flags) - 1)]


def test_an_implementer_gets_its_checkout_read_write_and_nothing_else(sb, workdir):
    launcher = attempt.AttemptLauncher(sb, "stub-image")
    s = spec(workdir)
    args = launcher.argv(s, launcher.container_name(s), launcher.command(s))
    flags, pairs = flags_of(args)
    volumes = [flags[i + 1] for i, a in enumerate(flags) if a == "--volume"]
    assert volumes == [f"/srv/pac/runs/abc123/repo:{workdir}:z,nosuid,nodev"]
    for flag in (["--network", "none"], ["--cap-drop", "ALL"], ["--security-opt", "no-new-privileges"],
                 ["--user", "2001:2000"], ["--cgroup-parent", "pac-agents.slice"], ["--label", "pac.sandbox=1"],
                 ["--label", "pac.kind=attempt"], ["--label", "pac.role=implementer"], ["--workdir", workdir],
                 ["--tmpfs", "/run/secrets:ro,size=4k,mode=0755"], ["--entrypoint", "/bin/sh"]):
        assert flag in pairs, flag
    assert "--read-only" in flags and "--secret" not in args and not any("podman.sock" in a for a in args)
    after = args[args.index("stub-image") + 1:]
    assert after[:2] == ["-c", sandbox.MOUNT_GUARD]
    assert after[2:5] == ["pac-sandbox", workdir, "/srv/pac/runs/abc123/repo"]
    assert after[5:] == launcher.command(s) and after[5] == "claude"  # the CLI, positional after the image
    # Claude runs under the default label; only Codex pools get container_engine_t.
    assert not any(a.startswith("label=type:") for a in flags)


def test_a_reviewer_or_scout_gets_its_checkout_read_only_and_a_guard_that_insists(sb, workdir):
    launcher = attempt.AttemptLauncher(sb, "stub-image")
    for role in ("reviewer", "scout"):
        s = spec(workdir, role=role, cli="codex")
        args = launcher.argv(s, launcher.container_name(s), launcher.command(s))
        flags, pairs = flags_of(args)
        assert [flags[i + 1] for i, a in enumerate(flags) if a == "--volume"] == [
            f"/srv/pac/runs/abc123/repo:{workdir}:ro,z,nosuid,nodev"]
        assert args[args.index("stub-image") + 3] == sandbox.GUARD_READ_ONLY
        assert ["--security-opt", "label=type:container_engine_t"] in pairs
        assert "read-only" in launcher.command(s)  # and Codex's own sandbox is read-only too


def test_the_environment_is_the_routes_less_the_agent_workers_paths(sb, workdir):
    env = attempt.AttemptLauncher.environment(spec(workdir))
    assert env == {"PATH": "/opt/pac-cli/bin:/usr/bin:/bin", "DISABLE_AUTOUPDATER": "1", "LANG": "C.UTF-8",
                   "HOME": "/tmp/home", "TMPDIR": "/tmp", "TMP": "/tmp", "TEMP": "/tmp", "CLAUDE_CODE_TMPDIR": "/tmp",
                   "PAC_SANDBOX": "1"}
    for bad in ("LD_PRELOAD", "BASH_ENV", "BASH_FUNC_x%%", "1X", "A B"):
        with pytest.raises(ValueError, match="may not set"):
            attempt.AttemptLauncher.environment(spec(workdir, environment={bad: "x"}))


def test_settings_that_would_weaken_an_attempt_are_refused(sb, workdir):
    with pytest.raises(ValueError, match="none, or a per-attempt network through egress"):
        attempt.AttemptLauncher(sb, "stub-image", network="pac-isolated")
    with pytest.raises(ValueError, match="SELinux"):
        attempt.AttemptLauncher(sb, "stub-image", selinux_types={"codex": "spc_t"})
    with pytest.raises(ValueError, match="unknown attempt role"):
        spec(workdir, role="publisher")
    with pytest.raises(ValueError, match="not a run's checkout"):  # the launcher mounts nothing else
        launcher = attempt.AttemptLauncher(sb, "stub-image")
        s = spec(str(Path(workdir).parent))
        launcher.argv(s, "x", ["true"])


def test_run_agent_parameters_and_result_are_unchanged():
    """Workflow history holds these: a renamed or added field without a default breaks replay."""
    params = [(f.name, f.default if f.default is not dataclasses.MISSING else "-")
              for f in dataclasses.fields(activities.AgentParams)]
    assert params == [("run_id", "-"), ("stage", "-"), ("cli", "-"), ("model", "-"), ("workdir", "-"),
                      ("prompt_path", "-"), ("read_only", "-"), ("max_turns", "-"), ("timeout", "-"),
                      ("environment", "-")]
    result = [f.name for f in dataclasses.fields(activities.AgentResult)]
    assert result == ["status", "message", "detail", "seconds", "usage", "reset_in_seconds", "log_path"]


def test_the_spec_comes_from_run_agents_parameters(workdir):
    base = {"run_id": "r", "cli": "codex", "model": "m", "workdir": workdir, "prompt_path": "/p", "max_turns": 3, "timeout": 9,
                "environment": {"LANG": "C.UTF-8"}}
    for stage, read_only, role in (("implement", False, "implementer"), ("review", True, "reviewer"),
                                   ("scout", True, "scout"), ("revise-1", False, "implementer")):
        s = attempt.AttemptSpec.from_agent_params(activities.AgentParams(stage=stage, read_only=read_only, **base), "P")
        assert (s.role, s.read_only, s.prompt, s.stage) == (role, read_only, "P", stage)


def test_an_attempt_runs_and_is_classified_as_run_agents_is(sb, home, workdir):
    launcher = attempt.AttemptLauncher(sb, "stub-image")
    log_path = home / "implement.log"
    result = launcher.run(spec(workdir), log_path=str(log_path),
                          command=["bash", "-c", f"echo '{CLAUDE_OK}'; echo chatter >&2"])
    assert (result.status, result.message, result.returncode) == ("ok", "done", 0)
    assert "chatter" in log_path.read_text() and "--- stdout ---" in log_path.read_text()
    rms = [c for c in calls(home) if c[0] == "rm"]
    assert len(rms) == 2 and rms[0][-1] == rms[1][-1] == "pac-attempt-abc123-implement"  # before and after
    # The same output, classified in-process, gives the same result.
    same = pac_agent.outcome("claude", ["claude"], CLAUDE_OK + "\n", "chatter\n", 0, 0.0)
    assert (same.status, same.message) == (result.status, result.message)


def test_owned_launcher_cannot_touch_podman_without_the_lock(sb, home, workdir, tmp_path):
    lock = attempt.LauncherLock(directory=tmp_path)
    launcher = attempt.AttemptLauncher(sb, "stub-image", ownership=lock)
    with pytest.raises(sandbox.SandboxError, match="is not held"):
        launcher.run(spec(workdir))
    assert calls(home) == []


@pytest.mark.parametrize("rules", [
    "",
    'chain input {\n type filter hook input priority -10; policy accept;\n iifname "pac-at-*" counter drop\n}',
    """table inet pac_attempt_hostblock {
        set dns_gateways {
            type ifname . ipv4_addr
        }
        chain input {
            type filter hook input priority -10; policy accept;
            ct state established,related accept
            iifname . ip daddr @dns_gateways udp dport 53 accept
            iifname . ip daddr @dns_gateways tcp dport 53 accept
            iifname "pac-at-*" counter drop
        }
    }""",  # the earlier policy, with a DNS exception: refused now
    """table inet pac_attempt_hostblock {
        chain input {
            type filter hook input priority -10; policy accept;
            ct state established,related accept
            iifname "pac-at-*" counter drop
        }
    }""",
])
def test_host_preflight_checks_live_rules_before_launch(sb, home, workdir, monkeypatch, rules):
    def listing(nft, *args, **kwargs):
        assert args == ("-s", "-t", "-y", "list", "table", "inet", "pac_attempt_hostblock")
        return rules

    monkeypatch.setattr(hostblock, "_nft", listing)
    launcher = attempt.AttemptLauncher(dataclasses.replace(sb, attempt_hostblock_required=True), "stub-image")
    command = ["bash", "-c", f"echo '{CLAUDE_OK}'"]
    if rules.startswith("table inet") and "dns_gateways" not in rules:
        assert launcher.run(spec(workdir), command=command).status == "ok"
    else:
        with pytest.raises(sandbox.SandboxError, match="host block preflight failed"):
            launcher.run(spec(workdir), command=command)
        assert not any(call[0] == "run" for call in calls(home))


def test_a_mount_guard_refusal_or_a_podman_failure_is_told_apart(sb, workdir):
    launcher = attempt.AttemptLauncher(sb, "stub-image")
    refused = launcher.run(spec(workdir), command=["bash", "-c",
                           f"echo '{sandbox.MOUNT_REFUSED} unexpected mount at /etc/pki/x' >&2; exit 126"])
    assert refused.status == "error" and "failed the mount guard" in refused.detail and "/etc/pki/x" in refused.detail
    failed = launcher.run(spec(workdir), command=["bash", "-c", "echo 'Error: no such image' >&2; exit 125"])
    assert failed.status == "error" and "could not start (podman exit 125)" in failed.detail


def test_timeout_cancellation_and_budget_remove_the_container(sb, home, workdir, monkeypatch):
    launcher = attempt.AttemptLauncher(sb, "stub-image")
    timed = launcher.run(spec(workdir, timeout=1), command=["sleep", "2"])
    assert (timed.status, timed.detail) == ("error", "timed out")
    assert [c for c in calls(home) if c[0] == "rm"][-1][-1] == "pac-attempt-abc123-implement"

    def heartbeat(elapsed):
        raise KeyboardInterrupt("cancelled")
    before = len(calls(home))
    with pytest.raises(KeyboardInterrupt):
        launcher.run(spec(workdir), heartbeat=heartbeat, command=["sleep", "2"])
    assert any(c[0] == "rm" for c in calls(home)[before + 1:])  # removed after it started

    budget = pac_agent.Budget(scratch=[workdir], max_bytes=2**40, floor_path=workdir, floor_bytes=2**60, marker="m")
    over = launcher.run(spec(workdir), budget=budget, command=["sleep", "2"])
    assert over.status == "budget" and "below the" in over.detail
