"""The attempt side of the egress comparison: runs in a client container on the attempt's
internal network and reports, for each case, what happened. It judges nothing; compare.py
holds the expectations. Standard library only (the client image has python3 and nothing else).

    python3 -I probe.py --proxy 10.231.1.2:3128 < cases.json > results.json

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
           CONNECT with 200 and then its own TLS, to show an error page).
  get      a plain-HTTP proxy request (GET http://target/): the proxy's status.
  direct   a TCP connection to target with no proxy: connected | refused (a reset: something
           answered) | unreachable | timeout | no-name.
  dns      the container's own resolution of `name`: the addresses, or the error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import ssl
import sys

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
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        head = _read_head(sock)
        out["status"] = _status(head)
        extra = head.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in head else b""
        out["proxy_reply"] = head.split(b"\r\n", 1)[0].decode("latin-1")[:120]
        if out["status"] != 200:
            out["after"] = "refused"
            return out
        payload = case.get("payload", "hello")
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


def run_case(proxy: tuple[str, int], case: dict) -> dict:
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
    return {"id": case["id"], **out}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--proxy", required=True, help="address:port of this attempt's proxy")
    args = parser.parse_args(argv)
    cases = json.load(sys.stdin)
    proxy = _addr(args.proxy)
    json.dump([run_case(proxy, case) for case in cases], sys.stdout, indent=1)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
