"""Check the server on a spare port, without calling Claude or ntfy.sh."""

import contextlib
import io
import json
import logging
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import duckdb
import uvicorn

import main
import notify
from alerts_log import save_run
from message import MessageError, write_message
from server import AlertWorker, content_id, create_app, open_socket
from test_message import facts

SECRET = "a-made-up-secret-for-tests"
TOPIC = "a-made-up-topic-for-tests"
ALERT = json.loads(
    (Path(__file__).parent / "test_cases" / "montgomery_alert.json").read_text("utf-8")
)
CHAT = {**ALERT, "body": "Reminder: league dues are due Friday"}


def no_claude(*_):
    raise MessageError("Claude is switched off in tests")


class ServerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.database, self.inbox = self.folder / "log.duckdb", self.folder / "inbox"
        self.snapshots = self.folder / "snapshots"
        self.snapshots.mkdir()

        self.sent, self.failures = [], []
        news = facts(player_name="David Montgomery")
        chat = facts(is_player_news=False, player_name=None, event_type=None, certainty=None)
        patches = [
            patch.object(main, "extract_facts", lambda alert: chat if alert == CHAT else news),
            patch.object(main, "write_message", lambda *args: write_message(*args, ask=no_claude)),
            # Whatever your roster is today, the Montgomery alert should notify.
            patch.object(main, "load_notify_on", lambda: ["YES", "MAYBE", "NO"]),
            patch.object(notify.urllib.request, "urlopen", self.fake_ntfy),
            patch.object(notify, "RETRY_SECONDS", 0),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        printed = contextlib.redirect_stdout(io.StringIO())
        printed.__enter__()
        self.addCleanup(printed.__exit__, None, None, None)

    def fake_ntfy(self, request, timeout):
        # The tests' own requests go to the server for real.
        if "ntfy.sh" not in request.full_url:
            return REAL_URLOPEN(request, timeout=timeout)
        self.sent.append(json.loads(request.data))
        if self.failures:
            raise self.failures.pop(0)
        return contextlib.nullcontext()

    def start(self, process=main.process_alert):
        self.worker = AlertWorker(
            process, lambda message: notify.send_message(message, TOPIC), self.database, self.inbox
        )
        listener = open_socket(0)
        self.port = listener.getsockname()[1]
        app = create_app(SECRET, self.worker, self.snapshots)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.01)

        def stop():
            self.worker.waiting.join()
            server.should_exit = True
            thread.join()

        self.addCleanup(stop)

    def request(self, path, data=None, secret=None):
        headers = {"X-Alert-Secret": secret} if secret else {}
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, headers)
        try:
            with REAL_URLOPEN(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def send(self, alert):
        return self.request("/alert", alert, SECRET)

    def logged(self):
        """Wait for the server to finish, then return the lines in alerts_log."""
        self.worker.waiting.join()
        if not self.database.exists():
            return []
        with duckdb.connect(str(self.database)) as connection:
            return connection.execute(
                "select status, notified, delivery, path from alerts_log order by arrived_at"
            ).fetchall()

    def test_missing_or_wrong_secret_is_rejected(self):
        self.start()
        for secret in (None, "wrong", SECRET + "x"):
            self.assertEqual(self.request("/alert", ALERT, secret)[0], 401)
        # The secret is checked before the alert itself.
        self.assertEqual(self.request("/alert", b"not json", "wrong")[0], 401)
        self.assertEqual((self.logged(), self.sent, list(self.inbox.iterdir())), ([], [], []))

    def test_montgomery_alert_sends_one_message(self):
        self.start()
        self.assertEqual(self.send(ALERT), (202, {"status": "accepted"}))
        self.assertEqual(self.logged(), [("done", True, "sent", "template")])
        [message] = self.sent
        self.assertEqual(message.keys(), {"topic", "title", "message"})
        self.assertEqual(message["topic"], TOPIC)
        self.assertRegex(message["title"], "^(YES|MAYBE|NO): ")
        news = " ".join(ALERT["body"].split())
        self.assertTrue(message["message"].startswith(f"News: {news}\n\n"))
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_duplicate_is_ignored(self):
        self.start()
        self.send(ALERT)
        later = {**ALERT, "received": "2026-12-09T12:05:00-05:00"}
        self.assertEqual(self.send(later), (202, {"status": "duplicate"}))
        self.assertEqual([row[0] for row in self.logged()], ["done", "duplicate"])
        self.assertEqual(len(self.sent), 1)

    def test_non_news_is_logged_without_a_message(self):
        self.start()
        self.assertEqual(self.send(CHAT)[0], 202)
        self.assertEqual(self.logged(), [("not news", False, None, None)])
        self.assertEqual(self.sent, [])

    def test_connection_test_skips_every_step(self):
        def fail(alert):
            raise AssertionError("A test alert was analyzed")

        self.start(fail)
        test = {**ALERT, "title": "FF TEST"}
        self.assertEqual(self.request("/alert", test, "wrong")[0], 401)
        # Unlike real alerts, a test can be repeated.
        for _ in range(2):
            self.assertEqual(self.send(test), (202, {"status": "accepted"}))
        self.assertEqual(self.logged(), [("test", True, "sent", None)] * 2)
        self.assertEqual([message["title"] for message in self.sent], ["Connection works"] * 2)
        self.assertNotIn("News: ", self.sent[0]["message"])
        self.assertRegex(self.sent[0]["message"], r"received Dec 09, 2026 at \d\d:00:00")

    def test_missing_received_time_is_filled_in(self):
        handled = []
        self.start(lambda alert: handled.append(alert) or {"status": "not news"})
        alert = {field: ALERT[field] for field in ("title", "subtitle", "body")}
        before = datetime.now(UTC).replace(microsecond=0)
        self.assertEqual(self.send(alert), (202, {"status": "accepted"}))
        self.assertEqual([row[0] for row in self.logged()], ["not news"])
        received = datetime.fromisoformat(handled[0]["received"])
        self.assertTrue(before <= received <= datetime.now(UTC))
        self.assertEqual(handled[0], {**alert, "received": handled[0]["received"]})

    def test_only_the_exact_title_is_a_test(self):
        self.start(lambda alert: {"status": "not news"})
        for title in ("ff test", "FF TEST 2", " FF TEST"):
            self.send({**ALERT, "title": title})
        self.assertEqual([row[0] for row in self.logged()], ["not news"] * 3)
        self.assertEqual(self.sent, [])

    def test_answer_does_not_wait_for_the_result(self):
        release = threading.Event()
        self.start(lambda alert: release.wait(10) and {"status": "not news"})
        started = time.monotonic()
        self.assertEqual(self.send(ALERT)[0], 202)
        self.assertEqual(self.send(ALERT)[1], {"status": "duplicate"})
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.request("/health")[0], 200)
        release.set()

    def test_failed_delivery_is_tried_twice_and_can_be_resent(self):
        self.start()
        self.failures = [urllib.error.URLError("down"), urllib.error.URLError("down")]
        self.send(ALERT)
        [row] = self.logged()
        self.assertEqual(row[:3], ("not delivered", False, "failed twice: URLError, then URLError"))
        self.failures = [urllib.error.URLError("down")]
        self.assertEqual(self.send(ALERT)[1], {"status": "accepted"})
        self.assertEqual(self.logged()[1][:3], ("done", True, "sent on the second try, after URLError"))
        self.assertEqual(len(self.sent), 4)

    def test_crash_is_logged_and_the_server_carries_on(self):
        def crash(alert):
            raise RuntimeError("made-up crash")

        self.start(crash)
        self.send(ALERT)
        self.assertEqual(self.send(CHAT)[0], 202)
        self.assertEqual([row[0] for row in self.logged()], ["failed", "failed"])

    def test_bad_alerts_are_refused(self):
        self.start()
        bad = [
            b"not json", [], {}, {**ALERT, "body": " "}, {**ALERT, "title": 5},
            {**ALERT, "received": "yesterday"}, {**ALERT, "received": "2026-12-09T12:00:00"},
            {**ALERT, "received": ""}, {**ALERT, "received": None},
            # An iPhone Shortcut can turn one time into two.
            {**ALERT, "received": "12/30/26, 12:00\u202fPM\n12/30/26, 4:00\u202fPM"},
        ]  # fmt: skip
        self.assertEqual([self.send(alert)[0] for alert in bad], [422] * len(bad))
        self.assertEqual(self.send({**ALERT, "body": "x" * 30_000})[0], 413)
        self.assertEqual(self.logged(), [])

    def test_restart_remembers_duplicates_and_unfinished_alerts(self):
        now = datetime.now(UTC)
        old = {**ALERT, "body": "An older alert"}
        for alert, minutes in ((ALERT, 10), (old, 40)):
            arrived = now - timedelta(minutes=minutes)
            save_run(alert, status="done", content_id=content_id(alert), arrived=arrived,
                     database=self.database)  # fmt: skip
        self.inbox.mkdir()
        cut_off = {"alert": CHAT, "content_id": content_id(CHAT), "arrived": now.isoformat()}
        (self.inbox / "cut_off.json").write_text(json.dumps(cut_off), "utf-8")
        self.start(lambda alert: {"status": "not news"})
        self.assertEqual(self.send(ALERT)[1], {"status": "duplicate"})
        self.assertEqual(self.send(old)[1], {"status": "accepted"})
        self.assertEqual(self.send(CHAT)[1], {"status": "accepted"})
        self.assertIn("interrupted", [row[0] for row in self.logged()])

    def test_health(self):
        self.start()
        empty = {"status": "ok", "latest_snapshot": None, "snapshot_older_than_24_hours": True}
        self.assertEqual(self.request("/health"), (200, empty))
        now = datetime.now(UTC).replace(microsecond=0)
        for hours, too_old in ((30, True), (2, False)):
            fetched = now - timedelta(hours=hours)
            (self.snapshots / f"{fetched:%Y-%m-%dT%H%M%SZ}.json").touch()
            reply = self.request("/health")[1]
            self.assertEqual(reply["latest_snapshot"], fetched.isoformat())
            self.assertEqual(reply["snapshot_older_than_24_hours"], too_old)


REAL_URLOPEN = urllib.request.urlopen


if __name__ == "__main__":
    unittest.main()
