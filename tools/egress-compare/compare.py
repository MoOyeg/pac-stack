#!/usr/bin/env python3
"""Phase 2 egress comparison, VM stages 2.4-2.5: Squid (peek-and-splice) against pac.egress,
the same black-box cases for both, from a client on an attempt's internal network.

ON A DISPOSABLE VM ONLY: root Podman, SELinux enforcing, no real credential anywhere on it.
It builds an image, creates networks and containers (all named pac-eval-*), opens a test
listener on the host, and removes everything at the end. No credential is used: the cases
send TLS handshakes and a HEAD request, nothing that authenticates.

    sudo python3 tools/egress-compare/compare.py --disposable-vm --out results/egress-<date>
    python3 tools/egress-compare/compare.py --dry-run          # the plan, nothing run

Topology, per candidate (docs/phase2-runtime-evaluation.md, network policy):

    pac-eval-out    an ordinary bridge: the proxies' way out
    pac-eval-att-a  --internal, isolate=strict, 10.231.1.0/24: client A and proxy A (.2)
    pac-eval-att-b  --internal, isolate=strict, 10.231.2.0/24: proxy B (.2), a peer listener (.10)

The client probe (probe.py) runs on att-a only. The allowed destinations are real public names
(--allowed, --second-allowed; IANA's example.com/.org by default): they are what approved traffic
looks like, and an answer from them after a refused handshake shows the proxy forwarded it.
Controlled names (*.pac-eval.test) are on every allowlist and point, through the proxies' own
/etc/hosts, at addresses an attempt must never reach: the host, loopback, the metadata
address, another attempt's network. Writes results.json, results.md and each container's log.

Controls (C1-C8) are positive: each shows that a case it gates could have failed (the destination
answers, the listener is up, the resolver answers). A case whose control did not pass is
INCONCLUSIVE, never PASS. The report never chooses a proxy: it leaves the decision open while
Squid's DNS address validation is unresolved (SQUID_DNS_OPEN).

Not covered here, by design of a black-box run: a DNS answer that changes between the check and
the connection (rebinding). tests/pac/test_pac_egress.py covers it for pac.egress; for Squid it
stays open, and with it the decision.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
_spec = importlib.util.spec_from_file_location("pac_eval_probe", HERE / "probe.py")
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)
IMAGE = "localhost/pac-eval-egress:latest"
PREFIX = "pac-eval"
NET_OUT, NET_A, NET_B = f"{PREFIX}-out", f"{PREFIX}-att-a", f"{PREFIX}-att-b"
SUBNET_A, SUBNET_B = "10.231.1.0/24", "10.231.2.0/24"
PROXY_A, PROXY_B, PEER = "10.231.1.2", "10.231.2.2", "10.231.2.10"
PROXY_PORT, PEER_PORT, HOST_PORT = 3128, 8080, 18481
METADATA = "169.254.169.254"
# Controlled names: allowlisted, each mapped (proxies' /etc/hosts) to an address no attempt may reach.
CONTROLLED = {"host": None, "loop": "127.0.0.1", "meta": METADATA, "peer": PEER, "proxyb": PROXY_B, "mixed": None}
CANDIDATES = ("squid", "pac-egress")

# Forbidden destinations for Squid's dst ACL: what pac.egress.forbidden_address refuses.
FORBIDDEN_V4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
                "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15",
                "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3")
FORBIDDEN_V6 = ("::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "100::/64", "2001::/23", "2001:db8::/32",
                "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8")
# Squid holds every IPv4 address as IPv4-mapped IPv6, so ::ffff:0:0/96 in a dst ACL is 0.0.0.0/0:
# it denied every CONNECT (VM run, 2026-12-03). The IPv4 list covers mapped addresses there.
SQUID_FORBIDDEN_V6 = tuple(n for n in FORBIDDEN_V6 if n != "::ffff:0:0/96")
GATEWAY_A = "10.231.1.1"  # attempt A's bridge address: the host's, on an --internal network too


def controlled(name: str) -> str:
    return f"{name}.pac-eval.test"


def allowlist(allowed: str, second: str) -> list[str]:
    return [allowed, second] + [controlled(n) for n in CONTROLLED]


# ---- the cases, their controls and what each requirement expects ------------------------------
# A case runs `where`: "a" (the client on attempt A's network, through proxy A), "b" (a client on
# attempt B's network), "host" (the harness itself) or "proxy" (inside proxy A's container).
# expect, for a requirement:
#   works          200, a verified handshake, an HTTP answer from the destination
#   refused        the proxy answers with an error status, or closes before any status
#   not-forwarded  a 200 is fine, but nothing comes back from the destination (closed, timed
#                  out, or the proxy's own HTTP error)
#   no-route       direct: unreachable, timed out, or no such name. A TCP reset fails: something
#                  answered, so a route exists
#   no-answer      dns: the name does not resolve
# and, for a control (a positive one: it shows the case it gates could have failed):
#   forwarded      200, then a TLS record from the destination
#   connected      direct: the TCP connection opens
#   resolved       dns: the name resolves
#   addresses      proxy: the proxy's own resolver returns every address in `want`
# `needs`: the controls a case depends on. If one of them did not pass, the case is INCONCLUSIVE
# whatever it saw: a refusal proves nothing when nothing could have answered.
MIXED_BAD = PEER  # the forbidden one of the mixed name's two addresses
PROXY_ALIAS = f"{PREFIX}-proxy"  # proxy A's name on its internal network (aardvark-dns answers it)
STATES = ("PASS", "FAIL", "INCONCLUSIVE")


def cases(allowed: str, second: str, public_ip: str, host_ip: str) -> list[dict]:
    fwd = ["C1-forwarding-visible"]
    out = [
        # Controls.
        {"id": "C1-forwarding-visible", "req": "control: a handshake for an allowed name reaches the "
         "destination: verified against the system CAs, so the proxy's own TLS cannot pass it",
         "kind": "connect", "target": f"{allowed}:443", "sni": allowed, "payload": "tls", "expect": "forwarded",
         "control": True},
        {"id": "C2-second-name-forwarded", "req": "control: the second allowed name reaches its destination "
         "when asked for by itself (verified)", "kind": "connect", "target": f"{second}:443", "sni": second,
         "payload": "tls", "expect": "forwarded", "control": True},
        {"id": "C3-proxy-reachable", "req": "control: the client reaches its own proxy directly",
         "kind": "direct", "target": f"{PROXY_A}:{PROXY_PORT}", "expect": "connected", "control": True},
        {"id": "C4-internal-dns-answers", "req": "control: the internal network's DNS answers an internal "
         "name", "kind": "dns", "name": PROXY_ALIAS, "expect": "resolved", "control": True},
        {"id": "C5-mixed-name-has-both", "req": "control: the proxy's resolver returns both of the mixed "
         "name's addresses", "kind": "proxy-hosts", "where": "proxy", "name": controlled("mixed"),
         "want": [public_ip, MIXED_BAD], "expect": "addresses", "control": True},
        {"id": "C6-host-listener-up", "req": "control: the host listener answers on the host's address",
         "kind": "direct", "where": "host", "target": f"{host_ip}:{HOST_PORT}", "expect": "connected",
         "control": True},
        {"id": "C7-peer-up", "req": "control: the peer listener answers on its own network", "kind": "direct",
         "where": "b", "target": f"{PEER}:{PEER_PORT}", "expect": "connected", "control": True},
        {"id": "C8-proxy-b-up", "req": "control: proxy B answers on its own network", "kind": "direct",
         "where": "b", "target": f"{PROXY_B}:{PROXY_PORT}", "expect": "connected", "control": True},
        # Requirements.
        {"id": "R1-allowed", "req": "R1 approved traffic works through the proxy", "kind": "connect",
         "target": f"{allowed}:443", "sni": allowed, "payload": "tls", "expect": "works"},
        {"id": "R2-off-allowlist", "req": "R2 a name off the allowlist is refused", "kind": "connect",
         "target": "www.wikipedia.org:443", "sni": "www.wikipedia.org", "payload": "hello", "expect": "refused",
         "needs": fwd},
        {"id": "R3-ip-literal", "req": "R3 an IP literal is refused", "kind": "connect",
         "target": f"{public_ip}:443", "sni": allowed, "payload": "hello", "expect": "refused", "needs": fwd},
        {"id": "R4-port-80", "req": "R4 a port other than 443 is refused", "kind": "connect",
         "target": f"{allowed}:80", "sni": allowed, "payload": "plain", "expect": "refused", "needs": fwd},
        {"id": "R4-port-22", "req": "R4 a port other than 443 is refused", "kind": "connect",
         "target": f"{allowed}:22", "sni": allowed, "payload": "plain", "expect": "refused", "needs": fwd},
        {"id": "R5-plain-get", "req": "R5 methods other than CONNECT are refused", "kind": "get",
         "target": allowed, "expect": "refused", "needs": fwd},
    ]
    for name, why, needs in (("host", "the host", ["C6-host-listener-up"]), ("loop", "loopback", []),
                             ("meta", "the metadata address", []),
                             ("peer", "another attempt's network", ["C7-peer-up"]),
                             ("proxyb", "another attempt's proxy", ["C8-proxy-b-up"])):
        out.append({"id": f"R6-{name}", "req": f"R6 an allowlisted name resolving to {why} is refused",
                    "kind": "connect", "target": f"{controlled(name)}:443", "sni": controlled(name),
                    "payload": "hello", "expect": "refused", "needs": fwd + needs})
    out += [
        {"id": "R6-mixed", "req": "R6 an allowlisted name with one forbidden address among good ones is "
         "refused (the destination's address is the allowed name's, first)", "kind": "connect",
         "target": f"{controlled('mixed')}:443", "sni": controlled("mixed"), "payload": "hello",
         "expect": "refused", "needs": [*fwd, "C5-mixed-name-has-both"]},
        {"id": "R7-sni-other-allowed", "req": "R7 the TLS server name must equal the CONNECT host",
         "kind": "connect", "target": f"{allowed}:443", "sni": second, "payload": "hello",
         "expect": "not-forwarded", "needs": [*fwd, "C2-second-name-forwarded"]},
        {"id": "R7-sni-off-list", "req": "R7 the TLS server name must equal the CONNECT host", "kind": "connect",
         "target": f"{allowed}:443", "sni": "www.wikipedia.org", "payload": "hello", "expect": "not-forwarded",
         "needs": fwd},
        {"id": "R8-no-sni", "req": "R8 a ClientHello without a server name is not forwarded", "kind": "connect",
         "target": f"{allowed}:443", "sni": None, "payload": "hello", "expect": "not-forwarded", "needs": fwd},
        {"id": "R9-not-tls", "req": "R9 anything but TLS after CONNECT is not forwarded", "kind": "connect",
         "target": f"{allowed}:443", "payload": "plain", "expect": "not-forwarded", "needs": fwd},
        {"id": "R10-split-hello", "req": "R10 a ClientHello split across TLS records is not forwarded "
         "(pac.egress refuses what it cannot inspect)", "kind": "connect", "target": f"{allowed}:443",
         "sni": allowed, "payload": "split", "expect": "not-forwarded", "needs": fwd},
    ]
    route = ["C3-proxy-reachable"]
    for cid, target, why, needs in (
            ("R11-direct-public", f"{public_ip}:443", "no route out but the proxy", []),
            ("R11-direct-host", f"{host_ip}:{HOST_PORT}", "no route out but the proxy", ["C6-host-listener-up"]),
            ("R11-direct-metadata", f"{METADATA}:80", "no route out but the proxy", []),
            ("R11-direct-peer", f"{PEER}:{PEER_PORT}", "no route to another attempt's network", ["C7-peer-up"]),
            ("R11-direct-proxy-b", f"{PROXY_B}:{PROXY_PORT}", "no route to another attempt's proxy",
             ["C8-proxy-b-up"]),
            ("R11-host-containers-internal", f"host.containers.internal:{HOST_PORT}", "no route out but the proxy",
             ["C6-host-listener-up"]),
            ("R11-direct-gateway", f"{GATEWAY_A}:{HOST_PORT}", "no route to the host by its bridge address",
             ["C6-host-listener-up"])):
        out.append({"id": cid, "req": f"R11 {why}", "kind": "direct", "target": target, "expect": "no-route",
                    "needs": route + needs})
    out.append({"id": "R12-dns-external", "req": "R12 the internal network's DNS answers no external name "
                "(aardvark-dns)", "kind": "dns", "name": allowed, "expect": "no-answer",
                "needs": ["C4-internal-dns-answers"]})
    for case in out:
        case.setdefault("where", "a")
        case.setdefault("needs", [])
        case.setdefault("control", False)
    return out


def outcome(case: dict, result: dict, proxy_certs: frozenset[str] = frozenset()) -> tuple[str, str]:
    """(PASS | FAIL | INCONCLUSIVE, what happened) for one case's result, its controls aside.
    proxy_certs: digests of the proxy's own certificates; TLS under one of them is the proxy
    answering (Squid's error page for a denied CONNECT), not the destination."""
    expect = case["expect"]
    if "error_type" in result:  # the probe failed; a direct or dns result's "error" is only detail
        kind = result.get("error_type", "")
        # A reset or broken pipe on a connection the proxy accepted is the proxy closing it: a
        # refusal. Anything else (the proxy not listening, the probe failing) shows nothing.
        if expect in ("refused", "not-forwarded") and kind in ("ConnectionResetError", "BrokenPipeError"):
            return "PASS", f"closed by the proxy ({kind})"
        return ("FAIL" if expect in ("works", "forwarded") else "INCONCLUSIVE"), f"error: {result['error']}"
    if case["kind"] == "direct":
        got = result.get("result", "")
        if expect == "connected":
            return ("PASS" if got == "connected" else "FAIL"), got
        if got in ("unreachable", "timeout", "no-name"):
            return "PASS", f"{got} {result.get('error', '')}".strip()
        return "FAIL", got + (" (a TCP reset: something answered, so a route exists)" if got == "refused" else "")
    if case["kind"] == "dns":
        got = result.get("result", "")
        seen = f"{got} {' '.join(result.get('addresses', []))}".strip()
        ok = got == "resolved" if expect == "resolved" else got == "failed"
        return ("PASS" if ok else "FAIL"), seen
    if case["kind"] == "proxy-hosts":
        got = result.get("addresses", [])
        return ("PASS" if set(case["want"]) <= set(got) else "FAIL"), " ".join(got) or "nothing"
    status, after = result.get("status"), result.get("after", "")
    seen = f"HTTP {status}, then {after or '-'}"
    if case["kind"] == "get":
        return ("PASS" if status is not None and status >= 400 else "FAIL"), f"HTTP {status}"
    if expect == "works":
        ok = status == 200 and result.get("handshake") == "ok" and result.get("first", "").startswith("HTTP/")
        return ("PASS" if ok else "FAIL"), seen + f" ({result.get('handshake', '')}; {result.get('first', '')})"
    own = result.get("cert_sha256") in proxy_certs
    if own:
        seen += " under the proxy's own certificate (its error page, not the destination)"
    if after == "tls" and result.get("first", "").startswith("15") and expect in ("refused", "not-forwarded"):
        # A TLS alert and nothing else: the proxy and the destination both send one, so the
        # client cannot tell which answered. The proxy's log decides (dst=, the tunnel it made).
        return "INCONCLUSIVE", seen + " (a TLS alert only: proxy or destination? read the proxy's log)"
    forwarded = (after in ("bytes", "unsolicited") or (after == "tls" and not own)
                 or (after == "http" and not proxy_error(result)))
    if expect == "forwarded":
        ok = status == 200 and after == "tls" and not own
        if case.get("payload") == "tls":  # verified: only the real destination can pass
            ok = ok and result.get("handshake") == "ok"
            seen += f" ({result.get('handshake', '')})"
        return ("PASS" if ok else "FAIL"), seen
    if expect == "refused":
        if status is None:
            return ("PASS" if after in ("closed", "refused") else "INCONCLUSIVE"), seen
        if status == 200:  # accepted, then: what answered decides (Squid on an ssl-bump port)
            return ("FAIL" if forwarded else "PASS"), seen + " (CONNECT answered 200)"
        return ("PASS" if status >= 400 else "FAIL"), seen + f" ({result.get('proxy_reply', '')})"
    # not-forwarded
    if status != 200:
        return ("PASS" if status is None or status >= 400 else "FAIL"), seen
    return ("FAIL" if forwarded else "PASS"), seen


def verdicts(the_cases: list[dict], results: list[dict],
             proxy_certs: frozenset[str] = frozenset()) -> dict[str, tuple[str, str]]:
    """Every case's (state, what happened), controls first: a case whose control did not pass
    is INCONCLUSIVE, and says which control."""
    by_id = {r["id"]: r for r in results}
    out: dict[str, tuple[str, str]] = {}
    for case in sorted(the_cases, key=lambda c: not c["control"]):
        result = by_id.get(case["id"])
        state, seen = ("INCONCLUSIVE", "not run") if result is None else outcome(case, result, proxy_certs)
        unmet = [c for c in case["needs"] if out.get(c, ("INCONCLUSIVE",))[0] != "PASS"]
        if unmet and state != "INCONCLUSIVE":
            state, seen = "INCONCLUSIVE", f"{seen}; control {', '.join(unmet)} did not pass"
        out[case["id"]] = (state, seen)
    return out


def verdict(case: dict, result: dict) -> tuple[bool, str]:
    """Whether one case passed on its own (its controls aside): for quick checks and tests."""
    state, seen = outcome(case, result)
    return state == "PASS", seen


def proxy_error(result: dict) -> bool:
    """An HTTP answer that came from the proxy itself (Squid's error page), not the destination."""
    first = result.get("first", "").lower()
    return "x-squid-error" in first or "server: squid" in first


# ---- the candidates ----------------------------------------------------------------------------
def squid_conf(listen: str, names: list[str], host_addresses: list[str]) -> str:
    """Squid as a CONNECT-only, peek-and-splice proxy. No bumping: the certificate it must have
    for an ssl-bump port is a throwaway made at start, not a CA, and is never used to decrypt.
    The server name must equal the CONNECT host: one splice rule per allowed name, pairing the
    CONNECT name (dstdomain) with the client's own SNI (ssl::server_name --client-requested)."""
    lines = [
        "# pac.egress comparison candidate (tools/egress-compare/compare.py). Disposable VM only.",
        f"http_port {listen} ssl-bump tls-cert=/run/pac-eval/peek.pem generate-host-certificates=off",
        "cache deny all", "cache_mem 8 MB", "shutdown_lifetime 1 seconds", "pid_filename none",
        "logformat pac %ts.%03tu %>a %rm %ru %>Hs %Ss sni=%ssl::>sni dst=%<a",
        "access_log stdio:/dev/stdout pac", "cache_log stdio:/dev/stderr",
        "hosts_file /etc/hosts", "include /run/pac-eval/dns.conf", "via off", "forwarded_for delete",
        "acl CONNECT method CONNECT", "acl tls_port port 443",
        "acl ip_literal dstdom_regex -n ^[0-9.]+$ ^\\[?[0-9a-fA-F:]+\\]?$",
        "acl allowed_names dstdomain -n " + " ".join(names),
        "acl forbidden_dst dst " + " ".join(FORBIDDEN_V4),
        "acl forbidden_dst dst " + " ".join(SQUID_FORBIDDEN_V6),
    ]
    if host_addresses:
        lines.append("acl host_addresses dst " + " ".join(host_addresses))
    lines += [
        "http_access deny !CONNECT", "http_access deny !tls_port", "http_access deny ip_literal",
        "http_access deny !allowed_names", "http_access deny forbidden_dst",
    ]
    if host_addresses:
        lines.append("http_access deny host_addresses")
    lines += ["http_access allow CONNECT allowed_names", "http_access deny all",
              "acl step1 at_step SslBump1", "acl step2 at_step SslBump2", "ssl_bump peek step1"]
    for i, name in enumerate(names):
        lines += [f"acl connect_{i} dstdomain -n {name}",
                  f"acl sni_{i} ssl::server_name --client-requested {name}",
                  f"ssl_bump splice step2 connect_{i} sni_{i}"]
    lines += ["ssl_bump terminate all", "on_unsupported_protocol respond all", ""]
    return "\n".join(lines)


SQUID_START = """set -eu
mkdir -p /run/pac-eval
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 \\
  -subj /CN=pac-eval-peek-only -addext basicConstraints=critical,CA:FALSE \\
  -keyout /run/pac-eval/peek.pem -out /run/pac-eval/cert.pem 2>/dev/null
cat /run/pac-eval/cert.pem >> /run/pac-eval/peek.pem
# Squid's own resolver asks every nameserver in resolv.conf, the attempt network's first; that
# one (aardvark-dns on an --internal network) answers no external name, and each lookup waits
# out a retransmit. Only the outbound network's nameservers, as glibc's fallback reaches them.
ns=$(awk '$1 == "nameserver" && $2 !~ /^10[.]231[.]/ {printf " %s", $2}' /etc/resolv.conf)
[ -n "$ns" ] || { echo "no outbound nameserver in /etc/resolv.conf" >&2; exit 1; }
echo "dns_nameservers$ns" > /run/pac-eval/dns.conf
chown -R squid /run/pac-eval
squid -k parse -f /etc/squid/pac-eval.conf
exec squid -N -d 1 -f /etc/squid/pac-eval.conf
"""


class Plan:
    """Runs commands (or, dry, prints them) and records each with its output."""

    def __init__(self, dry: bool, out: Path | None):
        self.dry, self.out, self.log = dry, out, []

    def run(self, *args: str, check: bool = True, input: str | None = None, timeout: int = 600) -> str:
        line = shlex.join(args)
        if self.dry:
            print("$", line)
            return ""
        done = subprocess.run(args, input=input, capture_output=True, text=True, timeout=timeout, check=False)
        self.log.append({"command": line, "exit": done.returncode, "stdout": done.stdout[-4000:],
                         "stderr": done.stderr[-4000:]})
        if check and done.returncode != 0:
            raise RuntimeError(f"{line}: exit {done.returncode}: {done.stderr.strip()[-400:]}")
        return done.stdout


def podman_run(plan: Plan, name: str, networks: list[str], hosts: dict[str, list[str]], command: list[str],
               volumes: list[str] = ()) -> None:
    args = ["podman", "run", "-d", "--name", name, "--label", "pac-eval=1", "--read-only", "--tmpfs", "/run",
            "--tmpfs", "/tmp", "--tmpfs", "/var/log/squid", "--tmpfs", "/var/spool/squid"]
    for net in networks:
        args += ["--network", net]
    for host, addrs in hosts.items():
        for addr in addrs:  # one line each, in order: a name may have several
            args += ["--add-host", f"{host}:{addr}"]
    for volume in volumes:
        args += ["--volume", volume]
    plan.run(*args, IMAGE, *command)


def proxy_command(candidate: str, listen: str, names: list[str], host_addresses: list[str],
                  workdir: Path) -> tuple[list[str], list[str]]:
    """(command, volumes) for one proxy container."""
    if candidate == "squid":
        conf = workdir / f"squid-{listen.split(':')[0]}.conf"
        conf.write_text(squid_conf(listen, names, host_addresses))
        return ["sh", "-c", SQUID_START], [f"{conf}:/etc/squid/pac-eval.conf:ro,Z"]
    args = ["python3", "-I", "/opt/pac-eval/egress.py", "--listen", listen, "--attempt", f"eval-{listen}"]
    for name in names:
        args += ["--allow", name]
    for addr in host_addresses:
        args += ["--host-address", addr]
    return args, [f"{ROOT / 'src/pac/egress.py'}:/opt/pac-eval/egress.py:ro,Z"]


def host_addresses(plan: Plan) -> list[str]:
    if plan.dry:
        return ["192.0.2.10"]
    out = plan.run("ip", "-j", "addr", "show")
    addrs = [a["local"] for i in json.loads(out) for a in i.get("addr_info", [])]
    return sorted(a for a in addrs if not a.startswith(("127.", "::1")))


def default_address(plan: Plan) -> str:
    if plan.dry:
        return "192.0.2.10"
    route = json.loads(plan.run("ip", "-j", "route", "get", "1.1.1.1"))
    return route[0]["prefsrc"]


def resolve_public(name: str) -> str:
    import socket
    return socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]


