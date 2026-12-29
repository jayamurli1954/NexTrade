import csv
import json
from datetime import datetime

from trading_app import trade_audit as ta


def test_exit_labels():
    assert ta.exit_label("AUTO_SQUARE_OFF_15:20") == "Square-off 15:20"
    assert ta.exit_label("DAY_LOSS_LIMIT_₹-2,528(target+₹3000/loss-₹2500)") == "Day loss limit"
    assert ta.exit_label("AUTO_STOP_LOSS_HIT") == "Stop loss"
    assert ta.exit_label("all_sl") == "Both legs stopped"


def test_equity_rows_use_recorded_or_estimated_charges(tmp_path):
    log = [
        {"trade_id": "a", "timestamp": "2026-12-09 09:40:09", "received_timestamp": "2026-12-09T09:38:37+05:30",
         "symbol": "AZAD", "style": "INTRADAY", "strategy": "Golden Ratio Scan", "direction": "BUY",
         "quantity": 37, "entry_price": 2698.3, "exit_price": 2690.2, "exit_reason": "AUTO_STOP_LOSS_HIT",
         "pnl": -299.7, "status": "CLOSED", "gross_pnl": -299.7, "est_charges": 83.4, "net_pnl": -383.1},
        {"trade_id": "b", "timestamp": "2026-08-01 15:15:00", "symbol": "INFY", "style": "INTRADAY",
         "strategy": "Oversold Bounce", "direction": "SELL", "quantity": 10, "entry_price": 1500.0,
         "exit_price": 1490.0, "exit_reason": "AUTO_SQUARE_OFF_15:15", "pnl": 100.0, "status": "CLOSED"},
        {"trade_id": "c", "timestamp": "2026-08-02 10:00:00", "symbol": "X", "status": "OPEN"},
    ]
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"executed_trades_log": log}), encoding="utf-8")
    rows = ta.load_equity(p)
    assert [r["id"] for r in rows] == ["b", "a"]  # sorted by date, open trade dropped
    a = rows[1]
    assert (a["entry_time"], a["exit_time"], a["net"], a["charges"]) == ("09:38", "09:40", -383.1, 83.4)
    assert a["exit_reason"] == "Stop loss" and a["group"] == "Golden Ratio Scan"
    b = rows[0]
    assert "Charges estimated" in b["tags"] and b["charges"] > 0
    assert b["net"] == round(100.0 - b["charges"], 2)


def test_options_rows_take_times_and_spot_from_events(tmp_path):
    with open(tmp_path / "summary.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "strategy", "symbol", "expiry", "atm", "entry_credit",
                                           "exit_reason", "gross_points", "charges", "net_pnl", "legs",
                                           "outage_while_open"])
        w.writeheader()
        w.writerow({"date": "2026-12-09", "strategy": "timed_straddle_nifty", "symbol": "NIFTY",
                    "expiry": "2026-12-15", "atm": 25950, "entry_credit": 387.9, "exit_reason": "all_sl",
                    "gross_points": -55.6, "charges": 142.88, "net_pnl": -3756.88,
                    "legs": "CE:219.7->274.8;PE:168.2->168.7", "outage_while_open": "True"})
    ev = [
        {"ts": "2026-12-09T09:20:10", "kind": "fill", "side": "SELL", "symbol": "NIFTY15DEC2625950CE",
         "price": 219.7, "spot": 25952.55, "reason": "entry", "qty": 65},
        {"ts": "2026-12-09T10:04:45", "kind": "fill", "side": "BUY", "symbol": "NIFTY15DEC2625950PE",
         "price": 168.7, "spot": 25959.95, "reason": "sl", "qty": 65},
    ]
    (tmp_path / "2026-12-09_timed_straddle_nifty_events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in ev), encoding="utf-8")
    [r] = ta.load_options(tmp_path)
    assert (r["entry_time"], r["exit_time"], r["entry"], r["exit"]) == ("09:20", "10:04", 25952.55, 25959.95)
    assert r["net"] == -3756.88 and r["gross"] == -3614.0
    assert "Quote outage while open" in r["tags"] and len(r["markers"]) == 2


def test_orb_rows_carry_three_targets(tmp_path):
    p = tmp_path / "trades.csv"
    fields = ["symbol", "date", "entry_time", "entry", "stop", "risk_pct", "qty", "trend_ok", "atr_used_pct"]
    for k in (1, 2, 3):
        fields += [f"exit_{k}R", f"net_inr_{k}R", f"R_net_{k}R", f"range_ok_{k}R", f"zone_ok_{k}R"]
    row = {"symbol": "TITAN", "date": "2026-12-08", "entry_time": "09:35", "entry": 100.0, "stop": 99.0,
           "risk_pct": 1.0, "qty": 1000, "trend_ok": "True", "atr_used_pct": 30}
    for k, how in ((1, "target"), (2, "stop"), (3, "close")):
        row.update({f"exit_{k}R": how, f"net_inr_{k}R": 10.0 * k, f"R_net_{k}R": 0.1,
                    f"range_ok_{k}R": "True", f"zone_ok_{k}R": "True" if k == 1 else "False"})
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerow(row)
    [r] = ta.load_orb(p)
    v1, v2, v3 = (r["variants"][f"Target {k}R"] for k in (1, 2, 3))
    assert (v1["exit"], v1["target"], v1["exit_reason"]) == (101.0, 101.0, "Target")
    assert (v2["exit"], v2["exit_reason"]) == (99.0, "Stop loss")
    assert v3["exit"] is None and v3["exit_reason"] == "15:15 close"
    assert "All 3 checks ✓" in v1["vtags"] and "All 3 checks ✓" not in v2["vtags"]


def test_load_groups_and_unknown_source():
    data = ta.load("orb")
    assert data["groups"] == ["Target 1R", "Target 2R", "Target 3R"]
    try:
        ta.load("nope")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown source accepted")


def test_day_bars_filters_the_day_and_validates_input():
    from trading_app.breakout_checks import IST

    def fake(sym):
        return [{"dt": datetime(2026, 12, 8, 9, 15, tzinfo=IST), "date": "2026-12-08", "o": 1, "h": 2, "l": 0.5, "c": 1.5},
                {"dt": datetime(2026, 12, 9, 9, 15, tzinfo=IST), "date": "2026-12-09", "o": 1, "h": 2, "l": 0.5, "c": 1.5}]

    ta._bar_cache.clear()
    out = ta.day_bars("TESTSYM", "2026-12-08", fetch=fake)
    assert [b["t"] for b in out["bars"]] == ["09:15"]
    assert ta.day_bars("TESTSYM", "2026-11-01", fetch=fake)["bars"] == []
    assert ta.day_bars("BAD SYMBOL!", "2026-12-08", fetch=fake)["error"]
