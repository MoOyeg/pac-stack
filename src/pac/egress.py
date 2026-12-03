"""egress: the per-attempt HTTPS CONNECT proxy's destination enforcement.

EXPERIMENTAL, and off: no PAC worker, unit or deployment uses this module. It states the
egress requirements in code and tests, while Squid is evaluated against the same tests on a
disposable VM (docs/phase2-runtime-evaluation.md); it is kept only for a requirement Squid fails.

One proxy serves one attempt (docs/phase2-runtime-evaluation.md, network policy): it is the
attempt's only way out. For each `CONNECT host:443` it decides at connection time:

  1. the host is a name on the attempt CLI's allowlist (exact, case-insensitive); IP literals,
     other ports and other methods are refused;
  2. the name is resolved once, by the proxy; every address it resolves to must be a global
     unicast address and none of the host's own (loopback, private, link-local -- the cloud
     metadata address included --, CGNAT, ULA, multicast, reserved and IPv4-mapped forms of
     them are refused). One bad address refuses the whole name;
  3. the proxy connects to the address it vetted, never resolving again, so a later DNS answer
     (rebinding) cannot change where the connection goes;
  4. the client's first bytes must be a TLS ClientHello whose SNI is that same name; otherwise
     the connection is closed before anything reaches the destination.

What this enforces without decrypting, and only this: the TCP destination is an address the
allowlisted name resolved to at connection time, and the TLS handshake asks for that name.
It does not see, and so cannot restrict: the HTTP Host header, paths, methods or bodies inside
TLS; which account a request authenticates as; a name fronted by a shared CDN or front end at
the same address (domain fronting); the real server name when Encrypted Client Hello is used
(only the outer, public SNI is checked). The allowed provider remains a channel for whatever
the attempt sends it. Whether each CLI honours HTTPS_PROXY for all of its traffic, login and
token refresh included, is unverified.

Fails closed: a missing or unparsable server name, a ClientHello split across TLS records, a
malformed or oversized request, a slow client, a slow or failing DNS answer and a full
connection table all refuse the connection.

Discovery mode (finding a CLI's real endpoints) relaxes the name allowlist and the server-name
match; ports, IP literals and forbidden addresses are refused in every mode. Relaxing the
allowlist lets a readable login token travel to any public name, so discovery is only for a
disposable evaluation environment holding dummy or disposable credentials: a Policy refuses
discovery=True unless it is also told disposable_evaluation=True, and nothing in PAC sets either.

Whether to keep this or use an existing proxy (Squid peek-and-splice is the first candidate)
is open: docs/phase2-runtime-evaluation.md. tests/pac/test_pac_egress.py states the
requirements either must meet.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import logging
import socket
import time
from dataclasses import dataclass, field

log = logging.getLogger("pac.egress")

PORT = 443
HEADER_LIMIT = 8192  # bytes of CONNECT request read; more is refused
HELLO_LIMIT = 16384  # a ClientHello record larger than this is refused
IO_TIMEOUT = 15.0  # seconds for the request, and again for the ClientHello
DNS_TIMEOUT = 5.0  # seconds for the proxy's own resolution
CONNECT_TIMEOUT = 15.0  # seconds to open the upstream connection
IDLE_TIMEOUT = 900.0  # seconds a tunnel may carry nothing in either direction (streamed replies pause)
MAX_CONNECTIONS = 64  # open connections per proxy (per attempt); more are refused at once
DNS_THREADS = 4  # resolutions at once per proxy; a lookup that times out keeps its thread, so this bounds them


class Refused(Exception):
    """A destination the policy does not allow; the reason is logged and told to the client."""


def _canonical(addr: str):
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def forbidden_address(addr: str, host_addresses: frozenset[str] = frozenset()) -> str:
    """Why this resolved address may not be connected to, or "" when it may. Compared as
    addresses, not spellings: 2606:4700:0:0::1111 is 2606:4700::1111."""
    ip = _canonical(addr)
    if ip in {_canonical(a) for a in host_addresses}:
        return f"{ip} is an address of this host"
    if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_multicast or ip.is_reserved \
            or ip.is_unspecified or not ip.is_global:
        return f"{ip} is not a global unicast address"
    return ""


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


@dataclass
class Policy:
    """One attempt's egress: the names its CLI may reach on port 443."""
    attempt: str
    allow: frozenset[str]
    host_addresses: frozenset[str] = frozenset()
    resolver: object = None  # (host, port) -> [address]; default: getaddrinfo
    # Discovery: names off the allowlist and server-name mismatches are logged, not refused. Only
    # with disposable_evaluation (a throwaway environment, dummy or disposable credentials).
    discovery: bool = False
    disposable_evaluation: bool = False
    decisions: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.discovery and not self.disposable_evaluation:
            raise ValueError("egress discovery relaxes the allowlist: only in a disposable evaluation "
                             "environment with dummy credentials (disposable_evaluation=True)")

    def resolve(self, host: str, port: int) -> list[str]:
        if self.resolver is not None:
            return list(self.resolver(host, port))
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(info[4][0] for info in infos))

    def vet(self, target: str) -> tuple[str, str, int]:
        """(host, address, port) to connect to for a CONNECT target, or Refused. Blocking (it
        resolves): handle() runs it off the event loop, with a deadline."""
        host, sep, port_text = target.rpartition(":")
        if not sep or not port_text.isdigit() or not host or len(target) > 300:
            raise Refused(f"not host:port: {target[:80]!r}")
        host, port = host.lower().rstrip("."), int(port_text)
        if port != PORT:
            raise Refused(f"port {port}: only {PORT}")
        if _is_ip_literal(host):
            raise Refused(f"{host} is an address, not an allowed name")
        if host not in self.allow:
            if not self.discovery:
                raise Refused(f"{host} is not on this attempt's allowlist")
            log.warning("attempt %s: %s is not on the allowlist (discovery: allowed)", self.attempt, host)
        try:
            addresses = self.resolve(host, port)
        except OSError as exc:
            raise Refused(f"{host} does not resolve: {exc}") from None
        if not addresses:
            raise Refused(f"{host} resolves to nothing")
        bad = [why for why in (forbidden_address(a, self.host_addresses) for a in addresses) if why]
        if bad:  # in every mode
            raise Refused(f"{host} resolves to a forbidden address: {'; '.join(bad)}")
        return host, addresses[0], port


