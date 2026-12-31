"""Download nflverse files into data/ and load them into the "raw" schema in DuckDB."""

import argparse
import csv
import sys
import urllib.error
import urllib.request
from pathlib import Path

import duckdb

PROJECT = Path(__file__).parent
DATA = PROJECT / "data"
DATABASE = PROJECT / "fantasy.duckdb"
BASE_URL = "https://github.com/nflverse/nflverse-data/releases/download/"

YEARS = range(2021, 2027)
CURRENT_YEAR = 2026

# raw table name -> the files that go into it
TABLES = {
    "player_stats": [f"stats_player/stats_player_week_{year}.csv" for year in YEARS],
    "weekly_rosters": [f"weekly_rosters/roster_weekly_{year}.csv" for year in YEARS],
    "snap_counts": [f"snap_counts/snap_counts_{year}.csv" for year in YEARS],
    "depth_charts": [f"depth_charts/depth_charts_{CURRENT_YEAR}.csv"],
    "games": ["schedules/games.csv"],
}


def changes_during_season(remote_path):
    return str(CURRENT_YEAR) in remote_path or remote_path.endswith("games.csv")


def download(remote_path, refresh):
    """Return the cached file, downloading it if needed. Raise OSError on failure."""
    path = DATA / Path(remote_path).name
    if path.exists() and not (refresh and changes_during_season(remote_path)):
        print(f"  cached      {path.name}")
        return path

    # Download to a temporary name so a failed download never replaces a good file.
    partial = path.with_name(path.name + ".part")
    try:
        with urllib.request.urlopen(BASE_URL + remote_path, timeout=120) as response:
            with open(partial, "wb") as file:
                while chunk := response.read(1024 * 1024):
                    file.write(chunk)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    print(f"  downloaded  {path.name} ({path.stat().st_size / 1_000_000:.1f} MB)")
    return path


def read_columns(path):
    with open(path, encoding="utf-8-sig", newline="") as file:
        return next(csv.reader(file), [])


def compare_columns(paths):
    """Describe every file whose columns differ from the newest file in its group."""
    newest = paths[-1]
    expected = read_columns(newest)
    problems = []
    for path in paths[:-1]:
        columns = read_columns(path)
        missing = [name for name in expected if name not in columns]
        extra = [name for name in columns if name not in expected]
        if missing:
            problems.append(f"{path.name} lacks columns found in {newest.name}: {', '.join(missing)}")
        if extra:
            problems.append(f"{path.name} has columns not in {newest.name}: {', '.join(extra)}")
    return problems


def load_table(connection, table, paths):
    """Replace one raw table. Every column stays text; dbt staging sets the types."""
    connection.execute(
        f"""
        create or replace table raw.{table} as
        select * from read_csv(
            ?, header = true, all_varchar = true, union_by_name = true,
            filename = 'source_file', nullstr = ['', 'NA']
        )
        """,
        [[str(path) for path in paths]],
    )
    return connection.execute(f"select count(*) from raw.{table}").fetchone()[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--refresh-2026",
        action="store_true",
        help="download the 2026 files and games.csv again, even if cached",
    )
    args = parser.parse_args()

    DATA.mkdir(exist_ok=True)
    problems = []
    failed = False

    with duckdb.connect(str(DATABASE)) as connection:
        connection.execute("create schema if not exists raw")
        for table, remote_paths in TABLES.items():
            print(f"\n{table}")
            paths = []
            for remote_path in remote_paths:
                try:
                    paths.append(download(remote_path, args.refresh_2026))
                except urllib.error.HTTPError as error:
                    failed = True
                    reason = "missing" if error.code == 404 else f"HTTP error {error.code}"
                    problems.append(f"{remote_path}: {reason}")
                except OSError as error:
                    failed = True
                    problems.append(f"{remote_path}: could not download ({error})")

            if len(paths) < len(remote_paths):
                problems.append(f"raw.{table} was not updated because a file is unavailable")
                continue

            problems.extend(compare_columns(paths))
            rows = load_table(connection, table, paths)
            print(f"  loaded      raw.{table}: {rows:,} rows")

    print("\nProblems found:" if problems else "\nNo missing files or column differences.")
    for problem in problems:
        print(f"  - {problem}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
