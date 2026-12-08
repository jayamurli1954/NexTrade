import json
import subprocess
from datetime import datetime

from trading_app import external_scan as ex

IST = ex.IST

ORB_HIT = {
    "symbol": "TITAN", "setups": ["orb"], "price": 3512.4, "at": "9:35 AM",
    "or_high": 3505.0, "or_low": 3480.0, "pct_over": 0.21, "cas": False,
}
ORB_DOC = {"as_of": "2026-12-08 10:15 IST", "scanned": 500, "hits": [ORB_HIT]}
DAILY_DOC = {"as_of": "2026-12-07", "hits": [{"symbol": "INFY", "setups": ["nr7"]}]}
TM_DOC = {
    "mc": {"p_target": 0.42, "p_stop": 0.31, "p_neither": 0.27, "p_green": 0.55,
           "avg_R_net": 0.081, "pool_sessions": 60, "charges_round_trip": 61.2},
    "history": {"sessions": 60, "triggered": 34, "target": 15, "stop": 11, "close": 8, "avg_R_net": 0.05},
    "verdict": "small edge", "verdict_notes": ["n is small"], "warnings": [],
}


def CHECK(symbol, day, plan, day_low):
    return {"trend_ok": True, "range_ok": True, "zone_ok": True, "passes": True}


class FakeRunner:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, cmd, timeout):
        self.calls.append(cmd)
        script = cmd[4].replace("\\", "/").rsplit("/", 1)[-1]
        sub = cmd[5]
        key = sub if script == "scan.py" else "replay"
        if key in self.fail:
            return subprocess.CompletedProcess(cmd, 2, "", "boom")
        out = {"universe": {"count": 500}, "daily": DAILY_DOC, "orb": ORB_DOC, "replay": TM_DOC}[key]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")

    def subs(self):
        return [c[5] if c[4].endswith("scan.py") else "replay" for c in self.calls]


def _cfg():
    return ex.load_config(path=ex.ROOT / "does-not-exist.json")


def test_clock_and_plan():
    assert ex.clock_24h("9:35 AM") == "09:35"
    assert ex.clock_24h("1:05 PM") == "13:05"
    plan = ex.build_plan(ORB_HIT, lambda p: 28)
    assert plan["entry_time"] == "09:35"
    assert plan["stop"] == 3492.5            # OR midpoint, on the 0.10 tick
    assert plan["target"] == 3532.3          # 1R above entry, rounded up to tick
    assert plan["qty"] == 28 and plan["direction"] == "BUY"
    assert ex.build_plan(dict(ORB_HIT, price=3490.0), lambda p: 1) is None  # entry below stop


def test_before_cut_runs_only_universe_and_daily(tmp_path):
    r = FakeRunner()
    out = ex.run_day(_cfg(), now=datetime(2026, 12, 8, 9, 0, tzinfo=IST), runner=r,
                     qty_for=lambda p: 10, store_dir=tmp_path, checker=CHECK)
    assert r.subs() == ["universe", "daily"]
    assert out["status"] == "waiting_for_orb"
    assert out["daily"][0]["symbol"] == "INFY"
    # every tool runs isolated and in UTF-8
    assert r.calls[0][1:4] == ["-I", "-X", "utf8"]


def test_after_cut_scans_and_replays_then_stops(tmp_path):
    r = FakeRunner()
    now = datetime(2026, 12, 8, 10, 16, tzinfo=IST)
    out = ex.run_day(_cfg(), now=now, runner=r, qty_for=lambda p: 28, store_dir=tmp_path, checker=CHECK)
    assert r.subs() == ["universe", "daily", "orb", "replay"]
    assert out["status"] == "done"
    b = out["breakouts"][0]
    assert b["checks"]["passes"] is True and out["stages"]["checks"]["done"] == 1
    assert b["replay"]["p_target"] == 42.0 and b["history"]["target"] == 15
    replay_cmd = r.calls[-1]
    assert replay_cmd[replay_cmd.index("--until") + 1] == "15:20"
    assert replay_cmd[replay_cmd.index("--entry-time") + 1] == "09:35"
    saved = ex.load_result("2026-12-08", store_dir=tmp_path)
    assert saved["status"] == "done"
    # a second pass does nothing new
    ex.run_day(_cfg(), now=now, runner=r, qty_for=lambda p: 28, store_dir=tmp_path, checker=CHECK)
    assert len(r.calls) == 4
    assert not ex._should_work(now, saved)


