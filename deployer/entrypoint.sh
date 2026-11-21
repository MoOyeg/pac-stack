#!/bin/sh
# Copy the caller's SSH files (mounted read-only) to where ssh expects them, with the
# permissions ssh insists on, then run the command (ansible-playbook by default).
set -eu
if [ -d /ssh-host ]; then
  mkdir -p /root/.ssh && chmod 700 /root/.ssh
  for f in /ssh-host/*; do
    [ -f "$f" ] || continue
    case "$(basename "$f")" in known_hosts*|authorized_keys|config) continue ;; esac
    cp "$f" /root/.ssh/ && chmod 600 "/root/.ssh/$(basename "$f")"
  done
fi
# Host keys are remembered next to the inventory.
export ANSIBLE_SSH_ARGS="-o ControlMaster=auto -o ControlPersist=60s -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/inventory/.known_hosts"
case "${1:-}" in
  ""|-*) exec ansible-playbook -i /inventory site.yml "$@" ;;
  *) exec "$@" ;;
esac
