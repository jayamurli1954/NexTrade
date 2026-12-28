"""Fault-injection tests. Every quote and order fill is simulated; no broker access."""
from datetime import date, datetime, timedelta
import csv
import subprocess
import sys
import threading

import pytest

from research.timed_straddle.params import TimedStraddleParams
from trading_app.options_paper.instruments import INDEX_TOKENS, OptionChainIndex
from trading_app.options_paper.ledger import PaperLedger
from trading_app.options_paper.margin import combined_margin, estimate_margin
from trading_app.options_paper.quotes import AngelQuoteSource, Quote, WebSocketQuoteSource
from trading_app.options_paper.runner import run_strategies
from trading_app.options_paper.safety import SafetyPolicy, SafetySupervisor, external_watchdog_check, read_safety
from trading_app.options_paper.straddle import TimedStraddlePaper

DAY = date(2026, 12, 22)
SPOT, VIX = INDEX_TOKENS["NIFTY"], INDEX_TOKENS["INDIAVIX"]
CHAIN = OptionChainIndex.from_token_map({"NFO:NIFTY22DEC2625500CE": "ce", "NFO:NIFTY22DEC2625500PE": "pe",
                                        "NFO:NIFTY22DEC2626000CE": "wc", "NFO:NIFTY22DEC2625000PE": "wp"})


class Clock:
    def __init__(self, hour=9, minute=20):
        self.now = datetime.combine(DAY, datetime.min.time()).replace(hour=hour, minute=minute)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


def quotes(now, call=100, put=100):
    return {SPOT: Quote(SPOT, 25500, feed_time=now), VIX: Quote(VIX, 14, feed_time=now),
            "ce": Quote("ce", call, call-0.25, call+0.25, now),
            "pe": Quote("pe", put, put-0.25, put+0.25, now),
            "wc": Quote("wc", 10, 9.75, 10.25, now), "wp": Quote("wp", 10, 9.75, 10.25, now)}


def strategy(root, name="test", **kwargs):
    p = TimedStraddleParams(symbol="NIFTY", lot_size=65, entry_hm=(9,20), exit_hm=(9,23), **kwargs)
    return TimedStraddlePaper(p, CHAIN, PaperLedger(name, DAY, root), DAY, name=name)


def safety(root, clock, **kwargs):
    return SafetySupervisor(root, DAY, SafetyPolicy(**kwargs), clock=clock, notify=lambda record: None)


def entered(root, clock, **kwargs):
    s = strategy(root, **kwargs)
    s.on_tick(clock(), quotes(clock()))
    assert s.s.phase == "OPEN"
    return s


class Source:
    def __init__(self, clock, fail=None):
        self.clock, self.fail = clock, fail

    def fetch(self, nse, nfo):
        if self.fail and self.fail(self.clock()):
            raise OSError("simulated lost internet / rate limit")
        return {k: q for k, q in quotes(self.clock()).items() if k in set(nse+nfo)}

    def subscribe(self, nse, nfo):
        pass


def test_internet_outage_blocks_new_entries_and_exits_when_feed_recovers(tmp_path):
    clock = Clock(); s = strategy(tmp_path)
    later = TimedStraddlePaper(TimedStraddleParams(symbol="NIFTY", lot_size=65, entry_hm=(9,22), exit_hm=(9,23)),
                               CHAIN, PaperLedger("later", DAY, tmp_path), DAY, name="later")
    risk = safety(tmp_path, clock, outage_seconds=20)
    def fails(now): return (9,21) <= (now.hour,now.minute) < (9,22)
    run_strategies([s,later], Source(clock,fails), DAY, 5, clock=clock, sleep=clock.sleep, safety=risk)
    assert s.done and s.s.exit_reason == "emergency_quote_outage"
    assert later.s.phase == "SKIPPED" and not later.s.legs
    assert risk.tripped and read_safety(tmp_path, DAY)["trip_reason"] == "quote_outage"


class LegsOnly(Source):
    """WebSocket that streams option legs but no index, as on 2026-12-28. ``jump`` prices the call after 09:22."""
    jump = 100

    def fetch(self, nse, nfo):
        call = self.jump if self.clock().minute >= 22 else 100
        return {k: q for k, q in quotes(self.clock(), call=call).items() if k in set(nfo)}


