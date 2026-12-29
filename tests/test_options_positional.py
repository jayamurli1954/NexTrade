"""Positional (overnight) straddle in the options paper lane — fake quotes, no network, no broker."""

import csv
import json
from datetime import date, datetime

from research.real_options.variants import PositionalStraddleParams
from trading_app.options_paper.instruments import INDEX_TOKENS, OptionChainIndex
from trading_app.options_paper.ledger import PaperLedger
from trading_app.options_paper.positional import PositionalStraddlePaper
from trading_app.options_paper.quotes import Quote
from trading_app.options_paper.runner import spec_to_params

MON, TUE, WED = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)
SPOT, VIX = INDEX_TOKENS["NIFTY"], INDEX_TOKENS["INDIAVIX"]
TOKEN_MAP = {"NFO:NIFTY01DEC2626000CE": "101", "NFO:NIFTY01DEC2626000PE": "102",
             "NFO:NIFTY08DEC2626000CE": "201", "NFO:NIFTY08DEC2626000PE": "202"}
CHAIN = OptionChainIndex.from_token_map(TOKEN_MAP)
NAME = "positional_straddle_nifty"


def _q(ce, pe, ce_tok="101", pe_tok="102", spot=26010.0):
    return {SPOT: Quote(SPOT, spot), VIX: Quote(VIX, 12.0),
            ce_tok: Quote(ce_tok, ce, ce - 0.1, ce + 0.1), pe_tok: Quote(pe_tok, pe, pe - 0.1, pe + 0.1)}


def _strategy(root, day, sl=80.0):
    p = PositionalStraddleParams(symbol="NIFTY", entry_hm=(9, 30), exit_hm=(15, 10), sl_pct=sl,
                                 trail_sl_to_cost=False, entry_days_before_expiry=1, lot_size=65)
    return PositionalStraddlePaper(p, CHAIN, PaperLedger(NAME, day, root), day, name=NAME)


def _at(day, h, m):
    return datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)


def _events(s, kind):
    return [json.loads(l) for l in s.ledger.events_path.open(encoding="utf-8") if json.loads(l)["kind"] == kind]


def test_enters_day_before_expiry_and_holds_past_exit_time(tmp_path):
    s = _strategy(tmp_path, MON)
    s.on_tick(_at(MON, 9, 30), _q(100, 100))
    s.on_tick(_at(MON, 9, 30), _q(100, 100))
    assert s.s.phase == "OPEN" and s.s.expiry == "2026-12-01"
    ce, pe = s.s.legs
    assert ce.entry == 99.9 and ce.stop == round(99.9 * 1.8, 2)
    s.on_tick(_at(MON, 15, 20), _q(90, 90))            # past 15:10 on a non-expiry day: still holding
    assert s.s.phase == "OPEN" and not s.done
    assert json.loads(s.ledger.state_path.read_text())["phase"] == "OPEN"


def test_carries_over_overnight_pays_gap_through_stop_and_exits_on_expiry(tmp_path):
    mon = _strategy(tmp_path, MON)
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))

    tue = _strategy(tmp_path, TUE)
    assert tue.s.phase == "OPEN" and tue.s.extra["entry_date"] == "2026-11-30"
    assert tue.watch_from_hm == (9, 15)
    assert _events(tue, "carried_over")[0]["from_state"] == "2026-11-30_positional_straddle_nifty_state.json"

    tue.on_tick(_at(TUE, 9, 15), _q(200, 40, spot=26150))   # CE gapped through its 179.82 stop
    ce, pe = tue.s.legs
    assert ce.exit == 200.1 and ce.exit_reason == "sl"         # filled at the ask after the gap
    tue.on_tick(_at(TUE, 15, 10), _q(150, 5))
    assert tue.done and tue.s.exit_reason == "time_after_sl"
    rows = list(csv.DictReader((tmp_path / "summary.csv").open(encoding="utf-8")))
    assert rows[-1]["date"] == "2026-12-01" and rows[-1]["strategy"] == NAME
    assert float(rows[-1]["gross_points"]) == round((99.9 - 200.1) + (99.9 - 5.1), 2)


def test_not_entry_day_skips(tmp_path):
    s = _strategy(tmp_path, date(2026, 11, 26))       # Thursday: 5 days to the 1 Dec expiry
    s.on_tick(_at(date(2026, 11, 26), 9, 30), _q(100, 100))
    assert s.s.phase == "SKIPPED" and s.s.exit_reason == "not_entry_day_dte5"


def test_expiry_day_without_carried_position_does_not_open_a_new_one(tmp_path):
    s = _strategy(tmp_path, TUE)                        # 0 days to the 1 Dec expiry
    s.on_tick(_at(TUE, 9, 30), _q(100, 100))
    assert s.s.phase == "SKIPPED" and s.s.exit_reason == "not_entry_day_dte0"


def test_missed_expiry_exit_is_recorded_once_and_not_carried(tmp_path):
    mon = _strategy(tmp_path, MON)
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))
    # lane did not run on Tuesday (expiry); Wednesday:
    wed = _strategy(tmp_path, WED)
    assert wed.s.phase == "WAIT_ENTRY"
    (ev,) = _events(wed, "missed_expiry_exit")
    assert ev["expiry"] == "2026-12-01"
    old = json.loads((tmp_path / "2026-11-30_positional_straddle_nifty_state.json").read_text())
    assert old["phase"] == "RECONCILIATION_REQUIRED" and old["exit_reason"] == "missed_expiry_exit"
    again = _strategy(tmp_path, date(2026, 12, 3))
    ev_path = tmp_path / "2026-12-03_positional_straddle_nifty_events.jsonl"
    assert again.s.phase == "WAIT_ENTRY"
    assert not ev_path.exists() or "missed_expiry_exit" not in ev_path.read_text(encoding="utf-8")


def test_restart_on_expiry_day_resumes_todays_state_not_mondays(tmp_path):
    mon = _strategy(tmp_path, MON)
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))
    mon.on_tick(_at(MON, 9, 30), _q(100, 100))
    tue = _strategy(tmp_path, TUE)
    tue.on_tick(_at(TUE, 9, 15), _q(200, 40))
    restarted = _strategy(tmp_path, TUE)
    assert restarted.s.legs[0].exit_reason == "sl"           # today's state (after the stop), not Monday's
    assert len(_events(restarted, "carried_over")) == 1


def test_config_spec_builds_positional_params():
    name, p, cls = spec_to_params({"name": NAME, "type": "positional_straddle", "symbol": "NIFTY", "entry": "09:30",
                                   "exit": "15:10", "entry_days_before_expiry": 1, "sl_pct": 80,
                                   "trail_sl_to_cost": False})
    assert cls is PositionalStraddlePaper and p.entry_days_before_expiry == 1 and p.sl_pct == 80
    assert p.entry_hm == (9, 30) and p.exit_hm == (15, 10) and p.trail_sl_to_cost is False
