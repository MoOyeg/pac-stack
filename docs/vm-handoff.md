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

Run as the sudo account in `~/pac-stack`. Keep a results file:
`docs/vm-validation-results-<date>.md`, with every command's full output.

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
#   hosts.yml:          ansible_host: 127.0.0.1, ansible_user: <this account>
#   group_vars/all.yml: stack_host: <the VM's name>, enable_tekton: false (pac_sandbox_network stays none)
./deploy.sh
sudo pac-stack status
```

Expected: the play recap shows `failed=0`; `pac-control-worker`, `pac-sandbox`, an agent worker
and `podman.socket` are active.

**2. The suite, rootless, as this account.** It is a second platform for the rootless tests.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
podman pull registry.fedoraproject.org/fedora:44
mkdir -p results && .venv/bin/python -m pytest -rA --junitxml=results/junit.xml 2>&1 | tee results/pytest.log
```

Expected: no failures (on the workstation: 370 passed, 1 skipped for playwright). Any
failure is recorded by name from the JUnit file, not rerun away.

**3. Stage 1: mounts under root Podman and SELinux.**

```sh
sudo bash tools/validate-sandbox-host.sh </dev/null | tee results/host-1.txt
```

Expected: every line PASS. That includes:
- "the mount guard accepts this host's container mounts";
- "/run/secrets is empty", for a check and for an agent;
- "mounts.conf mounts nothing outside /run/secrets";
- "containers.conf adds no volumes and no host namespaces".

If the guard refuses, record its message and stop: the guard's table needs a reviewed
change.

**4. Stage 1.4: a real inherited mount must stop checks.**

```sh
sudo mkdir -p /srv/pac-vm-test && echo SENTINEL-VM | sudo tee /srv/pac-vm-test/token
echo '/srv/pac-vm-test:/etc/pki/pac-vm-test' | sudo tee -a /etc/containers/mounts.conf
sudo bash tools/validate-sandbox-host.sh </dev/null | tee results/host-1.4.txt   # expect FAILs
sudo sed -i '\#/srv/pac-vm-test#d' /etc/containers/mounts.conf
sudo bash tools/validate-sandbox-host.sh </dev/null | tee results/host-1.5.txt   # expect all PASS
```

Expected with the entry:
- a FAIL for "mounts.conf mounts something outside /run/secrets";
- the check reports "refused to run the check: unexpected mount at /etc/pki/pac-vm-test";
- `SENTINEL-VM` appears nowhere in the check's output.

After the entry is removed: all PASS.

**5. Stage 2.1: network `none` from a check.**

```sh
ip -4 -o addr show scope global; sudo podman network inspect pac-stack --format '{{range .Subnets}}{{.Gateway}}{{end}}'
sudo podman exec -i pac-sandbox python - <<'EOF'
from pac.config import load_routes
from pac.sandbox import Sandbox
import glob
sb = Sandbox.from_routes(load_routes("/etc/pac/routes.yaml"))
run = sorted(glob.glob("/var/lib/pac/runs/*/repo"))[-1]   # any existing run checkout; or make one as step 3 does
targets = "VM_ADDRESS PAC_STACK_GATEWAY host.containers.internal 169.254.169.254 127.0.0.1"
ports = "7233 8080 3000 8200 8233 8480 22"
probe = f"for h in {targets}; do for p in {ports}; do timeout 3 bash -c \"exec 3<>/dev/tcp/$h/$p\" 2>/dev/null && echo OPEN $h:$p; done; done; echo done"
print(sb.run("vm-probe", "net", 0, run, ["bash", "-c", probe], 300).output)
EOF
```

Replace `VM_ADDRESS` and `PAC_STACK_GATEWAY` with the values the first line printed. If no
run checkout exists yet, step 3's script makes one, and it can be pointed at that path.

Expected: `done` and no `OPEN` line.

**6. Stage 2.7–2.9: cleanup when the worker dies, or the VM reboots.**

```sh
# a long check, started through the worker, then the worker killed under it
sudo podman exec -d pac-sandbox python -c 'from pac.config import load_routes; from pac.sandbox import Sandbox; import glob; Sandbox.from_routes(load_routes("/etc/pac/routes.yaml")).run("vm-kill","k",0,sorted(glob.glob("/var/lib/pac/runs/*/repo"))[-1],["sleep","300"],600)'
sleep 5; sudo podman ps --filter label=pac.sandbox=1 --format '{{.Names}}'    # one container
sudo podman kill pac-sandbox; sleep 30; sudo podman ps -a --filter label=pac.sandbox=1 --format '{{.Names}}'
```

Expected: after the worker has restarted, no `pac.sandbox` container is left: it reaped the
leftover at start. Repeat with `sudo systemctl reboot` instead of the kill; after the reboot,
none is left. Finally, `sudo podman ps -a; sudo podman network ls; sudo podman volume ls`
shows nothing the tests made.

**7. Stage 2.2–2.3: the `isolated` network, and a host block (optional; only if `isolated` is
wanted).**
- Set `pac_sandbox_network: isolated` and `pac_sandbox_network_accept_host_exposure: true`,
  then run `./deploy.sh --tags pac`. Repeat step 5: `OPEN` lines for the VM's published ports
  are expected. That shows the probe detects the exposure.
- Add a test rule that drops traffic from the `pac-sandbox` subnet to every VM address. For
  example, with nftables:
  - `sudo nft add table inet pactest`;
  - an input chain dropping `ip saddr <pac-sandbox subnet> fib daddr type local`.
- Repeat step 5 (no `OPEN`), and probe one public HTTPS name, which should answer.
- Then remove the table, set the network back to `none`, and redeploy.

Probe outputs from steps 5–7 go into `results/` as well, for example by appending
`| tee results/probes-<step>.txt` to each command.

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
tar czf pac-vm-evidence-$(date -u +%Y%m%dT%H%M%SZ).tgz results/ && sha256sum pac-vm-evidence-*.tgz | tee evidence.sha256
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

- **The Phase 1 checks that need a signed-in run:** 3.2–3.5 and the cancellation through
  Temporal in 2.6. They need disposable accounts.
- **The deployment-host repeats of steps 3–5:** they close the criteria *as written*.
- **The Temporal matrix rerun:** listed above as a pending task. It does not decide
  authorization.
- **Account migration.**

## Cleanup (only after step 9's archive is verified off the VM)

1. Remove `inventory/` (it names the VM) and `results/`.
2. Destroy the VM.
3. On the development machine, delete `pac-phase1.bundle`.
