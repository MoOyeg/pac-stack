"""The maintenance tools, the secret helper, the deploy filters and tracker naming."""

import hashlib
import importlib.util
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- temporal_prune ------------------------------------------------------------------------
def test_temporal_prune_only_closed_prefixed_runs_past_the_cutoff():
    from temporalio.client import WorkflowExecutionStatus as S

    from pac_tools import temporal_prune as tp

    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    cutoff = tp.cutoff_for(7 * 86400, now)
    assert cutoff == now - timedelta(days=8)
    old = now - timedelta(days=9)
    run = lambda **kw: SimpleNamespace(**{"id": "pac/app/EX-1", "run_id": "r", "status": S.COMPLETED,  # noqa: E731
                                          "close_time": old, **kw})
    assert tp.eligible(run(), cutoff)
    assert not tp.eligible(run(id="other/1"), cutoff)
    assert not tp.eligible(run(status=S.RUNNING), cutoff)
    assert not tp.eligible(run(close_time=now), cutoff)
    assert not tp.eligible(run(run_id=""), cutoff)
    assert tp.eligible(run(id="mine-1"), cutoff, prefixes=("mine-",))
    with pytest.raises(ValueError):
        tp.cutoff_for(60, now)


# ---- branch_cleanup ------------------------------------------------------------------------
class FakeGitea:
    def __init__(self, branches, pulls, ahead):
        self.branches, self.pulls, self.ahead = branches, pulls, ahead

    def call(self, method, path):
        if path.endswith("/compare/main...pac%2Fold") or "compare" in path:
            return {"total_commits": self.ahead.get(path.rsplit("...", 1)[1].replace("%2F", "/"), 0)}
        return {"default_branch": "main"}

    def pages(self, path):
        return self.branches if "/branches" in path else self.pulls


def branch(name, sha="a" * 40, days=10, protected=False):
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return {"name": name, "protected": protected, "commit": {"id": sha, "timestamp": when}}


def test_branch_cleanup_plan():
    from pac_tools import branch_cleanup as bc

    pulls = [{"head": {"ref": "pac/merged", "sha": "m" * 40}, "state": "closed", "merged": True, "number": 4},
             {"head": {"ref": "pac/open", "sha": "o" * 40}, "state": "open", "merged": False, "number": 5}]
    g = FakeGitea([branch("main"), branch("prod"), branch("pac/merged", sha="m" * 40, days=0),
                   branch("pac/open"), branch("pac/young", days=1), branch("pac/ahead"), branch("pac/old"),
                   branch("pac/protected", protected=True)], pulls, {"pac/ahead": 2})
    plan = {name: action for name, action, _ in bc.plan(g, "o/r", 3)}
    assert plan == {"main": "keep", "prod": "keep", "pac/merged": "delete", "pac/open": "keep",
                    "pac/young": "keep", "pac/ahead": "keep", "pac/old": "delete", "pac/protected": "keep"}


def test_branch_cleanup_needs_credentials(monkeypatch):
    from pac_tools import branch_cleanup as bc

    for var in ("GITEA_TOKEN", "GITEA_BASIC", "GITEA_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(SystemExit):
        bc.auth_header()


# ---- repo_sync -----------------------------------------------------------------------------
def test_repo_sync_mirrors_then_fetches(tmp_path):
    from pac_tools import repo_sync

    src = tmp_path / "src"
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q",
                    "--allow-empty", "-m", "one"], check=True)
    creds = tmp_path / "creds"
    creds.write_text("")
    mirror = tmp_path / "mirrors" / "app.git"
    assert repo_sync.sync(str(mirror), str(src), str(creds)) == "cloned"
    assert subprocess.run(["git", "-C", str(mirror), "config", "remote.origin.pushurl"], capture_output=True,
                          text=True).stdout.strip() == "DISABLED"
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q",
                    "--allow-empty", "-m", "two"], check=True)
    assert repo_sync.sync(str(mirror), str(src), str(creds)) == "fetched"
    log = subprocess.run(["git", "-C", str(mirror), "log", "--oneline", "main"], capture_output=True, text=True)
    assert len(log.stdout.splitlines()) == 2


