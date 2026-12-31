"""Send a message to your phone through ntfy.sh."""

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

NTFY_URL = "https://ntfy.sh"
RETRY_SECONDS = 2


class NotifyError(Exception):
    """The settings can't be used. The message is safe to show the user."""


def get_topic():
    """Return the ntfy topic. It works like a password, so never print or log it."""
    load_dotenv(Path(__file__).with_name(".env"))
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", topic):
        raise NotifyError(
            "NTFY_TOPIC in .env must be 16 to 64 letters, numbers, dashes or underscores"
        )
    return topic


def post(payload):
    """Send one request, and return what went wrong or None."""
    request = urllib.request.Request(
        NTFY_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "alert-sender/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15):
            return None
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}"
    except OSError as error:
        # The error's own text could name the address, so give only its type.
        return type(error).__name__


def send_message(message, topic):
    """Send the message, trying twice. Return (True or False, what happened)."""
    payload = {
        "topic": topic,
        "title": message["title"],
        "message": f"{message['body']}\n\n{message['detail']}",
    }
    first = post(payload)
    if not first:
        return True, "sent"
    time.sleep(RETRY_SECONDS)
    second = post(payload)
    if not second:
        return True, f"sent on the second try, after {first}"
    return False, f"failed twice: {first}, then {second}"
