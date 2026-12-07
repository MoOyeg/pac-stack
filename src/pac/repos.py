"""Repository diagnostics: validate an enrolled repository's configuration, report its status,
and show its effective configuration with where each setting came from.

  python -m pac.cli repos validate --all | --app NAME [--json]
  python -m pac.cli repos status   --all | --app NAME [--json] [--stale-minutes 60] [--timeout 10] [--no-router]
  python -m pac.cli repos config   --all | --app NAME [--effective] [--json]

`validate` reads local files only: routes.yaml, the app contracts, and the repository's own
pac.yaml from the local mirror. `status` adds bounded, read-only probes: the mirror's
freshness, the forge (repository access, base branch, branch protection, the newest CI
status), and the router's view of which routes may take work. Nothing here writes: no
installs, pushes, tracker edits or branch-protection changes. The forge is only ever sent GET.

Every check has one result:

  ok        the check passed
  warn      it passed, with something an operator should know
  invalid   the configuration is wrong; fixing it is a configuration change
  degraded  the configuration is fine, but a service answered with a failure
  unknown   the evidence could not be gathered (service unreachable, credentials absent)

Exit codes (the worst result across every repository wins): 0 ok or warn, 1 invalid,
3 degraded, 4 unknown. 2 is a usage error (argparse).
The JSON output's schema is SCHEMA, documented in docs/operations.md.
"""

from __future__ import annotations

import concurrent.futures
import errno
import http.client
import json
import os
import re
import select as io_select
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from pac import config as pac_config
from pac.config import App, Routes

SCHEMA = "pac.repos/1"
RESULTS = ("ok", "warn", "unknown", "degraded", "invalid")  # in rising severity
EXIT = {"ok": 0, "warn": 0, "invalid": 1, "degraded": 3, "unknown": 4}
_SEVERITY = {"ok": 0, "warn": 1, "unknown": 2, "degraded": 3, "invalid": 4}
CONTRACT_MAX_BYTES = 256 * 1024  # a repository's pac.yaml larger than this is refused unread
STALE_MINUTES = 60  # the mirror timer runs every 10 minutes by default (pac_mirror_sync_minutes)
PROBE_TIMEOUT = 10.0  # seconds, per HTTP request and for the router query
PARALLEL = 8  # repositories probed at once


# ---- results ----------------------------------------------------------------------------------
@dataclass
class Check:
    id: str
    result: str
    message: str
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"id": self.id, "result": self.result, "message": redact(self.message), "evidence": redact(self.evidence)}


@dataclass
class Report:
    name: str
    checks: list[Check] = field(default_factory=list)
    config: dict | None = None

    @property
    def result(self) -> str:
        return worst(c.result for c in self.checks)

    def add(self, id: str, result: str, message: str, **evidence) -> Check:
        check = Check(id, result, message, evidence)
        self.checks.append(check)
        return check

    def to_dict(self) -> dict:
        out = {"name": redact(self.name), "result": self.result, "checks": [c.to_dict() for c in self.checks]}
        if self.config is not None:
            out["config"] = redact(self.config)
        return out


def worst(results) -> str:
    return max(results, key=lambda r: _SEVERITY[r], default="ok")


def exit_code(reports: list[Report], errors: list[Check] = ()) -> int:
    return EXIT[worst([r.result for r in reports] + [c.result for c in errors])]


# ---- redaction --------------------------------------------------------------------------------
_USERINFO = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^/@\s:]*)(?::[^/@\s]*)?@", re.IGNORECASE)
# config.SECRET_VALUE recognises a token by its prefix; the token runs on to the next separator.
_SECRET = re.compile(f"(?:{pac_config.SECRET_VALUE.pattern})[^\\s'\",;&@/]*")
_TOKEN_PARAM = re.compile(r"(?i)\b(token|access_token|password|secret|api_key)=([^&\s]+)")


