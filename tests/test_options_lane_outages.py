"""Quote-outage tracking in the options paper lane (fake quotes; no network, no broker)."""

import csv
import json
import logging
from datetime import date, datetime

import openpyxl

from research.timed_straddle.params import TimedStraddleParams
from research.timed_straddle.strangle import PremiumStrangleParams
from trading_app.options_paper import report
from trading_app.options_paper.instruments import INDEX_TOKENS, OptionChainIndex
from trading_app.options_paper.ledger import SUMMARY_FIELDS, PaperLedger
from trading_app.options_paper.premium_strangle import PremiumStranglePaper
from trading_app.options_paper.quotes import Quote
from trading_app.options_paper.runner import attach_daily_log, run_strategies
from trading_app.options_paper.straddle import TimedStraddlePaper

DAY = date(2026, 12, 1)
EXP = "01DEC26"
SPOT, VIX = INDEX_TOKENS["NIFTY"], INDEX_TOKENS["INDIAVIX"]


def _chain():
    tm, tok = {}, 5000
    for k in range(23000, 25050, 50):
        for o in ("CE", "PE"):
            tm[f"NFO:NIFTY{EXP}{k}{o}"] = str(tok)
            tok += 1
    return OptionChainIndex.from_token_map(tm), tm


def _quotes(tm, spot=24000.0, ce_mult=1.0):
    out = {SPOT: Quote(SPOT, spot), VIX: Quote(VIX, 14.0)}
    for key, tok in tm.items():
        k, o = float(key[len(f"NFO:NIFTY{EXP}"):-2]), key[-2:]
        dist = (k - spot) if o == "CE" else (spot - k)
        px = max(120.0 - dist / 50.0 * 10.0, 0.5) * (ce_mult if o == "CE" else 1.0)
        out[tok] = Quote(tok, round(px, 2), round(px - 0.1, 2), round(px + 0.1, 2))
    return out


class OutageSource:
    """Raises (like a dropped Wi-Fi link) for clock times inside [down, up)."""

    def __init__(self, tm, clock_ref, down, up, ce_mult_after=1.0):
        self.tm, self.clock_ref, self.down, self.up, self.ce_mult_after = tm, clock_ref, down, up, ce_mult_after

    def fetch(self, nse, nfo):
        now = self.clock_ref[0]
        if self.down <= now < self.up:
            raise RuntimeError("Angel REST cooldown (20s left): Connection aborted 10054")
        return _quotes(self.tm, ce_mult=self.ce_mult_after if now >= self.up else 1.0)


def _drive(strategies, src, times, clock_ref):
    it = iter(times)

    def clock():
        clock_ref[0] = next(it)
        return clock_ref[0]

    run_strategies(strategies, src, DAY, poll=0, clock=clock, sleep=lambda s: None)


def _events(ledger, kind):
    return [json.loads(l) for l in ledger.events_path.open(encoding="utf-8") if json.loads(l)["kind"] == kind]


def test_outage_over_entry_window_is_recorded_and_explains_the_skip(tmp_path):
    chain, tm = _chain()
    p = PremiumStrangleParams(symbol="NIFTY", entry_hm=(10, 0), exit_hm=(15, 0), lot_size=65, target_premium=50.0,
                              min_premium=25.0, max_premium=75.0, sl_pct=30.0, max_dte=0)
    s = PremiumStranglePaper(p, chain, PaperLedger("strangle", DAY, tmp_path), DAY)
    down, up = datetime(2026, 12, 1, 9, 59, 30), datetime(2026, 12, 1, 10, 16, 45)
    times = [datetime(2026, 12, 1, 9, 59, 30), datetime(2026, 12, 1, 10, 0, 5), datetime(2026, 12, 1, 10, 8),
             up, up, up]
    ref = [None]
    _drive([s], OutageSource(tm, ref, down, up), times, ref)

    assert s.s.phase == "SKIPPED" and s.s.exit_reason == "entry_window_missed"
    (ev,) = _events(s.ledger, "quote_outage")
    assert ev["start"] == "2026-12-01T09:59:30" and ev["end"] == "2026-12-01T10:16:45"
    assert ev["seconds"] == 1035 and ev["phase_at_start"] == "WAIT_ENTRY"
    assert ev["position_open"] is False and "10054" in ev["reason"]

    out = report.load_outages(tmp_path)
    assert list(out["strategy"]) == ["strangle"] and int(out["seconds"].iloc[0]) == 1035


