"""
Live paper version of the timed short straddle/strangle (same rules as research/timed_straddle).

Fills are simulated at the *real* quote: sells at best bid, buys at best ask. Stops trigger on
LTP >= stop (like an exchange SL trigger) and fill at the ask on that poll, so the gap between
the stop and the actual fill is measured, not assumed. Every fill also records the backtest
model's price for the same moment (when VIX is available) to measure model error/slippage.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from typing import Callable, Dict, List, Optional

from research.timed_straddle.profit_lock import needs_mtm
from research.timed_straddle.costs import fill_cost
from research.timed_straddle.params import TimedStraddleParams
from trading_app.options_paper.instruments import INDEX_TOKENS, OptionChainIndex, OptionContract
from trading_app.options_paper.ledger import PaperLedger
from trading_app.options_paper.quotes import Quote

ModelPricer = Callable[[str, float, float, float, datetime, date], float]

ENTRY_GRACE_MIN = 15  # give up on entry if quotes never arrive within this many minutes


@dataclass
class PaperLeg:
    opt: str
    strike: float
    side: int                 # -1 short, +1 long
    token: str
    symbol: str
    entry: float = 0.0
    stop: Optional[float] = None
    exit: Optional[float] = None
    exit_reason: str = ""
    charges: float = 0.0
    model_entry: Optional[float] = None
    model_exit: Optional[float] = None
    exit_filled_qty: int = 0
    exit_notional: float = 0.0

    @property
    def open(self) -> bool:
        return self.exit is None


@dataclass
class StraddleState:
    phase: str = "WAIT_ENTRY"       # WAIT_ENTRY -> OPEN -> DONE / SKIPPED
    expiry: Optional[str] = None
    atm: Optional[float] = None
    spot_entry: Optional[float] = None
    legs: List[PaperLeg] = field(default_factory=list)
    exit_reason: str = ""
    extra: Dict = field(default_factory=dict)   # strategy-specific state (e.g. strike candidates)


class TimedStraddlePaper:
    strategy_id = "timed_straddle"

    def __init__(self, params: TimedStraddleParams, chain: OptionChainIndex, ledger: PaperLedger,
                 today: date, model_pricer: Optional[ModelPricer] = None, name: Optional[str] = None):
        self.name = name or f"{self.strategy_id}_{params.symbol.lower()}"
        self.p = params
        self.chain = chain
        self.ledger = ledger
        self.today = today
        self.model = model_pricer
        self.recovery_tokens = None
        self.protection_buffer_pct = None
        self.require_defined_risk = False
        self.exit_execution = None  # injectable paper executor: requested quantity -> filled quantity
        self.s = StraddleState()
        self._restore()

    # ------------------------------------------------------------------ persistence
    def _restore(self) -> None:
        st = self.ledger.load_state()
        if not st:
            return
        legs = [PaperLeg(**lg) for lg in st.pop("legs", [])]
        self.s = StraddleState(**st, legs=legs)
        if self.s.phase == "OPEN":
            self._restore_position_size()
        if self.s.extra.get("summary_pending"):
            self._write_pending_summary()
        self.ledger.event("resumed", phase=self.s.phase, legs=len(legs))

    def _restore_position_size(self) -> None:
        """Use original quantity and brokerage, even if today's configuration has changed."""
        original = PaperLedger(self.name, date.fromisoformat(self.entry_date), self.ledger.root)
        saved = self.s.extra
        qty, brokerage = saved.get("qty"), saved.get("brokerage_per_order")
        if qty is None and original.events_path.exists():
            import json
            for line in original.events_path.read_text(encoding="utf-8").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("kind") == "start":
                    brokerage = (event.get("params") or {}).get("brokerage_per_order", brokerage)
                if event.get("kind") == "fill" and event.get("reason") == "entry":
                    qty = event.get("qty")
                    break
        if qty:
            self.p = replace(self.p, lots=1, lot_size=int(qty),
                             brokerage_per_order=self.p.brokerage_per_order if brokerage is None else float(brokerage))
        saved.update(qty=self.p.qty, brokerage_per_order=self.p.brokerage_per_order)

    def _persist(self) -> None:
        d = asdict(self.s)
        self.ledger.save_state(d)

    # ------------------------------------------------------------------ helpers
    @property
    def done(self) -> bool:
        return self.s.phase in ("DONE", "SKIPPED")

    @property
    def entry_date(self) -> str:
        return self.s.extra.get("entry_date", self.ledger.day.isoformat())

    @property
    def exit_pending(self) -> bool:
        return self.s.phase == "OPEN" and bool(self.s.extra.get("pending_exit"))

    def defer_exit(self, reason: str) -> None:
        if self.s.phase == "OPEN" and not self.exit_pending:
            self.s.extra["pending_exit"] = reason
            self.ledger.event("exit_pending", reason=reason, entry_date=self.entry_date)
            self._persist()

    def required_tokens(self):
        nse = [INDEX_TOKENS[self.p.symbol], INDEX_TOKENS["INDIAVIX"]]
        nfo = [lg.token for lg in self.s.legs if lg.open and
               (self.recovery_tokens is None or lg.token in self.recovery_tokens)]
        return nse, nfo

    @property
    def watch_from_hm(self):
        """Earliest time the runner must start polling for this strategy (entry time by default)."""
        return (9, 15) if self.exit_pending else self.p.entry_hm

    def _exit_due(self, m: int, exit_m: int) -> bool:
        """Hard time exit check for an OPEN position (positional strategies only exit on expiry day)."""
        return m >= exit_m

    def _mins(self, now: datetime) -> int:
        return now.hour * 60 + now.minute

    def _model(self, leg: PaperLeg, spot: float, vix: Optional[float], now: datetime) -> Optional[float]:
        if self.model is None or not vix or not self.s.expiry:
            return None
        try:
            return round(self.model(leg.opt, leg.strike, spot, vix, now, date.fromisoformat(self.s.expiry)), 2)
        except Exception:
            return None

    def _fill(self, leg: PaperLeg, q: Quote, side: str, spot: float, vix: Optional[float], now: datetime,
              is_entry: bool, reason: str = "") -> None:
        px = q.sell_price if side == "SELL" else q.buy_price
        qty = self.p.qty
        if not is_entry:
            if not leg.open:
                return
            remaining = self.p.qty - leg.exit_filled_qty
            qty = remaining if self.exit_execution is None else int(self.exit_execution(leg, q, remaining, reason))
            if not 0 <= qty <= remaining:
                raise ValueError("Invalid paper exit fill quantity")
            if not qty:
                self.ledger.event("exit_rejected", symbol=leg.symbol, remaining=remaining, reason=reason)
                return
        leg.charges += fill_cost(px, qty, side, self.p.brokerage_per_order)
        model_px = self._model(leg, spot, vix, now)
        if is_entry:
            leg.entry, leg.model_entry = px, model_px
        else:
            leg.exit_filled_qty += qty
            leg.exit_notional += px * qty
            if leg.exit_filled_qty == self.p.qty:
                leg.exit, leg.exit_reason, leg.model_exit = leg.exit_notional / self.p.qty, reason, model_px
                orders = self.s.extra.get("protective_orders", {})
                if leg.symbol in orders:
                    orders[leg.symbol]["status"] = "FILLED" if reason == "sl" else "CANCELLED"
            else:
                self.ledger.event("exit_partial", symbol=leg.symbol, filled=qty, remaining=self.p.qty-leg.exit_filled_qty)
                self.defer_exit(reason)
        self.ledger.event("fill", side=side, symbol=leg.symbol, price=px, ltp=q.ltp, bid=q.bid, ask=q.ask,
                          model=model_px, spot=spot, vix=vix, reason=reason or "entry", qty=qty, quote_source=q.source)
        if not is_entry:
            self._persist()

    def _mtm(self, quotes: Dict[str, Quote]) -> Optional[float]:
        pts, charges = 0.0, 0.0
        for lg in self.s.legs:
            charges += lg.charges
            if lg.open:
                q = quotes.get(lg.token)
                if q is None:
                    return None
                mark = q.buy_price if lg.side < 0 else q.sell_price
            else:
                mark = lg.exit
            if lg.open and lg.exit_filled_qty:
                mark = (lg.exit_notional + mark * (self.p.qty - lg.exit_filled_qty)) / self.p.qty
            pts += (mark - lg.entry) * lg.side
        return pts * self.p.qty - charges

    def _track_mtm(self, quotes: Dict[str, Quote], now: Optional[datetime], mtm: Optional[float] = None) -> None:
        """Keep the highest and lowest position MTM (net of charges so far) and when each happened.

        Measured on every poll while the position is open, at the price it would cost to close
        (ask for shorts, bid for longs). Lives in state ``extra`` so it survives restarts and,
        for positional trades, carries across days.
        """
        if mtm is None:
            mtm = self._mtm(quotes)
        if mtm is None:
            return
        ex = self.s.extra
        at = now.strftime("%Y-%m-%d %H:%M:%S") if now is not None else ""
        if ex.get("mtm_peak") is None or mtm > ex["mtm_peak"]:
            ex["mtm_peak"], ex["mtm_peak_time"] = round(mtm, 2), at
        if ex.get("mtm_low") is None or mtm < ex["mtm_low"]:
            ex["mtm_low"], ex["mtm_low_time"] = round(mtm, 2), at

    # ------------------------------------------------------------------ main step
    def on_tick(self, now: datetime, quotes: Dict[str, Quote]) -> None:
        if self.done:
            return
        if self.exit_pending:
            if self._mins(now) >= 9 * 60 + 15:
                self.force_close(quotes, now, self.s.extra["pending_exit"])
            return
        spot_q = quotes.get(INDEX_TOKENS[self.p.symbol])
        vix_q = quotes.get(INDEX_TOKENS["INDIAVIX"])
        spot = spot_q.ltp if spot_q else 0.0
        if spot <= 0 and self.s.phase != "OPEN":
            return  # entries need the index; stops, targets and loss limits only need leg prices
        vix = vix_q.ltp if vix_q else None
        m = self._mins(now)
        entry_m = self.p.entry_hm[0] * 60 + self.p.entry_hm[1]
        exit_m = self.p.exit_hm[0] * 60 + self.p.exit_hm[1]

        if self.s.phase == "WAIT_ENTRY":
            if m < entry_m:
                return
            if m >= exit_m or m > entry_m + ENTRY_GRACE_MIN:
                self.s.phase, self.s.exit_reason = "SKIPPED", "entry_window_missed"
                self.ledger.event("skipped", reason=self.s.exit_reason)
                self._persist()
                return
            self._prepare_legs(spot)
            if self.s.phase == "SKIPPED":
                self._persist()
                return
            # need quotes for the new legs: ask caller to fetch again next poll
            missing = [lg for lg in self.s.legs if lg.token not in quotes]
            if missing:
                self._persist()
                return
            self._enter(spot, vix, now, quotes)
            self._persist()
            return

        if self.s.phase == "READY":
            missing = [lg for lg in self.s.legs if lg.token not in quotes]
            if missing:
                if m > entry_m + ENTRY_GRACE_MIN:
                    self.s.phase, self.s.exit_reason = "SKIPPED", "no_option_quotes"
                    self.ledger.event("skipped", reason=self.s.exit_reason)
                    self._persist()
                return
            self._enter(spot, vix, now, quotes)
            self._persist()
            return

        if self.s.phase != "OPEN":
            return
        self._track_mtm(quotes, now)

        if self._exit_due(m, exit_m):
            self._close_all(quotes, spot, vix, now, "time")
            return

        shorts = {lg.opt: lg for lg in self.s.legs if lg.side < 0}
        wings = {lg.opt: lg for lg in self.s.legs if lg.side > 0}
        for opt, leg in shorts.items():
            if not leg.open:
                continue
            q = quotes.get(leg.token)
            if q is None:
                continue
            if self.protection_buffer_pct is None and q.ltp >= leg.stop:
                self._fill(leg, q, "BUY", spot, vix, now, False, "sl")
                if leg.open:
                    continue
                w = wings.get(opt)
                if self.p.sell_wing_on_stop and w is not None and w.open and w.token in quotes:
                    self._fill(w, quotes[w.token], "SELL", spot, vix, now, False, "sl_wing")
                other = shorts["PE" if opt == "CE" else "CE"]
                if self.p.trail_sl_to_cost and other.open:
                    other.stop = min(other.stop, other.entry)
                    self.ledger.event("trail_to_cost", symbol=other.symbol, stop=other.stop)

        if not any(lg.open for lg in shorts.values()):
            self._close_all(quotes, spot, vix, now, "all_sl")
            return

        if needs_mtm(self.p):
            mtm = self._mtm(quotes)
            if mtm is not None and self._mtm_exit(mtm, quotes, spot, vix, now):
                return
        self._persist()

    # ------------------------------------------------------------------ phases
    def _prepare_legs(self, spot: float) -> None:
        exp = self.chain.nearest_expiry(self.p.symbol, self.today)
        if exp is None:
            self.s.phase, self.s.exit_reason = "SKIPPED", "no_expiry_in_scrip_master"
            self.ledger.event("skipped", reason=self.s.exit_reason)
            return
        dte = (exp - self.today).days
        if self.p.max_dte is not None and dte > self.p.max_dte:
            self.s.phase, self.s.exit_reason = "SKIPPED", f"not_trading_day_dte{dte}"
            self.ledger.event("skipped", reason=self.s.exit_reason, expiry=exp.isoformat())
            return
        step = self.p.strike_step
        atm = round(spot / step) * step
        ce_k, pe_k = atm + self.p.points_from_atm, atm - self.p.points_from_atm
        wanted = []
        if self.p.buy_wings:
            wanted += [("CE", ce_k + self.p.wing_points, +1), ("PE", pe_k - self.p.wing_points, +1)]
        wanted += [("CE", ce_k, -1), ("PE", pe_k, -1)]
        legs: List[PaperLeg] = []
        for opt, k, side in wanted:
            c: Optional[OptionContract] = self.chain.get(self.p.symbol, exp, k, opt)
            if c is None:
                self.s.phase, self.s.exit_reason = "SKIPPED", f"contract_missing_{opt}_{k:g}"
                self.ledger.event("skipped", reason=self.s.exit_reason)
                return
            legs.append(PaperLeg(opt=opt, strike=k, side=side, token=c.token, symbol=c.symbol))
        self.s.expiry, self.s.atm, self.s.spot_entry, self.s.legs = exp.isoformat(), atm, spot, legs
        self.s.phase = "READY"
        self.ledger.event("legs_selected", expiry=self.s.expiry, atm=atm, spot=spot,
                          legs=[lg.symbol for lg in legs])

    def _enter(self, spot: float, vix: Optional[float], now: datetime, quotes: Dict[str, Quote]) -> None:
        if self.require_defined_risk:
            from trading_app.options_paper.safety import has_protective_wings
            if not has_protective_wings(self.s.legs):
                self.s.phase, self.s.exit_reason = "SKIPPED", "unhedged_entry_blocked"
                self.ledger.event("skipped", reason=self.s.exit_reason)
                return
        self.s.extra["entry_date"] = self.today.isoformat()
        self.s.extra.update(qty=self.p.qty, brokerage_per_order=self.p.brokerage_per_order)
        for lg in self.s.legs:  # wings first (they are listed first)
            self._fill(lg, quotes[lg.token], "BUY" if lg.side > 0 else "SELL", spot, vix, now, True)
            if lg.side < 0:
                lg.stop = round(lg.entry * (1.0 + self.p.sl_pct / 100.0), 2)
        self.s.phase = "OPEN"
        self.arm_protection()
        credit = sum(lg.entry for lg in self.s.legs if lg.side < 0)
        self.ledger.event("entered", credit=round(credit, 2),
                          stops={lg.symbol: lg.stop for lg in self.s.legs if lg.side < 0})

    def _close_all(self, quotes, spot, vix, now, why: str) -> None:
        self.defer_exit(why)
        for lg in sorted(self.s.legs, key=lambda leg: leg.side):
            if lg.open:
                if lg.side > 0 and any(short.open and short.side < 0 and short.opt == lg.opt for short in self.s.legs):
                    continue  # retain the hedge while the corresponding short remains open
                q = quotes.get(lg.token)
                if (q is None or q.ltp < 0 or (q.feed_time and q.feed_time.date() != now.date()) or
                        (self.recovery_tokens is not None and
                         (lg.token not in self.recovery_tokens or q.feed_time is None))):
                    continue  # retry next poll
                self._fill(lg, q, "BUY" if lg.side < 0 else "SELL", spot, vix, now, False, why)
        if any(lg.open for lg in self.s.legs):
            self._persist()
            return
        self._finish(why, spot, vix, now)

    def arm_protection(self):
        """Persist simulated SL-limit orders. This is a paper broker model, not a live order."""
        if self.protection_buffer_pct is None or self.s.phase != "OPEN":
            return
        orders = self.s.extra.setdefault("protective_orders", {})
        changed = False
        for leg in self.s.legs:
            if leg.open and leg.side < 0 and leg.stop is not None:
                if leg.symbol not in orders or orders[leg.symbol].get("trigger") != leg.stop:
                    orders[leg.symbol] = {"trigger": leg.stop, "limit": round(leg.stop * (1 + self.protection_buffer_pct / 100), 2),
                                          "status": "ARMED", "mode": "SIMULATED_SL_LIMIT"}
                    self.ledger.event("protective_order_armed", symbol=leg.symbol, **orders[leg.symbol])
                    changed = True
        if changed:
            self._persist()

    def protective_tick(self, now, quotes):
        """Evaluate simulated stop-limit orders independently of strategy/index quote processing."""
        if self.protection_buffer_pct is None or self.s.phase != "OPEN" or self.exit_pending:
            return
        self.arm_protection()
        orders = self.s.extra["protective_orders"]
        for leg in [lg for lg in self.s.legs if lg.open and lg.side < 0]:
            q = quotes.get(leg.token)
            order = orders.get(leg.symbol)
            if q is None or not order:
                continue
            if order["status"] == "ARMED" and q.ltp >= order["trigger"]:
                order["status"] = "TRIGGERED"
                self.ledger.event("protective_order_triggered", symbol=leg.symbol, price=q.ltp)
                self._persist()
            if order["status"] != "TRIGGERED":
                continue
            if q.buy_price > order["limit"]:
                # Price gapped past the limit: take the slippage on this leg at market rather
                # than halting every strategy for the day.
                self.ledger.event("protective_order_slipped", symbol=leg.symbol,
                                  limit=order["limit"], price=q.buy_price)
            self._fill(leg, q, "BUY", 0, None, now, False, "sl")
            if leg.open:
                self.defer_exit("protective_exit_incomplete")
                continue
            if self.strategy_id != "premium_strangle" and self.p.sell_wing_on_stop:
                for wing in self.s.legs:
                    if wing.open and wing.side > 0 and wing.opt == leg.opt and wing.token in quotes:
                        self._fill(wing, quotes[wing.token], "SELL", 0, None, now, False, "sl_wing")
            if self.p.trail_sl_to_cost:
                for other in self.s.legs:
                    if other.open and other.side < 0:
                        other.stop = min(other.stop, other.entry)
        self.arm_protection()
        if not any(lg.open for lg in self.s.legs if lg.side < 0):
            self._close_all(quotes, 0, None, now, "all_legs_out" if self.strategy_id == "premium_strangle" else "all_sl")

    def protection_unfilled(self):
        return any(order.get("status") == "TRIGGERED" for order in self.s.extra.get("protective_orders", {}).values())

    def _mtm_exit(self, mtm: float, quotes, spot, vix, now) -> bool:
        """Max loss / profit lock / target on position MTM. Lock peak persists across restarts."""
        from research.timed_straddle.profit_lock import ProfitLockTracker, mtm_exit_reason

        peak = self.s.extra.get("lock_peak")
        tracker = ProfitLockTracker(self.p.profit_lock, float("-inf") if peak is None else float(peak))
        why = mtm_exit_reason(self.p, mtm, tracker)
        if tracker.rule is not None and tracker.peak != float("-inf"):
            before = self.s.extra.get("locked")
            self.s.extra["lock_peak"], self.s.extra["locked"] = tracker.peak, tracker.locked
            if tracker.locked is not None and tracker.locked != before:
                self.ledger.event("profit_lock", mtm=round(mtm, 2), locked=tracker.locked)
        if why:
            self._close_all(quotes, spot, vix, now, why)
            return True
        return False

    def force_close(self, quotes: Dict[str, Quote], now: datetime, why: str = "manual_stop") -> None:
        """Operator stop (Ctrl+C) — square off open legs at current quotes."""
        if self.s.phase != "OPEN":
            return
        spot_q = quotes.get(INDEX_TOKENS[self.p.symbol])
        vix_q = quotes.get(INDEX_TOKENS["INDIAVIX"])
        self._close_all(quotes, spot_q.ltp if spot_q else 0.0, vix_q.ltp if vix_q else None, now, why)

    def _finish(self, why: str, spot, vix, now) -> None:
        if any(lg.exit_reason == "sl" for lg in self.s.legs) and why == "time":
            why = "time_after_sl"
        self.s.phase, self.s.exit_reason = "DONE", why
        self.s.extra.pop("pending_exit", None)
        gross = sum((lg.exit - lg.entry) * lg.side for lg in self.s.legs)
        charges = sum(lg.charges for lg in self.s.legs)
        shorts = [lg for lg in self.s.legs if lg.side < 0]
        credit = sum(lg.entry for lg in shorts)
        model_credit = (sum(lg.model_entry for lg in shorts)
                        if all(lg.model_entry is not None for lg in shorts) else None)
        row = {
            "symbol": self.p.symbol, "expiry": self.s.expiry, "atm": self.s.atm,
            "entry_date": self.entry_date, "exit_date": now.date().isoformat(),
            "entry_credit": round(credit, 2), "exit_reason": why,
            "gross_points": round(gross, 2), "charges": round(charges, 2),
            "net_pnl": round(gross * self.p.qty - charges, 2),
            "model_entry_credit": round(model_credit, 2) if model_credit is not None else "",
            "fill_vs_model_points": round(credit - model_credit, 2) if model_credit is not None else "",
            "legs": ";".join(f"{lg.symbol}:{lg.entry}->{lg.exit}({lg.exit_reason})" for lg in self.s.legs),
        }
        n_out, out_s, out_open = self.ledger.outage_totals()
        row.update(quote_outages=n_out, quote_outage_s=out_s, outage_while_open=out_open)
        # The closing fills are part of the range too (the final result can be the day's high or low).
        self._track_mtm({}, now if isinstance(now, datetime) else None, mtm=row["net_pnl"])
        ex = self.s.extra
        row.update(mtm_peak=ex.get("mtm_peak", ""), mtm_peak_time=ex.get("mtm_peak_time", ""),
                   mtm_low=ex.get("mtm_low", ""), mtm_low_time=ex.get("mtm_low_time", ""))
        self.ledger.event("day_done", **row)
        self.s.extra["summary_pending"] = row
        self._persist()
        self._write_pending_summary()

    def _write_pending_summary(self) -> None:
        self.ledger.write_summary(self.s.extra["summary_pending"])
        self.s.extra.pop("summary_pending")
        self._persist()
