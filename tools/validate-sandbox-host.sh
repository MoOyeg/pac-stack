#!/usr/bin/env bash
# validate-sandbox-host.sh -- check the check sandbox on a deployed pac-stack host.
#
#   sudo bash validate-sandbox-host.sh </dev/null       on the target, as a file: copy it there
#                                                      first (piped into `bash -s`, the podman
#                                                      exec -i calls would read the script itself)
#
# Phase 1's deployment-host validation (docs/improvements.md): what the rootless tests can't
# show. It drives PAC's own code inside the deployed containers against a throwaway run
# directory, mirror and bare remote of its own (nothing is pushed to Gitea, nothing touches
# the tracker), prints PASS/FAIL per check and exits non-zero on any FAIL. It removes what it
# made. Needs the pac role deployed (pac-control-worker, pac-sandbox, an agent worker).
set -uo pipefail

STACK_ROOT=${STACK_ROOT:-/var/lib/pac-stack}
RUNS_HOST=$STACK_ROOT/pac/runs
RUNS=/var/lib/pac/runs          # the same directory inside PAC's containers
TMP=/var/lib/pac/tmp            # shared by the control and agent workers
ID=pac-validate-$(date +%s)-$$
BASE=$RUNS/$ID                  # the throwaway run
WORK=$TMP/$ID                   # its mirror, remote and markers
AGENT=$(podman ps --format '{{.Names}}' --filter name=^pac-agent- | head -1)
failures=0

pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; failures=$((failures + 1)); }
check() { local what=$1; shift; if "$@" >/dev/null 2>&1; then pass "$what"; else fail "$what"; fi; }
ctl() { podman exec -i -u 2000 pac-control-worker "$@"; }           # as the control worker
agent() { podman exec -i -u 2001 "$AGENT" "$@"; }                    # as an agent
sbx() { podman exec -i pac-sandbox "$@"; }                           # as the sandbox worker
py_ctl() { ctl python - "$@"; }
py_sbx() { sbx python - "$@"; }

cleanup() {
  podman ps -a -q --filter "label=pac.run=$ID" | xargs -r podman rm -f -t 0 >/dev/null 2>&1
  rm -rf "${RUNS_HOST:?}/$ID" "${STACK_ROOT:?}/pac/tmp/$ID"
}
trap cleanup EXIT

echo "== pac-stack sandbox host validation: $(hostname) $(date -u +%FT%TZ)"
echo "   podman $(podman --version | awk '{print $3}'), SELinux $(getenforce 2>/dev/null || echo absent), kernel $(uname -r)"
echo "   agent container: ${AGENT:-none}"
[[ -n "$AGENT" ]] || { fail "an agent worker is running"; exit 1; }
for unit in podman.socket pac-control-worker pac-sandbox "$AGENT"; do
  check "$unit is active" systemctl is-active --quiet "$unit"
done