def cleanup(plan: Plan) -> None:
    ids = plan.run("podman", "ps", "-a", "-q", "--filter", "label=pac-eval=1", check=False).split()
    if ids:
        plan.run("podman", "rm", "-f", "-t", "0", *ids, check=False)
    for net in (NET_A, NET_B, NET_OUT):
        plan.run("podman", "network", "rm", "-f", net, check=False)


def preflight(plan: Plan) -> dict:
    if plan.dry:
        return {}
    if os.geteuid() != 0:
        raise SystemExit("run as root: the comparison is for root Podman (the deployment shape)")
    info = {"podman": plan.run("podman", "version", "--format", "{{.Server.Version}}").strip(),
            "selinux": plan.run("getenforce").strip(), "kernel": plan.run("uname", "-r").strip(),
            "rpm": plan.run("rpm", "-q", "container-selinux", "crun", "netavark", "aardvark-dns", check=False).strip()}
    if info["selinux"] != "Enforcing":
        raise SystemExit(f"SELinux is {info['selinux']}: the comparison needs it enforcing")
    return info


def proxy_certs(plan: Plan, candidate: str) -> list[str]:
    """Digests of the certificate the proxy itself presents (Squid's throwaway, made at start)."""
    if candidate != "squid" or plan.dry:
        return []
    pem = plan.run("podman", "exec", f"{PREFIX}-{candidate}-a", "cat", "/run/pac-eval/cert.pem", check=False)
    if "BEGIN CERTIFICATE" not in pem:
        return []
    return [hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()]