def test_websocket_leg_prices_hold_position_through_rest_rate_limit(tmp_path):
    clock=Clock(); s=strategy(tmp_path); risk=safety(tmp_path,clock,outage_seconds=15)
    run_strategies([s], Source(clock,lambda now: now.minute >= 21), DAY, 5, clock=clock,
                   sleep=clock.sleep, safety=risk, fallback=LegsOnly(clock))
    assert s.done and s.s.exit_reason == "time" and not risk.tripped


def test_stop_loss_still_fires_on_websocket_prices_without_index(tmp_path):
    clock=Clock(); s=strategy(tmp_path,sl_pct=25); risk=safety(tmp_path,clock,outage_seconds=15)
    feed=LegsOnly(clock); feed.jump=126
    run_strategies([s], Source(clock,lambda now: now.minute >= 21), DAY, 5, clock=clock,
                   sleep=clock.sleep, safety=risk, fallback=feed)
    call=next(leg for leg in s.s.legs if leg.opt == "CE")
    assert call.exit_reason == "sl" and not risk.tripped


def test_max_loss_still_fires_without_index(tmp_path):
    clock=Clock(); s=strategy(tmp_path,sl_pct=90,max_loss_rupees=1000); risk=safety(tmp_path,clock,outage_seconds=15)
    feed=LegsOnly(clock); feed.jump=140
    run_strategies([s], Source(clock,lambda now: now.minute >= 21), DAY, 5, clock=clock,
                   sleep=clock.sleep, safety=risk, fallback=feed)
    assert s.done and s.s.exit_reason == "max_loss" and not risk.tripped


def test_outage_before_any_entry_pauses_but_does_not_halt_the_day(tmp_path):
    clock=Clock(); s=strategy(tmp_path); risk=safety(tmp_path,clock,outage_seconds=15)
    run_strategies([s], Source(clock,lambda now: now.minute < 21), DAY, 5, clock=clock,
                   sleep=clock.sleep, safety=risk)
    assert s.s.legs and s.s.exit_reason == "time" and not risk.tripped


def test_brief_windows_file_lock_does_not_crash_state_save(tmp_path, monkeypatch):
    import os
    from trading_app.options_paper import ledger as mod
    real, calls = os.replace, []
    def flaky(a, b):
        calls.append(1)
        if len(calls) < 4:
            raise PermissionError(5, "Access is denied")
        real(a, b)
    monkeypatch.setattr(mod.os, "replace", flaky)
    book = PaperLedger("locked", DAY, tmp_path)
    book.save_state({"phase": "DONE"})
    assert book.load_state() == {"phase": "DONE"} and len(calls) == 4


def test_stale_quotes_and_missing_timestamp_are_rejected(tmp_path):
    clock=Clock(); risk=safety(tmp_path,clock)
    assert risk.fresh({"a": Quote("a",100), "b": Quote("b",100,feed_time=clock()-timedelta(seconds=21)),
                       "c": Quote("c",100,feed_time=clock())},clock()).keys() == {"c"}
    risk.finish()


def test_small_exchange_clock_skew_is_tolerated_but_far_future_rejected(tmp_path):
    clock=Clock(); risk=safety(tmp_path,clock)
    ok=Quote("a",100,feed_time=clock()+timedelta(seconds=3))
    far=Quote("b",100,feed_time=clock()+timedelta(seconds=10))
    old=Quote("c",100,feed_time=clock()-timedelta(seconds=21))
    assert risk.fresh({"a":ok,"b":far,"c":old},clock()).keys()=={"a"}
    risk.finish()


def test_watchdog_detects_crash_and_restart_latches_emergency(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock); risk=safety(tmp_path,clock)
    assert external_watchdog_check(tmp_path,DAY,60,now=clock()+timedelta(seconds=61),notify=lambda _:None)
    assert not external_watchdog_check(tmp_path,DAY,60,now=clock()+timedelta(seconds=61),notify=lambda _:None)
    restarted=strategy(tmp_path); risk2=safety(tmp_path,clock)
    assert risk2.tripped and restarted.s.phase == "OPEN"
    run_strategies([restarted],Source(clock),DAY,5,clock=clock,sleep=clock.sleep,safety=risk2)
    assert restarted.done and all(not leg.open for leg in restarted.s.legs)


