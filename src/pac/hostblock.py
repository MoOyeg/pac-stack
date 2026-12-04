"""hostblock: the host-side block for attempt networks (Phase 2, step 2).

An attempt's network is Podman `--internal` with `isolate=strict`: no route out, no route to
another attempt's network. The host itself still holds the network's bridge address (the
gateway, which `host.containers.internal` names) and an IPv6 link-local address on the same
bridge, so any listener on the host's 0.0.0.0 or [::] answers an attempt there, whatever proxy
the attempt uses (VM stage 2.5, 2026-12-03: R11-host-containers-internal and
R11-direct-gateway connected for Squid and pac.egress alike).

The block is one nftables table of its own. Its input chain drops every packet arriving on
an attempt network's bridge, except DNS to that network's own gateway (aardvark-dns, which
answers the network's internal names and nothing external). It matches on the bridge
interface, not on source addresses, so IPv4, IPv6 (link-local included) and anything else
the bridge carries are covered alike. Packets bridged between containers on the same network
(client to proxy) never reach the host's input hook and are not affected. Nor is the proxies'
way out: their upstream traffic leaves on another network's bridge.

Replies to connections the host opened are let through (ct state established), so the host
can still reach an attempt's containers; an attempt cannot open anything to the host but DNS.
The table is separate from netavark's: a drop in any base chain is final, so netavark's own
rules cannot reopen what this one drops.

The deployed table covers a reserved bridge prefix even before Podman creates the bridges.
Only IPv4 gateway addresses explicitly registered for their bridge can receive DNS. The VM
comparison uses a separate table for its temporary networks.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from dataclasses import dataclass

TABLE = "pac_eval_attempt_hostblock"
PRIORITY = "filter - 10"  # before the default filter chains, netavark's included
DEPLOYED_TABLE = "pac_attempt_hostblock"
BRIDGE_PREFIX = "pac-at-"
_DNS_SET = "dns_gateways"
_NFT_TIMEOUT = 10
_IFNAME = re.compile(r"[A-Za-z0-9_.-]{1,15}")


@dataclass(frozen=True)
class AttemptNetwork:
    """One attempt network as the host sees it: its bridge and its IPv4 gateway (where
    aardvark-dns listens)."""
    interface: str
    gateway: str

    def __post_init__(self) -> None:
        if not _IFNAME.fullmatch(self.interface):
            raise ValueError(f"not an interface name: {self.interface!r}")
        if ipaddress.ip_address(self.gateway).version != 4:
            raise ValueError(f"the gateway must be the network's IPv4 address, not {self.gateway!r}")


def ruleset(networks: list[AttemptNetwork]) -> str:
    """The table, for `nft -f -`. It replaces any earlier copy of itself in one transaction."""
    if not networks:
        raise ValueError("no attempt networks to block")
    rules = ["ct state established,related accept"]
    for net in networks:
        for proto in ("udp", "tcp"):
            rules.append(f'iifname "{net.interface}" ip daddr {net.gateway} {proto} dport 53 accept')
    for net in networks:
        rules.append(f'iifname "{net.interface}" counter drop')
    body = "\n".join(f"\t\t{r}" for r in rules)
    return (f"table inet {TABLE}\ndelete table inet {TABLE}\n"
            f"table inet {TABLE} {{\n\tchain input {{\n\t\ttype filter hook input priority {PRIORITY}; "
            f"policy accept;\n{body}\n\t}}\n}}\n")


def apply(networks: list[AttemptNetwork], nft: str = "nft") -> None:
    subprocess.run([nft, "-f", "-"], input=ruleset(networks), text=True, check=True, capture_output=True)


def remove(nft: str = "nft") -> None:
    """Remove the table; nothing if it is absent."""
    subprocess.run([nft, "delete", "table", "inet", TABLE], text=True, check=False, capture_output=True)


def listing(nft: str = "nft") -> str:
    """The table as the kernel holds it, with its counters: evidence that it was in place."""
    done = subprocess.run([nft, "list", "table", "inet", TABLE], text=True, check=False, capture_output=True)
    return done.stdout if done.returncode == 0 else ""


_DEPLOYED_RULES = (
    "ct state established,related accept",
    f"iifname . ip daddr @{_DNS_SET} udp dport 53 accept",
    f"iifname . ip daddr @{_DNS_SET} tcp dport 53 accept",
    f'iifname "{BRIDGE_PREFIX}*" counter drop',
)
_INPUT_CHAIN = "type filter hook input priority -10; policy accept;"
_DNS_TYPE = "type ifname . ipv4_addr"


class HostBlockError(RuntimeError):
    """The launch host could not establish or verify its attempt firewall."""


def _nft(nft: str, *args: str, rules: str | None = None) -> str:
    try:
        return subprocess.run([nft, *args], input=rules, text=True, check=True, capture_output=True,
                              timeout=_NFT_TIMEOUT).stdout
    except subprocess.CalledProcessError as exc:
        raise HostBlockError(exc.stderr.strip() or f"nft exited with status {exc.returncode}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostBlockError(str(exc)) from exc


def install_deployed(nft: str = "nft") -> None:
    """Install or update the live rules atomically, preserving registered DNS gateways."""
    table = f"inet {DEPLOYED_TABLE}"
    commands = [
        f"add table {table}",
        f"add set {table} {_DNS_SET} {{ {_DNS_TYPE}; }}",
        f"add chain {table} input {{ {_INPUT_CHAIN} }}",
        f"flush chain {table} input",
        *(f"add rule {table} input {rule}" for rule in _DEPLOYED_RULES),
    ]
    _nft(nft, "-f", "-", rules="\n".join(commands) + "\n")
    require_deployed(nft)


def require_deployed(nft: str = "nft") -> None:
    """Check the live policy, ignoring set entries and counters that change during normal use."""
    actual = _nft(nft, "-s", "-t", "-y", "list", "table", "inet", DEPLOYED_TABLE)
    expected = [
        f"table inet {DEPLOYED_TABLE} {{",
        f"set {_DNS_SET} {{", _DNS_TYPE, "}",
        "chain input {", _INPUT_CHAIN, *_DEPLOYED_RULES, "}", "}",
    ]
    if [line.strip() for line in actual.splitlines() if line.strip()] != expected:
        raise HostBlockError(f"live nftables policy for {DEPLOYED_TABLE} differs from the required policy")


def _attempt_network(interface: str, gateway: str) -> AttemptNetwork:
    net = AttemptNetwork(interface, gateway)
    if not interface.startswith(BRIDGE_PREFIX):
        raise HostBlockError(f"bridge {interface!r} is not under {BRIDGE_PREFIX}*: the host block would not cover it")
    return net


def registered(nft: str = "nft") -> set[tuple[str, str]]:
    """The (bridge, gateway) pairs that may receive DNS, as the kernel holds them."""
    try:
        data = json.loads(_nft(nft, "-j", "list", "set", "inet", DEPLOYED_TABLE, _DNS_SET))
        pairs = set()
        for item in data["nftables"]:
            for elem in item.get("set", {}).get("elem", []):
                interface, gateway = elem["concat"]
                pairs.add((str(interface), str(gateway)))
        return pairs
    except (ValueError, KeyError, TypeError) as exc:
        raise HostBlockError(f"cannot read {_DNS_SET}: {exc!r}") from exc


def register(interface: str, gateway: str, nft: str = "nft") -> None:
    """Let one attempt bridge reach DNS on its own gateway (aardvark-dns). Called as the
    attempt's network is provisioned, after Podman's own view of it has been checked."""
    net = _attempt_network(interface, gateway)
    stale = {pair for pair in registered(nft) if pair[0] == net.interface and pair[1] != net.gateway}
    for iface, addr in stale:  # a gateway left from an earlier network on the same bridge name
        _nft(nft, "delete", "element", "inet", DEPLOYED_TABLE, _DNS_SET, f'{{ "{iface}" . {addr} }}')
    _nft(nft, "add", "element", "inet", DEPLOYED_TABLE, _DNS_SET, f'{{ "{net.interface}" . {net.gateway} }}')


def unregister(interface: str, gateway: str, nft: str = "nft") -> None:
    """Remove the pair; nothing if it is absent. HostBlockError if it is still there after."""
    net = AttemptNetwork(interface, gateway)
    pair = (net.interface, net.gateway)
    if pair in registered(nft):
        _nft(nft, "delete", "element", "inet", DEPLOYED_TABLE, _DNS_SET, f'{{ "{net.interface}" . {net.gateway} }}')
    if pair in registered(nft):
        raise HostBlockError(f"{net.interface} . {net.gateway} is still registered")


def require_registered(interface: str, gateway: str, nft: str = "nft") -> None:
    """The launch preflight for a networked attempt: the deployed policy, and exactly this
    bridge's gateway registered for it (no other address on the same bridge)."""
    net = _attempt_network(interface, gateway)
    require_deployed(nft)
    for_bridge = {addr for iface, addr in registered(nft) if iface == net.interface}
    if for_bridge != {net.gateway}:
        raise HostBlockError(f"{_DNS_SET} holds {sorted(for_bridge)} for {net.interface}, not exactly {net.gateway}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage the attempt firewall on the Podman host.")
    parser.add_argument("action", choices=("install", "check"))
    args = parser.parse_args()
    try:
        (install_deployed if args.action == "install" else require_deployed)()
    except HostBlockError as exc:
        print(f"PAC attempt host block: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
