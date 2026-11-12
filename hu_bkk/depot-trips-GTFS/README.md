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

## Development

[uv](https://docs.astral.sh/uv/), Python 3.14.

```bash
uv sync
uv run depot-trips-gtfs BKV build --gtfs budapest_gtfs.zip --sheet sheet.xlsx --out-dir out
BKK_API_KEY=… uv run depot-trips-gtfs BKV realtime --index out/depot-trips.json
uv run depot-trips-gtfs BKV review-paths --gtfs budapest_gtfs.zip --sheet sheet.xlsx --out paths-report.json
uv run depot-trips-gtfs BKV verify-paths --gtfs budapest_gtfs.zip --sheet sheet.xlsx \
  --observed-gtfs gtfs_valid_while_recording.zip --snapshots snapshots/ --out observed-report.json
uv run ruff format && uv run ruff check && uv run ty check && uv run pytest
```

## Deployment

A [k3s](https://k3s.io) cluster on one Hetzner Cloud `cx23`, provisioned with [OpenTofu](https://opentofu.org), as in
[kalauz](https://github.com/gy-mate/kalauz).

1. **Provision**
   ```bash
   set -a; . ./.env; set +a
   cd infra/tofu && tofu init && tofu apply
   ```
2. **Fetch the kubeconfig**: `tofu output kubeconfig_hint` prints the command.
3. **Add-ons**: the Hetzner cloud controller (with the network from `tofu output network_id`), ingress-nginx and
   cert-manager, each a Helm install.
4. **DNS**: put the ingress load balancer's addresses into `TF_VAR_lb_ipv4` / `TF_VAR_lb_ipv6` and `tofu apply` again.
   The Cloudflare records aren't proxied, so cert-manager can solve its ACME challenge.
5. **Repository settings**: secrets `KUBECONFIG`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `BKK_API_KEY`, and
   the variable `ACME_EMAIL`. Make the `depot-trips-gtfs` package on GHCR public, so the cluster can pull it.
6. **Deploy**: pushes to `main` that touch this folder run the checks, build the image and apply `infra/k8s`.
7. **CloudFront**: point a `/gtfs/rt/*` behaviour of gy-mate.hu at `gtfs.gy-mate.hu`, without caching beyond the
   feed's own `max-age`.