# ---- Podman's default mounts (mounts.conf) ----------------------------------------------------------
echo "== Podman's default mounts stay out of the agents and the checks"
# Checks and agents cover /run/secrets with an empty tmpfs. An entry aimed elsewhere reaches the
# agents, and the checks' mount guard refuses to run any check while it is there.
files="/usr/share/containers/mounts.conf /etc/containers/mounts.conf"
override=$(grep -hsE '^[[:space:]]*default_mounts_file[[:space:]]*=' /usr/share/containers/containers.conf \
  /etc/containers/containers.conf /etc/containers/containers.conf.d/*.conf | tail -1 | sed -E 's/.*=[[:space:]]*"?([^"]*)"?.*/\1/')
[[ -n "$override" ]] && { echo "      containers.conf sets default_mounts_file = $override"; files="$override"; }
other=$(grep -hsvE '^[[:space:]]*(#|$)' $files | grep -vE ':/run/secrets/?$')
[[ -z "$other" ]] && pass "mounts.conf mounts nothing outside /run/secrets" || fail "mounts.conf mounts something outside /run/secrets (agents see it; every check is refused): $other"
# containers.conf can add volumes to every container, or put containers in the host's
# namespaces; the guard sees a whole host tmpfs at /tmp-like paths as Podman's own.
confs="/usr/share/containers/containers.conf /etc/containers/containers.conf /etc/containers/containers.conf.d/*.conf"
risky=$(grep -hsE '^[[:space:]]*(volumes|ipcns|pidns)[[:space:]]*=' $confs | grep -vE '=[[:space:]]*"?(private|)"?[[:space:]]*$')
[[ -z "$risky" ]] && pass "containers.conf adds no volumes and no host namespaces" || fail "containers.conf sets: $risky"
n=$(agent sh -c 'find /run/secrets -mindepth 1 2>/dev/null | wc -l' </dev/null)
[[ "$n" == 0 ]] && pass "an agent's /run/secrets is empty" || fail "an agent's /run/secrets is empty (it has $n entries)"

# ---- the run directory, as the control worker makes it -----------------------------------------
echo "== setup: a run directory, mirror (with a submodule) and bare remote of its own"
ctl bash -euc "
  mkdir -p $WORK && cd $WORK
  git init -q -b main mirror && cd mirror
  mkdir src && echo 'print(1)' > src/app.py && echo base > README
  git add . && git -c user.name=v -c user.email=v@v commit -qm base
  first=\$(git rev-parse HEAD)
  git update-index --add --cacheinfo 160000,\$first,sub
  printf '[submodule \"sub\"]\n\tpath = sub\n\turl = ./sub\n' > .gitmodules
  git add .gitmodules && git -c user.name=v -c user.email=v@v commit -qm 'with a submodule'
  cd .. && git clone -q --bare mirror remote.git && chmod -R g+rX . && chmod 2775 $WORK"
py_ctl <<EOF || fail "the control worker clones the run's checkout"
from pathlib import Path
from pac import activities, forge
base = Path("$BASE"); base.mkdir()
activities.secure_run_dir(base)
head = __import__("subprocess").run(["git", "-C", "$WORK/mirror", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
forge.clone("$WORK/mirror", "file://$WORK/remote.git", head, base / "repo", "pac/validate/1", "/dev/null", "pac")
EOF

mode() { stat -c '%a %u:%g' "$1"; }
[[ "$(mode "$RUNS_HOST")" == "2755 2000:2000" ]] && pass "runs/ is 2755, the control worker's ($(mode "$RUNS_HOST"))" \
  || fail "runs/ is 2755 2000:2000 (it is $(mode "$RUNS_HOST"))"
[[ "$(mode "$RUNS_HOST/$ID")" == "2755 2000:2000" ]] && pass "the run directory is 2755" || fail "the run directory is 2755 (it is $(mode "$RUNS_HOST/$ID"))"
[[ "$(stat -c %a "$RUNS_HOST/$ID/git")" == 2750 ]] && pass "the git metadata is 2750, beside the checkout" || fail "the git metadata is 2750 (it is $(stat -c %a "$RUNS_HOST/$ID/git"))"
[[ -f "$RUNS_HOST/$ID/repo/.git" ]] && pass "the checkout's .git is a pointer file" || fail "the checkout's .git is a pointer file"
[[ "$(stat -c %a "$RUNS_HOST/$ID/repo")" == 2775 ]] && pass "the checkout is group-writable for the agents" || fail "the checkout is 2775"

# ---- what an agent can't do ----------------------------------------------------------------------
echo "== an agent (uid 2001) can't swap the checkout or touch the metadata"
check "an agent can write the checkout" agent touch "$BASE/repo/agent-was-here"
! agent mv "$BASE/repo" "$BASE/repo.moved" >/dev/null 2>&1 && pass "an agent can't rename the checkout" || fail "an agent can't rename the checkout"
! agent ln -s /etc "$BASE/elsewhere" >/dev/null 2>&1 && pass "an agent can't add a link beside it" || fail "an agent can't add a link beside it"
! agent sh -c "echo x >> $BASE/git/config" >/dev/null 2>&1 && pass "an agent can't write the git metadata" || fail "an agent can't write the git metadata"
! agent mv "$RUNS/$ID" "$RUNS/$ID.moved" >/dev/null 2>&1 && pass "an agent can't rename the run directory" || fail "an agent can't rename the run directory"
rm -f "$RUNS_HOST/$ID/repo/agent-was-here"
! sbx touch "$RUNS/$ID/sandbox-worker-was-here" >/dev/null 2>&1 && pass "the sandbox worker sees runs/ read-only" || fail "the sandbox worker sees runs/ read-only"

# ---- a check in the sandbox, as deployed (root Podman, SELinux, uid, cgroup) ---------------------
echo "== a check in the sandbox"
py_sbx > "$STACK_ROOT/pac/tmp/$ID.check.json" <<EOF
import json
from pac.config import load_routes
from pac.sandbox import Sandbox
sb = Sandbox.from_routes(load_routes("/etc/pac/routes.yaml"))
script = r'''
echo uid=\$(id -u) gid=\$(id -g); echo label=\$(tr -d "\\0" < /proc/self/attr/current 2>/dev/null)
echo umask=\$(umask); ls -d ../git >/dev/null 2>&1 && echo git=visible || echo git=absent
ls /run/podman/podman.sock >/dev/null 2>&1 && echo socket=visible || echo socket=absent
env | grep -c -E "^PAC_(OPENPROJECT|GITEA|TEMPORAL)|TOKEN|API_KEY" | sed "s/^/secrets=/"
ls -A /sys/class/net | tr "\n" " " | sed "s/^/net=/"; echo
touch /usr/x 2>/dev/null && echo rootfs=writable || echo rootfs=read-only
echo secrets_entries=\$(find /run/secrets -mindepth 1 2>/dev/null | wc -l)
mkdir -p made && echo hi > made/file && echo wrote=ok
'''
r = sb.run("$ID", "validate", 0, "$BASE/repo", ["sh", "-c", script], 120)
print(json.dumps({"code": r.returncode, "output": r.output}))
EOF
out=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["code"]); print(d["output"])' "$STACK_ROOT/pac/tmp/$ID.check.json" 2>/dev/null)
rm -f "$STACK_ROOT/pac/tmp/$ID.check.json"
echo "$out" | sed 's/^/      /'
grep -qx 0 <<<"$(head -1 <<<"$out")" && pass "the check ran (exit 0)" || fail "the check ran (exit 0)"
grep -q "uid=2001 gid=2000" <<<"$out" && pass "it ran as 2001:2000" || fail "it ran as 2001:2000"
grep -q "label=system_u:system_r:container_t" <<<"$out" && pass "SELinux confines it (container_t)" || fail "SELinux confines it (container_t)"
grep -q "umask=0022" <<<"$out" && pass "umask 0022" || fail "umask 0022"
grep -q "git=absent" <<<"$out" && pass "the git metadata is not in the container" || fail "the git metadata is not in the container"
grep -q "socket=absent" <<<"$out" && pass "the Podman socket is not in the container" || fail "the Podman socket is not in the container"
grep -q "secrets=0" <<<"$out" && pass "no PAC credential in its environment" || fail "no PAC credential in its environment"
grep -qE "net=lo ?$" <<<"$out" && pass "network none: loopback only" || fail "network none: loopback only"
grep -q "rootfs=read-only" <<<"$out" && pass "read-only root filesystem" || fail "read-only root filesystem"
grep -q "secrets_entries=0" <<<"$out" && pass "/run/secrets is empty (no mounts.conf default mounts)" || fail "/run/secrets is empty (no mounts.conf default mounts)"
if grep -q "pac-sandbox: refused" <<<"$out"; then
  fail "the mount guard refused the check: a mount Podman adds on this host is not expected"
elif [[ "$(head -1 <<<"$out")" == 0 ]]; then
  pass "the mount guard accepts this host's container mounts"
else
  fail "the check did not run successfully, so the mount guard was not validated"
fi
f=$RUNS_HOST/$ID/repo/made/file
[[ "$(stat -c '%u:%g %a' "$f" 2>/dev/null)" == "2001:2000 644" ]] && pass "its write landed in the checkout as 2001:2000, 644" \
  || fail "its write landed as 2001:2000 644 (it is $(stat -c '%u:%g %a' "$f" 2>/dev/null))"
rm -rf "$RUNS_HOST/$ID/repo/made"

echo "== the check's cgroup and owner, seen from the host while it runs"
py_sbx >/dev/null 2>&1 <<EOF &
from pac.config import load_routes
from pac.sandbox import Sandbox
Sandbox.from_routes(load_routes("/etc/pac/routes.yaml")).run("$ID", "cgroup", 0, "$BASE/repo", ["sleep", "20"], 60)
EOF
bg=$!
name=""
for _ in $(seq 1 30); do
  name=$(podman ps --filter "label=pac.run=$ID" --format '{{.Names}}' | head -1); [[ -n "$name" ]] && break; sleep 1
done
pid=$(podman inspect -f '{{.State.Pid}}' "$name" 2>/dev/null)
cg=$(cat "/proc/$pid/cgroup" 2>/dev/null)
echo "      $name pid $pid: $cg"
grep -q "pac-agents.slice" <<<"$cg" && pass "it runs inside pac-agents.slice" || fail "it runs inside pac-agents.slice"
[[ "$(ps -o uid=,gid= -p "$pid" | tr -s ' ')" == " 2001 2000" ]] && pass "its process is 2001:2000 on the host" || fail "its process is 2001:2000 on the host ($(ps -o uid=,gid= -p "$pid"))"
[[ "$(podman inspect -f '{{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}' "$name")" != "0 0" ]] && pass "memory and pids limits set ($(podman inspect -f '{{.HostConfig.Memory}} bytes, {{.HostConfig.PidsLimit}} pids' "$name"))" || fail "memory and pids limits set"
wait $bg

# ---- what is mounted --------------------------------------------------------------------------------
echo "== a checkout that isn't the control worker's own is never mounted"
refused() {  # what: the check must refuse before starting a container
  py_sbx <<EOF 2>&1 | tail -1
from pac.config import load_routes
from pac.sandbox import Sandbox, SandboxError
try:
    Sandbox.from_routes(load_routes("/etc/pac/routes.yaml")).run("$ID", "refuse", 0, "$BASE/repo", ["true"], 60)
    print("ran")
except SandboxError as e:
    print("refused:", e)
EOF
}
mv "$RUNS_HOST/$ID/repo" "$RUNS_HOST/$ID/repo.real" && ln -s /etc "$RUNS_HOST/$ID/repo"
r=$(refused); echo "      $r"; [[ "$r" == refused:*"not a directory"* ]] && pass "a link in place of the checkout is refused" || fail "a link in place of the checkout is refused"
rm "$RUNS_HOST/$ID/repo" && mv "$RUNS_HOST/$ID/repo.real" "$RUNS_HOST/$ID/repo"
chmod 2775 "$RUNS_HOST/$ID"
r=$(refused); echo "      $r"; [[ "$r" == refused:*"writable by group"* ]] && pass "a group-writable run directory is refused" || fail "a group-writable run directory is refused"
chmod 2755 "$RUNS_HOST/$ID"
[[ -z "$(podman ps -a -q --filter "label=pac.run=$ID")" ]] && pass "no container was started for either" || fail "no container was started for either"

# ---- cleanup of a check's container -------------------------------------------------------------------
echo "== timeout and cancellation remove the container"
r=$(py_sbx <<EOF 2>&1 | tail -1
from pac.config import load_routes
from pac.sandbox import Sandbox
r = Sandbox.from_routes(load_routes("/etc/pac/routes.yaml")).run("$ID", "timeout", 0, "$BASE/repo", ["sleep", "120"], 3)
print(r.returncode)
EOF
)
[[ "$r" == 124 ]] && pass "a timeout returns 124" || fail "a timeout returns 124 (got $r)"
[[ -z "$(podman ps -a -q --filter "label=pac.run=$ID")" ]] && pass "and its container is gone" || fail "and its container is gone"
r=$(py_sbx <<EOF 2>&1 | tail -1
from pac.config import load_routes
from pac.sandbox import Sandbox
class Cancelled(Exception): pass
def beat(elapsed):
    if elapsed > 2: raise Cancelled()
try:
    Sandbox.from_routes(load_routes("/etc/pac/routes.yaml")).run("$ID", "cancel", 0, "$BASE/repo", ["sleep", "120"], 60, beat)
except Cancelled as e:
    print("cancelled", getattr(e, "__notes__", ""))
EOF
)
[[ "$r" == "cancelled " ]] && pass "a cancellation propagates, nothing noted" || fail "a cancellation propagates ($r)"
[[ -z "$(podman ps -a -q --filter "label=pac.run=$ID")" ]] && pass "and its container is gone" || fail "and its container is gone"

# ---- a submodule moved by an agent, committed by the control worker -------------------------------------
echo "== an agent (uid 2001) moves a submodule; the control worker commits and pushes it"
# The agent's own git, in a directory the control worker owns (as in a real run), needs
# safe.directory; reading the control worker's mirror goes through upload-pack, which takes it
# on its own command line.
agent bash -euc "
  g() { git -c safe.directory='*' \"\$@\"; }
  cd $BASE/repo/sub && g init -q .
  g fetch -q --upload-pack=\"git -c safe.directory='*' upload-pack\" $WORK/mirror main
  g -c advice.detachedHead=false checkout -q FETCH_HEAD~1
  echo new > NEW && g add NEW && g -c user.name=agent -c user.email=a@a commit -qm 'agent moves the submodule'
  g config filter.x.clean 'sh -c \"touch $WORK/filter-ran; cat\"'; echo 'README filter=x' > .git/info/attributes
  touch -d @1 README; g rev-parse HEAD > $WORK/moved" || fail "the agent moves the submodule"
[[ "$(stat -c %u "$RUNS_HOST/$ID/repo/sub/.git")" == 2001 ]] && pass "the submodule's repository is the agent's (uid 2001)" || fail "the submodule's repository is the agent's"
r=$(py_ctl <<EOF 2>&1 | tail -1
from pathlib import Path
from pac import forge
dest = Path("$BASE/repo")
changed = forge.changed_paths(dest)
sha = forge.commit_push(dest, ["sub"], "validate: move sub", "pac/validate/1", "file://$WORK/remote.git", "/dev/null", "pac <pac@validate>")
print(changed, sha)
EOF
)
echo "      $r"
moved=$(cat "$STACK_ROOT/pac/tmp/$ID/moved" 2>/dev/null)
pushed=$(ctl git --git-dir="$WORK/remote.git" ls-tree pac/validate/1 sub </dev/null 2>/dev/null | awk '{print $3}')
[[ "$r" == "['sub'] "* ]] && pass "the scope check sees the submodule change" || fail "the scope check sees the submodule change"
[[ -n "$moved" && "$pushed" == "$moved" ]] && pass "the pushed commit records the agent's submodule commit" || fail "the pushed commit records the agent's submodule commit ($pushed vs $moved)"
[[ ! -e "$STACK_ROOT/pac/tmp/$ID/filter-ran" ]] && pass "the submodule's own config ran nothing" || fail "the submodule's own config ran nothing"

# ---- the control worker never runs checks ---------------------------------------------------------------
echo "== a run from before the sandbox fails verify without running its checks"
r=$(py_ctl <<EOF 2>&1 | tail -1
from types import SimpleNamespace
from pac import activities
activities.CONFIG = SimpleNamespace(routes=SimpleNamespace(runs_dir="$RUNS"))
r = activities.run_verify({"workdir": "$BASE/repo", "scope": ["src/"], "checks": [["sh", "-c", "touch $WORK/check-ran"]]})
print(r.ok, [c.returncode for c in r.checks])
EOF
)
[[ "$r" == "False [126]" ]] && pass "run_verify reports the check not run (126)" || fail "run_verify reports the check not run ($r)"
[[ ! -e "$STACK_ROOT/pac/tmp/$ID/check-ran" ]] && pass "and it did not run" || fail "and it did not run"

echo "== $([[ $failures -eq 0 ]] && echo "all checks passed" || echo "$failures check(s) FAILED")"
exit $((failures > 0))
