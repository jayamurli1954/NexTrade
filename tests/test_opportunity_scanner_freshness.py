"""Opportunity scanner must not score stale daily candles from the research cache."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

from trading_app import opportunity_scanner as sc


def _write_daily_csv(path: str, last: date, n: int = 60) -> None:
    days = pd.bdate_range(end=pd.Timestamp(last), periods=n)
    pd.DataFrame(
        {
            "date": days.strftime("%Y-%m-%d"),
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000,
        }
    ).to_csv(path, index=False)


class _FakeConn:
    def __init__(self, last: date):
        self.last = last
        self.calls = []

    def get_historical(self, symbol, exchange, interval, period_days):
        self.calls.append((symbol, interval, period_days))
        days = pd.bdate_range(end=pd.Timestamp(self.last), periods=60)
        return pd.DataFrame(
            {"timestamp": days, "open": 200.0, "high": 201.0, "low": 199.0,
             "close": 200.5, "volume": 500}
        )


class TestScannerFreshness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.research = os.path.join(self.tmp.name, "research")
        self.scanner = os.path.join(self.tmp.name, "scanner")
        os.makedirs(self.research)
        self.today = date(2026, 12, 3)  # Thursday
        self.patches = [
            mock.patch.object(sc, "_OHLC_CACHE_DIR", self.research),
            mock.patch.object(sc, "_SCANNER_OHLC_DIR", self.scanner),
            mock.patch.object(sc, "_today_ist_date", lambda: self.today),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _yahoo(self, last):
        days = pd.bdate_range(end=pd.Timestamp(last), periods=60)
        return pd.DataFrame({"timestamp": days, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 9})

    def test_prefetch_fills_only_missing_symbols_and_survives_failures(self):
        _write_daily_csv(os.path.join(self.research, "HAVE.csv"), self.today - timedelta(days=1))
        asked = []

        def fetch(sym):
            asked.append(sym)
            if sym == "BAD":
                raise RuntimeError("no data")
            return self._yahoo(self.today)

        with mock.patch.object(sc, "_fetch_yahoo_daily", fetch), mock.patch.object(
                sc, "_load_scanner_daily_ohlc", lambda s, period_days=50: (
                    True if os.path.isfile(os.path.join(self.scanner, f"{s}.csv")) else None)):
            self.assertEqual(sc._prefetch_daily_ohlc(["HAVE", "NEW", "BAD"]), 1)
        self.assertEqual(sorted(asked), ["BAD", "NEW"])
        self.assertTrue(os.path.isfile(os.path.join(self.scanner, "NEW.csv")))

    def test_todays_unfinished_candle_is_never_scored(self):
        real_today = pd.Timestamp.now(tz="Asia/Kolkata").date()
        with mock.patch.object(sc, "_today_ist_date", lambda: real_today):
            last_done = (pd.Timestamp(real_today) - pd.offsets.BDay(1)).date()
            days = list(pd.bdate_range(end=pd.Timestamp(last_done), periods=60)) + [pd.Timestamp(real_today)]
            raw = pd.DataFrame({"timestamp": days, "open": 200.0, "high": 201.0, "low": 199.0,
                                "close": [200.5] * 60 + [150.0], "volume": [500] * 60 + [3]})
            conn = mock.Mock()
            conn.get_historical.return_value = raw
            provider = sc._AngelHistDataProvider(conn)
            first = provider.get_historical("NEW", "NSE", period_days=50)   # straight from Angel
            again = provider.get_historical("NEW", "NSE", period_days=50)   # from the saved file
        self.assertEqual(conn.get_historical.call_count, 1)
        for df in (first, again):
            self.assertEqual(len(df), sc._DAILY_BARS)
            self.assertEqual(float(df["close"].iloc[-1]), 200.5)
            self.assertEqual(float(df["volume"].iloc[-1]), 500)

    def test_recent_candle_window(self):
        self.assertTrue(sc._is_recent_candle(date(2026, 12, 2), self.today))   # yesterday
        self.assertTrue(sc._is_recent_candle(date(2026, 12, 1), self.today))   # one holiday
        self.assertFalse(sc._is_recent_candle(date(2026, 11, 28), self.today))
        self.assertFalse(sc._is_recent_candle(date(2026, 8, 4), self.today))
        # Monday scan with Friday's candle is fine.
        self.assertTrue(sc._is_recent_candle(date(2026, 11, 27), date(2026, 11, 30)))

    def test_stale_research_file_is_a_miss(self):
        _write_daily_csv(os.path.join(self.research, "GRASIM.csv"), date(2026, 8, 4))
        self.assertIsNone(sc._load_local_daily_ohlc("GRASIM"))
        self.assertFalse(sc._has_fresh_daily_ohlc("GRASIM"))

    def test_fresh_research_file_is_used(self):
        _write_daily_csv(os.path.join(self.research, "TCS.csv"), date(2026, 12, 2))
        df = sc._load_local_daily_ohlc("TCS")
        self.assertIsNotNone(df)
        self.assertEqual(len(df), sc._DAILY_BARS)
        self.assertEqual(list(df.columns), ["open", "high", "low", "close", "volume"])

    def test_stale_symbol_fetches_angel_and_saves_for_today(self):
        _write_daily_csv(os.path.join(self.research, "GRASIM.csv"), date(2026, 8, 4))
        conn = _FakeConn(last=date(2026, 12, 2))
        provider = sc._AngelHistDataProvider(conn)

        df = provider.get_historical("GRASIM", "NSE", period_days=50)
        self.assertEqual(len(conn.calls), 1)
        self.assertGreaterEqual(conn.calls[0][2], 80)
        self.assertEqual(len(df), sc._DAILY_BARS)
        self.assertEqual(float(df["close"].iloc[-1]), 200.5)
        self.assertTrue(os.path.isfile(os.path.join(self.scanner, "GRASIM.csv")))

        # Second scan the same day reads the saved file, not Angel.
        # (The saved file's mtime is real "now", so compare against the real IST date.)
        with mock.patch.object(
            sc, "_today_ist_date",
            lambda: pd.Timestamp.now(tz="Asia/Kolkata").date(),
        ):
            df2 = provider.get_historical("GRASIM", "NSE", period_days=50)
        self.assertEqual(len(conn.calls), 1)
        self.assertEqual(float(df2["close"].iloc[-1]), 200.5)

    def test_scanner_file_from_earlier_day_is_ignored(self):
        os.makedirs(self.scanner)
        path = os.path.join(self.scanner, "INFY.csv")
        _write_daily_csv(path, date(2026, 12, 2))
        old = time.time() - 3 * 86400
        os.utime(path, (old, old))
        with mock.patch.object(
            sc, "_today_ist_date",
            lambda: pd.Timestamp.now(tz="Asia/Kolkata").date(),
        ):
            self.assertIsNone(sc._load_scanner_daily_ohlc("INFY"))


if __name__ == "__main__":
    unittest.main()
