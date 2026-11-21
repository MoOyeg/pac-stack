#!/usr/bin/env bash
# deploy.sh -- deploy pac-stack to the hosts in your inventory, from a container.
#
#   ./deploy.sh                      the whole stack
#   ./deploy.sh --tags pac           one part (base, openbao, temporal, openproject, gitea,
#                                    tekton, pac, maintenance)
#   ./deploy.sh --check --diff       what would change
#   ./deploy.sh shell                a shell in the deployer
#
# Needs only Podman (or Docker: PAC_STACK_ENGINE=docker). The inventory is ./inventory
# (copy inventory.example) or PAC_STACK_INVENTORY. SSH uses your agent (SSH_AUTH_SOCK)
# and the keys in ~/.ssh, mounted read-only.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE=${PAC_STACK_ENGINE:-podman}
INVENTORY=${PAC_STACK_INVENTORY:-$HERE/inventory}
[[ -d "$INVENTORY" ]] || { echo "No inventory at $INVENTORY: cp -r inventory.example inventory and edit it." >&2; exit 1; }
INVENTORY=$(cd "$INVENTORY" && pwd)

# The deployer image is tagged with a hash of what goes into it, so a change rebuilds it.
TAG=$(cat "$HERE/deployer/Containerfile" "$HERE/deployer/entrypoint.sh" "$HERE/deployer/py315-compat.py" "$HERE/ansible/requirements.yml" \
      | sha256sum 2>/dev/null | cut -c1-12 || shasum -a 256 | cut -c1-12)
IMAGE=localhost/pac-stack-deployer:$TAG
if ! "$ENGINE" image exists "$IMAGE" 2>/dev/null && ! "$ENGINE" image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "Building the deployer image $IMAGE"
  "$ENGINE" build -t "$IMAGE" -f "$HERE/deployer/Containerfile" "$HERE"
fi

args=(run --rm --security-opt label=disable -v "$HERE:/stack:ro" -v "$INVENTORY:/inventory")
[[ -t 0 && -t 1 ]] && args+=(-it)
if [[ -n "${SSH_AUTH_SOCK:-}" && -S "$SSH_AUTH_SOCK" ]]; then
  args+=(-v "$SSH_AUTH_SOCK:/run/ssh-agent.sock" -e SSH_AUTH_SOCK=/run/ssh-agent.sock)
fi
[[ -d "$HOME/.ssh" ]] && args+=(-v "$HOME/.ssh:/ssh-host:ro")
if [[ "${1:-}" == shell ]]; then shift; exec "$ENGINE" "${args[@]}" "$IMAGE" bash "$@"; fi
exec "$ENGINE" "${args[@]}" "$IMAGE" "$@"
