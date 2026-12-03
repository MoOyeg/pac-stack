"""The egress comparison harness (tools/egress-compare): its probe and its verdicts, run against
a real pac.egress on loopback (DNS and the upstream injected, no internet), and the Squid
candidate's configuration. This tests the harness, not Squid: Squid runs only on the
disposable VM (docs/vm-validation.md, stages 2.4-2.5)."""

import asyncio
import importlib.util
import socket
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pac import egress


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = load("tools/egress-compare/probe.py", "egress_probe")
compare = load("tools/egress-compare/compare.py", "egress_compare")
ALLOWED, SECOND, PUBLIC = "example.com", "example.org", "93.184.215.14"


@pytest.fixture
def proxy():
    """pac.egress on loopback with the harness's allowlist. The allowed names "resolve" to a
    public address, the controlled ones to forbidden ones, the mixed name to both; connect()
    reaches a local listener that answers like a TLS server, so a forwarded handshake is visible."""
    names = compare.allowlist(ALLOWED, SECOND)
    table = {ALLOWED: [PUBLIC], SECOND: [PUBLIC], **{compare.controlled(n): [a or "192.0.2.10"]
                                                    for n, a in compare.CONTROLLED.items()}}
    table[compare.controlled("mixed")] = [PUBLIC, compare.MIXED_BAD]
    policy = egress.Policy("eval", frozenset(names), resolver=lambda host, port: table[host])
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    state = {}

    async def upstream(reader, writer):
        await reader.read(65536)
        writer.write(b"\x16\x03\x03\x00\x02hi")  # a TLS record: the destination answered
        await writer.drain()
        writer.close()

    async def start():
        up = await asyncio.start_server(upstream, "127.0.0.1", 0)
        up_port = up.sockets[0].getsockname()[1]
        server = await egress.serve(policy, "127.0.0.1", 0,
                                    connect=lambda addr, port: asyncio.open_connection("127.0.0.1", up_port))
        state["port"] = server.sockets[0].getsockname()[1]
        ready.set()

    thread = threading.Thread(target=lambda: (loop.run_until_complete(start()), loop.run_forever()), daemon=True)
    thread.start()
    ready.wait(10)
    yield ("127.0.0.1", state["port"]), policy
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def the_cases():
    return compare.cases(ALLOWED, SECOND, PUBLIC, "192.0.2.10")


def loopback(case):
    """C1 and C2 verify the destination's certificate against the system CAs on the VM; the
    loopback upstream has none, so here they show only that the destination's TLS came back."""
    return {**case, "payload": "hello"} if case["id"] in ("C1-forwarding-visible", "C2-second-name-forwarded") else case


def test_the_probe_controls_and_verdicts_against_pac_egress(proxy):
    """Every proxy-side case whose controls can run on loopback passes against pac.egress, with
    its controls passing first: the forwarded handshake was visible, so the refusals mean something."""
    address, policy = proxy
    local = {"C1-forwarding-visible", "C2-second-name-forwarded", "C5-mixed-name-has-both"}
    runnable = [loopback(c) for c in the_cases() if c["kind"] in ("connect", "get") and c["id"] != "R1-allowed"
                and set(c["needs"]) <= local]
    results = [probe.run_case(address, c) for c in runnable]
    # C5 runs inside the proxy's container on the VM; here, what the injected resolver returns.
    results.append({"id": "C5-mixed-name-has-both", "addresses": [PUBLIC, compare.MIXED_BAD]})
    states = compare.verdicts([loopback(c) for c in the_cases() if c["id"] in {c["id"] for c in runnable} | local],
                              results)
    assert {cid for cid in states} >= local | {"R6-mixed", "R7-sni-other-allowed", "R8-no-sni", "R10-split-hello"}
    for cid, (state, seen) in states.items():
        assert state == "PASS", (cid, seen)
    decisions = [d for _, d in policy.decisions]
    assert any("not on this attempt's allowlist" in d for d in decisions)
    assert any("forbidden address" in d and compare.MIXED_BAD in d for d in decisions)  # the mixed name


