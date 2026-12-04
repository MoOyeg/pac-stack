"""sandbox: an item's Checks run in disposable containers that hold the run's checkout and
nothing else.

The sandbox worker (python -m pac.worker sandbox) hosts run_checks on the pac-sandbox queue.
It has no credentials of PAC's; it reaches Podman through CONTAINER_HOST (the host's socket)
and starts one container per check:

  - only the run's checkout is mounted, at the path the workflow knows it by;
  - the root filesystem is read-only, /tmp is a bounded tmpfs and HOME is under it;
  - no capabilities, no new privileges, a pids limit, a memory limit, the agents' slice;
  - the network is `none`, or an isolated network for dependency downloads;
  - the environment is the allowlist below, nothing of the worker's;
  - /run/secrets is an empty read-only tmpfs: Podman's mounts.conf otherwise puts the host's
    default mounts there in every container (on RHEL, the subscription certificate and its
    private key). A mount the container asks for at that path takes its place;
  - before the check's command, the container's first process reads its own mount table and
    refuses (exit 126, the check not run) any mount point but the checkout and what Podman
    sets up for every container (MOUNT_GUARD): a mounts.conf entry aimed elsewhere included;
  - the conventional umask (verify.CHECK_UMASK).

The checkout is mounted only once it is known to be one no agent or check can have swapped
(verify_source): a link in its place would make the host's Podman mount whatever it points at.
The worker sees the runs directory read-only at runs_dir and checks every directory from it
down to the checkout: real directories, the control worker's, and the runs and run
directories writable by no one else. That is what makes the check hold until Podman mounts:
no one who could make the swap can write the directories it would happen in.

A timeout or a cancellation removes the container, which ends every process in it; so does
every check's end, because a podman client can exit (a lost connection) while its container
runs on. A removal that fails is an error of its own (SandboxError), never assumed done:
killing the client does not stop a container. The container never sees the Podman socket,
the worker, another run or a credential: the boundary is Podman's, not an environment scrub.
Tests: tests/pac/test_pac_sandbox.py (argument construction, with a stand-in podman) and
test_pac_sandbox_integration.py (the boundary itself, with a real Podman).
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import stat
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from pac.config import Routes
from pac.verify import CHECK_UMASK, EXIT_NOT_RUN, CheckResult

log = logging.getLogger("pac.sandbox")

LABEL = "pac.sandbox"
# What the launcher's own podman command may see of this process's environment: how to reach
# Podman, and nothing about PAC.
LAUNCHER_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                "CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINER_SSHKEY")
# What every check sees. The image's PATH stands; sandbox.environment adds to this.
CHECK_ENV = {"LANG": "C.UTF-8", "HOME": "/tmp/home", "TMPDIR": "/tmp", "PAC_SANDBOX": "1"}
# Where Podman's mounts.conf puts the host's default mounts (on RHEL: /usr/share/rhel/secrets,
# the entitlement certificate and key). Covered by an empty, read-only tmpfs: Podman skips a
# default mount whose destination the container already mounts. mounts.conf entries aimed
# elsewhere are not covered here; tools/validate-sandbox-host.sh reports them on the host.
SECRETS_DIR = "/run/secrets"
SECRETS_MASK = f"{SECRETS_DIR}:ro,size=4k,mode=0755"
# The first thing in a check's container (sandbox_guard.sh, shell builtins only): every mount
# must be one PAC expects, by destination, filesystem, source and options, or the check is not
# run (exit 126, MOUNT_REFUSED). Then the umask, HOME, and the check's command.
MOUNT_REFUSED = "pac-sandbox: refused to run the check:"
MOUNT_GUARD = (Path(__file__).with_name("sandbox_guard.sh").read_text()
               + f'umask {CHECK_UMASK}\nmkdir -p -- "$HOME"\nexec "$@"\n')
# The guard's name ($0): how the checkout must be mounted. GUARD_READ_ONLY (reviewers, scouts)
# refuses to run anything unless the checkout really is read-only.
GUARD_NAME, GUARD_READ_ONLY = "pac-sandbox", "pac-sandbox-ro"
# The only extra `podman run` flags routes.yaml may add (tests and rootless development). An
# allowlist: a denylist misses -v/src:/dst, --ipc=host, --privileged, --env LD_PRELOAD=...
PODMAN_ARGS_ALLOWED = frozenset({"--userns=keep-id"})
# Environment names the operator's sandbox.environment may not set: they change what the dynamic
# loader or the shell does before the guard has looked.
UNSAFE_ENV = re.compile(r"^(LD_|GLIBC_|MALLOC_|GCONV_PATH$|NLSPATH$|HOSTALIASES$|LOCALDOMAIN$|RES_OPTIONS$|"
                        r"BASH_ENV$|ENV$|SHELLOPTS$|BASHOPTS$|PS4$|IFS$|CDPATH$|BASH_FUNC_)")
TAIL = 2000  # characters of output kept
POLL_SECONDS = 5  # between heartbeats while a check runs
EXIT_TIMEOUT = 124  # as coreutils' timeout
EXIT_PODMAN = 125  # podman itself failed: the container never ran
NOT_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
NAME_PREFIX = "pac-sandbox-"
SIZE = re.compile(r"^[0-9]+[kKmMgG]?$")
REMOVE_TIMEOUT = 60  # seconds one `podman rm` may take
REMOVE_ATTEMPTS = 3
REMOVE_RETRY_SECONDS = 2.0


@dataclass(frozen=True)
class Supervised:
    """How one container ended (Sandbox.supervise): its exit code, its output (merged into
    `out` unless split), and whether the timeout or a stop reason ended it."""
    code: int
    out: str
    err: str = ""
    timed_out: bool = False
    stopped: str = ""
    seconds: float = 0.0


class SandboxError(RuntimeError):
    """The sandbox could not do what isolation needs: a checkout it won't mount, or a
    container it could not remove (and which may still be running)."""


@dataclass(frozen=True)
class Sandbox:
    """How checks are run. From routes.yaml's `sandbox:` section (Sandbox.from_routes)."""

    image: str
    runs_dir: str  # the runs directory as the workflows know it (inside PAC's containers)
    runs_host_dir: str  # the same directory on the host, which Podman mounts from
    network: str = "none"  # none, or an isolated Podman network (Options=isolate=strict)
    user: str = "2001:2000"  # the agent user: may write the checkout like an agent does
    memory: str = "4g"
    pids: int = 1024
    tmp_size: str = "2g"
    cgroup_parent: str = ""  # e.g. pac-agents.slice: the sandboxes share the agents' budget
    podman: str = "podman"  # the binary; podman-remote with CONTAINER_HOST
    podman_args: tuple[str, ...] = ()  # extra `podman run` flags (tests: --userns=keep-id)
    environment: dict[str, str] = field(default_factory=dict)  # added to CHECK_ENV
    concurrency: int = 4  # checks at once (the worker's activity slots)
    # A network other than none reaches the host's own listeners (docs/configuration.md): that is
    # an exposure the operator acknowledges, not isolation. from_routes refuses it unacknowledged.
    host_exposure_acknowledged: bool = False
    attempt_hostblock_required: bool = False  # deployed attempts check the Podman host's firewall

    @classmethod
    def from_routes(cls, routes: Routes) -> Sandbox:
        data = dict(routes.sandbox or {})
        unknown = set(data) - {"image", "runs_host_dir", "network", "user", "memory", "pids", "tmp_size",
                               "cgroup_parent", "podman", "podman_args", "environment", "concurrency",
                               "host_exposure_acknowledged", "attempt_hostblock_required", "attempt_egress"}
        if unknown:
            raise ValueError(f"routes.yaml sandbox: unknown keys {sorted(unknown)}")
        for key in ("image", "runs_host_dir"):
            if not str(data.get(key, "")).strip():
                raise ValueError(f"routes.yaml sandbox: {key} is required")
        attempt_hostblock_required = data.get("attempt_hostblock_required", False)
        if not isinstance(attempt_hostblock_required, bool):
            raise TypeError("routes.yaml sandbox: attempt_hostblock_required must be a boolean")
        sb = cls(
            image=str(data["image"]), runs_dir=routes.runs_dir, runs_host_dir=str(data["runs_host_dir"]),
            network=str(data.get("network", "none")), user=str(data.get("user", "2001:2000")),
            memory=str(data.get("memory", "4g")), pids=int(data.get("pids", 1024)),
            tmp_size=str(data.get("tmp_size", "2g")), cgroup_parent=str(data.get("cgroup_parent", "")),
            podman=str(data.get("podman", "podman")),
            podman_args=tuple(str(a) for a in (data.get("podman_args") or ())),
            environment={str(k): str(v) for k, v in (data.get("environment") or {}).items()},
            concurrency=int(data.get("concurrency", 4)),
            host_exposure_acknowledged=data.get("host_exposure_acknowledged", False) is True,
            attempt_hostblock_required=attempt_hostblock_required,
        )
        if not PurePosixPath(sb.runs_host_dir).is_absolute():
            raise ValueError("routes.yaml sandbox: runs_host_dir must be absolute")
        if not SIZE.match(sb.memory) or not SIZE.match(sb.tmp_size):
            raise ValueError("routes.yaml sandbox: memory and tmp_size look like 4g, 512m")
        if not 1 <= sb.pids <= 65536 or not 1 <= sb.concurrency <= 64:
            raise ValueError("routes.yaml sandbox: pids or concurrency out of range")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", sb.network):
            raise ValueError(f"routes.yaml sandbox: not a network name: {sb.network!r}")
        if sb.network != "none" and not sb.host_exposure_acknowledged:
            raise ValueError(f"routes.yaml sandbox: network {sb.network} lets a check reach the host's listeners; "
                             "use none, or set host_exposure_acknowledged: true to accept that exposure")
        unknown_args = [a for a in sb.podman_args if a not in PODMAN_ARGS_ALLOWED]
        if unknown_args:
            raise ValueError(f"routes.yaml sandbox: podman_args may only be {sorted(PODMAN_ARGS_ALLOWED)}, "
                             f"not {unknown_args}")
        for key in sb.environment:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or UNSAFE_ENV.match(key):
                raise ValueError(f"routes.yaml sandbox: environment may not set {key!r}")
        return sb

    # ---- paths and names --------------------------------------------------------------------
    def host_path(self, workdir: str) -> str:
        """The host path of a run's checkout, from its path in PAC's containers. Only a
        directory two levels under runs_dir (runs/<run>/repo) qualifies: the launcher mounts
        nothing else, whatever the arguments say."""
        path = PurePosixPath(workdir)
        if not path.is_absolute() or ".." in path.parts or "" in path.parts[1:]:
            raise ValueError(f"not a clean absolute path: {workdir!r}")
        try:
            rel = path.relative_to(PurePosixPath(self.runs_dir))
        except ValueError:
            raise ValueError(f"{workdir!r} is not under the runs directory {self.runs_dir}") from None
        if len(rel.parts) != 2:
            raise ValueError(f"{workdir!r} is not a run's checkout (runs/<run>/<dir>)")
        return str(PurePosixPath(self.runs_host_dir) / rel)

    def verify_source(self, workdir: str) -> None:
        """Refuse to mount a checkout someone other than the control worker could have put in
        place. Seen through this worker's read-only view of the runs directory (at runs_dir,
        the same files as runs_host_dir on the host): the runs directory, the run's directory
        and the checkout must each be a real directory, not a link; all three the runs
        directory owner's (the control worker), not the check user's; and the first two
        writable by that owner alone. The checkout itself is writable by the agent group, but
        only its contents: no one but the owner can rename it or put a link in its place, so
        what is checked here is what Podman mounts."""
        self.host_path(workdir)
        repo = Path(workdir)
        base, runs = repo.parent, repo.parent.parent
        owner = None
        for path, closed in ((runs, True), (base, True), (repo, False)):
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise SandboxError(f"cannot check {path} (is the runs directory mounted into the sandbox "
                                   f"worker at {self.runs_dir}?): {exc}") from None
            if not stat.S_ISDIR(st.st_mode):
                raise SandboxError(f"{path} is not a directory (a link or a file is in its place): not mounted")
            owner = st.st_uid if owner is None else owner
            if st.st_uid != owner or st.st_uid == self.check_uid():
                raise SandboxError(f"{path} is owned by uid {st.st_uid}, not by the runs directory's owner "
                                   f"(uid {owner}): not mounted")
            if closed and st.st_mode & 0o022:
                raise SandboxError(f"{path} is writable by group or others (mode {oct(st.st_mode & 0o7777)}), "
                                   "so its entries could be swapped: not mounted")

    def isolation(self) -> str:
        """What the network setting amounts to, in words for logs and status: isolation only
        for none; anything else is an exposure the operator acknowledged."""
        if self.network == "none":
            return "network none: no network (isolated)"
        return (f"network {self.network}: NOT isolated -- the host's listeners are reachable; "
                "exposure acknowledged by the operator")

    def check_uid(self) -> int | None:
        uid = self.user.split(":", 1)[0]
        return int(uid) if uid.isdigit() else None

    @staticmethod
    def container_name(run_id: str, stage: str, index: int) -> str:
        return (NAME_PREFIX + NOT_NAME.sub("-", f"{run_id}-{stage}"))[:56] + f"-{index}"

    def check_env(self) -> dict[str, str]:
        return {**CHECK_ENV, **self.environment}

    def launcher_env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in LAUNCHER_ENV if k in os.environ}

    @staticmethod
    def secret_args(refs) -> list[str]:
        """`podman run` flags that give an attempt its login's credentials (config.CredentialRef):
        Podman reads each secret from its own store at container start and sets the variable.
        The value never passes through PAC, its arguments or Temporal; a secret that is missing
        stops the container from starting (podman exit 125). Not used by checks, which get none."""
        out = []
        for ref in refs:
            out += ["--secret", f"{ref.secret},type=env,target={ref.env}"]
        return out

    # ---- the podman command -------------------------------------------------------------------
    def argv(self, name: str, run_id: str, workdir: str, command: list[str]) -> list[str]:
        """`podman run` for one check. The command is positional after the image: nothing in
        it can become a flag of podman's."""
        return self.container_argv(name, run_id, workdir, command, image=self.image, network=self.network,
                                   env=self.check_env())

    def container_argv(self, name: str, run_id: str, workdir: str, command: list[str], *, image: str,
                       network: str, env: dict[str, str], labels: tuple[str, ...] = (), read_only: bool = False,
                       security: tuple[str, ...] = ()) -> list[str]:
        """`podman run` for one container of PAC's: a check (argv) or an agent attempt
        (pac.attempt). Only the run's checkout is mounted, read-only when `read_only` (and the
        guard then refuses to run unless it really is); `security` adds --security-opt values
        (an attempt's SELinux type), never removes the ones here."""
        host = self.host_path(workdir)
        args = [
            self.podman, "run", "--rm", "--name", name,
            "--label", f"{LABEL}=1", "--label", f"pac.run={run_id}",
        ]
        for label in labels:
            args += ["--label", label]
        args += [
            "--network", network,
            # Namespaces stated here, not left to containers.conf (ipcns=host would give a check
            # the host's /dev/shm, pidns=host its processes).
            "--ipc", "private", "--pid", "private", "--uts", "private", "--cgroupns", "private",
            "--read-only", "--tmpfs", f"/tmp:rw,size={self.tmp_size},mode=1777", "--tmpfs", SECRETS_MASK,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        ]
        for opt in security:
            args += ["--security-opt", opt]
        args += [
            "--umask", f"0{CHECK_UMASK}",
            "--pids-limit", str(self.pids), "--memory", self.memory,
            "--volume", f"{host}:{workdir}:{'ro,' if read_only else ''}z,nosuid,nodev", "--workdir", workdir,
            # No image entrypoint before the guard; the image's /bin/sh runs it.
            "--entrypoint", "/bin/sh",
        ]
        if self.user:
            args += ["--user", self.user]
        if self.cgroup_parent:
            args += ["--cgroup-parent", self.cgroup_parent]
        args += list(self.podman_args)
        for key, value in env.items():
            args += ["--env", f"{key}={value}"]
        args += [image, "-c", MOUNT_GUARD, GUARD_READ_ONLY if read_only else GUARD_NAME, workdir, host, *command]
        return args

    # ---- running -------------------------------------------------------------------------------
    def run(self, run_id: str, stage: str, index: int, workdir: str, command: list[str], timeout: int,
            heartbeat=None) -> CheckResult:
        """One check. heartbeat(elapsed) is called every few seconds; whatever it raises
        (the activity's cancellation) removes the container and propagates, a failed removal
        noted on it rather than replacing it. A timeout removes the container and returns exit
        124. However the check ends, its container is removed before its result is returned;
        when that fails, SandboxError (the container may still be running)."""
        name = self.container_name(run_id, stage, index)
        self.remove_for_sure(name)  # a leftover of this check (the activity was retried): one at a time
        argv = self.argv(name, run_id, workdir, command)
        self.verify_source(workdir)  # last thing before Podman mounts it
        done = self.supervise(name, argv, timeout, heartbeat)
        if done.timed_out:
            return CheckResult(list(command), EXIT_TIMEOUT, f"timed out after {timeout}s\n" + done.out)
        output = done.out.strip()
        if done.code == EXIT_PODMAN:
            output = "the sandbox could not start (podman exit 125)\n" + output
        elif done.code == EXIT_NOT_RUN and MOUNT_REFUSED in output:
            log.error("check not run, its container had a mount it must not: %s", output[-300:])
        return CheckResult(list(command), done.code, output)

    def supervise(self, name: str, argv: list[str], timeout: float, heartbeat=None, *, split: bool = False,
                  limits: tuple[int, int] = (TAIL, TAIL), stop=None) -> Supervised:
        """Run `podman run` (argv, for the container `name`) to its end, and remove the
        container however it ends. heartbeat(elapsed) is called every POLL_SECONDS; whatever it
        raises (the activity's cancellation) removes the container and propagates, a failed
        removal noted on it. stop(elapsed) -> a reason ends the container early (an attempt's
        budget), as `timeout` does. split: stdout and stderr kept apart (an attempt's CLI output
        is parsed), else merged; `limits` are the characters of each kept, from the end. The
        container is removed before this returns; when that fails, SandboxError."""
        outs = (_Tail(limits[0]), _Tail(limits[1]))
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if split else subprocess.STDOUT, text=True, errors="replace",
                                env=self.launcher_env(), start_new_session=True)
        readers = [threading.Thread(target=_collect, args=(proc.stdout, outs[0]), daemon=True)]
        if split:
            readers.append(threading.Thread(target=_collect, args=(proc.stderr, outs[1]), daemon=True))
        for reader in readers:
            reader.start()
        started = time.monotonic()
        timed_out, stopped, code = False, "", None
        try:
            while True:
                try:
                    code = proc.wait(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                elapsed = time.monotonic() - started
                if elapsed >= timeout:
                    timed_out = True
                    break
                if stop is not None:
                    stopped = stop(elapsed) or ""
                    if stopped:
                        break
                if heartbeat is not None:
                    heartbeat(elapsed)
        except BaseException as exc:  # the activity's cancellation, or anything else: it is the error
            try:
                self._end(name, proc)
            except BaseException as cleanup:  # noqa: BLE001 - reported with, not instead of, exc
                log.error("after %s, sandbox container %s: %s", type(exc).__name__, name, cleanup)
                exc.add_note(f"and the sandbox container {name} was not removed: {cleanup}")
            raise
        # It is over, one way or the other: its container goes before its result counts.
        # Raises SandboxError when it can't (the checkout may still be being written).
        self._end(name, proc)
        for reader in readers:
            reader.join(5)
        return Supervised(code=code if code is not None else proc.returncode, out=outs[0].text(),
                          err=outs[1].text(), timed_out=timed_out, stopped=stopped,
                          seconds=time.monotonic() - started)

    def run_checks(self, run_id: str, stage: str, workdir: str, checks, timeout: int, heartbeat=None) -> list[CheckResult]:
        """Every check in turn."""
        self.verify_source(workdir)  # refuse the whole stage before any container starts
        return [self.run(run_id, stage, i, workdir, list(command), timeout, heartbeat)
                for i, command in enumerate(checks)]

    def _end(self, name: str, proc: subprocess.Popen) -> None:
        """Remove the container, then make sure the podman client is gone too, whatever the
        removal did. A removal that failed raises SandboxError after the client is gone:
        killing the client does not stop a container, so the check may still be running."""
        try:
            self.remove_for_sure(name)
        except BaseException:
            _stop_client(proc, grace=0)
            raise
        _stop_client(proc, grace=30)  # the container is gone: the client exits on its own

    def _podman(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        return subprocess.run([self.podman, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=self.launcher_env(), timeout=timeout, check=False)

    def remove(self, name: str) -> None:
        """Remove a sandbox container, running or not; nothing to remove is fine. Raises
        SandboxError when Podman fails or doesn't answer in time."""
        try:
            done = self._podman("rm", "--force", "--time", "0", "--ignore", name, timeout=REMOVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise SandboxError(f"podman rm {name} did not finish in {REMOVE_TIMEOUT}s") from None
        if done.returncode != 0:
            detail = (done.stderr.strip() or done.stdout.strip())[-400:]
            raise SandboxError(f"podman rm {name} failed (exit {done.returncode}): {detail}")

    def exists(self, name: str) -> bool | None:
        """Whether the container is there: True, False, or None when Podman can't tell."""
        try:
            done = self._podman("container", "exists", name, timeout=REMOVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None
        return {0: True, 1: False}.get(done.returncode)

    def remove_for_sure(self, name: str) -> None:
        """remove(), retried; done only when Podman removed it or says it isn't there. Raises
        SandboxError (the last failure) otherwise."""
        for attempt in range(1, REMOVE_ATTEMPTS + 1):
            try:
                self.remove(name)
                return
            except SandboxError as exc:
                if self.exists(name) is False:
                    return
                log.warning("removing sandbox container %s (attempt %d of %d): %s", name, attempt, REMOVE_ATTEMPTS, exc)
                if attempt == REMOVE_ATTEMPTS:
                    raise SandboxError(f"{exc}; the container may still be running") from None
                time.sleep(REMOVE_RETRY_SECONDS)

    def reap(self) -> list[str]:
        """Remove every check container left behind (the worker died mid-check). At start.
        Attempts' containers and proxies carry the same label but are not checks: they may be
        live, and pac.attempt.reap_abandoned decides about them. Tries every one; raises
        SandboxError naming those it could not remove."""
        done = self._podman("ps", "--all", "--no-trunc", "--filter", f"label={LABEL}=1", "--format", "json")
        if done.returncode != 0:
            raise RuntimeError(f"podman ps failed: {done.stderr.strip() or done.stdout.strip()}")
        try:
            found = json.loads(done.stdout or "[]")
        except ValueError as exc:
            raise RuntimeError(f"podman ps: not JSON: {exc}") from exc
        ids = [c["Id"] for c in found
               if not str((c.get("Labels") or {}).get("pac.kind", "")).startswith("attempt")]
        failed = []
        for cid in ids:
            try:
                self.remove_for_sure(cid)
            except SandboxError as exc:
                failed.append(str(exc))
        if failed:
            raise SandboxError("leftover sandbox containers not removed: " + "; ".join(failed))
        return ids


def _stop_client(proc: subprocess.Popen, grace: float) -> None:
    """The podman client process gone, without raising: it is cleanup, after the error that
    matters (if any) was decided."""
    if grace:
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # start_new_session: the client and anything it started
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            log.error("podman client %d did not exit after SIGKILL", proc.pid)


class _Tail:
    """The last `limit` characters of a stream, kept in chunks (an attempt's output can be
    megabytes; a deque of single characters would cost far more than the text)."""

    def __init__(self, limit: int):
        self.limit, self.chunks, self.size = limit, deque(), 0

    def add(self, chunk: str) -> None:
        self.chunks.append(chunk)
        self.size += len(chunk)
        while self.chunks and self.size - len(self.chunks[0]) >= self.limit:
            self.size -= len(self.chunks.popleft())

    def text(self) -> str:
        return "".join(self.chunks)[-self.limit:] if self.limit else ""


def _collect(stream, tail: _Tail) -> None:
    try:
        for chunk in iter(lambda: stream.read(512), ""):
            tail.add(chunk)
    finally:
        stream.close()
