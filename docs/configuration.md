# Configuration

All settings live in the inventory, usually `inventory/group_vars/all.yml`. Defaults are in
[ansible/roles/common/defaults/main.yml](../ansible/roles/common/defaults/main.yml); set only
what differs. Re-run `./deploy.sh` after a change; `--tags <role>` limits it to one part.

## Where the stack runs

| Setting | Default | Meaning |
|---|---|---|
| `stack_host` | the inventory address | name or address users and other hosts use; every link is built from it |
| `stack_bind_address` | `0.0.0.0` | where published ports listen; `127.0.0.1` keeps everything local |
| `bind.<service>` | `stack_bind_address` | per service; `bind.temporal` defaults to `127.0.0.1` (no authentication on gRPC) |
| `ports.<service>` | see the defaults file | `openbao` 8200, `temporal` 7233, `temporal_ui` 8233, `openproject` 8080, `gitea` 3000, `tekton_dashboard` 9097, `pac_control_api` 8480 |
| `stack_root` | `/var/lib/pac-stack` | all persistent data |
| `stack_etc` | `/etc/pac-stack` | configuration and the local secret store |
| `stack_firewalld` | `true` | open the published ports when firewalld runs |
| `stack_admin_user` / `stack_admin_email` | `pacadmin` | administrator of OpenProject and Gitea; also the PAC owner PAC mentions |

Health checks during the deploy go to `127.0.0.1`, so a bind address must be `0.0.0.0` or
`127.0.0.1`.

Everything is served over plain HTTP. To use TLS, put a reverse proxy in front, and set
`stack_host` and `pac_control_tls: true` to match. OpenBao can serve TLS itself
(`openbao_tls_cert`, `openbao_tls_key`).

## Components and existing services

Each `enable_*` setting (`openbao`, `temporal`, `openproject`, `gitea`, `tekton`) defaults to
`true`. When you turn a component off, fill in `external`:

```yaml
enable_gitea: false
external:
  gitea_url: https://git.example.org
```

| Off | Set | And store these secrets first |
|---|---|---|
| Temporal | `external.temporal_address` (`host:7233`), `external.temporal_ui_url` | — |
| OpenProject | `external.openproject_url`, `external.openproject_owner_id` | `openproject_api_key` |
| Gitea | `external.gitea_url` | `gitea_reader_token`, `gitea_publisher_token` (and `gitea_ci_token` for the CI) |
| Tekton | `external.ci_dashboard_url` (empty: PAC waits for the status but reads no evidence) | — |
| OpenBao | `external.openbao_addr`, or nothing (local files) | a token in `/etc/pac-stack/openbao/deployer-token` |

To store a secret, run this on the target; the value is read from stdin:

```sh
sudo /usr/local/libexec/pac-stack/secret put openproject_api_key
```

What an existing service needs:

- **OpenProject.** A project (`openproject_project`) with a work-package type and the
  custom fields and statuses in [tracker.md](tracker.md). There is also a coordinator
  account whose API key PAC uses; it must be a member of that project with permission to
  edit work packages, comment and manage relations. Custom fields can't be created through
  OpenProject's API. Either create them by hand, or run
  `ansible/roles/openproject/files/configure.rb` with `rails runner` in your OpenProject.
  If your fields or statuses have other names, map them with `pac_tracker` (below).
- **Gitea**, with three accounts:
  - a reader with read access (`read:repository`, `read:user`);
  - a publisher with write access (`write:repository`, `write:issue`, `read:user`), which
    pushes `pac/` branches and opens pull requests;
  - for the CI, a third with write access (`write:repository`, `write:issue`, `read:user`).

  Protect each base branch so the publisher can't push to it.
- **CI.** Any CI works if it posts a commit status named `<ci_status_prefix>/<app>` on
  pull requests. Failure evidence is read only from a Tekton Dashboard.

## Apps: the repositories PAC works on

```yaml
pac_apps:
  - name: example-app           # Gitea repository name, and the app's name in PAC
    owner: pac                  # Gitea owner (default gitea_org)
    create: true                # create it in Gitea if missing
    protect: true               # protect the base branch (default true)
    base_branch: main
    plan_root: docs/plans       # where plan-only items write their plan
    instructions:               # repository files given to each role
      implementer: [AGENTS.md]
      reviewer: [REVIEW.md]
    agents:                     # route order per role (default pac_default_agents)
      implementer: [claude:claude-opus-5-5, codex:gpt-6-luna]
      reviewer: [codex:gpt-6-luna, claude:claude-opus-5-5]
      scout: []
    ci: {wait_minutes: 60}
    review_rounds: 3
    max_turns: 60
```

