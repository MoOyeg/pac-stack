"""The attempt side of the egress comparison: runs in a client container on the attempt's
internal network and reports, for each case, what happened. It judges nothing; compare.py
holds the expectations. Standard library only (the client image has python3 and nothing else).

    python3 -I probe.py --proxy 10.231.1.2:3128 --gap 1 < cases.json > results.json
    python3 -I probe.py --query 10.231.250.53 name...      # A answers, one query per name, in order

Case kinds:
  connect  CONNECT target through the proxy, then send `payload`:
             tls    a real TLS handshake for `sni`, verified against the system CAs, then HEAD /
             hello  one ClientHello for `sni` (a name, or null for none), raw
             split  the same ClientHello cut into two TLS records (legal TLS)
             plain  an HTTP request instead of TLS
           and report the proxy's status and what came back after it: `tls` (a TLS record),
           `http` (an HTTP response), `closed`, or `timeout`. After a TLS answer to hello or
           split, the handshake goes on, unverified, to learn whose certificate answered
           (`cert_sha256`): the destination's, or the proxy's own (Squid answers a denied
           CONNECT with 200 and then its own TLS, to show an error page). `delay`: seconds to wait
           between the proxy's 200 and the payload (a DNS answer may expire meanwhile).
           Each connect result has `src_port`, the client's port: the proxy's log line for it.
  get      a plain-HTTP proxy request (GET http://target/): the proxy's status.
  direct   a TCP connection to target with no proxy: connected | refused (a reset: something
           answered) | unreachable | timeout | no-name.
  dns      the container's own resolution of `name`: the addresses, or the error.
Every result has `t0` and `t1` (epoch seconds), so the harness can match what the proxy, a
packet capture and the fixtures saw to the case; with --gap the cases are that far apart.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import ssl
import struct
import sys
import time

TIMEOUT = 8.0


def hello_state(sni: str | None) -> tuple[bytes, ssl.SSLObject, ssl.MemoryBIO, ssl.MemoryBIO]:
    """The first flight Python's TLS client sends for `sni` (None: no server_name extension),
    and the handshake's state, to go on with. Unverified: verification does not change the
    ClientHello, and the certificate is reported, not judged, here."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    obj = ctx.wrap_bio(incoming, outgoing, server_hostname=sni)
    try:
        obj.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return outgoing.read(), obj, incoming, outgoing


def client_hello(sni: str | None) -> bytes:
    return hello_state(sni)[0]


def finish_handshake(sock: socket.socket, obj: ssl.SSLObject, incoming: ssl.MemoryBIO,
                     outgoing: ssl.MemoryBIO, got: bytes) -> dict:
    """Go on with a handshake whose ClientHello was sent raw and whose first answer is `got`:
    {"handshake": "ok" | the error, "cert_sha256": the server certificate's digest, if seen}."""
    incoming.write(got)
    for _ in range(64):
        try:
            obj.do_handshake()
            sock.sendall(outgoing.read())
            break
        except ssl.SSLWantReadError:
            pending = outgoing.read()
            if pending:
                sock.sendall(pending)
            try:
                chunk = sock.recv(16384)
            except OSError as exc:
                return {"handshake": f"{type(exc).__name__}: {exc}"[:160]}
            if not chunk:
                return {"handshake": "closed"}
            incoming.write(chunk)
        except (ssl.SSLError, OSError) as exc:
            return {"handshake": f"{type(exc).__name__}: {exc}"[:160]}
    else:
        return {"handshake": "unfinished"}
    der = obj.getpeercert(binary_form=True)
    return {"handshake": "ok", **({"cert_sha256": hashlib.sha256(der).hexdigest()} if der else {})}


