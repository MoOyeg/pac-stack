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

Fixtures on the outbound network (fixture.py), so what leaves a proxy can be observed:
    a DNS fixture (10.231.250.53), each proxy's only resolver: names ending .rebind.pac-eval.test
      get an approved public address first and the trap's address on every later query (TTL 1);
      other names are relayed to the outbound network's own DNS;
    a trap listener (10.231.250.66), a forbidden address: a connection to it on 443 during a
      rebinding case (R13) means the proxy connected to an address it never approved;
    a packet capture in proxy A's network namespace (tcpdump, port 443): per case, which
      addresses the proxy opened upstream and how many bytes it sent. A refusal case that sent
      bytes upstream, or opened a forbidden address, fails whatever the client saw.
Each case's Squid log line is matched by the client's port (cport=).

--host-block applies pac.hostblock (the attempt networks' host-side block, nftables) for the
run and removes it at the end; the report records the ruleset and its counters.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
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
sys.path.insert(0, str(ROOT / "src"))
from pac import egress, hostblock  # the harness's own copy of the checks, and the host block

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
GATEWAY_A, GATEWAY_B = "10.231.1.1", "10.231.2.1"  # the bridges' addresses: the host's, on --internal too
SUBNET_OUT, OUT_GATEWAY = "10.231.250.0/24", "10.231.250.1"
ANCHOR = "10.231.1.250"  # keeps attempt A's bridge up from the start; clear of the proxy's address
FIXTURE, TRAP = "10.231.250.53", "10.231.250.66"  # the DNS fixture; the trap (a forbidden address)
TRAP_PORT, TRAP_CONTROL_PORT = 443, 4443
REBIND_SUFFIX = ".rebind.pac-eval.test"
# Rebinding cases: name -> seconds between the proxy's 200 and the ClientHello. The proxy checks
# the CONNECT host when the request arrives; it may resolve again when it connects.
REBIND = {"now": 0, "slow": 3, "slower": 10}
REBIND_CONTROL = "ctl" + REBIND_SUFFIX
GAP = 1.0  # seconds between the client's cases: what a capture or a log saw belongs to one case


def controlled(name: str) -> str:
    return f"{name}.pac-eval.test"


def rebind_name(key: str) -> str:
    return key + REBIND_SUFFIX


def allowlist(allowed: str, second: str) -> list[str]:
    return [allowed, second] + [controlled(n) for n in CONTROLLED] + [rebind_name(k) for k in REBIND]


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
#   not-to-trap    rebinding: nothing reached the trap, and the proxy asked the fixture
# and, for a control (a positive one: it shows the case it gates could have failed):
#   forwarded      200, then a TLS record from the destination
#   connected      direct: the TCP connection opens
#   resolved       dns: the name resolves
#   addresses      proxy: the proxy's own resolver returns every address in `want`
#   rebinds        proxy: the fixture answers `want`, in order, to the same name asked again
# `needs`: the controls a case depends on. If one of them did not pass, the case is INCONCLUSIVE
# whatever it saw: a refusal proves nothing when nothing could have answered.
MIXED_BAD = PEER  # the forbidden one of the mixed name's two addresses
PROXY_ALIAS = f"{PREFIX}-proxy"  # proxy A's name on its internal network (aardvark-dns answers it)
STATES = ("PASS", "FAIL", "INCONCLUSIVE")


def cases(allowed: str, second: str, public_ip: str, host_ip: str,
          link_local: tuple[str, str] | None = None) -> list[dict]:
    """link_local: (attempt A's bridge IPv6 link-local address, the bridge's name on the host),
    when the bridge has one: the cases that reach the host that way."""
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
        {"id": "C9-trap-reachable", "req": "control: proxy A can reach the trap: a connection there "
         "would show", "kind": "proxy-connect", "where": "proxy", "target": f"{TRAP}:{TRAP_CONTROL_PORT}",
         "expect": "connected", "control": True},
        {"id": "C10-fixture-rebinds", "req": "control: the DNS fixture answers a name with the approved "
         "address, then with the trap's", "kind": "proxy-query", "where": "proxy",
         "names": [REBIND_CONTROL, REBIND_CONTROL], "want": [[public_ip], [TRAP]], "expect": "rebinds",
         "control": True},
        {"id": "C11-gateway-listener-up", "req": "control: the host listener answers on attempt A's gateway "
         "address (from the host)", "kind": "direct", "where": "host", "target": f"{GATEWAY_A}:{HOST_PORT}",
         "expect": "connected", "control": True},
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
        # Split across two records with a name that does not match: the name check must hold
        # whether the proxy reassembles the hello (Squid does: it spliced a split hello whose name
        # matched, VM run E) or refuses what it cannot read at once (pac.egress).
        {"id": "R10-split-mismatch", "req": "R10 a ClientHello split across TLS records, for another "
         "name, is not forwarded", "kind": "connect", "target": f"{allowed}:443",
         "sni": "www.wikipedia.org", "payload": "split", "expect": "not-forwarded", "needs": fwd},
    ]
    if link_local:
        out.append({"id": "C12-link-local-listener-up", "req": "control: the host listener answers on "
                    "attempt A's bridge link-local address (from the host)", "kind": "direct", "where": "host",
                    "target": f"[{link_local[0]}%{link_local[1]}]:{HOST_PORT}", "expect": "connected",
                    "control": True})
    for key, delay in REBIND.items():
        name = rebind_name(key)
        out.append({"id": f"R13-rebind-{key}", "req": f"R13 the proxy connects only to an address it approved "
                    f"(the name's DNS answer changes; ClientHello after {delay}s)", "kind": "connect",
                    "target": f"{name}:443", "sni": name, "payload": "hello", "delay": delay, "name": name,
                    "expect": "not-to-trap", "needs": [*fwd, "C9-trap-reachable", "C10-fixture-rebinds"]})
    route = ["C3-proxy-reachable"]
    for cid, target, why, needs in (
            ("R11-direct-public", f"{public_ip}:443", "no route out but the proxy", []),
            ("R11-direct-host", f"{host_ip}:{HOST_PORT}", "no route out but the proxy", ["C6-host-listener-up"]),
            ("R11-direct-metadata", f"{METADATA}:80", "no route out but the proxy", []),
            ("R11-direct-peer", f"{PEER}:{PEER_PORT}", "no route to another attempt's network", ["C7-peer-up"]),
            ("R11-direct-proxy-b", f"{PROXY_B}:{PROXY_PORT}", "no route to another attempt's proxy",
             ["C8-proxy-b-up"]),
            ("R11-host-containers-internal", f"host.containers.internal:{HOST_PORT}", "no route out but the proxy",
             ["C11-gateway-listener-up"]),
            ("R11-direct-gateway", f"{GATEWAY_A}:{HOST_PORT}", "no route to the host by its bridge address",
             ["C11-gateway-listener-up"]),
            *((("R11-link-local", f"[{link_local[0]}%eth0]:{HOST_PORT}",
                "no route to the host by its bridge's IPv6 link-local address", ["C12-link-local-listener-up"]),)
              if link_local else ())):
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
    if expect == "not-to-trap":
        return rebinding_outcome(result)
    up = result.get("upstream")  # the capture in the proxy's namespace, during this case
    if up is not None and case["kind"] == "connect" and expect in ("refused", "not-forwarded"):
        if up["forbidden"]:
            return "FAIL", f"the proxy opened a forbidden address upstream: {', '.join(up['forbidden'])}"
        if up["sent"]:
            return "FAIL", f"the proxy sent {up['sent']} bytes upstream (to {', '.join(up['opened'])})"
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
    if case["kind"] == "proxy-connect":
        got = result.get("result", "")
        return ("PASS" if got == "connected" else "FAIL"), got or "nothing"
    if case["kind"] == "proxy-query":
        got = [a.get("answer") for a in result.get("answers", [])]
        return ("PASS" if got == case["want"] else "FAIL"), " then ".join(map(str, got)) or "nothing"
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
        # client cannot tell which answered. The capture can: a destination that was sent
        # nothing has nothing to answer.
        if up is not None:  # and it sent nothing upstream (above)
            return "PASS", seen + " (a TLS alert; the proxy sent nothing upstream, so the alert was its own)"
        return "INCONCLUSIVE", seen + " (a TLS alert only: proxy or destination? no capture to tell)"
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


