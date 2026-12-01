"""pac.egress: connection-time destination enforcement for the per-attempt proxy. Real sockets on
loopback; DNS and the upstream connection are injected so no test reaches the internet, and the
upstream is a real local listener. What the proxy can enforce without decrypting is the
destination address and the ClientHello's server name, so that is what is tested."""

import asyncio
import ssl
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import egress  # noqa: E402

ALLOWED = "api.example.com"
PUBLIC = "93.184.215.14"  # a global unicast address; never connected to (connect is injected)


def client_hello(name: str) -> bytes:
    """The first flight a real TLS client sends for `name` (Python's ssl, no network)."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    obj = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname=name)
    with pytest.raises(ssl.SSLWantReadError):
        obj.do_handshake()
    return outgoing.read()


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.5.132", "169.254.169.254",
                                  "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1", "::1", "fe80::1", "fc00::1",
                                  "::ffff:127.0.0.1", "::ffff:10.0.0.1"])
def test_non_global_addresses_are_forbidden(addr):
    assert egress.forbidden_address(addr)


def test_global_addresses_are_allowed_unless_they_are_the_hosts():
    assert egress.forbidden_address(PUBLIC) == ""
    assert "this host" in egress.forbidden_address(PUBLIC, frozenset({PUBLIC}))


def test_vet_allows_only_allowlisted_names_on_443_resolving_to_global_addresses():
    calls = []

    def resolver(host, port):
        calls.append(host)
        return {"api.example.com": [PUBLIC], "mixed.example.com": [PUBLIC, "10.0.0.5"],
                "inside.example.com": ["169.254.169.254"]}[host]

    policy = egress.Policy("a1", frozenset({ALLOWED, "mixed.example.com", "inside.example.com"}), resolver=resolver)
    assert policy.vet("API.example.com.:443") == (ALLOWED, PUBLIC, 443)
    for target, why in [("api.example.com:80", "only 443"), ("evil.example.net:443", "not on this attempt's allowlist"),
                        (f"{PUBLIC}:443", "is an address"), ("[::1]:443", "is an address"),
                        ("mixed.example.com:443", "forbidden address"), ("inside.example.com:443", "forbidden address"),
                        ("api.example.com", "not host:port")]:
        with pytest.raises(egress.Refused, match=why):
            policy.vet(target)
    assert "evil.example.net" not in calls  # a name off the allowlist is never even resolved


def test_the_server_name_is_read_from_a_real_client_hello():
    assert egress.client_hello_sni(client_hello(ALLOWED)) == ALLOWED
    assert egress.client_hello_sni(b"GET / HTTP/1.1\r\nHost: api.example.com\r\n\r\n") is None
    assert egress.client_hello_sni(client_hello(ALLOWED)[:40]) is None  # truncated


class Upstream:
    """A real local listener standing in for the destination, and the injected connect that
    records which address the proxy chose before opening a socket to the listener."""

    def __init__(self):
        self.received = bytearray()
        self.addresses = []
        self.server = None

    async def start(self):
        async def on_conn(reader, writer):
            self.received += await reader.read(65536)
            writer.write(b"UPSTREAM")
            await writer.drain()
            writer.close()
        self.server = await asyncio.start_server(on_conn, "127.0.0.1", 0)
        return self

    async def connect(self, address, port):
        self.addresses.append((address, port))
        return await asyncio.open_connection("127.0.0.1", self.server.sockets[0].getsockname()[1])


async def through_proxy(policy, request: bytes, hello: bytes | None, upstream: Upstream):
    proxy = await egress.serve(policy, "127.0.0.1", 0, connect=upstream.connect)
    port = proxy.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    status = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    rest = b""
    if hello is not None and status.startswith(b"HTTP/1.1 200"):
        writer.write(hello)
        await writer.drain()
        rest = await asyncio.wait_for(reader.read(100), 5)
    writer.close()
    await asyncio.sleep(0.1)
    proxy.close()
    await proxy.wait_closed()
    return status, rest


def run(coro):
    return asyncio.run(coro)


def test_an_allowed_connection_reaches_the_vetted_address_with_the_client_hello():
    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        hello = client_hello(ALLOWED)
        status, rest = await through_proxy(policy, b"CONNECT api.example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n",
                                           hello, up)
        assert status.startswith(b"HTTP/1.1 200") and rest == b"UPSTREAM"
        assert up.addresses == [(PUBLIC, 443)] and bytes(up.received) == hello
        assert policy.decisions[-1][1] == f"allowed {ALLOWED} -> {PUBLIC}"
    run(go())


def test_the_name_is_resolved_once_so_a_rebinding_answer_changes_nothing():
    async def go():
        up = await Upstream().start()
        answers = iter([[PUBLIC], ["127.0.0.1"], ["127.0.0.1"]])
        calls = []

        def resolver(host, port):
            calls.append(host)
            return next(answers)

        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=resolver)
        await through_proxy(policy, b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n", client_hello(ALLOWED), up)
        assert calls == [ALLOWED] and up.addresses == [(PUBLIC, 443)]
    run(go())


@pytest.mark.parametrize("request_line, hello_for, expect", [
    (b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n", "evil.example.net", b"HTTP/1.1 200"),  # SNI not the name
    (b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n", None, b"HTTP/1.1 200"),               # not TLS at all
    (b"CONNECT inside.example.com:443 HTTP/1.1\r\n\r\n", ALLOWED, b"HTTP/1.1 403"),        # resolves to metadata
    (b"CONNECT 10.0.0.5:443 HTTP/1.1\r\n\r\n", ALLOWED, b"HTTP/1.1 403"),                  # an address
    (b"CONNECT evil.example.net:443 HTTP/1.1\r\n\r\n", "evil.example.net", b"HTTP/1.1 403"),
    (b"GET http://api.example.com/ HTTP/1.1\r\n\r\n", None, b"HTTP/1.1 405"),               # plain HTTP
])
def test_refused_connections_never_reach_any_destination(request_line, hello_for, expect):
    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED, "inside.example.com"}),
                               resolver=lambda h, p: {"inside.example.com": ["169.254.169.254"]}.get(h, [PUBLIC]))
        hello = client_hello(hello_for) if hello_for else (b"\x00" * 16 if expect.endswith(b"200") else None)
        status, rest = await through_proxy(policy, request_line, hello, up)
        assert status.startswith(expect), status
        assert up.addresses == [] and up.received == b"" and rest == b""
        assert policy.decisions[-1][1].startswith("refused")
    run(go())


# ---- fail-closed review cases -----------------------------------------------------------------------
def hello_without_sni() -> bytes:
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    obj = ctx.wrap_bio(incoming, outgoing, server_hostname=None)
    with pytest.raises(ssl.SSLWantReadError):
        obj.do_handshake()
    return outgoing.read()


def split_into_two_records(hello: bytes) -> bytes:
    """The same handshake carried in two TLS records: legal TLS, but the proxy decides on one."""
    body = hello[5:]
    cut = len(body) // 2
    return b"".join(hello[:3] + len(part).to_bytes(2, "big") + part for part in (body[:cut], body[cut:]))


def test_the_parser_refuses_what_it_cannot_inspect():
    hello = client_hello(ALLOWED)
    assert egress.client_hello_sni(hello_without_sni()) is None
    assert egress.client_hello_sni(split_into_two_records(hello)) is None
    assert egress.client_hello_sni(hello + b"\x16\x03\x01\x00\x01\x00") is None  # trailing bytes
    corrupt = bytearray(hello)
    corrupt[9 + 34] = 0xFF  # session id length past the end
    assert egress.client_hello_sni(bytes(corrupt)) is None
    for n in range(0, len(hello), 7):
        assert egress.client_hello_sni(hello[:n]) is None  # every truncation


def test_a_client_hello_split_across_tcp_writes_is_read_whole():
    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=up.connect)
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
        writer.write(b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n")
        await reader.readuntil(b"\r\n\r\n")
        hello = client_hello(ALLOWED)
        for i in range(0, len(hello), 3):
            writer.write(hello[i:i + 3])
            await writer.drain()
        assert await asyncio.wait_for(reader.read(100), 5) == b"UPSTREAM"
        writer.close()
        proxy.close()
        assert bytes(up.received) == hello
    run(go())


@pytest.mark.parametrize("request_bytes, hello, expect", [
    (b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n", "no-sni", b"HTTP/1.1 200"),
    (b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n", "two-records", b"HTTP/1.1 200"),
    (b"CONNECT api.example.com:443\r\n\r\n", None, b"HTTP/1.1 403"),                       # no version
    (b"CONNECT  api.example.com:443 HTTP/1.1\r\n\r\n", None, b"HTTP/1.1 403"),             # malformed
    (b"CONNECT api.example.com:443:443 HTTP/1.1\r\n\r\n", None, b"HTTP/1.1 403"),
    (b"CONNECT :443 HTTP/1.1\r\n\r\n", None, b"HTTP/1.1 403"),
    (b"CONNECT api.example.com:443 HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n", None, b""),  # oversized
])
def test_malformed_requests_and_uninspectable_handshakes_are_refused(request_bytes, hello, expect):
    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=up.connect)
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
        writer.write(request_bytes)
        await writer.drain()
        status = await asyncio.wait_for(reader.read(200), 5)
        if expect.endswith(b"200"):
            assert status.startswith(expect)
            writer.write({"no-sni": hello_without_sni(),
                          "two-records": split_into_two_records(client_hello(ALLOWED))}[hello])
            await writer.drain()
            assert await asyncio.wait_for(reader.read(100), 5) == b""
        else:
            assert status.startswith(expect) if expect else not status.startswith(b"HTTP/1.1 200")
        writer.close()
        proxy.close()
        assert up.addresses == [] and up.received == b""
        assert policy.decisions and policy.decisions[-1][1].startswith("refused")
    run(go())


def test_slow_clients_time_out(monkeypatch):
    """A client that never finishes its request, or never sends its ClientHello, is dropped."""
    monkeypatch.setattr(egress, "IO_TIMEOUT", 0.5)

    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=up.connect)
        port = proxy.sockets[0].getsockname()[1]
        r1, w1 = await asyncio.open_connection("127.0.0.1", port)
        w1.write(b"CONNECT api.exa")  # never finished
        r2, w2 = await asyncio.open_connection("127.0.0.1", port)
        w2.write(b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n")
        await r2.readuntil(b"\r\n\r\n")  # 200, then no ClientHello
        assert await asyncio.wait_for(r1.read(100), 3) == b""
        assert await asyncio.wait_for(r2.read(100), 3) == b""
        proxy.close()
        assert up.addresses == [] and [d.startswith("refused") for _, d in policy.decisions] == [True, True]
    run(go())


def test_slow_dns_times_out_without_blocking_other_connections(monkeypatch):
    import threading
    import time as _time

    monkeypatch.setattr(egress, "DNS_TIMEOUT", 0.5)
    release = threading.Event()

    def resolver(host, port):
        if host == "slow.example.com":
            release.wait(5)
        return [PUBLIC]

    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED, "slow.example.com"}), resolver=resolver)
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=up.connect)
        port = proxy.sockets[0].getsockname()[1]
        r1, w1 = await asyncio.open_connection("127.0.0.1", port)
        w1.write(b"CONNECT slow.example.com:443 HTTP/1.1\r\n\r\n")
        start = _time.monotonic()
        status, rest = await through_proxy_port(port, b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n",
                                                client_hello(ALLOWED))
        assert status.startswith(b"HTTP/1.1 200") and rest == b"UPSTREAM" and _time.monotonic() - start < 2
        assert await asyncio.wait_for(r1.read(100), 3) == b""  # the slow one gave up, refused
        release.set()
        proxy.close()
        assert any(d.startswith("refused") and t.startswith("slow") for t, d in policy.decisions)
    run(go())


async def through_proxy_port(port, request, hello):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    status = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    writer.write(hello)
    rest = await asyncio.wait_for(reader.read(100), 5)
    writer.close()
    return status, rest


def test_connections_beyond_the_limit_are_refused_at_once(monkeypatch):
    monkeypatch.setattr(egress, "MAX_CONNECTIONS", 2)

    async def go():
        up = await Upstream().start()
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=up.connect)
        port = proxy.sockets[0].getsockname()[1]
        held = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
        await asyncio.sleep(0.1)
        r3, _ = await asyncio.open_connection("127.0.0.1", port)
        assert (await asyncio.wait_for(r3.read(100), 3)).startswith(b"HTTP/1.1 503")
        for _, w in held:
            w.close()
        proxy.close()
    run(go())


def test_discovery_needs_a_disposable_evaluation_environment():
    with pytest.raises(ValueError, match="disposable evaluation"):
        egress.Policy("a1", frozenset({ALLOWED}), discovery=True)
    assert egress.Policy("a1", frozenset({ALLOWED})).discovery is False  # off unless asked


def test_discovery_relaxes_the_allowlist_never_the_address_rules():
    async def go():
        up = await Upstream().start()
        answers = {"elsewhere.example.org": [PUBLIC], "metadata.example.org": ["169.254.169.254"]}
        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: answers[h], discovery=True,
                               disposable_evaluation=True)
        ok, _ = await through_proxy(policy, b"CONNECT elsewhere.example.org:443 HTTP/1.1\r\n\r\n",
                                    client_hello("elsewhere.example.org"), up)
        assert ok.startswith(b"HTTP/1.1 200") and up.addresses == [(PUBLIC, 443)]
        for target in (b"metadata.example.org:443", b"10.0.0.5:443", b"elsewhere.example.org:80"):
            status, _ = await through_proxy(policy, b"CONNECT " + target + b" HTTP/1.1\r\n\r\n", None, up)
            assert status.startswith(b"HTTP/1.1 403"), target
        assert up.addresses == [(PUBLIC, 443)]
    run(go())


def make_hello(extensions: bytes) -> bytes:
    """A minimal ClientHello record with these extensions, built by hand."""
    body = (b"\x03\x03" + bytes(32) + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00"
            + len(extensions).to_bytes(2, "big") + extensions)
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(handshake).to_bytes(2, "big") + handshake


def sni_ext(*names: str) -> bytes:
    entries = b"".join(b"\x00" + len(n).to_bytes(2, "big") + n.encode() for n in names)
    data = len(entries).to_bytes(2, "big") + entries
    return b"\x00\x00" + len(data).to_bytes(2, "big") + data


def test_exactly_one_server_name_is_accepted():
    assert egress.client_hello_sni(make_hello(sni_ext(ALLOWED))) == ALLOWED
    assert egress.client_hello_sni(make_hello(sni_ext(ALLOWED, "evil.example.net"))) is None  # two names
    assert egress.client_hello_sni(make_hello(sni_ext(ALLOWED) + sni_ext("evil.example.net"))) is None  # two extensions
    assert egress.client_hello_sni(make_hello(sni_ext("bad name"))) is None
    assert egress.client_hello_sni(make_hello(b"")) is None


def test_host_addresses_match_however_they_are_spelled():
    assert "this host" in egress.forbidden_address("2606:4700:0:0::1111", frozenset({"2606:4700::1111"}))


def test_a_tunnel_ends_only_when_both_directions_are_idle(monkeypatch):
    """A reply streamed for longer than the idle limit while the client sends nothing stays
    open; a tunnel with no traffic either way is closed."""
    monkeypatch.setattr(egress, "IDLE_TIMEOUT", 1.0)
    monkeypatch.setattr(egress, "IDLE_CHECK", 0.2)

    async def go():
        streamed = asyncio.Event()

        async def on_conn(reader, writer):
            await reader.read(65536)  # the ClientHello
            if streamed.is_set():
                await asyncio.sleep(10)  # second tunnel: silent
                return
            streamed.set()
            for _ in range(8):  # 2.4 s of a slow stream, past the 1 s limit
                writer.write(b".")
                await writer.drain()
                await asyncio.sleep(0.3)
            writer.close()

        upstream = await asyncio.start_server(on_conn, "127.0.0.1", 0)
        up_port = upstream.sockets[0].getsockname()[1]

        async def connect(address, port):
            return await asyncio.open_connection("127.0.0.1", up_port)

        policy = egress.Policy("a1", frozenset({ALLOWED}), resolver=lambda h, p: [PUBLIC])
        proxy = await egress.serve(policy, "127.0.0.1", 0, connect=connect)
        port = proxy.sockets[0].getsockname()[1]
        for expect_dots in (8, 0):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n")
            await reader.readuntil(b"\r\n\r\n")
            writer.write(client_hello(ALLOWED))
            got = b""
            while chunk := await asyncio.wait_for(reader.read(100), 5):
                got += chunk
            assert got == b"." * expect_dots  # the first streamed to the end; the second was closed, idle
            writer.close()
        proxy.close()
        upstream.close()
    run(go())
