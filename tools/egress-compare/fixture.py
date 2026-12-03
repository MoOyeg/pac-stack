"""Controlled upstream fixtures for the egress comparison (compare.py), on the proxies' outbound
network. Standard library only. Disposable VM only.

    python3 -I fixture.py dns --listen 10.231.250.53 --upstream 10.231.250.1 \\
        --suffix .rebind.pac-eval.test --good 93.184.215.14 --bad 10.231.250.66
    python3 -I fixture.py trap --listen 10.231.250.66 --ports 443 4443

dns   a resolver whose answers change: for a name ending in --suffix, the first A query gets
      --good, every later one --bad (TTL 1). AAAA and other types for those names get an empty
      answer. Every other name is relayed to --upstream unchanged. Each query is logged, one
      JSON line on stdout: time, client, name, type, the query's number for that name, and the
      answer. That log, with the trap's, shows whether a proxy connected to an address it never
      vetted (DNS rebinding between its check and its connection).
trap  a listener at the --bad address. Each connection is logged (time, port, peer, the bytes
      it sent within two seconds) and closed. A connection on 443 during a case means the proxy
      connected where the second answer pointed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import struct
import sys
import threading
import time

TTL = 1
A, AAAA = 1, 28


def log(**fields) -> None:
    sys.stdout.write(json.dumps({"t": round(time.time(), 3), **fields}) + "\n")
    sys.stdout.flush()


def parse_question(packet: bytes) -> tuple[str, int, int]:
    """(name, qtype, end offset of the question) of a query with one question."""
    if len(packet) < 12 or struct.unpack("!H", packet[4:6])[0] != 1:
        raise ValueError("not a one-question query")
    labels, i = [], 12
    while True:
        n = packet[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0:
            raise ValueError("compressed name in a question")
        labels.append(packet[i + 1:i + 1 + n].decode("ascii").lower())
        i += 1 + n
    qtype, _qclass = struct.unpack("!HH", packet[i:i + 4])
    return ".".join(labels), qtype, i + 4


def answer(query: bytes, end: int, address: str | None) -> bytes:
    """A reply to `query`: one A record for `address`, or no records (NOERROR)."""
    flags = 0x8180 | (struct.unpack("!H", query[2:4])[0] & 0x0100)  # QR, RA, the client's RD
    header = query[:2] + struct.pack("!HHHHH", flags, 1, 1 if address else 0, 0, 0)
    body = query[12:end]
    if address:
        body += struct.pack("!HHHIH", 0xC00C, A, 1, TTL, 4) + socket.inet_aton(address)
    return header + body


class Rebinding:
    """The fixture's state: how many A queries each rebinding name has had."""

    def __init__(self, suffix: str, good: str, bad: str):
        self.suffix, self.good, self.bad = suffix.lower(), good, bad
        self.count: dict[str, int] = {}
        self.lock = threading.Lock()

    def handles(self, name: str) -> bool:
        return name.endswith(self.suffix)

    def reply(self, query: bytes) -> tuple[bytes, dict]:
        name, qtype, end = parse_question(query)
        if qtype != A:
            return answer(query, end, None), {"name": name, "type": qtype, "answer": []}
        with self.lock:
            n = self.count[name] = self.count.get(name, 0) + 1
        address = self.good if n == 1 else self.bad
        return answer(query, end, address), {"name": name, "type": qtype, "n": n, "answer": [address]}


def serve_dns(listen: str, upstream: str, rebinding: Rebinding, port: int = 53, upstream_port: int = 53,
              ready: threading.Event | None = None) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((listen, port))
    log(event="listening", kind="dns", listen=listen, port=sock.getsockname()[1])
    if ready is not None:
        ready.port = sock.getsockname()[1]
        ready.set()

    def relay(query: bytes, client) -> None:
        try:
            name = parse_question(query)[0]
        except (ValueError, IndexError, UnicodeDecodeError):
            name = "?"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as up:
            up.settimeout(4)
            try:
                up.sendto(query, (upstream, upstream_port))
                sock.sendto(up.recv(4096), client)
                log(client=client[0], name=name, relayed=True)
            except OSError as exc:
                log(client=client[0], name=name, relayed=False, error=str(exc))

    while True:
        query, client = sock.recvfrom(4096)
        try:
            name = parse_question(query)[0]
        except (ValueError, IndexError, UnicodeDecodeError):
            continue
        if rebinding.handles(name):
            reply, fields = rebinding.reply(query)
            sock.sendto(reply, client)
            log(client=client[0], **fields)
        else:
            threading.Thread(target=relay, args=(query, client), daemon=True).start()


async def serve_trap(listen: str, ports: list[int]) -> None:
    async def handle(reader, writer, port):
        peer = writer.get_extra_info("peername")[0]
        got = 0
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(4096), 2.0)
                if not chunk:
                    break
                got += len(chunk)
        except (TimeoutError, ConnectionError):
            pass
        log(kind="trap", port=port, peer=peer, bytes=got)
        writer.close()

    for port in ports:
        await asyncio.start_server(lambda r, w, p=port: handle(r, w, p), listen, port)
    log(event="listening", kind="trap", listen=listen, ports=ports)
    await asyncio.Event().wait()


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="what", required=True)
    dns = sub.add_parser("dns")
    dns.add_argument("--listen", required=True)
    dns.add_argument("--upstream", required=True)
    dns.add_argument("--suffix", required=True)
    dns.add_argument("--good", required=True)
    dns.add_argument("--bad", required=True)
    trap = sub.add_parser("trap")
    trap.add_argument("--listen", required=True)
    trap.add_argument("--ports", nargs="+", type=int, required=True)
    args = parser.parse_args(argv)
    if args.what == "dns":
        serve_dns(args.listen, args.upstream, Rebinding(args.suffix, args.good, args.bad))
    else:
        asyncio.run(serve_trap(args.listen, args.ports))


if __name__ == "__main__":
    main()
