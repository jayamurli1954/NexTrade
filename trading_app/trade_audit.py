"""Trade audit: one normalized trade list for the /audit page, from three sources.

* equity  - intraday paper trades (storage/paper_positions_state.json, executed_trades_log)
* options - options paper lane (logs/options_paper/summary.csv + the day's events.jsonl)
* orb     - the NIFTY 500 opening-range-breakout backtest (research/orb_3r_filter/trades.csv),
            one row per breakout and target (1R / 2R / 3R)

Every row has the same keys so the page can filter, total and chart them the same way:

    id, group, date, entry_time, exit_time, symbol, instrument, strategy, direction,
    entry, exit, qty, gross, charges, net, exit_reason, tags, chart_symbol, markers, levels, detail

``group`` is what the page's mode cards are built from: the strategy for paper trades, the target
for the backtest. Intraday bars for the detail chart come from Yahoo (5-minute bars, last ~60 days).
"""

from __future__ import annotations

import csv
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
PAPER_STATE = ROOT / "storage" / "paper_positions_state.json"
OPTIONS_DIR = ROOT / "logs" / "options_paper"
ORB_TRADES = ROOT / "research" / "orb_3r_filter" / "trades.csv"
PAGE_PATH = Path(__file__).with_name("trade_audit.html")
IST = timezone(timedelta(hours=5, minutes=30))

SOURCES = {
    "equity": "Equity paper trades",
    "options": "Options paper trades",
    "orb": "ORB breakout backtest (NIFTY 500)",
}

INDEX_YAHOO = {"NIFTY": "%5ENSEI", "BANKNIFTY": "%5ENSEBANK", "FINNIFTY": "NIFTY_FIN_SERVICE.NS"}


# ----------------------------------------------------------------- helpers

