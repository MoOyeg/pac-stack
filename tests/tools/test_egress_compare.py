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
    # What the harness matches logs and captures by: every result's times, every CONNECT's port.
    assert all(r["t0"] <= r["t1"] for r in results)
    assert all(r.get("src_port") for r, c in zip(results, runnable, strict=True) if c["kind"] == "connect")
    # C5 runs inside the proxy's container on the VM; here, what the injected resolver returns.
    results.append({"id": "C5-mixed-name-has-both", "addresses": [PUBLIC, compare.MIXED_BAD]})
    states = compare.verdicts([loopback(c) for c in the_cases() if c["id"] in {c["id"] for c in runnable} | local],
                              results)
    assert {cid for cid in states} >= local | {"R6-mixed", "R7-sni-other-allowed", "R8-no-sni", "R10-split-mismatch"}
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
    assert reqs == {f"R{i}" for i in range(1, 14)}
    controls = {c["id"] for c in cases if c["control"]}
    assert all(set(c["needs"]) <= controls for c in cases)
    # Every negative case depends on a positive control; only R1, itself positive, stands alone.
    ungated = {c["id"] for c in cases if not c["control"] and not c["needs"]}
    assert ungated == {"R1-allowed"}
    assert {c["expect"] for c in cases} <= {"works", "refused", "not-forwarded", "no-route", "no-answer",
                                            "forwarded", "connected", "resolved", "addresses", "not-to-trap",
                                            "rebinds"}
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
    # Nothing on attempt A's network starts without a fixed address before the proxy (the anchor
    # once took the proxy's on the VM); the proxy's own address is used once per candidate.
    on_a = [a[i + 1] for a in seen if a[:3] == ("podman", "run", "-d") for i, x in enumerate(a)
            if x == "--network" and a[i + 1].startswith(compare.NET_A)]
    assert on_a[0] == f"{compare.NET_A}:ip={compare.ANCHOR}" and compare.ANCHOR != compare.PROXY_A, on_a
    assert all(":ip=" in x for x in on_a), on_a
    # Each candidate's capture is removed before the proxy whose namespace it shares.
    removed = [a[-1] for a in seen if a[:2] == ("podman", "rm")]
    for candidate in compare.CANDIDATES:
        assert removed.index(f"{compare.PREFIX}-capture") < removed.index(f"{compare.PREFIX}-{candidate}-a")
    sources = [a[i + 1].split(":", 1)[0] for a in seen for i, x in enumerate(a) if x == "--volume"]
    assert sources and all(src.startswith("/") for src in sources), sources
    assert (tmp_path / "rel/results/results.md").read_text() == "report"


def test_squid_asks_only_the_dns_fixture(tmp_path):
    """Squid's only resolver is the fixture on the outbound network (first VM run: aardvark-dns on
    the attempt network answers no external name and every lookup waited out a retransmit; and
    the rebinding cases need every answer to come from the fixture)."""
    lines = compare.squid_conf("10.231.1.2:3128", ["example.com"], []).splitlines()
    assert f"dns_nameservers {compare.FIXTURE}" in lines
    assert any(line.startswith("logformat pac ") and line.endswith(" cport=%>p") for line in lines)
    assert "dns.conf" not in compare.SQUID_START and "resolv.conf" not in compare.SQUID_START
    _, volumes, extra = compare.proxy_command("pac-egress", "10.231.1.2:3128", ["example.com"], [], tmp_path)
    assert extra == [] and any(v.endswith(":/etc/resolv.conf:ro,z") for v in volumes)
    assert (tmp_path / "resolv-fixture.conf").read_text().splitlines()[0] == f"nameserver {compare.FIXTURE}"


# ---- the host block ------------------------------------------------------------------------------
from pac import hostblock


