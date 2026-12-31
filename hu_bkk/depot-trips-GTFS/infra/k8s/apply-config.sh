#!/usr/bin/env bash
# Makes the depot-trips-gtfs ConfigMap, the app's plain settings on the cluster, from .env, which isn't committed.
# deploy.sh runs it first; run it on its own from the app's folder, with KUBECONFIG set, to change only settings. The
# pods pick the new values up when they restart (`kubectl -n depot-trips-gtfs rollout restart
# deployment/depot-trips-gtfs-realtime`; the CronJobs' next runs do on their own).
set -euo pipefail

set -a
. ./.env
set +a

settings=(
  AWS_DEFAULT_REGION
  PUBLIC_BUCKET PRIVATE_BUCKET MAIL_BUCKET FEED_KEY BACKUP_PREFIX
  MAIL_DOMAIN MAIL_OWNER MAIL_DRY_RUN MAIL_DRY_RUN_PREFIX
  FOI_RECIPIENT FOI_SENDER_NAME FOI_INBOX_PREFIX FOI_OUTBOX_PREFIX FOI_EXPORT_KEY
  BKK_GTFS_URL BKK_REALTIME_URL FUTAR_VEHICLES_URL OVERPASS_URLS
  POSTGRES_PORT
)

literals=()
for name in "${settings[@]}"; do
  literals+=("--from-literal=$name=${!name:?$name is empty in .env}")
done

# The cluster's own: the database is its in-cluster Service, and error mail goes to the owner.
literals+=("--from-literal=POSTGRES_HOST=depot-trips-gtfs-db" "--from-literal=NOTIFY_TO=$MAIL_OWNER")

kubectl apply -f infra/k8s/00-namespace.yaml
kubectl -n depot-trips-gtfs create configmap depot-trips-gtfs "${literals[@]}" --dry-run=client -o yaml \
  | kubectl apply -f -