def _f(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else v  # NaN -> None


def _hm(text: Any) -> Optional[str]:
    """'2026-12-09 09:40:09', '2026-12-09T09:38:37.497+05:30', '09:40' -> '09:40'."""
    m = re.search(r"(\d{1,2}):(\d{2})", str(text or ""))
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


def exit_label(reason: Any) -> str:
    r = str(reason or "").strip()
    u = r.upper()
    if u.startswith("AUTO_SQUARE_OFF_"):
        return "Square-off " + r.rsplit("_", 1)[-1]
    if u.startswith("DAY_PROFIT_TARGET"):
        return "Day profit target"
    if u.startswith("DAY_LOSS_LIMIT"):
        return "Day loss limit"
    table = {
        "AUTO_STOP_LOSS_HIT": "Stop loss", "AUTO_TARGET_HIT": "Target", "AUTO_TRAILING_STOP_HIT": "Trailing stop",
        "PAPER_KILL_ALL": "Kill switch", "USER_MANUAL_CLOSE": "Manual close", "USER_CLOSE": "Manual close",
        "ALL_SL": "Both legs stopped", "TIME_EXIT": "Time exit", "TARGET": "Target", "MAX_LOSS": "Max loss",
        "STOP": "Stop loss", "CLOSE": "Day close", "FLAT": "No move",
    }
    return table.get(u, r.replace("_", " ").capitalize() if r else "—")


# ----------------------------------------------------------------- equity paper trades

_TM = None


def _equity_charges(entry: float, exit_: float, qty: int) -> float:
    """Standard intraday charge list (the vendored time machine's) for rows without recorded charges."""
    global _TM
    try:
        if _TM is None:
            import importlib.util

            spec = importlib.util.spec_from_file_location(
                "india_tm_vendored_audit", ROOT / "third_party" / "india_day_trader" / "timemachine.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            _TM = mod
        return float(_TM.charges(entry * qty, exit_ * qty)["total"])
    except Exception:
        return 0.0


def load_equity(path: Path = PAPER_STATE) -> List[Dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            log = json.load(fh).get("executed_trades_log") or []
    except FileNotFoundError:
        return []
    rows = []
    for t in log:
        if str(t.get("status", "CLOSED")).upper() != "CLOSED":
            continue
        entry, exit_ = _f(t.get("entry_price")), _f(t.get("exit_price"))
        qty = int(_f(t.get("quantity")) or 0)
        if entry is None or exit_ is None or qty <= 0:
            continue
        direction = str(t.get("direction") or "BUY").upper()
        gross = _f(t.get("gross_pnl"))
        if gross is None:
            gross = _f(t.get("pnl"))
        if gross is None:
            gross = (exit_ - entry) * qty * (1 if direction == "BUY" else -1)
        charges = _f(t.get("est_charges"))
        estimated = charges is None
        if estimated:
            charges = round(_equity_charges(entry, exit_, qty), 2)
        net = _f(t.get("net_pnl"))
        if net is None:
            net = gross - charges
        closed_at = str(t.get("timestamp") or "")
        opened_at = str(t.get("received_timestamp") or t.get("quote_timestamp") or closed_at)
        date = closed_at[:10]
        e_hm, x_hm = _hm(opened_at), _hm(closed_at)
        tags = [str(t.get("style") or "").title() or "Intraday", direction.title()]
        if estimated:
            tags.append("Charges estimated")
        rows.append({
            "id": str(t.get("trade_id") or f"eq{len(rows)}"),
            "group": str(t.get("strategy") or "Unknown"),
            "date": date, "entry_time": e_hm, "exit_time": x_hm,
            "symbol": str(t.get("symbol") or ""), "instrument": str(t.get("symbol") or ""),
            "strategy": str(t.get("strategy") or ""), "direction": direction,
            "entry": entry, "exit": exit_, "qty": qty,
            "gross": round(gross, 2), "charges": round(charges, 2), "net": round(net, 2),
            "exit_reason": exit_label(t.get("exit_reason")), "tags": tags,
            "chart_symbol": str(t.get("symbol") or ""),
            "markers": [m for m in (
                {"time": e_hm, "price": entry, "kind": "entry", "label": f"{direction} {entry:g}"},
                {"time": x_hm, "price": exit_, "kind": "exit", "label": f"Exit {exit_:g}"},
            ) if m["time"]],
            "levels": [],
            "detail": {
                "Fill source": t.get("fill_price_source") or "—",
                "Decision price": t.get("decision_price"),
                "Quote quality": t.get("quote_quality") or "—",
                "Raw exit reason": t.get("exit_reason") or "—",
            },
        })
    rows.sort(key=lambda r: (r["date"], r["entry_time"] or ""))
    return rows


# ----------------------------------------------------------------- options paper trades

def _options_events(date: str, strategy: str, root: Path) -> List[Dict[str, Any]]:
    path = root / f"{date}_{strategy}_events.jsonl"
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except FileNotFoundError:
        pass
    return out


def load_options(root: Path = OPTIONS_DIR) -> List[Dict[str, Any]]:
    path = root / "summary.csv"
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            summary = list(csv.DictReader(fh))
    except FileNotFoundError:
        return []
    rows = []
    for i, s in enumerate(summary):
        date, strategy = s.get("date") or "", s.get("strategy") or ""
        symbol = (s.get("symbol") or "NIFTY").upper()
        events = _options_events(date, strategy, root)
        fills = [e for e in events if e.get("kind") == "fill"]
        entries = [e for e in fills if e.get("reason") == "entry"]
        exits = [e for e in fills if e.get("reason") != "entry"]
        e_hm = _hm(entries[0]["ts"]) if entries else None
        x_hm = _hm(exits[-1]["ts"]) if exits else None
        markers = []
        for e in fills:
            spot = _f(e.get("spot"))
            if not spot:  # 0 = filled while the index price was unavailable
                continue
            leg = str(e.get("symbol") or "")[-2:]
            markers.append({"time": _hm(e.get("ts")), "price": spot,
                            "kind": "entry" if e.get("reason") == "entry" else "exit",
                            "label": f"{e.get('side', '')} {leg} {e.get('price')} ({e.get('reason')})"})
        spot_in = next((m["price"] for m in markers if m["kind"] == "entry"), None)
        spot_out = next((m["price"] for m in reversed(markers) if m["kind"] == "exit"), None)
        gross_pts = _f(s.get("gross_points"))
        net = _f(s.get("net_pnl")) or 0.0
        charges = _f(s.get("charges")) or 0.0
        tags = []
        if str(s.get("outage_while_open", "")).lower() == "true":
            tags.append("Quote outage while open")
        if strategy:
            tags.append("Expiry day" if s.get("expiry") == date else "Not expiry day")
        rows.append({
            "id": f"op{i}",
            "group": strategy or "options",
            "date": date, "entry_time": e_hm, "exit_time": x_hm,
            "symbol": symbol, "instrument": (s.get("legs") or "").replace(";", "  ·  "),
            "strategy": strategy, "direction": "SELL",
            "entry": spot_in, "exit": spot_out, "qty": int(_f(entries[0].get("qty")) or 0) if entries else None,
            "gross": round(net + charges, 2), "charges": round(charges, 2), "net": round(net, 2),
            "exit_reason": exit_label(s.get("exit_reason")), "tags": tags,
            "chart_symbol": symbol, "markers": markers, "levels": [],
            "detail": {
                "Expiry": s.get("expiry") or "—", "ATM": s.get("atm") or "—",
                "Entry credit (pts)": s.get("entry_credit") or "—",
                "Gross (pts)": gross_pts if gross_pts is not None else "—",
                "Fill vs model (pts)": s.get("fill_vs_model_points") or "—",
                "MTM peak": f"{s.get('mtm_peak') or '—'} at {_hm(s.get('mtm_peak_time')) or '—'}",
                "MTM low": f"{s.get('mtm_low') or '—'} at {_hm(s.get('mtm_low_time')) or '—'}",
                "Quote outages": f"{s.get('quote_outages') or 0} ({s.get('quote_outage_s') or 0}s)",
            },
        })
    rows.sort(key=lambda r: (r["date"], r["entry_time"] or ""))
    return rows


# ----------------------------------------------------------------- ORB backtest

def _risk_bucket(pct: Optional[float]) -> str:
    if pct is None:
        return "Stop ?"
    if pct < 0.56:
        return "Stop < 0.56%"
    if pct < 1.1:
        return "Stop 0.56–1.1%"
    return "Stop > 1.1%"


def load_orb(path: Path = ORB_TRADES) -> List[Dict[str, Any]]:
    """One row per breakout; ``variants`` holds the 1R / 2R / 3R results (the page's mode cards).
    Markers and stop/target lines are drawn by the page from entry / stop / target."""
    try:
        fh = open(path, encoding="utf-8", newline="")
    except FileNotFoundError:
        return []
    rows = []
    how_label = {"target": "Target", "stop": "Stop loss", "close": "15:15 close", "flat": "No bars"}
    with fh:
        for i, t in enumerate(csv.DictReader(fh)):
            entry, stop = _f(t.get("entry")), _f(t.get("stop"))
            if entry is None or stop is None:
                continue
            risk = entry - stop
            trend = t.get("trend_ok") == "True"
            variants = {}
            for k in (1, 2, 3):
                how = t.get(f"exit_{k}R") or ""
                target = round(entry + k * risk, 2)
                range_ok = t.get(f"range_ok_{k}R") == "True"
                zone_ok = t.get(f"zone_ok_{k}R") == "True"
                vtags = ["Range ✓" if range_ok else "Range ✗", "Zone ✓" if zone_ok else "Zone ✗"]
                if trend and range_ok and zone_ok:
                    vtags.append("All 3 checks ✓")
                variants[f"Target {k}R"] = {
                    "net": round(_f(t.get(f"net_inr_{k}R")) or 0.0, 2),
                    "exit": target if how == "target" else stop if how == "stop" else None,
                    "exit_reason": how_label.get(how, how), "target": target,
                    "r": _f(t.get(f"R_net_{k}R")), "vtags": vtags,
                }
            rows.append({
                "id": f"orb{i}", "date": t.get("date") or "", "entry_time": t.get("entry_time"),
                "symbol": t.get("symbol") or "", "entry": entry, "stop": stop,
                "qty": int(_f(t.get("qty")) or 0), "direction": "BUY",
                "tags": ["Trend ✓" if trend else "Trend ✗", _risk_bucket(_f(t.get("risk_pct")))],
                "risk_pct": _f(t.get("risk_pct")), "atr_used": _f(t.get("atr_used_pct")),
                "variants": variants,
            })
    rows.sort(key=lambda r: (r["date"], r["entry_time"] or "", r["symbol"]))
    return rows


LOADERS = {"equity": load_equity, "options": load_options, "orb": load_orb}


def load(source: str) -> Dict[str, Any]:
    if source not in LOADERS:
        raise ValueError(f"unknown source {source!r}")
    rows = LOADERS[source]()
    groups: List[str] = []
    for r in rows:
        if "group" in r and r["group"] not in groups:
            groups.append(r["group"])
    if source == "orb":
        groups = ["Target 1R", "Target 2R", "Target 3R"]
    notes = {
        "equity": "Paper fills at live Angel prices. Rows without recorded charges use the standard intraday charge list.",
        "options": "Times and markers come from the lane's fill events; the chart shows the index spot.",
        "orb": "Backtest, not trades taken: entry on the first 5-min close above the 09:15-09:30 high by 10:15, "
               "stop at the range midpoint, out at 15:15. Each breakout appears once per target.",
    }
    return {"source": source, "label": SOURCES[source], "sources": SOURCES, "groups": groups,
            "rows": rows, "note": notes[source],
            "generated_at": datetime.now(IST).isoformat(timespec="seconds")}


# ----------------------------------------------------------------- intraday bars for the chart

_bar_cache: Dict[str, Any] = {}
_bar_lock = threading.Lock()
BAR_TTL = 600


def _yahoo_5m(symbol: str) -> List[Dict[str, Any]]:
    from trading_app import breakout_checks as bc

    sym = symbol.upper()
    if sym in INDEX_YAHOO:
        scan = bc.scan_module()
        text = scan.yahoo_get(f"/v8/finance/chart/{INDEX_YAHOO[sym]}?range=60d&interval=5m")
        return bc.bars_from_series(scan.parse_chart(text, sym))
    return bc.fetch_bars(sym, "60d", "5m")


def day_bars(symbol: str, date: str, fetch=_yahoo_5m) -> Dict[str, Any]:
    if not re.fullmatch(r"[A-Z0-9&\-_]{1,30}", symbol.upper()) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return {"bars": [], "error": "bad symbol or date"}
    key = symbol.upper()
    with _bar_lock:
        hit = _bar_cache.get(key)
    if not hit or time.time() - hit[0] > BAR_TTL:
        try:
            bars = fetch(key)
        except Exception as exc:
            return {"bars": [], "error": f"no intraday data: {exc}"}
        hit = (time.time(), bars)
        with _bar_lock:
            _bar_cache[key] = hit
    out = [{"t": b["dt"].strftime("%H:%M"), "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]}
           for b in hit[1] if b["date"] == date and "09:15" <= b["dt"].strftime("%H:%M") <= "15:25"]
    if not out:
        return {"bars": [], "error": "Yahoo keeps only about 60 days of 5-minute bars; none for this day."}
    return {"bars": out}


def render_page() -> str:
    return PAGE_PATH.read_text(encoding="utf-8")
