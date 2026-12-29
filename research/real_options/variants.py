"""
Two short-straddle variants replayed on real 1-minute option bars (research only, no orders).

* **Re-centring straddle** (intraday): sell the ATM straddle at ``entry_hm``; whenever spot (1-minute close) has
  moved ``shift_points`` or more from the current centre, re-centre at the new ATM — either both legs
  (``roll_mode="both"``) or only the tested leg (``"tested"``: the call when spot rose, the put when it fell).
  Up to ``max_shifts`` per day. Optional per-leg stop (``use_leg_sl``) and position MTM target / max loss.
  Hard exit at ``exit_hm``.
* **Positional straddle** (multi-day): sell the ATM straddle at ``entry_hm`` on the trading day
  ``entry_days_before_expiry`` sessions before the weekly expiry, hold overnight, per-leg stop on 1-minute highs
  every day (an overnight gap through the stop fills at the next open), exit at ``exit_hm`` on expiry day.

Fills, slippage and charges follow ``research.real_options.engine`` (entry at the bar open; stops at
max(stop, bar open) + slippage; adjustments at the minute close +/- slippage).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from research.real_options.engine import C, H, O, RealLeg, _minute
from research.real_options.store import DayData
from research.timed_straddle.costs import fill_cost
from research.timed_straddle.engine import DayResult
from research.timed_straddle.params import TimedStraddleParams
from research.timed_straddle.profit_lock import ProfitLockTracker, mtm_exit_reason, needs_mtm

LAST_MIN = 374  # 15:29 on the 375-minute grid


@dataclass(frozen=True)
class RecenterStraddleParams(TimedStraddleParams):
    shift_points: float = 50.0
    roll_mode: str = "both"        # "both" | "tested"
    max_shifts: int = 3
    use_leg_sl: bool = False


@dataclass(frozen=True)
class PositionalStraddleParams(TimedStraddleParams):
    entry_days_before_expiry: int = 2


def _px(bars: np.ndarray, i: int, field: int) -> float:
    v = bars[i, field]
    if np.isnan(v):
        later = bars[i:, C]
        ok = np.flatnonzero(~np.isnan(later))
        return float(later[ok[0]]) if len(ok) else float("nan")
    return float(v)


class _Book:
    """Fills + charges shared by both variants."""

    def __init__(self, p: TimedStraddleParams):
        self.p = p
        self.legs: List[RealLeg] = []

    def fill(self, leg: RealLeg, price: float, side: str) -> float:
        slip = self.p.wing_slip if leg.side > 0 else self.p.slip
        px = price - slip if side == "SELL" else price + slip
        px = max(px, 0.05)
        leg.costs += fill_cost(px, self.p.qty, side, self.p.brokerage_per_order)
        return px

    def sell(self, opt: str, strike: float, bars: np.ndarray, price: float) -> RealLeg:
        leg = RealLeg(opt, strike, -1, bars)
        leg.entry = self.fill(leg, price, "SELL")
        leg.stop = leg.entry * (1.0 + self.p.sl_pct / 100.0)
        self.legs.append(leg)
        return leg

    def buy(self, opt: str, strike: float, bars: np.ndarray, price: float) -> RealLeg:
        leg = RealLeg(opt, strike, 1, bars)
        leg.entry = self.fill(leg, price, "BUY")
        self.legs.append(leg)
        return leg

    def close(self, leg: RealLeg, price: float, why: str, minute=None, day=None, field=C) -> None:
        leg.exit = self.fill(leg, price, "BUY" if leg.side < 0 else "SELL")
        leg.exit_reason = why
        leg.exit_index, leg.exit_day, leg.exit_field = minute, day, field

    def mtm(self, i: int) -> float:
        pts = costs = 0.0
        for lg in self.legs:
            mark = lg.exit if not lg.open else _px(lg.bars, i, C)
            pts += (mark - lg.entry) * lg.side
            costs += lg.costs
        return pts * self.p.qty - costs

    def close_all(self, i: int, field: int, why: str, day=None) -> None:
        for lg in self.legs:
            if lg.open:
                px = _px(lg.bars, i, field)
                if math.isnan(px):
                    px = _px(lg.bars, max(i - 1, 0), C)
                self.close(lg, px, why, i, day, field)

    def result(self, day, expiry, dte, spot0, atm, credit, reason, extra_legs_info=True) -> DayResult:
        gross = sum((lg.exit - lg.entry) * lg.side for lg in self.legs)
        costs = sum(lg.costs for lg in self.legs)
        return DayResult(
            date=pd.Timestamp(day), expiry=pd.Timestamp(expiry), dte=dte, spot_entry=spot0, atm=atm,
            vix_entry=float("nan"), entry_premium=credit, gross_points=gross, pnl=gross * self.p.qty - costs,
            costs=costs, exit_reason=reason,
            legs=[lg.research_record() for lg in self.legs],
        )


# ---------------------------------------------------------------------------------------------- re-centring
class RecenterStraddleEngine:
    def __init__(self, params: RecenterStraddleParams):
        if params.roll_mode not in ("both", "tested"):
            raise ValueError("roll_mode must be 'both' or 'tested'")
        self.p = params

    def run(self, days: Iterable[DayData]) -> pd.DataFrame:
        out = []
        for day in days:
            if pd.Timestamp(day.day).weekday() not in self.p.trade_weekdays:
                continue
            dte = (day.expiry - day.day).days
            if dte < 0 or (self.p.max_dte is not None and dte > self.p.max_dte):
                continue
            r = self._run_day(day, dte)
            if r is not None:
                out.append(r.__dict__)
        return pd.DataFrame(out)

    def _run_day(self, day: DayData, dte: int) -> Optional[DayResult]:
        p = self.p
        i0, i_exit = _minute(p.entry_hm), _minute(p.exit_hm)
        n = day.spot.shape[0]
        if not (0 <= i0 < n - 2) or i_exit <= i0:
            return None
        i_exit = min(i_exit, n - 1)
        step = p.strike_step
        spot0 = float(day.spot[i0, O])
        centre = round(spot0 / step) * step
        book = _Book(p)
        shorts: Dict[str, RealLeg] = {}
        for o in ("CE", "PE"):
            bars = day.series(centre, o)
            if bars is None or math.isnan(_px(bars, i0, O)):
                return None
        for o in ("CE", "PE"):
            bars = day.series(centre, o)
            shorts[o] = book.sell(o, centre, bars, _px(bars, i0, O))
        credit = shorts["CE"].entry + shorts["PE"].entry
        lock = ProfitLockTracker(getattr(p, "profit_lock", None))
        shifts = 0
        reason = "time"

        for i in range(i0 + 1, n):
            if i >= i_exit:
                book.close_all(i, O, "time")
                break
            if p.use_leg_sl:
                for o, leg in shorts.items():
                    if leg.open and not np.isnan(leg.bars[i, H]) and leg.bars[i, H] >= leg.stop:
                        book.close(leg, max(leg.stop, float(leg.bars[i, O])), "sl")
                if not any(lg.open for lg in shorts.values()):
                    book.close_all(i, C, "all_sl")
                    reason = "all_sl"
                    break
            spot = float(day.spot[i, C])
            if shifts < p.max_shifts and abs(spot - centre) >= p.shift_points:
                new_c = round(spot / step) * step
                if new_c != centre:
                    sides = ("CE", "PE") if p.roll_mode == "both" else (("CE",) if spot > centre else ("PE",))
                    ok = all(day.series(new_c, o) is not None and not math.isnan(_px(day.series(new_c, o), i, C))
                             for o in sides)
                    if ok:
                        for o in sides:
                            old = shorts[o]
                            if old.open:
                                book.close(old, _px(old.bars, i, C), "shift")
                            bars = day.series(new_c, o)
                            shorts[o] = book.sell(o, new_c, bars, _px(bars, i, C))
                        centre = new_c
                        shifts += 1
            if needs_mtm(p):
                why = mtm_exit_reason(p, book.mtm(i), lock)
                if why:
                    book.close_all(i, C, why)
                    reason = why
                    break
        else:
            book.close_all(n - 1, C, "eod")
            reason = "eod"
        if reason == "time" and any(lg.exit_reason == "sl" for lg in book.legs):
            reason = "time_after_sl"
        r = book.result(day.day, day.expiry, dte, spot0, round(spot0 / step) * step, credit, reason)
        r.legs.append({"shifts": shifts})
        return r


# ---------------------------------------------------------------------------------------------- positional
class PositionalStraddleEngine:
    def __init__(self, params: PositionalStraddleParams):
        if params.entry_days_before_expiry < 1:
            raise ValueError("entry_days_before_expiry must be >= 1")
        self.p = params

    def run(self, days: Iterable[DayData]) -> pd.DataFrame:
        """``days`` must be in date order. Days are buffered one expiry cycle at a time."""
        out, buf = [], []
        for day in days:
            if buf and day.expiry != buf[-1].expiry:
                out.extend(self._cycle(buf))
                buf = []
            buf.append(day)
        if buf:
            out.extend(self._cycle(buf))
        return pd.DataFrame([r.__dict__ for r in out])

    def _cycle(self, days: List[DayData]) -> List[DayResult]:
        p = self.p
        days = sorted(days, key=lambda d: d.day)
        if days[-1].day != days[-1].expiry or len(days) < p.entry_days_before_expiry + 1:
            return []  # incomplete cycle (expiry day missing, or too few sessions)
        held = days[-(p.entry_days_before_expiry + 1):]
        first = held[0]
        i0, i_exit = _minute(p.entry_hm), _minute(p.exit_hm)
        step = p.strike_step
        spot0 = float(first.spot[i0, O])
        atm = round(spot0 / step) * step
        series = [{o: d.series(atm, o) for o in ("CE", "PE")} for d in held]
        if any(s is None for day_s in series for s in day_s.values()):
            return []  # strike left the stored window on a later day
        if any(math.isnan(float(series[0][o][i0, O])) for o in ("CE", "PE")):
            return []
        book = _Book(p)
        wings = {}
        wing_series = []
        if p.buy_wings:
            strikes = {"CE": atm + p.wing_points, "PE": atm - p.wing_points}
            wing_series = [{o: d.series(strikes[o], o) for o in ("CE", "PE")} for d in held]
            if any(s is None for day_s in wing_series for s in day_s.values()):
                return []
            if any(math.isnan(float(wing_series[0][o][i0, O])) for o in ("CE", "PE")):
                return []
            wings = {o: book.buy(o, strikes[o], wing_series[0][o], float(wing_series[0][o][i0, O])) for o in ("CE", "PE")}
        shorts = {o: book.sell(o, atm, series[0][o], _px(series[0][o], i0, O)) for o in ("CE", "PE")}
        for leg in book.legs:
            leg.entry_index, leg.entry_day = i0, first.day
        credit = shorts["CE"].entry + shorts["PE"].entry
        lock = ProfitLockTracker(getattr(p, "profit_lock", None))
        reason = None
        for d_idx, d in enumerate(held):
            last_day = d_idx == len(held) - 1
            for o in ("CE", "PE"):
                shorts[o].bars = series[d_idx][o]  # same contract, this session's bars
                if o in wings:
                    wings[o].bars = wing_series[d_idx][o]
            start = i0 + 1 if d_idx == 0 else 0
            stop_at = min(i_exit, LAST_MIN) if last_day else LAST_MIN + 1
            for i in range(start, stop_at):
                for o, leg in shorts.items():
                    if not leg.open:
                        continue
                    bar = leg.bars[i]
                    if np.isnan(bar[H]):
                        continue
                    if bar[H] >= leg.stop:
                        book.close(leg, max(leg.stop, float(bar[O])), "sl", i, d.day, C)
                        if p.sell_wing_on_stop and o in wings and wings[o].open:
                            book.close(wings[o], _px(wings[o].bars, i, C), "sl_wing", i, d.day, C)
                        other = shorts["PE" if o == "CE" else "CE"]
                        if p.trail_sl_to_cost and other.open:
                            other.stop = min(other.stop, other.entry)
                if not any(lg.open for lg in shorts.values()):
                    book.close_all(i, C, "all_sl", d.day)
                    reason = "all_sl"
                    break
                if needs_mtm(p):
                    why = mtm_exit_reason(p, book.mtm(i), lock)
                    if why:
                        book.close_all(i, C, why, d.day)
                        reason = why
                        break
            if reason:
                break
            if last_day:
                book.close_all(min(i_exit, LAST_MIN), O, "time", d.day)
                reason = "time"
        if reason == "time" and any(lg.exit_reason == "sl" for lg in book.legs):
            reason = "time_after_sl"
        dte = (first.expiry - first.day).days
        r = book.result(first.day, first.expiry, dte, spot0, atm, credit, reason)
        r.legs.append({"sessions": len(held)})
        return [r]