# ---- deploy filters ------------------------------------------------------------------------
def test_deploy_filters():
    f = load("ansible/filter_plugins/pac_stack.py", "pac_stack_filters")
    routes = {"claude/a": {"pools": {"standard": {}, "fable": {}}}, "codex/a": {"pools": {"default": {}}}}
    assert f.pac_pools(routes) == ["claude/a/standard", "claude/a/fable", "codex/a/default"]
    users = f.pac_control_users([{"actor": "owner", "role": "owner"}], ["tok"])
    assert users == [{"actor": "owner", "role": "owner", "token_sha256": hashlib.sha256(b"tok").hexdigest()}]
    with pytest.raises(ValueError):
        f.pac_control_users([{"actor": "a", "role": "owner"}], [])


# ---- secret helper (file backend; Podman stubbed) -----------------------------------------
def test_secret_helper_file_backend(tmp_path, monkeypatch, capsys):
    s = load("ansible/roles/base/files/secret.py", "pac_secret")
    monkeypatch.setattr(s, "ETC", tmp_path)
    podman = {}
    monkeypatch.setattr(s, "podman_value", lambda name: podman.get(name))
    monkeypatch.setattr(s, "podman_set", lambda name, value: podman.get(name) != value and not podman.update({name: value}))
    s.main(["ensure", "db", "--password"])
    first = (tmp_path / "secrets" / "db").read_text()
    assert first.endswith("-Aa1") and podman["db"] == first and capsys.readouterr().out.strip() == "changed"
    s.main(["ensure", "db"])
    assert (tmp_path / "secrets" / "db").read_text() == first and capsys.readouterr().out.strip() == "ok"
    s.main(["compose", "url", "postgres://u:{db}@h/d"])
    assert podman["url"] == f"postgres://u:{first}@h/d"
    assert oct((tmp_path / "secrets" / "db").stat().st_mode & 0o777) == "0o600"
    with pytest.raises(SystemExit):
        s.main(["get", "Bad-Name"])


# ---- tracker names -------------------------------------------------------------------------
def test_tracker_names_map_to_configured_fields_and_statuses(monkeypatch):
    from pac import tracker as t

    fields = {f"customField{i}": {"name": n} for i, n in enumerate(
        ["Legacy ID", "Repository", "Base ref", "Exit criteria", "Readiness (legacy)", "Criteria status",
         "Scope", "Checks", "Run with agents", "Owner decision needed"], 1)}
    answers = {
        "/projects/p": {"id": 7},
        "/projects/7/types": {"_embedded": {"elements": [{"name": "Task item", "id": 3}]}},
        "/work_packages/schemas/7-3": fields,
        "/statuses": {"_embedded": {"elements": [{"name": n, "id": i, "isClosed": n == "Closed"} for i, n in enumerate(
            ["New", "In progress", "In review", "Blocked", "Closed"], 1)]}},
        "/users/me": {"id": 9},
    }
    monkeypatch.setattr(t.Tracker, "_get", lambda self, path, **q: answers[path])
    tr = t.Tracker("http://x", "k", "p", fields={"item_id": "Legacy ID", "readiness": "Readiness (legacy)"},
                   statuses={"Done": "Closed"}, work_type="Task item")
    assert tr.fields["item_id"] == "customField1" and tr.fields[t.READINESS_FIELD] == "customField5"
    assert tr.statuses["Done"] == 5 and "Done" in tr.closed and tr._status("Closed") == "Done"
    with pytest.raises(t.TrackerError):
        t.Tracker("http://x", "k", "p", fields={"nope": "x"})
    with pytest.raises(t.TrackerError, match="fields missing"):
        t.Tracker("http://x", "k", "p", work_type="Task item")


def test_config_git_author_and_tracker_section(tmp_path):
    from pac import config

    path = tmp_path / "routes.yaml"
    path.write_text("git: {author: 'pac <pac@example.org>'}\ntracker: {statuses: {Done: Closed}}\nroutes: {}\n")
    routes = config.load_routes(path)
    assert routes.git_author == "pac <pac@example.org>" and routes.tracker == {"statuses": {"Done": "Closed"}}
    path.write_text("git: {author: nobody}\n")
    with pytest.raises(ValueError):
        config.load_routes(path)
    path.write_text("tracker: {colour: red}\n")
    with pytest.raises(ValueError):
        config.load_routes(path)


def test_python_files_compile():
    for path in ROOT.joinpath("src").rglob("*.py"):
        compile(path.read_text(), str(path), "exec")
    assert sys.version_info >= (3, 11)
