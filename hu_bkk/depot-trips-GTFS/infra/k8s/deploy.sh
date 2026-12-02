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

manifests=(
  00-namespace 05-cluster-issuer 10-secret 15-postgres
  20-cronjob-build 25-cronjob-foi 26-cronjob-db-backup 30-realtime 40-ingress
)
# Only these are substituted; the manifests' $(…) references are Kubernetes' own.
variables='${IMAGE} ${TF_VAR_hostname} ${MAIL_OWNER} ${AWS_ACCESS_KEY_ID} ${AWS_SECRET_ACCESS_KEY} ${BKK_API_KEY}'
variables+=' ${POSTGRES_USER} ${POSTGRES_PASSWORD} ${POSTGRES_DB}'

for manifest in "${manifests[@]}"; do
  envsubst "$variables" < "infra/k8s/$manifest.yaml" | kubectl apply -f -
done
