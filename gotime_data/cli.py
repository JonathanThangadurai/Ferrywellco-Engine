"""Command line: gotime-data check | fetch <source> | ingest <source> | clean | read | prepare | point

check            one small request per source, OK / FAILED and why (no keys printed)
fetch <source>   download the newest data into raw/<source>/<batch>/
ingest <source>  turn every raw batch not yet ingested into rows in the stored table
clean            retention: raw > 2 days deleted, live > 10 days moved to the archive
read             print hourly rows for a location (for a quick look)
prepare smn_wrf  download the newest 00z/12z SMN WRF run once and write the tiled Argentina store
prepare cams_global  the newest CAMS global run for the Argentina box (+ CAMS land-sea mask, once)
prepare climate  ERA5 climate cache for cities (--cities "Buenos Aires,Cordoba"; default: all showcase
                 cities in config/showcase_cities.yaml); only cells not cached or not up to date are
                 fetched; --deadline ISO-time: no new cell after it (gotime-ops climate sets it)
point LAT LON    weather, air quality and local climate for one GPS position now (SMN: prepared store)
route            conditions along a route as the rider passes (gotime_data/route.py): --file route.json
                 (GeoJSON LineString) or --points "lat,lon lat,lon ...", --start ISO time, --speed km/h;
                 a sample every 2 km with passing time, WBGT, rain and the 10 m headwind (+ = headwind)
"""

import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta

import pandas as pd

from .config import raw_dir
from .sources import SOURCES


def ingest(name: str) -> int:
    """Run to_points + write for each raw batch without an .ingested marker. Returns batches ingested."""
    from .store import write_batch

    module = SOURCES[name]
    done = 0
    for batch in sorted((raw_dir() / module.NAME).glob("*")):
        if not batch.is_dir() or (batch / ".ingested").exists() or not (batch / "manifest.json").exists():
            continue
        result = module.to_points(batch)
        added = write_batch(result, f"{batch.name}")
        (batch / ".ingested").write_text(f"{datetime.now(UTC).isoformat()} {added} new rows\n")
        print(f"{name} {batch.name}: {len(result.hourly)} rows, {added} new")
        done += 1
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gotime-data", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    for cmd in ("fetch", "ingest"):
        sub.add_parser(cmd).add_argument("source", choices=list(SOURCES))
    sub.add_parser("clean")
    rd = sub.add_parser("read")
    rd.add_argument("location")
    rd.add_argument("--hours", type=int, default=48, help="hours from now (default 48)")
    rd.add_argument("--variables", nargs="*")
    rd.add_argument("--kind", default="forecast")
    pr = sub.add_parser("prepare")
    pr.add_argument("source", choices=["smn_wrf", "cams_global", "climate"])
    pr.add_argument("--run", help="run time YYYYMMDDHH (00 or 12 UTC; default: newest complete run)")
    pr.add_argument("--cities", help="climate: comma-separated city names (default: all configured)")
    pr.add_argument("--ring", type=int, default=0, help="climate: also N rings of cells around each city")
    pr.add_argument("--deadline", help="climate: UTC time (ISO); no new cell is started after it")
    pr.add_argument(
        "--replace",
        action="store_true",
        help="smn_wrf: prepare the run again even if it is published (after the stored variables changed)",
    )
    pt = sub.add_parser("point")
    pt.add_argument("lat", type=float)
    pt.add_argument("lon", type=float)
    pt.add_argument("--hours", type=int, default=72, help="hours from now (default 72; SMN WRF reaches 72)")
    pt.add_argument("--tz", help="IANA time zone (default: Argentina inside Argentina, else UTC)")
    pt.add_argument("--csv", help="also write the hourly table to this CSV file")
    pt.add_argument("--no-openaq", action="store_true", help="skip measured air (OpenAQ, internal)")
    pt.add_argument("--no-climate", action="store_true", help="skip the ERA5 local climate")
    rt = sub.add_parser("route")
    rt.add_argument("--file", help="GeoJSON LineString (or Feature), or {'points': [[lat, lon], ...]}")
    rt.add_argument("--points", help='"lat,lon lat,lon ..." instead of --file')
    rt.add_argument("--start", help="start time, ISO with offset (default: the next whole hour)")
    rt.add_argument("--speed", type=float, required=True, help="average speed, km/h")
    rt.add_argument("--step-km", type=float, default=2.0)
    rt.add_argument("--json", help="also write the samples and the summary to this JSON file")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if args.command == "check":
        from .check import main as check_main

        return check_main()
    if args.command == "fetch":
        print(SOURCES[args.source].fetch())
    elif args.command == "ingest":
        print(f"{ingest(args.source)} batch(es) ingested")
    elif args.command == "clean":
        from .store import clean

        print(clean())
    elif args.command == "read":
        from .read import get_hourly

        start = pd.Timestamp.now(tz="UTC").floor("h")
        df = get_hourly(args.location, start, start + timedelta(hours=args.hours), args.variables, args.kind)
        with pd.option_context("display.max_rows", 200, "display.width", 200):
            print(df)
    elif args.command == "prepare" and args.source == "climate":
        from . import climate

        names = [n for n in (args.cities or "").split(",") if n.strip()]
        deadline = pd.Timestamp(args.deadline).tz_convert("UTC") if args.deadline else None
        done = climate.prepare(names or None, ring=args.ring, deadline=deadline)
        print(f"climate: {len(done['stored'])} cell(s) stored, {len(done['cached'])} already cached")
    elif args.command == "prepare":
        from .sources import cams_global, smn_wrf

        run = pd.to_datetime(args.run, format="%Y%m%d%H", utc=True) if args.run else None
        if args.source == "smn_wrf":
            print(smn_wrf.prepare(run, replace=args.replace))
        else:
            print(cams_global.prepare(run))
    elif args.command == "point":
        print_point(args)
    elif args.command == "route":
        print_route(args)
    return 0


