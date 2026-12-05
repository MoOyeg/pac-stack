"""launcher: the host-side attempt launcher service (Phase 2; docs/phase2-launcher-placement.md).

  python -m pac.launcher --routes /etc/pac/routes.yaml --attempt-image IMAGE

NOT WIRED: run_agent still runs the CLI in the agent worker. This service is deployed only when
`pac_attempt_launcher` is set, for validation with a stand-in CLI.

One process for every pool. In order, it:
  1. takes the owner's exclusive lock (pac.attempt.LauncherLock) without waiting. If another
     launcher holds it, this one exits before touching Podman;
  2. removes everything its previous instance left (pac.attempt.reap_abandoned, by owner and
     instance labels, so a pool gone from routes.yaml is included), retrying until nothing of
     the previous instance is left. No socket is open until then;
  3. validates each pool on its own and opens one Unix socket per valid pool, at
     <pools_dir>/<slug>/launcher.sock (slug: the route with / as -). Only that pool's agent
     worker mounts the directory. A pool whose settings are wrong gets no socket, and the
     others are served;
  4. serves attempts until SIGTERM, then ends the attempts in flight (their containers are
     removed) and exits. The lock goes with the process.

Who may launch: a connection on pool P's socket is served only when its peer process is in
pool P's agent worker, i.e. its cgroup, read on the host, is .../pac-agents.slice/
pac-agent-<P>.service/.... The uid can't tell pools apart (every agent worker is 2001). The
peer is pinned with SO_PEERPIDFD where the kernel has it, so a reused pid can't pass.

Protocol version 1, one attempt per connection, JSON lines:
  -> {"version": 1, "run_id", "stage", "role", "model", "workdir", "prompt", "max_turns", "timeout"}
  <- {"version": 1, "event": "refused", "reason": ...}                     then closed, or
  <- {"version": 1, "event": "started", "container": ...}
  <- {"version": 1, "event": "heartbeat", "elapsed": seconds}              every few seconds
  <- {"version": 1, "event": "result", "result": {...pac.agent.Result}, "log": text}
   | {"version": 1, "event": "error", "message": ...}
Everything else comes from routes.yaml for the socket's pool: the CLI, the environment, the
budget, the egress allowlist and (step 5) the account. Unknown fields and versions are refused.
The caller closing its end (or sending anything more) cancels the attempt: the container is
removed at once. A later version may add adoption (a token to reconnect after a launcher
restart); version 1 callers are unaffected.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import json
import logging
import os
import re
import select
import signal
import socket
import stat
import struct
import threading
import time
from pathlib import Path, PurePosixPath

from pac import agent as pac_agent
from pac import attempt, attempt_egress
from pac.config import Pool, Routes, load_routes
from pac.sandbox import Sandbox, SandboxError

log = logging.getLogger("pac.launcher")

PROTOCOL_VERSION = 1
POOLS_DIR = attempt.LOCK_DIR / "pools"
SOCKET_NAME = "launcher.sock"
AGENT_GID = 2000  # the agent workers' group (uid 2001, gid 2000)
REQUEST_FIELDS = frozenset({"version", "run_id", "stage", "role", "model", "workdir", "prompt", "max_turns",
                            "timeout"})
MAX_REQUEST = 4 * 2**20  # bytes of one request line (the prompt is most of it)
REQUEST_SECONDS = 30.0  # to send the request once connected
DISCARD_SECONDS = 5.0  # to read the rest of a refused request before closing
HEARTBEAT_SECONDS = 5.0
REAP_RETRY_SECONDS = 10.0
STOP_GRACE_SECONDS = 50.0  # within the unit's TimeoutStopSec
MAX_TIMEOUT = 86400
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
STAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
SERVICE = re.compile(r"pac-agent-(.+)\.service")
SO_PEERPIDFD = getattr(socket, "SO_PEERPIDFD", 77)


class Refused(Exception):
    """A request the launcher will not run; the reason goes back to the caller."""


class CallerGone(Exception):
    """The caller closed its end (or sent more than its request): the attempt is cancelled."""


class Stopping(Exception):
    """The launcher is stopping: attempts in flight end."""


def pool_slug(route: str) -> str:
    return route.replace("/", "-")


# ---- who is calling ---------------------------------------------------------------------------
def cgroup_slug(text: str) -> str | None:
    """The pool whose agent worker a process is in, from its /proc/<pid>/cgroup (v2), or None.
    Only .slice units may come before pac-agents.slice, and pac-agent-<slug>.service must come
    straight after it: .../pac-agents.slice/pac-agent-<slug>.service/libpod-payload-<id>."""
    for line in text.splitlines():
        if not line.startswith("0::/"):
            continue
        parts = line[4:].split("/")
        for i, part in enumerate(parts):
            if part == "pac-agents.slice":
                found = SERVICE.fullmatch(parts[i + 1]) if i + 1 < len(parts) else None
                return found.group(1) if found else None
            if not part.endswith(".slice"):
                return None
    return None


def peer_slug(conn: socket.socket, proc_root: str = "/proc") -> str | None:
    """The pool of the process at the other end of `conn`, read from its cgroup on this host.
    With SO_PEERPIDFD the process is checked to be the same one after the read, so a pid
    reused in between can't pass; without it (older kernels) the pidfd is opened at once."""
    pid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
    if pid <= 0:
        return None
    try:
        pidfd = conn.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
    except OSError:
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            return None
    try:
        try:
            text = Path(proc_root, str(pid), "cgroup").read_text()
        except OSError:
            return None
        try:
            signal.pidfd_send_signal(pidfd, 0)
        except ProcessLookupError:
            return None  # gone: its pid may be someone else's now
        except PermissionError:
            pass  # alive, only not ours to signal
        return cgroup_slug(text)
    finally:
        os.close(pidfd)


