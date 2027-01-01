"""Receive alerts at http://127.0.0.1:8000/alert and send the results to your phone.

Run it with: .venv\\Scripts\\python.exe server.py
Only programs on this computer can reach it. Its log is logs/server.log.
"""

import hashlib
import hmac
import json
import logging
import os
import queue
import socket
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from alerts_log import LogError, recent_alerts, save_run
from candidates import DATABASE, CandidateError, parse_received
from fetch_fantasypros import SNAPSHOTS
from main import REQUIRED_FIELDS, process_alert
from message import add_news
from notify import NotifyError, get_topic, send_message
from recommend import SETTINGS

FOLDER = Path(__file__).parent
INBOX = FOLDER / "data" / "alerts_inbox"
LOG_FILE = FOLDER / "logs" / "server.log"
HOST, PORT = "127.0.0.1", 8000
DUPLICATE_WINDOW = timedelta(minutes=30)
SNAPSHOT_MAX_AGE = timedelta(hours=24)
MAX_BYTES = 20_000
# An alert with exactly this title only checks the connection.
TEST_TITLE = "FF TEST"
MIN_SECRET_LENGTH = 20
# The first alert with one of these results wasn't dealt with, so it can be sent again.
RETRY_ALLOWED = {"failed", "interrupted", "not delivered"}

log = logging.getLogger("alert_server")


def content_id(alert):
    """Identify an alert by its title and body only."""
    return hashlib.sha256(json.dumps([alert["title"], alert["body"]]).encode()).hexdigest()


def connection_test(alert):
    """Return the result for a test alert, without running any of the steps."""
    received = parse_received(alert["received"]).astimezone()
    return {
        "message": {
            "title": "Connection works",
            "body": f"Test alert received {received:%b %d, %Y at %I:%M:%S %p}.",
            "detail": "The server logged it as a test and didn't analyze it.",
        },
        "notified": True,
        "status": "test",
    }


class AlertWorker:
    """Handle alerts one at a time, because DuckDB can't read and save at the same moment.

    Each alert waits in the inbox folder, as a file, until its line in alerts_log is saved.
    That way a crash or a busy database never loses the record.
    """

    def __init__(self, process, send, database=DATABASE, inbox=INBOX):
        self.process, self.send = process, send
        self.database, self.inbox = database, inbox
        self.waiting = queue.Queue()
        self.lock = threading.Lock()
        self.seen = {}

    def start(self):
        self.inbox.mkdir(parents=True, exist_ok=True)
        # Anything unfinished was cut off when the server last stopped.
        for path in self.inbox.glob("*.json"):
            entry = json.loads(path.read_text(encoding="utf-8"))
            if "outcome" not in entry:
                entry["outcome"] = {"status": "interrupted", "note": "The server stopped first"}
                self.write(path, entry)
        self.save_finished()
        now = datetime.now(UTC)
        try:
            for key, arrived, status in recent_alerts(now - DUPLICATE_WINDOW, self.database):
                if status not in RETRY_ALLOWED:
                    self.seen[key] = arrived
        except LogError as error:
            log.warning("Could not check for earlier duplicates. %s", error)
        threading.Thread(target=self.run, daemon=True).start()

    @staticmethod
    def write(path, entry):
        partial = path.with_suffix(".part")
        partial.write_text(json.dumps(entry), encoding="utf-8")
        partial.replace(path)

    def receive(self, alert):
        """Put the alert in line and return "accepted" or "duplicate"."""
        now, key = datetime.now(UTC), content_id(alert)
        entry = {"alert": alert, "content_id": key, "arrived": now.isoformat()}
        path = self.inbox / f"{now:%Y%m%dT%H%M%S%f}_{uuid.uuid4().hex[:8]}.json"
        with self.lock:
            self.seen = {k: time for k, time in self.seen.items() if now - time < DUPLICATE_WINDOW}
            # Tests can be repeated as often as you like.
            duplicate = key in self.seen and alert["title"] != TEST_TITLE
            if duplicate:
                entry["outcome"] = {"status": "duplicate", "note": "Same alert within 30 minutes"}
            self.write(path, entry)
            if not duplicate:
                self.seen[key] = now
        self.waiting.put((path, entry))
        return "duplicate" if duplicate else "accepted"

    def run(self):
        while True:
            path, entry = self.waiting.get()
            try:
                if "outcome" not in entry:
                    entry["outcome"] = self.handle(entry)
                    self.write(path, entry)
                log.info("Alert %s: %s", path.stem, self.describe(entry["outcome"]))
                self.save_finished()
            except Exception as error:
                log.error("Alert %s: could not be saved (%s)", path.stem, type(error).__name__)
            finally:
                self.waiting.task_done()

    @staticmethod
    def describe(outcome):
        parts = [outcome["status"], outcome.get("delivery"), outcome.get("note")]
        return "; ".join(part for part in parts if part)

    def handle(self, entry):
        """Run every step and send the message. Return what to save in alerts_log."""
        try:
            alert = entry["alert"]
            is_test = alert["title"] == TEST_TITLE
            outcome = connection_test(alert) if is_test else self.process(alert)
            wanted, outcome["notified"] = outcome.get("notified"), False
            if wanted:
                message = outcome["message"] if is_test else add_news(outcome["message"], alert)
                outcome["notified"], outcome["delivery"] = self.send(message)
                if not outcome["notified"]:
                    outcome["status"] = "not delivered"
        except Exception as error:
            # One bad alert must never stop the server.
            log.error("Unexpected problem", exc_info=True)
            outcome = {"status": "failed", "note": f"Unexpected problem: {type(error).__name__}"}
        if outcome["status"] in RETRY_ALLOWED:
            with self.lock:
                self.seen.pop(entry["content_id"], None)
        return outcome

    def save_finished(self):
        """Move finished alerts from the inbox to alerts_log. Any that fail are tried next time."""
        for path in sorted(self.inbox.glob("*.json")):
            entry = json.loads(path.read_text(encoding="utf-8"))
            if "outcome" not in entry:
                continue
            arrived = datetime.fromisoformat(entry["arrived"])
            for attempt in range(3):
                try:
                    save_run(
                        entry["alert"],
                        **entry["outcome"],
                        content_id=entry["content_id"],
                        arrived=arrived,
                        database=self.database,
                    )
                    path.unlink()
                    break
                except LogError as error:
                    problem = error
                    time.sleep(attempt)
            else:
                log.warning("Not in alerts_log yet, so it's kept in the inbox. %s", problem)
                return


