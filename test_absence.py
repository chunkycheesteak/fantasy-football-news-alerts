"""Run every test alert that has expected_p_out, and compare it with the estimate.

Each alert makes one small Claude call.
"""

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from absence import AbsenceError, estimate_absence, print_absence
from candidates import CandidateError
from extract import ExtractionError, extract_facts
from main import load_alert

TEST_CASES = Path(__file__).parent / "test_cases"


def run(alert):
    """Return the absence rows, or the error that stopped them."""
    try:
        return estimate_absence(alert, extract_facts(alert), alert["test_team"])
    except (ExtractionError, AbsenceError, CandidateError) as error:
        return error


def matches(rows, expected):
    return len(rows) == len(expected) and all(
        abs(row["p_out"] - chance) < 0.000001 for row, chance in zip(rows, expected)
    )


def main():
    alerts = [load_alert(path) for path in sorted(TEST_CASES.glob("*.json"))]
    alerts = [alert for alert in alerts if "expected_p_out" in alert]
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(run, alerts))

    passed = 0
    for alert, rows in zip(alerts, results):
        print(f"\n=== {alert['body']}")
        if isinstance(rows, Exception):
            print(f"FAIL: {rows}")
            continue
        print_absence(rows)
        if matches(rows, alert["expected_p_out"]):
            passed += 1
            print("PASS")
        else:
            print(f"FAIL: expected {alert['expected_p_out']}")

    print(f"\n{passed} of {len(alerts)} passed")
    if not alerts or passed < len(alerts):
        sys.exit(1)


if __name__ == "__main__":
    main()