# ---- what a pool may run ----------------------------------------------------------------------
def pool_problems(routes: Routes, egress: attempt_egress.EgressConfig | None) -> dict[str, list[str]]:
    """For each pool, what keeps the launcher from serving it (empty: served). Each pool is
    judged on its own: one pool's mistake refuses that pool only."""
    slugs: dict[str, list[str]] = {}
    for route in routes.pools:
        slugs.setdefault(pool_slug(route), []).append(route)
    problems = {}
    for route, pool in routes.pools.items():
        found = []
        slug = pool_slug(route)
        if not SLUG.fullmatch(slug):
            found.append(f"not a socket name: {slug!r}")
        if len(slugs[slug]) > 1:
            found.append(f"its socket name {slug} is also another pool's: {', '.join(slugs[slug])}")
        try:
            pac_agent.argv(pool.cli, pool.models[0], "x", "/x", 60, read_only=False, max_turns=1)
        except ValueError as exc:
            found.append(str(exc))
        if egress is not None and pool.cli not in egress.allow:
            found.append(f"attempt egress is on and has no allowlist for {pool.cli}")
        problems[route] = found
    return problems


def attempt_spec(pool: Pool, routes: Routes, sandbox: Sandbox, request) -> attempt.AttemptSpec:
    """The attempt a version 1 request asks for, on `pool`, or Refused."""
    if not isinstance(request, dict):
        raise Refused("a request is a JSON object")
    if request.get("version") != PROTOCOL_VERSION:
        raise Refused(f"protocol version {request.get('version')!r} is not supported (this launcher: "
                      f"{PROTOCOL_VERSION})")
    unknown, missing = set(request) - REQUEST_FIELDS, REQUEST_FIELDS - set(request)
    if unknown or missing:
        raise Refused(f"unknown fields {sorted(unknown)}, missing fields {sorted(missing)}")
    run_id, stage, role, model = (request[k] for k in ("run_id", "stage", "role", "model"))
    workdir, prompt, max_turns, timeout = (request[k] for k in ("workdir", "prompt", "max_turns", "timeout"))
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise Refused(f"not a run id: {run_id!r}")
    if not isinstance(stage, str) or not STAGE.fullmatch(stage):
        raise Refused(f"not a stage: {stage!r}")
    if role not in attempt.ROLES:
        raise Refused(f"unknown role {role!r}")
    if model not in pool.models:
        raise Refused(f"model {model!r} is not one of pool {pool.route}'s ({', '.join(pool.models)})")
    if not isinstance(workdir, str):
        raise Refused("workdir is a path")
    try:
        sandbox.host_path(workdir)  # a run's checkout, two levels under the runs directory
    except ValueError as exc:
        raise Refused(str(exc)) from None
    if PurePosixPath(workdir).parent.name != run_id:
        raise Refused(f"{workdir} is not run {run_id}'s checkout")
    if not isinstance(prompt, str) or not prompt.strip():
        raise Refused("the prompt is empty")
    for key, value, top in (("max_turns", max_turns, 10_000), ("timeout", timeout, MAX_TIMEOUT)):
        if type(value) is not int or not 1 <= value <= top:
            raise Refused(f"{key} must be a whole number from 1 to {top}")
    return attempt.AttemptSpec(run_id=run_id, stage=stage, role=role, cli=pool.cli, model=model, workdir=workdir,
                               prompt=prompt, max_turns=max_turns, timeout=timeout,
                               environment=dict(routes.environment))