The repository's own `pac.yaml` can override the app-level keys (`base_branch`,
`plan_root`, `instructions`, `agents`, `review_rounds`, `max_turns`, `ci.required_status`,
`ci.wait_minutes`). It can't change where PAC pushes or which CI host it reads. Its `ci:`
section also configures the Tekton pipeline ([ci/README.md](../ci/README.md)).

A route spec is `cli:model` (that model on any pool that serves it), `cli/account/pool`
(that pool's first model) or `cli/account/pool:model`. The reviewer always runs on a
different account from the implementer.

## Routes: agent CLIs, accounts and pools

```yaml
pac_routes:
  claude/a:                     # cli/account
    cli: claude
    pools:                      # a pool is one quota bucket: one container each
      standard: {models: [claude-opus-5-5, claude-sonnet-5-5], cap: 2}
      fable:    {models: [claude-fable-5-1], cap: 1}
  codex/a:
    cli: codex
    pools:
      default: {models: [gpt-6-luna], cap: 2}
```

`cap` is the number of attempts that may run at once on that pool. When a pool reports a
usage limit, PAC cools it until the reset time and fails over to the next route in the
item's order. The Routes panel shows each route's state and lets an operator pause or
resume one.

| Setting | Default | Meaning |
|---|---|---|
| `pac_clis` | the CLIs in `pac_routes` | CLIs installed in the agent image (`claude`, `codex`, `agy`) |
| `pac_cli_refresh` | `false` | rebuild the agent image to update the CLIs |
| `pac_agent_timeout` / `pac_reviewer_timeout` | 7200 / 3600 | seconds per attempt |
| `pac_agents_memory_high` / `_max` | `7G` / `8G` | memory all agent containers share (systemd slice) |
| `pac_agents_tasks_max` | 4096 | processes they may run |
| `pac_agent_tmp_size` | `2G` | each agent container's private `/tmp` |
| `pac_attempt_scratch_gb` | 20 | an attempt's checkout and scratch space, past which it is stopped |
| `pac_free_floor_gb` | 15 | free disk the attempts must leave |
| `pac_sandbox_network` | `none` | the check containers' network: keep `none`; `isolated` (below) is not ready for use |
| `pac_sandbox_network_accept_host_exposure` | `false` | the deploy refuses `isolated` unless this is `true` (below) |
| `pac_sandbox_image` | `images.pac_agent` | the image the checks run in (it has the build toolchain) |
| `pac_sandbox_memory` / `pac_sandbox_pids` | `4G` / 1024 | limits of each check's container |
| `pac_sandbox_concurrency` | 4 | checks running at once, across all runs |
| `pac_check_timeout` | 1800 | seconds each check may take |
| `pac_intake_minutes` | 5 | how often Intake looks for ticked items (0 turns it off) |
| `pac_mirror_sync_minutes` | 10 | how often the read-only mirrors are fetched |
| `pac_git_author` | `pac <pac@stack_host>` | author of PAC's commits |
| `pac_control_users` | `[{actor: owner, role: owner}]` | Routes panel users (roles `reader`, `operator`, `owner`) |

## The check sandbox

An item's Checks are commands from the repository and the work item, so PAC runs each one in
a disposable container of its own, started by the `pac-sandbox` worker ([architecture.md](architecture.md#containers-and-users)).
The container has the run's checkout, a read-only root filesystem, a `/tmp` of
`pac_agent_tmp_size`, no capabilities, the memory and pids limits above, and this
environment: `LANG`, `HOME=/tmp/home`, `TMPDIR=/tmp`, `PAC_SANDBOX=1` and the image's `PATH`.
Nothing of the control worker's reaches it. Its `/run/secrets` is an empty, read-only tmpfs:
Podman's `mounts.conf` otherwise puts the host's default mounts there in every container (on
RHEL, `/usr/share/rhel/secrets`: the subscription certificate and its private key). The agent
containers get the same empty `/run/secrets`. Before the check's command, the container's
first process (`src/pac/sandbox_guard.sh`, run as `--entrypoint /bin/sh`) reads its own mount
table. It refuses to run the check (exit 126, "refused to run the check") unless every mount
is one PAC expects, by destination, filesystem, source and options:
- the checkout, from its run directory, `nosuid,nodev`;
- `/run/secrets` as that empty tmpfs;
- the mounts Podman sets up for every container;
- all of them private, so nothing mounted on the host later can appear inside.

`sandbox.environment` may not set dynamic-loader or shell-startup variables (`LD_*`,
`BASH_ENV`, `ENV`, `IFS`, …). So a `mounts.conf` entry aimed
at another path stops every check instead of reaching it. The agent containers have no such
guard yet, and `tools/validate-sandbox-host.sh` reports such an entry.

`pac_sandbox_network` decides what a check can reach:

| Value | A check reaches | Use when |
|---|---|---|
| `none` (default) | nothing: the container has no network interface but loopback | the checks run on what the checkout has (vendored or image-provided dependencies) |
| `isolated` | the internet, through the `pac-sandbox` Podman network (`isolate=strict`): no container of the stack, and no other Podman network; but also the host's own published ports (below) | **not ready for use**: incomplete until the host's addresses are blocked from that network and that is tested against the deployment host's firewall |

Use `none`. `isolated` is incomplete: one exception remains, and nothing in PAC closes it yet. A port the host publishes
on all addresses (`bind.<service>: 0.0.0.0`, the default for OpenProject, Gitea and the
Tekton Dashboard) is reachable from the network's gateway address, as from any client on the
network. Temporal is bound to `127.0.0.1` by default and is not. Closing it means blocking
the `pac-sandbox` network's subnet from every address of the host, in the deployment host's
own firewall, and testing that there; until the deployer does that, `isolated` stays
incomplete, and the deploy refuses it unless `pac_sandbox_network_accept_host_exposure: true`
says the operator accepts the exception. The flag is rendered into `routes.yaml` as
`sandbox.host_exposure_acknowledged`, which PAC checks too. With it, the sandbox worker
reports the network as *not isolated, exposure acknowledged*. Only `none` is reported as
isolated. The same class of exposure shows with rootless
Podman: a check on an `isolate=strict` network reached a listener on the host's `0.0.0.0`
through `host.containers.internal` (2026-11-28, RHEL 9.6, Podman 5.4); with `none` it reached
nothing (`tests/pac/test_pac_sandbox_integration.py::test_no_network_reaches_no_listener_of_the_host`). Secrets and the control plane are never on that path: Gitea's API still needs a
token, and the sandbox has none.

Checks that need credentials (a private package index) get them through the image or through
`sandbox.environment` in `routes.yaml` (deployer-rendered; not from the repository), never from
PAC's own.

## Tracker names

New installs get the default names. To use an existing project's names, map them:

```yaml
pac_tracker:
  work_type: Task item
  fields: {item_id: Legacy ID, readiness: Readiness (legacy)}
  statuses: {Done: Closed}
```

The field keys are `item_id`, `repository`, `base_ref`, `exit_criteria`, `readiness`,
`criteria_status`, `scope`, `checks`, `run` and `decision`. The status names are `New`,
`In progress`, `In review`, `Blocked` and `Done`.

## CI

| Setting | Default | Meaning |
|---|---|---|
| `ci_status_prefix` | `pac-ci` | commit status context `<prefix>/<app>` |
| `ci_label_prefix` | `pac-ci/` | Gitea labels: `pac-ci/rerun`, `pac-ci/priority` |
| `ci_k8s_label_prefix` | `pac-ci.dev` | Kubernetes labels on PipelineRuns |
| `ci_keep_completed` | 5 | finished runs kept with their logs |
| `ci_poll_seconds` | 30 | how often the poller looks at open pull requests |
| `ci_pipeline_timeout` | `2h` | |
| `ci_extra_config` | `{}` | more keys for the `pac-ci-config` ConfigMap (`MAX_ACTIVE`, `WORKSPACE_SIZE`, …) |

## Secrets

Generated secrets are stored once and handed to containers as Podman secrets (`pac-<name>`).
The store is OpenBao, kv v2 at `pac-stack/`, when OpenBao is on. Otherwise it is
`/etc/pac-stack/secrets/` (root, 0600). Names you may need:

| Name | What |
|---|---|
| `admin_password` | the `pacadmin` password (OpenProject, Gitea) |
| `openproject_api_key` | PAC's OpenProject API key |
| `gitea_{reader,publisher,ci}_token` | the bots' Gitea tokens |
| `pac_control_token_<actor>` | a Routes panel user's access token |

`sudo pac-stack secret get NAME` prints one. To rotate one, `put` a new value and re-run the
deployer. Gitea tokens are replaced automatically when they stop working.

With OpenBao on, the deployer initializes it with a single key share. It keeps the unseal
key and root token in `/etc/pac-stack/openbao/init.json` (root only), and
`openbao_auto_unseal: true` unseals at boot. That is convenient, and it is no stronger than
root on the host. To harden it:
- set `openbao_auto_unseal: false`;
- move `init.json` off the host;
- unseal by hand after a reboot (`podman exec -it pac-openbao bao operator unseal`).
