#!/usr/bin/env bash
# Deploys the app to the cluster: the settings from .env, then every manifest, with the image CI built for the
# current commit. Run it from the app's folder with KUBECONFIG set, once CI has built that commit's image.
set -euo pipefail

infra/k8s/apply-config.sh

set -a
. ./.env
set +a

IMAGE="ghcr.io/gy-mate/depot-trips-gtfs:$(git rev-parse HEAD)"
export IMAGE
echo "Deploying $IMAGE"

# Only these are substituted; the manifests' $(…) references are Kubernetes' own.
variables='${IMAGE} ${TF_VAR_hostname} ${MAIL_OWNER} ${AWS_ACCESS_KEY_ID} ${AWS_SECRET_ACCESS_KEY} ${BKK_API_KEY}'
variables+=' ${FAIRWAYMAPPER_API_KEY} ${POSTGRES_USER} ${POSTGRES_PASSWORD} ${POSTGRES_DB}'

apply() {
  for manifest in "$@"; do
    envsubst "$variables" < "infra/k8s/$manifest.yaml" | kubectl apply -f -
  done
}

# The database first: the app's pods keep their error episodes in memory if it isn't there when they start.
apply 00-namespace 05-cluster-issuer 10-secret 15-postgres
kubectl -n depot-trips-gtfs rollout status statefulset/depot-trips-gtfs-db --timeout=300s
apply 20-cronjob-build 25-cronjob-foi 26-cronjob-db-backup 27-cronjob-prune-passed-stops 28-cronjob-use-overpass-key
apply 30-realtime 40-ingress
