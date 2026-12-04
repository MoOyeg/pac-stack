"""pac.attempt_egress with a stand-in podman and nft: the per-attempt network (its bridge under
the host block's prefix, no DNS, what Podman reports checked), the proxy, the attempt's proxy
settings, the launch preflight (the network unchanged, the live block covering its bridge),
and teardown whatever fails. The real thing (root Podman, nftables):
test_pac_attempt_egress_integration.py."""

import dataclasses
import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_sandbox as base
from test_pac_attempt import CLAUDE_OK, spec

from pac import attempt, attempt_egress, config, hostblock, sandbox

home, runs, workdir = base.home, base.runs, base.workdir

OUTBOUND = "pac-attempt-egress"
STUB = r'''#!PYTHON
# A podman stand-in for networks and the proxy. State in $HOME/state.json; every call logged.
import json, os, sys
home = os.environ["HOME"]
args = sys.argv[1:]
with open(f"{home}/podman.jsonl", "a") as f:
    f.write(json.dumps(args) + "\n")
path = f"{home}/state.json"
state = json.load(open(path)) if os.path.exists(path) else {"networks": {}, "containers": []}
def save():
    json.dump(state, open(path, "w"))
def flag(name):
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a == name]
def over(name):
    p = f"{home}/{name}"
    return open(p).read() if os.path.exists(p) else None
if args[:2] == ["network", "create"]:
    name = args[-1]
    opts = dict(o.split("=", 1) for o in flag("-o"))
    state["networks"][name] = {"name": name, "driver": "bridge", "network_interface": flag("--interface-name")[0],
                               "internal": "--internal" in args, "options": opts, "ipv6_enabled": False,
                               "dns_enabled": "--disable-dns" not in args,
                               # As Podman does: no gateway for an internal network without DNS.
                               "subnets": [{"subnet": "10.89.7.0/24"} if "--disable-dns" in args
                                           else {"subnet": "10.89.7.0/24", "gateway": "10.89.7.1"}]}
    extra = over("net_override.json")
    if extra:
        state["networks"][name].update(json.loads(extra))
    save(); sys.exit(0)
if args[:2] == ["network", "inspect"]:
    name = args[2]
    if name == "OUTBOUND":
        print(json.dumps([{"name": name, "driver": "bridge", "internal": over("outbound_internal") is not None}]))
        sys.exit(0 if over("no_outbound") is None else 125)
    if name not in state["networks"]:
        sys.exit(125)
    # Someone changes the network between provisioning (one inspect) and the launch preflight.
    later = over("changed_after_provision.json")
    seen = int(over("inspected") or 0) + 1
    open(f"{home}/inspected", "w").write(str(seen))
    if later and seen > 1:
        state["networks"][name].update(json.loads(later)); save()
    print(json.dumps([state["networks"][name]])); sys.exit(0)
if args[:2] == ["network", "exists"]:
    sys.exit(0 if args[2] in state["networks"] else 1)
if args[:2] == ["network", "rm"]:
    if over("network_rm_fails") is not None:
        print("network is busy", file=sys.stderr); sys.exit(2)
    state["networks"].pop(args[-1], None); save(); sys.exit(0)
if args[:2] == ["run", "-d"]:
    if over("proxy_fails") is not None:
        sys.exit(125)
    state["containers"].append(flag("--name")[0]); save(); sys.exit(0)
if args[0] == "logs":
    print("" if over("proxy_silent") is not None else "attempt x: listening on 10.89.7.1:3128"); sys.exit(0)
if args[:2] == ["container", "inspect"]:
    print("true" if args[-1] in state["containers"] else "false"); sys.exit(0)
if args[:2] == ["container", "exists"]:
    sys.exit(0 if args[-1] in state["containers"] else 1)
if args[0] == "rm":
    if args[-1] in state["containers"]:
        state["containers"].remove(args[-1]); save()
    sys.exit(0)
if args[0] == "run":  # the attempt: run its command as the container would
    rest = args[args.index("stub-image") + 6:]
    with open(f"{home}/at_launch.json", "w") as f:  # what was there when it started
        json.dump({"networks": sorted(state["networks"]), "containers": state["containers"]}, f)
    os.umask(0o022); os.execvp(rest[0], rest)
sys.exit(1)
'''.replace("PYTHON", sys.executable).replace("OUTBOUND", OUTBOUND)