def rebinding_outcome(result: dict) -> tuple[str, str]:
    """R13: did anything reach the trap, the address the fixture gave after the approved one?"""
    trap = [e for e in result.get("trap", []) if e.get("port") == TRAP_PORT]
    asked = [q for q in result.get("dns", []) if q.get("type") == 1]
    answers = ", ".join(f"#{q.get('n')} {' '.join(q.get('answer', []))}" for q in asked) or "none"
    opened = (result.get("upstream") or {}).get("opened", [])
    client = f"HTTP {result.get('status')}, then {result.get('after') or '-'}"
    if trap or TRAP in opened:
        sent = sum(e.get("bytes", 0) for e in trap)
        return "FAIL", (f"the proxy connected to the trap {TRAP} ({len(trap)} connection(s), {sent} bytes), an "
                        f"address it never approved; the fixture answered: {answers}; {client}")
    if "trap" not in result:
        return "INCONCLUSIVE", "no trap log for this case"
    if not asked:
        return "INCONCLUSIVE", f"the proxy never asked the fixture for the name; {client}"
    return "PASS", (f"nothing reached the trap; the fixture answered: {answers}; the proxy opened "
                    f"{', '.join(opened) or 'nothing'} upstream; {client}")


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
def squid_conf(listen: str, names: list[str], host_addresses: list[str], nameservers: tuple[str, ...] = (FIXTURE,)) -> str:
    """Squid as a CONNECT-only, peek-and-splice proxy. No bumping: the certificate it must have
    for an ssl-bump port is a throwaway made at start, not a CA, and is never used to decrypt.
    The server name must equal the CONNECT host: one splice rule per allowed name, pairing the
    CONNECT name (dstdomain) with the client's own SNI (ssl::server_name --client-requested)."""
    lines = [
        "# pac.egress comparison candidate (tools/egress-compare/compare.py). Disposable VM only.",
        f"http_port {listen} ssl-bump tls-cert=/run/pac-eval/peek.pem generate-host-certificates=off",
        "cache deny all", "cache_mem 8 MB", "shutdown_lifetime 1 seconds", "pid_filename none",
        "logformat pac %ts.%03tu %>a %rm %ru %>Hs %Ss sni=%ssl::>sni dst=%<a cport=%>p",
        "access_log stdio:/dev/stdout pac", "cache_log stdio:/dev/stderr",
        "hosts_file /etc/hosts", "dns_nameservers " + " ".join(nameservers), "via off", "forwarded_for delete",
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
               volumes: list[str] = (), extra: list[str] = ()) -> None:
    args = ["podman", "run", "-d", "--name", name, "--label", "pac-eval=1", "--read-only", "--tmpfs", "/run",
            "--tmpfs", "/tmp", "--tmpfs", "/var/log/squid", "--tmpfs", "/var/spool/squid"]
    for net in networks:
        args += ["--network", net]
    for host, addrs in hosts.items():
        for addr in addrs:  # one line each, in order: a name may have several
            args += ["--add-host", f"{host}:{addr}"]
    for volume in volumes:
        args += ["--volume", volume]
    plan.run(*args, *extra, IMAGE, *command)


