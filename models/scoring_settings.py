# One row per league with its scoring settings: the default in config.toml, plus every
# enabled file in leagues/, which starts from the default and changes what it lists.
import tomllib
from pathlib import Path

# Standard full-PPR scoring. It is only used to check our formulas against nflverse.
REFERENCE_LEAGUE = "nflverse_ppr"
REFERENCE = {
    "reception": 1.0,
    "passing_yards_per_point": 25,
    "passing_td": 4,
    "interception": -2,
    "rushing_yards_per_point": 10,
    "rushing_td": 6,
    "receiving_yards_per_point": 10,
    "receiving_td": 6,
    "fumble_lost": -2,
    "two_point_conversion": 2,
    # nflverse leaves fumble recovery touchdowns out of its PPR points.
    "fumble_recovery_td": 0,
    "return_td": 6,
}


def read_toml(path):
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"Could not read {path}: {error}")


def check_scoring(path, scoring):
    for name, value in scoring.items():
        if name not in REFERENCE:
            raise ValueError(f"{path}: unknown scoring setting '{name}'. Use: {', '.join(REFERENCE)}")
        if type(value) not in (int, float):
            raise ValueError(f"{path}: '{name}' must be a number, not {value!r}")
        if name.endswith("_per_point") and value <= 0:
            raise ValueError(f"{path}: '{name}' must be more than 0")


def load_leagues(project):
    """Return (league, name, is_reference, settings) for every league in use."""
    config = project / "config.toml"
    default = read_toml(config).get("scoring", {})
    check_scoring(config, default)
    missing = [name for name in REFERENCE if name not in default]
    if missing:
        raise ValueError(f"{config}: [scoring] is missing {', '.join(missing)}")

    leagues = [
        ("default", "Default league", False, default),
        (REFERENCE_LEAGUE, "nflverse PPR check", True, REFERENCE),
    ]
    for path in sorted((project / "leagues").glob("*.toml")):
        contents = read_toml(path)
        if path.stem in ("default", REFERENCE_LEAGUE):
            raise ValueError(f"{path}: this file name is reserved, so choose another")
        if type(contents.get("enabled")) is not bool:
            raise ValueError(f"{path}: needs a line that says enabled = true or enabled = false")
        changes = contents.get("scoring", {})
        check_scoring(path, changes)
        if contents["enabled"]:
            name = str(contents.get("name", path.stem))
            leagues.append((path.stem, name, False, {**default, **changes}))
    return leagues


def model(dbt, session):
    dbt.config(materialized="table")
    # dbt runs from the project folder, as profiles.yml requires.
    rows = [
        (league, name, is_reference, *(float(settings[key]) for key in REFERENCE))
        for league, name, is_reference, settings in load_leagues(Path.cwd())
    ]
    columns = ", ".join(f"{key} double" for key in REFERENCE)
    session.execute(
        "create or replace temp table scoring_rows "
        f"(league varchar, league_name varchar, is_reference boolean, {columns})"
    )
    placeholders = ", ".join("?" for _ in rows[0])
    session.executemany(f"insert into scoring_rows values ({placeholders})", rows)
    return session.table("scoring_rows")
