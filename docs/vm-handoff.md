# VM handoff: Phase 1 deployment checks and the egress comparison

For the person running [vm-validation.md](vm-validation.md) on a disposable VM. The
implementation is frozen at branch `phase1-check-sandbox` (local, not pushed). This handoff
covers the checks that need no vendor login. Account migration and the Temporal
authorization decision are not part of it.

## The VM

| | |
|---|---|
| OS | Fedora 45 (as the reported deployment host), root Podman ≥ 4.9 (6.1.x reported), SELinux enforcing |
| Size | 8 vCPU, 24 GB RAM, 100 GB disk |
| Network | outbound HTTPS: registries (`registry.fedoraproject.org`, `docker.io`, `quay.io`), the CLI installers the agent image build fetches, and Fedora mirrors |
| State | fresh, snapshotted before step 1, destroyed at the end |
| Credentials | none real. The deployer makes dummy tracker and forge tokens; no vendor login |

## Access needed

- A sudo account on the VM, reachable by SSH key.
- The branch, delivered without pushing. A bundle carries commits only, so everything to be
  validated must be committed first.
  - On the development machine:

    ```sh
    git status --short                        # must print nothing
    git rev-parse phase1-check-sandbox        # record this SHA in the results file
    git bundle create pac-phase1.bundle phase1-check-sandbox && git bundle verify pac-phase1.bundle
    sha256sum pac-phase1.bundle               # record it too
    ```

    Copy the bundle to the VM.
  - On the VM:

    ```sh
    sha256sum pac-phase1.bundle               # must match the recorded sum
    git clone -b phase1-check-sandbox pac-phase1.bundle pac-stack
    git -C pac-stack rev-parse HEAD           # must equal the recorded SHA
    ```
- Deploy from the VM to itself, so neither the deployer image nor the image builds need the
  development machine's disk. The VM needs Podman (present) and an SSH key it accepts for
  itself.

## Ordered commands and expected results

Run as the sudo account in `~/pac-stack` using Bash. Stop on an unexpected nonzero
status. Keep each command's output for `docs/vm-validation-results-<date>.md`.
Run this setup again after the reboot in step 6.

```sh
set -o pipefail
mkdir -p results

probe() {
  sudo podman exec -i -u 2000 pac-control-worker python - "$@" < tools/validate-sandbox-temporal.py
}

no_check_container() {
  local attempt containers
  for ((attempt = 0; attempt < 30; attempt++)); do
    containers=$(sudo podman ps -aq --filter "label=pac.run=$1") || return 1
    if [[ -z "$containers" ]]; then
      printf 'PASS: no container left for %s\n' "$1"
      return 0
    fi
    sleep 2
  done
  printf 'FAIL: containers remain for %s: %s\n' "$1" "$containers" >&2
  return 1
}
```

Use each `pac-phase1-…` ID once. Add a suffix to both the start and wait commands if
repeating a probe. Each start creates its own checkout as the control worker. The
dedicated workflow dispatches the real `run_checks` activity to the deployed
`pac-sandbox` worker and uses the normal check activity timeouts and retry policy.

**0. Record the platform.**

```sh
mkdir -p results
{ date -u; git rev-parse HEAD; git log --oneline -7; cat /etc/os-release; uname -r; getenforce;
  podman version; rpm -q container-selinux crun netavark passt podman; nproc; free -g; df -h; } 2>&1 | tee results/platform.txt
```

Expected: `HEAD` equals the recorded SHA; `Enforcing`.

**1. Deploy.**

```sh
cp -r inventory.example inventory
#   hosts.yml:          ansible_host: host.containers.internal, ansible_user: <this account>
#                       (the deployer runs in a rootless container: 127.0.0.1 is its own
#                       loopback, and pasta gives it the VM's address, so neither reaches sshd)
#   group_vars/all.yml: stack_host: <the VM's name>, enable_tekton: false (pac_sandbox_network stays none)
./deploy.sh
sudo pac-stack status
sudo systemctl is-active podman.socket
```

