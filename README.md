# pac-stack

PAC is an agent coordinator: you describe a piece of work as an item in OpenProject, tick
"Run with agents", and PAC has coding agents (Claude Code, Codex, Antigravity) implement it
in a fresh checkout. A second agent on another account reviews the work against the item's
exit criteria. PAC then opens a pull request in Gitea and waits for CI. It reports back on
the item, with the evidence when CI fails. Merging stays yours.

![One work item's path through PAC: you tick it in OpenProject, PAC claims and prepares it, agents implement and review it, PAC opens a pull request in Gitea, Tekton tests it, and PAC reports back; you merge](docs/diagrams/flow.png)

This repository holds PAC and a deployer that stands the whole stack up on one host with
Podman:

| Component | What it does | Optional |
|---|---|---|
| **Temporal** | runs PAC's workflows; its UI shows every run | can point at an existing Temporal |
| **OpenProject** | the work register: items, exit criteria, decisions | can point at an existing one |
| **Gitea** | git hosting, pull requests, commit statuses, branch protection | can point at an existing one |
| **Tekton** (in k3s) | tests each pull request and keeps the evidence | any CI that posts a commit status |
| **OpenBao** | the secret store | without it, secrets are root-only files |
| **PAC** | control worker, one agent worker per model pool, the check sandbox worker, the Routes panel | no |

Everything runs as Podman containers under systemd (Quadlet) and listens on the network.
The deployer is Ansible in a container, so the machine you deploy from needs only Podman
(or Docker) and SSH access to the target.

![What runs where: the deployer on your workstation, and on the target host OpenProject, Gitea, Tekton in k3s, PAC's control worker, agent workers, mirror sync and control API, Temporal, OpenBao and the maintenance timers](docs/diagrams/stack.png)

The diagrams' `.drawio` sources are in [docs/diagrams](docs/diagrams): edit them in
diagrams.net, or regenerate them with `gen_*.py` (needs the `rhdrawio` drawing library; set
`RHDRAWIO` to its folder).

## Quick start

```sh
cp -r inventory.example inventory
$EDITOR inventory/hosts.yml inventory/group_vars/all.yml   # target host, stack_host, apps
./deploy.sh
```

Then sign in the agent CLIs once on the target (`sudo pac-stack login claude`), file an
item and tick it. [docs/quickstart.md](docs/quickstart.md) walks through it.

## Requirements

- **Target:** a Linux host with systemd, Podman 4.9 or later, sudo, and Python 3.
  Tested on Fedora 45; RHEL 9/10 and other Podman hosts are expected to work.
- **Size, all components:** 8 vCPU, 24 GB RAM and 100 GB disk is comfortable. The agents
  share an 8 GB memory budget by default.
- **Deploying from:** any machine with Podman or Docker.
- **Accounts:** subscriptions or API access for the agent CLIs you route to.

## Documentation

- [Quick start](docs/quickstart.md): deploy, sign in, first item
- [Configuration](docs/configuration.md): every setting; using existing services
- [How PAC works](docs/architecture.md): workflows, routes, reviews, CI feedback
- [The tracker](docs/tracker.md): fields, statuses, writing a good item
- [Operations](docs/operations.md): pruning, backups, upgrades, secrets, troubleshooting
- [CI](ci/README.md): the Tekton pipeline and the `ci:` section of an app's `pac.yaml`
- [Improvements plan](docs/improvements.md): execution isolation, repository management, and PR repair
- [Phase 2 runtime evaluation](docs/phase2-runtime-evaluation.md): OpenShell compared with the Podman launcher
- [VM validation](docs/vm-validation.md): the disposable-VM sequence for the open acceptance criteria
- [VM handoff](docs/vm-handoff.md): access, ordered commands, expected results and cleanup for that sequence
- [Claude implementation prompt](docs/claude-improvements-prompt.md): handoff for building the improvements

## Layout

```
deploy.sh, deployer/     the deployer container (Ansible)
ansible/                 the playbook: one role per component
inventory.example/       a starting inventory
src/pac/                 PAC (Temporal workflows, activities, adapters)
src/pac_tools/           mirror sync and the pruners
images/                  the pac and pac-agent container images
ci/                      the Tekton CI: pipeline, poller, pruner, storage guard
tests/                   unit tests (python -m pytest)
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## License

Apache-2.0 ([LICENSE](LICENSE)).