def client_hello_sni(data: bytes) -> str | None:
    """The server name in a TLS ClientHello, lowercased; None unless `data` is exactly one TLS
    handshake record holding one whole ClientHello that names a host. Every length is checked
    against what contains it; anything else -- truncated, fragmented across records, no
    server_name extension -- is None, which the proxy refuses."""
    if len(data) < 9 or data[0] != 0x16 or data[1] != 0x03:
        return None
    record_len = int.from_bytes(data[3:5], "big")
    body = data[5:]
    if len(body) != record_len or body[0] != 0x01:
        return None
    hs_len = int.from_bytes(body[1:4], "big")
    if hs_len + 4 != record_len:  # the ClientHello continues in another record, or trails junk
        return None
    hello, pos = body[4:], 34  # client version, random

    def take(n: int) -> bytes:
        nonlocal pos
        if pos + n > len(hello):
            raise ValueError
        out = hello[pos:pos + n]
        pos += n
        return out

    found = None
    try:
        take(take(1)[0])  # session id
        take(int.from_bytes(take(2), "big"))  # cipher suites
        take(take(1)[0])  # compression methods
        extensions = take(int.from_bytes(take(2), "big"))
        if pos != len(hello):
            return None
        i = 0
        while i + 4 <= len(extensions):
            ext_type, ext_len = int.from_bytes(extensions[i:i + 2], "big"), int.from_bytes(extensions[i + 2:i + 4], "big")
            ext = extensions[i + 4:i + 4 + ext_len]
            if len(ext) != ext_len:
                return None
            if ext_type == 0:  # server_name: list length, then exactly one (type 0, length, name)
                if found is not None or len(ext) < 5 or int.from_bytes(ext[0:2], "big") != len(ext) - 2 \
                        or ext[2] != 0:
                    return None  # a second server_name extension, or a malformed one
                name_len = int.from_bytes(ext[3:5], "big")
                if name_len == 0 or 5 + name_len != len(ext):
                    return None  # empty, or more than one name in the list
                name = ext[5:5 + name_len].decode("ascii")
                if not all(c.isalnum() or c in "-." for c in name):
                    return None
                found = name.lower().rstrip(".")
            i += 4 + ext_len
        if i != len(extensions):
            return None
    except (ValueError, UnicodeDecodeError):
        return None
    return found


async def _read_hello(reader: asyncio.StreamReader) -> bytes:
    """One TLS record, however the client's TCP writes split it; at most HELLO_LIMIT bytes."""
    head = await reader.readexactly(5)
    length = int.from_bytes(head[3:5], "big")
    if head[0] != 0x16 or length > HELLO_LIMIT:
        return head
    return head + await reader.readexactly(length)