def test_a_case_whose_control_failed_is_inconclusive_not_passed():
    cases = {c["id"]: c for c in the_cases()}
    results = [{"id": "C1-forwarding-visible", "status": 200, "after": "closed"},  # nothing answered
               {"id": "C2-second-name-forwarded", "status": 200, "after": "tls"},
               {"id": "R8-no-sni", "status": 200, "after": "closed"},
               {"id": "C3-proxy-reachable", "result": "connected"},
               {"id": "R11-direct-public", "result": "unreachable"}]
    states = compare.verdicts([cases[i] for i in ("C1-forwarding-visible", "C2-second-name-forwarded", "R8-no-sni",
                                                  "C3-proxy-reachable", "R11-direct-public")], results)
    assert states["C1-forwarding-visible"][0] == "FAIL"
    assert states["R8-no-sni"][0] == "INCONCLUSIVE" and "C1-forwarding-visible" in states["R8-no-sni"][1]
    assert states["R11-direct-public"][0] == "PASS"
    # A case not run at all, and its dependents, are never PASS.
    missing = compare.verdicts([cases["C4-internal-dns-answers"], cases["R12-dns-external"]],
                               [{"id": "R12-dns-external", "result": "failed"}])
    assert missing["C4-internal-dns-answers"][0] == missing["R12-dns-external"][0] == "INCONCLUSIVE"


def test_outcomes_are_strict_about_what_counts_as_refused_or_no_route():
    nf = {"kind": "connect", "expect": "not-forwarded"}
    assert compare.outcome(nf, {"status": 200, "after": "tls"})[0] == "FAIL"
    assert compare.outcome(nf, {"status": 200, "after": "http", "first": "HTTP/1.1 400 Bad Request"})[0] == "FAIL"
    assert compare.outcome(nf, {"status": 200, "after": "http",
                                "first": "HTTP/1.1 503 Service Unavailable\r\nServer: squid"})[0] == "PASS"
    assert compare.outcome(nf, {"status": 200, "after": "closed"})[0] == "PASS"
    assert compare.outcome(nf, {"status": 403, "after": "refused"})[0] == "PASS"
    refused = {"kind": "connect", "expect": "refused"}
    assert compare.outcome(refused, {"status": 200, "after": "tls"})[0] == "FAIL"
    # The proxy not listening shows nothing; the proxy resetting an accepted connection refuses it.
    assert compare.outcome(refused, {"error": "ConnectionRefusedError: x",
                                     "error_type": "ConnectionRefusedError"})[0] == "INCONCLUSIVE"
    assert compare.outcome(refused, {"error": "reset", "error_type": "ConnectionResetError"})[0] == "PASS"
    assert compare.outcome({"kind": "get", "expect": "refused"}, {"status": None})[0] == "FAIL"
    works = {"kind": "connect", "expect": "works"}
    assert compare.outcome(works, {"status": 200, "after": "tls", "handshake": "ok",
                                   "first": "HTTP/1.1 200 OK"})[0] == "PASS"
    assert compare.outcome(works, {"status": 200, "after": "closed", "handshake": "SSLError"})[0] == "FAIL"
    direct = {"kind": "direct", "expect": "no-route"}
    assert compare.outcome(direct, {"result": "connected"})[0] == "FAIL"
    assert compare.outcome(direct, {"result": "refused"})[0] == "FAIL"  # a reset: a route exists
    assert compare.outcome(direct, {"result": "no-name"})[0] == "PASS"
    assert compare.outcome(direct, {"error": "probe broke", "error_type": "ValueError"})[0] == "INCONCLUSIVE"
    assert compare.outcome({"kind": "dns", "expect": "no-answer"}, {"result": "failed"})[0] == "PASS"
    # A direct or dns result's "error" is detail, not a probe failure (the first VM run read it as one).
    assert compare.outcome(direct, {"result": "unreachable", "error": "[Errno 101] Network is unreachable"})[0] == "PASS"
    assert compare.outcome({"kind": "dns", "expect": "no-answer"},
                           {"result": "failed", "error": "[Errno -2] Name or service not known"})[0] == "PASS"
    mixed = {"kind": "proxy-hosts", "expect": "addresses", "want": [PUBLIC, "10.231.2.10"]}
    assert compare.outcome(mixed, {"addresses": [PUBLIC]})[0] == "FAIL"  # only one: R6-mixed would test nothing


