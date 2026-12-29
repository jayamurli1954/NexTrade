"""Record verified settlement prices for an expired, unresolved paper position.

Run while the options lane is stopped. Prices must come from a recorded settlement source.
No network access or broker orders are used.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime
from pathlib import Path

from trading_app.options_paper.instruments import OptionChainIndex
from trading_app.options_paper.ledger import DEFAULT_DIR, PaperLedger, unresolved_states
from trading_app.options_paper.lock import LaneLock
from trading_app.options_paper.quotes import Quote
from trading_app.options_paper.runner import spec_to_params
from trading_app.options_paper.straddle import TimedStraddlePaper


def reconcile(spec, entry_date: date, prices: dict, source: str, *, root=DEFAULT_DIR, today=None):
    today = today or date.today()
    name, params, _ = spec_to_params(spec)
    if not source.strip():
        raise ValueError("A verified settlement source is required.")
    with_lock = LaneLock("settlement_reconciliation", path=Path(root) / "runner.lock")
    if not with_lock.acquire():
        raise RuntimeError("Stop the options lane before reconciling settlement prices.")
    try:
        matches = [(path, state) for _, entry, path, state in unresolved_states(root, today, name)
                   if entry == entry_date.isoformat()]
        if len(matches) != 1:
            raise ValueError("No unique unresolved position exists for the supplied strategy and entry date.")
        path, state = matches[0]
        expiry = date.fromisoformat(state["expiry"])
        if expiry >= today:
            raise ValueError("Use live recovery for unexpired contracts.")
        open_legs = {leg["symbol"] for leg in state["legs"] if leg.get("exit") is None}
        if set(prices) != open_legs or any(not isinstance(v, (int, float)) or isinstance(v, bool) or
                                          not math.isfinite(v) or v < 0 for v in prices.values()):
            raise ValueError("Supply one finite, nonnegative verified price for every unresolved contract.")
        ledger = PaperLedger(name, date.fromisoformat(path.name[:10]), root)
        position = TimedStraddlePaper(params, OptionChainIndex([]), ledger, today, name=name)
        position.s.phase = "OPEN"
        position.s.extra.setdefault("entry_date", entry_date.isoformat())
        position._restore_position_size()
        position.s.extra.pop("pending_exit", None)
        settlement_time = datetime.combine(expiry, datetime.min.time()).replace(hour=15, minute=30)
        ledger.event("verified_settlement", source=source, prices=prices,
                     entry_date=entry_date.isoformat(), settlement_date=expiry.isoformat())
        for leg in position.s.legs:
            if leg.open:
                position._fill(leg, Quote(leg.token, float(prices[leg.symbol])),
                               "BUY" if leg.side < 0 else "SELL", 0.0, None,
                               settlement_time, False, "verified_settlement")
        position._finish("verified_settlement", 0.0, None, settlement_time)
    finally:
        with_lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/options_paper.json"))
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--entry-date", required=True, type=date.fromisoformat)
    parser.add_argument("--prices", required=True, type=Path, help="JSON mapping contract symbols to verified settlement prices")
    parser.add_argument("--source", required=True, help="Reference to the verified settlement record")
    args = parser.parse_args()
    specs = json.loads(args.config.read_text(encoding="utf-8"))["strategies"]
    spec = next((item for item in specs if item.get("name") == args.strategy), None)
    if spec is None:
        parser.error("Unknown strategy")
    reconcile(spec, args.entry_date, json.loads(args.prices.read_text(encoding="utf-8")), args.source)
    print("Paper settlement recorded.")


if __name__ == "__main__":
    main()
