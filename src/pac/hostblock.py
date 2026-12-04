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

The deployed table (DEPLOYED_TABLE) differs from the evaluation one in two ways. It covers
the reserved bridge prefix, pac-at-*, before Podman creates any bridge. And it has no DNS
exception: deployed attempt networks are created without DNS (pac.attempt_egress), so an
attempt resolves nothing itself, and its proxy resolves and vets every destination. A DNS
accept here would not be enough anyway: an accept in one base chain does not stop another's
reject, and firewalld rejects DNS from internal Podman networks (VM, 2026-12-04). The
evaluation harness (tools/egress-compare) keeps its own table, TABLE, with the DNS exception
it was measured with.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import subprocess
import sys
from dataclasses import dataclass

TABLE = "pac_eval_attempt_hostblock"
PRIORITY = "filter - 10"  # before the default filter chains, netavark's included
DEPLOYED_TABLE = "pac_attempt_hostblock"
BRIDGE_PREFIX = "pac-at-"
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
    f'iifname "{BRIDGE_PREFIX}*" counter drop',
)
_INPUT_CHAIN = "type filter hook input priority -10; policy accept;"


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
    """Install the live table, replacing any earlier version of it in one transaction."""
    table = f"inet {DEPLOYED_TABLE}"
    commands = [
        f"add table {table}",
        f"delete table {table}",
        f"add table {table}",
        f"add chain {table} input {{ {_INPUT_CHAIN} }}",
        *(f"add rule {table} input {rule}" for rule in _DEPLOYED_RULES),
    ]
    _nft(nft, "-f", "-", rules="\n".join(commands) + "\n")
    require_deployed(nft)


def require_deployed(nft: str = "nft") -> None:
    """Check the live policy, ignoring the counter."""
    actual = _nft(nft, "-s", "-t", "-y", "list", "table", "inet", DEPLOYED_TABLE)
    expected = [f"table inet {DEPLOYED_TABLE} {{", "chain input {", _INPUT_CHAIN, *_DEPLOYED_RULES, "}", "}"]
    if [line.strip() for line in actual.splitlines() if line.strip()] != expected:
        raise HostBlockError(f"live nftables policy for {DEPLOYED_TABLE} differs from the required policy")


def require_covered(interface: str, nft: str = "nft") -> None:
    """The launch preflight for a networked attempt: its actual bridge is under the deployed
    table's prefix, and the live table is the required one."""
    if not _IFNAME.fullmatch(interface) or not interface.startswith(BRIDGE_PREFIX):
        raise HostBlockError(f"bridge {interface!r} is not under {BRIDGE_PREFIX}*: the host block does not cover it")
    require_deployed(nft)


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