def print_point(args) -> None:
    """Run a point lookup and print it in sections: sources, grid points, climate, daily air, hours."""
    from .point import lookup

    result = lookup(
        args.lat, args.lon, args.hours, args.tz, openaq=not args.no_openaq, local_climate=not args.no_climate
    )
    print(f"\nPoint {result.lat}, {result.lon}  (time zone {result.tz})\n\nSources")
    for name, state in result.sources.items():
        print(f"  {name:<12} {state}")
    if not result.sites.empty:
        print("\nGrid points and stations used")
        print(result.sites[["source", "site_id", "lat", "lon", "name"]].to_string(index=False))
    if result.climate:
        c = result.climate
        print(f"\nLocal climate (ERA5 {c['first_year']}-{c['last_year']}, {c['season']}, daily mean T)")
        print(f"  p75 {c['p75_c']} C   p90 {c['p90_c']} C   p99 {c['p99_c']} C   ({c['n_days']} days)")
    if not result.daily.empty:
        print("\nDaily air (WHO averaging periods, ug/m3)")
        print(result.daily.to_string())
    table = result.table()
    with pd.option_context("display.max_rows", 200, "display.width", 200):
        print("\nHourly forecast\n", table if not table.empty else "  no forecast rows")
    if not result.observed.empty:
        print(f"\nMeasured air (OpenAQ, INTERNAL ONLY): {result.observed['site_id'].nunique()} station(s)")
    if args.csv:
        table.to_csv(args.csv)
        print(f"\nHourly table written to {args.csv}")


def print_route(args) -> None:
    """Resample the route, look up each sample once and print the ride for one start time."""
    import json

    from . import route

    if args.file:
        points = route.read_route(args.file)
    elif args.points:
        points = [tuple(float(x) for x in p.split(",")) for p in args.points.split()]
    else:
        raise SystemExit("give --file or --points")
    start = pd.Timestamp(args.start) if args.start else pd.Timestamp.now(tz="UTC").ceil("h")
    samples = route.resample(points, args.step_km)
    ride = route.evaluate(samples, route.lookup(samples), start, args.speed)
    summary = route.summary(ride)
    print(f"\nRoute: {summary['distance_km']} km, start {start.isoformat()}, {args.speed} km/h")
    print(json.dumps(summary, indent=1))
    passing = ride["passing_time"].dt.strftime("%Y-%m-%d %H:%M")
    show = ride.drop(columns=["hour_utc"]).assign(passing_time=passing)
    with pd.option_context("display.max_rows", 500, "display.width", 250):
        print(show.round(1).assign(lat=show["lat"].round(4), lon=show["lon"].round(4)).to_string(index=False))
    if args.json:
        out = {"summary": summary, "samples": json.loads(show.round(2).to_json(orient="records"))}
        with open(args.json, "w") as f:
            json.dump(out, f, indent=1)
        print(f"\nwritten to {args.json}")


if __name__ == "__main__":
    sys.exit(main())
