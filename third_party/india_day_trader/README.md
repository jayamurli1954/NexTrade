# india_day_trader (vendored)

Two tools from [niftytrader36/india-day-trader-skill](https://github.com/niftytrader36/india-day-trader-skill)
(MIT, see `LICENSE`), pinned to commit `7417a8f` and reviewed before copying:

- `scan.py` (india-scanner): NIFTY 50/500 universe, daily setups, opening-range breakouts.
- `timemachine.py` (india-timemachine): replays a planned intraday trade 10,000 times from the
  stock's own last 60 days of 5-minute bars, plus the same rule on each of those real sessions,
  gross and net of charges.

Standard-library Python. They read public data only (Yahoo Finance charts, NSE archive files)
and write only under the working directory's `trader-in/`. NexTrade runs them as subprocesses
from `trading_app/external_scan.py`; nothing here places orders.

## Local changes

- `session_rules` in both files: the closing-auction rule for F&O stocks (continuous trading to
  15:15, Zerodha square-off 15:12) now applies only from 2026-08-03 to 2026-12-06 (`CAS_END`).
  From 2026-12-07 NSE runs continuous trading to 15:30 for all stocks.

## Known limits

- Charges in `timemachine.py` are Zerodha's (Oct 2026); Angel One's differ slightly.
- Yahoo's free 5-minute bars are unofficial and can lag or differ from the exchange by a tick.