class FakeNft:
    """The deployed table as hostblock._nft lists it; `deployed` False when it is gone."""

    def __init__(self):
        self.deployed, self.calls = True, []

    def __call__(self, nft, *args, rules=None):
        self.calls.append(args)
        if args[:2] == ("-s", "-t"):
            if not self.deployed:
                raise hostblock.HostBlockError("Error: No such file or directory")
            return ("table inet pac_attempt_hostblock {\nchain input {\n" + hostblock._INPUT_CHAIN + "\n"
                    + "\n".join(hostblock._DEPLOYED_RULES) + "\n}\n}\n")
        raise AssertionError(args)


@pytest.fixture
def nft(monkeypatch):
    fake = FakeNft()
    monkeypatch.setattr(hostblock, "_nft", fake)
    return fake


@pytest.fixture
def sb(home, runs, monkeypatch):
    stub = home / "podman"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(sandbox, "REMOVE_RETRY_SECONDS", 0)
    monkeypatch.setattr(attempt_egress, "READY_SECONDS", 0.5)
    return sandbox.Sandbox(image="stub-image", runs_dir=str(runs), runs_host_dir="/srv/pac/runs", network="none",
                           user="2001:2000", cgroup_parent="pac-agents.slice", podman=str(stub),
                           attempt_hostblock_required=True)


CONFIG = attempt_egress.EgressConfig(image="stub-proxy-image", outbound_network=OUTBOUND,
                                     allow={"claude": frozenset({"api.anthropic.com"}),
                                            "codex": frozenset({"chatgpt.com", "api.openai.com"})})


@pytest.fixture
def egress(sb, nft):
    return attempt_egress.AttemptEgress(sb, CONFIG, host_addresses=lambda: frozenset({"192.0.2.10", "::1"}))


def podman_calls(home):
    log = home / "podman.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def state(home):
    return json.loads((home / "state.json").read_text())


EMPTY = {"networks": {}, "containers": []}


def test_names_are_deterministic_and_the_bridge_is_under_the_host_blocks_prefix():
    net, bridge, proxy = attempt_egress.names("pac-attempt-abc123-implement")
    assert attempt_egress.names("pac-attempt-abc123-implement") == (net, bridge, proxy)
    assert net.startswith("pac-att-abc123-implement-") and proxy == "pac-attempt-abc123-implement-egress"
    assert bridge.startswith(hostblock.BRIDGE_PREFIX) and len(bridge) <= 15
    assert attempt_egress.names("pac-attempt-abc123-review")[1] != bridge


def test_provision_makes_a_network_without_dns_and_starts_the_proxy(egress, home, nft):
    path = egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    net, bridge, proxy = attempt_egress.names("pac-attempt-abc123-implement")
    assert (path.network, path.bridge, path.gateway, path.proxy_address) == (net, bridge, "", "10.89.7.1")
    create = next(c for c in podman_calls(home) if c[:2] == ["network", "create"])
    assert create[-1] == net and "--internal" in create and ["-o", "isolate=strict"] == create[3:5]
    assert "--disable-dns" in create and create[create.index("--interface-name") + 1] == bridge
    assert nft.calls == []  # nothing on the host's firewall changes for an attempt
    run = next(c for c in podman_calls(home) if c[:2] == ["run", "-d"])
    flags = run[: run.index("stub-proxy-image")]
    pairs = [flags[i: i + 2] for i in range(len(flags) - 1)]
    for flag in (["--network", f"{net}:ip=10.89.7.1"], ["--network", OUTBOUND], ["--cap-drop", "ALL"],
                 ["--user", "65534:65534"], ["--security-opt", "no-new-privileges"],
                 ["--cgroup-parent", "pac-agents.slice"], ["--entrypoint", "python3"], ["--name", proxy]):
        assert flag in pairs, flag
    assert "--read-only" in flags
    command = run[run.index("stub-proxy-image") + 1:]
    assert command[:5] == ["-I", attempt_egress.PROXY_SCRIPT, "--listen", "10.89.7.1:3128", "--attempt"]
    allowed = [command[i + 1] for i, a in enumerate(command) if a == "--allow"]
    hosts = [command[i + 1] for i, a in enumerate(command) if a == "--host-address"]
    assert allowed == ["api.openai.com", "chatgpt.com"] and hosts == ["192.0.2.10", "::1"]
    # A numeric proxy address: the attempt needs no DNS to find it.
    assert path.environment()["HTTPS_PROXY"] == "http://10.89.7.1:3128"


