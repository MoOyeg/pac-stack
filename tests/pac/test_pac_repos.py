"""pac.repos: repository validation, status and effective configuration (Phase 3).

Covers offline operation, authentication failure, missing and stale mirrors, insufficient
routes, secret redaction, provenance, and that the forge only ever receives GET. The mirror
is a real bare git repository; the forge is a local HTTP server.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from pac import cli, repos

ROUTES = """
temporal: {address: 127.0.0.1:1}
routes:
  claude/a:
    cli: claude
    pools:
      standard: {models: [claude-opus-5-5], cap: 1}
  codex/a:
    pools:
      default: {models: [gpt-6-luna], cap: 1}
"""
TOKEN = "s3cr3t-forge-token-value"


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


def make_mirror(root: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    work, mirror = root / f"{name}-work", root / f"{name}.git"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    for path, text in {"README": "x\n", **files}.items():
        (work / path).write_text(text)
    git("add", "-A", cwd=work)
    git("commit", "-qm", "init", cwd=work)
    git("clone", "-q", "--mirror", str(work), str(mirror))
    sha = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return mirror, sha


def contract(name, mirror, api="http://127.0.0.1:1/api/v1", agents=None, ci="pac-ci/x", remote=None):
    agents = agents or {"implementer": ["claude:claude-opus-5-5"], "reviewer": ["codex:gpt-6-luna"]}
    return (f"version: 1\nrepository: {name}\nmirror: {mirror}\n"
            f"remote: {remote or 'http://forge.example/team/' + name + '.git'}\n"
            f"forge: {{api: {api}, owner: team, repo: {name}}}\n"
            f"ci: {{required_status: {json.dumps(ci)}}}\nagents: {json.dumps(agents)}\n")


@pytest.fixture
def env(tmp_path):
    (tmp_path / "routes.yaml").write_text(ROUTES)
    apps = tmp_path / "apps"
    apps.mkdir()
    creds = tmp_path / "creds"
    creds.write_text(f"http://publisher:{TOKEN}@forge.example\n")
    return tmp_path, apps, creds


def opts(tmp_path, apps, **kw):
    return repos.Options(apps=str(apps), routes=str(tmp_path / "routes.yaml"), **kw)


def by_id(doc, name):
    repo = next(r for r in doc["repositories"] if r["name"] == name)
    return {c["id"]: c for c in repo["checks"]}, repo


class FakeGitea:
    """A minimal Gitea: answers GET from `pages`, records every method, refuses other tokens."""

    def __init__(self, pages=None, auth_ok=True):
        self.pages, self.auth_ok, self.methods = pages or {}, auth_ok, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                fake.methods.append(self.command)
                if not fake.auth_ok or self.headers.get("Authorization") != f"token {TOKEN}":
                    return self._send(401, {"message": f"bad token {TOKEN}"})
                path = self.path.split("/repos/team/", 1)[-1]
                for key, body in fake.pages.items():
                    if path == key or path.startswith(key + "?"):
                        return self._send(200, body)
                return self._send(404, {"message": "not found"})

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.api = f"http://127.0.0.1:{self.server.server_port}/api/v1"

    def close(self):
        self.server.shutdown()


def healthy_pages(name, sha, protected=True, contexts=("pac-ci/x",)):
    return {
        name: {"permissions": {"pull": True, "push": True}, "archived": False},
        f"{name}/branches/main": {"commit": {"id": sha}, "protected": protected, "enable_status_check": True,
                                  "status_check_contexts": list(contexts), "user_can_push": False},
        f"{name}/pulls": [{"number": 7, "head": {"sha": "f" * 40}}],
        f"{name}/commits/{'f' * 40}/statuses": [{"id": 1, "context": "pac-ci/x", "status": "pending"},
                                                {"id": 2, "context": "pac-ci/x", "status": "success"}],
    }


# ---- validate ---------------------------------------------------------------------------------
def test_validate_offline_ok(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror))
    doc = repos.validate(opts(tmp, apps))
    checks, repo = by_id(doc, "a")
    assert doc["schema"] == repos.SCHEMA and doc["exit_code"] == 0, doc
    assert repo["result"] == "ok"
    assert checks["reviewer_independence"]["result"] == "ok"
    assert checks["repository_contract"]["message"].startswith("the repository has no pac.yaml")


def test_validate_insufficient_routes(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "same", {})
    # Implementer and reviewer only on claude/a: every review excludes the implementer's account.
    (apps / "same.yaml").write_text(contract("same", mirror, agents={"implementer": ["claude:claude-opus-5-5"],
                                                                       "reviewer": ["claude/a/standard"]}))
    (apps / "none.yaml").write_text(contract("none", mirror, agents={"implementer": ["agy:gemini-x"],
                                                                       "reviewer": ["codex:gpt-6-luna"]}))
    (apps / "part.yaml").write_text(contract("part", mirror, agents={
        "implementer": ["claude:claude-opus-5-5", "codex:gpt-6-luna"], "reviewer": ["codex:gpt-6-luna"]}))
    doc = repos.validate(opts(tmp, apps))
    assert by_id(doc, "same")[0]["reviewer_independence"]["result"] == "invalid"
    assert by_id(doc, "none")[0]["routes.implementer"]["result"] == "invalid"
    part = by_id(doc, "part")[0]["reviewer_independence"]
    assert part["result"] == "warn" and part["evidence"]["lacking"] == ["codex/a"]
    assert doc["exit_code"] == 1


def test_one_bad_contract_does_not_hide_the_others(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "good", {})
    (apps / "good.yaml").write_text(contract("good", mirror))
    (apps / "broken.yaml").write_text("version: 1\nrepository: broken\n")  # no mirror, forge, agents
    doc = repos.validate(opts(tmp, apps))
    assert by_id(doc, "broken")[1]["result"] == "invalid"
    assert by_id(doc, "good")[1]["result"] == "ok"
    assert doc["exit_code"] == 1


def test_routes_file_that_does_not_load_is_invalid(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror))
    (tmp / "routes.yaml").write_text("environment: {OPENAI_API_KEY: x}\n")
    doc = repos.validate(opts(tmp, apps))
    assert doc["errors"][0]["id"] == "routes_file" and doc["exit_code"] == 1
    assert by_id(doc, "a")[0]["routes"]["result"] == "unknown"


def test_repository_contract_applies_with_provenance(env):
    tmp, apps, _ = env
    mirror, sha = make_mirror(tmp, "a", {"pac.yaml": "version: 1\nreview_rounds: 5\nci: {required_status: ''}\n"})
    (apps / "a.yaml").write_text(contract("a", mirror))
    doc = repos.config_cmd(opts(tmp, apps, app="a", effective=True))
    cfg = doc["repositories"][0]["config"]
    assert cfg["review_rounds"] == {"value": 5, "source": f"repository:pac.yaml@{sha[:12]}"}
    assert cfg["max_turns"]["source"] == "default"
    assert cfg["mirror"]["source"].startswith("host:")
    host = repos.config_cmd(opts(tmp, apps, app="a"))["repositories"][0]["config"]
    assert host["review_rounds"] == {"value": 3, "source": "default"}
    # The repository removed the host's required CI status: validation says so.
    assert by_id(repos.validate(opts(tmp, apps)), "a")[0]["ci_override"]["result"] == "warn"


def test_invalid_repository_contract(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {"pac.yaml": "version: 2\n"})
    (apps / "a.yaml").write_text(contract("a", mirror))
    assert by_id(repos.validate(opts(tmp, apps)), "a")[0]["repository_contract"]["result"] == "invalid"


def test_unknown_app_is_a_usage_error(env, capsys):
    tmp, apps, _ = env
    with pytest.raises(SystemExit) as exc:
        cli.main(["--routes", str(tmp / "routes.yaml"), "repos", "validate", "--app", "nope", "--apps", str(apps)])
    assert exc.value.code == 2


# ---- status -----------------------------------------------------------------------------------
def test_status_healthy_and_get_only(env):
    tmp, apps, creds = env
    mirror, sha = make_mirror(tmp, "a", {})
    forge = FakeGitea(healthy_pages("a", sha))
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        snapshot = {"health": {}, "controls": {}, "inventory": None}
        doc = repos.status(opts(tmp, apps, credentials=str(creds)), snapshot)
    finally:
        forge.close()
    checks, repo = by_id(doc, "a")
    assert repo["result"] == "ok", json.dumps(repo, indent=1)
    assert checks["ci_observed"]["evidence"]["state"] == "success"
    assert checks["routes_available"]["result"] == "ok"
    assert forge.methods and set(forge.methods) == {"GET"}
    assert doc["exit_code"] == 0


def test_status_offline(env):
    """No forge, no router: every probe is unknown, nothing is called healthy, the configuration
    checks still run, and every repository is still reported."""
    tmp, apps, creds = env
    for name in ("a", "b"):
        mirror, _ = make_mirror(tmp, name, {})
        (apps / f"{name}.yaml").write_text(contract(name, mirror))  # forge at 127.0.0.1:1: refused
    started = time.monotonic()
    doc = repos.status(opts(tmp, apps, credentials=str(creds), timeout=2), None, "not queried (--no-router)")
    assert time.monotonic() - started < 20
    for name in ("a", "b"):
        checks, repo = by_id(doc, name)
        assert checks["forge"]["result"] == "unknown"
        assert checks["routes_available"]["result"] == "unknown"
        assert checks["mirror"]["result"] == "ok"
        assert repo["result"] == "unknown"
    assert doc["exit_code"] == 4


def test_status_without_credentials(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror))
    doc = repos.status(opts(tmp, apps, credentials=str(tmp / "absent")), None, "skipped")
    assert doc["errors"][0]["id"] == "forge_credentials"
    assert by_id(doc, "a")[0]["forge"]["result"] == "unknown"


def test_status_authentication_failure_is_degraded_and_redacted(env):
    tmp, apps, creds = env
    mirror, sha = make_mirror(tmp, "a", {})
    forge = FakeGitea(healthy_pages("a", sha), auth_ok=False)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        doc = repos.status(opts(tmp, apps, credentials=str(creds)), None, "skipped")
    finally:
        forge.close()
    assert by_id(doc, "a")[0]["forge"]["result"] == "degraded"
    assert doc["exit_code"] == 3
    assert TOKEN not in json.dumps(doc)


def test_status_missing_mirror(env):
    tmp, apps, _ = env
    (apps / "a.yaml").write_text(contract("a", tmp / "absent.git"))
    doc = repos.status(opts(tmp, apps), None, "skipped")
    checks, _ = by_id(doc, "a")
    assert checks["mirror"]["result"] == "degraded"
    assert checks["repository_contract"]["result"] == "unknown"


def test_status_stale_mirror(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    old = time.time() - 3 * 3600
    for f in ("HEAD", "FETCH_HEAD"):
        if (mirror / f).exists():
            os.utime(mirror / f, (old, old))
    (apps / "a.yaml").write_text(contract("a", mirror))
    check = by_id(repos.status(opts(tmp, apps, stale_minutes=60), None, "x"), "a")[0]["mirror"]
    assert check["result"] == "degraded" and check["evidence"]["age_minutes"] >= 180
    fresh = by_id(repos.status(opts(tmp, apps, stale_minutes=600), None, "x"), "a")[0]["mirror"]
    assert fresh["result"] == "ok"


def test_status_mirror_without_base_branch_is_invalid(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror) + "base_branch: release\n")
    assert by_id(repos.status(opts(tmp, apps), None, "x"), "a")[0]["mirror"]["result"] == "invalid"


def test_status_protection_and_ci_findings(env):
    tmp, apps, creds = env
    mirror, _ = make_mirror(tmp, "a", {})
    pages = healthy_pages("a", "e" * 40, contexts=())
    pages["a/pulls"] = []
    forge = FakeGitea(pages)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        checks = by_id(repos.status(opts(tmp, apps, credentials=str(creds)), None, "x"), "a")[0]
    finally:
        forge.close()
    assert checks["branch_protection"]["result"] == "warn"  # required status not enforced
    assert checks["base_branch"]["result"] == "warn"  # forge ahead of the mirror
    assert checks["ci_observed"]["evidence"]["execution"] == "none_observed"
    assert checks["ci_observed"]["result"] == "ok"  # idle is not unhealthy


def test_status_routes_held_by_operator(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror))
    snapshot = {"health": {}, "inventory": None, "controls": {"codex/a/default": {
        "mode": "paused", "until": "", "reason": "r", "changed_by": "op", "changed_at": "", "revision": 1}}}
    check = by_id(repos.status(opts(tmp, apps), snapshot, ""), "a")[0]["routes_available"]
    assert check["result"] == "degraded" and "reviewer" in check["message"]


# ---- redaction and CLI ------------------------------------------------------------------------
def test_redaction():
    assert repos.redact("https://pub:abc123@host/x.git") == "https://***@host/x.git"
    assert repos.redact("http://host/x?token=abc&y=1") == "http://host/x?token=***&y=1"
    assert repos.redact({"k": ["sk-ant-abcdef"]}) == {"k": ["[redacted]"]}
    assert repos.redact("https://host/x.git") == "https://host/x.git"


def test_cli_json_and_redacted_config(env, capsys):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror, remote=f"https://pub:{TOKEN}@forge.example/team/a.git"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["--routes", str(tmp / "routes.yaml"), "repos", "config", "--app", "a", "--effective",
                  "--apps", str(apps), "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert exc.value.code == 0 and doc["schema"] == repos.SCHEMA
    assert TOKEN not in out and doc["repositories"][0]["config"]["remote"]["value"].startswith("https://***@")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--routes", str(tmp / "routes.yaml"), "repos", "validate", "--all", "--apps", str(apps)])
    assert exc.value.code == 0 and "a: OK" in capsys.readouterr().out


# ---- review fixes (a8e3559) -------------------------------------------------------------------
class Raw:
    """A server that answers every request with `handler(self_handler)` and records headers."""

    def __init__(self, handler):
        self.seen = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.seen.append(dict(self.headers))
                handler(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()


def _json(handler, code, body, headers=()):
    data = json.dumps(body).encode()
    handler.send_response(code)
    for k, v in headers:
        handler.send_header(k, v)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def test_cross_origin_redirect_never_carries_the_token(env):
    tmp, apps, creds = env
    mirror, _ = make_mirror(tmp, "a", {})
    elsewhere = Raw(lambda h: _json(h, 200, {"permissions": {"push": True}}))
    forge = Raw(lambda h: _json(h, 302, {}, [("Location", elsewhere.url + "/stolen")]))
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.url + "/api/v1"))
        doc = repos.status(opts(tmp, apps, credentials=str(creds)), None, "x")
    finally:
        forge.close()
        elsewhere.close()
    check = by_id(doc, "a")[0]["forge"]
    assert check["result"] == "degraded" and "another origin" in check["message"]
    assert elsewhere.seen == []  # the other origin was never contacted, let alone sent the token


def test_same_origin_redirect_is_followed(env):
    tmp, apps, creds = env
    mirror, _ = make_mirror(tmp, "a", {})

    def answer(h):
        if h.path.endswith("/repos/team/a"):
            return _json(h, 301, {}, [("Location", "/api/v1/repos/team/a-renamed")])
        if h.path.endswith("/repos/team/a-renamed"):
            return _json(h, 200, {"permissions": {"pull": True, "push": True}})
        return _json(h, 404, {})

    forge = Raw(answer)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.url + "/api/v1"))
        doc = repos.status(opts(tmp, apps, credentials=str(creds)), None, "x")
    finally:
        forge.close()
    assert by_id(doc, "a")[0]["forge"]["result"] == "ok", by_id(doc, "a")[0]


def test_malformed_ci_dashboard_is_one_repository_invalid(env):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "good.yaml").write_text(contract("good", mirror))
    for name, url in (("bad", "http://[broken"), ("port", "http://ci.example:notaport/")):
        (apps / f"{name}.yaml").write_text(contract(name, mirror).replace(
            "ci: {", f"ci: {{dashboard: {json.dumps(url)}, "))
    for doc in (repos.validate(opts(tmp, apps)), repos.status(opts(tmp, apps), None, "x")):
        assert by_id(doc, "bad")[0]["ci_config"]["result"] == "invalid"
        assert by_id(doc, "port")[0]["ci_config"]["result"] == "invalid"
        assert by_id(doc, "good")[0]["ci_config"]["result"] == "ok"
        assert doc["exit_code"] == 1


def test_unexpected_failure_stays_with_its_repository(env, monkeypatch):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    (apps / "a.yaml").write_text(contract("a", mirror))
    (apps / "b.yaml").write_text(contract("b", mirror))
    real = repos._validate_routes

    def boom(report, app, routes):
        if app.name == "a":
            raise RuntimeError("unexpected")
        return real(report, app, routes)

    monkeypatch.setattr(repos, "_validate_routes", boom)
    doc = repos.validate(opts(tmp, apps))
    assert by_id(doc, "a")[0]["routes"]["result"] == "invalid"
    assert by_id(doc, "b")[1]["result"] == "ok"


@pytest.mark.parametrize("change, result, words", [
    ({"enable_status_check": False}, "warn", "status checks are off"),
    ({"enable_status_check": None}, "unknown", "required status checks"),
    ({"status_check_contexts": None}, "unknown", "required status checks"),
    ({"user_can_push": None}, "unknown", "may push"),
    ({"protected": None}, "unknown", "protection"),
])
def test_protection_reports_only_what_the_forge_said(env, change, result, words):
    tmp, apps, creds = env
    mirror, sha = make_mirror(tmp, "a", {})
    pages = healthy_pages("a", sha)
    branch = pages["a/branches/main"]
    for key, value in change.items():
        if value is None:
            branch.pop(key)
        else:
            branch[key] = value
    forge = FakeGitea(pages)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        check = by_id(repos.status(opts(tmp, apps, credentials=str(creds)), None, "x"), "a")[0]["branch_protection"]
    finally:
        forge.close()
    assert check["result"] == result and words in check["message"], check


@pytest.mark.parametrize("repo_body", [{"archived": False}, {"permissions": {}}, {"permissions": {"push": "yes"}}])
def test_push_access_without_evidence_is_unknown(env, repo_body):
    tmp, apps, creds = env
    mirror, sha = make_mirror(tmp, "a", {})
    pages = healthy_pages("a", sha)
    pages["a"] = repo_body
    forge = FakeGitea(pages)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        check = by_id(repos.status(opts(tmp, apps, credentials=str(creds)), None, "x"), "a")[0]["forge"]
    finally:
        forge.close()
    assert check["result"] == "unknown"


SYNTHETIC = "ghp_" + "Z" * 36  # shaped like a GitHub token; not a real one


def test_names_and_keys_are_redacted(env, capsys):
    tmp, apps, _ = env
    mirror, _ = make_mirror(tmp, "a", {})
    text = contract(SYNTHETIC, mirror) + f"instructions: {{{SYNTHETIC}: [AGENTS.md]}}\n"
    (apps / "a.yaml").write_text(text)
    for action in ("validate", "config"):
        for fmt in ([], ["--json"]):
            with pytest.raises(SystemExit):
                cli.main(["--routes", str(tmp / "routes.yaml"), "repos", action, "--all", "--apps", str(apps), *fmt])
            out = capsys.readouterr()
            assert SYNTHETIC not in out.out + out.err, (action, fmt)
            assert "[redacted]" in out.out
    with pytest.raises(SystemExit) as exc:
        cli.main(["--routes", str(tmp / "routes.yaml"), "repos", "validate", "--app", "sk-ant-" + "Q" * 20,
                  "--apps", str(apps)])
    err = capsys.readouterr().err
    assert exc.value.code == 2 and SYNTHETIC not in err and "Q" * 20 not in err


def test_timeout_bounds_a_slow_response_body(env):
    tmp, apps, creds = env
    mirror, _ = make_mirror(tmp, "a", {})
    stop = threading.Event()

    def drip(h):
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", "100000")
        h.end_headers()
        while not stop.is_set():  # one byte well inside the socket timeout, forever
            try:
                h.wfile.write(b" ")
                h.wfile.flush()
            except OSError:
                return
            time.sleep(0.2)

    forge = Raw(drip)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.url + "/api/v1"))
        started = time.monotonic()
        doc = repos.status(opts(tmp, apps, credentials=str(creds), timeout=1.5), None, "x")
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        forge.close()
    check = by_id(doc, "a")[0]["forge"]
    assert check["result"] == "unknown" and "within" in check["message"]
    assert elapsed < 5, elapsed


# ---- review fixes (edf5529) -------------------------------------------------------------------
@pytest.mark.parametrize("pulls, statuses", [
    ({}, None), (None, None), (False, None), ([1], None),
    ([{"number": 7}], None),                                   # no head commit
    ([{"number": 7, "head": {"sha": "f" * 40}}], {}),
    ([{"number": 7, "head": {"sha": "f" * 40}}], None),
    ([{"number": 7, "head": {"sha": "f" * 40}}], False),
    ([{"number": 7, "head": {"sha": "f" * 40}}], ["x"]),
])
def test_malformed_ci_answers_are_unknown(env, pulls, statuses):
    tmp, apps, creds = env
    mirror, sha = make_mirror(tmp, "a", {})
    pages = healthy_pages("a", sha)
    pages["a/pulls"] = pulls
    pages[f"a/commits/{'f' * 40}/statuses"] = statuses
    forge = FakeGitea(pages)
    try:
        (apps / "a.yaml").write_text(contract("a", mirror, api=forge.api))
        check = by_id(repos.status(opts(tmp, apps, credentials=str(creds)), None, "x"), "a")[0]["ci_observed"]
    finally:
        forge.close()
    assert check["result"] == "unknown", check
    assert check["evidence"].get("execution") != "none_observed"


def test_invalid_utf8_repository_contract_is_that_repository_invalid(env, capsys):
    tmp, apps, _ = env
    bad, _ = make_mirror(tmp, "bad", {})
    work = tmp / "bad-work"
    (work / "pac.yaml").write_bytes(b"version: 1\nreview_rounds: \xff\xfe\n")
    git("add", "-A", cwd=work)
    git("commit", "-qm", "bad", cwd=work)
    git("push", "-q", str(bad), "main", cwd=work)
    good, _ = make_mirror(tmp, "good", {})
    (apps / "bad.yaml").write_text(contract("bad", bad))
    (apps / "good.yaml").write_text(contract("good", good))
    for doc in (repos.config_cmd(opts(tmp, apps, effective=True)), repos.validate(opts(tmp, apps)),
                repos.status(opts(tmp, apps), None, "x")):
        check = by_id(doc, "bad")[0]["repository_contract"]
        assert check["result"] == "invalid" and "UnicodeDecodeError" in check["message"], check
        _, good_repo = by_id(doc, "good")
        assert "invalid" not in [c["result"] for c in good_repo["checks"]], good_repo
        assert doc["command"] == "status" or good_repo["result"] == "ok"
    with pytest.raises(SystemExit) as exc:
        cli.main(["--routes", str(tmp / "routes.yaml"), "repos", "config", "--all", "--effective", "--apps", str(apps)])
    assert exc.value.code == 1 and "good: OK" in capsys.readouterr().out


def _stall(closed: threading.Event, partial: bytes):
    """Send `partial` (a status line without the end of the headers, or nothing), then wait
    until the client shuts the connection down."""

    def handler(h):
        if partial:
            h.wfile.write(partial)
            h.wfile.flush()
        h.connection.settimeout(30)
        try:
            h.rfile.read(1)
        except OSError:
            pass
        closed.set()
    return handler


@pytest.mark.parametrize("partial", [b"", b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"])
def test_deadline_cancels_a_request_stalled_before_its_headers(partial):
    closed = threading.Event()
    server = Raw(_stall(closed, partial))
    try:
        app = repos.App("a", "/m", "r", server.url + "/api/v1", "team", "a")
        started = time.monotonic()
        with pytest.raises(repos.ProbeError) as exc:
            repos.ForgeReader(app, TOKEN, 1.0).get("")
        elapsed = time.monotonic() - started
        assert exc.value.kind == "unreachable" and elapsed < 1.0 + repos.LINGER_SECONDS + 0.5
        # The connection is gone by the time get() returns, not left open for the next probe.
        assert closed.wait(0.5)
        assert not [t for t in threading.enumerate() if t.name == "pac-repos-forge" and t.is_alive()]
    finally:
        server.close()


def test_deadline_cancels_a_request_stalled_after_a_redirect():
    closed = threading.Event()
    stall = _stall(closed, b"HTTP/1.1 200 OK\r\n")

    def handler(h):
        if h.path.endswith("/repos/team/a"):
            return _json(h, 302, {}, [("Location", "/api/v1/repos/team/b"), ("Connection", "close")])
        return stall(h)

    server = Raw(handler)
    try:
        app = repos.App("a", "/m", "r", server.url + "/api/v1", "team", "a")
        with pytest.raises(repos.ProbeError):
            repos.ForgeReader(app, TOKEN, 1.0).get("")
        assert closed.wait(0.5)
        assert len(server.seen) == 2
    finally:
        server.close()


def test_a_connection_opened_after_the_cancel_is_shut_down():
    cancel = repos._Cancel(1.0)
    cancel.cancel()

    class Sock:
        down = False

        def shutdown(self, how):
            Sock.down = True

    with pytest.raises(repos.ProbeError):
        cancel.register(Sock())
    assert Sock.down


# ---- review fix (501d24e): connection setup is cancellable too --------------------------------
def _request_threads():
    return [t for t in threading.enumerate() if t.name == "pac-repos-forge" and t.is_alive()]


def _bounded(fn, timeout):
    """Run fn (a forge GET that must time out); return the seconds the caller waited."""
    started = time.monotonic()
    with pytest.raises(repos.ProbeError) as exc:
        fn()
    assert exc.value.kind == "unreachable"
    return time.monotonic() - started


def test_deadline_during_a_slow_name_lookup(monkeypatch):
    """getaddrinfo cannot be interrupted: the request stops waiting for it at the deadline and
    ends; the lookup may finish in the background, holding no socket and sending nothing."""
    release = threading.Event()
    real = socket.getaddrinfo

    def slow(*a, **kw):
        release.wait(10)
        return real(*a, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    app = repos.App("a", "/m", "r", "http://forge.invalid/api/v1", "team", "a")
    try:
        waited = _bounded(lambda: repos.ForgeReader(app, TOKEN, 0.1).get(""), 0.1)
        assert waited < 0.1 + 0.5, waited  # the request thread ends at once; no linger needed
        assert not _request_threads()
    finally:
        release.set()


def test_deadline_during_a_tcp_connect():
    """A listener whose backlog is full: the kernel drops the SYN, so connect() hangs."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)
    port = listener.getsockname()[1]
    fillers = []
    for _ in range(8):  # fill the accept queue; later connects stall in SYN_SENT
        s = socket.socket()
        s.setblocking(False)
        s.connect_ex(("127.0.0.1", port))
        fillers.append(s)
    time.sleep(0.2)
    probe = socket.socket()
    probe.settimeout(0.5)
    try:
        probe.connect(("127.0.0.1", port))
        stalls = False
    except (TimeoutError, OSError):
        stalls = True
    finally:
        probe.close()
    try:
        if not stalls:
            pytest.skip("this kernel completes connects to a full backlog; cannot stall a TCP connect")
        app = repos.App("a", "/m", "r", f"http://127.0.0.1:{port}/api/v1", "team", "a")
        waited = _bounded(lambda: repos.ForgeReader(app, TOKEN, 0.3).get(""), 0.3)
        assert waited < 0.3 + 0.5, waited
        assert not _request_threads()
    finally:
        for s in fillers:
            s.close()
        listener.close()