def test_actual_sidecar_process_detects_abandoned_heartbeat(tmp_path):
    clock=Clock(); entered(tmp_path,clock)
    risk=SafetySupervisor(tmp_path,DAY,SafetyPolicy(),clock=lambda:datetime.now()-timedelta(minutes=2),notify=lambda _:None)
    proc=subprocess.run([sys.executable,"-m","trading_app.options_paper.watchdog",str(tmp_path),DAY.isoformat(),"1"],
                        capture_output=True,timeout=10,check=True)
    assert proc.returncode==0 and (tmp_path/f"{DAY.isoformat()}_watchdog_trip.json").exists()
    risk.finish()


def test_hung_primary_fetch_cannot_create_concurrent_requests(tmp_path):
    clock=Clock(); risk=safety(tmp_path,clock,fetch_timeout_seconds=0.02)
    release=threading.Event(); calls=[]
    class SourceThatHangs:
        def fetch(self,nse,nfo):
            calls.append(1); release.wait(2); return {}
    source=SourceThatHangs()
    assert isinstance(risk.bounded_fetch(source,[],[])[1],TimeoutError)
    assert isinstance(risk.bounded_fetch(source,[],[])[1],TimeoutError)
    assert len(calls)==1
    release.set(); risk.bounded_fetch(source,[],[]); risk.finish()


def test_partial_and_rejected_exit_persists_and_retries_only_remainder(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock)
    calls=[]
    def execution(leg,q,remaining,reason):
        calls.append((leg.symbol,remaining))
        return 20 if leg.opt=="CE" else 0
    s.exit_execution=execution
    s.force_close(quotes(clock(),110,110),clock(),"manual_stop")
    assert s.s.phase == "OPEN" and s.s.legs[0].exit_filled_qty == 20 and s.s.legs[1].exit_filled_qty == 0
    resumed=strategy(tmp_path); resumed.exit_execution=lambda leg,q,remaining,reason: calls.append((leg.symbol,remaining)) or remaining
    resumed.force_close(quotes(clock(),120,120),clock(),"manual_stop")
    assert resumed.done and calls[-2][1] == 45 and calls[-1][1] == 65
    assert resumed.s.legs[0].exit == pytest.approx((20*110.25+45*120.25)/65)
    assert resumed.s.legs[0].exit_filled_qty==65


def test_mismatched_execution_journal_quarantines_position(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock)
    s.ledger.event("fill", symbol=s.s.legs[0].symbol, reason="manual_stop", qty=10,price=100)
    risk=safety(tmp_path,clock)
    run_strategies([s],Source(clock),DAY,5,clock=clock,sleep=clock.sleep,safety=risk)
    assert s.s.extra["reconciliation_required"] and risk.state["trip_reason"]=="position_reconciliation_mismatch"
    assert s.s.legs[0].exit is None  # no guessed quantity or duplicate simulated fill


def test_slipped_stop_closes_only_its_leg_and_day_continues(tmp_path):
    clock=Clock(); hit=entered(tmp_path,clock,name="hit",sl_pct=25); other=entered(tmp_path,clock,name="other",sl_pct=150)
    risk=safety(tmp_path,clock); start=clock()
    class Gap(Source):
        def fetch(self,nse,nfo):
            call,put=(130,80) if self.clock()>=start+timedelta(seconds=10) else (100,100)
            return {k:q for k,q in quotes(self.clock(),call=call,put=put).items() if k in set(nse+nfo)}
    run_strategies([hit,other],Gap(clock),DAY,5,clock=clock,sleep=clock.sleep,safety=risk)
    ce,pe=hit.s.legs[0],hit.s.legs[1]
    assert (ce.exit,ce.exit_reason)==(130.25,"sl")  # filled past the 2% limit, at the market ask
    assert pe.exit_reason=="time" and other.s.exit_reason=="time"
    assert not risk.tripped
    assert "protective_order_slipped" in hit.ledger.events_path.read_text(encoding="utf-8")


def test_rejected_stop_exit_still_counts_as_unfilled(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock,sl_pct=25)
    s.protection_buffer_pct=2; s.arm_protection(); s.exit_execution=lambda leg,q,remaining,reason: 0
    s.protective_tick(clock(),quotes(clock(),call=200))
    assert s.protection_unfilled() and s.exit_pending and s.s.legs[0].exit is None


def test_daily_loss_limit_and_no_duplicate_exit_for_closed_leg(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock); risk=safety(tmp_path,clock,max_daily_loss_rupees=1000)
    q=quotes(clock(),150,150); assert risk.daily_pnl([s],q)<-1000 and risk.tripped
    s.force_close(q,clock(),"emergency_daily_loss_limit")
    leg=s.s.legs[0]; charges=leg.charges; s.force_close(q,clock(),"again")
    assert leg.charges==charges and s.done


