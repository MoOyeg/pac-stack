"""pac.attempt_egress with a stand-in podman and nft: the per-attempt network (its bridge under
the host block's prefix, what Podman reports checked), the registration of its bridge and
gateway, the proxy, the attempt's proxy settings, the launch preflight, and teardown whatever
fails. The real thing (root Podman, nftables): test_pac_attempt_egress_integration.py."""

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
                               "subnets": [{"subnet": "10.89.7.0/24", "gateway": "10.89.7.1"}]}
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
    print("" if over("proxy_silent") is not None else "attempt x: listening on 10.89.7.2:3128"); sys.exit(0)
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
    if over("attempt_checks") is not None:  # what the attempt saw at launch
        with open(f"{home}/at_launch.json", "w") as f:
            json.dump({"networks": sorted(state["networks"]), "containers": state["containers"]}, f)
    os.umask(0o022); os.execvp(rest[0], rest)
sys.exit(1)
'''.replace("PYTHON", sys.executable).replace("OUTBOUND", OUTBOUND)


class FakeNft:
    """The deployed table, and its dns_gateways set, as hostblock._nft sees them."""

    def __init__(self):
        self.pairs, self.deployed, self.calls = set(), True, []

    def __call__(self, nft, *args, rules=None):
        self.calls.append(args)
        if args[:2] == ("-s", "-t"):
            if not self.deployed:
                raise hostblock.HostBlockError("Error: No such file or directory")
            return ("table inet pac_attempt_hostblock {\nset dns_gateways {\ntype ifname . ipv4_addr\n}\n"
                    "chain input {\n" + hostblock._INPUT_CHAIN + "\n" + "\n".join(hostblock._DEPLOYED_RULES)
                    + "\n}\n}\n")
        if args[:2] == ("-j", "list"):
            elems = [{"concat": list(p)} for p in sorted(self.pairs)]
            return json.dumps({"nftables": [{"metainfo": {}}, {"set": {"name": "dns_gateways", "elem": elems}}]})
        if args[0] in ("add", "delete") and args[1] == "element":
            iface, _, addr = args[-1].strip("{} ").partition(" . ")
            pair = (iface.strip('"'), addr)
            if args[0] == "add":
                self.pairs.add(pair)
            elif pair in self.pairs:
                self.pairs.remove(pair)
            else:
                raise hostblock.HostBlockError("Error: No such file or directory")
            return ""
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


def test_names_are_deterministic_and_the_bridge_is_under_the_host_blocks_prefix():
    net, bridge, proxy = attempt_egress.names("pac-attempt-abc123-implement")
    assert attempt_egress.names("pac-attempt-abc123-implement") == (net, bridge, proxy)
    assert net.startswith("pac-att-abc123-implement-") and proxy == "pac-attempt-abc123-implement-egress"
    assert bridge.startswith(hostblock.BRIDGE_PREFIX) and len(bridge) <= 15
    assert attempt_egress.names("pac-attempt-abc123-review")[1] != bridge


def test_provision_makes_the_network_registers_it_and_starts_the_proxy(egress, home, nft):
    path = egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    net, bridge, proxy = attempt_egress.names("pac-attempt-abc123-implement")
    assert (path.network, path.bridge, path.gateway, path.proxy_address) == (net, bridge, "10.89.7.1", "10.89.7.2")
    create = next(c for c in podman_calls(home) if c[:2] == ["network", "create"])
    assert create[-1] == net and "--internal" in create and ["-o", "isolate=strict"] == create[3:5]
    assert create[create.index("--interface-name") + 1] == bridge
    assert nft.pairs == {(bridge, "10.89.7.1")}
    run = next(c for c in podman_calls(home) if c[:2] == ["run", "-d"])
    flags = run[: run.index("stub-proxy-image")]
    pairs = [flags[i: i + 2] for i in range(len(flags) - 1)]
    for flag in (["--network", f"{net}:ip=10.89.7.2"], ["--network", OUTBOUND], ["--cap-drop", "ALL"],
                 ["--user", "65534:65534"], ["--security-opt", "no-new-privileges"],
                 ["--cgroup-parent", "pac-agents.slice"], ["--entrypoint", "python3"], ["--name", proxy]):
        assert flag in pairs, flag
    assert "--read-only" in flags
    command = run[run.index("stub-proxy-image") + 1:]
    assert command[:5] == ["-I", attempt_egress.PROXY_SCRIPT, "--listen", "10.89.7.2:3128", "--attempt"]
    allowed = [command[i + 1] for i, a in enumerate(command) if a == "--allow"]
    hosts = [command[i + 1] for i, a in enumerate(command) if a == "--host-address"]
    assert allowed == ["api.openai.com", "chatgpt.com"] and hosts == ["192.0.2.10", "::1"]
    assert path.environment()["HTTPS_PROXY"] == "http://10.89.7.2:3128"


@pytest.mark.parametrize("override, problem", [
    ({"network_interface": "podman3"}, "bridge 'podman3'"),
    ({"internal": False}, "not internal"),
    ({"options": {}}, "not isolate=strict"),
    ({"ipv6_enabled": True}, "IPv6 enabled"),
    ({"subnets": []}, "0 subnets"),
    ({"subnets": [{"subnet": "10.89.7.0/24", "gateway": "10.89.8.1"}]}, "with gateway"),
    ({"subnets": [{"subnet": "fd00::/64", "gateway": "fd00::1"}]}, "subnet fd00::/64"),
])
def test_a_network_podman_made_otherwise_is_refused_and_removed(egress, home, nft, override, problem):
    (home / "net_override.json").write_text(json.dumps(override))
    with pytest.raises(sandbox.SandboxError, match=problem):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert state(home)["networks"] == {} and nft.pairs == set()
    assert not any(c[:2] == ["run", "-d"] for c in podman_calls(home))


@pytest.mark.parametrize("trouble", ["proxy_fails", "proxy_silent"])
def test_a_proxy_that_fails_or_never_listens_leaves_nothing(egress, home, nft, trouble):
    (home / trouble).write_text("")
    with pytest.raises(sandbox.SandboxError, match="proxy|run -d"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert state(home) == {"networks": {}, "containers": []} and nft.pairs == set()


def test_no_allowlist_or_no_outbound_network_starts_nothing(egress, home, nft):
    with pytest.raises(sandbox.SandboxError, match="no egress allowlist for agy"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "agy")
    (home / "outbound_internal").write_text("")
    with pytest.raises(sandbox.SandboxError, match="missing or internal"):
        egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert not any(c[:2] == ["network", "create"] for c in podman_calls(home)) and nft.pairs == set()


def test_registration_refuses_a_bridge_outside_the_prefix(nft):
    with pytest.raises(hostblock.HostBlockError, match="not under pac-at-"):
        hostblock.register("podman3", "10.89.7.1")
    with pytest.raises(ValueError):
        hostblock.register("pac-at-x", "fd00::1")
    assert nft.pairs == set()


def test_registration_replaces_a_stale_gateway_on_the_same_bridge(nft):
    nft.pairs = {("pac-at-aaaa", "10.89.1.1"), ("pac-at-bbbb", "10.89.2.1")}
    hostblock.register("pac-at-aaaa", "10.89.9.1")
    assert nft.pairs == {("pac-at-aaaa", "10.89.9.1"), ("pac-at-bbbb", "10.89.2.1")}


@pytest.mark.parametrize("pairs, ok", [
    ({("pac-at-aaaa", "10.89.1.1")}, True),
    ({("pac-at-aaaa", "10.89.1.1"), ("pac-at-bbbb", "10.89.2.1")}, True),
    (set(), False),
    ({("pac-at-aaaa", "10.89.5.1")}, False),
    ({("pac-at-aaaa", "10.89.1.1"), ("pac-at-aaaa", "10.89.5.1")}, False),
])
def test_the_preflight_wants_exactly_this_pair(nft, pairs, ok):
    nft.pairs = set(pairs)
    if ok:
        hostblock.require_registered("pac-at-aaaa", "10.89.1.1")
    else:
        with pytest.raises(hostblock.HostBlockError, match="dns_gateways holds"):
            hostblock.require_registered("pac-at-aaaa", "10.89.1.1")
    nft.deployed = False
    with pytest.raises(hostblock.HostBlockError):
        hostblock.require_registered("pac-at-aaaa", "10.89.1.1")


def test_teardown_removes_everything_and_tries_each_part(egress, home, nft):
    path = egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    (home / "network_rm_fails").write_text("")
    with pytest.raises(sandbox.SandboxError, match="network rm"):
        egress.teardown("pac-attempt-abc123-implement")
    assert state(home)["containers"] == [] and nft.pairs == set()  # the others went regardless
    assert path.network in state(home)["networks"]
    (home / "network_rm_fails").unlink()
    egress.teardown("pac-attempt-abc123-implement")
    egress.teardown("pac-attempt-abc123-implement")  # nothing left is fine
    assert state(home)["networks"] == {}


def test_an_earlier_tries_leftovers_go_before_a_new_path(egress, home, nft):
    egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    nft.pairs.add((attempt_egress.names("pac-attempt-abc123-implement")[1], "10.89.3.1"))  # a stale gateway
    egress.provision("pac-attempt-abc123-implement", "abc123", "codex")
    assert len(state(home)["networks"]) == 1 and len(state(home)["containers"]) == 1
    assert nft.pairs == {(attempt_egress.names("pac-attempt-abc123-implement")[1], "10.89.7.1")}


# ---- through the launcher ----------------------------------------------------------------------
def test_a_networked_attempt_runs_on_its_own_network_with_its_proxy_and_leaves_nothing(egress, sb, workdir, home, nft):
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)
    s = spec(workdir, environment={**spec(workdir).environment, "HTTPS_PROXY": "http://elsewhere:1",
                                   "NO_PROXY": "*"})
    (home / "attempt_checks").write_text("")
    result = launcher.run(s, command=["bash", "-c", f"echo '{CLAUDE_OK}'"])
    assert result.status == "ok"
    net, bridge, proxy = attempt_egress.names(launcher.container_name(s))
    seen = json.loads((home / "at_launch.json").read_text())
    assert seen == {"networks": [net], "containers": [proxy]}
    run = next(c for c in podman_calls(home) if c[0] == "run" and c[1] == "--rm")
    flags = run[: run.index("stub-image")]
    pairs = [flags[i: i + 2] for i in range(len(flags) - 1)]
    assert ["--network", net] in pairs and ["--network", "none"] not in pairs
    env = [flags[i + 1] for i, a in enumerate(flags) if a == "--env"]
    assert "HTTPS_PROXY=http://10.89.7.2:3128" in env and "NO_PROXY=" in env
    assert not any("elsewhere" in e or e == "NO_PROXY=*" for e in env)
    # The preflight ran against the exact pair, before the attempt.
    assert ("-j", "list", "set", "inet", "pac_attempt_hostblock", "dns_gateways") in nft.calls
    assert state(home) == {"networks": {}, "containers": []} and nft.pairs == set()


def test_a_networked_attempt_is_not_started_when_its_registration_is_gone(egress, sb, workdir, home, nft, monkeypatch):
    real = hostblock.require_registered

    def lose_it(interface, gateway, nft_bin="nft"):
        hostblock_fake.pairs.clear()  # someone removed it between provisioning and launch
        return real(interface, gateway, nft_bin)

    hostblock_fake = nft
    monkeypatch.setattr(hostblock, "require_registered", lose_it)
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)
    with pytest.raises(sandbox.SandboxError, match="host block preflight failed: dns_gateways holds"):
        launcher.run(spec(workdir), command=["bash", "-c", f"echo '{CLAUDE_OK}'"])
    assert not any(c[0] == "run" and c[1] == "--rm" for c in podman_calls(home))
    assert state(home) == {"networks": {}, "containers": []}


def test_cancellation_tears_the_path_down(egress, sb, workdir, home, nft):
    launcher = attempt.AttemptLauncher(sb, "stub-image", egress=egress)

    def cancel(_elapsed):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        launcher.run(spec(workdir), heartbeat=cancel, command=["sleep", "2"])
    assert state(home) == {"networks": {}, "containers": []} and nft.pairs == set()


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
