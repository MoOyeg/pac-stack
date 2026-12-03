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

NOT DEPLOYED: the evaluation harness (tools/egress-compare --host-block) applies it on the
disposable VM. The deployment applies it when attempt networks exist (implementation step 2).
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
from dataclasses import dataclass

TABLE = "pac_attempt_hostblock"
PRIORITY = "filter - 10"  # before the default filter chains, netavark's included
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
