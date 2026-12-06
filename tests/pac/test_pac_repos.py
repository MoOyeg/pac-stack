"""pac.repos: repository validation, status and effective configuration (Phase 3).

Covers offline operation, authentication failure, missing and stale mirrors, insufficient
routes, secret redaction, provenance, and that the forge only ever receives GET. The mirror
is a real bare git repository; the forge is a local HTTP server.
"""

import json
import os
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
