#!/bin/sh
# Changes to the Tekton release defaults that pac-ci needs, as idempotent patches.
# Run after every apply of the Tekton Pipelines and Dashboard release YAMLs and
# after `kubectl apply -k ci/` (which creates the pac-ci-control PriorityClass):
#
#   KUBECTL="podman exec -i pac-k3s kubectl" ci/tekton/apply-overrides.sh
#
# - feature-flags coschedule=disabled: the affinity assistant refuses a TaskRun that
#   binds two PVC-backed workspaces, and the lint and test tasks bind the run's
#   workspace and the shared cache. A single node has nothing to co-schedule.
# - Tekton services: priority class pac-ci-control and a disk-pressure toleration,
#   so they stay schedulable and ahead of CI pods under eviction pressure.
#
# Patches, not `apply --server-side`: on objects created by a client-side apply,
# kubectl's server-side migration would take ownership of every field and drop
# the ones missing from a partial manifest.
set -eu
KUBECTL=${KUBECTL:-kubectl}
DIR=$(cd "$(dirname "$0")" && pwd)
$KUBECTL -n tekton-pipelines patch configmap feature-flags --type merge -p "$(cat "$DIR/feature-flags.patch.json")"
for deployment in tekton-pipelines-controller tekton-pipelines-webhook tekton-events-controller tekton-dashboard; do
  $KUBECTL -n tekton-pipelines patch deployment "$deployment" --type strategic -p "$(cat "$DIR/scheduling.patch.json")"
done
