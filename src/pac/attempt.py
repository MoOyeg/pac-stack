"""attempt: one agent attempt in a container of its own, on the sandbox launcher (Phase 2,
implementation step 3: the account-independent part).

NOT WIRED: run_agent still runs the CLI in the agent worker's own process. It switches to this
launcher only once the documented prerequisites pass on the disposable VM -- the attempt mount
checks under root Podman with SELinux, and attempt egress (a per-attempt internal network and
proxy, VM stages 2.4-2.5) -- and once an attempt can reach its selected account's login
(blocked on the account layout). docs/phase2-runtime-evaluation.md, implementation sequence.

What an attempt's container is, built by pac.sandbox.Sandbox like a check's:

  - only the run's checkout is mounted, after verify_source: read-write for an implementer,
    read-only for a reviewer or a scout. The kernel refuses a reviewer's write; the mount guard
    (sandbox_guard.sh, named pac-sandbox-ro) also refuses to run anything unless the checkout
    really is read-only, so a launcher that lost the :ro fails closed;
  - its scratch is the container's own /tmp, a tmpfs bounded by the sandbox's tmp_size: HOME and
    every temp-file convention point there, nothing of it outlives the container, and no other
    attempt can see it;
  - the network is `none`, unless the launcher is given an egress (pac.attempt_egress): then
    the attempt's own internal network, with HTTPS_PROXY set for that network's own proxy.
    The launcher refuses an egress unless the deployment requires the host block, and checks
    the host block and the network's registration in it before every networked launch;
  - read-only root, no capabilities, no new privileges, private namespaces, the pids and memory
    limits, the agents' slice, an empty /run/secrets, the mount guard before the CLI starts;
  - the environment: the route's, less what would point the CLI at the agent worker's own files
    (the shared agent home, its TMPDIR), and no name the loader or shell acts on;
  - no credential: the selected account's login reaches attempts in step 5, by the account
    mount or Sandbox.secret_args, never through this module's arguments.

A timeout, a cancellation and the attempt's budget remove the container, which ends every
process the CLI started; so does a finished attempt, before its result counts. A container
left by an earlier try of the same attempt is removed before the next starts, so an
interrupted CLI can no longer be running in the checkout when another begins.

The result is pac.agent's (pac.agent.outcome classifies the CLI's output either way), so
run_agent's parameters and result stay as they are: workflow history replays unchanged.
Tests: tests/pac/test_pac_attempt.py (arguments, roles, environment, the guard) and
test_pac_attempt_integration.py (the boundary, with a real Podman).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

from pac import agent as pac_agent
from pac import attempt_egress, hostblock
from pac.sandbox import EXIT_PODMAN, MOUNT_REFUSED, NOT_NAME, UNSAFE_ENV, Sandbox, SandboxError
from pac.verify import EXIT_NOT_RUN

log = logging.getLogger("pac.attempt")

# Role -> whether its checkout is read-only. Only an implementer writes source.
ROLES = {"implementer": False, "reviewer": True, "scout": True}
NAME_PREFIX = "pac-attempt-"
KIND_LABEL = "pac.kind=attempt"
SCRATCH = "/tmp"
HOME = "/tmp/home"
# Set by the launcher, whatever the route says: the attempt's scratch is its own tmpfs.
SCRATCH_ENV = {"HOME": HOME, "TMPDIR": SCRATCH, "TMP": SCRATCH, "TEMP": SCRATCH, "CLAUDE_CODE_TMPDIR": SCRATCH,
               "PAC_SANDBOX": "1"}
# Dropped from the route's environment: they name the shared agent home on the agent worker,
# which is never mounted into an attempt. The selected account's home comes with step 5.
ACCOUNT_HOME_ENV = frozenset({"CODEX_HOME", "CLAUDE_CONFIG_DIR"})
# SELinux types an attempt may run as. container_engine_t lets Codex's own bubblewrap sandbox
# mount /dev/pts (VM stage 3); it keeps MCS separation. Codex only, as for the Phase 1 pools.
SELINUX_TYPES = frozenset({"container_engine_t"})
DEFAULT_SELINUX = {"codex": "container_engine_t"}
STDOUT_LIMIT = 8 * 2**20  # characters of the CLI's stdout kept (its JSON result is at the end)
STDERR_LIMIT = 256 * 2**10


@dataclass(frozen=True)
class AttemptSpec:
    """One attempt, as the launcher runs it. Built from run_agent's parameters
    (from_agent_params), which do not change."""
    run_id: str
    stage: str
    role: str  # implementer | reviewer | scout
    cli: str
    model: str
    workdir: str  # the run's checkout, as the workflows know it (runs/<run>/repo)
    prompt: str
    max_turns: int
    timeout: int
    environment: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown attempt role {self.role!r}: one of {sorted(ROLES)}")

    @property
    def read_only(self) -> bool:
        return ROLES[self.role]

    @classmethod
    def from_agent_params(cls, params, prompt: str) -> AttemptSpec:
        """From activities.AgentParams. It carries read_only, not the role: a read-only
        attempt is a scout at the scout stage and a reviewer otherwise; the access is the same."""
        role = ("scout" if params.stage == "scout" else "reviewer") if params.read_only else "implementer"
        return cls(run_id=params.run_id, stage=params.stage, role=role, cli=params.cli, model=params.model,
                   workdir=params.workdir, prompt=prompt, max_turns=params.max_turns, timeout=params.timeout,
                   environment=dict(params.environment))


class AttemptLauncher:
    """Runs attempts in containers, on a Sandbox's settings (its runs directory, user, limits,
    slice, Podman). `image` is the agent image (the CLIs); the check image is the Sandbox's.
    When the deployment requires the host block, the launcher must run on the Podman host."""

    def __init__(self, sandbox: Sandbox, image: str, *, network: str = "none",
                 selinux_types: dict[str, str] | None = None, egress: attempt_egress.AttemptEgress | None = None):
        if network != "none":
            raise ValueError(f"attempt network {network!r}: none, or a per-attempt network through egress")
        if egress is not None and not sandbox.attempt_hostblock_required:
            raise ValueError("attempt egress needs the host block: routes.yaml sandbox.attempt_hostblock_required")
        if not str(image).strip():
            raise ValueError("attempt image is required")
        types = dict(DEFAULT_SELINUX if selinux_types is None else selinux_types)
        bad = {cli: t for cli, t in types.items() if t not in SELINUX_TYPES}
        if bad:
            raise ValueError(f"attempt SELinux types may only be {sorted(SELINUX_TYPES)}, not {bad}")
        self.sandbox, self.image, self.network, self.selinux_types = sandbox, image, network, types
        self.egress = egress

    @staticmethod
    def container_name(spec: AttemptSpec) -> str:
        return (NAME_PREFIX + NOT_NAME.sub("-", f"{spec.run_id}-{spec.stage}"))[:60]

    @staticmethod
    def environment(spec: AttemptSpec) -> dict[str, str]:
        """The attempt's environment: the route's, less the agent worker's own paths, plus its
        scratch. A name the dynamic loader or the shell acts on is refused, not dropped."""
        env = {}
        for key, value in spec.environment.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or UNSAFE_ENV.match(key):
                raise ValueError(f"an attempt's environment may not set {key!r}")
            if key in ACCOUNT_HOME_ENV or key in SCRATCH_ENV or key in attempt_egress.PROXY_ENV:
                continue
            env[key] = str(value)
        return {**env, **SCRATCH_ENV}

    def command(self, spec: AttemptSpec) -> list[str]:
        """The CLI's command, as the agent worker runs it today (pac.agent.argv)."""
        return pac_agent.argv(spec.cli, spec.model, spec.prompt, spec.workdir, spec.timeout,
                              read_only=spec.read_only, max_turns=spec.max_turns)

    def argv(self, spec: AttemptSpec, name: str, command: list[str],
             path: attempt_egress.EgressPath | None = None) -> list[str]:
        selinux = self.selinux_types.get(spec.cli, "")
        env = self.environment(spec)
        if path is not None:
            env = {**env, **path.environment()}
        return self.sandbox.container_argv(
            name, spec.run_id, spec.workdir, command, image=self.image,
            network=path.network if path is not None else self.network, env=env, read_only=spec.read_only,
            labels=(KIND_LABEL, f"pac.stage={NOT_NAME.sub('-', spec.stage)}", f"pac.role={spec.role}"),
            security=(f"label=type:{selinux}",) if selinux else ())

    def run(self, spec: AttemptSpec, *, heartbeat=None, log_path: str | None = None,
            budget: pac_agent.Budget | None = None, command: list[str] | None = None) -> pac_agent.Result:
        """One attempt, to its end. heartbeat(elapsed) is called every few seconds; whatever it
        raises (the activity's cancellation) removes the container and propagates. A timeout or
        the budget (the checkout's size, the free-space floor) removes it and returns the
        classified result. SandboxError when the checkout can't be mounted safely or the
        container could not be removed. command: the CLI's command (tests); default command()."""
        name = self.container_name(spec)
        self.sandbox.remove_for_sure(name)  # an earlier try's container: it must be gone first
        command = list(command) if command is not None else self.command(spec)
        if self.egress is None:
            return self._run(spec, name, command, None, heartbeat, log_path, budget)
        path = self.egress.provision(name, spec.run_id, spec.cli)
        try:
            result = self._run(spec, name, command, path, heartbeat, log_path, budget)
        except BaseException:
            try:
                self.egress.teardown(name)
            except SandboxError as exc:
                log.error("%s: %s", name, exc)
            raise
        self.egress.teardown(name)  # SandboxError: the path may still be there
        return result

    def _run(self, spec: AttemptSpec, name: str, command: list[str], path: attempt_egress.EgressPath | None,
             heartbeat, log_path: str | None, budget: pac_agent.Budget | None) -> pac_agent.Result:
        argv = self.argv(spec, name, command, path)
        stop = None
        if budget is not None:
            last = [time.monotonic()]

            def stop(_elapsed):
                reason, last[0] = pac_agent.over_budget(budget, last[0], time.monotonic())
                return reason
        if self.sandbox.attempt_hostblock_required:
            try:
                if path is None:
                    hostblock.require_deployed()
                else:  # the policy, and this attempt's bridge and gateway registered in it
                    hostblock.require_registered(path.bridge, path.gateway)
            except hostblock.HostBlockError as exc:
                raise SandboxError(f"attempt host block preflight failed: {exc}") from exc
        self.sandbox.verify_source(spec.workdir)  # last thing before Podman mounts it
        done = self.sandbox.supervise(name, argv, spec.timeout, heartbeat, split=True,
                                      limits=(STDOUT_LIMIT, STDERR_LIMIT), stop=stop)
        note = ""
        if not done.timed_out and not done.stopped:
            if done.code == EXIT_NOT_RUN and MOUNT_REFUSED in done.err:
                note = "the attempt was not run, its container failed the mount guard: " + \
                       done.err.strip().splitlines()[-1][:300]
                log.error("%s: %s", name, note)
            elif done.code == EXIT_PODMAN and not done.out.strip():
                note = "the attempt's container could not start (podman exit 125): " + \
                       " ".join(done.err.split())[-300:]
        return pac_agent.outcome(spec.cli, command, done.out, done.err, done.code, done.seconds,
                                 timed_out=done.timed_out, exceeded=done.stopped, log_path=log_path, note=note)
