"""A networked attempt against real root Podman and the deployed host block (pac.attempt_egress):
from inside the attempt, an allowlisted name works through its proxy; a name off the list,
a direct connection, the host by its gateway address and by host.containers.internal all
fail; DNS reaches only the network's own aardvark-dns. While it runs, exactly its bridge and
gateway are registered; afterwards its proxy, network and registration are gone.

DISPOSABLE VM ONLY: it changes the live dns_gateways set, opens a listener on the host and
reaches example.com. Runs only as root, with PAC_EGRESS_VM=1 and the deployed host block:

    sudo PAC_EGRESS_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_egress_integration.py
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_sandbox_integration as base

from pac import attempt, attempt_egress, hostblock

IMAGE, make, podman, runs = base.IMAGE, base.make, base.podman, base.runs
PROXY_IMAGE = os.environ.get("PAC_EGRESS_PROXY_IMAGE", "localhost/pac-stack/pac:latest")
ALLOWED, OFF_LIST = "example.com", "example.org"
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

PROBES = f"""
exec 3>&1 1>&2
gw=$(awk '/^nameserver/ {{print $2; exit}}' /etc/resolv.conf)
echo "GATEWAY=$gw"
code=$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 30 https://{ALLOWED}/); echo "ALLOWED=$code rc=$?"
curl -sS -o /dev/null --max-time 30 https://{OFF_LIST}/; echo "OFF_LIST rc=$?"
curl -sS -o /dev/null --noproxy '*' --connect-timeout 5 --max-time 8 https://1.1.1.1/; echo "DIRECT rc=$?"
curl -sS -o /dev/null --noproxy '*' --connect-timeout 5 --max-time 8 http://$gw:{HOST_PORT}/; echo "GATEWAY_LISTENER rc=$?"
curl -sS -o /dev/null --noproxy '*' --connect-timeout 5 --max-time 8 http://host.containers.internal:{HOST_PORT}/; echo "HCI_LISTENER rc=$?"
getent hosts "$PAC_PROXY_NAME" && echo "DNS_INTERNAL ok" || echo "DNS_INTERNAL failed"
getent hosts {ALLOWED} && echo "DNS_EXTERNAL answered" || echo "DNS_EXTERNAL none"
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
    proc = subprocess.Popen([sys.executable, "-m", "http.server", str(HOST_PORT), "--bind", "::"], cwd=tmp_path,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield proc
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


def test_a_networked_attempt_reaches_only_its_allowlist_and_leaves_nothing(runs, tmp_path, outbound, host_listener):
    sb = make(runs, attempt_hostblock_required=True)
    config = attempt_egress.EgressConfig(image=PROXY_IMAGE, outbound_network=outbound,
                                         allow={"claude": frozenset({ALLOWED})})
    egress = attempt_egress.AttemptEgress(sb, config)
    launcher = attempt.AttemptLauncher(sb, IMAGE, egress=egress)
    spec = attempt.AttemptSpec(run_id="run1", stage="implement", role="implementer", cli="claude", model="m",
                               workdir=str(runs / "run1" / "repo"), prompt="p", max_turns=1, timeout=180,
                               environment={})
    name = launcher.container_name(spec)
    network, bridge, proxy = attempt_egress.names(name)
    spec = attempt.AttemptSpec(**{**spec.__dict__, "environment": {"PAC_PROXY_NAME": proxy}})
    during = []

    def heartbeat(_elapsed):
        during.append(({p for p in hostblock.registered() if p[0] == bridge},
                       podman("network", "exists", network).returncode,
                       podman("container", "exists", proxy).returncode))

    before = drops()
    log = tmp_path / "attempt.log"
    result = launcher.run(spec, heartbeat=heartbeat, log_path=str(log), command=["bash", "-c", PROBES])
    out = log.read_text().split("--- stdout ---", 1)[1]
    print(out)
    assert result.status == "ok", out
    gateway = next(line.split("=", 1)[1] for line in out.splitlines() if line.startswith("GATEWAY="))
    assert "ALLOWED=200 rc=0" in out, out
    assert "OFF_LIST rc=0" not in out and "DIRECT rc=0" not in out, out
    assert "GATEWAY_LISTENER rc=28" in out and "HCI_LISTENER rc=28" in out, out  # dropped: no answer at all
    assert "DNS_INTERNAL ok" in out and "DNS_EXTERNAL none" in out, out
    assert during and all(seen == ({(bridge, gateway)}, 0, 0) for seen in during), during
    assert drops() > before
    assert podman("network", "exists", network).returncode == 1
    assert podman("container", "exists", proxy).returncode == 1
    assert podman("container", "exists", name).returncode == 1
    assert not any(p[0] == bridge for p in hostblock.registered())
