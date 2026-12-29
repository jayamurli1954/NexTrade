"""
Daily + cumulative reporting for the options paper lane, built from ``logs/options_paper/summary.csv``
(one row per strategy per completed day). Mirrors the equity side: JSON for the dashboard and an Excel
workbook saved under ``reports/options/``.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from trading_app.options_paper.ledger import DEFAULT_DIR, unresolved_states

ROOT = Path(__file__).resolve().parents[2]
REPORT_DIR = ROOT / "reports" / "options"


def load_summary(log_dir: Path = DEFAULT_DIR) -> pd.DataFrame:
    path = Path(log_dir) / "summary.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    if df.empty:
        return df
    df["date"] = pd.to_datetime(df["date"]).dt.date
    for c in ("entry_credit", "gross_points", "charges", "net_pnl", "model_entry_credit", "fill_vs_model_points",
              "quote_outages", "quote_outage_s", "mtm_peak", "mtm_low"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    # Keep one result per position ledger, then attribute realised P&L to its actual exit day.
    df = df.drop_duplicates(["date", "strategy"], keep="last").copy()
    if "exit_date" in df:
        actual_exit = pd.to_datetime(df["exit_date"], errors="coerce").dt.date
        df["date"] = actual_exit.where(actual_exit.notna(), df["date"])
    return df.sort_values(["date", "strategy"]).reset_index(drop=True)


def _max_drawdown(series: pd.Series) -> float:
    cum = series.cumsum()
    peak = cum.cummax().clip(lower=0)
    return float((cum - peak).min()) if len(cum) else 0.0


def strategy_stats(df: pd.DataFrame) -> List[Dict[str, Any]]:
    rows = []
    for name, g in list(df.groupby("strategy")) + [("ALL STRATEGIES", df)]:
        if g.empty:
            continue
        daily = g.groupby("date")["net_pnl"].sum()
        # How much of each trade's best MTM was not kept (only rows that recorded a peak).
        if "mtm_peak" in g.columns:
            has_peak = g[g["mtm_peak"].notna()]
            giveback = has_peak["mtm_peak"] - has_peak["net_pnl"]
        else:
            giveback = pd.Series(dtype=float)
        wins = daily[daily > 0]
        losses = daily[daily <= 0]
        rows.append({
            "strategy": name,
            "days": int(daily.size),
            "net_pnl": round(float(daily.sum()), 2),
            "avg_per_day": round(float(daily.mean()), 2),
            "win_rate_pct": round(100.0 * len(wins) / len(daily), 1),
            "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
            "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
            "best_day": round(float(daily.max()), 2),
            "worst_day": round(float(daily.min()), 2),
            "max_drawdown": round(_max_drawdown(daily), 2),
            "charges": round(float(g["charges"].sum()), 2),
            "avg_fill_vs_model_pts": (round(float(g["fill_vs_model_points"].mean()), 2)
                                      if g["fill_vs_model_points"].notna().any() else None),
            "days_with_outage": (int((g["quote_outages"].fillna(0) > 0).sum())
                                 if "quote_outages" in g.columns else 0),
            "days_with_peak": int(giveback.size),
            "avg_giveback": round(float(giveback.mean()), 2) if giveback.size else None,
        })
    return rows


def load_outages(log_dir: Path = DEFAULT_DIR) -> pd.DataFrame:
    """Every ``quote_outage`` event from the per-strategy event logs (also covers skipped days)."""
    rows = []
    for path in sorted(Path(log_dir).glob("*_events.jsonl")):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") != "quote_outage":
                    continue
                rows.append({
                    "date": str(rec.get("start", ""))[:10], "strategy": rec.get("strategy"),
                    "start": str(rec.get("start", ""))[11:19], "end": str(rec.get("end", ""))[11:19],
                    "seconds": rec.get("seconds"), "phase_at_start": rec.get("phase_at_start"),
                    "position_open": rec.get("position_open"),
                    "ongoing_at_exit": rec.get("ongoing_at_exit"), "reason": rec.get("reason"),
                })
    cols = ["date", "strategy", "start", "end", "seconds", "phase_at_start", "position_open",
            "ongoing_at_exit", "reason"]
    return pd.DataFrame(rows, columns=cols)


def daily_table(df: pd.DataFrame) -> pd.DataFrame:
    """Rows = dates; one column per strategy (net P&L) + day total + cumulative total."""
    pv = df.pivot_table(index="date", columns="strategy", values="net_pnl", aggfunc="sum").fillna(0.0)
    pv["day_total"] = pv.sum(axis=1)
    pv["cumulative"] = pv["day_total"].cumsum()
    return pv.round(2)


def build_report(log_dir: Path = DEFAULT_DIR) -> Dict[str, Any]:
    df = load_summary(log_dir)
    unresolved = unresolved_report(log_dir)
    if df.empty:
        return {"has_data": False, "stats": [], "daily": [], "strategies": [], "cumulative_by_strategy": {},
                "unresolved": unresolved}
    dt = daily_table(df)
    strategies = [c for c in dt.columns if c not in ("day_total", "cumulative")]
    cum_by = {s: [{"date": str(d), "cum": round(float(v), 2)} for d, v in dt[s].cumsum().items()] for s in strategies}
    cum_by["ALL"] = [{"date": str(d), "cum": float(v)} for d, v in dt["cumulative"].items()]
    return {
        "has_data": True,
        "unresolved": unresolved,
        "first_day": str(df["date"].min()),
        "last_day": str(df["date"].max()),
        "strategies": strategies,
        "stats": strategy_stats(df),
        "daily": [{"date": str(d), **{k: float(v) for k, v in row.items()}} for d, row in dt.iloc[::-1].iterrows()],
        "cumulative_by_strategy": cum_by,
    }


def unresolved_report(log_dir: Path = DEFAULT_DIR, asof: Optional[date] = None):
    today = asof or date.today()
    return [{"strategy": name, "entry_date": entry, "expiry": state["expiry"],
             "status": ("RECONCILIATION_REQUIRED" if state["expiry"] < today.isoformat() or (state.get("extra") or {}).get("reconciliation_required")
                        else "EXIT_PENDING" if (state.get("extra") or {}).get("pending_exit") else "OPEN"),
             "contract": leg["symbol"], "entry": leg["entry"], "stop": leg.get("stop")}
            for name, entry, _, state in unresolved_states(log_dir, today)
            for leg in state["legs"] if leg.get("exit") is None]


def write_excel(log_dir: Path = DEFAULT_DIR, out_dir: Path = REPORT_DIR, asof: Optional[date] = None) -> Optional[Path]:
    df = load_summary(log_dir)
    unresolved = unresolved_report(log_dir, asof)
    if df.empty and not unresolved:
        return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"Options_Paper_Report_{(asof or date.today()).strftime('%Y%m%d')}.xlsx"
    stats = pd.DataFrame(strategy_stats(df)) if not df.empty else pd.DataFrame()
    dt = daily_table(df).reset_index() if not df.empty else pd.DataFrame()
    trade_cols = ["date", "entry_date", "exit_date", "strategy", "symbol", "expiry", "atm", "entry_credit", "exit_reason", "gross_points",
                  "charges", "net_pnl", "model_entry_credit", "fill_vs_model_points",
                  "quote_outages", "quote_outage_s", "outage_while_open",
                  "mtm_peak", "mtm_peak_time", "mtm_low", "mtm_low_time", "legs"]
    trades = df[[c for c in trade_cols if c in df.columns]].copy()
    outages = load_outages(log_dir)
    legs_rows = []
    for _, r in df.iterrows():
        for part in str(r.get("legs", "") or "").split(";"):
            if "->" not in part:
                continue
            sym, rest = part.split(":", 1)
            entry, rest = rest.split("->", 1)
            exitp, why = (rest.split("(", 1) + [""])[:2]
            legs_rows.append({"date": r["date"], "strategy": r["strategy"], "contract": sym,
                              "entry": float(entry), "exit": float(exitp), "exit_reason": why.rstrip(")")})
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        stats.to_excel(xw, sheet_name="Summary", index=False)
        dt.to_excel(xw, sheet_name="Daily & Cumulative", index=False)
        trades.to_excel(xw, sheet_name="Strategy-days", index=False)
        pd.DataFrame(legs_rows).to_excel(xw, sheet_name="Legs", index=False)
        outages.to_excel(xw, sheet_name="Quote outages", index=False)
        if unresolved:
            pd.DataFrame(unresolved, columns=["strategy", "entry_date", "expiry", "status", "contract", "entry", "stop"]).to_excel(xw, sheet_name="Unresolved positions", index=False)
        for ws in xw.book.worksheets:
            for col in ws.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
            ws.freeze_panes = "B2"
    return path
