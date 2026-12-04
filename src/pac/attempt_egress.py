"""attempt_egress: one attempt's way out -- its own internal network and its own pac.egress
proxy (Phase 2, implementation step 2; docs/phase2-runtime-evaluation.md, network policy).

OFF unless routes.yaml's `sandbox.attempt_egress` is set, and the deployer does not set it:
the CLIs' allowlists are not yet confirmed on the VM. Without it attempts keep `--network none`.

For each attempt the launcher, on the Podman host, provisions and later removes together:

  - an internal network, `pac-att-<attempt>` (`--internal`, `isolate=strict`,
    `--disable-dns`), whose bridge is named under hostblock.BRIDGE_PREFIX (`pac-at-` and 8 hex
    digits of the attempt's name), so the deployed host block drops everything it sends to the
    host, DNS included. Podman picks the subnet; the launcher then inspects the network Podman
    actually created and refuses it unless it is that bridge, internal, strictly isolated,
    without DNS, IPv4 only, with one subnet and its gateway;
  - one proxy container, pac.egress, on a fixed address of that network and on the outbound
    network (an ordinary bridge, the proxies' only way out). It listens on its attempt-side
    address only, with the attempt CLI's name allowlist and the host's own addresses fixed at
    start. It runs read-only, as nobody, with no capabilities, in the agents' slice.

DNS is the proxy's only: the attempt gets its proxy's numeric address in HTTPS_PROXY, sends it
names in CONNECT, and pac.egress resolves each name and vets the address before connecting.
The attempt itself can resolve nothing -- not internal names, which it does not need, and not
external ones, from the gateway or any resolver. The proxy's own resolver is the outbound
network's. With no route out, a client that ignores HTTPS_PROXY simply fails.

Before the attempt starts, the launcher inspects its network again and checks that the live
host block covers that bridge (hostblock.require_covered).
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass

from pac import hostblock
from pac.sandbox import LABEL, NOT_NAME, SandboxError

log = logging.getLogger("pac.attempt_egress")

NET_PREFIX = "pac-att-"
PROXY_SUFFIX = "-egress"
PROXY_PORT = 3128
PROXY_SCRIPT = "/opt/pac/src/pac/egress.py"  # in the pac image; standard library only
NET_KIND = "pac.kind=attempt-net"
PROXY_KIND = "pac.kind=attempt-proxy"
ATTEMPT_LABEL = "pac.attempt"  # on a network and a proxy: the attempt container they serve
READY_SECONDS = 20.0
REMOVE_ATTEMPTS = 3
# The attempt's proxy settings, set by the launcher only: a route's own value is dropped.
PROXY_ENV = frozenset({"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                       "NO_PROXY", "no_proxy"})
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")


@dataclass(frozen=True)
class EgressConfig:
    """routes.yaml `sandbox.attempt_egress`."""
    image: str  # holds pac.egress at PROXY_SCRIPT: the pac image
    outbound_network: str  # an ordinary bridge, created by the deployer
    allow: dict[str, frozenset[str]]  # CLI -> the names it may reach on 443
    memory: str = "256m"
    pids: int = 128

    @classmethod
    def from_routes(cls, routes) -> EgressConfig | None:
        data = (routes.sandbox or {}).get("attempt_egress")
        if data is None:
            return None
        if not isinstance(data, dict):
            raise TypeError("routes.yaml sandbox.attempt_egress must be a mapping")
        unknown = set(data) - {"image", "outbound_network", "allow", "memory", "pids"}
        if unknown:
            raise ValueError(f"routes.yaml sandbox.attempt_egress: unknown keys {sorted(unknown)}")
        image, outbound = str(data.get("image", "")).strip(), str(data.get("outbound_network", "")).strip()
        if not image:
            raise ValueError("routes.yaml sandbox.attempt_egress: image is required")
        if not _NAME.fullmatch(outbound):
            raise ValueError(f"routes.yaml sandbox.attempt_egress: not a network name: {outbound!r}")
        allow = {}
        for cli, names in (data.get("allow") or {}).items():
            if not isinstance(names, list) or not names:
                raise ValueError(f"routes.yaml sandbox.attempt_egress.allow.{cli}: a non-empty list of names")
            clean = frozenset(str(n).lower().rstrip(".") for n in names)
            bad = sorted(n for n in clean if not _HOST.fullmatch(n))
            if bad:
                raise ValueError(f"routes.yaml sandbox.attempt_egress.allow.{cli}: not host names: {bad}")
            allow[str(cli)] = clean
        return cls(image=image, outbound_network=outbound, allow=allow,
                   memory=str(data.get("memory", cls.memory)), pids=int(data.get("pids", cls.pids)))

    def allowlist(self, cli: str) -> frozenset[str]:
        if cli not in self.allow:
            raise SandboxError(f"no egress allowlist for {cli}: its attempt is not started")
        return self.allow[cli]


@dataclass(frozen=True)
class EgressPath:
    """One provisioned attempt network and its proxy, as Podman reported them."""
    network: str
    bridge: str
    subnet: str
    gateway: str
    proxy: str  # the proxy container's name
    proxy_address: str

    @property
    def proxy_url(self) -> str:
        return f"http://{self.proxy_address}:{PROXY_PORT}"

    def environment(self) -> dict[str, str]:
        url = self.proxy_url
        return {"HTTPS_PROXY": url, "https_proxy": url, "HTTP_PROXY": url, "http_proxy": url,
                "NO_PROXY": "", "no_proxy": ""}


def names(container: str) -> tuple[str, str, str]:
    """(network, bridge, proxy) for an attempt container's name: deterministic, so a later try
    finds and removes what an earlier one left."""
    digest = hashlib.sha256(container.encode()).hexdigest()[:8]
    stem = NOT_NAME.sub("-", container.removeprefix("pac-attempt-"))[:40]
    return f"{NET_PREFIX}{stem}-{digest}", f"{hostblock.BRIDGE_PREFIX}{digest}", f"{container[:50]}{PROXY_SUFFIX}"


def checked_network(info: dict, network: str, bridge: str) -> tuple[str, str]:
    """(subnet, gateway) from `podman network inspect`, or SandboxError when the network is not
    exactly what an attempt needs. The gateway is "" when there is none: Podman gives an
    internal network without DNS no gateway, so the host holds no IPv4 address on its bridge
    (VM, Podman 6.1.3), only its IPv6 link-local one, which the host block covers."""
    problems = []
    if info.get("name") != network:
        problems.append(f"name {info.get('name')!r}")
    if info.get("driver") != "bridge":
        problems.append(f"driver {info.get('driver')!r}")
    if info.get("network_interface") != bridge:
        problems.append(f"bridge {info.get('network_interface')!r}, not {bridge}")
    if info.get("internal") is not True:
        problems.append("not internal")
    if (info.get("options") or {}).get("isolate") != "strict":
        problems.append("not isolate=strict")
    if info.get("dns_enabled") is not False:
        problems.append("DNS enabled")
    if info.get("ipv6_enabled"):
        problems.append("IPv6 enabled")
    subnets = info.get("subnets") or []
    if len(subnets) != 1:
        problems.append(f"{len(subnets)} subnets, not 1")
    subnet = gateway = ""
    if len(subnets) == 1:
        try:
            net = ipaddress.ip_network(subnets[0].get("subnet", ""))
            gw = subnets[0].get("gateway") or ""
            if net.version != 4 or net.num_addresses < 8 or (gw and ipaddress.ip_address(gw) not in net):
                problems.append(f"subnet {net} with gateway {gw or 'none'}")
            subnet, gateway = str(net), str(ipaddress.ip_address(gw)) if gw else ""
        except ValueError as exc:
            problems.append(f"subnet: {exc}")
    if problems:
        raise SandboxError(f"attempt network {network} is not as required: {'; '.join(problems)}")
    return subnet, gateway


def proxy_address(subnet: str, gateway: str) -> str:
    """The proxy's fixed address: the subnet's first host address that is not the gateway."""
    for host in ipaddress.ip_network(subnet).hosts():
        if str(host) != gateway:
            return str(host)
    raise SandboxError(f"no address for the proxy in {subnet}")


def local_addresses() -> frozenset[str]:
    """This host's own addresses (the proxy refuses to connect to them). Runs on the Podman
    host, as the launcher must."""
    try:
        done = subprocess.run(["ip", "-j", "addr", "show"], capture_output=True, text=True, timeout=10, check=True)
        return frozenset(a["local"] for item in json.loads(done.stdout) for a in item.get("addr_info", [])
                         if a.get("local"))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise SandboxError(f"cannot list this host's addresses for the proxy: {exc}") from exc


class AttemptEgress:
    """Provisions and removes attempts' networks and proxies through a Sandbox's Podman."""

    def __init__(self, sandbox, config: EgressConfig, *, nft: str = "nft", host_addresses=local_addresses):
        self.sandbox, self.config, self.nft, self.host_addresses = sandbox, config, nft, host_addresses

    def _podman(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        try:
            return self.sandbox._podman(*args, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise SandboxError(f"podman {' '.join(args[:3])} did not finish in {timeout}s") from None

    def _must(self, *args: str, timeout: int = 60) -> str:
        done = self._podman(*args, timeout=timeout)
        if done.returncode != 0:
            detail = (done.stderr.strip() or done.stdout.strip())[-400:]
            raise SandboxError(f"podman {' '.join(args[:3])} failed (exit {done.returncode}): {detail}")
        return done.stdout

    def _inspect_network(self, network: str) -> dict:
        try:
            data = json.loads(self._must("network", "inspect", network))
            return data[0] if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict) else {}
        except ValueError as exc:
            raise SandboxError(f"podman network inspect {network}: not JSON: {exc}") from exc

    def provision(self, container: str, run_id: str, cli: str, labels: tuple[str, ...] = ()) -> EgressPath:
        """The attempt's network and its proxy, ready; or SandboxError with whatever was made
        removed again. `labels` (the launcher's owner and instance) go on both, with the
        attempt's name, so startup cleanup can tell whose they are (pac.attempt.reap_abandoned)."""
        allow = self.config.allowlist(cli)
        outbound = self._inspect_network(self.config.outbound_network)
        if not outbound or outbound.get("internal") is not False:
            raise SandboxError(f"outbound network {self.config.outbound_network} is missing or internal")
        hosts = self.host_addresses()
        network, bridge, proxy = names(container)
        self.teardown(container)  # an earlier try's network and proxy: gone first
        tags = []
        for label in (f"{LABEL}=1", f"pac.run={run_id}", f"{ATTEMPT_LABEL}={container}", *labels):
            tags += ["--label", label]
        try:
            self._must("network", "create", "--internal", "-o", "isolate=strict", "--disable-dns",
                       "--interface-name", bridge, "--label", NET_KIND, *tags, network)
            subnet, gateway = checked_network(self._inspect_network(network), network, bridge)
            address = proxy_address(subnet, gateway)
            command = ["-I", PROXY_SCRIPT, "--listen", f"{address}:{PROXY_PORT}", "--attempt", container]
            for name in sorted(allow):
                command += ["--allow", name]
            for addr in sorted(hosts):
                command += ["--host-address", addr]
            args = ["run", "-d", "--name", proxy, "--label", PROXY_KIND, *tags, "--network", f"{network}:ip={address}",
                    "--network", self.config.outbound_network, "--read-only", "--cap-drop", "ALL",
                    "--security-opt", "no-new-privileges", "--user", "65534:65534",
                    "--pids-limit", str(self.config.pids), "--memory", self.config.memory]
            if self.sandbox.cgroup_parent:
                args += ["--cgroup-parent", self.sandbox.cgroup_parent]
            self._must(*args, "--entrypoint", "python3", self.config.image, *command)
            self._wait_ready(proxy)
            return EgressPath(network, bridge, subnet, gateway, proxy, address)
        except BaseException:
            try:
                self.teardown(container)
            except SandboxError as exc:
                log.error("%s: removing a partly made egress path: %s", container, exc)
            raise

    def preflight(self, path: EgressPath) -> None:
        """Just before the attempt starts: the network is still what was checked, and the live
        host block covers its actual bridge. SandboxError otherwise."""
        info = self._inspect_network(path.network)
        if checked_network(info, path.network, path.bridge) != (path.subnet, path.gateway):
            raise SandboxError(f"attempt network {path.network} changed since it was provisioned")
        try:
            hostblock.require_covered(info["network_interface"], self.nft)
        except hostblock.HostBlockError as exc:
            raise SandboxError(f"attempt host block preflight failed: {exc}") from exc

    def _wait_ready(self, proxy: str) -> None:
        deadline = time.monotonic() + READY_SECONDS
        while True:
            done = self._podman("logs", proxy)
            if "listening on" in done.stdout + done.stderr:
                return
            running = self._podman("container", "inspect", "--format", "{{.State.Running}}", proxy)
            if running.returncode != 0 or running.stdout.strip() != "true":
                raise SandboxError(f"the attempt's proxy {proxy} stopped: {(done.stdout + done.stderr)[-300:]}")
            if time.monotonic() > deadline:
                raise SandboxError(f"the attempt's proxy {proxy} was not ready in {READY_SECONDS:.0f}s")
            time.sleep(0.2)

    def teardown(self, container: str) -> None:
        """Remove the proxy and the network, each tried whatever happened to the other.
        SandboxError naming what could not be removed."""
        network, _bridge, proxy = names(container)
        failures = []
        try:
            self.sandbox.remove_for_sure(proxy)
        except SandboxError as exc:
            failures.append(str(exc))
        failure = remove_network(self.sandbox, network)
        if failure:
            failures.append(failure)
        if failures:
            raise SandboxError(f"{container}: egress path not fully removed: " + "; ".join(failures))


def remove_network(sandbox, network: str) -> str:
    """Remove an attempt network, retried; "" when it is gone, else why not. --force: whatever
    is still attached to it goes too, which only ever is that attempt's own."""
    done = None
    for _ in range(REMOVE_ATTEMPTS):
        try:
            if sandbox._podman("network", "exists", network, timeout=60).returncode == 1:
                return ""
            done = sandbox._podman("network", "rm", "--force", network, timeout=60)
        except subprocess.TimeoutExpired:
            continue
        if done.returncode == 0:
            return ""
    detail = (done.stderr or done.stdout).strip()[-300:] if done is not None else "timed out"
    return f"podman network rm {network}: {detail}"


def attempt_networks(sandbox) -> list[dict]:
    """Every attempt network PAC made: labelled as one, and named as one."""
    done = sandbox._podman("network", "ls", "--filter", f"label={LABEL}=1", "--filter", f"label={NET_KIND}",
                           "--format", "json", timeout=60)
    if done.returncode != 0:
        raise SandboxError(f"podman network ls failed: {(done.stderr or done.stdout).strip()[-300:]}")
    try:
        nets = json.loads(done.stdout or "[]")
    except ValueError as exc:
        raise SandboxError(f"podman network ls: not JSON: {exc}") from exc
    return [n for n in nets if str(n.get("name", "")).startswith(NET_PREFIX)
            and (n.get("labels") or {}).get(LABEL) == "1"
            and (n.get("labels") or {}).get("pac.kind") == NET_KIND.split("=", 1)[1]]


def created_at(text: str) -> float:
    """Podman's RFC 3339 time (nanoseconds, Z) as a Unix time; 0.0 when unreadable, which
    counts as old."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", str(text))
    if not m:
        return 0.0
    stamp = m.group(1) + "." + (m.group(2) or "0")[:6].ljust(6, "0") + ("+00:00" if m.group(3) == "Z" else m.group(3))
    return datetime.datetime.fromisoformat(stamp).timestamp()