def test_short_blip_is_not_recorded(tmp_path):
    chain, tm = _chain()
    p = PremiumStrangleParams(symbol="NIFTY", entry_hm=(10, 0), exit_hm=(15, 0), lot_size=65, target_premium=50.0,
                              min_premium=25.0, max_premium=75.0, sl_pct=30.0, max_dte=0)
    s = PremiumStranglePaper(p, chain, PaperLedger("strangle", DAY, tmp_path), DAY)
    down, up = datetime(2026, 12, 1, 9, 59, 50), datetime(2026, 12, 1, 10, 0, 0)  # 10 s
    times = [down, up, datetime(2026, 12, 1, 15, 15), datetime(2026, 12, 1, 15, 15)]
    ref = [None]
    _drive([s], OutageSource(tm, ref, down, up), times, ref)
    assert _events(s.ledger, "quote_outage") == []


def test_outage_with_open_position_lands_in_summary(tmp_path):
    chain, tm = _chain()
    p = TimedStraddleParams(symbol="NIFTY", entry_hm=(9, 20), exit_hm=(15, 15), sl_pct=25.0, lot_size=65)
    s = TimedStraddlePaper(p, chain, PaperLedger("straddle", DAY, tmp_path), DAY)
    down, up = datetime(2026, 12, 1, 9, 24, 35), datetime(2026, 12, 1, 9, 49, 0)
    times = [datetime(2026, 12, 1, 9, 20), datetime(2026, 12, 1, 9, 20, 5), down, datetime(2026, 12, 1, 9, 30),
             up, datetime(2026, 12, 1, 15, 15), datetime(2026, 12, 1, 15, 15)]
    ref = [None]
    _drive([s], OutageSource(tm, ref, down, up, ce_mult_after=1.6), times, ref)

    assert s.done
    (ev,) = _events(s.ledger, "quote_outage")
    assert ev["position_open"] is True and ev["seconds"] == 1465
    row = next(csv.DictReader(s.ledger.summary_path.open(encoding="utf-8")))
    assert row["quote_outages"] == "1" and row["quote_outage_s"] == "1465" and row["outage_while_open"] == "True"

    path = report.write_excel(tmp_path, tmp_path / "out", asof=DAY)
    wb = openpyxl.load_workbook(path)
    assert "Quote outages" in wb.sheetnames
    days = wb["Strategy-days"]
    header = [c.value for c in days[1]]
    assert "outage_while_open" in header
    summary = wb["Summary"]
    assert "days_with_outage" in [c.value for c in summary[1]]


def test_old_summary_header_is_upgraded_in_place(tmp_path):
    old_fields = SUMMARY_FIELDS[:13]
    path = tmp_path / "summary.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=old_fields)
        w.writeheader()
        w.writerow({f: "x" for f in old_fields} | {"date": "2026-11-23", "net_pnl": "100"})
    PaperLedger("s", DAY, tmp_path).write_summary({"net_pnl": 5, "quote_outages": 2})
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert list(rows[0].keys()) == SUMMARY_FIELDS
    assert rows[0]["net_pnl"] == "100" and rows[0]["quote_outages"] == ""
    assert rows[1]["quote_outages"] == "2"


def test_attach_daily_log_writes_lane_messages_and_switches_by_day(tmp_path):
    p1 = attach_daily_log(date(2026, 12, 1), tmp_path)
    p1_again = attach_daily_log(date(2026, 12, 1), tmp_path)
    logging.getLogger("options_paper").warning("quote fetch failed: test")
    p2 = attach_daily_log(date(2026, 12, 2), tmp_path)
    logging.getLogger("AngelRestLimiter").warning("cooldown test")
    try:
        assert p1 == p1_again
        assert "quote fetch failed: test" in p1.read_text(encoding="utf-8")
        assert "cooldown test" in p2.read_text(encoding="utf-8")
        assert "cooldown test" not in p1.read_text(encoding="utf-8")
        handlers = [h for h in logging.getLogger("options_paper").handlers if getattr(h, "_options_lane_daily", 0)]
        assert len(handlers) == 1
    finally:
        for name in ("options_paper", "AngelRestLimiter"):
            lg = logging.getLogger(name)
            for h in [h for h in lg.handlers if getattr(h, "_options_lane_daily", False)]:
                lg.removeHandler(h)
                h.close()
