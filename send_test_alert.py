"""Send a fake alert to the server on this computer. The server must be running.

This makes two small Claude calls and sends a real message to your phone. To check only the
connection, without Claude, add: test_cases/ff_test.json
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime

from main import load_alert
from notify import NotifyError
from server import HOST, PORT, TEST_TITLE, get_secret


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alert_file", nargs="?", default="test_cases/montgomery_alert.json")
    args = parser.parse_args()
    try:
        alert = load_alert(args.alert_file)
        if alert["title"] == TEST_TITLE:
            alert["received"] = datetime.now().astimezone().isoformat(timespec="seconds")
        request = urllib.request.Request(
            f"http://{HOST}:{PORT}/alert",
            data=json.dumps(alert).encode(),
            headers={"Content-Type": "application/json", "X-Alert-Secret": get_secret()},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            status = json.loads(response.read())["status"]
    except (ValueError, NotifyError) as error:
        sys.exit(f"Error: {error}")
    except urllib.error.HTTPError as error:
        sys.exit(f"The server refused the alert: HTTP {error.code}")
    except OSError:
        sys.exit("Could not reach the server. Is it running?")
    if status == "duplicate":
        print("Ignored: the same alert was sent in the last 30 minutes.")
    elif alert["title"] == TEST_TITLE:
        print("Accepted. Your phone should show \"Connection works\" in a few seconds.")
    else:
        print("Accepted. If there is a move worth making, your phone should buzz within a minute.")


if __name__ == "__main__":
    main()
