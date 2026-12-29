"""Independent paper safety watchdog process; signals only, never sends orders."""
import sys
import time
from datetime import date
from pathlib import Path

from trading_app.options_paper.safety import external_watchdog_check, read_safety, read_external_trip


def main():
    root, day, timeout = Path(sys.argv[1]), date.fromisoformat(sys.argv[2]), float(sys.argv[3])
    while read_safety(root, day).get("active"):
        if read_external_trip(root, day) or external_watchdog_check(root, day, timeout):
            return
        time.sleep(2)


if __name__ == "__main__":
    main()
