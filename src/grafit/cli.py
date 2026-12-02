import argparse
import json
import logging
import shutil
import sys
from collections import Counter
from datetime import UTC, date, datetime
from fnmatch import fnmatchcase
from html import escape
from importlib import resources
from pathlib import Path

from grafit import package_version, weather
from grafit.db import Database, NewerSchemaError, RestoreError, write_lock
from grafit.importer import import_directory
from grafit.schema import generate_full_schema

# 1 is an unhandled crash and 2 an argparse usage error; this is the one cron should alert on
EXIT_FILES_FAILED = 3

STALE_REASONS = {
    "unrecorded": "imported before grafit recorded what it could not decode",
    "profile": "hold messages or fields the current profile now documents",
    "monitoring": "have Monitor samples an older grafit left without a timestamp",
    "clock": "store pre-sync times as 1970 dates (older grafit)",
    "overflow": "have overflow fields an older grafit stored apart from their message",
}


def _require_existing_db(db_path):
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        sys.exit(1)


def cmd_generate_schema(args):
    sql = generate_full_schema()
    output = Path(args.output)
    output.write_text(sql)
    print(f"Schema written to {output} ({len(sql)} bytes)")


def cmd_init(args):
    db_path = Path(args.db_path)
    with write_lock(db_path), Database(db_path) as db:
        db.init_schema()
    print(f"Database initialized: {db_path}")


def cmd_import(args):
    db_path = Path(args.db_path)
    source = Path(args.path)

    with write_lock(db_path), Database(db_path) as db:
        added = db.init_schema()
        if added:
            print(
                f"Schema:    added {len(added)} new column(s) "
                "(values kept in _extra were promoted; --reimport-stale backfills the rest)"
            )
        restored, reclaimed = db.restore_cross_device_supersedes()
        if restored:
            print(
                f"Restored:  {restored} version(s) another watch had replaced; "
                f"{reclaimed} row(s) moved back"
            )
        versions, kept, archived = db.supersede_stale_imports()
        if versions:
            print(
                f"Superseded: {versions} older import(s) replaced; {kept} row(s) kept, "
                f"{archived} row(s) archived to _superseded_* tables"
            )
        reimport = frozenset(db.stale_imports()) if args.reimport_stale else frozenset()
        result = import_directory(
            db,
            source,
            force=args.force,
            recursive=not args.no_recursive,
            reimport=reimport,
        )

        print(f"Processed: {result.files_processed}")
        print(f"Imported:  {result.files_imported}")
        if result.files_partial:
            print(f"Partial:   {result.files_partial} truncated file(s), kept what decoded")
            for r in result.results:
                if r.status == "partial":
                    print(f"  PARTIAL: {r.file_path}: {r.error_message}")
        print(f"Skipped:   {result.files_skipped}")
        if result.files_excluded:
            print(f"Excluded:  {result.files_excluded} (see grafit exclude --list)")
        if result.files_outdated:
            print(
                f"Outdated:  {result.files_outdated} older copy/copies archived to _superseded_*"
                " on arrival; the newer version stays live (grafit restore rolls back)"
            )
            for r in result.results:
                if r.status == "outdated":
                    print(f"  OUTDATED: {r.file_path} (import {r.import_id})")
        print(f"Failed:    {result.files_failed}")
        print(f"Messages:  {result.total_messages}")
        if result.total_unknown_messages:
            print(
                f"Raw:       {result.total_unknown_messages} undocumented message(s) "
                "kept in _raw_message"
            )
        if args.fetch_weather:
            weather.backfill(db, limit=args.weather_limit)
        _report_stale(db.stale_imports(), db.import_locations())

    if result.files_failed:
        for r in result.results:
            if r.failed:
                print(f"  ERROR: {r.file_path}: {r.error_message}")
        sys.exit(EXIT_FILES_FAILED)


def _report_stale(stale, locations):
    if not stale:
        return
    print(f"Stale:     {len(stale)} file(s) would change on re-import (run with --reimport-stale)")
    reasons = Counter(reason for found in stale.values() for reason in found)
    for reason, label in STALE_REASONS.items():
        if reasons[reason]:
            print(f"           {reasons[reason]:>6} {label}")
    dirs = Counter(locations[fhash][1] for fhash in stale)
    print("           by directory: " + ", ".join(f"{d} {n}" for d, n in dirs.most_common()))
    missing = sum(1 for fhash in stale if not Path(locations[fhash][0]).exists())
    if missing:
        print(f"           {missing} of them are no longer at their recorded path")


