# Operations

## Where things are

| Path on the host | What |
|---|---|
| `/etc/containers/systemd/pac-*.container` | the Quadlet units; systemd names them `pac-*.service` |
| `/etc/pac-stack/` | configuration: `pac/routes.yaml`, `pac/apps/`, the control API's auth file, the secret store |
| `/var/lib/pac-stack/` | data: databases, Gitea, OpenBao, k3s, PAC's runs, state, mirrors and agent logins |
| `/usr/local/bin/pac-stack` | the operator command (`status`, `login`, `logs`, `pac`, `secret`, `ci`) |

Edit settings in the inventory and re-run the deployer rather than editing these files: the
next deploy overwrites them.

## Pruning and cleanup

Everything that grows is pruned on a schedule:

| What | Where | When | Rule |
|---|---|---|---|
| Finished CI runs | CronJob `pac-ci-pruner` in k3s | every 10 min | keeps the newest `ci_keep_completed` (5) finished PipelineRuns with their pods, logs and workspace volumes; never touches active or uncertain runs; deletes with uid/version preconditions |
| CI storage cleanup | CronJob `pac-ci-storage-guard` in k3s | every minute | keeps k3s's volume-cleanup helper schedulable under disk pressure, so deleting old workspaces can relieve it (k3s restores its own settings at every start) |
| Closed PAC workflows | `pac-temporal-prune.timer` | :05 and :35 | deletes closed `pac/` and `pac-` workflows that Temporal's own retention (`temporal_retention`, 30 days) missed, after one more day of grace; at most 100 per pass |
| Merged branches | `pac-branch-cleanup.timer` | daily 02:30 | deletes prefixed branches (`pac/…`) with no open pull request whose pull request merged at their head, or that are contained in the base branch and older than 3 days; never protected, default or plain-named branches |
| Run checkouts | the run itself | at the end of each run | removed, except for a run that waits for a decision |
| Dangling images | `pac-image-prune.timer` | weekly | `podman image prune`: old builds of the pac images |

The CI keeps the evidence PAC needs as a TaskRun result, which survives pruning of pods and
logs. To look at a pruner's last result:

```sh
sudo journalctl -u pac-temporal-prune --since today
sudo cat /var/lib/pac-stack/pac/state/temporal-prune.json
sudo pac-stack ci logs job/<pac-ci-pruner-…>
```

Every pruner defaults to a dry run when run by hand without `--apply`. For example, to
preview the branch cleanup:

```sh
sudo podman run --rm --network pac-stack --secret pac-gitea_publisher_credentials,type=mount,target=c \
  -e GITEA_CREDENTIALS=/run/secrets/c localhost/pac-stack/pac:latest \
  python -m pac_tools.branch_cleanup --url http://pac-gitea:3000 --repo pac/example-app
```

## Backups

Back up `/etc/pac-stack` and `/var/lib/pac-stack`, except the `k3s/` and `pac/runs/`
subdirectories, which are rebuilt or short-lived. For consistent database copies, stop the
units first (`systemctl stop 'pac-*'`), or dump each database:

```sh
sudo podman exec pac-openproject-db pg_dump -U openproject openproject > openproject.sql
sudo podman exec pac-temporal-db pg_dumpall -U temporal > temporal.sql
sudo podman exec pac-gitea gitea dump -f /var/lib/gitea/backup.zip
```

When OpenBao is on, its data is in `/var/lib/pac-stack/openbao`. It can't be read without
the unseal key in `/etc/pac-stack/openbao/init.json`; keep a copy of that file somewhere
safe and separate.

## Upgrades

- **PAC.** Pull this repository and run `./deploy.sh --tags pac`. The images are rebuilt
  from the checkout and the workers restart. Runs in progress continue: their state is in
  Temporal.
- **Agent CLIs.** `./deploy.sh --tags pac -e pac_cli_refresh=true`.
- **Pinned services** (Temporal, OpenProject, Gitea, OpenBao, k3s, Tekton). Change the image
  or release in `images` / `tekton_*`, back up, and deploy. Gitea and OpenProject migrate
  their databases on start; there is no going back without the backup.

## Secrets

See [configuration.md](configuration.md#secrets). In short:

```sh
sudo pac-stack secret get admin_password
echo -n 'new value' | sudo pac-stack secret put NAME    # then re-run the deployer
```

## Troubleshooting

| Symptom | Look at |
|---|---|
| A ticked item isn't picked up | `sudo pac-stack pac intake` runs one pass and prints why each item was skipped |
| A run is stuck | its page in the Temporal UI (linked from the item's first comment); `sudo pac-stack pac status pac/<app>/<item>` |
| All routes cooling | the Routes panel, or `sudo pac-stack pac router health` |
| An agent never starts | `sudo pac-stack logs pac-agent-<cli>-<account>-<pool>`; is the CLI signed in? (`sudo pac-stack login <cli>`) |
| No CI status on a PR | `sudo pac-stack ci logs deploy/pac-ci-poller`; is the repository in `pac_apps`? |
| Rerun CI | add the label `pac-ci/rerun` to the pull request |
| A service is down | `sudo pac-stack status`, then `sudo pac-stack logs <unit>` |
| OpenBao sealed after a reboot | `sudo systemctl start pac-openbao-unseal`, or unseal by hand |