IDLE_CHECK = 5.0  # seconds between idle checks while a direction waits


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, last: list) -> None:
    """Copy until EOF, then half-close (the other direction may still be answering). `last` is
    the tunnel's last activity, shared by both directions: the tunnel ends when neither has
    carried anything for IDLE_TIMEOUT, not when one direction is merely quiet (a long streamed
    reply with nothing sent the other way stays open)."""
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(65536), min(IDLE_CHECK, IDLE_TIMEOUT))
            except TimeoutError:
                if time.monotonic() - last[0] >= IDLE_TIMEOUT:
                    raise
                continue
            if not chunk:
                break
            last[0] = time.monotonic()
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(Exception):
            writer.close()


class Proxy:
    """One attempt's proxy: its policy and its open connections, at most MAX_CONNECTIONS."""

    def __init__(self, policy: Policy, connect=asyncio.open_connection):
        self.policy, self.connect, self.open = policy, connect, 0
        self.dns = concurrent.futures.ThreadPoolExecutor(DNS_THREADS, thread_name_prefix="egress-dns")

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.open >= MAX_CONNECTIONS:
            self.policy.decisions.append(("", "refused: too many connections"))
            log.warning("attempt %s: refused a connection, %d already open", self.policy.attempt, self.open)
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n")
            with contextlib.suppress(Exception):
                writer.close()
            return
        self.open += 1
        try:
            await handle(self.policy, reader, writer, self.connect, self.dns)
        finally:
            self.open -= 1


async def handle(policy: Policy, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 connect=asyncio.open_connection, dns=None) -> None:
    """One client connection. connect(address, port) opens the upstream (tests replace it)."""
    started, target, decision, established = time.monotonic(), "", "refused", False
    up_writer = None
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IO_TIMEOUT)
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            raise Refused(f"malformed request line {line[:80]!r}")
        method, target = parts[0], parts[1]
        if method != "CONNECT":
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
            raise Refused(f"method {method[:20]}: only CONNECT")
        loop = asyncio.get_running_loop()
        host, address, port = await asyncio.wait_for(loop.run_in_executor(dns, policy.vet, target), DNS_TIMEOUT)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        established = True  # from here the client speaks TLS: a refusal just closes
        hello = await asyncio.wait_for(_read_hello(reader), IO_TIMEOUT)
        sni = client_hello_sni(hello)
        if sni != host:
            if sni is None or not policy.discovery:
                raise Refused(f"TLS server name {sni!r} is not {host}")
            log.warning("attempt %s: server name %s for %s (discovery: allowed)", policy.attempt, sni, host)
        up_reader, up_writer = await asyncio.wait_for(connect(address, port), CONNECT_TIMEOUT)
        up_writer.write(hello)
        decision = f"allowed {host} -> {address}"
        last = [time.monotonic()]
        await asyncio.gather(_pipe(reader, up_writer, last), _pipe(up_reader, writer, last))
    except Refused as exc:
        decision = f"refused: {exc}"
        if not established and not writer.is_closing():
            with contextlib.suppress(Exception):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, TimeoutError, ConnectionError,
            OSError) as exc:
        decision = f"refused: {type(exc).__name__}"
    finally:
        policy.decisions.append((target, decision))
        log.info("attempt %s: CONNECT %s: %s (%.1fs)", policy.attempt, target[:80] or "?", decision,
                 time.monotonic() - started)
        for w in (writer, up_writer):
            if w is not None:
                with contextlib.suppress(Exception):
                    w.close()


async def serve(policy: Policy, host: str, port: int, connect=asyncio.open_connection) -> asyncio.Server:
    proxy = Proxy(policy, connect)
    return await asyncio.start_server(proxy.handle, host, port, limit=HEADER_LIMIT)


def main(argv=None) -> None:
    """`python -m pac.egress`: one attempt's proxy in a container of its own, for the Squid
    comparison on the disposable VM (tools/egress-compare). Not used by any PAC unit."""
    import argparse

    parser = argparse.ArgumentParser(prog="pac.egress", description=__doc__.split("\n\n")[0])
    parser.add_argument("--listen", required=True, help="address:port, the attempt network's side only")
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--allow", action="append", default=[], help="an allowed name (repeat)")
    parser.add_argument("--host-address", action="append", default=[], help="an address of this host (repeat)")
    args = parser.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    policy = Policy(args.attempt, frozenset(n.lower().rstrip(".") for n in args.allow),
                    host_addresses=frozenset(args.host_address))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    async def run() -> None:
        server = await serve(policy, host.strip("[]"), int(port))
        log.info("attempt %s: listening on %s, allow %s", policy.attempt, args.listen, sorted(policy.allow))
        async with server:
            await server.serve_forever()

    asyncio.run(run())


if __name__ == "__main__":
    main()