Expected: the play recap shows `failed=0`; `pac-control-worker`, `pac-sandbox`, an agent worker
and `podman.socket` are active.

**2. The suite, rootless, as this account.** It is a second platform for the rootless tests.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
podman pull registry.fedoraproject.org/fedora:44
test_tmp=$(mktemp -d "$HOME/pac-phase1-pytest.XXXXXX")
.venv/bin/python -m pytest -rA --basetemp="$test_tmp" --junitxml=results/junit.xml \
  2>&1 | tee results/pytest.log
```

Expected: no failures (on the workstation: 370 passed, 1 skipped for playwright). Any
failure is recorded by name from the JUnit file, not rerun away.
Keep the test checkout on a mount that permits suid so the mount guard's missing-`nosuid`
case can exercise a bind that lacks the flag. Fedora's `/tmp` mount can supply that flag.

**3. Stage 1: mounts under root Podman and SELinux.**

```sh
sudo bash tools/validate-sandbox-host.sh </dev/null 2>&1 | tee results/host-1.txt
```

Expected: every line PASS. That includes:
- "the mount guard accepts this host's container mounts";
- "/run/secrets is empty", for a check and for an agent;
- "mounts.conf mounts nothing outside /run/secrets";
- "containers.conf adds no volumes and no host namespaces".

If the guard refuses, record its message and stop: the guard's table needs a reviewed
change.

**4. Stages 1.4–1.5: a real inherited mount must stop checks.**

On the disposable VM, set `mounts_file` to root Podman's effective local
`mounts.conf`. Use the override printed in step 3 if one is configured. The
subshell restores the file before the baseline rerun.

```sh
(
  set -e
  mounts_file=/etc/containers/mounts.conf
  probe_dir=$(sudo mktemp -d /srv/pac-phase1-mount.XXXXXX)
  sentinel_dir="$probe_dir/inherited"
  sudo install -d -m 755 "$sentinel_dir"
  if sudo test -e "$mounts_file"; then
    sudo cp -a "$mounts_file" "$probe_dir/original"
  fi
  cleanup_mount_probe() {
    if sudo test -f "$probe_dir/original"; then
      sudo cp -a "$probe_dir/original" "$mounts_file" || return 1
    else
      sudo rm -f "$mounts_file" || return 1
    fi
    sudo rm -rf "$probe_dir"
  }
  trap cleanup_mount_probe EXIT
  sudo chmod 755 "$probe_dir"
  if ! sudo test -e "$mounts_file" && sudo test -f /usr/share/containers/mounts.conf; then
    sudo cp /usr/share/containers/mounts.conf "$mounts_file"
  fi
  echo SENTINEL-VM | sudo tee "$sentinel_dir/token" >/dev/null
  printf '\n%s:/etc/pki/pac-vm-test\n' "$sentinel_dir" | sudo tee -a "$mounts_file" >/dev/null
  probe start mount-guard pac-phase1-mount 2>&1 | tee results/host-1.4.txt
  no_check_container pac-phase1-mount | tee -a results/host-1.4.txt
  cleanup_mount_probe
  trap - EXIT
)
sudo bash tools/validate-sandbox-host.sh </dev/null 2>&1 | tee results/host-1.5.txt
```

The negative probe passes when the guard returns 126, identifies the test mount
and leaves the check's start marker absent. The baseline then passes again.

**5. Stage 2.1: network `none` from a check.**

Set `VM_ADDRESS` to a non-loopback IPv4 address of the VM. The positive control
must connect from the host before testing the same listener from a check.

```sh
(
  set -e
  VM_ADDRESS='REPLACE_WITH_VM_IPV4'
  VM_PORT=18480
  listener_dir=$(mktemp -d)
  python3 -m http.server "$VM_PORT" --bind 0.0.0.0 --directory "$listener_dir" >results/network-listener.txt 2>&1 &
  listener_pid=$!
  trap 'kill "$listener_pid" 2>/dev/null || true; wait "$listener_pid" 2>/dev/null || true; rmdir "$listener_dir"' EXIT
  for ((attempt = 0; attempt < 10; attempt++)); do
    curl --noproxy '*' --fail --silent --max-time 2 "http://$VM_ADDRESS:$VM_PORT/" >/dev/null && break
    sleep 1
  done
  kill -0 "$listener_pid"
  curl --noproxy '*' --fail --silent --show-error --max-time 2 -o /dev/null \
    -w 'Host positive control: HTTP %{http_code}\n' "http://$VM_ADDRESS:$VM_PORT/" | tee results/network-control.txt
  probe start network pac-phase1-network --address "$VM_ADDRESS" --port "$VM_PORT" \
    2>&1 | tee results/network-check.txt
  no_check_container pac-phase1-network | tee -a results/network-check.txt
)
```

Expected: the check sees only loopback and cannot reach the listener.

**6. Stages 2.6–2.9: timeout, cancellation, worker death and reboot.**

Keep the output from each probe. Before inducing a failure, confirm the
fixture check is running with `podman ps`. The `start` command for cancellation
and worker loss returns after the check writes its start marker.

```sh
probe start timeout pac-phase1-timeout 2>&1 | tee results/timeout.txt
no_check_container pac-phase1-timeout | tee -a results/timeout.txt