# ---- the service ------------------------------------------------------------------------------
def _send(conn: socket.socket, event: str, **fields) -> None:
    conn.sendall((json.dumps({"version": PROTOCOL_VERSION, "event": event, **fields}) + "\n").encode())


def _read_request(conn: socket.socket):
    conn.settimeout(REQUEST_SECONDS)
    data = b""
    deadline = time.monotonic() + REQUEST_SECONDS
    while b"\n" not in data:
        if len(data) > MAX_REQUEST or time.monotonic() > deadline:
            raise Refused("the request is too long or too slow")
        try:
            chunk = conn.recv(65536)
        except TimeoutError:
            raise Refused("no request in time") from None
        if not chunk:
            raise CallerGone("closed before its request")
        data += chunk
    line, rest = data.split(b"\n", 1)
    if rest:
        raise Refused("one request per connection, and nothing after it")
    try:
        return json.loads(line)
    except ValueError:
        raise Refused("the request is not JSON") from None


def _caller_gone(conn: socket.socket) -> bool:
    """The caller hung up, or sent anything after its request (which cancels too)."""
    poller = select.poll()
    poller.register(conn, select.POLLIN | select.POLLHUP | select.POLLERR | getattr(select, "POLLRDHUP", 0))
    return bool(poller.poll(0))


