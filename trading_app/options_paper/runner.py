#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Options paper runner (OPT-PAPER). Live Angel quotes -> simulated fills -> logs/options_paper/.
Never places broker orders.

Start before the first entry time on a trading day; it exits when every strategy is DONE/SKIPPED:
  python -m trading_app.options_paper.runner --config config/options_paper.json   # all configured strategies
  python -m trading_app.options_paper.runner --symbol NIFTY                         # one timed straddle
  python -m trading_app.options_paper.runner --check     # login + quote smoke test, then exit

Ctrl+C squares off any open paper legs at the current quotes.
"""

from __future__ import annotations

import argparse
import json
import logging
import pickle
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

ROOT =Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.timed_straddle.params import TimedStraddleParams
from trading_app.options_paper.instruments import INDEX_TOKENS, OptionChainIndex
from trading_app.options_paper.ledger import PaperLedger, DEFAULT_DIR, unresolved_states
from trading_app.options_paper.quotes import AngelQuoteSource
from research.timed_straddle.profit_lock import ProfitLockRule
from research.timed_straddle.strangle import PremiumStrangleParams
from research.real_options.variants import PositionalStraddleParams
from trading_app.options_paper.positional import PositionalStraddlePaper
from trading_app.options_paper.premium_strangle import PremiumStranglePaper
from trading_app.options_paper.straddle import TimedStraddlePaper

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("options_paper")

OUTAGE_MIN_SECONDS = 15.0  # quote gaps shorter than this are normal poll jitter, not recorded
_LANE_LOGGERS = ("options_paper", "AngelRestLimiter")


def attach_daily_log(today: date, log_dir: Optional[Path] = None) -> Path:
    """Send lane + Angel limiter messages to logs/options_paper/lane_YYYY-MM-DD.log (one handler per day).

    The dashboard's own stdout log is opened once at launch and is not per-day, so without this the lane's
    warnings (quote failures, cooldowns) are lost when the dashboard runs across several days.
    """
    from trading_app.options_paper.ledger import DEFAULT_DIR

    path = Path(log_dir or DEFAULT_DIR) / f"lane_{today.isoformat()}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    for name in _LANE_LOGGERS:
        lg = logging.getLogger(name)
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
        for h in list(lg.handlers):
            if getattr(h, "_options_lane_daily", False):
                if Path(h.baseFilename) == path.resolve():
                    break
                lg.removeHandler(h)
                h.close()
        else:
            h = logging.FileHandler(path, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
            h._options_lane_daily = True
            lg.addHandler(h)
    return path


def _record_outage(affected, start: datetime, end: datetime, reason: str, ongoing: bool = False) -> None:
    """Write a ``quote_outage`` event to every strategy that was still active when quotes stopped."""
    secs = (end - start).total_seconds()
    if secs < OUTAGE_MIN_SECONDS:
        return
    log.warning("Quote outage %s -> %s (%.0fs): %s", start.strftime("%H:%M:%S"), end.strftime("%H:%M:%S"),
                secs, reason)
    for s, phase in affected:
        s.ledger.event("quote_outage", start=start.isoformat(timespec="seconds"),
                       end=end.isoformat(timespec="seconds"), seconds=round(secs), phase_at_start=phase,
                       position_open=(phase == "OPEN"), reason=reason[:200],
                       ongoing_at_exit=ongoing)


def _hm(s: str):
    h, m = s.split(":")
    return int(h), int(m)


def build_model_pricer():
    """Backtest pricing (BS + calibrated IV/VIX ratio) so every paper fill can be compared to the model."""
    from research.timed_straddle import pricing

    cal_path = ROOT / "research" / "data" / "timed_straddle" / f"iv_calibration_nifty_tb{pricing.TIME_BLEND:.2f}.pkl"
    if not cal_path.exists():
        log.warning("No IV calibration at %s — fills will not be compared to the model", cal_path)
        return None
    cal = pickle.loads(cal_path.read_bytes())

    def price(opt, strike, spot, vix, now, expiry):
        import pandas as pd

        ts, exp = pd.Timestamp(now), pd.Timestamp(expiry)
        iv = cal.iv(vix, opt, ts, exp, spot, strike)
        return pricing.bs_price(spot, strike, pricing.years_to_expiry(ts, exp), iv, 0.065, opt)

    return price


def connect():
    from ui_new.connection_manager import get_connection_manager

    cm = get_connection_manager()
    if not cm.connect_broker():
        raise SystemExit(f"Angel login failed: {getattr(cm, 'last_connection_error', None)}")
    cm.ensure_tokens_loaded()
    chain = OptionChainIndex.from_token_map(cm.token_map)
    return cm, chain


def check(symbol: str) -> int:
    cm, chain = connect()
    today = date.today()
    exp = chain.nearest_expiry(symbol, today)
    log.info("Option contracts in scrip master: %s; nearest %s expiry: %s", len(chain), symbol, exp)
    qs = AngelQuoteSource(cm.smart_api)
    q = qs.fetch([INDEX_TOKENS[symbol], INDEX_TOKENS["INDIAVIX"]], [])
    spot = q.get(INDEX_TOKENS[symbol])
    log.info("Spot %s, VIX %s", spot, q.get(INDEX_TOKENS["INDIAVIX"]))
    if spot and exp:
        p = TimedStraddleParams(symbol=symbol)
        atm = round(spot.ltp / p.strike_step) * p.strike_step
        legs = [chain.get(symbol, exp, atm, o) for o in ("CE", "PE")]
        lq = qs.fetch([], [c.token for c in legs if c])
        for c in legs:
            log.info("%s -> %s", c.symbol if c else None, lq.get(c.token) if c else None)
    return 0


STRATEGY_TYPES = {"timed_straddle": (TimedStraddleParams, TimedStraddlePaper),
                  "premium_strangle": (PremiumStrangleParams, PremiumStranglePaper),
                  "positional_straddle": (PositionalStraddleParams, PositionalStraddlePaper)}


def spec_to_params(spec: dict):
    """Config dict -> (name, params, paper class). Keys mirror the backtest runner flags."""
    kind = spec.get("type", "timed_straddle")
    if kind not in STRATEGY_TYPES:
        raise ValueError(f"Unknown strategy type {kind!r}; choose from {sorted(STRATEGY_TYPES)}")
    pcls, scls = STRATEGY_TYPES[kind]
    symbol = spec.get("symbol", "NIFTY")
    kw = dict(symbol=symbol, entry_hm=_hm(spec.get("entry", "09:20")), exit_hm=_hm(spec.get("exit", "15:15")),
              trail_sl_to_cost=spec.get("trail_sl_to_cost", True), target_rupees=spec.get("target"),
              max_loss_rupees=spec.get("max_loss"), lots=int(spec.get("lots", 1)),
              profit_lock=ProfitLockRule.parse(spec.get("profit_lock")))
    if kind == "positional_straddle":
        kw.update(sl_pct=float(spec.get("sl_pct", 80.0)),
                  entry_days_before_expiry=int(spec.get("entry_days_before_expiry", 1)),
                  buy_wings=spec.get("wings") is not None, wing_points=float(spec.get("wings") or 500.0),
                  sell_wing_on_stop=not spec.get("keep_wings", False))
    elif kind == "timed_straddle":
        kw.update(sl_pct=float(spec.get("sl_pct", 25.0)), points_from_atm=float(spec.get("points", 0.0)),
                  buy_wings=spec.get("wings") is not None, wing_points=float(spec.get("wings") or 500.0),
                  sell_wing_on_stop=not spec.get("keep_wings", False),
                  max_dte=None if spec.get("max_dte") is None else int(spec["max_dte"]))
    else:
        tp = float(spec.get("target_premium", 40.0))
        kw.update(sl_pct=float(spec.get("sl_pct", 40.0)), target_premium=tp,
                  min_premium=float(spec.get("min_premium", 0.5 * tp)),
                  max_premium=float(spec.get("max_premium", 1.5 * tp)),
                  leg_target_pct=spec.get("leg_target_pct"), hedge_premium=spec.get("hedge_premium"),
                  buy_wings=spec.get("wings") is not None, wing_points=float(spec.get("wings") or 500.0),
                  # Re-entries disabled: backtest showed round-trip leg cost (slippage+charges) exceeds recoverable profit
                  max_adjustments=0,
                  max_dte=0 if spec.get("expiry_day_only") else (None if spec.get("max_dte") is None else int(spec["max_dte"])))
    name = spec.get("name") or f"{kind}_{symbol.lower()}"
    return name, pcls(**kw), scls


def _at(today: date, hm, extra_min: int = 0) -> datetime:
    return datetime.combine(today, datetime.min.time()) + timedelta(hours=hm[0], minutes=hm[1] + extra_min)


def _square_off_all(strategies, quotes_src, last_quotes, clock, why: str) -> None:
    for s in strategies:
        if s.s.phase != "OPEN":
            continue
        try:
            a, b = s.required_tokens()
            q = quotes_src.fetch(a, b)
        except Exception:
            q = {}
        s.force_close(q, clock(), why)


def build_strategies(specs, chain, today: date, pricer=None, log_dir=None):
    """Instantiate paper strategies for today's enabled specs (each with its own ledger)."""
    strategies = []
    for spec in specs:
        name, params, scls = spec_to_params(spec)
        root = Path(log_dir or DEFAULT_DIR)
        ledger = PaperLedger(name, today, root)
        recovery = []
        for _, entry, path, state in unresolved_states(root, today, name):
            if path == ledger.state_path or date.fromisoformat(state["expiry"]) < today:
                continue
            if scls is PositionalStraddlePaper:
                continue  # the positional strategy restores its own latest daily snapshot
            old = PaperLedger(name, date.fromisoformat(path.name[:10]), root)
            pending = TimedStraddlePaper(params, chain, old, today, pricer, name=name)
            pending.s.extra.setdefault("entry_date", entry)
            pending.recovery_tokens = set()
            for leg in pending.s.legs:
                contract = chain.get(params.symbol, date.fromisoformat(state["expiry"]), leg.strike, leg.opt)
                if contract and contract.symbol == leg.symbol:
                    leg.token = contract.token
                    pending.recovery_tokens.add(leg.token)
            pending.defer_exit("missed_time_exit")
            recovery.append(pending)
        strategies.extend(recovery)
        if recovery and (ledger.load_state() or {}).get("phase") != "OPEN":
            # One recovery session replaces a fresh entry; preserve any already-completed daily state.
            if (ledger.load_state() or {}).get("phase") not in ("DONE", "SKIPPED"):
                ledger.save_state({"phase": "SKIPPED", "exit_reason": "prior_exit_pending"})
            continue
        if not spec.get("enabled", True) and (ledger.load_state() or {}).get("phase") != "OPEN" and scls is not PositionalStraddlePaper:
            continue
        if chain.nearest_expiry(params.symbol, today) is None and not ledger.load_state():
            log.warning("%s: no current %s expiries in scrip master — skipped", name, params.symbol)
            continue
        strat = scls(params, chain, ledger, today, pricer, name=name)
        if not spec.get("enabled", True) and strat.s.phase != "OPEN":
            continue
        ledger.event("start", params=params.to_dict(), mode="PAPER_NO_ORDERS")
        strategies.append(strat)
        log.info("Loaded %s (%s). Ledger: %s", name, spec.get("type", "timed_straddle"), ledger.events_path)
    return strategies