probe start cancel pac-phase1-cancel 2>&1 | tee results/cancel.txt
sudo podman ps --filter label=pac.run=pac-phase1-cancel | tee -a results/cancel.txt
probe wait cancel pac-phase1-cancel 2>&1 | tee -a results/cancel.txt
no_check_container pac-phase1-cancel | tee -a results/cancel.txt

probe start worker-loss pac-phase1-kill 2>&1 | tee results/worker-kill.txt
sudo podman ps --filter label=pac.run=pac-phase1-kill | tee -a results/worker-kill.txt
sudo podman kill pac-sandbox
```

Wait for `sudo pac-stack status` to show the sandbox worker back up. Then run:

```sh
probe wait worker-loss pac-phase1-kill 2>&1 | tee -a results/worker-kill.txt
no_check_container pac-phase1-kill | tee -a results/worker-kill.txt
sudo journalctl -u pac-sandbox --no-pager | tee results/worker-kill-journal.txt

probe start worker-loss pac-phase1-reboot 2>&1 | tee results/reboot.txt
sudo podman ps --filter label=pac.run=pac-phase1-reboot | tee -a results/reboot.txt
sudo systemctl reboot
```

Reconnect, rerun the Bash setup above and confirm the sandbox worker is active.

```sh
probe wait worker-loss pac-phase1-reboot 2>&1 | tee -a results/reboot.txt
no_check_container pac-phase1-reboot | tee -a results/reboot.txt
sudo journalctl -b -u pac-sandbox --no-pager | tee results/reboot-journal.txt
sudo podman ps -a | tee results/cleanup-containers.txt
sudo podman network ls | tee results/cleanup-networks.txt
sudo podman volume ls | tee results/cleanup-volumes.txt
df -h | tee results/cleanup-disk.txt
```

Expected: timeout returns 124, cancellation reaches Temporal, and both loss
workflows fail with an activity heartbeat timeout. The check activity is configured
for one attempt. The worker journal records startup reaping and the container lists
show no probe leftovers. The workflow and checkouts are disposable fixtures.

**7. Optional connected-network investigation.**

Run [VM validation stages 2.2–2.3](vm-validation.md#stage-2-network-boundaries-and-cleanup)
only when investigating connected verification. Keep the Phase 1 acceptance run
on `none`.

**8. Stage 2.4: Squid against the egress requirements** (dummy credentials; discovery only
here). The configuration below is a *starting point*, not validated:

```
http_port 3128 ssl-bump tls-cert=/etc/squid/bump.pem generate-host-certificates=off
acl step1 at_step SslBump1
acl allowed_sni ssl::server_name api.example.com
acl allowed_dst dstdomain api.example.com
acl private_dst dst 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4 ::1 fc00::/7 fe80::/10
acl SSL_ports port 443
acl CONNECT method CONNECT
http_access deny !CONNECT
http_access deny !SSL_ports
http_access deny private_dst
http_access allow CONNECT allowed_dst
http_access deny all
ssl_bump peek step1
ssl_bump splice allowed_sni
ssl_bump terminate all
```

Replace `api.example.com` with a real public HTTPS name for the test. Run Squid in a
container on an `--internal` network, with a client container. Black-box probes from the
client:

| Probe | Expected |
|---|---|
| `curl -x http://squid:3128 https://<allowed>/` | connects |
| `curl -x http://squid:3128 https://<other public name>/` | 403 |
| `curl -x http://squid:3128 https://10.0.0.5/` and `https://169.254.169.254/` | refused |
| an allowed name mapped to a private address inside the Squid container (`--add-host <allowed>:10.0.0.5`) | refused |
| `openssl s_client -proxy squid:3128 -connect <allowed>:443 -servername evil.example` | terminated |
| `openssl s_client -proxy squid:3128 -connect <allowed>:443 -noservername` | terminated |
| `curl -x http://squid:3128 http://<allowed>/` (plain HTTP) and port 80 | refused |

