# depot-trips-GTFS

GTFS Schedule and GTFS-Realtime feeds of the passenger-carrying depot runs that an operator's own feeds leave out,
built on those feeds.

## BKV: Budapest's trams

BKV's "Kocsiszíni menetek" sheet lists each tram's pull-outs (GF) and pull-ins (FG) of one reference day; runs marked
`Utas = I` carry passengers. BKK's feeds don't include them. This app publishes them as feeds of their own:

| Feed | Where | Refreshed |
| --- | --- | --- |
| `gtfs_hu_bkv_depot-trips.zip` | `s3://example-public-bucket/gtfs_hu_bkv_depot-trips.zip`, so [gy-mate.hu/gtfs/gtfs_hu_bkv_depot-trips.zip](https://gy-mate.hu/gtfs/gtfs_hu_bkv_depot-trips.zip) | every hour at :51 |
| `hu_bkv_depot-trips` TripUpdates | [gtfs.gy-mate.hu/rt/hu_bkv_depot-trips/TripUpdates.pb](https://gtfs.gy-mate.hu/rt/hu_bkv_depot-trips/TripUpdates.pb), also under `/gtfs/rt/…` for CloudFront | every 10 s |

### How the schedule is made

- **Which days.** The sheet is one day's timetable. Its runs go on every BKK service whose `service_id` carries the
  sheet's variant, `MR típ` + `Nap-típ` (e.g. `K1HP`), on the vehicle's own line.
- **Which stops.** Each run's path goes over the tracks BKK's own tram trips use, with depot tracks, turns onto
  another line's tracks, and turning loops where vehicles change trips. Paths the network can't settle are fixed in
  [`paths.yaml`](src/depot_trips_gtfs/bkv/paths.yaml); `depot-trips-gtfs BKV review-paths` lists the ones still open,
  and `depot-trips-gtfs BKV verify-paths` compares the paths with trams seen in recorded VehiclePositions snapshots,
  between their trips and the depots' grounds in OSM, noting the Alerts that close or divert a stretch.
  Depots without a gate stop in BKK's feed get one from OSM (`ref:bkk`).
- **Which part is published.** Trips end at the last stop where passengers may get off and start at the first where
  they may get on: depot gates are left out. Runs without passengers aren't published; they are kept, with the rest
  of each vehicle's runs, in the index the realtime feed reads.
- **What else.** Agency, routes, stops and calendars are copied from BKK's feed, as far as the trips use them, so
  apps that load both feeds show the depot trips under the familiar lines. Shapes come from BKK's shapes, and from
  OSM's tram tracks (via [QLever](https://qlever.dev)) where no regular trip runs a stretch.

### How the realtime feed is made

A pull-in takes the delay of the vehicle's last regular trip until the vehicle finishes it, then follows the
vehicle's position along its depot runs. A pull-out follows the position of the vehicle BKK assigns to the regular
trip the run leads into. Layovers absorb delays between runs.

### How the sheets are requested

BKV sends its depot runs in answer to requests under the freedom-of-information act (Infotv.), so
`depot-trips-gtfs BKV foi` keeps asking, every hour at :17:

- **From where.** Each request goes from an address of its own, `<6 random characters>@bkv.gy-mate.hu`, never reused,
  to `bkv@bkv.hu`, with a copy to owner@example.com. Amazon SES sends and receives for `bkv.gy-mate.hu`; gy-mate.hu
  itself stays with iCloud.
- **For which days.** The first request asks for the next 30 days. Once a reply brings a valid export (an `.xlsx`
  whose runs read like the sheet's), the next asks for the 15 days after the last ones asked for. No request asks for
  days past BKK's current GTFS (its `feed_info.txt`, read with Range requests) or days already past.
- **The replies.** SES stores every mail to the subdomain in `s3://example-mail-bucket/FOI/BKV/inbox/`, and the app forwards
  each to owner@example.com, with the original attached. A valid export is archived as
  `s3://example-public-bucket/BKV_depot-trips/FOI_ForTe-export_<first day>_<last day>.xlsx`. A reply whose attachments aren't
  valid, or no valid reply 35 days after a request, is reported as an error until a valid one comes.
- **State.** The requests and the mail they received are kept in the app's PostgreSQL.

### Error mail

Wherever `NOTIFY_TO` is set (owner@example.com on the cluster), every command mails its errors: one mail when an error
starts, nothing while it lasts, and a reply to that mail when it is resolved. A job's error is resolved by its next
successful run that doesn't log it again; the realtime server's by an hour without it. An error that comes back after
that is mailed again. The episodes are kept in the app's PostgreSQL, or in memory where it can't be reached.

## Development

[uv](https://docs.astral.sh/uv/), Python 3.14.

```bash
uv sync
uv run depot-trips-gtfs BKV build --gtfs budapest_gtfs.zip --sheet sheet.xlsx --out-dir out
BKK_API_KEY=… uv run depot-trips-gtfs BKV realtime --index out/depot-trips.json
uv run depot-trips-gtfs BKV review-paths --gtfs budapest_gtfs.zip --sheet sheet.xlsx --out paths-report.json
uv run depot-trips-gtfs BKV verify-paths --gtfs budapest_gtfs.zip --sheet sheet.xlsx \
  --observed-gtfs gtfs_valid_while_recording.zip --snapshots snapshots/ --out observed-report.json
uv run depot-trips-gtfs BKV foi --dry-run  # the request that is due, printed; with POSTGRES_HOST, from the real state
uv run ruff format && uv run ruff check && uv run ty check && uv run pytest
```

## Deployment

A [k3s](https://k3s.io) cluster on one Hetzner Cloud `cx23`, provisioned with [OpenTofu](https://opentofu.org), as in
[kalauz](https://github.com/gy-mate/kalauz).

Follow these steps in order, running the commands from this folder. Whenever a step fills in a variable, it goes into
`.env`; reload it with `set -a; . ./.env; set +a` before the next command that needs it.

1. **Tools and `.env`**: install the command-line tools the steps use (the AWS CLI, OpenTofu, kubectl, Helm, and
   gettext for `envsubst`), then start `.env`:
   ```bash
   brew install awscli opentofu kubernetes-cli helm gettext
   cp .env.example .env
   ```
   `.env` isn't committed. Leave `TF_VAR_hostname=gtfs.gy-mate.hu` and `AWS_DEFAULT_REGION=eu-central-1` as they are,
   and `TF_VAR_lb_ipv4` / `TF_VAR_lb_ipv6` empty for now.
2. **Hetzner → `TF_VAR_hcloud_token`**: in the [Hetzner Console](https://console.hetzner.com), open the project, then
   *Security → API tokens → Generate API token*, with *Read & Write* permission.
3. **Cloudflare → `TF_VAR_cloudflare_zone_id`, `TF_VAR_cloudflare_api_token`**: in the
   [Cloudflare dashboard](https://dash.cloudflare.com), open the `gy-mate.hu` domain.
   - Its Overview page shows the *Zone ID* in the *API* box of the right-hand column.
   - For the token, go to *My Profile → API Tokens → Create Token* and start from the *Edit zone DNS* template, which
     grants **Zone → DNS → Edit**. Under *Zone Resources*, pick *Include → Specific zone → gy-mate.hu*. Tofu only
     manages DNS records in that zone (the feeds' A/AAAA, the mail subdomain's MX and DKIM CNAMEs), so it needs no
     other permission; cert-manager solves HTTP-01 challenges and doesn't use the token. Copy the token when it is
     shown: Cloudflare shows it only once.
4. **Cluster secrets → `TF_VAR_k3s_token`, `TF_VAR_ssh_public_key`**:
   - the k3s token is any long random secret the nodes join the cluster with: `openssl rand -hex 32`;
   - the SSH key is the one line of a public key that may log into the node, e.g. `~/.ssh/depot-trips-gtfs.pub` after
     `ssh-keygen -t ed25519 -f ~/.ssh/depot-trips-gtfs`.
5. **The app's IAM user → `TF_VAR_aws_app_user`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`**: the user the app runs
   as on the cluster.
   - If it exists, find it in the [IAM console](https://console.aws.amazon.com/iam) under *Users*: its *Security
     credentials* list the access key ID that the repository secret `AWS_ACCESS_KEY_ID` holds.
   - Otherwise create it there (e.g. `depot-trips-gtfs`), and an access key for an *application running outside AWS*.

   It needs read and write access to `s3://example-public-bucket` (the sheet, the feed and the index; the FOI exports and the
   database backups under `BKV_depot-trips/`). Tofu adds its mail rights in step 8. `.env`'s
   `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true` keeps local runs on AWS even when the CLI's default profile sets another
   provider's `endpoint_url`.
6. **Tofu's AWS profile → `TF_VAR_aws_profile`**: a profile with only the rights in
   [`tofu-iam-policy.json`](infra/tofu/tofu-iam-policy.json): the mail identity, receipt rules in eu-central-1, the
   `example-mail-bucket` bucket and the app user's inline policy. Make it once in the [IAM console](https://console.aws.amazon.com/iam),
   signed in as an admin, so no admin keys land on this machine:
   1. Fill in the policy, with the 12-digit account ID from the console's account menu (top right):
      ```bash
      set -a; . ./.env; set +a
      AWS_ACCOUNT_ID=123456789012 envsubst '${AWS_ACCOUNT_ID} ${TF_VAR_aws_app_user}' \
        < infra/tofu/tofu-iam-policy.json > tofu-policy.json
      ```
   2. *Users → Create user* `depot-trips-gtfs-tofu`, without console access or permissions. On its page, *Permissions
      → Add permissions → Create inline policy → JSON*: paste `tofu-policy.json`, and name the policy `tofu`.
   3. *Security credentials → Create access key*, for the *Command Line Interface (CLI)*.
   4. Store the key pair with the AWS CLI, in a profile of its own; never in `.env` or the repository. Don't use plain
      `aws configure`: it would overwrite the default profile, which may belong to something else (e.g. another S3
      provider's `endpoint_url`); named profiles don't inherit it.
      ```bash
      aws configure --profile depot-trips-gtfs-tofu
      ```
      It asks for the *Access key* and the *Secret access key* from the console's *Retrieve access keys* page (the
      secret is shown only once there), the region, `eu-central-1`, and the output format, `json`. It writes the keys
      to `~/.aws/credentials` under `[depot-trips-gtfs-tofu]` and the region to `~/.aws/config` under
      `[profile depot-trips-gtfs-tofu]`, both readable only by you. Check that the profile works:
      ```bash
      aws sts get-caller-identity --profile depot-trips-gtfs-tofu  # should name user/depot-trips-gtfs-tofu
      ```
   5. Set `TF_VAR_aws_profile=depot-trips-gtfs-tofu`: `.env` names the profile, and tofu reads its keys from
      `~/.aws/credentials`. `tofu-policy.json` holds no secrets and git ignores it, so it may stay. Delete the key's
      `.csv` if you downloaded it from the console (keep a copy in a password manager if you want one).
7. **Check SES's receipt rule sets**: tofu activates its own, which replaces any other active one in eu-central-1.
   This prints nothing when there is none:
   ```bash
   aws ses describe-active-receipt-rule-set --region eu-central-1 --profile depot-trips-gtfs-tofu
   ```
8. **Provision**, without the app's AWS keys in the environment, so the AWS provider uses `TF_VAR_aws_profile`:
   ```bash
   set -a; . ./.env; set +a; unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
   tofu -chdir=infra/tofu init && tofu -chdir=infra/tofu apply
   ```
   This creates the node, its network and firewall, SES for `bkv.gy-mate.hu` (its DKIM and MX records in Cloudflare,
   the receipt rule, the `example-mail-bucket` bucket) and the app user's mail rights.
9. **Kubeconfig**: `tofu -chdir=infra/tofu output kubeconfig_hint` prints the command that fetches it to
   `~/.kube/depot-trips-gtfs.yaml`. Run it, then `export KUBECONFIG=~/.kube/depot-trips-gtfs.yaml`.
10. **Add-ons**, with Helm:
    ```bash
    kubectl -n kube-system create secret generic hcloud --from-literal=token="$TF_VAR_hcloud_token" \
      --from-literal=network="$(tofu -chdir=infra/tofu output -raw network_id)"
    helm repo add hcloud https://charts.hetzner.cloud
    helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
    helm repo add jetstack https://charts.jetstack.io
    helm repo update
    # The Hetzner cloud controller, which creates the load balancer, and the CSI driver, for the database's volume.
    helm install hccm hcloud/hcloud-cloud-controller-manager -n kube-system --set networking.enabled=true
    helm install hcloud-csi hcloud/hcloud-csi -n kube-system
    # ingress-nginx behind a Hetzner load balancer, which also streams PostgreSQL on port 5432.
    helm install ingress-nginx ingress-nginx/ingress-nginx -n ingress-nginx --create-namespace \
      --set controller.service.annotations."load-balancer\.hetzner\.cloud/location"=nbg1 \
      --set controller.service.annotations."load-balancer\.hetzner\.cloud/use-private-ip"="true" \
      --set tcp.5432="depot-trips-gtfs/depot-trips-gtfs-db-public:5432"
    helm install cert-manager jetstack/cert-manager -n cert-manager --create-namespace --set crds.enabled=true
    ```
11. **Load balancer → `TF_VAR_lb_ipv4`, `TF_VAR_lb_ipv6`**: once the controller has created it, this prints its IPv4
    and IPv6 address:
    ```bash
    kubectl -n ingress-nginx get svc ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[*].ip}'
    ```
    Fill them in and apply again, as in step 8, for `gtfs.gy-mate.hu`'s A and AAAA records. They aren't proxied, so
    cert-manager can solve its ACME challenge.
12. **SES identity**: in the SES console (Frankfurt), *Identities → bkv.gy-mate.hu* turns *Verified* once SES sees
    the DKIM records, usually within minutes.
13. **SES production access**: on the SES console's *Account dashboard* (Frankfurt), *Request production access*, as
    *Transactional* mail. Until it is granted, SES only sends to verified addresses, so neither the FOI requests nor
    the error mail go out.
14. **BKK → `BKK_API_KEY`**: the key the realtime server reads BKK's feeds with. Register at
    [opendata.bkk.hu](https://opendata.bkk.hu) and create one there.
15. **Database → `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`**: values you choose once, e.g. `depot_trips`,
    the output of `openssl rand -hex 24`, and `depot_trips`. The cluster creates the database with them (step 17). For
    local runs against it, also set `POSTGRES_HOST=gtfs.gy-mate.hu` (`POSTGRES_PORT` stays `5432`), and
    `NOTIFY_TO=owner@example.com` to get error mail from them too; leave both empty to run without.
16. **Repository settings**, under *Settings → Secrets and variables → Actions*:
    - secrets: `KUBECONFIG` (the contents of `~/.kube/depot-trips-gtfs.yaml`), `AWS_ACCESS_KEY_ID` and
      `AWS_SECRET_ACCESS_KEY` (step 5), `BKK_API_KEY` (step 14), `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`
      (step 15);
    - the variable `ACME_EMAIL`: where Let's Encrypt writes about the certificate, e.g. `owner@example.com`.
17. **Deploy**: push to `main`. Pushes that touch this folder run the checks, build the image and apply `infra/k8s`.
18. **GHCR**: once the first build has pushed it, make the `depot-trips-gtfs` package public, so the cluster can pull
    it. The pods pull it on their next retry.
19. **CloudFront**: point a `/gtfs/rt/*` behaviour of gy-mate.hu at `gtfs.gy-mate.hu`, without caching beyond the
    feed's own `max-age`.

### Connecting to the database

PostgreSQL is reachable on port 5432 of the ingress load balancer, by `gtfs.gy-mate.hu`, with `POSTGRES_USER` and
`POSTGRES_PASSWORD`. scram-sha-256 is enforced for every host.

```bash
psql "postgresql://$POSTGRES_USER@gtfs.gy-mate.hu:5432/$POSTGRES_DB"
```

The `depot-trips-gtfs-db-backup` CronJob dumps it every night at 02:53 to
`s3://example-public-bucket/BKV_depot-trips/backups/`. To restore a dump:

```bash
aws s3 cp s3://example-public-bucket/BKV_depot-trips/backups/depot-trips-gtfs-<timestamp>.dump .
pg_restore --clean --if-exists -d "postgresql://$POSTGRES_USER@gtfs.gy-mate.hu:5432/$POSTGRES_DB" \
  depot-trips-gtfs-<timestamp>.dump
```
