"""Command line: gotime-ops scheduler | monitor | climate | quality | backup | restore | offsite-copy | ...

scheduler            run the forecast schedule forever (fetch, ingest, quality, precompute; hourly
                     observations; daily clean and backup)
monitor [--every S]  synthetic check of the running API; pings HC_PING_MONITOR
climate [--weekly]   ERA5 climate cache for the showcase cities, with a hard time budget; --weekly: now,
                     then every Monday 04:00 UTC (compose service `climate`); pings HC_PING_PREPARE_CLIMATE
quality <source>     run the data quality checks for the newest cycle of a forecast source
backup | restore     copy archive/, meta/ and climatology/ to or from GOTIME_BACKUP_TARGET
offsite-copy         copy the API key records and the climate cache to --target (or GOTIME_OFFSITE_TARGET),
                     a folder or an fsspec URL; by hand, not scheduled
source-check <src>   live access and format check of one source (prints OK/FAILED and a reason)
"""

import argparse
import sys
from datetime import UTC, datetime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gotime-ops", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("scheduler")
    mon = sub.add_parser("monitor")
    mon.add_argument("--url")
    mon.add_argument("--every", type=float, default=0, help="seconds between checks (0 = once)")
    clim = sub.add_parser("climate")
    clim.add_argument("--weekly", action="store_true", help="run now, then every Monday 04:00 UTC")
    clim.add_argument("--budget-min", type=float, default=45, help="hard time budget per run (minutes)")
    sub.add_parser("quality").add_argument("source", choices=["ecmwf_ifs", "cams_eu", "cams_global"])
    sub.add_parser("backup")
    restore = sub.add_parser("restore")
    restore.add_argument("--climatology-to", help="also restore climatology/ into this folder")
    sub.add_parser("offsite-copy").add_argument("--target", help="folder or fsspec URL (s3://...)")
    sub.add_parser("source-check").add_argument("source")
    args = parser.parse_args(argv)

    from gotime_api.logs import setup_logging

    setup_logging()
    if args.command == "scheduler":
        from .scheduler import run_forever

        run_forever()
    elif args.command == "monitor":
        from .monitor import run

        return run(args.url, args.every)
    elif args.command == "climate":
        from datetime import timedelta

        from .climate_job import run as run_climate

        return run_climate(args.weekly, timedelta(minutes=args.budget_min))
    elif args.command == "quality":
        import pandas as pd

        from gotime_data.store import read_cycles

        from .quality import run_checks

        c = read_cycles()
        runs = pd.to_datetime(c.loc[c["source"] == args.source, "issue_time_utc"], utc=True)
        if runs.empty:
            print(f"no cycles for {args.source}")
            return 1
        result = run_checks(args.source, runs.max().to_pydatetime(), datetime.now(UTC))
        print(result["status"], *result["problems"], sep="\n  ")
        return 0 if result["status"] == "ok" else 1
    elif args.command == "backup":
        from .backup import backup

        print(backup())
    elif args.command == "restore":
        from .backup import restore

        print(restore(args.climatology_to))
    elif args.command == "offsite-copy":
        from .offsite import copy

        print(copy(args.target))
    elif args.command == "source-check":
        from .source_check import check

        ok, reason = check(args.source)
        print(f"{'OK' if ok else 'FAILED'} {args.source}: {reason}")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