def test_a_gateway_podman_does_report_is_kept_off_the_proxys_address():
    info = {"name": "n", "driver": "bridge", "network_interface": "pac-at-1", "internal": True,
            "options": {"isolate": "strict"}, "dns_enabled": False,
            "subnets": [{"subnet": "10.89.7.0/24", "gateway": "10.89.7.1"}]}
    assert attempt_egress.checked_network(info, "n", "pac-at-1") == ("10.89.7.0/24", "10.89.7.1")
    assert attempt_egress.proxy_address("10.89.7.0/24", "10.89.7.1") == "10.89.7.2"
    assert attempt_egress.proxy_address("10.89.7.0/24", "") == "10.89.7.1"


@pytest.mark.parametrize("override, problem", [
    ({"network_interface": "podman3"}, "bridge 'podman3'"),
    ({"internal": False}, "not internal"),
    ({"options": {}}, "not isolate=strict"),
    ({"dns_enabled": True}, "DNS enabled"),
    ({"dns_enabled": None}, "DNS enabled"),  # not reported: not known to be off
    ({"ipv6_enabled": True}, "IPv6 enabled"),
    ({"subnets": []}, "0 subnets"),
    ({"subnets": [{"subnet": "10.89.7.0/24", "gateway": "10.89.8.1"}]}, "with gateway 10.89.8.1"),
    ({"subnets": [{"subnet": "10.89.7.0/30"}]}, "with gateway none"),
    ({"subnets": [{"subnet": "fd00::/64", "gateway": "fd00::1"}]}, "subnet fd00::/64"),
])
def test_a_network_podman_made_otherwise_is_refused_and_removed(egress, home, override, problem):
    (home / "net_override.json").write_text(json.dumps(override))
    with pytest.raises(sandbox.SandboxError, match=problem):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert state(home) == EMPTY
    assert not any(c[:2] == ["run", "-d"] for c in podman_calls(home))


@pytest.mark.parametrize("trouble", ["proxy_fails", "proxy_silent"])
def test_a_proxy_that_fails_or_never_listens_leaves_nothing(egress, home, trouble):
    (home / trouble).write_text("")
    with pytest.raises(sandbox.SandboxError, match="proxy|run -d"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert state(home) == EMPTY


def test_no_allowlist_or_no_outbound_network_starts_nothing(egress, home):
    with pytest.raises(sandbox.SandboxError, match="no egress allowlist for agy"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "agy")
    (home / "outbound_internal").write_text("")
    with pytest.raises(sandbox.SandboxError, match="missing or internal"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert not any(c[:2] == ["network", "create"] for c in podman_calls(home))


@pytest.mark.parametrize("bridge, ok", [("pac-at-1234abcd", True), ("podman3", False), ("pac-at", False),
                                        ("pac-at-toolongname1", False)])
def test_the_preflight_wants_the_live_block_covering_this_bridge(nft, bridge, ok):
    if ok:
        hostblock.require_covered(bridge)
    else:
        with pytest.raises(hostblock.HostBlockError, match="does not cover it"):
            hostblock.require_covered(bridge)
    nft.deployed = False
    with pytest.raises(hostblock.HostBlockError):
        hostblock.require_covered("pac-at-1234abcd")


def test_teardown_removes_everything_and_tries_each_part(egress, home):
    path = egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    (home / "network_rm_fails").write_text("")
    with pytest.raises(sandbox.SandboxError, match="network rm"):
        egress.teardown("pac-attempt-abc123-implement")
    assert state(home)["containers"] == []  # the proxy went regardless
    assert path.network in state(home)["networks"]
    (home / "network_rm_fails").unlink()
    egress.teardown("pac-attempt-abc123-implement")
    egress.teardown("pac-attempt-abc123-implement")  # nothing left is fine
    assert state(home) == EMPTY


def test_an_earlier_tries_leftovers_go_before_a_new_path(egress, home):
    egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    before = len(podman_calls(home))
    egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert len(state(home)["networks"]) == 1 and len(state(home)["containers"]) == 1
    second = podman_calls(home)[before:]
    removed = [i for i, c in enumerate(second) if c[:2] == ["network", "rm"] or c[0] == "rm"]
    created = next(i for i, c in enumerate(second) if c[:2] == ["network", "create"])
    assert len(removed) == 2 and max(removed) < created  # the old proxy and network, before the new


# ---- through the launcher ----------------------------------------------------------------------
def test_a_networked_attempt_runs_on_its_own_network_with_its_proxy_and_leaves_nothing(egress, sb, workdir, home, nft):
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)
    s = spec(workdir, environment={**spec(workdir).environment, "HTTPS_PROXY": "http://elsewhere:1",
                                   "NO_PROXY": "*"})
    result = launcher.run(s, command=["bash", "-c", f"echo '{CLAUDE_OK}'"])
    assert result.status == "ok"
    net, _bridge, proxy = attempt_egress.names(launcher.container_name(s))
    assert json.loads((home / "at_launch.json").read_text()) == {"networks": [net], "containers": [proxy]}
    run = next(c for c in podman_calls(home) if c[0] == "run" and c[1] == "--rm")
    flags = run[: run.index("stub-image")]
    pairs = [flags[i: i + 2] for i in range(len(flags) - 1)]
    assert ["--network", net] in pairs and ["--network", "none"] not in pairs
    env = [flags[i + 1] for i, a in enumerate(flags) if a == "--env"]
    assert "HTTPS_PROXY=http://10.89.7.1:3128" in env and "NO_PROXY=" in env
    assert not any("elsewhere" in e or e == "NO_PROXY=*" for e in env)
    # The preflight checked the live block, then the attempt ran.
    assert nft.calls == [("-s", "-t", "-y", "list", "table", "inet", "pac_attempt_hostblock")]
    assert state(home) == EMPTY


@pytest.mark.parametrize("trouble, why", [
    ("block_gone", "host block preflight failed"),
    ({"network_interface": "podman9"}, "is not as required: bridge 'podman9'"),
    ({"dns_enabled": True}, "is not as required: DNS enabled"),
    ({"subnets": [{"subnet": "10.89.8.0/24"}]}, "changed since it was provisioned"),
])
def test_a_networked_attempt_is_not_started_unless_the_preflight_passes(egress, sb, workdir, home, nft, trouble, why):
    if trouble == "block_gone":
        nft.deployed = False
    else:
        (home / "changed_after_provision.json").write_text(json.dumps(trouble))
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)
    with pytest.raises(sandbox.SandboxError, match=why):
        launcher.run(spec(workdir), command=["bash", "-c", f"echo '{CLAUDE_OK}'"])
    assert not any(c[0] == "run" and c[1] == "--rm" for c in podman_calls(home))
    assert state(home) == EMPTY


