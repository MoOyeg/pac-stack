"""Settings: routes (cli/account/pool → task queue and cap), the app contract, queue names.

Routes are operator configuration on the host (routes.yaml, rendered by the deployer). The
app contract is the app's pac.yaml, or a sidecar in the apps directory until the app
carries one. Nothing here holds state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

CONTROL_QUEUE = "pac-control"
SANDBOX_QUEUE = "pac-sandbox"  # run_checks: the sandbox worker (pac.sandbox)
ROUTE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+$")
MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def pool_queue(route: str) -> str:
    """Task queue of a pool. route = cli/account/pool."""
    if not ROUTE.match(route):
        raise ValueError(f"not a route (cli/account/pool): {route!r}")
    return f"pac-agent/{route}"


@dataclass(frozen=True)
class Pool:
    route: str  # cli/account/pool
    cli: str
    account: str
    name: str
    models: tuple[str, ...]
    cap: int

    @property
    def queue(self) -> str:
        return pool_queue(self.route)


@dataclass(frozen=True)
class Routes:
    temporal_address: str
    namespace: str
    runs_dir: str
    environment: dict[str, str]  # scrubbed environment the CLIs run with
    pools: dict[str, Pool]  # route -> Pool
    agent_timeout: int = 7200  # seconds per attempt
    reviewer_timeout: int = 3600
    search_attributes: bool = False
    # Durable coordinator state that outlives a run's directory: the pull requests PAC opened
    # (submissions) and the CI failure evidence captured for them.
    state_dir: str = "/var/lib/pac/state"
    # Per attempt: its scratch (checkout + TMPDIR) may reach this; the runs' filesystem keeps
    # this much free whatever the attempts do. Past either, the attempt is stopped.
    attempt_scratch_gb: int = 20
    free_floor_gb: int = 15
    # Tracker names when they differ from the defaults: {fields: {key: name}, statuses:
    # {name: name}, work_type: name} (pac.tracker.DEFAULT_FIELDS / DEFAULT_STATUSES).
    tracker: dict = field(default_factory=dict)
    git_author: str = "pac <pac@localhost>"
    # An item's Checks: seconds each may take, and how the sandbox worker runs them
    # (pac.sandbox.Sandbox.from_routes reads the section; the other workers ignore it).
    check_timeout: int = 1800
    sandbox: dict = field(default_factory=dict)

    def pool_for(self, cli: str, model: str, exclude_logins=()) -> list[Pool]:
        """Pools (in file order) that serve this cli and model, skipping excluded logins (cli/account)."""
        return [
            p
            for p in self.pools.values()
            if p.cli == cli and model in p.models and f"{p.cli}/{p.account}" not in exclude_logins
        ]

    def resolve(self, spec: str, exclude_logins=()) -> list[tuple[Pool, str]]:
        """(pool, model) candidates for one entry of an app's route order.

        `cli:model` means that model on any account; `cli/account/pool` means that pool and
        its first model; `cli/account/pool:model` pins both.
        """
        pinned = None
        if ":" in spec:
            spec, pinned = spec.split(":", 1)
            if not MODEL.match(pinned):
                raise ValueError(f"bad model in route spec: {pinned!r}")
        if "/" in spec:
            pool = self.pools.get(spec)
            if pool is None or f"{pool.cli}/{pool.account}" in exclude_logins:
                return []
            model = pinned or pool.models[0]
            return [(pool, model)] if model in pool.models else []
        if pinned is None:
            raise ValueError(f"route spec needs a model: {spec!r}")
        return [(p, pinned) for p in self.pool_for(spec, pinned, exclude_logins)]


def load_routes(path) -> Routes:
    data = yaml.safe_load(Path(path).read_text()) or {}
    pools: dict[str, Pool] = {}
    for key, spec in (data.get("routes") or {}).items():
        cli, _, account = key.partition("/")
        if not cli or not account or "/" in account:
            raise ValueError(f"routes key must be cli/account: {key!r}")
        for name, pool in (spec.get("pools") or {}).items():
            route = f"{cli}/{account}/{name}"
            models = tuple(str(m) for m in (pool.get("models") or ()))
            if not models or not all(MODEL.match(m) for m in models):
                raise ValueError(f"pool {route} needs valid models")
            cap = int(pool.get("cap", 1))
            if not 1 <= cap <= 64:
                raise ValueError(f"pool {route}: cap out of range")
            pools[route] = Pool(route, spec.get("cli", cli), account, name, models, cap)
    temporal = data.get("temporal") or {}
    return Routes(
        temporal_address=str(temporal.get("address", "127.0.0.1:7233")),
        namespace=str(temporal.get("namespace", "default")),
        runs_dir=str(data.get("runs_dir", "/var/lib/pac/runs")),
        environment={str(k): str(v) for k, v in (data.get("environment") or {}).items()},
        pools=pools,
        agent_timeout=int(data.get("agent_timeout", 7200)),
        reviewer_timeout=int(data.get("reviewer_timeout", 3600)),
        search_attributes=bool(data.get("search_attributes", False)),
        state_dir=str(data.get("state_dir", "/var/lib/pac/state")),
        attempt_scratch_gb=int(data.get("attempt_scratch_gb", 20)),
        free_floor_gb=int(data.get("free_floor_gb", 15)),
        tracker=_tracker_names(data.get("tracker") or {}),
        git_author=_git_author(str((data.get("git") or {}).get("author", "pac <pac@localhost>"))),
        check_timeout=int(data.get("check_timeout", 1800)),
        sandbox=dict(data.get("sandbox") or {}),
    )


def _tracker_names(data: dict) -> dict:
    out = {}
    for key in ("fields", "statuses"):
        if data.get(key):
            out[key] = {str(k): str(v) for k, v in dict(data[key]).items()}
    if data.get("work_type"):
        out["work_type"] = str(data["work_type"])
    unknown = set(data) - {"fields", "statuses", "work_type"}
    if unknown:
        raise ValueError(f"routes.yaml tracker: unknown keys {sorted(unknown)}")
    return out


def _git_author(value: str) -> str:
    if not re.fullmatch(r"[^<>\n]+ <[^<>@\s]+@[^<>\s]+>", value):
        raise ValueError("routes.yaml git.author must look like 'Name <user@host>'")
    return value


@dataclass(frozen=True)
class App:
    """The app contract: everything the pipeline knows about one repository."""

    name: str
    mirror: str  # local read-only mirror the clone starts from
    remote: str  # URL the branch is pushed to
    forge_api: str  # Gitea API base, e.g. http://host:3080/api/v1
    forge_owner: str
    forge_repo: str
    base_branch: str = "main"
    plan_root: str = ""
    instructions: dict[str, list[str]] = field(default_factory=dict)  # role -> repo files
    dispositions: tuple[str, ...] = ("GO", "CHANGES_REQUESTED", "NO_GO", "BLOCKED")
    ci_status: str = ""  # required commit status context; empty = don't wait
    ci_wait_minutes: int = 60
    # Base URL of the CI's read-only API (the Tekton Dashboard): a failed status's run is read
    # there for evidence. Only a status target under this URL is followed; empty = no evidence.
    ci_dashboard: str = ""
    # Prefix of the Kubernetes labels the CI puts on its PipelineRuns (pr, sha, trigger).
    ci_label_prefix: str = "pac-ci.dev/"
    branch_prefix: str = "pac/"
    pr_title: str = "{item}: {subject}"
    agents: dict[str, list[str]] = field(default_factory=dict)  # role -> route specs
    review_rounds: int = 3
    max_turns: int = 60
    scout_tool_calls: int = 40

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "mirror": self.mirror,
            "remote": self.remote,
            "forge_api": self.forge_api,
            "forge_owner": self.forge_owner,
            "forge_repo": self.forge_repo,
            "base_branch": self.base_branch,
            "plan_root": self.plan_root,
            "instructions": {k: list(v) for k, v in self.instructions.items()},
            "dispositions": list(self.dispositions),
            "ci_status": self.ci_status,
            "ci_wait_minutes": self.ci_wait_minutes,
            "ci_dashboard": self.ci_dashboard,
            "ci_label_prefix": self.ci_label_prefix,
            "branch_prefix": self.branch_prefix,
            "pr_title": self.pr_title,
            "agents": {k: list(v) for k, v in self.agents.items()},
            "review_rounds": self.review_rounds,
            "max_turns": self.max_turns,
            "scout_tool_calls": self.scout_tool_calls,
        }

    def merged(self, data: dict) -> "App":
        """This app with the repository's own pac.yaml applied: the app-level keys override,
        the host-level ones (mirror, remote, forge) stay."""
        if int((data or {}).get("version", 1)) != 1:
            raise ValueError("pac.yaml: unsupported version")
        ci, publish = data.get("ci") or {}, data.get("publish") or {}
        agents = {k: [str(s) for s in v] for k, v in (data.get("agents") or {}).items()} or self.agents
        return App(
            name=self.name, mirror=self.mirror, remote=self.remote, forge_api=self.forge_api,
            forge_owner=self.forge_owner, forge_repo=self.forge_repo,
            base_branch=str(data.get("base_branch", self.base_branch)),
            plan_root=str(data.get("plan_root", self.plan_root)).strip("/"),
            instructions={k: [str(f) for f in v] for k, v in (data.get("instructions") or self.instructions).items()},
            dispositions=tuple(str(d) for d in (data.get("dispositions") or self.dispositions)),
            ci_status=str(ci.get("required_status", self.ci_status)),
            ci_wait_minutes=int(ci.get("wait_minutes", self.ci_wait_minutes)),
            ci_dashboard=self.ci_dashboard,  # host-level: what the control worker may fetch
            ci_label_prefix=self.ci_label_prefix,
            branch_prefix=str(publish.get("branch_prefix", self.branch_prefix)),
            pr_title=str(publish.get("pr_title", self.pr_title)),
            agents=agents, review_rounds=int(data.get("review_rounds", self.review_rounds)),
            max_turns=int(data.get("max_turns", self.max_turns)),
            scout_tool_calls=int(data.get("scout_tool_calls", self.scout_tool_calls)),
        )

    @classmethod
    def from_dict(cls, data: dict) -> "App":
        return cls(
            name=data["name"],
            mirror=data["mirror"],
            remote=data["remote"],
            forge_api=data["forge_api"],
            forge_owner=data["forge_owner"],
            forge_repo=data["forge_repo"],
            base_branch=data.get("base_branch", "main"),
            plan_root=data.get("plan_root", ""),
            instructions={k: list(v) for k, v in (data.get("instructions") or {}).items()},
            dispositions=tuple(data.get("dispositions") or ("GO", "CHANGES_REQUESTED", "NO_GO", "BLOCKED")),
            ci_status=data.get("ci_status", ""),
            ci_wait_minutes=int(data.get("ci_wait_minutes", 60)),
            ci_dashboard=data.get("ci_dashboard", ""),
            ci_label_prefix=data.get("ci_label_prefix", "pac-ci.dev/"),
            branch_prefix=data.get("branch_prefix", "pac/"),
            pr_title=data.get("pr_title", "{item}: {subject}"),
            agents={k: list(v) for k, v in (data.get("agents") or {}).items()},
            review_rounds=int(data.get("review_rounds", 3)),
            max_turns=int(data.get("max_turns", 60)),
            scout_tool_calls=int(data.get("scout_tool_calls", 40)),
        )


def load_app(path) -> App:
    """An app contract file (pac.yaml or a sidecar). Validates the parts the pipeline relies on."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    if int(data.get("version", 1)) != 1:
        raise ValueError("pac.yaml: unsupported version")
    forge = data.get("forge") or {}
    ci = data.get("ci") or {}
    publish = data.get("publish") or {}
    agents = {k: [str(s) for s in v] for k, v in (data.get("agents") or {}).items()}
    for role in ("implementer", "reviewer"):
        if not agents.get(role):
            raise ValueError(f"pac.yaml: agents.{role} is empty")
    prefix = str(publish.get("branch_prefix", "pac/"))
    if not re.fullmatch(r"[A-Za-z0-9._-]+/", prefix):
        raise ValueError("pac.yaml: publish.branch_prefix must be like 'pac/'")
    return App(
        name=str(data["repository"]),
        mirror=str(data["mirror"]),
        remote=str(data["remote"]),
        forge_api=str(forge["api"]).rstrip("/"),
        forge_owner=str(forge["owner"]),
        forge_repo=str(forge["repo"]),
        base_branch=str(data.get("base_branch", "main")),
        plan_root=str(data.get("plan_root", "")).strip("/"),
        instructions={k: [str(f) for f in v] for k, v in (data.get("instructions") or {}).items()},
        dispositions=tuple(str(d) for d in (data.get("dispositions") or ("GO", "CHANGES_REQUESTED", "NO_GO", "BLOCKED"))),
        ci_status=str(ci.get("required_status", "")),
        ci_wait_minutes=int(ci.get("wait_minutes", 60)),
        ci_dashboard=str(ci.get("dashboard", "")).rstrip("/"),
        ci_label_prefix=str(ci.get("label_prefix", "pac-ci.dev/")),
        branch_prefix=prefix,
        pr_title=str(publish.get("pr_title", "{item}: {subject}")),
        agents=agents,
        review_rounds=int(data.get("review_rounds", 3)),
        max_turns=int(data.get("max_turns", 60)),
        scout_tool_calls=int(data.get("scout_tool_calls", 40)),
    )


def load_apps(directory) -> dict[str, App]:
    apps = {}
    for path in sorted(Path(directory).glob("*.yaml")):
        app = load_app(path)
        apps[app.name] = app
    return apps
