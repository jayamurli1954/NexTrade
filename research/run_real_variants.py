"""
Backtest the re-centring and positional straddle variants on real 1-minute NIFTY option prices and compare them
with the straddles already in the options paper lane. Research only.

  python -m research.run_real_variants                 # NIFTY, whole store, 0.5 pt slippage
  python -m research.run_real_variants --slip 0.25 --start 2022-01-01
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

from research.real_options.engine import RealPriceEngine
from research.real_options.store import iter_days
from research.real_options.variants import (PositionalStraddleEngine, PositionalStraddleParams,
                                            RecenterStraddleEngine, RecenterStraddleParams)
from research.timed_straddle.metrics import summarize
from research.timed_straddle.params import TimedStraddleParams

OUT_DIR = ROOT / "research" / "data" / "real_variants"
MARGIN = 150_000.0  # rough NRML margin for 1 NIFTY short straddle (65), only used for the % columns


def runs(symbol: str):
    base = dict(symbol=symbol)
    yield "current: 09:20 straddle SL25 trail", "intraday", TimedStraddleParams(**base, entry_hm=(9, 20), exit_hm=(15, 15), sl_pct=25, trail_sl_to_cost=True)
    yield "current: 11:00 straddle SL40", "intraday", TimedStraddleParams(**base, entry_hm=(11, 0), exit_hm=(15, 5), sl_pct=40, trail_sl_to_cost=False)
    for entry, exit_ in (((9, 20), (15, 15)), ((11, 0), (15, 5))):
        for shift in (50, 100):
            for mode in ("both", "tested"):
                for mtm in (None, 3250):
                    name = f"recentre {entry[0]:02d}:{entry[1]:02d} shift{shift} {mode}" + (f" mtm±{mtm}" if mtm else "")
                    yield name, "recenter", RecenterStraddleParams(
                        **base, entry_hm=entry, exit_hm=exit_, shift_points=shift, roll_mode=mode, max_shifts=3,
                        target_rupees=mtm, max_loss_rupees=mtm, trail_sl_to_cost=False)
    for n_days in (1, 2, 3):
        for sl in (40, 80, 1000):
            name = f"positional D-{n_days} 09:30->expiry 15:10 " + (f"SL{sl}" if sl < 1000 else "no SL")
            yield name, "positional", PositionalStraddleParams(
                **base, entry_hm=(9, 30), exit_hm=(15, 10), sl_pct=sl, trail_sl_to_cost=False,
                entry_days_before_expiry=n_days)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="NIFTY", choices=["NIFTY", "BANKNIFTY"])
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--slip", type=float, default=None, help="per-fill slippage in points (default: symbol default)")
    ap.add_argument("--only", default=None, help="substring filter on run names")
    a = ap.parse_args(argv)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows, yearly = [], {}
    for name, kind, params in runs(a.symbol):
        if a.only and a.only not in name:
            continue
        if a.slip is not None:
            params = type(params)(**{**params.__dict__, "slippage_points": a.slip})
        t0 = time.time()
        days = iter_days(a.symbol.lower(), a.start, a.end)
        engine = {"intraday": RealPriceEngine, "recenter": RecenterStraddleEngine,
                  "positional": PositionalStraddleEngine}[kind](params)
        trades = engine.run(days)
        if trades.empty:
            print(f"{name}: no trades")
            continue
        s = summarize(trades, MARGIN)
        by_year = trades.groupby(trades["date"].dt.year)["pnl"].sum().round(0)
        yearly[name] = by_year.to_dict()
        rows.append({"run": name, "trades": s["trades"], "net_pnl": s["net_pnl"], "pf": s["profit_factor"],
                     "win%": s["win_rate_pct"], "avg": s["avg_pnl"], "max_dd": s["max_drawdown"],
                     "worst": s["worst_day"]["pnl"], "costs": s["total_costs"],
                     **{str(y): v for y, v in by_year.items()}})
        tag = name.replace(" ", "_").replace(":", "").replace("±", "pm").replace(">", "").replace("-", "")
        trades.drop(columns=["legs"]).to_csv(OUT_DIR / f"{a.symbol.lower()}_{tag}.csv", index=False)
        print(f"{time.time() - t0:5.0f}s  {name}: net {s['net_pnl']:+,.0f}  PF {s['profit_factor']}  DD {s['max_drawdown']:,.0f}",
              flush=True)
    df = pd.DataFrame(rows)
    slip = a.slip if a.slip is not None else "default"
    df.to_csv(OUT_DIR / f"summary_{a.symbol.lower()}_slip{slip}.csv", index=False)
    (OUT_DIR / f"summary_{a.symbol.lower()}_slip{slip}.json").write_text(json.dumps(rows, indent=1, default=str))
    pd.set_option("display.width", 250, "display.max_columns", 30)
    print(df.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