def redact(value):
    """A value with every credential-shaped part replaced: a URL's userinfo, a token query
    parameter, and anything config.SECRET_VALUE recognises. Applied to all output."""
    if isinstance(value, str):
        value = _USERINFO.sub(lambda m: f"{m['scheme']}{'***' if m['user'] else ''}@", value)
        value = _TOKEN_PARAM.sub(lambda m: f"{m[1]}=***", value)
        return _SECRET.sub("[redacted]", value)
    if isinstance(value, dict):
        return {redact(k): redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


# ---- loading ----------------------------------------------------------------------------------
@dataclass
class Enrolled:
    """One app contract file: the loaded App, or why it could not be loaded."""
    name: str
    path: Path
    app: App | None = None
    raw: dict = field(default_factory=dict)
    error: str = ""


def enrolled(directory) -> list[Enrolled]:
    """Every contract in the apps directory, each loaded on its own: one bad file does not hide
    the others (pac.config.load_apps stops at the first)."""
    out = []
    for path in sorted(Path(directory).glob("*.yaml")):
        entry = Enrolled(path.stem, path)
        try:
            entry.raw = yaml.safe_load(path.read_text()) or {}
            entry.app = pac_config.load_app(path)
            entry.name = entry.app.name
        except Exception as exc:  # noqa: BLE001 - reported as an invalid contract
            entry.error = f"{type(exc).__name__}: {exc}"
            if isinstance(entry.raw, dict) and entry.raw.get("repository"):
                entry.name = str(entry.raw["repository"])
        out.append(entry)
    return out


def select(entries: list[Enrolled], app: str | None) -> list[Enrolled]:
    if app is None:
        return entries
    chosen = [e for e in entries if e.name == app]
    if not chosen:
        raise LookupError(f"no app contract for repository {app!r} ({', '.join(e.name for e in entries) or 'none enrolled'})")
    return chosen


def _git(mirror: str, *args: str, timeout: float = 30, raw: bool = False) -> subprocess.CompletedProcess:
    """git on the mirror. Text output is decoded leniently (ref names and sizes are ASCII);
    `raw` returns bytes, for repository content that must be decoded strictly by the caller."""
    # The mirror is the coordinator's own bare clone: name it, never discover a repository.
    cmd = ["git", "--git-dir", mirror, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args]
    text = {} if raw else {"text": True, "errors": "replace"}
    try:
        return subprocess.run(cmd, check=False, capture_output=True, timeout=timeout, **text)
    except subprocess.TimeoutExpired:
        empty = b"" if raw else ""
        return subprocess.CompletedProcess(cmd, 124, empty, empty)


@dataclass
class RepoContract:
    """The repository's own pac.yaml on the mirror's base branch: state is 'absent', 'present',
    'invalid' or 'unavailable' (no mirror, or the base branch is missing from it)."""
    state: str
    commit: str = ""
    data: dict = field(default_factory=dict)
    error: str = ""


def repository_contract(app: App) -> RepoContract:
    """Read pac.yaml at the tip of the base branch in the local mirror. A run reads it from its
    own checkout at the item's base commit; the branch tip is what the next run would start from."""
    if not (Path(app.mirror) / "HEAD").is_file():
        return RepoContract("unavailable", error=f"no mirror at {app.mirror}")
    ref = f"refs/heads/{app.base_branch}"
    head = _git(app.mirror, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if head.returncode != 0:
        return RepoContract("unavailable", error=f"the mirror has no branch {app.base_branch!r}")
    commit = head.stdout.strip()
    size = _git(app.mirror, "cat-file", "-s", f"{commit}:pac.yaml")
    if size.returncode != 0:
        return RepoContract("absent", commit)
    if not size.stdout.strip().isdigit() or int(size.stdout.strip()) > CONTRACT_MAX_BYTES:
        return RepoContract("invalid", commit, error=f"pac.yaml is larger than {CONTRACT_MAX_BYTES} bytes")
    blob = _git(app.mirror, "cat-file", "blob", f"{commit}:pac.yaml", raw=True)
    if blob.returncode != 0:
        return RepoContract("unavailable", commit, error="pac.yaml could not be read from the mirror")
    try:
        data = yaml.safe_load(blob.stdout.decode("utf-8")) or {}
        if not isinstance(data, dict):
            raise TypeError("pac.yaml is not a mapping")
        app.merged(data)
    except Exception as exc:  # noqa: BLE001 - untrusted repository content
        return RepoContract("invalid", commit, error=f"{type(exc).__name__}: {exc}")
    return RepoContract("present", commit, data)


# ---- effective configuration with provenance -------------------------------------------------
# App field -> its key path in the host's contract, and in the repository's pac.yaml when the
# repository may override it (App.merged). `truthy`: the repository's value applies only if non-empty.
FIELDS = {
    "name": (("repository",), None), "mirror": (("mirror",), None), "remote": (("remote",), None),
    "forge_api": (("forge", "api"), None), "forge_owner": (("forge", "owner"), None),
    "forge_repo": (("forge", "repo"), None),
    "base_branch": (("base_branch",), ("base_branch",)), "plan_root": (("plan_root",), ("plan_root",)),
    "instructions": (("instructions",), ("instructions",)), "dispositions": (("dispositions",), ("dispositions",)),
    "ci_status": (("ci", "required_status"), ("ci", "required_status")),
    "ci_wait_minutes": (("ci", "wait_minutes"), ("ci", "wait_minutes")),
    "ci_dashboard": (("ci", "dashboard"), None), "ci_label_prefix": (("ci", "label_prefix"), None),
    "branch_prefix": (("publish", "branch_prefix"), ("publish", "branch_prefix")),
    "pr_title": (("publish", "pr_title"), ("publish", "pr_title")),
    "agents": (("agents",), ("agents",)), "review_rounds": (("review_rounds",), ("review_rounds",)),
    "max_turns": (("max_turns",), ("max_turns",)), "scout_tool_calls": (("scout_tool_calls",), ("scout_tool_calls",)),
}
TRUTHY = {"instructions", "dispositions", "agents"}


def _has(data: dict, path: tuple) -> bool:
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return False
        data = data[key]
    return True


def _get(data: dict, path: tuple):
    for key in path:
        data = data[key]
    return data


def effective_config(entry: Enrolled, contract: RepoContract | None) -> tuple[App, dict]:
    """The App a run would use, and {field: {value, source}} where source is 'default',
    'host:<contract file>' or 'repository:pac.yaml@<commit>'. No contract → the host's alone."""
    app = entry.app
    use_repo = contract is not None and contract.state == "present"
    merged = app.merged(contract.data) if use_repo else app
    values = merged.to_dict()
    out = {}
    for name, (host_path, repo_path) in FIELDS.items():
        source = f"host:{entry.path}" if _has(entry.raw, host_path) else "default"
        if use_repo and repo_path and _has(contract.data, repo_path) \
                and (name not in TRUTHY or _get(contract.data, repo_path)):
            source = f"repository:pac.yaml@{contract.commit[:12]}"
        out[name] = {"value": values[name], "source": source}
    return merged, out


# ---- validation -------------------------------------------------------------------------------
def _resolve(routes: Routes, specs) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """(candidates as (route, login), specs resolving to nothing, specs that are malformed)."""
    found, empty, bad = [], [], []
    for spec in specs:
        try:
            pairs = routes.resolve(spec)
        except ValueError as exc:
            bad.append(f"{spec}: {exc}")
            continue
        if not pairs:
            empty.append(spec)
        for pool, _model in pairs:
            found.append((pool.route, f"{pool.cli}/{pool.account}"))
    return found, empty, bad


def independent_reviewers(implementers: list[tuple[str, str]], reviewers: list[tuple[str, str]]) -> dict[str, list[str]]:
    """For each implementer login, the reviewer routes a run may use after it: the workflow
    excludes the implementer's own login (cli/account) from the review."""
    return {login: sorted({r for r, rl in reviewers if rl != login}) for _route, login in implementers}


def guarded(report: Report, id: str, result: str, fn, *args):
    """Run one stage of a repository's checks. An exception it did not expect (malformed
    configuration, a forge answer of the wrong shape) becomes that repository's `result` under
    `id`, and the other repositories are still reported. Returns fn's value, or None."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        report.add(id, result, f"{id}: could not be checked ({type(exc).__name__}: {exc})")
        return None


def validate_entry(entry: Enrolled, routes: Routes | None) -> Report:
    report = Report(entry.name)
    guarded(report, "validation", "invalid", _validate_entry, report, entry, routes)
    return report


def _validate_entry(report: Report, entry: Enrolled, routes: Routes | None) -> None:
    if entry.app is None:
        report.add("contract", "invalid", f"the app contract does not load: {entry.error}", file=str(entry.path))
        return
    report.add("contract", "ok", "the app contract loads", file=str(entry.path))
    contract = repository_contract(entry.app)
    if contract.state == "present":
        report.add("repository_contract", "ok", f"the repository's pac.yaml applies (base branch at {contract.commit[:12]})",
                   commit=contract.commit)
    elif contract.state == "absent":
        report.add("repository_contract", "ok", "the repository has no pac.yaml; the host's contract applies",
                   commit=contract.commit)
    elif contract.state == "invalid":
        report.add("repository_contract", "invalid", f"the repository's pac.yaml is unusable: {contract.error}",
                   commit=contract.commit)
    else:
        report.add("repository_contract", "unknown",
                   f"the repository's pac.yaml could not be read: {contract.error}; the host's contract is shown")
    app, provenance = effective_config(entry, contract)
    if provenance["ci_status"]["source"].startswith("repository:") and entry.app.ci_status and not app.ci_status:
        report.add("ci_override", "warn", "the repository's pac.yaml removes the required CI status the host set",
                   host=entry.app.ci_status)
    if routes is None:
        report.add("routes", "unknown", "routes.yaml did not load; routes cannot be checked")
    else:
        guarded(report, "routes", "invalid", _validate_routes, report, app, routes)
    guarded(report, "ci_config", "invalid", _validate_ci, report, app)


def _validate_routes(report: Report, app: App, routes: Routes) -> None:
    resolved = {}
    for role in ("implementer", "reviewer", "scout"):
        specs = app.agents.get(role, [])
        found, empty, bad = _resolve(routes, specs)
        resolved[role] = found
        evidence = {"specs": list(specs), "routes": sorted({r for r, _ in found}), "unresolved": empty, "malformed": bad}
        if bad:
            report.add(f"routes.{role}", "invalid", f"{role}: malformed route specs: {'; '.join(bad)}", **evidence)
        elif not specs and role == "scout":
            report.add(f"routes.{role}", "ok", "scout: none configured", **evidence)
        elif not found:
            report.add(f"routes.{role}", "invalid", f"{role}: no route in routes.yaml serves {', '.join(specs) or 'an empty order'}",
                       **evidence)
        elif empty:
            report.add(f"routes.{role}", "warn", f"{role}: {', '.join(empty)} resolve to no route; the others do", **evidence)
        else:
            report.add(f"routes.{role}", "ok", f"{role}: {len(evidence['routes'])} route(s)", **evidence)
    if not resolved["implementer"] or not resolved["reviewer"]:
        return
    after = independent_reviewers(resolved["implementer"], resolved["reviewer"])
    lacking = sorted(login for login, reviewers in after.items() if not reviewers)
    if len(lacking) == len(after):
        report.add("reviewer_independence", "invalid",
                   "no reviewer route uses a different account from the implementer's: every review would be exhausted",
                   implementer_logins=sorted(after), lacking=lacking)
    elif lacking:
        report.add("reviewer_independence", "warn",
                   f"after an implementation on {', '.join(lacking)}, no reviewer route uses a different account",
                   implementer_logins=sorted(after), lacking=lacking)
    else:
        report.add("reviewer_independence", "ok", "every implementer account has an independent reviewer route",
                   implementer_logins=sorted(after))


def _validate_ci(report: Report, app: App) -> None:
    problems = []
    if app.ci_wait_minutes < 1:
        problems.append("ci.wait_minutes must be at least 1")
    if app.ci_dashboard:
        try:
            parts = urllib.parse.urlsplit(app.ci_dashboard)
            _ = parts.port  # raises ValueError on a malformed port
            ok = parts.scheme in ("http", "https") and bool(parts.hostname)
        except ValueError:
            ok = False
        if not ok:
            problems.append("ci.dashboard must be an http(s) URL")
    if problems:
        report.add("ci_config", "invalid", "; ".join(problems))
    elif not app.ci_status:
        report.add("ci_config", "warn", "no required CI status: runs publish without waiting for CI")
    else:
        report.add("ci_config", "ok", f"runs wait up to {app.ci_wait_minutes} min for {app.ci_status!r}",
                   required_status=app.ci_status, dashboard=app.ci_dashboard)


# ---- status probes ----------------------------------------------------------------------------
def mirror_check(report: Report, app: App, stale_minutes: int, now: float | None = None) -> str:
    """Local: the mirror exists, has the base branch, and was fetched recently. Returns the
    base branch's commit in the mirror ('' when unknown)."""
    mirror = Path(app.mirror)
    if not (mirror / "HEAD").is_file():
        report.add("mirror", "degraded", f"no mirror at {app.mirror}: pac-repo-sync has not cloned it", path=app.mirror)
        return ""
    stamps = [p.stat().st_mtime for p in (mirror / "FETCH_HEAD", mirror / "HEAD") if p.is_file()]
    fetched = max(stamps)  # FETCH_HEAD is rewritten on every fetch; a fresh clone has only HEAD
    age = int(((now or time.time()) - fetched) // 60)
    at = datetime.fromtimestamp(fetched, timezone.utc).isoformat(timespec="seconds")
    head = _git(app.mirror, "rev-parse", "--verify", "--quiet", f"refs/heads/{app.base_branch}^{{commit}}")
    commit = head.stdout.strip() if head.returncode == 0 else ""
    evidence = {"path": app.mirror, "fetched_at": at, "age_minutes": age, "stale_after_minutes": stale_minutes,
                "base_branch": app.base_branch, "base_commit": commit}
    if not commit:
        report.add("mirror", "invalid", f"the mirror has no branch {app.base_branch!r}", **evidence)
    elif age > stale_minutes:
        report.add("mirror", "degraded", f"the mirror was last fetched {age} min ago (stale after {stale_minutes})", **evidence)
    else:
        report.add("mirror", "ok", f"fetched {age} min ago; {app.base_branch} at {commit[:12]}", **evidence)
    return commit


class ProbeError(Exception):
    """kind: 'auth' (401/403), 'missing' (404), 'http' (another status), 'unreachable'."""

    def __init__(self, kind: str, message: str, status: int = 0):
        super().__init__(message)
        self.kind, self.status = kind, status


def read_token(credentials_file: str) -> str:
    """The token in a git-credentials file (one URL, user:token@host), as pac.forge reads it."""
    url = Path(credentials_file).read_text().split()[0]
    password = urllib.parse.urlsplit(url).password
    if not password:
        raise ValueError("the credentials file holds no token")
    return urllib.parse.unquote(password)


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(parts.scheme.lower())


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the origin the request went to. urllib would otherwise carry the
    Authorization header (the publisher's token) to wherever the forge, or anyone in the path,
    points it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(req.full_url):
            raise ProbeError("http", f"refused a redirect to another origin ({_origin(newurl)[1]}): "
                             "the credentials are not sent there", code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


RESPONSE_MAX_BYTES = 4 * 1024 * 1024
LINGER_SECONDS = 1.0  # after a cancel, how long to wait for the request's thread to end
POLL_SECONDS = 0.05  # how often connection setup looks for a cancel


class _Cancel:
    """One request's deadline and the sockets it has opened, so the deadline can end it at any
    stage. Connection setup is done here, not by http.client, so that it can be cancelled too:
    the name lookup is waited for on its own thread (getaddrinfo cannot be interrupted; at the
    deadline it is abandoned, holding no socket and having sent nothing to the forge); each
    socket is registered before it connects; the TCP connect and the TLS handshake run
    non-blocking and look for a cancel every POLL_SECONDS. After that, the headers, a redirect
    and the body are ended by shutting the registered sockets down."""

    def __init__(self, timeout: float):
        self.lock = threading.Lock()
        self.cancelled = False
        self.sockets: list = []
        self.deadline = time.monotonic() + timeout

    def check(self) -> float:
        """Raise if cancelled or past the deadline; else the seconds left."""
        left = self.deadline - time.monotonic()
        if self.cancelled or left <= 0:
            raise ProbeError("unreachable", "cancelled at the deadline")
        return left

    def resolve(self, host: str, port: int) -> list:
        box: dict = {}
        done = threading.Event()

        def lookup():
            try:
                box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                box["error"] = exc
            done.set()

        threading.Thread(target=lookup, name="pac-repos-dns", daemon=True).start()
        while not done.wait(min(POLL_SECONDS, self.check())):
            pass
        if "error" in box:
            raise box["error"]
        return box["infos"]

    def open_tcp(self, host: str, port: int, timeout: float) -> socket.socket:
        """A connected TCP socket, registered before it connects. Tries each address in turn."""
        error: OSError | None = None
        for family, kind, proto, _name, addr in self.resolve(host, port):
            sock = socket.socket(family, kind, proto)
            try:
                self.register(sock)
                sock.setblocking(False)
                code = sock.connect_ex(addr)
                while code in (errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK):
                    _, writable, _ = io_select.select([], [sock], [], min(POLL_SECONDS, self.check()))
                    if writable:
                        code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if code:
                    raise OSError(code, os.strerror(code))
                sock.settimeout(timeout)
                return sock
            except OSError as exc:
                sock.close()
                error = exc
            except ProbeError:
                sock.close()
                raise
        raise error or OSError(f"no address for {host}")

    def handshake(self, context, sock: socket.socket, hostname: str, timeout: float):
        """TLS over a connected socket, non-blocking so a cancel can end it."""
        tls = context.wrap_socket(sock, server_hostname=hostname, do_handshake_on_connect=False)
        self.register(tls)
        tls.setblocking(False)
        while True:
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                io_select.select([tls], [], [], min(POLL_SECONDS, self.check()))
            except ssl.SSLWantWriteError:
                io_select.select([], [tls], [], min(POLL_SECONDS, self.check()))
        tls.settimeout(timeout)
        return tls

    def register(self, sock) -> None:
        with self.lock:
            self.sockets.append(sock)
            if not self.cancelled:
                return
        _shutdown(sock)
        raise ProbeError("unreachable", "cancelled at the deadline")

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            sockets = list(self.sockets)
        for sock in sockets:
            _shutdown(sock)

    def close_all(self) -> None:
        """The request is over, however it ended: no connection it opened outlives it."""
        with self.lock:
            self.cancelled = True
            sockets, self.sockets = list(self.sockets), []
        for sock in sockets:
            _shutdown(sock)
            try:
                sock.close()
            except OSError:
                pass


def _shutdown(sock) -> None:
    # Not close(): a reader blocked on the socket's buffered file holds its lock. shutdown()
    # takes no lock and ends any blocked connect, send or receive.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _opener(cancel: _Cancel):
    """urllib with same-origin redirects only, whose every connection registers with `cancel`."""

    class Tracked(http.client.HTTPConnection):
        def connect(self):
            self.sock = cancel.open_tcp(self.host, self.port, self.timeout)
            if self._tunnel_host:  # a proxy from the environment, as urllib would use
                self._tunnel()

    class TrackedTLS(http.client.HTTPSConnection):
        def connect(self):
            sock = cancel.open_tcp(self.host, self.port, self.timeout)
            if self._tunnel_host:
                self.sock = sock
                self._tunnel()
            hostname = self._tunnel_host or self.host
            self.sock = cancel.handshake(self._context, sock, hostname, self.timeout)

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Tracked, req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(TrackedTLS, req, context=self._context)

    return urllib.request.build_opener(HTTP, HTTPS, _SameOriginRedirects)


class ForgeReader:
    """Gitea's API, read-only: GET and nothing else. Each request, the response body included,
    ends within `timeout` seconds of wall-clock time; redirects stay on the forge's origin."""

    def __init__(self, app: App, token: str, timeout: float):
        self.base = f"{app.forge_api}/repos/{urllib.parse.quote(app.forge_owner)}/{urllib.parse.quote(app.forge_repo)}"
        self.token, self.timeout = token, timeout

    def get(self, path: str):
        """The request runs on its own thread. At the deadline every connection it opened is shut
        down, whatever stage it is in, and the thread is given LINGER_SECONDS to end before the
        caller moves on: a socket timeout bounds each read, not a response that keeps trickling in."""
        box: dict = {}
        cancel = _Cancel(self.timeout)

        def fetch():
            try:
                box["value"] = self._get(path, cancel)
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                box["error"] = exc
            finally:
                cancel.close_all()

        worker = threading.Thread(target=fetch, name="pac-repos-forge", daemon=True)
        worker.start()
        worker.join(self.timeout)
        if worker.is_alive():
            cancel.cancel()
            worker.join(LINGER_SECONDS)
            raise ProbeError("unreachable", f"GET {path}: no complete answer within {self.timeout:.0f}s")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def _get(self, path: str, cancel: _Cancel):
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers={"Authorization": "token " + self.token, "Accept": "application/json"})
        try:
            with _opener(cancel).open(req, timeout=self.timeout) as r:
                return json.loads(r.read(RESPONSE_MAX_BYTES) or b"null")
        except ProbeError:
            raise
        except urllib.error.HTTPError as exc:
            kind = "auth" if exc.code in (401, 403) else "missing" if exc.code == 404 else "http"
            raise ProbeError(kind, f"GET {path}: HTTP {exc.code}", exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise ProbeError("unreachable", f"GET {path}: {type(reason).__name__}: {reason}") from None
        except ValueError as exc:
            raise ProbeError("http", f"GET {path}: not JSON ({exc})") from None


def _probe_failed(report: Report, id: str, exc: ProbeError, what: str) -> None:
    if exc.kind == "auth":
        report.add(id, "degraded", f"{what}: the forge refused the credentials ({exc})", status=exc.status)
    elif exc.kind == "unreachable":
        report.add(id, "unknown", f"{what}: the forge could not be reached ({exc})")
    else:
        report.add(id, "degraded", f"{what}: {exc}", status=exc.status)


def forge_checks(report: Report, app: App, token: str | None, timeout: float, mirror_commit: str) -> None:
    if token is None:
        report.add("forge", "unknown", "no forge credentials available; forge checks skipped")
        return
    forge = ForgeReader(app, token, timeout)
    try:
        repo = forge.get("")
    except ProbeError as exc:
        if exc.kind == "missing":
            report.add("forge", "invalid", f"the forge has no repository {app.forge_owner}/{app.forge_repo} "
                       "(or these credentials cannot see it)", status=404)
        else:
            _probe_failed(report, "forge", exc, "repository")
        return
    repo = repo if isinstance(repo, dict) else {}
    perms = repo.get("permissions") if isinstance(repo.get("permissions"), dict) else {}
    evidence = {"repository": f"{app.forge_owner}/{app.forge_repo}", "pull": perms.get("pull"),
                "push": perms.get("push"), "archived": repo.get("archived")}
    if repo.get("archived") is True:
        report.add("forge", "invalid", "the repository is archived on the forge", **evidence)
    elif not isinstance(perms.get("push"), bool):
        report.add("forge", "unknown", "the forge did not report the publisher account's permissions", **evidence)
    elif not perms["push"]:
        report.add("forge", "degraded", "the publisher account cannot push to the repository", **evidence)
    else:
        report.add("forge", "ok", "the publisher account can read and push", **evidence)
    try:
        branch = forge.get(f"/branches/{urllib.parse.quote(app.base_branch, safe='')}")
    except ProbeError as exc:
        if exc.kind == "missing":
            report.add("base_branch", "invalid", f"the forge has no branch {app.base_branch!r}")
        else:
            _probe_failed(report, "base_branch", exc, "base branch")
        return
    forge_commit = ((branch or {}).get("commit") or {}).get("id") or ""
    if mirror_commit and forge_commit and mirror_commit != forge_commit:
        report.add("base_branch", "warn", f"{app.base_branch}: the forge is at {forge_commit[:12]}, the mirror at "
                   f"{mirror_commit[:12]} (the next sync catches up)", forge_commit=forge_commit, mirror_commit=mirror_commit)
    else:
        report.add("base_branch", "ok", f"{app.base_branch} at {forge_commit[:12] or '?'}", forge_commit=forge_commit)
    _protection_check(report, app, branch if isinstance(branch, dict) else {})
    _ci_observed(report, app, forge)


def _protection_check(report: Report, app: App, branch: dict) -> None:
    """Only what the forge reported counts: a field that is absent or of the wrong type is
    unknown, never assumed. Gitea enforces status_check_contexts only when enable_status_check
    is true."""
    protected, can_push = branch.get("protected"), branch.get("user_can_push")
    enabled = branch.get("enable_status_check")
    contexts = branch.get("status_check_contexts")
    contexts = list(contexts) if isinstance(contexts, list) else None
    evidence = {"protected": protected, "status_checks": enabled, "required_contexts": contexts,
                "required_approvals": branch.get("required_approvals"),
                "publisher_can_push": can_push, "publisher_can_merge": branch.get("user_can_merge")}
    if not isinstance(protected, bool):
        report.add("branch_protection", "unknown", "the forge did not report the branch's protection", **evidence)
    elif not protected:
        report.add("branch_protection", "warn", f"{app.base_branch} is not protected: anyone with write access can push to it",
                   **evidence)
    elif not isinstance(can_push, bool):
        report.add("branch_protection", "unknown",
                   "the forge did not report whether the publisher account may push to the branch", **evidence)
    elif can_push:
        report.add("branch_protection", "warn", f"the publisher account may push to {app.base_branch} directly", **evidence)
    elif not app.ci_status:
        report.add("branch_protection", "ok", f"{app.base_branch} is protected", **evidence)
    elif not isinstance(enabled, bool) or contexts is None:
        report.add("branch_protection", "unknown",
                   "the forge did not report the branch's required status checks", **evidence)
    elif not enabled:
        report.add("branch_protection", "warn", f"protected, but status checks are off: {app.ci_status!r} is not enforced",
                   **evidence)
    elif app.ci_status not in contexts:
        report.add("branch_protection", "warn", f"protected, but {app.ci_status!r} is not a required status check", **evidence)
    else:
        report.add("branch_protection", "ok", f"{app.base_branch} is protected and requires {app.ci_status!r}", **evidence)


def _ci_observed(report: Report, app: App, forge: ForgeReader) -> None:
    """Observed execution, kept apart from configuration: the newest status under the required
    context on the most recently updated pull request. None observed is not a failure."""
    if not app.ci_status:
        report.add("ci_observed", "ok", "no required CI status configured; nothing to observe")
        return
    try:
        pulls = forge.get("/pulls?state=all&sort=recentupdate&limit=1")
        if not isinstance(pulls, list) or not all(isinstance(x, dict) for x in pulls):
            report.add("ci_observed", "unknown", "the forge's pull request list was not in the expected form")
            return
        if not pulls:
            report.add("ci_observed", "ok", "no pull requests yet: CI has not been exercised (configuration only)",
                       execution="none_observed")
            return
        pull = pulls[0]
        head = pull.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            report.add("ci_observed", "unknown", "the forge did not report the pull request's head commit")
            return
        listed = forge.get(f"/commits/{sha}/statuses?limit=50")
        if not isinstance(listed, list) or not all(isinstance(x, dict) for x in listed):
            report.add("ci_observed", "unknown", "the forge's commit status list was not in the expected form")
            return
        statuses = [s for s in listed if s.get("context") == app.ci_status]
    except ProbeError as exc:
        _probe_failed(report, "ci_observed", exc, "CI status")
        return
    evidence = {"pull_request": pull.get("number"), "head": sha}
    if not statuses:
        report.add("ci_observed", "warn", f"pull request #{pull.get('number')} has no {app.ci_status!r} status",
                   execution="missing", **evidence)
        return
    newest = max(statuses, key=lambda s: int(s.get("id") or 0))
    state = newest.get("status") or newest.get("state") or ""
    evidence.update(state=state, updated_at=newest.get("updated_at") or newest.get("created_at") or "")
    result = "ok" if state in ("success", "failure", "pending") else "warn"  # a failed build is CI working
    report.add("ci_observed", result, f"newest {app.ci_status!r}: {state} on pull request #{pull.get('number')}",
               execution="observed", **evidence)


def route_checks(report: Report, app: App, routes: Routes, snapshot: dict | None, reason: str) -> None:
    """Which of the app's routes may take work now, from the router's state. A role with no open
    route is degraded; no router is unknown, never healthy."""
    from pac import route_control as rc

    if snapshot is None:
        report.add("routes_available", "unknown", f"route availability unknown: {reason}")
        return
    now = datetime.now(timezone.utc)
    found = {role: _resolve(routes, app.agents.get(role, []))[0] for role in ("implementer", "reviewer")}
    gates = {role: rc.gate(sorted({r for r, _ in found[role]}), snapshot, now) for role in found}
    open_impl = [(r, l) for r, l in found["implementer"] if r in gates["implementer"]["open"]]
    open_rev = [(r, l) for r, l in found["reviewer"] if r in gates["reviewer"]["open"]]
    independent = {l: rs for l, rs in independent_reviewers(open_impl, open_rev).items() if rs}
    evidence = {role: {"open": g["open"], "blocked": {r: b["code"] for r, b in g["blocked"].items()}}
                for role, g in gates.items()}
    if not open_impl:
        report.add("routes_available", "degraded", "no implementer route may take work now", **evidence)
    elif not independent:
        report.add("routes_available", "degraded", "no independent reviewer route may take work now", **evidence)
    elif gates["implementer"]["blocked"] or gates["reviewer"]["blocked"]:
        report.add("routes_available", "warn", "some routes are held; others are open", **evidence)
    else:
        report.add("routes_available", "ok", "every configured route is open", **evidence)


# ---- commands ---------------------------------------------------------------------------------
@dataclass
class Options:
    apps: str
    routes: str
    app: str | None = None  # None = all
    effective: bool = False
    stale_minutes: int = STALE_MINUTES
    timeout: float = PROBE_TIMEOUT
    credentials: str | None = None
    router: bool = True


def _load(opts: Options) -> tuple[Routes | None, list[Check], list[Enrolled]]:
    errors = []
    try:
        routes = pac_config.load_routes(opts.routes)
    except Exception as exc:  # noqa: BLE001
        routes = None
        errors.append(Check("routes_file", "invalid", f"{opts.routes} does not load: {type(exc).__name__}: {exc}"))
    if not Path(opts.apps).is_dir():
        errors.append(Check("apps_dir", "invalid", f"{opts.apps} is not a directory"))
        return routes, errors, []
    return routes, errors, select(enrolled(opts.apps), opts.app)


def validate(opts: Options) -> dict:
    routes, errors, entries = _load(opts)
    return _document("validate", [validate_entry(e, routes) for e in entries], errors)


def config_cmd(opts: Options) -> dict:
    _routes, errors, entries = _load(opts)
    reports = []
    for entry in entries:
        report = Report(entry.name)
        guarded(report, "config", "invalid", _config_entry, report, entry, opts.effective)
        reports.append(report)
    return _document("config", reports, errors)


def _config_entry(report: Report, entry: Enrolled, effective: bool) -> None:
    if entry.app is None:
        report.add("contract", "invalid", f"the app contract does not load: {entry.error}", file=str(entry.path))
        return
    contract = repository_contract(entry.app) if effective else None
    if contract is not None and contract.state in ("invalid", "unavailable"):
        report.add("repository_contract", "invalid" if contract.state == "invalid" else "unknown",
                   f"the repository's pac.yaml is not applied: {contract.error}")
    _app, report.config = effective_config(entry, contract)
    report.add("contract", "ok", "effective configuration" if effective else "host configuration")


def status(opts: Options, snapshot: dict | None = None, snapshot_reason: str = "") -> dict:
    """Validation plus the probes. `snapshot` is the router's route_state, fetched once by the caller."""
    routes, errors, entries = _load(opts)
    token, token_reason = None, ""
    if opts.credentials:
        try:
            token = read_token(opts.credentials)
        except (OSError, ValueError, IndexError) as exc:
            token_reason = f"{type(exc).__name__}"
    if token is None:
        errors.append(Check("forge_credentials", "unknown",
                            f"forge credentials unavailable ({token_reason or 'none given'}); forge checks skipped"))

    def one(entry: Enrolled) -> Report:
        report = validate_entry(entry, routes)
        if entry.app is None:
            return report
        try:
            app, _ = effective_config(entry, repository_contract(entry.app))
        except Exception:  # noqa: BLE001 - already reported by validation; probe the host's contract
            app = entry.app
        commit = guarded(report, "mirror", "unknown", mirror_check, report, app, opts.stale_minutes) or ""
        guarded(report, "forge_probe", "unknown", forge_checks, report, app, token, opts.timeout, commit)
        if routes is not None:
            guarded(report, "routes_available", "unknown", route_checks, report, app, routes, snapshot, snapshot_reason)
        return report

    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        reports = list(pool.map(one, entries))
    return _document("status", reports, errors)


def _document(command: str, reports: list[Report], errors: list[Check]) -> dict:
    counts = {r: 0 for r in RESULTS}
    for report in reports:
        counts[report.result] += 1
    return {"schema": SCHEMA, "command": command,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "result": worst([r.result for r in reports] + [c.result for c in errors]),
            "exit_code": exit_code(reports, errors),
            "summary": counts, "errors": [c.to_dict() for c in errors],
            "repositories": [r.to_dict() for r in reports]}


MARK = {"ok": "ok  ", "warn": "WARN", "invalid": "INVALID", "degraded": "DEGRADED", "unknown": "UNKNOWN"}


def render(doc: dict) -> str:
    """Human-readable output: one line per repository, then one per check that is not ok
    (every check for a single repository)."""
    lines = [f"{MARK[e['result']]} {e['message']}" for e in doc["errors"]]
    single = len(doc["repositories"]) == 1
    for repo in doc["repositories"]:
        lines.append(f"{repo['name']}: {repo['result'].upper()}")
        for check in repo["checks"]:
            if single or check["result"] != "ok":
                lines.append(f"  {MARK[check['result']]:8s} {check['id']:22s} {check['message']}")
        for name, item in (repo.get("config") or {}).items():
            lines.append(f"  {name:18s} {json.dumps(item['value'])}  [{item['source']}]")
    counts = ", ".join(f"{n} {r}" for r, n in doc["summary"].items() if n)
    n = len(doc["repositories"])
    lines.append(f"{doc['command']}: {n} {'repository' if n == 1 else 'repositories'} ({counts or 'none'}); "
                 f"exit {doc['exit_code']}")
    return "\n".join(lines)


async def router_snapshot(routes_path: str, timeout: float) -> tuple[dict | None, str]:
    """The router's route_state, or (None, why not). Bounded by `timeout` in all."""
    import asyncio

    from temporalio.client import Client

    from pac import router as pac_router

    try:
        routes = pac_config.load_routes(routes_path)
    except Exception as exc:  # noqa: BLE001
        return None, f"routes.yaml does not load ({type(exc).__name__})"

    async def query():
        client = await Client.connect(routes.temporal_address, namespace=routes.namespace)
        return await client.get_workflow_handle(pac_router.ROUTER_ID).query("route_state")

    try:
        return await asyncio.wait_for(query(), timeout), ""
    except TimeoutError:
        return None, f"Temporal did not answer within {timeout:.0f}s"
    except Exception as exc:  # noqa: BLE001 - unreachable, or the router not running yet
        return None, f"router not reachable ({type(exc).__name__})"


def default_credentials() -> str | None:
    return os.environ.get("PAC_GITEA_PUBLISHER_CREDENTIALS") or None