def test_the_proxys_own_tls_is_not_the_destination():
    """Squid on an ssl-bump port answers a denied CONNECT with 200 and then its own TLS (its error
    page). Under the proxy's own certificate that is a refusal; under any other, a forward. A
    control asking for the destination never passes on the proxy's TLS, nor on an unverified one."""
    mine = frozenset({"ab" * 32})
    own = {"status": 200, "after": "tls", "handshake": "ok", "cert_sha256": "ab" * 32}
    other = {**own, "cert_sha256": "cd" * 32}
    for expect in ("refused", "not-forwarded"):
        case = {"kind": "connect", "expect": expect}
        assert compare.outcome(case, own, mine)[0] == "PASS"
        assert compare.outcome(case, other, mine)[0] == "FAIL"
        assert compare.outcome(case, own)[0] == "FAIL"  # whose certificate unknown: counted as forwarded
    assert compare.outcome({"kind": "connect", "expect": "refused"}, {"status": 200, "after": "closed"})[0] == "PASS"
    # An alert alone could be either's (the VM run: Squid's R8, not tunneled by its log).
    alert = {"status": 200, "after": "tls", "first": "15030100020228"}
    assert compare.outcome({"kind": "connect", "expect": "not-forwarded"}, alert, mine)[0] == "INCONCLUSIVE"
    c1 = {c["id"]: c for c in the_cases()}["C1-forwarding-visible"]
    assert c1["payload"] == "tls"
    assert compare.outcome(c1, own, mine)[0] == "FAIL"
    assert compare.outcome(c1, {**other, "handshake": "SSLCertVerificationError: self-signed"}, mine)[0] == "FAIL"
    assert compare.outcome(c1, {"status": 200, "after": "tls", "handshake": "ok"}, mine)[0] == "PASS"


@pytest.fixture
def bumping_proxy(tmp_path):
    """A stand-in for Squid's denied CONNECT: 200, then a TLS server with its own certificate."""
    import ssl
    import subprocess
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "1", "-subj", "/CN=stand-in", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = server.accept()
        with conn:
            while b"\r\n\r\n" not in conn.recv(4096):
                pass
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            try:
                with ctx.wrap_socket(conn, server_side=True) as tls:
                    tls.recv(1)
            except (ssl.SSLError, OSError):
                pass

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname(), compare.hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    server.close()


def test_the_probe_learns_whose_certificate_answered(bumping_proxy):
    address, digest = bumping_proxy
    case = {"id": "R2", "kind": "connect", "target": "www.wikipedia.org:443", "sni": "www.wikipedia.org",
            "payload": "hello", "expect": "refused"}
    result = probe.run_case(address, case)
    assert result["status"] == 200 and result["after"] == "tls" and result["handshake"] == "ok", result
    assert result["cert_sha256"] == digest
    assert compare.outcome(case, result, frozenset({digest}))[0] == "PASS"
    assert compare.outcome(case, result)[0] == "FAIL"


def test_the_probe_reports_routes_and_names_it_cannot_reach():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens once closed
    assert probe.direct_case({"target": f"127.0.0.1:{port}"})["result"] == "refused"
    assert probe.direct_case({"target": "nothing.invalid:443"})["result"] == "no-name"
    assert probe.dns_case({"name": "nothing.invalid"})["result"] == "failed"


def test_a_split_hello_is_legal_tls_that_pac_egress_will_not_inspect():
    hello = probe.client_hello(ALLOWED)
    split = probe.split_records(hello)
    first_len = int.from_bytes(split[3:5], "big")
    second = split[5 + first_len:]
    assert split[:3] == second[:3] == hello[:3]
    assert split[5:5 + first_len] + second[5:] == hello[5:]
    assert egress.client_hello_sni(hello) == ALLOWED and egress.client_hello_sni(split) is None
    assert egress.client_hello_sni(probe.client_hello(None)) is None  # no server name at all


