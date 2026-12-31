"""Save every run to the alerts_log table in DuckDB. Times are in UTC."""

import hashlib
import json
from datetime import UTC, datetime

import duckdb

from candidates import DATABASE, CandidateError, parse_received


class LogError(Exception):
    """The run could not be saved. The message is safe to show the user."""


def make_alert_id(alert):
    """The same alert always gets the same ID, so repeat runs can be matched up."""
    text = json.dumps([alert[key] for key in ("received", "title", "subtitle", "body")])
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def connect(database):
    """Open the database, creating the table or its newer columns if they're missing."""
    connection = duckdb.connect(str(database))
    connection.execute(
        """
        create table if not exists alerts_log (
            alert_id varchar, received_at timestamp, league varchar, news_player varchar,
            result json, message json, path varchar, notified boolean, note varchar,
            created_at timestamp
        )
        """
    )
    # Added for server.py. Runs started with main.py leave the last three empty.
    for column in ("status varchar", "delivery varchar", "content_id varchar", "arrived_at timestamp"):
        connection.execute(f"alter table alerts_log add column if not exists {column}")
    # True only for demo.py's made-up news. Older lines are empty, which means they're real.
    connection.execute("alter table alerts_log add column if not exists demo boolean")
    return connection


def to_utc(time):
    return time and time.astimezone(UTC).replace(tzinfo=None)


def describe_problem(error):
    return (
        f"Close anything else using {DATABASE.name}, such as the DuckDB UI. "
        f"({str(error).splitlines()[0]})"
    )


def save_run(
    alert, league=None, news_player=None, result=None, message=None, path=None, notified=False,
    note=None, status=None, delivery=None, content_id=None, arrived=None, demo=False,
    database=DATABASE,
):  # fmt: skip
    """Add one line. note says why the run stopped early or why the template was used."""
    try:
        received = to_utc(parse_received(alert["received"]))
    except CandidateError:
        received = None
    values = {
        "alert_id": make_alert_id(alert),
        "received_at": received,
        "league": league,
        "news_player": news_player,
        "result": json.dumps(result) if result else None,
        "message": json.dumps(message) if message else None,
        "path": path,
        "notified": notified,
        "note": note,
        "created_at": to_utc(datetime.now(UTC)),
        "status": status,
        "delivery": delivery,
        "content_id": content_id,
        "arrived_at": to_utc(arrived),
        "demo": demo,
    }
    try:
        with connect(database) as connection:
            connection.execute(
                f"insert into alerts_log ({', '.join(values)})"
                f" values ({', '.join('?' * len(values))})",
                list(values.values()),
            )
    except duckdb.Error as error:
        raise LogError(describe_problem(error))


def recent_alerts(since, database=DATABASE):
    """Return (content_id, arrival time, status) for the server's alerts since then, oldest first."""
    try:
        with connect(database) as connection:
            rows = connection.execute(
                "select content_id, arrived_at, status from alerts_log"
                " where arrived_at >= ? and status <> 'duplicate' order by arrived_at",
                [to_utc(since)],
            ).fetchall()
    except duckdb.Error as error:
        raise LogError(describe_problem(error))
    return [(key, arrived.replace(tzinfo=UTC), status) for key, arrived, status in rows]