def cmd_stats(args):
    db_path = Path(args.db_path)
    _require_existing_db(db_path)
    with Database(db_path) as db:
        stats = db.get_stats()
        raw = db.raw_message_stats() if db.table_columns("_raw_message") else []

    if not stats:
        print("No data in database.")
        return

    max_name = max(len(name) for name in stats)
    for name, count in stats.items():
        print(f"  {name:<{max_name}}  {count:>8}")
    print(f"  {'TOTAL':<{max_name}}  {sum(stats.values()):>8}")

    if raw:
        print("\nUndocumented messages (in _raw_message):")
        print(f"  {'mesg_num':>8}  {'messages':>8}  {'files':>6}")
        for mesg_num, messages, files in raw:
            print(f"  {mesg_num:>8}  {messages:>8}  {files:>6}")


def cmd_purge(args):
    db_path = Path(args.db_path)
    _require_existing_db(db_path)
    with write_lock(db_path), Database(db_path) as db:
        if not db.table_columns("_import_log"):
            print(f"Not a grafit database: {db_path}", file=sys.stderr)
            sys.exit(1)
        count = db.purge_file(args.file_hash)
        if args.exclude:
            db.init_schema()
            db.exclude("hash", args.file_hash)
    print(f"Purged {count} rows for hash {args.file_hash}")
    if args.exclude:
        print("Excluded it from future imports (grafit exclude --remove to undo)")


def cmd_exclude(args):
    db_path = Path(args.db_path)
    _require_existing_db(db_path)
    entries = [("hash", h) for h in args.file_hash] + [("path", g) for g in args.path]
    if args.list == bool(entries):
        print("Give --list, or at least one --file-hash/--path", file=sys.stderr)
        sys.exit(2)
    with write_lock(db_path), Database(db_path) as db:
        if not db.table_columns("_import_log"):
            print(f"Not a grafit database: {db_path}", file=sys.stderr)
            sys.exit(1)
        db.init_schema()
        if args.list:
            for kind, pattern, added_at in db.exclusions():
                print(f"  {kind:<4}  {added_at}  {pattern}")
            return
        for kind, pattern in entries:
            changed = db.include(kind, pattern) if args.remove else db.exclude(kind, pattern)
            verb = "Removed" if args.remove else "Excluded"
            print(f"{verb} {kind} {pattern}" + ("" if changed else " (no change)"))
            if kind == "path" and not args.remove:
                matching = db.imports_matching(pattern)
                if matching:
                    print(
                        f"  {len(matching)} imported file(s) already match; their rows stay"
                        " until purged (grafit purge --file-hash)"
                    )


def _utc(ts):
    return "-" if ts is None else datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M")


def cmd_archived(args):
    db_path = Path(args.db_path)
    _require_existing_db(db_path)
    with Database(db_path) as db:
        archived = [
            a
            for a in db.archived_imports()
            if args.path is None or fnmatchcase(a["path"], args.path)
        ]
    if not archived:
        print("No archived versions.")
        return
    print(
        f"  {'id':>6}  {'status':<8}  {'imported':<19}  {'ends':<16}  {'rows':>8}  {'live':>6}  path"
    )
    for a in archived:
        live = ",".join(str(i) for i in a["live"]) or "-"
        print(
            f"  {a['id']:>6}  {a['status']:<8}  {a['imported_at']:<19}  {_utc(a['latest']):<16}"
            f"  {a['rows']:>8}  {live:>6}  {a['path']}"
        )


def cmd_restore(args):
    db_path = Path(args.db_path)
    _require_existing_db(db_path)
    with write_lock(db_path), Database(db_path) as db:
        try:
            restored, displaced, archived = db.restore_import(args.import_id)
        except RestoreError as e:
            print(f"Cannot restore: {e}", file=sys.stderr)
            sys.exit(1)
    print(f"Restored import {args.import_id}: {restored} row(s) live again")
    if displaced:
        print(f"Archived import(s) {', '.join(map(str, displaced))} it replaces: {archived} row(s)")


