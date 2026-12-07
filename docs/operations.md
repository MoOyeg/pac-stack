# Operations

## Where things are

| Path on the host | What |
|---|---|
| `/etc/containers/systemd/pac-*.container` | the Quadlet units; systemd names them `pac-*.service` |
| `/etc/pac-stack/` | configuration: `pac/routes.yaml`, `pac/apps/`, the control API's auth file, the secret store |
| `/var/lib/pac-stack/` | data: databases, Gitea, OpenBao, k3s, PAC's runs, state, mirrors and agent logins |
| `/usr/local/bin/pac-stack` | the operator command (`status`, `login`, `logs`, `pac`, `secret`, `ci`) |
| `/run/podman/podman.sock` | Podman's API socket (`podman.socket`), mounted into `pac-sandbox` only: it starts the check containers through it |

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
| Check containers | `pac-sandbox` | when the check ends | `podman run --rm`; a timeout or a cancellation removes the container; the worker removes any left behind (label `pac.sandbox=1`) when it starts |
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
  Temporal. A run that had already verified once before the sandbox was deployed keeps
  taking the old branch at every later verify (the workflow is patched, `isolated-verify`,
  and Temporal keeps a run's answer to a patch). That branch no longer runs checks: it
  checks the scope and reports each check as not run, so the verify fails and the run ends
  at the owner's decision; stop it and start the item again. Drain such runs before the
  upgrade where you can, but nothing depends on it. A run's checkout made before the git
  metadata moved out of it is moved the first time the control worker uses it; the control
  worker closes the runs directory to group writes when it starts.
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

## Repository diagnostics

`repos` validates and inspects the enrolled repositories. It never writes: no installs,
pushes, tracker edits or branch-protection changes, and every forge request is a GET.

```sh
sudo pac-stack pac repos validate --all              # local configuration only, works offline
sudo pac-stack pac repos status --all                # plus mirror, forge and route probes
sudo pac-stack pac repos status --app example-app --json
sudo pac-stack pac repos config --app example-app --effective
```

- **validate** reads routes.yaml, each app contract in `/etc/pac/apps`, and the repository's
  own `pac.yaml` at the tip of the base branch in the local mirror. It checks that each
  role's route order resolves against routes.yaml, that every implementer account has a
  reviewer route on a different account (a run excludes the implementer's own account from
  review), and the CI settings. It also warns when the repository's `pac.yaml` removes a
  required CI status that the host set. One contract that does not load does not hide the
  others.
- **status** runs validate, then probes:
  - **mirror:** the mirror exists, has the base branch, and was fetched within
    `--stale-minutes` (default 60; the sync timer runs every `pac_mirror_sync_minutes`, 10 by
    default). Freshness is the time of the last fetch (`FETCH_HEAD`).
  - **forge:** the publisher account can see and push to the repository, the base branch
    exists (and whether the mirror is behind it), and branch protection: protected, the
    publisher cannot push to it directly, and status checks are on (`enable_status_check`)
    with the required CI status among the required contexts. Only what the forge reports
    counts: a missing or malformed permission or protection field is `unknown`, never
    assumed.
  - **ci_observed:** the newest required-status result on the most recently updated pull
    request. This is observed execution, kept apart from configuration. A repository with no
    pull requests yet is `ok` with `execution: none_observed`. That applies only when the
    forge returns an empty list. An answer of any other shape is `unknown`, for pull
    requests and commit statuses alike. A failed build is CI working,
    not a failure of the check.
  - **routes_available:** the router's view: is an implementer route open, and an
    independent reviewer route after it.

  The forge credentials are `$PAC_GITEA_PUBLISHER_CREDENTIALS` (`--credentials` to
  override). A redirect is followed only to the same origin (scheme, host and port); a
  redirect elsewhere is refused before anything is sent there, so the token never leaves
  the forge. `--timeout` (10 s by default) is a wall-clock limit on each forge request,
  covering every stage, and on the router query. At the deadline:
  - **Name lookup:** the request stops waiting and ends. The lookup itself cannot be
    interrupted, so it may finish in the background. It holds no socket and sends nothing to
    the forge. This is the only work that can outlive a request.
  - **TCP connect and TLS handshake:** these run non-blocking and stop within 0.05 s.
  - **Waiting for headers, following a redirect, or reading the body:** the request's
    connections are shut down.

  However a request ends, every connection it opened is closed before its thread ends, so
  no connection carries over into the next probe. The caller waits at most `--timeout` plus
  one second per request (the extra second is for that cleanup), so a repository, at four
  forge requests, waits at most four times that on the forge. Up to 8 repositories are
  probed at once, and `--no-router` skips the router.
- **config** prints each setting with its source: `default`, `host:<contract file>`, or, with
  `--effective`, `repository:pac.yaml@<commit>`. A run reads `pac.yaml` from its own checkout
  at the item's base commit; `--effective` shows the base branch's tip, which the next run
  starts from. A repository `pac.yaml` that is not valid UTF-8 or YAML is reported as an
  `invalid` repository contract, and the other repositories are still shown.

Each check has one result. A repository's result is its worst check's.

| Result | Meaning | Exit code |
|---|---|---|
| `ok` | passed | 0 |
| `warn` | passed, with something to know (an unprotected base branch, a mirror behind the forge) | 0 |
| `invalid` | the configuration is wrong: a contract that does not load, a route order that resolves to nothing, no independent reviewer, a branch or repository the forge does not have | 1 |
| `degraded` | the configuration is fine but a service failed: a missing or stale mirror, credentials the forge refused, an HTTP error, no route open now | 3 |
| `unknown` | the evidence could not be gathered: the forge or Temporal unreachable, no credentials, the router not queried | 4 |

The command's exit code is the worst across all repositories and the file-level errors
(precedence: invalid, degraded, unknown). Exit code 2 is a usage error, such as an
unknown `--app`.

`--json` output (schema `pac.repos/1`):

```json
{"schema": "pac.repos/1", "command": "status", "generated_at": "2026-12-05T10:00:00+00:00",
 "result": "warn", "exit_code": 0,
 "summary": {"ok": 1, "warn": 1, "unknown": 0, "degraded": 0, "invalid": 0},
 "errors": [{"id": "forge_credentials", "result": "unknown", "message": "...", "evidence": {}}],
 "repositories": [{"name": "example-app", "result": "warn",
   "checks": [{"id": "mirror", "result": "ok", "message": "...", "evidence": {"age_minutes": 4}}],
   "config": {"base_branch": {"value": "main", "source": "default"}}}]}
```

`config` appears only from `repos config`. Check ids are stable within a schema version:
`contract`, `validation`, `repository_contract`, `ci_override`, `routes`, `routes.implementer`,
`routes.reviewer`, `routes.scout`, `reviewer_independence`, `ci_config`, `mirror`, `forge`,
`base_branch`, `branch_protection`, `ci_observed`, `routes_available`, and `forge_probe`.
An unexpected failure while checking one repository is reported on that repository alone:
`invalid` during validation, `unknown` during a probe. The other repositories are still
reported. File-level errors are
`routes_file`, `apps_dir` and `forge_credentials`. The `evidence` keys are informational and
may grow. All output passes through redaction, human and JSON alike: repository names,
mapping keys, values, messages, and the unknown-`--app` error. A URL's userinfo, `token=`
style parameters, and anything shaped like a known token are masked.

## Troubleshooting

| Symptom | Look at |
|---|---|
| Is a repository ready for work? | `sudo pac-stack pac repos status --app <app>`; exit code 0 means ready |
| A ticked item isn't picked up | `sudo pac-stack pac intake` runs one pass and prints why each item was skipped |
| A run is stuck | its page in the Temporal UI (linked from the item's first comment); `sudo pac-stack pac status pac/<app>/<item>` |
| All routes cooling | the Routes panel, or `sudo pac-stack pac router health` |
| An agent never starts | `sudo pac-stack logs pac-agent-<cli>-<account>-<pool>`; is the CLI signed in? (`sudo pac-stack login <cli>`) |
| Verify fails after 10 minutes without running a check | the sandbox worker is down: `sudo pac-stack logs pac-sandbox`, `systemctl status podman.socket`; the run's error names the `run_checks` activity |
| A check fails with "the sandbox could not start" | `sudo pac-stack logs pac-sandbox` has Podman's message; is the image `pac_sandbox_image` built? does the `pac-sandbox` network exist (`podman network ls`)? |
| A check that downloads dependencies fails | the sandbox has no network: vendor the dependencies or put them in `pac_sandbox_image`. `pac_sandbox_network: isolated` is not ready for use yet ([configuration.md](configuration.md#the-check-sandbox)) |
| Verify fails with "not run: this run reached verify before checks moved to the sandbox" | the run verified once before the upgrade and keeps its old verify branch, which no longer runs checks. Nothing the implementer changes fixes it: when the run asks for a decision, stop it, and tick the item again for a new run |
| Leftover `pac-sandbox-*` containers | `sudo podman ps -a --filter label=pac.sandbox=1`; restarting `pac-sandbox` removes them. If Podman can't, the worker does not start and its log names them: `sudo podman rm -f <id>` |
| Verify fails with "the sandbox container … was not removed" or "may still be running" | Podman could not remove a check's container; `sudo podman ps -a --filter label=pac.sandbox=1` and `sudo podman rm -f` it. The run's result does not count that check |
| Verify fails with "… not mounted" or a run fails with "writable by group or others" | a run's directory, or the runs directory, is not as the control worker leaves it (a link in place of the checkout, or group write on `runs/` or `runs/<run>/`). Nothing was mounted or run. Re-run the deploy (it sets `runs/` to 2755) and look at who changed it |
| No CI status on a PR | `sudo pac-stack ci logs deploy/pac-ci-poller`; is the repository in `pac_apps`? |
| Rerun CI | add the label `pac-ci/rerun` to the pull request |
| A service is down | `sudo pac-stack status`, then `sudo pac-stack logs <unit>` |
| OpenBao sealed after a reboot | `sudo systemctl start pac-openbao-unseal`, or unseal by hand |
