# Quick start

This deploys the whole stack to one host, signs the agents in and runs a first item.

## 1. A host

Use any Linux host with systemd and Podman 4.9 or later. Fedora is what this is tested on.
You need an account on it that can `sudo`, and SSH access from the machine you deploy
from. With every component on, plan for 8 vCPU, 24 GB RAM and 100 GB disk.

## 2. The inventory

```sh
cp -r inventory.example inventory
```

- `inventory/hosts.yml`: the target's address and SSH user.
- `inventory/group_vars/all.yml`:
  - `stack_host`: the name or address people use to reach the stack. Every link PAC posts
    is built from it.
  - `pac_apps`: the repositories PAC works on. `create: true` makes a new repository in Gitea.
  - `pac_routes`: which agent CLIs and models PAC may use, and how many attempts at once.

[configuration.md](configuration.md) lists every setting. To use a service you already run
(say your own Gitea), turn that component off and point PAC at the service.

## 3. Deploy

```sh
./deploy.sh
```

The first run takes 15–30 minutes: it pulls images, builds the PAC images on the target
and seeds OpenProject. Running it again changes only what changed. It ends by printing the
URLs:

| | Default |
|---|---|
| OpenProject | `http://<stack_host>:8080` |
| Gitea | `http://<stack_host>:3000` |
| Temporal UI (read-only) | `http://<stack_host>:8233` |
| Tekton Dashboard (read-only) | `http://<stack_host>:9097` |
| Routes panel | `http://<stack_host>:8480/routes` |

The administrator of OpenProject and Gitea is `pacadmin`. Its password is on the host:

```sh
sudo pac-stack secret get admin_password
```

## 4. Sign the agent CLIs in

The agents use your subscriptions. Sign each CLI in once, on the target:

```sh
sudo pac-stack login claude     # then /login inside Claude Code, then /exit
sudo pac-stack login codex      # or: sudo pac-stack login codex login --device-auth
```

The logins are kept in `/var/lib/pac-stack/pac/agent-home`, which every agent container
mounts. Nothing else in the stack can read them.

## 5. Give the repository its CI settings

Add a `pac.yaml` to the repository's base branch. [ci/README.md](../ci/README.md)
describes the whole `ci:` section. For a Python project:

```yaml
version: 1
ci:
  image: docker.io/library/python:3.12-slim
  setup: pip install -q -r requirements.txt pytest
  test: python -m pytest -q --junitxml=junit.xml
  junit: junit.xml
  compare_base: true      # failures already on the base branch don't count against the PR
```

Also commit the instruction files named in `pac_apps` (e.g. `AGENTS.md`): this is what the
agents read about your project.

## 6. A first item

In OpenProject, open the project **PAC work** and create a work package of type
**Work item**:

| Field | Example |
|---|---|
| Subject | Add a `--version` flag |
| Item ID | `EX-1` |
| Repository | `example-app` (the app's `name`) |
| Base ref | the full 40-character commit to start from |
| Exit criteria | `- running with --version prints the version and exits 0` (a bullet per criterion) |
| Scope | `src/` and `tests/`, one path per line: what the agent may change |
| Checks | `python -m pytest -q tests/test_cli.py`: commands that must pass |
| Readiness | `LOCAL_READY` |

Tick **Run with agents**. Within five minutes PAC claims it: the status becomes In
progress, and a comment links the run in the Temporal UI. When the reviewer accepts the
work, PAC opens a pull request. Once CI passes and every criterion is met, the item moves to
**In review**. Merge the pull request and PAC sets the item to Done.

When PAC needs you, it ticks **Owner decision needed** and mentions you in a comment.
Answer with a comment on the item; Intake relays it to the waiting run.

[tracker.md](tracker.md) covers the fields in detail.

## Useful commands on the host

```sh
sudo pac-stack status               # units and containers
sudo pac-stack pac list             # PAC's runs
sudo pac-stack pac status pac/example-app/EX-1
sudo pac-stack logs pac-control-worker -f
sudo pac-stack ci get pipelineruns  # the CI's runs
```