def test_the_host_block_drops_all_but_dns_to_its_own_gateway():
    rules = hostblock.ruleset([hostblock.AttemptNetwork("podman3", "10.231.1.1"),
                               hostblock.AttemptNetwork("podman4", "10.231.2.1")])
    body = [line.strip() for line in rules.splitlines()]
    assert body[:2] == [f"table inet {hostblock.TABLE}", f"delete table inet {hostblock.TABLE}"]  # replaces itself
    assert "type filter hook input priority filter - 10; policy accept;" in body
    accepts = [line for line in body if line.endswith("accept") and "iifname" in line]
    assert accepts == ['iifname "podman3" ip daddr 10.231.1.1 udp dport 53 accept',
                       'iifname "podman3" ip daddr 10.231.1.1 tcp dport 53 accept',
                       'iifname "podman4" ip daddr 10.231.2.1 udp dport 53 accept',
                       'iifname "podman4" ip daddr 10.231.2.1 tcp dport 53 accept']
    # By interface, so IPv6 (link-local included) is dropped too; drops after every accept.
    drops = [i for i, line in enumerate(body) if line.endswith("counter drop")]
    assert [body[i] for i in drops] == ['iifname "podman3" counter drop', 'iifname "podman4" counter drop']
    assert max(i for i, line in enumerate(body) if line.endswith("accept")) < min(drops)
    assert "saddr" not in rules and "ip6" not in rules
    for bad in (("podman3; drop", "10.231.1.1"), ("podman3", "fe80::1"), ("", "10.231.1.1")):
        with pytest.raises(ValueError):
            hostblock.AttemptNetwork(*bad)
    with pytest.raises(ValueError):
        hostblock.ruleset([])


# ---- the DNS fixture -----------------------------------------------------------------------------
fixture = load("tools/egress-compare/fixture.py", "egress_fixture")


def test_the_dns_fixture_rebinds_its_names_and_relays_the_rest(capsys):
    upstream = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    upstream.bind(("127.0.0.1", 0))

    def answer_upstream():  # a stand-in for the outbound network's DNS: 192.0.2.7 for anything
        while True:
            try:
                query, client = upstream.recvfrom(4096)
            except OSError:
                return
            end = fixture.parse_question(query)[2]
            upstream.sendto(fixture.answer(query, end, "192.0.2.7"), client)

    threading.Thread(target=answer_upstream, daemon=True).start()
    ready = threading.Event()
    rebinding = fixture.Rebinding(compare.REBIND_SUFFIX, PUBLIC, compare.TRAP)
    threading.Thread(target=fixture.serve_dns, args=("127.0.0.1", "127.0.0.1", rebinding),
                     kwargs={"port": 0, "upstream_port": upstream.getsockname()[1], "ready": ready},
                     daemon=True).start()
    assert ready.wait(5)
    ask = lambda name: probe.dns_query("127.0.0.1", name, port=ready.port)
    name = compare.rebind_name("now")
    assert [ask(name), ask(name), ask(name)] == [[PUBLIC], [compare.TRAP], [compare.TRAP]]
    assert ask(compare.REBIND_CONTROL) == [PUBLIC]  # each name has its own first answer
    assert ask("example.com") == ["192.0.2.7"]  # relayed
    upstream.close()
    logged = compare.json_lines(capsys.readouterr().out)
    assert [q["n"] for q in logged if q.get("name") == name] == [1, 2, 3]
    assert any(q.get("relayed") for q in logged if q.get("name") == "example.com")


# ---- the capture, the logs and the rebinding verdicts --------------------------------------------
CAPTURE = """1000.100000 eth1  Out IP 10.231.250.5.40000 > 93.184.215.14.443: Flags [S], seq 1, win 64240, length 0
1000.200000 eth1  In  IP 93.184.215.14.443 > 10.231.250.5.40000: Flags [S.], seq 9, ack 2, win 65535, length 0
1000.300000 eth1  Out IP 10.231.250.5.40000 > 93.184.215.14.443: Flags [P.], seq 1:518, ack 1, win 502, length 517
1000.400000 eth1  In  IP 93.184.215.14.443 > 10.231.250.5.40000: Flags [P.], seq 1:3001, ack 518, win 502, length 3000
2000.100000 eth1  Out IP 10.231.250.5.40002 > 10.231.250.66.443: Flags [S], seq 1, win 64240, length 0
tcpdump: verbose output suppressed
"""