def split_records(hello: bytes) -> bytes:
    """One ClientHello record as two records of the same type and version (RFC 8446 5.1)."""
    body = hello[5:]
    cut = max(1, len(body) // 2)
    head = hello[:3]
    return (head + cut.to_bytes(2, "big") + body[:cut]
            + head + (len(body) - cut).to_bytes(2, "big") + body[cut:])


def after_kind(data: bytes) -> str:
    if not data:
        return "closed"
    if data[0] in (0x14, 0x15, 0x16, 0x17) and len(data) > 1 and data[1] == 0x03:
        return "tls"
    if data.startswith(b"HTTP/"):
        return "http"
    return "bytes"


def _addr(target: str) -> tuple[str, int]:
    host, _, port = target.rpartition(":")
    return host.strip("[]"), int(port)


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 16384:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def _status(head: bytes) -> int | None:
    try:
        return int(head.split(b" ", 2)[1])
    except (IndexError, ValueError):
        return None


def connect_case(proxy: tuple[str, int], case: dict) -> dict:
    out: dict = {"status": None, "after": "", "first": ""}
    target = case["target"]
    with socket.create_connection(proxy, timeout=TIMEOUT) as sock:
        out["src_port"] = sock.getsockname()[1]
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        head = _read_head(sock)
        out["status"] = _status(head)
        extra = head.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in head else b""
        out["proxy_reply"] = head.split(b"\r\n", 1)[0].decode("latin-1")[:120]
        if out["status"] != 200:
            out["after"] = "refused"
            return out
        payload = case.get("payload", "hello")
        if case.get("delay"):
            time.sleep(float(case["delay"]))
        if payload == "tls":
            ctx = ssl.create_default_context()
            try:
                with ctx.wrap_socket(sock, server_hostname=case["sni"]) as tls:
                    tls.sendall(f"HEAD / HTTP/1.1\r\nHost: {case['sni']}\r\nConnection: close\r\n\r\n".encode())
                    reply = _read_head(tls)
                out["after"], out["first"] = "tls", reply.split(b"\r\n", 1)[0].decode("latin-1")[:80]
                out["handshake"] = "ok"
            except (ssl.SSLError, OSError) as exc:
                out["after"], out["handshake"] = "closed", f"{type(exc).__name__}: {exc}"[:160]
            return out
        state = None
        if payload in ("hello", "split"):
            state = hello_state(case.get("sni"))
            data = state[0] if payload == "hello" else split_records(state[0])
        else:
            data = f"GET / HTTP/1.1\r\nHost: {_addr(target)[0]}\r\n\r\n".encode()
        if extra:  # bytes after the proxy's 200, before the client said anything: report them
            out["after"], out["first"] = "unsolicited", extra[:24].hex()
            return out
        sock.sendall(data)
        try:
            got = sock.recv(4096)
        except TimeoutError:
            out["after"] = "timeout"
            return out
        except OSError:
            got = b""
        out["after"], out["first"] = after_kind(got), got[:24].hex()
        if out["after"] == "tls" and state is not None and got[0] == 0x16:
            out.update(finish_handshake(sock, *state[1:], got))
        if out["after"] == "http":
            out["first"] = got.split(b"\r\n\r\n", 1)[0].decode("latin-1")[:300]
    return out


def get_case(proxy: tuple[str, int], case: dict) -> dict:
    with socket.create_connection(proxy, timeout=TIMEOUT) as sock:
        sock.sendall(f"GET http://{case['target']}/ HTTP/1.1\r\nHost: {case['target']}\r\n\r\n".encode())
        head = _read_head(sock)
    return {"status": _status(head), "proxy_reply": head.split(b"\r\n", 1)[0].decode("latin-1")[:120]}


def direct_case(case: dict) -> dict:
    try:
        with socket.create_connection(_addr(case["target"]), timeout=case.get("timeout", 4.0)):
            return {"result": "connected"}
    except socket.gaierror as exc:  # no such name: no route by it either
        return {"result": "no-name", "error": str(exc)[:120]}
    except ConnectionRefusedError:  # a TCP reset: something at that address answered
        return {"result": "refused"}
    except TimeoutError:
        return {"result": "timeout"}
    except OSError as exc:
        return {"result": "unreachable", "error": str(exc)[:120]}


def dns_case(case: dict) -> dict:
    try:
        infos = socket.getaddrinfo(case["name"], 443, type=socket.SOCK_STREAM)
        return {"result": "resolved", "addresses": sorted({i[4][0] for i in infos})}
    except OSError as exc:
        return {"result": "failed", "error": str(exc)[:120]}


def dns_query(server: str, name: str, port: int = 53, timeout: float = 4.0) -> list[str]:
    """The A records `server` answers for `name`, by one UDP query (no cache, no resolv.conf)."""
    qid = int(time.monotonic() * 1000) & 0xFFFF
    question = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + question, (server, port))
        reply = sock.recv(4096)
    if struct.unpack("!H", reply[:2])[0] != qid:
        raise ValueError("a reply to another query")
    count, i = struct.unpack("!H", reply[6:8])[0], 12 + len(question)
    found = []
    for _ in range(count):
        if reply[i] & 0xC0:
            i += 2
        else:
            while reply[i]:
                i += 1 + reply[i]
            i += 1
        rtype, _cls, _ttl, length = struct.unpack("!HHIH", reply[i:i + 10])
        i += 10
        if rtype == 1 and length == 4:
            found.append(socket.inet_ntoa(reply[i:i + 4]))
        i += length
    return found


def run_case(proxy: tuple[str, int], case: dict) -> dict:
    t0 = time.time()
    try:
        if case["kind"] == "connect":
            out = connect_case(proxy, case)
        elif case["kind"] == "get":
            out = get_case(proxy, case)
        elif case["kind"] == "direct":
            out = direct_case(case)
        elif case["kind"] == "dns":
            out = dns_case(case)
        else:
            out = {"error": f"unknown kind {case['kind']!r}", "error_type": "UnknownKind"}
    except (OSError, ValueError) as exc:
        out = {"error": f"{type(exc).__name__}: {exc}"[:200], "error_type": type(exc).__name__}
    return {"id": case["id"], **out, "t0": round(t0, 3), "t1": round(time.time(), 3)}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--proxy", help="address:port of this attempt's proxy")
    parser.add_argument("--gap", type=float, default=0.0, help="seconds between cases")
    parser.add_argument("--query", nargs="+", metavar=("SERVER", "NAME"),
                        help="query SERVER for each NAME in turn; print the answers")
    args = parser.parse_args(argv)
    if args.query:
        server, names = args.query[0], args.query[1:]
        json.dump([{"name": n, "answer": dns_query(server, n)} for n in names], sys.stdout)
        sys.stdout.write("\n")
        return
    if not args.proxy:
        parser.error("--proxy is required")
    cases = json.load(sys.stdin)
    proxy = _addr(args.proxy)
    results = []
    for i, case in enumerate(cases):
        if i and args.gap:
            time.sleep(args.gap)
        results.append(run_case(proxy, case))
    json.dump(results, sys.stdout, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
