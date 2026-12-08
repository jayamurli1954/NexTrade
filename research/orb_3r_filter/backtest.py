"""Does the "probability factor" filter improve NIFTY 500 opening-range breakouts?

For every stock and every day in Yahoo's last ~60 days of 5-minute bars:
  * opening range = 09:15-09:30 (three 5-minute bars)
  * long entry = close of the first bar that closes above the range high, if it closes by 10:15
    (the same cut NexTrade's breakout scan uses)
  * stop = opening-range midpoint (rounded down to tick); targets 1R, 2R and 3R
  * otherwise out at the close of the 15:10-15:15 bar; a bar that touches both stop and target
    counts as the stop (pessimistic)
  * quantity = floor(Rs 1,00,000 / entry), Zerodha-style intraday charges from the time machine

Each trade is tagged with the three checks in trading_app.breakout_checks (trend, range, zones)
computed from daily bars that ended before that day, and the results are grouped by check.

    python -X utf8 research/orb_3r_filter/backtest.py [--limit N] [--pause 0.3]

Output: research/orb_3r_filter/trades.csv and summary.md
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from trading_app import breakout_checks as bc  # noqa: E402

OUT = Path(__file__).resolve().parent
UNIVERSE = ROOT / "storage" / "external_scan" / "work" / "trader-in" / "universe.txt"
TARGETS = (1, 2, 3)


def _tm():
    spec = importlib.util.spec_from_file_location("india_tm_vendored",
                                                  ROOT / "third_party" / "india_day_trader" / "timemachine.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


TM = _tm()


def hm(dt):
    return dt.hour * 60 + dt.minute


def simulate(day_bars, i_entry, entry, stop, target):
    """Walk the bars after the entry bar; return (exit_price, how)."""
    last = None
    for b in day_bars[i_entry + 1:]:
        if hm(b["dt"]) > hm_exit:
            break
        last = b
        if b["l"] <= stop:
            return stop, "stop"
        if b["h"] >= target:
            return target, "target"
    if last is None:
        return entry, "flat"
    return last["c"], "close"


hm_exit = 15 * 60 + 10  # bar starting 15:10 is the last one held


def trades_for(symbol, intraday, daily):
    by_day = defaultdict(list)
    for b in intraday:
        if 9 * 60 + 15 <= hm(b["dt"]) <= 15 * 60 + 25:
            by_day[b["date"]].append(b)
    out = []
    for day, bars in sorted(by_day.items()):
        bars.sort(key=lambda b: b["dt"])
        if len(bars) < 60 or hm(bars[0]["dt"]) != 9 * 60 + 15:
            continue
        orng = bars[:3]
        if [hm(b["dt"]) for b in orng] != [555, 560, 565]:
            continue
        or_high = max(b["h"] for b in orng)
        or_low = min(b["l"] for b in orng)
        i_entry = None
        for i in range(3, len(bars)):
            if hm(bars[i]["dt"]) > 10 * 60 + 10:
                break
            if bars[i]["c"] > or_high:
                i_entry = i
                break
        if i_entry is None:
            continue
        entry = bars[i_entry]["c"]
        stop = TM.round_to_tick((or_high + or_low) / 2.0, "down")
        risk = entry - stop
        if risk <= 0:
            continue
        day_low = min(b["l"] for b in bars[:i_entry + 1])
        ctx = bc.daily_context(daily, day)
        if ctx is None:
            continue
        qty = max(1, int(100000 // entry))
        row = {"symbol": symbol, "date": day, "entry_time": bars[i_entry]["dt"].strftime("%H:%M"),
               "entry": round(entry, 2), "stop": stop, "risk_pct": round(risk / entry * 100, 3), "qty": qty}
        for k in TARGETS:
            target = TM.round_to_tick(entry + k * risk, "up")
            ev = bc.evaluate(ctx, entry, stop, target, day_low)
            exit_price, how = simulate(bars, i_entry, entry, stop, target)
            gross = (exit_price - entry) * qty
            cost = TM.charges(entry * qty, exit_price * qty)["total"]
            row[f"exit_{k}R"] = how
            row[f"net_inr_{k}R"] = round(gross - cost, 2)
            row[f"R_net_{k}R"] = round((gross - cost) / (risk * qty), 3)
            row[f"range_ok_{k}R"] = ev["range_ok"]
            row[f"zone_ok_{k}R"] = ev["zone_ok"]
            row["trend_ok"] = ev["trend_ok"]
            row["atr_used_pct"] = ev["atr_used_pct"]
        out.append(row)
    return out


def summarize(rows):
    lines = ["# ORB + probability-factor filter, NIFTY 500", ""]
    days = sorted({r["date"] for r in rows})
    lines.append(f"{len(rows)} breakouts on {len({r['symbol'] for r in rows})} stocks, "
                 f"{days[0] if days else '-'} to {days[-1] if days else '-'} ({len(days)} sessions). "
                 "Quantity Rs 1 lakh / entry; R after charges.")
    lines.append("")
    for k in TARGETS:
        lines.append(f"## Target {k}R")
        lines.append("")
        lines.append("| Group | Trades | Target hit | Stop hit | Avg R net | Total net Rs | Rs per trade |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        groups = {
            "All breakouts": lambda r: True,
            "Trend OK (above 50-day SMA)": lambda r: r["trend_ok"],
            "Trend against": lambda r: not r["trend_ok"],
            f"Range OK ({k}R fits in ATR left)": lambda r, k=k: r[f"range_ok_{k}R"],
            f"Zone OK (no seller level before {k}R)": lambda r, k=k: r[f"zone_ok_{k}R"],
            "All three OK": lambda r, k=k: r["trend_ok"] and r[f"range_ok_{k}R"] and r[f"zone_ok_{k}R"],
            "All three fail-any": lambda r, k=k: not (r["trend_ok"] and r[f"range_ok_{k}R"] and r[f"zone_ok_{k}R"]),
        }
        for name, f in groups.items():
            g = [r for r in rows if f(r)]
            if not g:
                lines.append(f"| {name} | 0 | | | | | |")
                continue
            n = len(g)
            tgt = sum(1 for r in g if r[f"exit_{k}R"] == "target") / n * 100
            stp = sum(1 for r in g if r[f"exit_{k}R"] == "stop") / n * 100
            avg = sum(r[f"R_net_{k}R"] for r in g) / n
            tot = sum(r[f"net_inr_{k}R"] for r in g)
            lines.append(f"| {name} | {n} | {tgt:.0f}% | {stp:.0f}% | {avg:+.3f} | {tot:,.0f} | {tot / n:,.0f} |")
        lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--pause", type=float, default=0.3)
    a = ap.parse_args()
    symbols = [ln.split("|")[0].strip() for ln in UNIVERSE.read_text(encoding="utf-8").splitlines()
               if ln.strip() and not ln.startswith("#")]
    if a.limit:
        symbols = symbols[:a.limit]
    rows, failed = [], []
    for n, sym in enumerate(symbols, 1):
        try:
            intraday = bc.fetch_bars(sym, "60d", "5m")
            time.sleep(a.pause)
            daily = bc.fetch_daily(sym, "1y")
            time.sleep(a.pause)
            rows.extend(trades_for(sym, intraday, daily))
        except Exception as exc:  # one bad symbol must not stop the run
            failed.append(f"{sym}: {exc}")
        if n % 50 == 0:
            print(f"{n}/{len(symbols)} stocks, {len(rows)} trades", flush=True)
    if rows:
        with open(OUT / "trades.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    text = summarize(rows)
    if failed:
        text += f"\n\n{len(failed)} stocks failed: " + "; ".join(failed[:20])
    (OUT / "summary.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