def run_strategies(strategies, quotes_src, today: date, poll: float, clock=datetime.now, sleep=time.sleep,
                   should_stop=None, on_cycle=None, safety=None, fallback=None, external_watchdog=False) -> None:
    """
    One quote poll per cycle for the union of all strategies' tokens.
    ``should_stop()`` True -> square off open legs and return (dashboard Stop button).
    ``on_cycle(quotes)`` runs after every cycle (lock heartbeat, dashboard status cache).
    """
    first_entry = min(_at(today, getattr(s, "watch_from_hm", s.p.entry_hm)) for s in strategies)
    last_exit = max(_at(today, s.p.exit_hm, 10) for s in strategies)
    if safety is not None:
        from trading_app.options_paper.safety import audit_position_fills
        for s in strategies:
            s.protection_buffer_pct = safety.policy.stop_limit_buffer_pct
            s.require_defined_risk = safety.policy.require_defined_risk
            issues = audit_position_fills(s)
            if issues or s.s.extra.get("reconciliation_required"):
                s.s.extra["reconciliation_required"] = issues or s.s.extra["reconciliation_required"]
                s._persist()
                safety.trip("position_reconciliation_mismatch", f"{s.name}: execution journal requires review.")
            if not s.s.extra.get("reconciliation_required"):
                s.arm_protection()
        last_exit = min(last_exit, _at(today, _hm(safety.policy.emergency_cutoff)))
        safety.start(external=external_watchdog)
    last_quotes = {}
    outage_start: Optional[datetime] = None
    outage_reason = ""
    outage_affected = []

    def _outage_begins(now_, reason_):
        nonlocal outage_start, outage_reason, outage_affected
        if outage_start is None:
            outage_start, outage_reason = now_, reason_
            outage_affected = [(s, s.s.phase) for s in strategies if not s.done]

    try:
        while not all(s.done for s in strategies):
            if safety is not None:
                safety.beat()
            if should_stop is not None and should_stop():
                log.warning("Stop requested — squaring off open paper legs.")
                if safety is None:
                    _square_off_all(strategies, quotes_src, last_quotes, clock, "manual_stop")
                    break
                safety.trip("manual_stop", "Operator requested paper square-off.")
            if safety is not None and safety.tripped:
                for s in strategies:
                    if not s.done and s.s.phase != "OPEN" and not s.s.extra.get("reconciliation_required"):
                        s.s.phase, s.s.exit_reason = "SKIPPED", "safety_halt"
                        s.ledger.event("skipped", reason=s.s.exit_reason)
                        s._persist()
                if all(s.done or s.s.extra.get("reconciliation_required") for s in strategies):
                    break
            if on_cycle is not None:
                on_cycle(last_quotes)
            now = clock()
            if now.date() != today or now > last_exit:
                log.warning("Past the last exit window; stopping.")
                break
            if now < first_entry - timedelta(seconds=30):
                sleep(min(30.0, (first_entry - now).total_seconds()))
                continue
            nse, nfo = [], []
            for s in strategies:
                if not s.done and not s.s.extra.get("reconciliation_required"):
                    a, b = s.required_tokens()
                    nse += a
                    nfo += b
            fetch_error = None
            try:
                if safety is not None:
                    if fallback is not None:
                        try:
                            fallback.subscribe(nse, nfo)
                        except Exception:
                            log.warning("Paper fallback subscription unavailable")
                    quotes, fetch_error = safety.bounded_fetch(quotes_src, nse, nfo)
                    now = clock()
                    if now.date() != today or now > last_exit:
                        break
                    quotes = safety.fresh(quotes, now)
                    if fallback is not None and (fetch_error or set(nse+nfo) - set(quotes)):
                        try:
                            secondary = safety.fresh(fallback.fetch(nse, nfo), now)
                            quotes = {**secondary, **quotes}
                        except Exception:
                            log.warning("Paper fallback feed unavailable")
                    if fetch_error:
                        _outage_begins(now, f"quote fetch failed: {type(fetch_error).__name__}")
                else:
                    quotes = quotes_src.fetch(nse, nfo)
            except Exception as exc:  # rate limit / network: keep going
                log.warning("Quote fetch failed: %s", exc)
                _outage_begins(now, f"quote fetch failed: {exc}")
                sleep(poll)
                continue
            wanted_index = [t for t in nse if t in INDEX_TOKENS.values()]
            if wanted_index and not any(t in quotes for t in wanted_index):
                _outage_begins(now, "no index quotes returned")
            elif outage_start is not None:
                _record_outage(outage_affected, outage_start, now, outage_reason)
                outage_start = None
            index_quotes = [q for t, q in quotes.items() if t in INDEX_TOKENS.values() and q.feed_time]
            if index_quotes and all(q.feed_time.date() != today for q in index_quotes):
                log.warning("Exchange feed time %s is not today — market closed/holiday; not trading.",
                            index_quotes[0].feed_time)
                for s in strategies:
                    s.ledger.event("skipped", reason="stale_feed_market_closed", feed_time=str(index_quotes[0].feed_time))
                break
            quotes = {t: q for t, q in quotes.items() if not q.feed_time or q.feed_time.date() == today}
            last_quotes = quotes
            entries_allowed = True
            if safety is not None:
                required = set(nse) | {leg.token for s in strategies if s.s.phase in ("READY", "OPEN")
                                           for leg in s.s.legs if leg.open}
                entries_allowed = safety.observe(strategies, quotes, now, required, fetch_error)
                entries_allowed = entries_allowed and all(q.source.startswith("REST") for q in quotes.values())
                for s in strategies:
                    if s.s.phase == "OPEN" and not s.s.extra.get("reconciliation_required"):
                        s.protective_tick(now, quotes)
                        if s.protection_unfilled():
                            safety.trip("protective_order_unfilled", f"Simulated stop-limit did not fill for {s.name}.")
                        if not safety.tripped and s.s.phase == "OPEN" and s._exit_due(s._mins(now), s.p.exit_hm[0] * 60 + s.p.exit_hm[1]):
                            s.force_close(quotes, now, "time")
                safety.daily_pnl(strategies, quotes)
                if safety.tripped:
                    for s in strategies:
                        if s.s.extra.get("reconciliation_required"):
                            continue
                        if s.s.phase == "OPEN":
                            s.force_close(quotes, now, "emergency_" + safety.state["trip_reason"])
                        elif not s.done:
                            s.s.phase, s.s.exit_reason = "SKIPPED", "safety_halt"
                            s.ledger.event("skipped", reason=s.s.exit_reason)
                            s._persist()
                    if all(s.done or s.s.extra.get("reconciliation_required") for s in strategies):
                        break
                    sleep(poll)
                    continue
            for s in strategies:
                before = s.s.phase
                try:
                    if not entries_allowed and s.s.phase != "OPEN":
                        continue
                    s.on_tick(now, quotes)
                except Exception as exc:  # one strategy must not take down the others
                    log.exception("%s tick failed: %s", s.name, exc)
                    s.ledger.event("error", error=str(exc))
                if s.s.phase != before:
                    log.info("%s: %s -> %s", s.name, before, s.s.phase)
            sleep(poll)
    except KeyboardInterrupt:
        log.warning("Ctrl+C — squaring off open paper legs.")
        if safety is None:
            _square_off_all(strategies, quotes_src, last_quotes, clock, "manual_stop")
        else:
            safety.trip("manual_stop", "Keyboard interrupt; pending exits will be recovered.")
            for s in strategies:
                s.defer_exit("manual_stop")
    except Exception as exc:
        if safety is not None:
            safety.trip("runner_failed", f"Paper strategy runner failed: {type(exc).__name__}")
            for s in strategies:
                s.defer_exit("runner_failed")
        raise
    finally:
        if safety is not None:
            safety.finish()
    if outage_start is not None:
        _record_outage(outage_affected, outage_start, clock(), outage_reason, ongoing=True)
    if on_cycle is not None:
        on_cycle(last_quotes)
    for s in strategies:
        if s.s.phase == "OPEN" and (s._exit_due(clock().hour * 60 + clock().minute,
                                                s.p.exit_hm[0] * 60 + s.p.exit_hm[1]) or s.exit_pending):
            s.defer_exit("missed_time_exit")
        if safety is not None and safety.tripped and s.s.phase == "OPEN":
            s.defer_exit("emergency_" + safety.state["trip_reason"])
        log.info("Session ended %s phase=%s reason=%s", s.name,
                 "EXIT_PENDING" if s.exit_pending else s.s.phase, s.s.exit_reason)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Options paper runner (no broker orders)")
    ap.add_argument("--config", default=None, help="JSON file with poll_seconds + strategies list")
    ap.add_argument("--log-dir", type=Path, default=None, help="Separate paper ledger directory for comparison runs")
    ap.add_argument("--symbol", default="NIFTY", choices=["NIFTY", "BANKNIFTY"])
    ap.add_argument("--entry", default="09:20")
    ap.add_argument("--exit", default="15:15")
    ap.add_argument("--points", type=float, default=0.0)
    ap.add_argument("--wings", type=float, default=None)
    ap.add_argument("--sl-pct", type=float, default=25.0)
    ap.add_argument("--no-trail", action="store_true")
    ap.add_argument("--target", type=float, default=None)
    ap.add_argument("--max-loss", type=float, default=None)
    ap.add_argument("--lots", type=int, default=1)
    ap.add_argument("--poll", type=float, default=5.0, help="Seconds between quote polls")
    ap.add_argument("--check", action="store_true", help="Login + quote smoke test, then exit")
    args = ap.parse_args(argv)

    if args.check:
        return check(args.symbol)

    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        specs = cfg.get("strategies", [])
        poll = float(cfg.get("poll_seconds", args.poll))
    else:
        cfg = {}
        specs = [{"type": "timed_straddle", "symbol": args.symbol, "entry": args.entry, "exit": args.exit,
                  "points": args.points, "wings": args.wings, "sl_pct": args.sl_pct,
                  "trail_sl_to_cost": not args.no_trail, "target": args.target, "max_loss": args.max_loss,
                  "lots": args.lots, "name": f"timed_straddle_{args.symbol.lower()}"}]
        poll = args.poll
    if not specs:
        log.info("No enabled strategies.")
        return 0

    today = date.today()
    log_dir = args.log_dir or Path(cfg.get("log_dir", DEFAULT_DIR))
    if today.weekday() >= 5:
        log.info("Weekend — nothing to do.")
        return 0

    from trading_app.options_paper.lock import LaneLock

    lock = LaneLock("scheduled_or_cli")
    if not lock.acquire():
        log.warning("Options paper lane is already running (%s) — not starting a second copy.", lock.current())
        return 0
    supervisor = None
    try:
        from trading_app.options_paper.safety import SafetyPolicy, SafetySupervisor
        from trading_app.options_paper.quotes import WebSocketQuoteSource
        supervisor = SafetySupervisor(log_dir, today, SafetyPolicy.from_config(cfg.get("safety")))
        supervisor.start(external=True)
        cm, chain = connect()
        strategies = build_strategies(specs, chain, today, build_model_pricer(), log_dir=log_dir)
        if not strategies:
            return 1
        attach_daily_log(today, log_dir)
        log.info("PAPER ONLY — no orders. %d strategies, poll %.0fs.", len(strategies), poll)
        run_strategies(strategies, AngelQuoteSource(cm.smart_api), today, poll, on_cycle=lambda q: lock.heartbeat(),
                       safety=supervisor, fallback=WebSocketQuoteSource(cm), external_watchdog=True)
        log.info("Summary: %s", strategies[0].ledger.summary_path)
        if log_dir.resolve() != DEFAULT_DIR.resolve():
            from trading_app.options_paper.report import write_excel
            write_excel(log_dir, out_dir=log_dir / "reports", asof=today)
        return 0
    finally:
        if supervisor is not None and supervisor.state.get("active"):
            supervisor.finish()
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