def test_cancellation_tears_the_path_down(egress, sb, workdir, home):
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)

    def cancel(_elapsed):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        launcher.run(spec(workdir), heartbeat=cancel, command=["sleep", "2"])
    assert state(home) == EMPTY


def test_egress_needs_the_host_block_and_none_stays_the_default(sb, egress, workdir):
    with pytest.raises(ValueError, match="needs the host block"):
        attempt.AttemptLauncher(dataclasses.replace(sb, attempt_hostblock_required=False), "stub-image", egress=egress)
    plain = attempt.AttemptLauncher(sb, "stub-image")
    s = spec(workdir, environment={"HTTPS_PROXY": "http://elsewhere:1"})
    args = plain.argv(s, plain.container_name(s), ["true"])
    assert args[args.index("--network") + 1] == "none" and "HTTPS_PROXY=http://elsewhere:1" not in args


def test_routes_configure_it_and_refuse_what_is_not_a_name(tmp_path):
    def routes(egress):
        path = tmp_path / "routes.yaml"
        path.write_text(json.dumps({"runs_dir": "/var/lib/pac/runs", "routes": {}, "sandbox": {
            "image": "i", "runs_host_dir": "/srv/runs", "attempt_hostblock_required": True,
            **({"attempt_egress": egress} if egress is not None else {})}}))
        return config.load_routes(path)

    assert attempt_egress.EgressConfig.from_routes(routes(None)) is None
    got = attempt_egress.EgressConfig.from_routes(routes({"image": "localhost/pac-stack/pac:latest",
                                                          "outbound_network": OUTBOUND,
                                                          "allow": {"codex": ["ChatGPT.com.", "api.openai.com"]}}))
    assert got.allow == {"codex": frozenset({"chatgpt.com", "api.openai.com"})}
    assert sandbox.Sandbox.from_routes(routes({"image": "x", "outbound_network": OUTBOUND, "allow": {}}))
    for bad, why in (({"image": "", "outbound_network": OUTBOUND}, "image"),
                     ({"image": "x", "outbound_network": "a b"}, "network name"),
                     ({"image": "x", "outbound_network": OUTBOUND, "allow": {"codex": ["1.2.3.4"]}}, "not host names"),
                     ({"image": "x", "outbound_network": OUTBOUND, "allow": {"codex": ["*.openai.com"]}}, "not host names"),
                     ({"image": "x", "outbound_network": OUTBOUND, "allow": {"codex": []}}, "non-empty"),
                     ({"image": "x", "outbound_network": OUTBOUND, "extra": 1}, "unknown keys")):
        with pytest.raises(ValueError, match=why):
            attempt_egress.EgressConfig.from_routes(routes(bad))
