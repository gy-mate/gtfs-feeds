# GTFS Feeds

This repository contains the following GTFS Schedule and Realtime feeds maintained by me.

## List

### Hungary

#### BKV tram depot trips

[`hu_bkk/depot-trips-GTFS`](hu_bkk/depot-trips-GTFS): `gtfs_hu_bkv_depot-trips`, the passenger-carrying pull-outs and
pull-ins BKK's feeds leave out, as GTFS Schedule and Realtime TripUpdates feeds. Unlike the others, they are built
automatically based on BKK's feeds and BKV's depot run plans. See [its README](hu_bkk/depot-trips-GTFS/README.md) for further info.

#### Funicular

[`hu_funicular`](hu_funicular)

#### Chairlift

[`hu_chairlift`](hu_chairlift)

#### Lake Balaton ferry

[`hu_bahart-ferry`](hu_bahart-ferry)

#### Üröm

[`hu_urom`](hu_urom)

Many thanks to the team of [menetrend.app](https://menetrend.app) for helping to create the first version of the feed!

#### Dunakeszi ferry

[`hu_dunakeszi-ferry`](hu_dunakeszi-ferry)

#### Pásztor ferry (Szentendre)

[`hu_pasztor-ferry`](hu_pasztor-ferry)

#### Dombóvár

[`hu_dombovar`](hu_dombovar)

Based on the former operator's feed by [PTKE](https://dombovar.ptke.hu).
Its shapes come from OpenStreetMap route relations, © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

### Germany

#### Rheinfähre Neuburg–Neuburgweier

[`de_faehreneuburg`](de_faehreneuburg)

## Deployment

On pushes to `main`, all changed feeds are zipped and uploaded to my public [AWS S3 bucket](s3://gtfs-gy-mate/).
`hu_bkk/depot-trips-GTFS` runs on its own Kubernetes cluster: it automatically rebuilds its feed every hour and its
TripUpdates every 10 seconds.

See the feeds' HTTPS permalinks at [gy-mate.hu/gtfs](https://gy-mate.hu/gtfs).

## License

Data in this repository is licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
See [`license.txt`](license.txt) for its full text.