def test_recovered_old_position_settled_today_does_not_trip_daily_loss(tmp_path):
    clock=Clock(); risk=safety(tmp_path,clock,max_daily_loss_rupees=1000)
    with (tmp_path/"summary.csv").open("w",newline="",encoding="utf-8") as fh:
        w=csv.DictWriter(fh,fieldnames=["date","entry_date","exit_date","strategy","net_pnl"])
        w.writeheader()
        # A stale prior-day position settled today must not consume today's loss budget.
        w.writerow({"date":"2026-12-18","entry_date":"2026-12-18","exit_date":DAY.isoformat(),
                    "strategy":"old","net_pnl":"-20000"})
    assert risk.daily_pnl([],{})==0 and not risk.tripped
    assert read_safety(tmp_path,DAY)["marked_pnl"]==0


def test_daily_loss_ignores_incomplete_open_pnl_until_quotes_are_complete(tmp_path):
    clock=Clock(); s=entered(tmp_path,clock)
    risk=safety(tmp_path,clock,max_daily_loss_rupees=1000)
    # Missing quotes leave every open leg unmarked: do not trip on incomplete data.
    assert risk.daily_pnl([s],{})==0 and not risk.tripped
    assert read_safety(tmp_path,DAY)["pnl_complete"] is False
    # Complete quotes show a loss beyond the limit: trip as before.
    assert risk.daily_pnl([s],quotes(clock(),150,150))<-1000 and risk.tripped


def test_quote_failure_at_close_keeps_pending_exit_until_restart(tmp_path):
    clock=Clock(); s=strategy(tmp_path); risk=safety(tmp_path,clock,outage_seconds=10,emergency_cutoff="09:24")
    run_strategies([s],Source(clock,lambda now: now.minute>=22),DAY,5,clock=clock,sleep=clock.sleep,safety=risk)
    assert s.s.phase=="OPEN" and s.exit_pending and all(leg.exit is None for leg in s.s.legs)
    reopened=strategy(tmp_path); assert reopened.exit_pending
    reopened.force_close(quotes(clock()),clock(),"recovered_emergency")
    assert reopened.done


def test_failure_immediately_before_market_close_recovers_before_cutoff(tmp_path):
    clock=Clock(15,13)
    p=TimedStraddleParams(symbol="NIFTY",lot_size=65,entry_hm=(15,13),exit_hm=(15,15))
    s=TimedStraddlePaper(p,CHAIN,PaperLedger("close",DAY,tmp_path),DAY,name="close")
    risk=safety(tmp_path,clock,outage_seconds=15,emergency_cutoff="15:20")
    def fails(now): return now >= datetime(2026,12,22,15,14,55) and now < datetime(2026,12,22,15,16)
    run_strategies([s],Source(clock,fails),DAY,5,clock=clock,sleep=clock.sleep,safety=risk)
    assert s.done and s.s.exit_reason=="emergency_quote_outage" and clock().minute==16


def test_defined_risk_gate_and_margin_quote_only(tmp_path):
    clock=Clock(); naked=strategy(tmp_path,"naked"); naked.require_defined_risk=True
    naked.on_tick(clock(),quotes(clock())); assert naked.s.exit_reason=="unhedged_entry_blocked"
    hedged=strategy(tmp_path,"hedged",buy_wings=True,wing_points=500); hedged.require_defined_risk=True
    hedged.on_tick(clock(),quotes(clock())); assert hedged.s.phase=="OPEN"
    class API:
        def getMarginApi(self,payload):
            assert len(payload["positions"])==4 and all(x["qty"]==65 for x in payload["positions"])
            return {"status":True,"data":{"totalMarginRequired":125000}}
        def placeOrder(self,*a): raise AssertionError("No real orders")
    estimate=estimate_margin(API(),hedged.s.legs,65,"INTRADAY",quotes(clock()),lambda _,fn:fn())
    assert estimate["required_margin"]==125000
    assert combined_margin(API(),[estimate],Source(clock),lambda _,fn:fn())["required_margin"]==125000


def test_mobile_alert_dispatch_is_deduplicated_and_failure_isolated(tmp_path):
    clock=Clock(); delivered=threading.Event(); messages=[]
    def notify(message):
        messages.append(message); delivered.set()
    risk=SafetySupervisor(tmp_path,DAY,SafetyPolicy(),clock=clock,notify=notify)
    risk.trip("quote_outage","Injected outage")
    risk.trip("quote_outage","Repeated outage")
    assert delivered.wait(1) and len(messages)==1 and messages[0]["mode"]=="PAPER_NO_ORDERS"
    risk.finish()


