"""Matched-date hedge comparison for the six options-paper configurations.

NIFTY runs use real historical one-minute bars. BANKNIFTY monthly uses NSE daily OHLC
because the available one-minute archive predates the monthly-only regime. The daily
proxy uses session open/close and holds hedges through close; it cannot replay 15:05 or
the intraday exit price of a wing at a short stop.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from research.arass.excel_index_loader import DEFAULT_INDEX_EXCEL, SHEET_MAP, load_excel_sheet_ohlcv
from research.real_options.daily_proxy import ProxyParams, daily_from_bhavcopy, run_proxy_straddle
from research.real_options.engine import RealPriceEngine
from research.real_options.store import iter_days
from research.real_options.variants import PositionalStraddleEngine
from research.timed_straddle.costs import fill_cost
from research.timed_straddle.strangle import PremiumStrangleParams
from trading_app.options_paper.runner import spec_to_params

ROOT = Path(__file__).resolve().parents[1]
WIDTHS = {"NIFTY": (300, 500, 1000, 1500), "BANKNIFTY": (500, 1000, 1500, 2000)}


def variants(spec, low_wing_slip=False):
    _, params, _ = spec_to_params(spec)
    if low_wing_slip:
        params = replace(params, wing_slippage_points=.10 if params.symbol == "NIFTY" else .20)
    out = {"current": params}
    if isinstance(params, PremiumStrangleParams) and params.hedge_premium is not None:
        out["unhedged"] = replace(params, buy_wings=False, hedge_premium=None, hedge_points=None)
    for width in WIDTHS[params.symbol]:
        fields = dict(buy_wings=True, wing_points=float(width))
        if isinstance(params, PremiumStrangleParams):
            fields.update(hedge_premium=None, hedge_points=None)
        if params.symbol == "BANKNIFTY":
            fields["sell_wing_on_stop"] = False
        out[f"wings_{width}"] = replace(params, **fields)
    return out


def paired_summary(name, dataset, trade_rows):
    frames = {key: pd.DataFrame(rows).sort_values("date").reset_index(drop=True) for key, rows in trade_rows.items() if rows}
    if len(frames) != len(trade_rows):
        raise RuntimeError(f"{name}: no trades for some variants")
    common = set.intersection(*(set(df["date"]) for df in frames.values()))
    if not common:
        raise RuntimeError(f"{name}: no common trading dates")
    rows, detail = [], []
    for variant, df in frames.items():
        paired = df[df["date"].isin(common)].copy()
        pnl = paired["pnl"]
        cumulative = pnl.cumsum().to_numpy()
        dd = cumulative - np.maximum.accumulate(np.r_[0, cumulative])[1:]
        losses = pnl[pnl < 0].sum()
        rows.append({"strategy": name, "dataset": dataset, "variant": variant,
                     "available_trades": len(df), "paired_trades": len(paired),
                     "start": str(paired["date"].min().date()), "end": str(paired["date"].max().date()),
                     "net_pnl": round(float(pnl.sum()), 2), "avg_pnl": round(float(pnl.mean()), 2),
                     "profit_factor": round(float(pnl[pnl > 0].sum() / -losses), 2) if losses else None,
                     "win_rate_pct": round(float((pnl > 0).mean() * 100), 2),
                     "max_drawdown": round(float(dd.min()), 2), "worst_trade": round(float(pnl.min()), 2),
                     "charges": round(float(paired["costs"].sum()), 2)})
        detail.append(paired.assign(strategy=name, dataset=dataset, variant=variant))
    baseline = next(r["net_pnl"] for r in rows if r["variant"] == "current")
    for row in rows:
        row["pnl_change_vs_current"] = round(row["net_pnl"] - baseline, 2)
    return rows, detail


def minute_comparison(specs, low_wing_slip=False):
    plans = {spec["name"]: (spec, variants(spec, low_wing_slip)) for spec in specs}
    traces = {name: {key: [] for key in params} for name, (_, params) in plans.items()}
    intraday = {name: {key: RealPriceEngine(p, paper_selection=True) for key, p in params.items()}
                for name, (spec, params) in plans.items() if spec["type"] != "positional_straddle"}
    overnight = {name: {key: PositionalStraddleEngine(p) for key, p in params.items()}
                 for name, (spec, params) in plans.items() if spec["type"] == "positional_straddle"}

    def finish_cycle(days):
        if not days:
            return
        for name, engines in overnight.items():
            for key, engine in engines.items():
                for result in engine._cycle(days):
                    if (result.dte == engine.p.entry_days_before_expiry and
                            result.date.weekday() in engine.p.trade_weekdays and result.expiry.weekday() in engine.p.trade_weekdays):
                        traces[name][key].append(result.__dict__)

    cycle = []
    for day in iter_days("nifty"):
        if cycle and cycle[-1].expiry != day.expiry:
            finish_cycle(cycle)
            cycle = []
        cycle.append(day)
        for name, engines in intraday.items():
            for key, engine in engines.items():
                dte = (day.expiry - day.day).days
                if day.day.weekday() not in engine.p.trade_weekdays or dte < 0 or engine.p.max_dte is not None and dte > engine.p.max_dte:
                    continue
                result = engine._run_day(day, dte)
                if result is not None:
                    traces[name][key].append(result.__dict__)
    finish_cycle(cycle)
    rows, details = [], []
    for name, trace in traces.items():
        r, d = paired_summary(name, "NIFTY real 1-minute nearest-expiry 2020-2024", trace)
        rows.extend(r)
        details.extend(d)
        print(name, [(x["variant"], x["paired_trades"], x["net_pnl"]) for x in r], flush=True)
    return rows, details


def monthly_comparison(spec, excel, low_wing_slip=False):
    name = spec["name"]
    plans = variants(spec, low_wing_slip)
    traces = {key: [] for key in plans}
    index = load_excel_sheet_ohlcv(excel, SHEET_MAP["BANKNIFTY"])
    for day in daily_from_bhavcopy("BANKNIFTY", index["open"], start="2024-11-21", end=str(index.index.max().date())):
        dte = (day.expiry - day.day).days
        if dte > spec["max_dte"] or day.day.weekday() not in plans["current"].trade_weekdays:
            continue
        params = plans["current"]
        proxy = ProxyParams(symbol="BANKNIFTY", sl_pct=params.sl_pct, slippage=params.slip,
                            lot_size=params.qty, brokerage=params.brokerage_per_order)
        baseline = run_proxy_straddle([day], proxy)
        if baseline.empty:
            continue
        row = baseline.iloc[0].to_dict()
        traces["current"].append(row)
        for key, p in plans.items():
            if key == "current":
                continue
            wings = []
            for opt, strike in (("CE", row["atm"] + p.wing_points), ("PE", row["atm"] - p.wing_points)):
                found = day.chain[(day.chain.strike == strike) & (day.chain.option_type == opt)]
                if found.empty:
                    break
                wing = found.iloc[0]
                entry = float(wing["open"]) + p.wing_slip
                exitp = max(float(wing["close"]) - p.wing_slip, .05)
                if not np.isfinite(entry + exitp):
                    break
                charges = fill_cost(entry, p.qty, "BUY", p.brokerage_per_order) + fill_cost(exitp, p.qty, "SELL", p.brokerage_per_order)
                wings.append((exitp-entry, charges))
            if len(wings) != 2:
                continue
            gross = row["gross_points"] + sum(wing[0] for wing in wings)
            costs = row["costs"] + sum(wing[1] for wing in wings)
            traces[key].append({**row, "gross_points": gross, "costs": costs, "pnl": gross*p.qty-costs})
    rows, details = paired_summary(name, "BANKNIFTY monthly NSE daily OHLC proxy (open/close)", traces)
    print(name, [(r["variant"], r["paired_trades"], r["net_pnl"]) for r in rows], flush=True)
    return rows, details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT/"config/options_paper.json")
    parser.add_argument("--excel", type=Path, default=DEFAULT_INDEX_EXCEL)
    parser.add_argument("--out", type=Path, default=ROOT/"reports/options/hedge_comparison")
    parser.add_argument("--low-wing-slip", action="store_true", help="Sensitivity: 0.10 NIFTY / 0.20 BANKNIFTY points per hedge fill; shorts unchanged")
    args = parser.parse_args()
    specs = json.loads(args.config.read_text(encoding="utf-8"))["strategies"]
    rows, details = minute_comparison([s for s in specs if s["symbol"] == "NIFTY"], args.low_wing_slip)
    monthly_rows, monthly_details = monthly_comparison(next(s for s in specs if s["symbol"] == "BANKNIFTY"), args.excel, args.low_wing_slip)
    rows.extend(monthly_rows)
    details.extend(monthly_details)
    args.out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(args.out/"profitability.csv", index=False)
    pd.concat(details, ignore_index=True).to_csv(args.out/"matched_trades.csv", index=False)
    print(f"Saved {args.out/'profitability.csv'}")


if __name__ == "__main__":
    main()