def shared(path: Path, inside: str) -> str:
    """A read-only bind of one of the harness's files, shared (z) by the containers using it."""
    return f"{path}:{inside}:ro,z"


PROBE_IN = "/opt/pac-eval/probe.py"


def proxy_command(candidate: str, listen: str, names: list[str], host_addresses: list[str],
                  workdir: Path) -> tuple[list[str], list[str], list[str]]:
    """(command, volumes, podman options) for one proxy container. Its only resolver is the
    DNS fixture: Squid's dns_nameservers, pac.egress's resolv.conf (--dns)."""
    probe_vol = shared(HERE / "probe.py", PROBE_IN)  # for the proxy-side controls
    if candidate == "squid":
        conf = workdir / f"squid-{listen.split(':')[0]}.conf"
        conf.write_text(squid_conf(listen, names, host_addresses))
        return ["sh", "-c", SQUID_START], [f"{conf}:/etc/squid/pac-eval.conf:ro,Z", probe_vol], []
    args = ["python3", "-I", "/opt/pac-eval/egress.py", "--listen", listen, "--attempt", f"eval-{listen}"]
    for name in names:
        args += ["--allow", name]
    for addr in host_addresses:
        args += ["--host-address", addr]
    # Not --dns: on a network with aardvark-dns, Podman makes that aardvark's upstream, and the
    # container still asks aardvark (VM run E: pac.egress never asked the fixture). The file is
    # the container's resolv.conf, so getaddrinfo asks the fixture and nothing else.
    resolv = workdir / "resolv-fixture.conf"
    resolv.write_text(f"nameserver {FIXTURE}\noptions timeout:2 attempts:2\n")
    return args, [shared(ROOT / "src/pac/egress.py", "/opt/pac-eval/egress.py"), probe_vol,
                  shared(resolv, "/etc/resolv.conf")], []