def test_websocket_fallback_only_uses_exchange_timestamped_ticks(tmp_path):
    clock=Clock()
    class Connection:
        websocket_connected=True
        websocket=object()
        token_map={"NFO:NIFTY22DEC2625500CE":"ce"}
        ltp_lock=threading.Lock()
        ltp_data={"NIFTY22DEC2625500CE":{"token":"ce","ltp":100,"exchange_ts":clock().timestamp()}}
        def subscribe_symbols(self,pairs): return True
    connection=Connection(); fallback=WebSocketQuoteSource(connection)
    fallback.subscribe([], ["ce"]); result=fallback.fetch([], ["ce"])
    assert result["ce"].source=="WEBSOCKET_LTP" and result["ce"].feed_time==clock()
    risk=safety(tmp_path,clock); assert "ce" in risk.fresh(result,clock())
    clock.sleep(21); assert risk.fresh(result,clock())=={}
    risk.finish()


def test_rest_index_quote_without_exchange_timestamp_uses_receipt_time(tmp_path):
    clock=Clock()
    class Api:
        def getMarketData(self, mode, req):
            return {"status": True, "data": {"fetched": [
                {"symbolToken": SPOT, "ltp": 25500, "depth": {}},
                {"symbolToken": "1001", "ltp": 100, "exchFeedTime": "22-Dec-2026 09:19:59", "depth": {}}]}}
    got=AngelQuoteSource(Api(), rest_call=lambda _,fn: fn(), clock=clock).fetch([SPOT], ["1001"])
    assert got[SPOT].feed_time==clock() and got[SPOT].source=="REST"
    assert got["1001"].feed_time==datetime(2026,12,22,9,19,59)
    risk=safety(tmp_path,clock); assert SPOT in risk.fresh(got,clock()); risk.finish()


def test_rest_missing_index_quote_falls_back_to_ltpdata(tmp_path):
    clock=Clock()
    class Api:
        def getMarketData(self, mode, req):
            return {"status": True, "data": {"fetched": []}}
        def ltpData(self, exch, sym, tok):
            assert (exch, sym, tok)==("NSE", "NIFTY", SPOT)
            return {"status": True, "data": {"ltp": 25500}}
    got=AngelQuoteSource(Api(), rest_call=lambda _,fn: fn(), clock=clock).fetch([SPOT], [])
    assert got[SPOT].ltp==25500 and got[SPOT].source=="REST_LTP" and got[SPOT].feed_time==clock()
    risk=safety(tmp_path,clock); assert SPOT in risk.fresh(got,clock()); risk.finish()


def test_websocket_fallback_subscribes_canonical_index_symbol():
    clock=Clock(); seen=[]
    class Connection:
        websocket_connected=True
        websocket=object()
        token_map={"NSE:NIFTY":"26000", "NSE:NIFTY 50":SPOT}
        def subscribe_symbols(self,pairs): seen.extend(pairs); return True
    fallback=WebSocketQuoteSource(Connection())
    fallback.subscribe([SPOT], [])
    assert ("NIFTY", "NSE", SPOT) in seen


def test_hedged_dashboard_profile_uses_own_ledger_and_shared_guard(tmp_path, monkeypatch):
    import json
    import trading_app.options_paper.service as service
    from trading_app.options_paper.ledger import DEFAULT_DIR
    from trading_app.options_paper.runner import spec_to_params
    config=json.loads((service.ROOT / "config/options_paper_hedged.json").read_text(encoding="utf-8"))
    assert config["safety"]["require_defined_risk"] and not config["auto_start"]
    assert all(spec_to_params(spec)[1].buy_wings for spec in config["strategies"])
    config["log_dir"]=str(tmp_path/"hedged_ledger")
    path=tmp_path/"profile.json";path.write_text(json.dumps(config),encoding="utf-8")
    monkeypatch.setenv("NEXTRADE_OPTIONS_CONFIG",str(path))
    monkeypatch.setattr(service,"_SERVICE",None)
    profile=service.get_service()
    assert profile.log_dir==tmp_path/"hedged_ledger" and profile.report_dir==profile.log_dir/"reports"
    assert profile._lock.path==DEFAULT_DIR/"runner.lock"
