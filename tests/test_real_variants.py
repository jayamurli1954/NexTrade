"""Synthetic-bar checks for the re-centring and positional straddle replays."""

from datetime import date

import numpy as np
import pytest

from research.real_options.store import DayData
from research.real_options.variants import (PositionalStraddleEngine, PositionalStraddleParams,
                                            RecenterStraddleEngine, RecenterStraddleParams)

N = 375


def _bars(prices):
    """prices: array[N] -> [N,4] with O=H=L=C."""
    a = np.asarray(prices, dtype=np.float32)
    return np.stack([a, a, a, a], axis=1)


def _day(d, expiry, spot, opts):
    """opts: {(strike, 'CE'|'PE'): price array[N]}"""
    keys = sorted(opts)
    return DayData(d, expiry, _bars(spot), np.array([k for k, _ in keys], dtype=float),
                   np.array([0 if o == "CE" else 1 for _, o in keys], dtype=np.uint8),
                   np.stack([_bars(opts[k]) for k in keys]))


def _flat(v):
    return np.full(N, float(v))


# ---------------------------------------------------------------- re-centring
def test_recentre_rolls_both_legs_once_spot_moves_shift_points():
    spot = _flat(24000.0)
    spot[100:] = 24060.0          # +60 at minute 100 (10:55)
    opts = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100),
            (24050.0, "CE"): _flat(80), (24050.0, "PE"): _flat(110)}
    opts[(24000.0, "CE")][100:] = 130
    opts[(24000.0, "PE")][100:] = 75
    day = _day(date(2023, 1, 2), date(2023, 1, 5), spot, opts)
    p = RecenterStraddleParams(symbol="NIFTY", entry_hm=(9, 20), exit_hm=(15, 15), shift_points=50,
                               roll_mode="both", slippage_points=0.0, brokerage_per_order=0.0)
    df = RecenterStraddleEngine(p).run([day])
    legs = [l for l in df.iloc[0]["legs"] if "opt" in l]
    assert [l["strike"] for l in legs] == [24000, 24000, 24050, 24050]
    assert df.iloc[0]["legs"][-1] == {"shifts": 1}
    # first straddle: +100-130 + 100-75 = -5 ; second: sold 80+110 and bought back at the same = 0
    assert df.iloc[0]["gross_points"] == pytest.approx(-5.0)


def test_recentre_tested_mode_rolls_only_the_call_on_a_rally():
    spot = _flat(24000.0)
    spot[100:] = 24060.0
    opts = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100),
            (24050.0, "CE"): _flat(80), (24050.0, "PE"): _flat(110)}
    day = _day(date(2023, 1, 2), date(2023, 1, 5), spot, opts)
    p = RecenterStraddleParams(symbol="NIFTY", shift_points=50, roll_mode="tested", slippage_points=0.0)
    legs = [l for l in RecenterStraddleEngine(p).run([day]).iloc[0]["legs"] if "opt" in l]
    assert [(l["strike"], l["opt"]) for l in legs] == [(24000, "CE"), (24000, "PE"), (24050, "CE")]


def test_recentre_respects_max_shifts():
    spot = 24000.0 + np.arange(N) * 2.0   # steady rally, ~750 pts over the day
    opts = {}
    for k in range(24000, 24800, 50):
        opts[(float(k), "CE")] = _flat(100)
        opts[(float(k), "PE")] = _flat(100)
    day = _day(date(2023, 1, 2), date(2023, 1, 5), spot, opts)
    p = RecenterStraddleParams(symbol="NIFTY", shift_points=50, max_shifts=2, slippage_points=0.0)
    assert RecenterStraddleEngine(p).run([day]).iloc[0]["legs"][-1] == {"shifts": 2}


# ---------------------------------------------------------------- positional
def test_positional_holds_overnight_and_pays_the_gap_through_the_stop():
    exp = date(2023, 1, 5)
    d1 = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100)}
    d2 = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100)}
    d2[(24000.0, "CE")][:] = 200     # gaps open far above the 180 stop
    d3 = {(24000.0, "CE"): _flat(150), (24000.0, "PE"): _flat(10)}
    days = [_day(date(2023, 1, 3), exp, _flat(24000), d1), _day(date(2023, 1, 4), exp, _flat(24000), d2),
            _day(exp, exp, _flat(24000), d3)]
    p = PositionalStraddleParams(symbol="NIFTY", entry_hm=(9, 30), exit_hm=(15, 10), sl_pct=80,
                                 trail_sl_to_cost=False, entry_days_before_expiry=2, slippage_points=0.0)
    df = PositionalStraddleEngine(p).run(days)
    assert len(df) == 1
    r = df.iloc[0]
    legs = {l["opt"]: l for l in r["legs"] if "opt" in l}
    assert legs["CE"]["exit"] == 200 and legs["CE"]["why"] == "sl"     # filled at the gap open, not 180
    assert legs["PE"]["exit"] == 10 and legs["PE"]["why"] == "time"
    assert r["date"].date() == date(2023, 1, 3) and r["legs"][-1] == {"sessions": 3}
    assert r["gross_points"] == pytest.approx((100 - 200) + (100 - 10))


def test_positional_skips_cycle_without_expiry_day_or_enough_sessions():
    exp = date(2023, 1, 5)
    opts = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100)}
    only_two = [_day(date(2023, 1, 4), exp, _flat(24000), opts), _day(exp, exp, _flat(24000), opts)]
    p = PositionalStraddleParams(symbol="NIFTY", entry_days_before_expiry=2)
    assert PositionalStraddleEngine(p).run(only_two).empty
    no_expiry_day = [_day(date(2023, 1, 2), exp, _flat(24000), opts), _day(date(2023, 1, 3), exp, _flat(24000), opts),
                     _day(date(2023, 1, 4), exp, _flat(24000), opts)]
    assert PositionalStraddleEngine(p).run(no_expiry_day).empty


def test_positional_entry_uses_the_right_session():
    exp = date(2023, 1, 5)
    opts = {(24000.0, "CE"): _flat(100), (24000.0, "PE"): _flat(100)}
    days = [_day(date(2023, 1, d), exp, _flat(24000), opts) for d in (2, 3, 4)] + [_day(exp, exp, _flat(24000), opts)]
    p = PositionalStraddleParams(symbol="NIFTY", entry_days_before_expiry=1)
    assert PositionalStraddleEngine(p).run(days).iloc[0]["date"].date() == date(2023, 1, 4)


def test_positional_hedges_are_bought_first_carried_and_sold():
    exp=date(2023,1,5)
    first={(24000.,"CE"):_flat(100), (24000.,"PE"):_flat(100), (24300.,"CE"):_flat(10), (23700.,"PE"):_flat(10)}
    final={(24000.,"CE"):_flat(50), (24000.,"PE"):_flat(50), (24300.,"CE"):_flat(2), (23700.,"PE"):_flat(3)}
    days=[_day(date(2023,1,4),exp,_flat(24000),first), _day(exp,exp,_flat(24000),final)]
    p=PositionalStraddleParams(symbol="NIFTY",entry_days_before_expiry=1,buy_wings=True,wing_points=300,slippage_points=0)
    row=PositionalStraddleEngine(p).run(days).iloc[0]
    legs=[leg for leg in row["legs"] if "opt" in leg]
    assert [leg["side"] for leg in legs]==[1,1,-1,-1]
    assert row["gross_points"]==pytest.approx(85.)
    del final[(23700.,"PE")]
    assert PositionalStraddleEngine(p).run([days[0],_day(exp,exp,_flat(24000),final)]).empty