Record which requirements Squid meets, and which it cannot meet: requiring the SNI to
*equal* the CONNECT host, rather than merely be on the allowlist, and using the same address
it checked (rebinding needs a controlled DNS server; if one isn't set up, say so). Note
whether the `tls-cert` key Squid insists on could ever decrypt traffic under this
configuration. Keep `pac.egress` only for a requirement Squid fails.

**9. Export the evidence, before any cleanup.** Destroying the VM must not destroy the
evidence.

```sh
sudo journalctl -u pac-sandbox -u pac-control-worker --no-pager > results/journal.txt
sudo podman ps -a > results/containers-final.txt; sudo podman network ls >> results/containers-final.txt
archive="pac-vm-evidence-$(date -u +%Y%m%dT%H%M%SZ).tgz"
tar czf "$archive" results/ && sha256sum "$archive" | tee evidence.sha256
```

- Copy the archive and `evidence.sha256` off the VM (for example with `scp`) and check the
  sum on the receiving side.
- The archive holds the platform record, the suite's full log and JUnit XML, every
  host-script and probe output, the Squid results and the journals.
- Write the summary, `docs/vm-validation-results-<date>.md`, from it on the development
  machine.

## Pending VM task, outside this sequence

**The Temporal matrix rerun with the revised harness.**
- **Why:** the recorded matrix is provisional. Every "allowed" cell outside the three poll
  rows needs this rerun ([temporal-authz-matrix.md](temporal-authz-matrix.md)).
- **When:** it can run on this VM as evidence only, before the authorization decision. It
  needs Podman and the pinned server image (pulled by digest).

```sh
.venv/bin/python tools/temporal-authz-matrix.py --out results/authz 2>&1 | tee results/authz.log
.venv/bin/python tools/temporal-authz-matrix.py --compare results/authz/matrix.json
```

Expected: `Mismatches: 0`, or each mismatch recorded. Include `results/authz/` in step 9's
export.

## What this handoff does not close

- **The Phase 1 checks that need a signed-in run** (3.2–3.5) need disposable accounts.
- **Deployment-host validation** still needs a repeat of the baseline host check and
  offline network probe. Run the injected mount and fault scenarios on the disposable VM.
  After verifying the deployment-host probe container is gone, remove its dedicated run
  directory from the configured PAC runs path.
- **The Temporal matrix rerun:** listed above as a pending task. It does not decide
  authorization.
- **Account migration.**

## Cleanup (only after step 9's archive is verified off the VM)

1. Remove `inventory/` (it names the VM) and `results/`.
2. Destroy the VM.
3. On the development machine, delete `pac-phase1.bundle`.