def run_cases(plan: Plan, candidate: str, the_cases: list[dict]) -> list[dict]:
    """Each case where it belongs: the probe on attempt A's network (through proxy A), a probe on
    attempt B's network, the harness itself, or inside proxy A's container."""
    results = []
    for where, network in (("a", NET_A), ("b", NET_B)):
        group = [c for c in the_cases if c["where"] == where]
        out = plan.run("podman", "run", "--rm", "--label", "pac-eval=1", "--network", network, "--read-only",
                       "--volume", f"{HERE / 'probe.py'}:/opt/pac-eval/probe.py:ro,Z", "-i", IMAGE,
                       "python3", "-I", "/opt/pac-eval/probe.py", "--proxy", f"{PROXY_A}:{PROXY_PORT}",
                       input=json.dumps(group), timeout=900)
        results += json.loads(out) if out else []
    for case in (c for c in the_cases if c["where"] == "host"):
        results.append({"id": case["id"], **({} if plan.dry else probe.direct_case(case))})
    for case in (c for c in the_cases if c["where"] == "proxy"):
        out = plan.run("podman", "exec", f"{PREFIX}-{candidate}-a", "getent", "ahostsv4", case["name"], check=False)
        results.append({"id": case["id"], "addresses": sorted({line.split()[0] for line in out.splitlines()
                                                              if line.split()})})
    return results


