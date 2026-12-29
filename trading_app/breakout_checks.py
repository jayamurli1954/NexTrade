"""The "probability factor" checks for a long breakout, from daily bars.

Three questions asked before trusting a breakout target (idea from Doug's "3R rule" video):

1. Trend:  was yesterday's close above the 50-day simple moving average?  Longs with the trend.
2. Range:  does the target fit in what is left of the day's average true range (ATR 14)?
           Left = ATR - (entry - day's low so far).
3. Zones:  is there a seller level between entry and target?  Levels are yesterday's high
           (range high) and the nearest older swing high above it.  A breakout already above
           both has open air.

``evaluate`` is pure so the dashboard and research/orb_3r_filter use the same code.

Result (research/orb_3r_filter/summary.md, 10,187 NIFTY 500 breakouts, 60 sessions to 2026-12-08):
the checks did not improve opening-range breakouts at 1R, 2R or 3R; passing all three was worse in
every month. "Range OK" mostly selects tight stops, where fixed charges cost the most in R.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
SCAN_PY = ROOT / "third_party" / "india_day_trader" / "scan.py"
IST = timezone(timedelta(hours=5, minutes=30))

SMA_DAYS = 50
ATR_DAYS = 14
SWING_SPAN = 2  # a swing high is higher than the 2 bars on each side


def _scan_module():
    spec = importlib.util.spec_from_file_location("india_scan_vendored", SCAN_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_SCAN = None


def scan_module():
    global _SCAN
    if _SCAN is None:
        _SCAN = _scan_module()
    return _SCAN


def bars_from_series(series: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Yahoo series (t/o/h/l/c lists, UTC seconds) -> bars with IST datetime; gaps dropped."""
    out = []
    t, o, h, l, c = (series.get(k) or [] for k in ("t", "o", "h", "l", "c"))
    for i, ts in enumerate(t):
        try:
            vals = (o[i], h[i], l[i], c[i])
        except IndexError:
            continue
        if ts is None or any(v is None for v in vals):
            continue
        dt = datetime.fromtimestamp(int(ts), IST)
        out.append({"dt": dt, "date": dt.strftime("%Y-%m-%d"), "o": float(vals[0]), "h": float(vals[1]),
                    "l": float(vals[2]), "c": float(vals[3])})
    return out


def fetch_bars(symbol: str, rng: str, interval: str) -> List[Dict[str, Any]]:
    scan = scan_module()
    k = scan.norm(symbol)
    text = scan.yahoo_get(scan.chart_path(k, rng, interval))
    return bars_from_series(scan.parse_chart(text, symbol))


def fetch_daily(symbol: str, rng: str = "1y") -> List[Dict[str, Any]]:
    bars = fetch_bars(symbol, rng, "1d")
    by_date: Dict[str, Dict[str, Any]] = {}
    for b in bars:
        by_date[b["date"]] = b  # one bar a day; the last one wins
    return [by_date[d] for d in sorted(by_date)]


def _swing_high_above(prior: List[Dict[str, Any]], level: float) -> Optional[float]:
    """Nearest older pivot high above ``level`` (skipping yesterday itself)."""
    n = len(prior)
    for i in range(n - 2, SWING_SPAN - 1, -1):
        h = prior[i]["h"]
        if h <= level:
            continue
        left = prior[i - SWING_SPAN:i]
        right = prior[i + 1:i + 1 + SWING_SPAN]
        if all(b["h"] < h for b in left) and all(b["h"] <= h for b in right):
            return h
    return None


def daily_context(daily: List[Dict[str, Any]], day: str) -> Optional[Dict[str, Any]]:
    """Levels known before ``day`` opens: SMA50, ATR14, range high/low, swing high."""
    prior = [b for b in daily if b["date"] < day]
    if len(prior) < SMA_DAYS + 1:
        return None
    closes = [b["c"] for b in prior]
    sma = sum(closes[-SMA_DAYS:]) / SMA_DAYS
    trs = []
    for i in range(len(prior) - ATR_DAYS, len(prior)):
        b, pc = prior[i], prior[i - 1]["c"]
        trs.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
    prev = prior[-1]
    swing = _swing_high_above(prior, prev["h"])
    return {
        "prev_close": round(prev["c"], 2),
        "sma50": round(sma, 2),
        "trend_up": prev["c"] > sma,
        "atr14": round(sum(trs) / ATR_DAYS, 2),
        "range_high": round(prev["h"], 2),
        "range_low": round(prev["l"], 2),
        "swing_high": None if swing is None else round(swing, 2),
    }


def evaluate(ctx: Dict[str, Any], entry: float, stop: float, target: float, day_low: float) -> Dict[str, Any]:
    risk = entry - stop
    reward = target - entry
    atr = ctx["atr14"]
    used = max(0.0, entry - day_low)
    left = atr - used
    levels = [x for x in (ctx.get("range_high"), ctx.get("swing_high")) if x is not None and x > entry]
    resistance = min(levels) if levels else None
    trend_ok = bool(ctx["trend_up"])
    range_ok = reward <= left
    zone_ok = resistance is None or resistance >= target
    return {
        "trend_ok": trend_ok,
        "range_ok": range_ok,
        "zone_ok": zone_ok,
        "passes": trend_ok and range_ok and zone_ok,
        "sma50": ctx["sma50"],
        "atr14": atr,
        "atr_used_pct": round(used / atr * 100.0, 1) if atr > 0 else None,
        "atr_left_R": round(left / risk, 2) if risk > 0 else None,
        "resistance": resistance,
        "room_R": round((resistance - entry) / risk, 2) if (resistance is not None and risk > 0) else None,
    }


def check_plan(symbol: str, day: str, plan: Dict[str, Any], day_low: float,
               daily: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    daily = daily if daily is not None else fetch_daily(symbol)
    ctx = daily_context(daily, day)
    if ctx is None:
        return {"error": "fewer than 51 daily bars"}
    return evaluate(ctx, float(plan["entry"]), float(plan["stop"]), float(plan["target"]), float(day_low))


if __name__ == "__main__":  # quick manual look: python -m trading_app.breakout_checks TITAN
    import sys

    sym = sys.argv[1] if len(sys.argv) > 1 else "TITAN"
    d = fetch_daily(sym)
    print(json.dumps(daily_context(d, datetime.now(IST).strftime("%Y-%m-%d")), indent=1))
