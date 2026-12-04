"""Startup cleanup against real root Podman and the deployed sandbox worker: a restart of
pac-sandbox removes abandoned attempts' containers, proxies and networks, and keeps a live
attempt's, one still being provisioned, and anything PAC did not label as an attempt's. A
launcher restarting under the same owner then removes its previous instance's attempt.

DISPOSABLE VM ONLY: it restarts pac-sandbox.service. Root, PAC_EGRESS_VM=1, the deployed stack
(at a revision whose sandbox worker runs pac.attempt.reap_abandoned), and the pac image. It
waits out PROVISION_GRACE (about two minutes):

    sudo PAC_EGRESS_VM=1 .venv/bin/python -m pytest -rA tests/pac/test_pac_attempt_reap_integration.py
"""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import test_pac_attempt_egress_integration as egress_it
import test_pac_sandbox_integration as base

from pac import attempt, attempt_egress

make, podman, runs = base.make, base.podman, base.runs
PROXY_IMAGE = egress_it.PROXY_IMAGE


def _why_skip() -> str:
    if egress_it.REASON:
        return egress_it.REASON
    if subprocess.run(["systemctl", "is-active", "--quiet", "pac-sandbox.service"], check=False).returncode != 0:
        return "the deployed pac-sandbox worker is not running"
    return ""


REASON = _why_skip()
pytestmark = pytest.mark.skipif(bool(REASON), reason=REASON)


def exists(kind, name):
    return podman(kind, "exists", name).returncode == 0


def attempt_container(name, *, running, **labels):
    args = ["run", "-d", "--name", name, "--label", "pac.sandbox=1", "--label", "pac.kind=attempt"]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    assert podman(*args, PROXY_IMAGE, "sleep", "600" if running else "0").returncode == 0
    if not running:
        podman("wait", name)


def sandbox_log_since(cursor):
    return subprocess.run(["journalctl", "-u", "pac-sandbox.service", "--no-pager", "-o", "cat",
                           "--after-cursor", cursor], capture_output=True, text=True, check=False).stdout


def test_a_restart_removes_only_abandoned_attempts(runs, tmp_path):
    tag = uuid.uuid4().hex[:6]
    out = f"pac-test-egress-out-{tag}"
    assert podman("network", "create", out).returncode == 0
    sb = make(runs, attempt_hostblock_required=True)
    config = attempt_egress.EgressConfig(image=PROXY_IMAGE, outbound_network=out, allow={"claude": frozenset({"example.com"})})
    egress = attempt_egress.AttemptEgress(sb, config)
    other = ("pac.owner=t-other", "pac.instance=i1")
    c = {k: f"pac-attempt-t{tag}-{k}-implement" for k in ("stale", "orphan", "live", "young", "foreign")}
    paths = {}
    foreign_net = f"pac-att-t{tag}-foreign-00000000"
    try:
        # Abandoned once older than the grace: an exited attempt with its path; a path alone.
        paths["stale"] = egress.provision(c["stale"], "t", "claude")
        attempt_container(c["stale"], running=False)
        paths["orphan"] = egress.provision(c["orphan"], "t", "claude")
        # Live however old: a running attempt of another launcher, with its path.
        paths["live"] = egress.provision(c["live"], "t", "claude", labels=other)
        attempt_container(c["live"], running=True, **{"pac.owner": "t-other", "pac.instance": "i1"})
        # Not PAC's: named like an attempt's, without PAC's labels.
        assert podman("network", "create", foreign_net).returncode == 0
        assert podman("run", "-d", "--name", c["foreign"], PROXY_IMAGE, "sleep", "600").returncode == 0
        time.sleep(attempt.PROVISION_GRACE + 5)
        # Young: a path still being provisioned (no attempt container yet).
        paths["young"] = egress.provision(c["young"], "t", "claude")

        cursor = subprocess.run(["journalctl", "-u", "pac-sandbox.service", "-n", "0", "--show-cursor", "--no-pager"],
                                capture_output=True, text=True, check=True).stdout.strip().split("cursor: ")[-1]
        subprocess.run(["systemctl", "restart", "pac-sandbox.service"], check=True)
        deadline, log = time.time() + 120, ""
        while time.time() < deadline and "abandoned attempt resource" not in log:
            time.sleep(2)
            log = sandbox_log_since(cursor)
        print(log)
        assert "abandoned attempt resource" in log, log

        for k in ("stale", "orphan"):
            assert not exists("network", paths[k].network) and not exists("container", paths[k].proxy), k
        assert not exists("container", c["stale"])
        for k in ("live", "young"):
            assert exists("network", paths[k].network) and exists("container", paths[k].proxy), k
        assert exists("container", c["live"])
        assert exists("network", foreign_net) and exists("container", c["foreign"])
        state = json.loads(podman("ps", "--all", "--format", "json", "--filter", f"name={c['live']}").stdout)
        assert state and state[0]["State"] == "running"

        # The launcher that owned the live attempt restarts: its previous instance's attempt is
        # abandoned now (nothing supervises it), running or not. The young path has no owner.
        with attempt.LauncherLock("t-other", directory=tmp_path).acquire() as ownership:
            removed = attempt.AttemptLauncher(sb, PROXY_IMAGE, ownership=ownership).reap()
        assert set(removed) == {c["live"], paths["live"].network, paths["live"].proxy}, removed
        assert exists("network", paths["young"].network) and exists("network", foreign_net)
    finally:
        for name in c.values():
            podman("rm", "-f", "-t", "0", name)
        for path in paths.values():
            podman("rm", "-f", "-t", "0", path.proxy)
            podman("network", "rm", "-f", path.network)
        podman("network", "rm", "-f", foreign_net)
        podman("network", "rm", "-f", out)