def read_alert(body):
    """Return the alert's four fields, or raise ValueError saying what is wrong.

    An alert without a received time gets the current time, because the phone sends each alert
    as it arrives.
    """
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError("The request must be JSON")
    if not isinstance(data, dict):
        raise ValueError("The alert must be a JSON object")
    data.setdefault("received", datetime.now().astimezone().isoformat(timespec="seconds"))
    for field in REQUIRED_FIELDS:
        if not isinstance(data.get(field), str):
            raise ValueError(f"{field} must be text")
    if not data["body"].strip():
        raise ValueError("body is empty")
    try:
        parse_received(data["received"])
    except CandidateError as error:
        raise ValueError(str(error))
    return {field: data[field] for field in REQUIRED_FIELDS}


def latest_snapshot(folder=SNAPSHOTS):
    """Return when the newest FantasyPros snapshot was fetched, or None."""
    times = []
    for path in folder.glob("*.json"):
        try:
            times.append(datetime.strptime(path.stem, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=UTC))
        except ValueError:
            continue
    return max(times, default=None)


def create_app(secret, worker, snapshots=SNAPSHOTS):
    @asynccontextmanager
    async def lifespan(app):
        worker.start()
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/alert")
    async def receive_alert(request: Request):
        # Check the secret before reading anything else.
        given = request.headers.get("X-Alert-Secret", "")
        if not hmac.compare_digest(given.encode(), secret.encode()):
            log.warning("Rejected a request with a missing or wrong secret")
            # Let the sender finish, or it may lose the connection before it sees the answer.
            size = 0
            async for part in request.stream():
                size += len(part)
                if size > MAX_BYTES:
                    break
            return JSONResponse({"error": "missing or wrong secret"}, 401)
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > MAX_BYTES:
                return JSONResponse({"error": "the alert is too long"}, 413)
        try:
            alert = read_alert(body)
        except ValueError as error:
            log.warning("Refused an alert: %s", error)
            return JSONResponse({"error": str(error)}, 422)
        return JSONResponse({"status": worker.receive(alert)}, 202)

    @app.get("/health")
    def health():
        fetched = latest_snapshot(snapshots)
        return {
            "status": "ok",
            "latest_snapshot": fetched and fetched.isoformat(),
            "snapshot_older_than_24_hours": (
                fetched is None or datetime.now(UTC) - fetched > SNAPSHOT_MAX_AGE
            ),
        }

    return app


def get_secret():
    """Return the secret alerts must include. Never print or log it."""
    load_dotenv(FOLDER / ".env")
    secret = os.environ.get("ALERT_SECRET", "").strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise NotifyError(f"ALERT_SECRET in .env must have at least {MIN_SECRET_LENGTH} characters")
    return secret


def open_socket(port=PORT):
    """Claim the port first, so a second copy of the server can't touch the first one's alerts."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    listener.bind((HOST, port))
    return listener


def set_up_logging():
    LOG_FILE.parent.mkdir(exist_ok=True)
    handlers = [RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    # There is no window to print to when Task Scheduler starts the server.
    if sys.stderr:
        handlers.append(logging.StreamHandler())
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=logging.INFO, handlers=handlers, format="%(asctime)s %(levelname)s %(message)s"
    )


def main():
    set_up_logging()
    try:
        secret, topic = get_secret(), get_topic()
        if not SETTINGS.exists():
            raise NotifyError(f"{SETTINGS.name} is missing. Run main.py once to create it")
        listener = open_socket()
    except NotifyError as error:
        log.error("Not started. %s", error)
        sys.exit(1)
    except OSError:
        log.error("Not started. Port %s is in use, so the server may already be running", PORT)
        sys.exit(1)
    worker = AlertWorker(process_alert, lambda message: send_message(message, topic))
    config = uvicorn.Config(create_app(secret, worker), log_config=None, access_log=False)
    log.info("Listening on http://%s:%s", HOST, PORT)
    try:
        uvicorn.Server(config).run(sockets=[listener])
    except KeyboardInterrupt:
        # Ctrl+C is the normal way to stop it.
        pass
    log.info("Stopped")


if __name__ == "__main__":
    main()