class LauncherService:
    """The sockets and the attempts in flight. `launcher` is a pac.attempt.AttemptLauncher
    holding its ownership lock; `stopping` ends everything."""

    def __init__(self, routes: Routes, launcher, *, pools_dir: Path = POOLS_DIR, gid: int | None = AGENT_GID,
                 proc_root: str = "/proc", egress: attempt_egress.EgressConfig | None = None,
                 stopping: threading.Event | None = None):
        self.routes, self.launcher, self.pools_dir, self.gid = routes, launcher, Path(pools_dir), gid
        self.proc_root = proc_root
        self.stopping = stopping or threading.Event()
        self.problems = pool_problems(routes, egress)
        self.listeners: dict[str, tuple[Pool, socket.socket]] = {}  # slug -> (pool, socket)
        self._lock = threading.Lock()
        self._active: dict[str, str] = {}  # container -> route
        self._count: dict[str, int] = {}
        self._threads: list[threading.Thread] = []

    # ---- sockets ----------------------------------------------------------------------------
    def open(self) -> None:
        """One socket per pool that passed validation. A pool whose socket can't be made is
        refused alone, like one whose settings are wrong."""
        self.pools_dir.mkdir(parents=True, exist_ok=True)
        for route, pool in self.routes.pools.items():
            if self.problems[route]:
                log.error("pool %s refused, no socket: %s", route, "; ".join(self.problems[route]))
                continue
            try:
                self.listeners[pool_slug(route)] = (pool, self._listen(pool_slug(route)))
            except OSError as exc:
                self.problems[route] = [f"its socket could not be opened: {exc}"]
                log.error("pool %s refused, no socket: %s", route, exc)
        log.info("serving %d pool(s): %s; refused: %s", len(self.listeners), ", ".join(sorted(self.listeners)) or "none",
                 ", ".join(sorted(r for r, p in self.problems.items() if p)) or "none")

    def _listen(self, slug: str) -> socket.socket:
        directory = self.pools_dir / slug
        directory.mkdir(mode=0o750, exist_ok=True)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, f"{directory} is not a directory")
        if self.gid is not None:
            os.chown(directory, 0, self.gid)
        os.chmod(directory, 0o750)
        path = directory / SOCKET_NAME
        try:
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise OSError(errno.EEXIST, f"{path} is there and is not a socket")
            path.unlink()  # the previous instance's
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o660)
            if self.gid is not None:
                os.chown(path, 0, self.gid)
            sock.listen(16)
            sock.settimeout(1.0)
        except OSError:
            sock.close()
            raise
        return sock

    def serve(self) -> None:
        """Accept on every pool's socket until `stopping`, then end the attempts in flight."""
        acceptors = [threading.Thread(target=self._accept, args=(slug,), name=f"accept-{slug}", daemon=True)
                     for slug in self.listeners]
        for t in acceptors:
            t.start()
        self.stopping.wait()
        for t in acceptors:
            t.join(5)
        for _pool, sock in self.listeners.values():
            sock.close()
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        left = [t.name for t in threads if t.is_alive()]
        if left:
            log.error("stopping with attempts still ending: %s", ", ".join(left))

    def _accept(self, slug: str) -> None:
        _pool, sock = self.listeners[slug]
        while not self.stopping.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if self.stopping.is_set():
                    return
                log.error("pool %s: accept failed: %s", slug, exc)
                time.sleep(1)
                continue
            t = threading.Thread(target=self.handle, args=(conn, slug), name=f"attempt-{slug}", daemon=True)
            with self._lock:
                self._threads = [x for x in self._threads if x.is_alive()] + [t]
            t.start()

    # ---- one attempt ------------------------------------------------------------------------
    def handle(self, conn: socket.socket, slug: str) -> None:
        pool, _ = self.listeners[slug]
        request = None
        try:
            try:
                caller = peer_slug(conn, self.proc_root)
                if caller != slug:
                    log.warning("pool %s: refused a caller from %s", pool.route, caller or "outside every agent worker")
                    raise Refused(f"this socket serves pool {pool.route}'s agent worker only")
                request = _read_request(conn)
                spec = attempt_spec(pool, self.routes, self.launcher.sandbox, request)
                name = attempt.AttemptLauncher.container_name(spec)
                with self._lock:
                    if name in self._active:
                        raise Refused(f"attempt {name} is already running")
                    if self._count.get(slug, 0) >= pool.cap:
                        raise Refused(f"pool {pool.route} is at its cap of {pool.cap} attempt(s)")
                    self._active[name] = pool.route
                    self._count[slug] = self._count.get(slug, 0) + 1
            except Refused as exc:
                _send(conn, "refused", reason=str(exc))
                if request is None:  # refused before its request was read (or while reading it)
                    _discard_request(conn)
                return
            try:
                self._run(conn, pool, spec, name)
            finally:
                with self._lock:
                    self._active.pop(name, None)
                    self._count[slug] -= 1
        except CallerGone as exc:
            log.info("pool %s: the caller went (%s)", pool.route, exc)
        except OSError as exc:
            log.info("pool %s: connection ended: %s", pool.route, exc)
        except Exception:  # one attempt's failure is not the service's
            log.exception("pool %s: attempt failed", pool.route)
        finally:
            conn.close()

    def _run(self, conn: socket.socket, pool: Pool, spec: attempt.AttemptSpec, name: str) -> None:
        log.info("pool %s: starting %s (%s, %s)", pool.route, name, spec.role, spec.model)
        _send(conn, "started", container=name)
        last = [time.monotonic()]

        def heartbeat(elapsed):
            if self.stopping.is_set():
                raise Stopping("the launcher is stopping")
            if _caller_gone(conn):
                raise CallerGone("the caller closed its connection")
            if time.monotonic() - last[0] >= HEARTBEAT_SECONDS:
                try:
                    _send(conn, "heartbeat", elapsed=int(elapsed))
                except OSError as exc:
                    raise CallerGone(f"heartbeat not delivered: {exc}") from None
                last[0] = time.monotonic()

        logs: list[str] = []
        budget = pac_agent.Budget(scratch=[spec.workdir], max_bytes=self.routes.attempt_scratch_gb * 2**30,
                                  floor_path=spec.workdir, floor_bytes=self.routes.free_floor_gb * 2**30, marker=name)
        try:
            result = self.launcher.run(spec, heartbeat=heartbeat, budget=budget, on_log=logs.append)
        except (CallerGone, Stopping) as exc:
            log.info("pool %s: %s ended, its container removed: %s", pool.route, name, exc)
            if isinstance(exc, Stopping):
                _try_send(conn, "error", message=f"{exc}: the attempt was ended")
            return
        except SandboxError as exc:
            log.error("pool %s: %s: %s", pool.route, name, exc)
            _send(conn, "error", message=str(exc)[:2000])
            return
        log.info("pool %s: %s finished: %s", pool.route, name, result.status)
        _send(conn, "result", result=dataclasses.asdict(result), log="".join(logs))