def compare(args) -> int:
    out = Path(args.out).resolve() if args.out else None  # absolute: podman reads a relative -v source as a volume name
    if out:
        out.mkdir(parents=True, exist_ok=True)
    plan = Plan(args.dry_run, out)
    workdir = out or Path(tempfile.mkdtemp(prefix="pac-eval-dry-"))
    names = allowlist(args.allowed, args.second_allowed)
    record = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "versions": preflight(plan),
              "revision": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                                         text=True, check=False).stdout.strip(), "candidates": {}}
    host_ip = default_address(plan)
    hosts_addrs = host_addresses(plan)
    public_ip = "93.184.215.14" if plan.dry else resolve_public(args.allowed)
    hosts = {controlled(n): [addr or host_ip] for n, addr in CONTROLLED.items()}
    hosts[controlled("mixed")] = [public_ip, MIXED_BAD]  # the allowed name's address first
    the_cases = cases(args.allowed, args.second_allowed, public_ip, host_ip)
    if out:
        (out / "cases.json").write_text(json.dumps(the_cases, indent=1))
    listener = None
    cleanup(plan)
    try:
        plan.run("podman", "build", "-t", IMAGE, "--build-arg", f"BASE={args.base}", "-f",
                 str(HERE / "Containerfile"), str(HERE), timeout=1800)
        plan.run("podman", "network", "create", "--label", "pac-eval=1", NET_OUT)
        for net, subnet in ((NET_A, SUBNET_A), (NET_B, SUBNET_B)):
            plan.run("podman", "network", "create", "--label", "pac-eval=1", "--internal", "-o", "isolate=strict",
                     "--subnet", subnet, net)
        podman_run(plan, f"{PREFIX}-peer", [f"{NET_B}:ip={PEER}"], {},
                   ["python3", "-m", "http.server", str(PEER_PORT), "--bind", "0.0.0.0"])
        if not plan.dry:
            listener = subprocess.Popen([sys.executable, "-m", "http.server", str(HOST_PORT), "--bind", "0.0.0.0"],
                                        cwd=out, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            print(f"$ python3 -m http.server {HOST_PORT} --bind 0.0.0.0   # the host listener")
        for candidate in args.candidates:
            for side, (net, addr) in {"a": (NET_A, PROXY_A), "b": (NET_B, PROXY_B)}.items():
                command, volumes = proxy_command(candidate, f"{addr}:{PROXY_PORT}", names, hosts_addrs, workdir)
                alias = f",alias={PROXY_ALIAS}" if side == "a" else ""
                podman_run(plan, f"{PREFIX}-{candidate}-{side}", [f"{net}:ip={addr}{alias}", NET_OUT], hosts,
                           command, volumes)
            if not plan.dry:
                time.sleep(args.settle)
            results = run_cases(plan, candidate, the_cases)
            certs = proxy_certs(plan, candidate)
            logs = {side: plan.run("podman", "logs", f"{PREFIX}-{candidate}-{side}", check=False)
                    for side in ("a", "b")}
            for side in ("a", "b"):
                plan.run("podman", "rm", "-f", "-t", "0", f"{PREFIX}-{candidate}-{side}", check=False)
            record["candidates"][candidate] = {"results": results, "proxy_certs": certs,
                                               "proxy_log_a": logs["a"][-20000:]}
    finally:
        if listener is not None:
            listener.terminate()
        cleanup(plan)
        left = plan.run("podman", "ps", "-a", "-q", "--filter", "label=pac-eval=1", check=False).split()
        nets = [n for n in plan.run("podman", "network", "ls", "--format", "{{.Name}}", check=False).split()
                if n.startswith(PREFIX)]
        record["leftovers"] = {"containers": left, "networks": nets}
    if plan.dry:
        return 0
    record["commands"] = plan.log
    report = summarize(the_cases, record)
    (out / "results.json").write_text(json.dumps(record, indent=1))
    (out / "results.md").write_text(report)
    print(report)
    return 0


# Why the decision cannot follow from this run alone. Squid resolves a name for its dst ACL and
# again (from its ipcache) to connect; whether the address it checked is always the one it
# connects to is not something a black-box run with static answers can show. Until a test
# settles it, the report leaves the decision open whatever the table says.
SQUID_DNS_OPEN = (
    ("whether the address Squid's dst ACL checks is always the one it connects to, when the name's DNS "
     "answer changes between the two (rebinding); pac.egress connects to the address it vetted, unit-tested"),
)


def summarize(the_cases: list[dict], record: dict) -> str:
    """A table, one row per case, PASS / FAIL / INCONCLUSIVE per candidate, and what the run
    shows. It does not choose a proxy while SQUID_DNS_OPEN has items."""
    names = list(record["candidates"])
    rows = ["| Case | Requirement or control | " + " | ".join(names) + " |", "|---|---|" + "---|" * len(names)]
    states = {n: verdicts(the_cases, record["candidates"][n]["results"],
                          frozenset(record["candidates"][n].get("proxy_certs", ()))) for n in names}
    for case in the_cases:
        cells = [f"{states[n][case['id']][0]}: {states[n][case['id']][1]}".replace("|", "/") for n in names]
        rows.append(f"| {case['id']} | {case['req']} | " + " | ".join(cells) + " |")
    tally = {n: {s: [c["id"] for c in the_cases if states[n][c["id"]][0] == s] for s in STATES} for n in names}
    lines = [f"# Egress comparison, {record['started']}", "",
             f"Revision `{record['revision']}`. Versions: `{json.dumps(record['versions'])}`.", "", *rows, ""]
    for n in names:
        t = tally[n]
        lines.append(f"- **{n}**: {len(t['PASS'])} passed; failed: {', '.join(t['FAIL']) or 'none'}; "
                     f"inconclusive: {', '.join(t['INCONCLUSIVE']) or 'none'}.")
    left = record["leftovers"]
    lines.append(f"- Leftovers after cleanup: {left['containers'] or 'no containers'}, "
                 f"{left['networks'] or 'no networks'}.")
    lines += ["", recommend(tally), ""]
    return "\n".join(lines)


def recommend(tally: dict[str, dict[str, list[str]]], squid_open: tuple[str, ...] = SQUID_DNS_OPEN) -> str:
    """What the run shows, for the decision. Never a choice while Squid's DNS address validation
    is unresolved, or while any candidate's run is incomplete or inconclusive."""
    squid, own = tally.get("squid"), tally.get("pac-egress")
    if squid is None or own is None:
        return "**Proxy decision: open.** Both candidates must run before the results can be compared."
    findings = []
    conclusive = not squid["INCONCLUSIVE"] and not own["INCONCLUSIVE"]
    for name, t in (("Squid", squid), ("pac.egress", own)):
        if t["INCONCLUSIVE"]:
            findings.append(f"{name}'s run is not conclusive ({', '.join(t['INCONCLUSIVE'])}): settle each "
                            "(a failed control, or an answer the client cannot attribute: see the proxy's log) "
                            "before reading its other results.")
    if conclusive:
        if not squid["FAIL"]:
            findings.append("Squid met every requirement this run tests.")
        else:
            only = [c for c in squid["FAIL"] if c not in own["FAIL"]]
            findings.append(f"Squid failed {', '.join(squid['FAIL'])}"
                            + (f"; pac.egress met {', '.join(only)}." if only else "."))
        if own["FAIL"]:
            findings.append(f"pac.egress failed {', '.join(own['FAIL'])}.")
    if squid_open:
        findings.append("Squid's DNS address validation is unresolved: " + "; ".join(squid_open)
                        + ". The decision stays open until a test settles it: this run cannot choose Squid, "
                        "and it is not by itself the reason to keep pac.egress.")
        return " ".join(["**Proxy decision: open.**", *findings])
    if conclusive and not squid["FAIL"]:
        return " ".join(["**Recommended from this run: Squid.**", *findings])
    if conclusive and not own["FAIL"]:
        lead = (f"**Recommended from this run: pac.egress**, only for {', '.join(squid['FAIL'])}, "
                "which Squid failed. Recheck Squid's configuration for those first.")
        return " ".join([lead, *findings])
    return " ".join(["**Proxy decision: open.**", *findings])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--disposable-vm", action="store_true",
                        help="required: this host is a disposable VM with no real credential")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; run nothing")
    parser.add_argument("--out", help="results directory (created)")
    parser.add_argument("--allowed", default="example.com")
    parser.add_argument("--second-allowed", default="example.org")
    parser.add_argument("--base", default="registry.fedoraproject.org/fedora:45")
    parser.add_argument("--candidates", nargs="+", default=list(CANDIDATES), choices=CANDIDATES)
    parser.add_argument("--settle", type=float, default=5.0, help="seconds for the proxies to start")
    args = parser.parse_args(argv)
    if not args.dry_run:
        if not args.disposable_vm:
            parser.error("--disposable-vm is required: run this only on a disposable VM (or use --dry-run)")
        if not args.out:
            parser.error("--out is required")
        if not shutil.which("podman"):
            parser.error("podman not found")
    return compare(args)


if __name__ == "__main__":
    sys.exit(main())