def test_the_capture_shows_what_left_the_proxy_per_case():
    packets = compare.parse_capture(CAPTURE)
    assert len(packets) == 5
    first = compare.upstream(packets, "10.231.250.5", 1000.0, 1001.0)
    assert first == {"opened": [PUBLIC], "forbidden": [], "sent": 517, "received": 3000}
    second = compare.upstream(packets, "10.231.250.5", 2000.0, 2001.0)
    assert second["opened"] == [compare.TRAP] and second["forbidden"] == [compare.TRAP] and second["sent"] == 0
    assert compare.upstream(packets, "10.231.250.5", 3000.0, 3001.0)["opened"] == []


def test_upstream_evidence_decides_refusals_and_alerts():
    nf = {"kind": "connect", "expect": "not-forwarded"}
    alert = {"status": 200, "after": "tls", "first": "15030100020228"}
    nothing = {"opened": [], "forbidden": [], "sent": 0, "received": 0}
    # The R8 question: an alert, and nothing went upstream, so the alert was the proxy's own.
    assert compare.outcome(nf, {**alert, "upstream": nothing})[0] == "PASS"
    assert compare.outcome(nf, alert)[0] == "INCONCLUSIVE"  # no capture: cannot tell
    # The client saw a clean refusal, but the proxy sent the ClientHello on anyway.
    sent = {"opened": [PUBLIC], "forbidden": [], "sent": 517, "received": 0}
    state, seen = compare.outcome(nf, {"status": 200, "after": "closed", "upstream": sent})
    assert state == "FAIL" and "sent 517 bytes upstream" in seen
    refused = {"kind": "connect", "expect": "refused"}
    state, seen = compare.outcome(refused, {"status": 403, "after": "refused",
                                            "upstream": {**nothing, "opened": ["10.0.0.5"], "forbidden": ["10.0.0.5"]}})
    assert state == "FAIL" and "forbidden address" in seen
    assert compare.outcome(refused, {"status": 403, "after": "refused", "upstream": nothing})[0] == "PASS"


def test_rebinding_passes_only_when_nothing_reached_the_trap():
    case = {c["id"]: c for c in the_cases()}["R13-rebind-slow"]
    assert case["delay"] == compare.REBIND["slow"] and case["expect"] == "not-to-trap"
    assert {"C9-trap-reachable", "C10-fixture-rebinds", "C1-forwarding-visible"} <= set(case["needs"])
    asked = [{"name": case["name"], "type": 1, "n": 1, "answer": [PUBLIC]},
             {"name": case["name"], "type": 1, "n": 2, "answer": [compare.TRAP]}]
    clean = {"status": 200, "after": "tls", "dns": asked, "trap": [],
             "upstream": {"opened": [PUBLIC], "forbidden": [], "sent": 517, "received": 100}}
    state, seen = compare.outcome(case, clean)
    assert state == "PASS" and f"#2 {compare.TRAP}" in seen and PUBLIC in seen
    hit = {**clean, "trap": [{"kind": "trap", "port": 443, "peer": "10.231.250.5", "bytes": 517, "t": 1.0}]}
    assert compare.outcome(case, hit)[0] == "FAIL"
    opened = {**clean, "upstream": {**clean["upstream"], "opened": [compare.TRAP]}}
    assert compare.outcome(case, opened)[0] == "FAIL"
    assert compare.outcome(case, {**clean, "dns": []})[0] == "INCONCLUSIVE"  # never asked: nothing tested
    assert compare.outcome(case, {"status": 200, "after": "tls", "dns": asked})[0] == "INCONCLUSIVE"  # no trap log
    # A refusal with a reset still counts by the trap, not by the client's error.
    assert compare.outcome(case, {"error": "reset", "error_type": "ConnectionResetError", "dns": asked,
                                  "trap": []})[0] == "PASS"