def _discard_request(conn: socket.socket) -> None:
    """Read the rest of a request we refused before reading it, up to its newline (bounded in
    bytes and time): a Unix socket closed with unread data resets the caller's end, and the
    caller can lose the refusal it was about to read."""
    deadline, left = time.monotonic() + DISCARD_SECONDS, MAX_REQUEST
    try:
        while left > 0 and (wait := deadline - time.monotonic()) > 0:
            conn.settimeout(wait)
            chunk = conn.recv(65536)
            if not chunk or b"\n" in chunk:
                return
            left -= len(chunk)
    except OSError:
        pass


def _try_send(conn, event, **fields):
    try:
        _send(conn, event, **fields)
    except OSError:
        pass


def reap_until_clean(launcher, stopping: threading.Event, retry: float = REAP_RETRY_SECONDS) -> bool:
    """The previous instance's resources gone, retrying; False if stopped first."""
    while not stopping.is_set():
        try:
            removed = launcher.reap()
            log.info("startup cleanup: removed %d resource(s) of earlier instances", len(removed))
            return True
        except SandboxError as exc:
            log.error("startup cleanup incomplete, no socket opened yet; retrying in %.0fs: %s", retry, exc)
            stopping.wait(retry)
    return False


# ---- the client: what run_agent calls ---------------------------------------------------------
class LauncherRefused(RuntimeError):
    """The launcher would not run the attempt (it said why)."""


class LauncherLost(RuntimeError):
    """The connection ended without a result: the launcher stopped or died mid-attempt."""


def request_attempt(path: str, request: dict, *, heartbeat=None, silence: float = 60.0
                    ) -> tuple[pac_agent.Result, str]:
    """Run one attempt through the launcher's socket at `path`: (result, log). heartbeat(elapsed)
    is called on each of the launcher's; whatever it raises closes the connection, which
    cancels the attempt, and propagates. LauncherRefused, LauncherLost, or SandboxError for the
    launcher's own error."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    reader = None
    try:
        sock.settimeout(silence)
        try:
            sock.connect(path)
            sock.sendall((json.dumps({"version": PROTOCOL_VERSION, **request}) + "\n").encode())
        except OSError as exc:
            raise LauncherLost(f"launcher at {path}: {exc}") from None
        reader = sock.makefile("r", encoding="utf-8")
        while True:
            try:
                line = reader.readline()
            except (OSError, ValueError) as exc:
                raise LauncherLost(f"launcher connection: {exc}") from None
            if not line:
                raise LauncherLost("the launcher closed the connection without a result")
            event = json.loads(line)
            kind = event.get("event")
            if kind == "refused":
                raise LauncherRefused(event.get("reason", ""))
            if kind == "error":
                raise SandboxError(event.get("message", ""))
            if kind == "result":
                fields = {f.name for f in dataclasses.fields(pac_agent.Result)}
                return pac_agent.Result(**{k: v for k, v in event["result"].items() if k in fields}), event.get("log", "")
            if kind == "heartbeat" and heartbeat is not None:
                heartbeat(event.get("elapsed", 0))
    finally:
        # Both: the reader holds the socket's descriptor too, and the launcher ends the attempt
        # only when the connection is really closed (a cancel raises out of heartbeat).
        if reader is not None:
            reader.close()
        sock.close()


# ---- the process ------------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--routes", required=True)
    parser.add_argument("--attempt-image", required=True, help="the image attempts run in (the agent CLIs)")
    parser.add_argument("--lock-dir", default=str(attempt.LOCK_DIR))
    parser.add_argument("--pools-dir", default=str(POOLS_DIR))
    parser.add_argument("--gid", type=int, default=AGENT_GID, help="the agent workers' group")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    routes = load_routes(args.routes)
    sandbox = Sandbox.from_routes(routes)
    egress_config = attempt_egress.EgressConfig.from_routes(routes)
    egress = attempt_egress.AttemptEgress(sandbox, egress_config) if egress_config else None
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    lock = attempt.LauncherLock(directory=Path(args.lock_dir))
    try:
        with lock.acquire():
            owner, instance = lock.identity()
            log.info("launcher %s instance %s holds %s", owner, instance, lock.path)
            launcher = attempt.AttemptLauncher(sandbox, args.attempt_image, egress=egress, ownership=lock)
            if not reap_until_clean(launcher, stopping):
                return 0
            service = LauncherService(routes, launcher, pools_dir=Path(args.pools_dir), gid=args.gid,
                                      egress=egress_config, stopping=stopping)
            service.open()
            service.serve()
            log.info("launcher stopped")
    except SandboxError as exc:  # the lock: held by another launcher, or not to be had
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