def test_no_hits_exit_code_is_not_a_failure(tmp_path):
    class NoHits(FakeRunner):
        def __call__(self, cmd, timeout):
            res = super().__call__(cmd, timeout)
            if cmd[5] == "orb":
                return subprocess.CompletedProcess(cmd, 1, json.dumps(dict(ORB_DOC, hits=[])), "")
            return res

    out = ex.run_day(_cfg(), now=datetime(2026, 12, 8, 11, 0, tzinfo=IST), runner=NoHits(),
                     qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    assert out["stages"]["orb"]["ok"] and out["breakouts"] == [] and out["status"] == "done"


def test_failed_stage_retries_later_not_every_minute(tmp_path):
    r = FakeRunner(fail={"orb"})
    t = datetime(2026, 12, 8, 10, 16, tzinfo=IST)
    out = ex.run_day(_cfg(), now=t, runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    assert out["status"] == "retrying"
    ex.run_day(_cfg(), now=t.replace(minute=17), runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    assert r.subs().count("orb") == 1
    ex.run_day(_cfg(), now=t.replace(minute=32), runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    ex.run_day(_cfg(), now=t.replace(minute=48), runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    out = ex.run_day(_cfg(), now=t.replace(hour=11, minute=30), runner=r, qty_for=lambda p: 1,
                     store_dir=tmp_path, checker=CHECK)
    assert r.subs().count("orb") == 3 and out["status"] == "error"


def test_forced_run_redoes_breakouts(tmp_path):
    r = FakeRunner()
    now = datetime(2026, 12, 8, 12, 0, tzinfo=IST)
    ex.run_day(_cfg(), now=now, runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK)
    ex.run_day(_cfg(), now=now, runner=r, qty_for=lambda p: 1, store_dir=tmp_path, checker=CHECK, force_orb=True)
    assert r.subs() == ["universe", "daily", "orb", "replay", "orb", "replay"]


def test_weekend_and_missing_file(tmp_path):
    sat = datetime(2026, 12, 12, 10, 30, tzinfo=IST)
    assert not ex._should_work(sat, {"status": "not_run"})
    assert ex.load_result("2026-12-12", store_dir=tmp_path)["status"] == "not_run"


# ---------------------------------------------------------------- breakout_checks

from trading_app import breakout_checks as bc  # noqa: E402


def _daily(n=60, start=100.0, step=1.0):
    bars = []
    for i in range(n):
        c = start + i * step
        bars.append({"date": f"2026-{9 + i // 28:02d}-{1 + i % 28:02d}", "o": c - 0.5, "h": c + 1.0,
                     "l": c - 1.0, "c": c})
    return bars


def test_context_uses_only_bars_before_the_day():
    daily = _daily()
    ctx = bc.daily_context(daily, "2026-11-04")  # bars up to 2026-11-03 (index 58)
    assert ctx["prev_close"] == 158.0 and ctx["trend_up"] is True
    assert ctx["range_high"] == 159.0
    assert ctx["atr14"] == 2.0  # high-low 2, |h - prev close| 2
    assert bc.daily_context(daily[:40], "2026-12-31") is None


def test_evaluate_trend_range_zone():
    ctx = {"trend_up": True, "sma50": 90.0, "atr14": 4.0, "range_high": 103.0, "swing_high": 110.0}
    # entry 101, stop 100, target 102: 1R fits ATR (4 - 1 used = 3 left) and sits below 103
    ok = bc.evaluate(ctx, 101.0, 100.0, 102.0, day_low=100.0)
    assert ok["passes"] and ok["resistance"] == 103.0 and ok["room_R"] == 2.0
    # target 104 is past yesterday's high -> zone fails; 3R does not fit what is left of ATR
    bad = bc.evaluate(ctx, 101.0, 100.0, 104.0, day_low=100.0)
    assert not bad["zone_ok"] and bad["range_ok"]  # 3 <= 3
    far = bc.evaluate(ctx, 101.0, 100.0, 105.0, day_low=100.0)
    assert not far["range_ok"]
    # above every level: open air
    air = bc.evaluate(ctx, 111.0, 110.0, 112.0, day_low=110.0)
    assert air["zone_ok"] and air["resistance"] is None
    against = bc.evaluate(dict(ctx, trend_up=False), 101.0, 100.0, 102.0, day_low=100.0)
    assert not against["passes"] and against["range_ok"] and against["zone_ok"]