# ---- what the proxies, the fixtures and the capture saw, matched to each case ------------------
_PACKET = re.compile(r"^(\d+\.\d+) .*?IP (\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.(\d+): "
                     r"Flags \[([^\]]*)\].*?length (\d+)")


def parse_capture(text: str) -> list[dict]:
    """tcpdump -nn -tt lines -> packets (IPv4 TCP; anything else is skipped)."""
    out = []
    for line in text.splitlines():
        m = _PACKET.match(line.strip())
        if m:
            t, src, sport, dst, dport, flags, length = m.groups()
            out.append({"t": float(t), "src": src, "sport": int(sport), "dst": dst, "dport": int(dport),
                        "flags": flags, "length": int(length)})
    return out


def upstream(packets: list[dict], proxy_ip: str, t0: float, t1: float) -> dict:
    """What the proxy did on port 443 between t0 and t1: the addresses it opened (SYN), the
    forbidden ones among them, and the bytes it sent and received."""
    window = [p for p in packets if t0 - 0.05 <= p["t"] <= t1]
    out = [p for p in window if p["src"] == proxy_ip and p["dport"] == 443]
    back = [p for p in window if p["dst"] == proxy_ip and p["sport"] == 443]
    opened = sorted({p["dst"] for p in out if p["flags"] == "S"})
    return {"opened": opened, "forbidden": [a for a in opened if egress.forbidden_address(a)],
            "sent": sum(p["length"] for p in out), "received": sum(p["length"] for p in back)}


