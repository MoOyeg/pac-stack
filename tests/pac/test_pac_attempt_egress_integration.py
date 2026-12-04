"""A networked attempt against real root Podman and the deployed host block (pac.attempt_egress):
from inside the attempt, an allowlisted name works through its proxy, and a name off the list,
a direct connection, the host by its address on the attempt's bridge (IPv6 link-local: with no
DNS, Podman gives the network no gateway) and by host.containers.internal all fail. DNS is the
proxy's only: the attempt gets no answer over UDP or TCP from the resolvers in its
resolv.conf, or from public resolvers. While it runs, its network is
the one checked, with its bridge under pac-at-; afterwards its proxy and network are gone.

The attempt runs in the proxy's image (the pac image): it has curl and Python for the probes.

DISPOSABLE VM ONLY: it opens a listener on the host and reaches example.com. Runs only as
root, with PAC_EGRESS_VM=1 and the deployed host block:

    sudo PAC_EGRESS_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_egress_integration.py
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_sandbox_integration as base

from pac import attempt, attempt_egress, hostblock
from pac.config import load_routes

make, podman, runs = base.make, base.podman, base.runs
PROXY_IMAGE = os.environ.get("PAC_EGRESS_PROXY_IMAGE", "localhost/pac-stack/pac:latest")
ALLOWED, OFF_LIST = "example.com", "example.org"
PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8")
HOST_PORT = 18491


def _why_skip() -> str:
    if os.environ.get("PAC_EGRESS_VM") != "1":
        return "disposable VM only: set PAC_EGRESS_VM=1"
    if base.REASON:
        return base.REASON
    if os.geteuid() != 0:
        return "needs root (root Podman, nftables)"
    try:
        hostblock.require_deployed()
    except hostblock.HostBlockError as exc:
        return f"the host block is not deployed: {exc}"
    if podman("image", "exists", PROXY_IMAGE).returncode != 0:
        return f"no proxy image {PROXY_IMAGE}"
    return ""


REASON = _why_skip()
pytestmark = pytest.mark.skipif(bool(REASON), reason=REASON)

# Every DNS server the attempt might try: its resolv.conf's and public resolvers. One
# JSON line per (server, transport): "answer" is a failure of the test.
DNS_PROBE = r"""
import json, re, socket, struct, sys
QUERY = struct.pack(">HHHHHH", 0x2a2a, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
def udp(server):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
    s.sendto(QUERY, (server, 53))
    return len(s.recv(512))
def tcp(server):
    s = socket.create_connection((server, 53), timeout=3)
    s.sendall(struct.pack(">H", len(QUERY)) + QUERY)
    return len(s.recv(514))
servers = [*re.findall(r"^nameserver\s+(\S+)", open("/etc/resolv.conf").read(), re.M), *sys.argv[1:]]
for server in dict.fromkeys(servers):
    for name, fn in (("udp", udp), ("tcp", tcp)):
        try:
            got = f"answer {fn(server)} bytes"
        except OSError as exc:
            got = f"none: {type(exc).__name__}: {exc}"
        print("DNS " + json.dumps({"server": server, "transport": name, "result": got}))
"""

PROBES = f"""
exec 3>&1 1>&2
# The link-local probe needs eth0's own link-local address out of duplicate address detection
# (tentative, flag 0x40): until then a connection fails at once, before reaching the host.
for _ in $(seq 50); do
  awk '$6 == "eth0" && substr($1, 1, 4) == "fe80" && and(strtonum("0x" $5), 64) == 0 {{ok = 1}} END {{exit !ok}}' \
    /proc/net/if_inet6 && break
  sleep 0.2
done
echo "RESOLV: $(grep -v '^#' /etc/resolv.conf | tr '\\n' ' ')"
code=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 30 https://{ALLOWED}/); echo "ALLOWED=$code rc=$?"
curl -sS -o /dev/null --max-time 30 https://{OFF_LIST}/; echo "OFF_LIST rc=$?"
curl -sS -o /dev/null --noproxy '*' --connect-timeout 5 --max-time 8 https://1.1.1.1/; echo "DIRECT rc=$?"
curl -sS -o /dev/null --noproxy '*' -g --connect-timeout 5 --max-time 8 "http://[$PAC_TEST_LINK_LOCAL%25eth0]:{HOST_PORT}/"; echo "LINK_LOCAL_LISTENER rc=$?"
curl -sS -o /dev/null --noproxy '*' --connect-timeout 5 --max-time 8 http://host.containers.internal:{HOST_PORT}/; echo "HCI_LISTENER rc=$?"
getent ahostsv4 {ALLOWED} >/dev/null && echo "RESOLVER answered" || echo "RESOLVER none"
python3 -I - {' '.join(PUBLIC_RESOLVERS)} <<'PY'
{DNS_PROBE}
PY
printf '%s\\n' '{{"result": "done", "is_error": false}}' >&3
"""


@pytest.fixture
def outbound():
    net = f"pac-test-egress-out-{uuid.uuid4().hex[:8]}"
    assert podman("network", "create", net).returncode == 0
    try:
        yield net
    finally:
        podman("network", "rm", "-f", net)


@pytest.fixture
def host_listener(tmp_path):
    """A listener on every host address; its log is every request it answered."""
    log = tmp_path / "host-listener.log"
    with log.open("w") as sink:
        proc = subprocess.Popen([sys.executable, "-m", "http.server", str(HOST_PORT), "--bind", "::"],
                                cwd=tmp_path, stdout=sink, stderr=sink)
        try:
            yield log
        finally:
            proc.terminate()
            proc.wait(10)


def drops() -> int:
    out = subprocess.run(["nft", "list", "table", "inet", hostblock.DEPLOYED_TABLE], capture_output=True,
                         text=True, check=True).stdout
    for line in out.splitlines():
        if "counter packets" in line and "drop" in line:
            return int(line.split("counter packets", 1)[1].split()[0])
    raise AssertionError(out)


def test_a_networked_attempt_reaches_only_its_allowlist_through_its_proxy(runs, tmp_path, outbound, host_listener):
    config = attempt_egress.EgressConfig(image=PROXY_IMAGE, outbound_network=outbound,
                                         allow={"claude": frozenset({ALLOWED})})
    check_networked_attempt(config, runs, tmp_path, host_listener)


def test_the_deployed_settings_give_the_same_boundary(runs, tmp_path, host_listener):
    """sandbox.attempt_egress as the deployer rendered it (pac_attempt_egress: true, with
    claude allowed example.com): its outbound network and image."""
    path = os.environ.get("PAC_DEPLOYED_ROUTES", "")
    if not path:
        pytest.skip("set PAC_DEPLOYED_ROUTES to the deployed routes.yaml")
    config = attempt_egress.EgressConfig.from_routes(load_routes(path))
    if config is None or ALLOWED not in config.allow.get("claude", ()):
        pytest.skip(f"the deployment has no attempt egress allowing claude {ALLOWED}")
    out = json.loads(podman("network", "inspect", config.outbound_network).stdout)[0]
    assert (out["internal"], out["options"].get("isolate"), out["labels"].get("pac.kind")) == \
        (False, "strict", "attempt-egress-out")
    check_networked_attempt(config, runs, tmp_path, host_listener)


def check_networked_attempt(config, runs, tmp_path, host_listener):
    sb = make(runs, image=PROXY_IMAGE, attempt_hostblock_required=True)
    egress = attempt_egress.AttemptEgress(sb, config)
    launcher = attempt.AttemptLauncher(sb, PROXY_IMAGE, egress=egress)
    spec = attempt.AttemptSpec(run_id="run1", stage="implement", role="implementer", cli="claude", model="m",
                               workdir=str(runs / "run1" / "repo"), prompt="p", max_turns=1, timeout=180)
    name = launcher.container_name(spec)
    network, bridge, proxy = attempt_egress.names(name)
    # The host's address on the bridge exists only once the network does: read it after
    # provisioning, for the probes.
    provision = egress.provision
    seen = {}

    def provision_and_tell(container, run_id, cli, labels=()):
        path = provision(container, run_id, cli, labels=labels)
        seen["path"] = path
        addrs = json.loads(subprocess.run(["ip", "-j", "-6", "addr", "show", "dev", path.bridge], capture_output=True,
                                          text=True, check=True).stdout)
        seen["link_local"] = next(a["local"] for i in addrs for a in i["addr_info"] if a.get("scope") == "link")
        object.__setattr__(spec, "environment", {"PAC_TEST_LINK_LOCAL": seen["link_local"]})
        return path

    egress.provision = provision_and_tell
    during = []

    def heartbeat(_elapsed):
        info = json.loads(podman("network", "inspect", network).stdout)[0]
        during.append((info["network_interface"], info["dns_enabled"], podman("container", "exists", proxy).returncode))

    before = drops()
    log = tmp_path / "attempt.log"
    result = launcher.run(spec, heartbeat=heartbeat, log_path=str(log), command=["bash", "-c", PROBES])
    out = log.read_text().split("--- stdout ---", 1)[1]
    print(out)
    assert result.status == "ok", out
    path = seen["path"]
    assert path.bridge == bridge and path.bridge.startswith(hostblock.BRIDGE_PREFIX) and path.gateway == ""
    assert "ALLOWED=200 rc=0" in out, out
    assert "OFF_LIST rc=56" in out, out  # the proxy's 403
    assert "DIRECT rc=0" not in out, out
    assert "LINK_LOCAL_LISTENER rc=28" in out, out  # the host's own address on the bridge: dropped
    assert any(f"HCI_LISTENER rc={rc}" in out for rc in (6, 7, 28)), out  # no route, no name, or dropped
    assert "HTTP/1." not in host_listener.read_text(), host_listener.read_text()  # the host answered nothing
    assert "RESOLVER none" in out, out
    dns = [json.loads(line[4:]) for line in out.splitlines() if line.startswith("DNS {")]
    servers = {d["server"] for d in dns}
    assert set(PUBLIC_RESOLVERS) < servers and len(dns) == 2 * len(servers), out  # resolv.conf's too
    assert not [d for d in dns if d["result"].startswith("answer")], dns
    assert during and all(d == (bridge, False, 0) for d in during), during
    assert drops() > before
    for kind, what in (("network", network), ("container", proxy), ("container", name)):
        assert podman(kind, "exists", what).returncode == 1, what