def cmd_backfill_weather(args):
    db_path = Path(args.db_path)
    with write_lock(db_path), Database(db_path) as db:
        db.init_schema()
        weather.backfill(db, force=args.force, limit=args.weather_limit)


def cmd_demo_data(args):
    from grafit.demo.generate import generate

    dest = Path(args.dest)
    if dest.exists() and any(dest.iterdir()) and not args.force:
        print(f"Destination is not empty: {dest} (use --force to write anyway)", file=sys.stderr)
        sys.exit(1)

    end_date = date.fromisoformat(args.end_date) if args.end_date else None
    paths = generate(dest, days=args.days, end_date=end_date, seed=args.seed)
    print(f"Wrote {len(paths)} synthetic FIT files to {dest}")


def cmd_demo_weather(args):
    from grafit.demo import weather as demo_weather

    db_path = Path(args.db_path)
    with write_lock(db_path), Database(db_path) as db:
        db.init_schema()
        demo_weather.fill(db, force=args.force)


def cmd_provisioning_install(args):
    dest = Path(args.dest)
    if dest.exists() and not args.force:
        print(f"Destination exists: {dest} (use --force to overwrite)", file=sys.stderr)
        sys.exit(1)

    source = resources.files("grafit") / "provisioning"
    with resources.as_file(source) as src_path:
        if dest.exists():
            for child in dest.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            shutil.copytree(src_path, dest, dirs_exist_ok=True)
        else:
            shutil.copytree(src_path, dest)

    version = escape(package_version("grafit"))
    for path in (dest / "dashboards").glob("*.json"):
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        for panel in dashboard["panels"]:
            options = panel.get("options", {})
            if options.get("html") == "<header data-grafit></header>":
                title = escape(dashboard["title"])
                options["useGrafanaScrollbar"] = False
                options["add100Percentage"] = False
                options["css"] = (
                    "header { display: flex; width: 100%; align-items: center; gap: 6px; "
                    "font-size: 11px; line-height: 1; white-space: nowrap; }\n"
                    "small { margin-inline-start: auto; font-size: 10px; }\n"
                    "a { color: inherit; text-decoration: underline; opacity: .8; }\n"
                    "a:hover, a:focus-visible { opacity: 1; }"
                )
                options["html"] = (
                    f'<header>{title} <small><a href="https://github.com/nbr23/grafit" '
                    'target="_blank" rel="noopener noreferrer" title="View GraFIT on GitHub">'
                    f'GraFIT v{version}</a> · <a href="https://nbr23.com" '
                    'target="_blank" rel="noopener noreferrer">nbr23</a></small></header>'
                )
                path.write_text(
                    json.dumps(dashboard, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                break

    print(f"Provisioning files installed to {dest}")


def _add_weather_limit(parser):
    parser.add_argument(
        "--weather-limit",
        type=int,
        default=weather.MAX_SESSIONS_PER_RUN,
        metavar="N",
        help=f"Request weather for at most N sessions per run"
        f" (default {weather.MAX_SESSIONS_PER_RUN}, 0 for no cap)",
    )


def main():
    ver = package_version("grafit")
    print(f"grafit v{ver}", file=sys.stderr)

    parser = argparse.ArgumentParser(prog="grafit", description="Garmin FIT to SQLite loader")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"grafit v{ver}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_schema = sub.add_parser("generate-schema", help="Generate DDL SQL from FIT profile")
    p_schema.add_argument("output", help="Output SQL file path")
    p_schema.set_defaults(func=cmd_generate_schema)

    p_init = sub.add_parser("init", help="Create and initialize database")
    p_init.add_argument("db_path", help="SQLite database path")
    p_init.set_defaults(func=cmd_init)

    p_import = sub.add_parser("import", help="Import FIT files into database")
    p_import.add_argument("path", help="FIT file or directory")
    p_import.add_argument("db_path", help="SQLite database path")
    reimport = p_import.add_mutually_exclusive_group()
    reimport.add_argument("--force", action="store_true", help="Reimport existing files")
    reimport.add_argument(
        "--reimport-stale",
        action="store_true",
        help="Reimport only the files that would change under this grafit and FIT profile",
    )
    p_import.add_argument(
        "--no-recursive", action="store_true", help="Don't recurse into subdirectories"
    )
    p_import.add_argument(
        "--fetch-weather",
        action="store_true",
        help="After importing, fetch historical weather (Open-Meteo) for sessions missing it",
    )
    _add_weather_limit(p_import)
    p_import.set_defaults(func=cmd_import)

    p_stats = sub.add_parser("stats", help="Show row counts per table")
    p_stats.add_argument("db_path", help="SQLite database path")
    p_stats.set_defaults(func=cmd_stats)

    p_purge = sub.add_parser("purge", help="Remove all data for a file")
    p_purge.add_argument("db_path", help="SQLite database path")
    p_purge.add_argument("--file-hash", required=True, help="SHA-256 hash of file to purge")
    p_purge.add_argument(
        "--exclude", action="store_true", help="Also keep the file from being imported again"
    )
    p_purge.set_defaults(func=cmd_purge)

    p_exclude = sub.add_parser(
        "exclude", help="Keep files from being imported, by hash or by path glob"
    )
    p_exclude.add_argument("db_path", help="SQLite database path")
    p_exclude.add_argument(
        "--file-hash", action="append", default=[], help="SHA-256 hash of a file (repeatable)"
    )
    p_exclude.add_argument(
        "--path",
        action="append",
        default=[],
        help="Glob over the path below the import root, e.g. 'Monitor/*' (repeatable)",
    )
    p_exclude.add_argument("--remove", action="store_true", help="Remove the given exclusions")
    p_exclude.add_argument("--list", action="store_true", help="List exclusions")
    p_exclude.set_defaults(func=cmd_exclude)

    p_archived = sub.add_parser(
        "archived", help="List file versions kept in the _superseded_* archive"
    )
    p_archived.add_argument("db_path", help="SQLite database path")
    p_archived.add_argument("--path", help="Only versions whose path matches this glob")
    p_archived.set_defaults(func=cmd_archived)

    p_restore = sub.add_parser(
        "restore",
        help="Make an archived file version live again, archiving the one it replaces",
    )
    p_restore.add_argument("db_path", help="SQLite database path")
    p_restore.add_argument("import_id", type=int, help="Archived import id (see grafit archived)")
    p_restore.set_defaults(func=cmd_restore)

    p_weather = sub.add_parser(
        "backfill-weather",
        help="Fetch historical weather for sessions that don't have it yet",
    )
    p_weather.add_argument("db_path", help="SQLite database path")
    p_weather.add_argument(
        "--force",
        action="store_true",
        help="Re-fetch weather even for sessions that already have it",
    )
    _add_weather_limit(p_weather)
    p_weather.set_defaults(func=cmd_backfill_weather)

    p_demo = sub.add_parser(
        "demo-data", help="Generate a synthetic Garmin FIT tree for demos and screenshots"
    )
    p_demo.add_argument("dest", help="Directory to write the FIT files to")
    p_demo.add_argument("--days", type=int, default=365, help="Days of history (default 365)")
    p_demo.add_argument("--end-date", help="Last day to generate, YYYY-MM-DD (default yesterday)")
    p_demo.add_argument("--seed", type=int, default=20260101, help="Random seed")
    p_demo.add_argument("--force", action="store_true", help="Write into a non-empty directory")
    p_demo.set_defaults(func=cmd_demo_data)

    p_demo_weather = sub.add_parser(
        "demo-weather",
        help="Fill weather_hourly with modelled Los Angeles weather (no network) for demo data",
    )
    p_demo_weather.add_argument("db_path", help="SQLite database path")
    p_demo_weather.add_argument(
        "--force", action="store_true", help="Replace weather for sessions that already have it"
    )
    p_demo_weather.set_defaults(func=cmd_demo_weather)

    p_prov = sub.add_parser(
        "install-provisioning", help="Install bundled Grafana provisioning files"
    )
    p_prov.add_argument("dest", help="Destination directory (e.g. /etc/grafana/provisioning)")
    p_prov.add_argument("--force", action="store_true", help="Overwrite destination if it exists")
    p_prov.set_defaults(func=cmd_provisioning_install)

    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")

    try:
        args.func(args)
    except NewerSchemaError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
