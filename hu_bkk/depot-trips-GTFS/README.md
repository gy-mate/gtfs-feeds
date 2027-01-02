# depot-trips-GTFS

GTFS Schedule and GTFS-Realtime feeds of the passenger-carrying depot runs that an operator's own feeds leave out,
built on those feeds.

## BKV: Budapest's trams

BKV's "Kocsiszíni menetek" sheets list each tram's pull-outs (GF) and pull-ins (FG), one sheet per day; runs marked
`Utas = I` carry passengers. BKK's feeds don't include them. This app publishes them as feeds of their own:

| Feed | Where | Refreshed |
| --- | --- | --- |
| `gtfs_hu_bkv_depot-trips.zip` | `s3://$PUBLIC_BUCKET/$FEED_KEY`, served as [gy-mate.hu/gtfs/gtfs_hu_bkv_depot-trips.zip](https://gy-mate.hu/gtfs/gtfs_hu_bkv_depot-trips.zip) | every hour at :51 |
| `hu_bkv_depot-trips` TripUpdates | [gy-mate.hu/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb](https://gy-mate.hu/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb) | every 5 s |

### How the schedule is made

- **Which days.** Each day has its own sheet (see below). Its runs go on the BKK service of that day whose
  `service_id` starts with the run's timetable, `MR száma` (e.g. `D21718`), and its variant, `MR típ` + `Nap-típ`
  (e.g. `AHC`), on the vehicle's own line; sheets without `MR száma` match by variant alone. Where no service of the
  day matches (BKV's sheets can name another timetable than BKK's feed runs, as for lines 4 and 6 from 11 Dec 2026),
  the run goes on its line's services of that day, the one its vehicle is on. Days whose trips come out
  the same on a BKK service share one service in the feed, named `<BKK service_id>_<first day>`.
- **Which line.** A run is published under the line it is performed as, `Tev. visz.` (e.g. a line 4 vehicle's run as
  line 6), where BKK's feed has that line, and follows that line's and vehicle's (`Tev. forgsz.`) regular trip.
- **Every hour** the build fetches BKK's feed, processes the sheets of the days that are new, or whose sheet or BKK
  feed changed, and loads them into the app's PostgreSQL (its `gtfs_schedule` schema). It then writes the zip from the
  database's views, and uploads it when it changed and both [gtfsclean](https://github.com/public-transport/gtfsclean)
  (which Transitous reads every feed with) and MobilityData's
  [GTFS validator](https://github.com/MobilityData/gtfs-validator) accept it: a parse failure or a validator error
  stops the upload and is mailed as an error. Days already past are never built again, so the zip keeps the
  last 30 days even after BKK's feed drops them; older days are deleted. When the build's logic changes
  (`BUILD_VERSION`), the days BKK's feed still covers are built again.
- **Which stops.** Each run's path goes over the tracks BKK's own tram trips use, with depot tracks, turns onto
  another line's tracks, and turning loops where vehicles change trips. Where the sheet gives the route's length
  (`Útv. hossz`), the path must fit it within 10% (or 150 m), measured along BKK's shapes plus the track inside the
  depots at its ends, which each build learns from the runs it can settle. Paths the network can't settle are fixed in
  [`paths.yaml`](src/depot_trips_gtfs/bkv/paths.yaml), with a `length` where one pair of stops has several routes;
  `depot-trips-gtfs BKV review-paths` lists the ones still open and those whose length doesn't fit, and
  `depot-trips-gtfs BKV verify-paths` compares the paths with trams seen in recorded VehiclePositions snapshots,
  between their trips and the depots' grounds in OSM, noting the Alerts that close or divert a stretch.
  Depots without a gate stop in BKK's feed get one from OSM (`ref:bkk`), as does a stop on the street that it lacks.
- **Which platforms.** Where a path has two platforms of a stop in a row that no regular trip joins, one the tram's way
  over OSM's tracks passes by more than 15 m is left out. Where a run meets the vehicle's regular trip, that trip's next
  stop (for a pull-in, its last one) tells which track the run ends on: its shape follows that track, and if the run's
  own platform stands at another one, it ends at the regular trip's platform. Ends given in `paths.yaml` and tracks
  given in `shape_hops.yaml` stay.
- **Which part is published.** Trips end at the last stop where passengers may get off and start at the first where
  they may get on: depot gates are left out. Runs without passengers aren't published; they are kept in the
  database, with the rest of each vehicle's runs, for the realtime feed.
- **What else.** Agency, routes and stops are copied from BKK's feed, as far as the trips use them, so
  apps that load both feeds show the depot trips under the familiar lines. Shapes come from BKK's shapes, and from
  OSM's tram tracks where no regular trip runs a stretch: turning only on switches, on the right-hand track of a pair,
  and joined to each stop at a right angle. Where neither runs where the trams do,
  [`shape_hops.yaml`](src/depot_trips_gtfs/bkv/shape_hops.yaml) names the OSM nodes and ways a hop between two stops
  passes.
- **Which OSM tracks.** The build reads them through the [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API)
  as they were when the zip's first trip starts, so an edit in OSM reaches the shapes about 30 days later. Nodes and
  ways named in `shape_hops.yaml` that OSM didn't have then, or no longer had, are taken as of the time they were
  `chosen`, which the file gives with its UTC offset. The servers in `OVERPASS_URLS` are asked in turn until one
  answers. If none does in three rounds, the build stops with an error, keeps the zip as it is, and the next hourly run
  tries again.

### How the realtime feed is made

A pull-in takes the delay of the vehicle's last regular trip until the vehicle finishes it, then follows the
vehicle's position along its depot runs. A pull-out follows the position of the vehicle BKK assigns to the regular
trip the run leads into. Layovers absorb delays between runs. The server reads yesterday's to tomorrow's runs from
the database's `gtfs_schedule.realtime_trip_stops` view, so its trip IDs are always the zip's.

Vehicles are placed from two sources every 5 s, the fresher report of each vehicle winning: BKK's GTFS-RT
VehiclePositions, and [Futár](https://opendata.bkk.hu/docs/futar-openapi.yaml)'s `vehicles-for-location`. Futár also
has the trams without a trip, which VehiclePositions mostly leaves out, so a pull-in keeps its tram after the last
regular trip. Either source may be down; the other then places the vehicles alone.

A stop counts as passed once the vehicle reaches it, and is timed by the delay measured then. Updates list a run's
passed stops with those times (uncertainty 0) before its predicted ones, and a run whose last published stop is
passed stays in the feed for 4 hours with its passed stops only, as BKK's feed keeps finished trips (for about an
hour). The passed stops are kept in the `gtfs_realtime` schema, so restarts and deploys keep them.

At Bécsi út / Vörösvári út, the pull-outs of lines 17 and 41 from the east take the *kiskör*, the short way to stop
082201, or, while another tram occupies that, the *nagykör*, the long way round to F00568. The feed chooses between
them every 5 s:
1. Before the pull-out arrives, its last stop changes to F00568 while another tram stands on 082201's track and leaves
   only after the pull-out's arrival, or still stands there when the pull-out is due. When that tram leaves is known as
   soon as it arrives: BKK's Schedule feed gives the next trip of its block, which the build stores in
   `gtfs_schedule.next_trips`, and BKK's TripUpdates when that trip is expected to start. After its block's last trip,
   the tram leaves on its pull-in.
2. Once BKK names the pull-out's own tram, the last stop is the one it stands at, and stays so.
3. Where BKK names it only after its regular trip's departure, or never, the last stop shown until then stays. A tram
   named late still overrules that while it stands there.

The update gives the changed stop as `assigned_stop_id`. Without a predicted time, it holds only that stop, marked
`NO_DATA`. Trams still on their way to the terminus don't count, as nothing tells which track they will take, and
neither do those that had no trip yet, one of which may be the pull-out's own.

### How the sheets are requested

BKV sends its depot runs in answer to requests under the freedom-of-information act (Infotv.), so
`depot-trips-gtfs BKV foi` keeps asking, every hour at :17:

The settings named here in capitals are in `.env` (see [`.env.example`](.env.example)).

- **From where.** Each request goes from an address of its own, `<6 random characters>@$MAIL_DOMAIN`, never reused,
  to `$FOI_RECIPIENT`, with a copy to `$MAIL_OWNER`. Amazon SES sends and receives for `$MAIL_DOMAIN`, a subdomain;
  the main domain's mail stays where it is. Each request sent is kept whole, Bcc line included, as
  `s3://$MAIL_BUCKET/$FOI_OUTBOX_PREFIX<UTC time sent>-<subject>.eml`.
- **For which days.** The first request asks for the next 30 days. Once a reply brings a valid export (an `.xlsx`
  whose runs read like the sheet's), the next asks for the 15 days after the last ones asked for. No request asks for
  days past BKK's current GTFS (its `feed_info.txt`, read with Range requests) or days already past.
- **When.** All times are Budapest time.
  - **After a reply:** the next request goes 10 BKV working days before the last day asked for. After a reply within
    15 days, it also waits until the 2nd working day after the reply; after a slower one, only 3 hours.
  - **BKV working days:** weekdays without Hungary's holidays (the `holidays` package). The leave the person
    answering probably takes doesn't count either: Christmas Eve's week, Dec 27–31, the rest of New Year's week, and
    about 5 more days in the year's best-placed gaps between holidays.
  - **The moment:** a request goes between 08:00 and 23:30, at a random second within the hour after it may, and
    never on a later day than that.
  - **The thanks:** each request thanks BKV for the previous reply, "gyors" if it came within 10 days.
- **The replies.** SES stores every mail to the subdomain under `s3://$MAIL_BUCKET/$FOI_INBOX_PREFIX`, and the app
  forwards each to `$MAIL_OWNER`, with the original attached. Its sheets come as `.xlsx` attachments, or inside a
  `.zip` (BKV sends one sheet per day). Each valid sheet is archived as `s3://$PUBLIC_BUCKET/$FOI_EXPORT_KEY`, under
  its own reference day; a sheet sent again for the same day replaces the earlier one. A reply whose sheets aren't
  valid, or no valid reply 35 days after a request, is reported as an error until a valid one comes.
- **State.** The requests and the mail they received are kept in the app's PostgreSQL, in its `mail` schema.
- **Dry run.** While `MAIL_DRY_RUN` is `true`, nothing is sent: each mail the app would send (requests, forwards,
  error mail) is saved whole as an `.eml` under `s3://$PRIVATE_BUCKET/$MAIL_DRY_RUN_PREFIX`, to open in a mail app,
  and a FOI run records nothing, so the first real run still sends the first request.

### Error mail

Wherever `NOTIFY_TO` is set (`$MAIL_OWNER` on the cluster), every command mails its errors: one mail when an error
starts, nothing while it lasts, and a reply to that mail when it is resolved. A job's error is resolved by its next
successful run that doesn't log it again; the realtime server's by an hour without it. An error that comes back after
that is mailed again. Subjects say what is wrong in at most 40 characters. The episodes are kept in the app's
PostgreSQL, or in memory where it can't be reached.

When a feed the app reads is down, the mail names it and says what that means, without a traceback. BKK's realtime
feeds are mailed once they have kept TripUpdates from being made for a minute, which is when the app's own feed goes
offline: BKK's TripUpdates, or both VehiclePositions and Futár. Shorter outages are only logged. BKK's Schedule feed and
the Overpass servers are mailed when they stop a build or a FOI run.

A build also mails the coming passenger runs whose path needs a decision: those it couldn't settle (several routes fit
or none, or an end is unknown), which mostly aren't published, and those whose shape has a straight line where OSM's
tracks don't connect two stops. All of them go in one mail, with a text to paste to Claude Code that lists the runs, the
routes to choose from, and when to capture realtime data as proof. It stays open over the following builds until the
paths are decided or their runs are over. When the list changes, a new mail has the whole new list.

## Development

[uv](https://docs.astral.sh/uv/), Python 3.15.

```bash
uv sync
uv run depot-trips-gtfs BKV build --gtfs budapest_gtfs.zip --sheets sheets/ --out-dir out  # into POSTGRES_HOST's database
BKK_API_KEY=… uv run depot-trips-gtfs BKV realtime --once TripUpdates.pb  # from POSTGRES_HOST's database
uv run depot-trips-gtfs BKV review-paths --gtfs budapest_gtfs.zip --sheet sheets/*.xlsx --out paths-report.json
uv run depot-trips-gtfs BKV verify-paths --gtfs budapest_gtfs.zip --sheet sheet.xlsx \
  --observed-gtfs gtfs_valid_while_recording.zip --snapshots snapshots/ --out observed-report.json
uv run depot-trips-gtfs BKV foi --dry-run  # the request that is due, printed; with POSTGRES_HOST, from the real state
uv run depot-trips-gtfs BKV use-overpass-key  # one small request with .env's FAIRWAYMAPPER_API_KEY, to keep it active
uv run ruff format && uv run ruff check && uv run ty check && uv run pytest
```

The database tests start a throwaway `postgres:18` container and remove it afterwards; without Docker they are
skipped.

## Deployment

A [k3s](https://k3s.io) cluster on one Hetzner Cloud server (an ARM CAX11 in Helsinki), provisioned with
[OpenTofu](https://opentofu.org), as in [kalauz](https://github.com/gy-mate/kalauz). The app image is built for both
amd64 and arm64.

Follow these steps in order, running the commands from this folder. Whenever a step fills in a variable, it goes into
`.env`; reload it with `set -a; . ./.env; set +a` before the next command that needs it. Mail stays held back
(`MAIL_DRY_RUN=true`) until the last step.

1. **Tools and `.env`**: install the command-line tools the steps use (the AWS CLI, OpenTofu, kubectl, Helm, and
   gettext for `envsubst`), then start `.env`:
   ```bash
   brew install awscli opentofu kubernetes-cli helm gettext
   cp .env.example .env
   ```
   `.env` isn't committed. Fill in step 1's group, this deployment's settings, with your own values in place of the
   examples:
   - `PUBLIC_BUCKET`: the existing bucket served under gy-mate.hu/gtfs/, where the feed (`FEED_KEY`) and the FOI
     replies' day sheets (`FOI_EXPORT_KEY`) go;
   - `PRIVATE_BUCKET` and `MAIL_BUCKET`: names for the two private buckets tofu creates in step 8 (bucket names are
     global, so they must be free), with `BACKUP_PREFIX`, `MAIL_DRY_RUN_PREFIX`, `FOI_INBOX_PREFIX` and
     `FOI_OUTBOX_PREFIX` within them;
   - `MAIL_OWNER`: your own address, and `FOI_SENDER_NAME`: the name the requests are signed with.

   Keep the `TF_VAR_…=${…}` lines as they are, and `TF_VAR_lb_ipv4` / `TF_VAR_lb_ipv6` empty for now.
2. **Hetzner → `HCLOUD_TOKEN`**: in the [Hetzner Console](https://console.hetzner.com), open the project, then
   *Security → API tokens → Generate API token*, with *Read & Write* permission.
3. **Cloudflare → `TF_VAR_cloudflare_zone_id`, `CLOUDFLARE_API_TOKEN`**: in the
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

   It needs read and write access to `PUBLIC_BUCKET` (the feed and the FOI replies' day sheets). Tofu adds
   its rights on the private and mail buckets and SES in step 8. `.env`'s `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true`
   keeps local runs on AWS even when the CLI's default profile sets another provider's `endpoint_url`.
6. **Tofu's AWS profile → `AWS_PROFILE`**: a profile with only the rights in
   [`tofu-iam-policy.json`](infra/tofu/tofu-iam-policy.json): the mail identity, receipt rules in `AWS_DEFAULT_REGION`,
   the private and mail buckets, and the app user's inline policy. Make it once in the
   [IAM console](https://console.aws.amazon.com/iam), signed in as an admin, so no admin keys land on this machine:
   1. Fill in the policy, with the 12-digit account ID from the console's account menu (top right):
      ```bash
      set -a; . ./.env; set +a
      AWS_ACCOUNT_ID=123456789012 envsubst \
        '${AWS_ACCOUNT_ID} ${AWS_DEFAULT_REGION} ${MAIL_DOMAIN} ${MAIL_BUCKET} ${PRIVATE_BUCKET} ${TF_VAR_aws_app_user}' \
        < infra/tofu/tofu-iam-policy.json > tofu-policy.json
      ```
      Whenever `tofu-iam-policy.json` or these settings change, fill it in again and replace the user's `tofu` policy
      with it.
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
      secret is shown only once there), the region, `AWS_DEFAULT_REGION`'s, and the output format, `json`. It writes the keys
      to `~/.aws/credentials` under `[depot-trips-gtfs-tofu]` and the region to `~/.aws/config` under
      `[profile depot-trips-gtfs-tofu]`, both readable only by you. Check that the profile works:
      ```bash
      aws sts get-caller-identity --profile depot-trips-gtfs-tofu  # should name user/depot-trips-gtfs-tofu
      ```
   5. Set `AWS_PROFILE=depot-trips-gtfs-tofu`: `.env` names the profile, and the AWS CLI and tofu read its keys from
      `~/.aws/credentials` whenever the app's keys aren't in the environment. `tofu-policy.json` holds no secrets and
      git ignores it, so it may stay. Delete the key's `.csv` if you downloaded it from the console (keep a copy in a
      password manager if you want one).
7. **Check SES's receipt rule sets**: tofu activates its own, which replaces any other active one in the region.
   This prints nothing when there is none:
   ```bash
   set -a; . ./.env; set +a; unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
   aws ses describe-active-receipt-rule-set
   ```
8. **Provision**, without the app's AWS keys in the environment, so the AWS provider uses `AWS_PROFILE`:
   ```bash
   set -a; . ./.env; set +a; unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
   tofu -chdir=infra/tofu init && tofu -chdir=infra/tofu apply
   ```
   This creates the node, its network and firewall, SES for `MAIL_DOMAIN` (its DKIM and MX records in Cloudflare,
   the receipt rule), the private and mail buckets, and the app user's rights on them and SES.
9. **Kubeconfig**: `tofu -chdir=infra/tofu output kubeconfig_hint` prints the command that fetches it to
   `~/.kube/depot-trips-gtfs.yaml` (over SSH, with the key from step 4; k3s needs a minute or two after the node
   boots). Run it, then `export KUBECONFIG=~/.kube/depot-trips-gtfs.yaml`.
10. **Add-ons**, with Helm:
    ```bash
    kubectl -n kube-system create secret generic hcloud --from-literal=token="$HCLOUD_TOKEN" \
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
      --set controller.service.annotations."load-balancer\.hetzner\.cloud/location"="$TF_VAR_location" \
      --set controller.service.annotations."load-balancer\.hetzner\.cloud/type"=lb11 \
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
12. **SES identity**: in the SES console, in `AWS_DEFAULT_REGION`'s region, *Identities → `MAIL_DOMAIN`* turns
    *Verified* once SES sees the DKIM records, usually within minutes.
13. **SES production access**: new accounts start in SES's *sandbox*, separately in each region, where mail only goes
    to verified addresses, at most 200 a day
    ([AWS docs](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html)). The app sends nothing
    before the last step, so this can run alongside the next steps. Signed in to the
    [SES console](https://console.aws.amazon.com/ses/) as an admin, in `AWS_DEFAULT_REGION`'s region:
    1. *Account dashboard* → in the "Your Amazon SES account is in the sandbox" box, *View Get set up page* →
       *Request production access*.
    2. Fill in the form:
       - **Mail type**: *Transactional*. Each mail goes to one recipient because something happened (a request falls
         due, a reply comes in, an error occurs); nothing is promotional.
       - **Website URL**: a page that shows what the mail is for, e.g. this repository's URL, whose README describes
         it.
       - **Additional contacts**: `MAIL_OWNER`'s value. AWS sends its decision and questions there, so it must be an
         address you already read; not one on `MAIL_DOMAIN`, which has no mailbox of its own.
       - **Preferred contact language**: *English*.
       - **Acknowledgement**: tick it. It says you only mail people who asked for it, and that you handle bounces and
         complaints. Here the FOI recipient must answer by law and the rest goes to you; SES's email feedback
         forwarding (on by default) sends bounces and complaints to the sending address, whose mail the app forwards
         to `MAIL_OWNER`.
    3. *Submit request*.

    AWS answers within 96 hours, to the contact address. If it asks for more about the use case, this describes it:
    > Freedom-of-information requests under Hungarian law (Act CXII of 2011) to one public company's official address,
    > about one every two weeks, each from its own address on our verified subdomain, plus forwards of the replies and
    > error notifications to my own address: a few mails a month, all transactional, none to lists. Bounces and
    > complaints come back to the sending addresses through SES's feedback forwarding; SES receives them for the
    > subdomain and the app forwards every received mail to me.

    Once granted, the console's *Account dashboard* no longer shows the sandbox box.
14. **API keys → `BKK_API_KEY`, `FAIRWAYMAPPER_API_KEY`**:
    - `BKK_API_KEY` is the key the realtime server reads BKK's feeds and Futár's vehicle positions with. Register at
      [opendata.bkk.hu](https://opendata.bkk.hu) and create one there.
    - `FAIRWAYMAPPER_API_KEY` is for the last of the Overpass servers in `OVERPASS_URLS`; leave it empty to do without
      that server. On [FairwayMapper](https://www.fairwaymapper.com), open *API → Keys & usage*, sign in with
      OpenStreetMap, enter a label and press *Generate key*. Copy the key right away: it is shown only once. Community
      keys are free for active OSM mappers. A key expires when it isn't used for a while, and the build only asks this
      server when the others fail, so the `depot-trips-gtfs-use-overpass-key` CronJob sends it one small request on the
      1st, 11th and 21st of each month. If the server refuses the key, that is mailed as an error: create a new one, and
      deploy again (step 18).
15. **Database → `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`**: values you choose once, e.g. `depot_trips`,
    the output of `openssl rand -hex 24`, and `depot_trips`. The cluster creates the database with them (step 18). For
    local runs against it, also set `POSTGRES_HOST` to `TF_VAR_hostname`'s value (`POSTGRES_PORT` stays `5432`), and
    `NOTIFY_TO` to `MAIL_OWNER`'s to get error mail from them too; leave both empty to run without.
16. **Image**: push to `main`. Pushes that touch this folder run the checks and build the image for amd64 and arm64,
    tagged with the commit's hash. CI only builds: it needs no secrets and never touches the cluster.
17. **GHCR**: once the first build has pushed it, make the `depot-trips-gtfs` package public, so the cluster can pull
    it.
18. **Deploy**, from the commit CI has built, with `KUBECONFIG` set:
    ```bash
    infra/k8s/deploy.sh
    ```
    It puts the app's plain settings from `.env` into the `depot-trips-gtfs` ConfigMap, then applies `infra/k8s` with
    the secrets from `.env` and the image of the current commit. While `MAIL_DRY_RUN` is `true`, nothing is sent.
    Run it again after every push CI has built, and after changing `.env`; settings reach the realtime server when it
    restarts (`kubectl -n depot-trips-gtfs rollout restart deployment/depot-trips-gtfs-realtime`).
19. **gy-mate.hu/gtfs/rt/**: gy-mate.hu is an AWS Amplify Hosting app, which serves `/gtfs/…` from `PUBLIC_BUCKET`
    with a rewrite rule. (Amplify runs its own CloudFront, which the CloudFront console doesn't list.) The realtime
    feed comes from the cluster instead, under `/gtfs/rt/…`, a path the realtime server answers on too. In the
    [Amplify console](https://console.aws.amazon.com/amplify/), signed in as an admin:
    1. Open the app that lists gy-mate.hu under *Hosting → Custom domains*.
    2. *Hosting → Rewrites and redirects → Manage redirects → Open text editor*, and add this rule right **before**
       the one whose `source` is `/gtfs/<*>`, as Amplify uses the first rule that matches:
       ```json
       {
         "source": "/gtfs/rt/<*>",
         "status": "200",
         "target": "https://gtfs.gy-mate.hu/gtfs/rt/<*>"
       },
       ```
       The target is `TF_VAR_hostname`'s host. A `200` rewrite to another domain makes Amplify a reverse proxy:
       viewers keep gy-mate.hu's URL, and the cluster answers. Save.
    3. Within a minute or two, this answers 200, with `content-type: application/x-protobuf`:
       ```bash
       curl -sI https://gy-mate.hu/gtfs/rt/hu_bkv_depot-trips/TripUpdates.pb
       ```
20. **Check the mail, then go live.** With `MAIL_DRY_RUN=true`, see what a FOI run would send:
    ```bash
    kubectl -n depot-trips-gtfs create job --from=cronjob/depot-trips-gtfs-foi foi-preview-1
    kubectl -n depot-trips-gtfs logs -f job/foi-preview-1  # names the .eml files it saved
    aws s3 cp --recursive "s3://$PRIVATE_BUCKET/$MAIL_DRY_RUN_PREFIX" mail-dry-run/  # with the app's keys
    ```
    Open the `.eml` files in a mail app. When they're right, set `MAIL_DRY_RUN=false` in `.env`, then run
    `infra/k8s/deploy.sh` and restart the realtime server as above. The FOI CronJob sends the first request at the
    next :17.

### Connecting to the database

PostgreSQL is reachable on port 5432 of the ingress load balancer, by `TF_VAR_hostname`, with `POSTGRES_USER` and
`POSTGRES_PASSWORD`. scram-sha-256 is enforced for every host.

```bash
psql "postgresql://$POSTGRES_USER@$TF_VAR_hostname:5432/$POSTGRES_DB"
```

It holds four schemas:
- `gtfs_schedule`: the depot feed, one service day at a time, and the views the zip and the realtime feed are made
  from;
- `gtfs_realtime`: when the realtime feed's vehicles passed their runs' stops, and which last stop they used or the
  feed showed. The `depot-trips-gtfs-prune-passed-stops` CronJob deletes those of service days more than two days old
  every night at 03:23, after the backup; the realtime server uses yesterday's and today's;
- `mail`: the FOI requests and the mail they received;
- `public`: the error episodes.

The `depot-trips-gtfs-db-backup` CronJob dumps it every night at 01:53 under `s3://$PRIVATE_BUCKET/$BACKUP_PREFIX`.
Each dump is the whole database as it is then. The database keeps only the feed's rolling window, so the dumps stay
about the same size. They do matter, because past days can't be built again once BKK's feed drops them. To restore a
dump:

```bash
aws s3 cp "s3://$PRIVATE_BUCKET/${BACKUP_PREFIX}depot-trips-gtfs-<timestamp>.dump" .
pg_restore --clean --if-exists -d "postgresql://$POSTGRES_USER@$TF_VAR_hostname:5432/$POSTGRES_DB" \
  depot-trips-gtfs-<timestamp>.dump
```