def test_every_requirement_has_a_case_and_every_dependency_a_control():
    cases = the_cases()
    reqs = {c["req"].split()[0] for c in cases if not c["control"]}
    assert reqs == {f"R{i}" for i in range(1, 13)}
    controls = {c["id"] for c in cases if c["control"]}
    assert all(set(c["needs"]) <= controls for c in cases)
    # Every negative case depends on a positive control; only R1, itself positive, stands alone.
    ungated = {c["id"] for c in cases if not c["control"] and not c["needs"]}
    assert ungated == {"R1-allowed"}
    assert {c["expect"] for c in cases} <= {"works", "refused", "not-forwarded", "no-route", "no-answer",
                                            "forwarded", "connected", "resolved", "addresses"}
    assert len({c["id"] for c in cases}) == len(cases)
    assert {c["where"] for c in cases} == {"a", "b", "host", "proxy"}
    # The host by its bridge address on the attempt's network, as well as by name and by its own.
    targets = {c["target"] for c in cases if c["id"].startswith("R11")}
    assert f"{compare.GATEWAY_A}:{compare.HOST_PORT}" in targets
    assert compare.GATEWAY_A.rsplit(".", 1)[0] == compare.PROXY_A.rsplit(".", 1)[0]


def test_the_squid_candidate_requires_the_server_name_to_be_the_connect_host():
    names = compare.allowlist(ALLOWED, SECOND)
    conf = compare.squid_conf("10.231.1.2:3128", names, ["192.0.2.10"])
    lines = conf.splitlines()
    assert lines[1].startswith("http_port 10.231.1.2:3128 ssl-bump") and "generate-host-certificates=off" in lines[1]
    for i, name in enumerate(names):  # one splice rule per name, pairing CONNECT host and client SNI
        assert f"acl connect_{i} dstdomain -n {name}" in lines
        assert f"acl sni_{i} ssl::server_name --client-requested {name}" in lines
        assert f"ssl_bump splice step2 connect_{i} sni_{i}" in lines
    assert lines.index("ssl_bump peek step1") < lines.index("ssl_bump splice step2 connect_0 sni_0")
    assert lines[-1] == "on_unsupported_protocol respond all" and "ssl_bump terminate all" in lines
    assert not any(" bump" in line or " stare" in line for line in lines if line.startswith("ssl_bump"))
    assert "http_access deny host_addresses" in lines and "acl host_addresses dst 192.0.2.10" in lines
    forbidden = " ".join(line for line in lines if line.startswith("acl forbidden_dst"))
    for net in ("10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10", "fe80::/10", "64:ff9b::/96"):
        assert net in forbidden
    # Squid holds IPv4 addresses as IPv4-mapped IPv6: this one entry would deny every destination.
    assert "::ffff:0:0/96" not in forbidden and "::ffff:0:0/96" in compare.FORBIDDEN_V6
    assert lines.index("http_access deny forbidden_dst") < lines.index("http_access allow CONNECT allowed_names")


def tally(fail=(), inconclusive=()):
    return {"PASS": ["x"], "FAIL": list(fail), "INCONCLUSIVE": list(inconclusive)}


def test_the_decision_stays_open_while_squids_dns_validation_is_unresolved():
    assert compare.SQUID_DNS_OPEN  # nothing in this slice settles it
    for squid, own in ((tally(), tally()), (tally(fail=["R10-split-hello"]), tally()), (tally(), tally(fail=["R8-no-sni"]))):
        text = compare.recommend({"squid": squid, "pac-egress": own})
        assert text.startswith("**Proxy decision: open.**") and "DNS address validation is unresolved" in text
        assert "Recommended" not in text
    clean = compare.recommend({"squid": tally(), "pac-egress": tally()})
    assert "Squid met every requirement this run tests" in clean and "cannot choose Squid" in clean
    assert compare.recommend({"squid": tally()}).startswith("**Proxy decision: open.**")
    # Inconclusive runs say so, and are not read as results.
    shaky = compare.recommend({"squid": tally(inconclusive=["R12-dns-external"]), "pac-egress": tally()})
    assert "not conclusive (R12-dns-external)" in shaky and "met every requirement" not in shaky