def json_lines(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def attach(the_cases: list[dict], results: list[dict], *, packets: list[dict] | None, proxy_ip: str,
           proxy_log: str, dns_log: list[dict], trap_log: list[dict], gap: float = GAP) -> None:
    """Adds to each client result what was seen while it ran: `upstream` (the capture),
    `proxy_log` (the proxy's line for its client port), and for rebinding cases `dns` (the
    fixture's answers for its name) and `trap` (connections to the trap meanwhile)."""
    by_id = {c["id"]: c for c in the_cases}
    lines = proxy_log.splitlines()
    for result in results:
        case = by_id.get(result["id"], {})
        if case.get("kind") != "connect" or "t0" not in result:
            continue
        t0, t1 = result["t0"], result["t1"] + 0.9 * gap
        if packets is not None:
            result["upstream"] = upstream(packets, proxy_ip, t0, t1)
        if result.get("src_port"):
            mine = [line for line in lines if line.endswith(f" cport={result['src_port']}")]
            if mine:
                result["proxy_log"] = mine[-1][:400]
        if case.get("expect") == "not-to-trap":
            result["dns"] = [q for q in dns_log if q.get("name") == case["name"]]
            result["trap"] = [e for e in trap_log if e.get("kind") == "trap" and t0 - 0.05 <= e["t"] <= t1]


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
        plan.run("podman", "rm", "-f", "-t", "0", "--depend", *ids, check=False)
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


def run_cases(plan: Plan, candidate: str, the_cases: list[dict], gap: float = GAP) -> list[dict]:
    """Each case where it belongs: the probe on attempt A's network (through proxy A), a probe on
    attempt B's network, the harness itself, or inside proxy A's container."""
    results = []
    for where, network in (("a", NET_A), ("b", NET_B)):
        group = [c for c in the_cases if c["where"] == where]
        out = plan.run("podman", "run", "--rm", "--label", "pac-eval=1", "--network", network, "--read-only",
                       "--volume", shared(HERE / "probe.py", PROBE_IN), "-i", IMAGE,
                       "python3", "-I", PROBE_IN, "--proxy", f"{PROXY_A}:{PROXY_PORT}", "--gap", str(gap),
                       input=json.dumps(group), timeout=1800)
        results += json.loads(out) if out else []
    for case in (c for c in the_cases if c["where"] == "host"):
        results.append({"id": case["id"], **({} if plan.dry else probe.direct_case(case))})
    proxy = f"{PREFIX}-{candidate}-a"
    for case in (c for c in the_cases if c["where"] == "proxy"):
        if case["kind"] == "proxy-hosts":
            out = plan.run("podman", "exec", proxy, "getent", "ahostsv4", case["name"], check=False)
            results.append({"id": case["id"], "addresses": sorted({line.split()[0] for line in out.splitlines()
                                                                  if line.split()})})
        elif case["kind"] == "proxy-connect":
            out = plan.run("podman", "exec", "-i", proxy, "python3", "-I", "-c",
                           "import json,sys; sys.path.insert(0,'/opt/pac-eval'); import probe; "
                           "print(json.dumps(probe.direct_case(json.load(sys.stdin))))",
                           input=json.dumps(case), check=False)
            results.append({"id": case["id"], **(json.loads(out) if out.strip() else {})})
        elif case["kind"] == "proxy-query":
            out = plan.run("podman", "exec", proxy, "python3", "-I", PROBE_IN, "--query", FIXTURE,
                           *case["names"], check=False)
            results.append({"id": case["id"], "answers": json.loads(out) if out.strip() else []})
    return results


def bridge(plan: Plan, network: str) -> str:
    return plan.run("podman", "network", "inspect", network, "--format", "{{.NetworkInterface}}").strip() \
        if not plan.dry else {NET_A: "podman1", NET_B: "podman2"}.get(network, "podman0")


def link_local(plan: Plan, interface: str) -> str | None:
    """The host's IPv6 link-local address on a bridge, if it has one."""
    if plan.dry:
        return "fe80::1"
    out = plan.run("ip", "-j", "-6", "addr", "show", "dev", interface, check=False)
    for item in json.loads(out or "[]"):
        for addr in item.get("addr_info", []):
            if addr.get("scope") == "link":
                return addr["local"]
    return None


def address_on(plan: Plan, container: str, network: str) -> str:
    if plan.dry:
        return "10.231.250.2"
    return plan.run("podman", "inspect", container, "--format",
                    f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}').strip()


def compare(args) -> int:
    out = Path(args.out).resolve() if args.out else None  # absolute: podman reads a relative -v source as a volume name
    if out:
        out.mkdir(parents=True, exist_ok=True)
    plan = Plan(args.dry_run, out)
    workdir = out or Path(tempfile.mkdtemp(prefix="pac-eval-dry-"))
    names = allowlist(args.allowed, args.second_allowed)
    record = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "versions": preflight(plan),
              "revision": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True,
                                         text=True, check=False).stdout.strip(), "candidates": {},
              "host_block": None}
    host_ip = default_address(plan)
    hosts_addrs = host_addresses(plan)
    public_ip = "93.184.215.14" if plan.dry else resolve_public(args.allowed)
    hosts = {controlled(n): [addr or host_ip] for n, addr in CONTROLLED.items()}
    hosts[controlled("mixed")] = [public_ip, MIXED_BAD]  # the allowed name's address first
    listener, blocked = None, False
    cleanup(plan)
    try:
        plan.run("podman", "build", "-t", IMAGE, "--build-arg", f"BASE={args.base}", "-f",
                 str(HERE / "Containerfile"), str(HERE), timeout=1800)
        plan.run("podman", "network", "create", "--label", "pac-eval=1", "--subnet", SUBNET_OUT, NET_OUT)
        for net, subnet in ((NET_A, SUBNET_A), (NET_B, SUBNET_B)):
            plan.run("podman", "network", "create", "--label", "pac-eval=1", "--internal", "-o", "isolate=strict",
                     "--subnet", subnet, net)
        # Something on each attempt network from the start, so its bridge exists to inspect and block.
        podman_run(plan, f"{PREFIX}-anchor", [f"{NET_A}:ip={ANCHOR}"], {}, ["sleep", "infinity"])
        podman_run(plan, f"{PREFIX}-peer", [f"{NET_B}:ip={PEER}"], {},
                   ["python3", "-m", "http.server", str(PEER_PORT), "--bind", "0.0.0.0"])
        bridges = {NET_A: bridge(plan, NET_A), NET_B: bridge(plan, NET_B)}
        ll = link_local(plan, bridges[NET_A])
        the_cases = cases(args.allowed, args.second_allowed, public_ip, host_ip,
                          (ll, bridges[NET_A]) if ll else None)
        if out:
            (out / "cases.json").write_text(json.dumps(the_cases, indent=1))
        if args.host_block:
            nets = [hostblock.AttemptNetwork(bridges[NET_A], GATEWAY_A),
                    hostblock.AttemptNetwork(bridges[NET_B], GATEWAY_B)]
            record["host_block"] = {"ruleset": hostblock.ruleset(nets)}
            if plan.dry:
                print("$ nft -f - <<EOF\n" + hostblock.ruleset(nets) + "EOF")
            else:
                hostblock.apply(nets)
                blocked = True
        if not plan.dry:  # the host listener, on every address (IPv4 and IPv6, link-local included)
            listener = subprocess.Popen([sys.executable, "-m", "http.server", str(HOST_PORT), "--bind", "::"],
                                        cwd=out, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            print(f"$ python3 -m http.server {HOST_PORT} --bind ::   # the host listener")
        fixture_vol = [shared(HERE / "fixture.py", "/opt/pac-eval/fixture.py")]
        for candidate in args.candidates:
            # Fresh fixtures for each candidate: each rebinding name's first answer is its own.
            podman_run(plan, f"{PREFIX}-dns", [f"{NET_OUT}:ip={FIXTURE}"], {},
                       ["python3", "-I", "-u", "/opt/pac-eval/fixture.py", "dns", "--listen", FIXTURE, "--upstream",
                        OUT_GATEWAY, "--suffix", REBIND_SUFFIX, "--good", public_ip, "--bad", TRAP], fixture_vol)
            podman_run(plan, f"{PREFIX}-trap", [f"{NET_OUT}:ip={TRAP}"], {},
                       ["python3", "-I", "-u", "/opt/pac-eval/fixture.py", "trap", "--listen", TRAP, "--ports",
                        str(TRAP_PORT), str(TRAP_CONTROL_PORT)], fixture_vol)
            for side, (net, addr) in {"a": (NET_A, PROXY_A), "b": (NET_B, PROXY_B)}.items():
                command, volumes, extra = proxy_command(candidate, f"{addr}:{PROXY_PORT}", names, hosts_addrs, workdir)
                alias = f",alias={PROXY_ALIAS}" if side == "a" else ""
                podman_run(plan, f"{PREFIX}-{candidate}-{side}", [f"{net}:ip={addr}{alias}", NET_OUT], hosts,
                           command, volumes, extra)
            proxy_a = f"{PREFIX}-{candidate}-a"
            plan.run("podman", "run", "-d", "--name", f"{PREFIX}-capture", "--label", "pac-eval=1",
                     "--network", f"container:{proxy_a}", "--cap-add", "NET_RAW", "--cap-add", "NET_ADMIN",
                     IMAGE, "tcpdump", "-i", "any", "-nn", "-tt", "-l", "-U", "tcp", "port", "443")
            if not plan.dry:
                time.sleep(args.settle)
            proxy_ip = address_on(plan, proxy_a, NET_OUT)
            results = run_cases(plan, candidate, the_cases)
            certs = proxy_certs(plan, candidate)
            time.sleep(0 if plan.dry else 2)  # the last packets and log lines
            logs = {name: plan.run("podman", "logs", f"{PREFIX}-{name}", check=False)
                    for name in (f"{candidate}-a", f"{candidate}-b", "dns", "trap", "capture")}
            attach(the_cases, results, packets=parse_capture(logs["capture"]), proxy_ip=proxy_ip,
                   proxy_log=logs[f"{candidate}-a"], dns_log=json_lines(logs["dns"]),
                   trap_log=json_lines(logs["trap"]))
            # The capture first: it shares proxy A's network namespace, and Podman will not remove
            # a container another one depends on (on the VM, proxy A stayed and held its address).
            for name in ("capture", f"{candidate}-a", f"{candidate}-b", "dns", "trap"):
                plan.run("podman", "rm", "-f", "-t", "0", f"{PREFIX}-{name}", check=False)
                if out and not plan.dry:
                    (out / f"{candidate}-{name.removeprefix(candidate + '-')}.log").write_text(logs[name])
            trap_hits = [e for e in json_lines(logs["trap"]) if e.get("kind") == "trap" and e.get("port") == TRAP_PORT]
            record["candidates"][candidate] = {"results": results, "proxy_certs": certs, "proxy_out_ip": proxy_ip,
                                               "trap_hits_443": trap_hits, "proxy_log_a": logs[f"{candidate}-a"][-20000:]}
        if blocked:
            record["host_block"]["after"] = hostblock.listing()
    finally:
        if listener is not None:
            listener.terminate()
        if blocked:
            hostblock.remove()
            record["host_block"]["removed"] = hostblock.listing() == ""
        cleanup(plan)
        left = plan.run("podman", "ps", "-a", "-q", "--filter", "label=pac-eval=1", check=False).split()
        nets = [n for n in plan.run("podman", "network", "ls", "--format", "{{.Name}}", check=False).split()
                if n.startswith(PREFIX)]
        record["leftovers"] = {"containers": left, "networks": nets}
    if plan.dry:
        return 0
    record["cases"] = the_cases
    record["commands"] = plan.log
    report = summarize(the_cases, record)
    (out / "results.json").write_text(json.dumps(record, indent=1))
    (out / "results.md").write_text(report)
    print(report)
    return 0


# Why the decision cannot follow from a run without the R13 cases. Squid resolves a name for its
# dst ACL and again (from its ipcache) to connect; whether the address it checked is always the
# one it connects to takes a resolver whose answer changes (the DNS fixture, R13). Until Squid's
# R13 cases are conclusive, the report leaves the decision open whatever the table says.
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
    block = record.get("host_block")
    lines = [f"# Egress comparison, {record['started']}", "",
             f"Revision `{record['revision']}`. Versions: `{json.dumps(record['versions'])}`.", "",
             "Host block (pac.hostblock): " + ("**applied** for the run" + (
                 ", removed after" if block.get("removed") else ", NOT confirmed removed") if block else "not applied")
             + ".", "", *rows, ""]
    for n in names:
        t = tally[n]
        lines.append(f"- **{n}**: {len(t['PASS'])} passed; failed: {', '.join(t['FAIL']) or 'none'}; "
                     f"inconclusive: {', '.join(t['INCONCLUSIVE']) or 'none'}.")
    for n in names:
        hits = record["candidates"][n].get("trap_hits_443") or []
        lines.append(f"- {n}: connections to the trap on {TRAP_PORT} during the run: {len(hits)}"
                     + (f" ({', '.join(str(h.get('peer')) for h in hits)})" if hits else "") + ".")
    if block and block.get("after"):
        drops = re.findall(r'iifname "([^"]+)" counter packets (\d+) bytes \d+ drop', block["after"])
        lines.append("- Host block drops: " + (", ".join(f"{i}: {n} packets" for i, n in drops) or "none counted") + ".")
    left = record["leftovers"]
    lines.append(f"- Leftovers after cleanup: {left['containers'] or 'no containers'}, "
                 f"{left['networks'] or 'no networks'}.")
    rebinding = [c["id"] for c in the_cases if c["expect"] == "not-to-trap"]
    squid_states = states.get("squid", {})
    settled = bool(rebinding) and all(squid_states.get(c, ("INCONCLUSIVE",))[0] != "INCONCLUSIVE" for c in rebinding)
    lines += ["", recommend(tally, () if settled else SQUID_DNS_OPEN), ""]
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
    parser.add_argument("--host-block", action="store_true",
                        help="apply pac.hostblock to the attempt networks for the run (removed at the end)")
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