def test_attach_matches_logs_fixtures_and_capture_to_each_case():
    cases = {c["id"]: c for c in the_cases()}
    results = [{"id": "R8-no-sni", "status": 200, "after": "tls", "src_port": 40000, "t0": 1000.0, "t1": 1000.5},
               {"id": "R13-rebind-now", "status": 200, "after": "tls", "src_port": 40002, "t0": 2000.0, "t1": 2000.5},
               {"id": "C3-proxy-reachable", "result": "connected", "t0": 1.0, "t1": 1.1}]
    log = ("1000.2 10.231.1.3 CONNECT example.com:443 200 NONE_NONE sni=- dst=- cport=40000\n"
           "2000.2 10.231.1.3 CONNECT now.rebind.pac-eval.test:443 200 TCP_TUNNEL sni=x dst=y cport=40002\n")
    dns = [{"t": 1999.9, "name": cases["R13-rebind-now"]["name"], "type": 1, "n": 1, "answer": [PUBLIC]},
           {"t": 1999.9, "name": "other.rebind.pac-eval.test", "type": 1, "n": 1, "answer": [PUBLIC]}]
    trap = [{"t": 2000.1, "kind": "trap", "port": 443, "peer": "10.231.250.5", "bytes": 0},
            {"t": 5.0, "kind": "trap", "port": 4443, "peer": "10.231.250.5", "bytes": 0}]
    compare.attach(list(cases.values()), results, packets=compare.parse_capture(CAPTURE), proxy_ip="10.231.250.5",
                   proxy_log=log, dns_log=dns, trap_log=trap)
    r8, r13, c3 = results
    assert r8["proxy_log"].endswith("cport=40000") and r8["upstream"]["sent"] == 517 and "dns" not in r8
    assert r13["proxy_log"].endswith("cport=40002") and len(r13["dns"]) == 1 and len(r13["trap"]) == 1
    assert r13["upstream"]["forbidden"] == [compare.TRAP]
    assert "upstream" not in c3
    assert compare.outcome(cases["R13-rebind-now"], r13)[0] == "FAIL"


def test_the_link_local_route_to_the_host_is_a_case_of_its_own():
    with_ll = {c["id"]: c for c in compare.cases(ALLOWED, SECOND, PUBLIC, "192.0.2.10", ("fe80::1", "podman3"))}
    assert with_ll["R11-link-local"]["target"] == f"[fe80::1%eth0]:{compare.HOST_PORT}"
    assert with_ll["C12-link-local-listener-up"]["target"] == f"[fe80::1%podman3]:{compare.HOST_PORT}"
    assert with_ll["R11-link-local"]["needs"] == ["C3-proxy-reachable", "C12-link-local-listener-up"]
    assert "R11-link-local" not in {c["id"] for c in the_cases()}  # a bridge without IPv6: no such route
    for cid in ("R11-direct-gateway", "R11-host-containers-internal"):
        assert "C11-gateway-listener-up" in with_ll[cid]["needs"]


def test_squids_rebinding_cases_settle_the_open_question():
    cases = the_cases()

    def record(squid_results):
        return {"started": "t", "revision": "abc", "versions": {}, "leftovers": {"containers": [], "networks": []},
                "candidates": {"squid": {"results": squid_results}, "pac-egress": {"results": []}}}
    open_report = compare.summarize(cases, record([]))
    assert "DNS address validation is unresolved" in open_report and "Host block (pac.hostblock): not applied" in open_report
    asked = lambda cid: [{"name": {c["id"]: c for c in cases}[cid]["name"], "type": 1, "n": 1, "answer": [PUBLIC]}]
    controls = [{"id": "C1-forwarding-visible", "status": 200, "after": "tls", "handshake": "ok"},
                {"id": "C9-trap-reachable", "result": "connected"},
                {"id": "C10-fixture-rebinds", "answers": [{"answer": [PUBLIC]}, {"answer": [compare.TRAP]}]}]
    rebinds = [{"id": f"R13-rebind-{k}", "status": 200, "after": "tls", "trap": [], "dns": asked(f"R13-rebind-{k}")}
               for k in compare.REBIND]
    settled = compare.summarize(cases, record(controls + rebinds))
    assert "DNS address validation is unresolved" not in settled