def _silent_tls_server(closed: threading.Event):
    """Accepts a connection and never answers the ClientHello: the TLS handshake stalls."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve():
        conn, _ = listener.accept()
        conn.settimeout(30)
        try:
            while conn.recv(4096):
                pass
        except OSError:
            pass
        closed.set()
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return listener


def test_deadline_during_a_tls_handshake():
    closed = threading.Event()
    listener = _silent_tls_server(closed)
    try:
        port = listener.getsockname()[1]
        app = repos.App("a", "/m", "r", f"https://127.0.0.1:{port}/api/v1", "team", "a")
        waited = _bounded(lambda: repos.ForgeReader(app, TOKEN, 0.3).get(""), 0.3)
        assert waited < 0.3 + 0.5, waited
        assert closed.wait(1), "the handshake's connection was left open"
        assert not _request_threads()
    finally:
        listener.close()


@pytest.fixture
def tls_forge(tmp_path, monkeypatch):
    """A local HTTPS forge with a self-signed certificate that the client is made to trust."""
    import ssl

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                    "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key),
                    "-out", str(cert)], check=True, capture_output=True)
    trusting = ssl.create_default_context(cafile=str(cert))
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda *a, **kw: trusting)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))
    server = Raw(lambda h: _json(h, 200, {"permissions": {"pull": True, "push": True}}))
    server.server.socket = server_ctx.wrap_socket(server.server.socket, server_side=True)
    yield server.url.replace("http://", "https://")
    server.close()


def test_https_request_completes_through_the_cancellable_handshake(tls_forge):
    app = repos.App("a", "/m", "r", tls_forge + "/api/v1", "team", "a")
    assert repos.ForgeReader(app, TOKEN, 5).get("") == {"permissions": {"pull": True, "push": True}}


def test_https_refuses_an_untrusted_certificate(tls_forge, monkeypatch):
    import ssl

    monkeypatch.setattr(ssl, "_create_default_https_context", ssl.create_default_context)
    app = repos.App("a", "/m", "r", tls_forge + "/api/v1", "team", "a")
    with pytest.raises(repos.ProbeError) as exc:
        repos.ForgeReader(app, TOKEN, 5).get("")
    assert "CERTIFICATE_VERIFY_FAILED" in str(exc.value)