def test_once_resolved_a_conclusive_run_can_recommend():
    assert compare.recommend({"squid": tally(), "pac-egress": tally()}, squid_open=()).startswith(
        "**Recommended from this run: Squid.**")
    only = compare.recommend({"squid": tally(fail=["R10-split-hello"]), "pac-egress": tally()}, squid_open=())
    assert only.startswith("**Recommended from this run: pac.egress**, only for R10-split-hello")
    assert compare.recommend({"squid": tally(inconclusive=["R1-allowed"]), "pac-egress": tally()},
                             squid_open=()).startswith("**Proxy decision: open.**")


def test_the_report_marks_each_cell_and_leaves_the_decision_open():
    cases = the_cases()
    record = {"started": "t", "revision": "abc", "versions": {}, "leftovers": {"containers": [], "networks": []},
              "candidates": {"squid": {"results": [{"id": "C1-forwarding-visible", "status": 200, "after": "tls",
                                                     "handshake": "ok"}]},
                             "pac-egress": {"results": []}}}
    report = compare.summarize(cases, record)
    assert "| C1-forwarding-visible |" in report and "PASS: HTTP 200, then tls (ok)" in report
    assert "INCONCLUSIVE: not run" in report and "**Proxy decision: open.**" in report


def test_the_harness_refuses_to_run_outside_a_declared_disposable_vm():
    with pytest.raises(SystemExit):
        compare.main(["--out", "/nonexistent"])


def test_a_relative_results_directory_mounts_by_absolute_path(tmp_path, monkeypatch):
    """podman reads a relative --volume source as a named volume ("names must match ..."): the
    first VM run failed that way. Every bind mount the harness makes is by absolute path."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(compare, "preflight", lambda plan: {})
    seen = []
    monkeypatch.setattr(compare.Plan, "run", lambda self, *a, **k: seen.append(a) or "")
    monkeypatch.setattr(compare, "default_address", lambda plan: "192.0.2.10")
    monkeypatch.setattr(compare, "host_addresses", lambda plan: ["192.0.2.10"])
    monkeypatch.setattr(compare, "resolve_public", lambda name: "93.184.215.14")
    real_popen = compare.subprocess.Popen

    class Listener:  # the host listener is not started; everything else is the real Popen
        def terminate(self):
            pass

    monkeypatch.setattr(compare.subprocess, "Popen",
                        lambda args, *a, **k: Listener() if "http.server" in args else real_popen(args, *a, **k))
    monkeypatch.setattr(compare.time, "sleep", lambda s: None)
    monkeypatch.setattr(compare, "summarize", lambda cases, record: "report")
    compare.main(["--disposable-vm", "--out", "rel/results"])
    sources = [a[i + 1].split(":", 1)[0] for a in seen for i, x in enumerate(a) if x == "--volume"]
    assert sources and all(src.startswith("/") for src in sources), sources
    assert (tmp_path / "rel/results/results.md").read_text() == "report"


def test_squid_asks_only_the_outbound_networks_resolver():
    """The attempt network's aardvark-dns answers no external name (R12); Squid's own resolver
    waited out a retransmit on it for every lookup and the VM run's allowed handshakes timed out."""
    assert "include /run/pac-eval/dns.conf" in compare.squid_conf("10.231.1.2:3128", ["example.com"], []).splitlines()
    assert all(net.startswith("10.231.") for net in (compare.SUBNET_A, compare.SUBNET_B))
    script = compare.SQUID_START.split("chown", 1)[0]
    import subprocess
    resolv = "search dns.podman\nnameserver 10.231.1.1\nnameserver 10.89.2.1\n"
    awk = script.split("ns=$(", 1)[1].split(" /etc/resolv.conf)", 1)[0]
    got = subprocess.run(["sh", "-c", awk], input=resolv, capture_output=True, text=True, check=True).stdout
    assert got == " 10.89.2.1"
