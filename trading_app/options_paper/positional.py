"""
Paper version of the positional short straddle (research: ``research/real_options/variants.py``, doc §13).

Sell the ATM straddle at ``entry_hm`` exactly ``entry_days_before_expiry`` calendar days before the weekly expiry
(1 = the day before; a cycle whose entry day would fall on a weekend or holiday is not traded, so the position never
sits over a weekend), hold overnight with the per-leg stop watched from the 09:15 open, and buy back at ``exit_hm``
on expiry day.

The ledger is per day, so an open position is carried forward: on a new day with no state of its own, the strategy
adopts the newest earlier state that is still OPEN. If the lane did not run on expiry day, the old position is closed
marked ``missed_expiry_exit`` (an event, no summary row — the exit price is unknown) so it is never picked up again.
"""

from __future__ import annotations

import json
from datetime import date

from trading_app.options_paper.straddle import PaperLeg, StraddleState, TimedStraddlePaper

MARKET_OPEN_HM = (9, 15)


class PositionalStraddlePaper(TimedStraddlePaper):
    strategy_id = "positional_straddle"

    # ------------------------------------------------------------------ carry-over
    def _restore(self) -> None:
        super()._restore()
        if self.ledger.load_state() is not None:
            return
        prev = self._latest_open_state()
        if prev is None:
            return
        path, st = prev
        expiry = date.fromisoformat(st["expiry"])
        if expiry < self.today:
            st["phase"], st["exit_reason"] = "DONE", "missed_expiry_exit"
            path.write_text(json.dumps(st, indent=1, default=str), encoding="utf-8")
            self.ledger.event("missed_expiry_exit", from_state=path.name, expiry=st["expiry"],
                              legs=[lg["symbol"] for lg in st.get("legs", [])])
            return
        legs = [PaperLeg(**lg) for lg in st.get("legs", [])]
        extra = dict(st.get("extra") or {})
        extra.setdefault("entry_date", path.name[:10])
        self.s = StraddleState(phase="OPEN", expiry=st["expiry"], atm=st.get("atm"), spot_entry=st.get("spot_entry"),
                               legs=legs, extra=extra)
        self.ledger.event("carried_over", from_state=path.name, expiry=st["expiry"],
                          open_legs=[lg.symbol for lg in legs if lg.open])
        self._persist()

    def _latest_open_state(self):
        suffix = f"_{self.name}_state.json"
        for path in sorted(self.ledger.root.glob(f"*{suffix}"), reverse=True):
            day = path.name[:10]
            if day >= self.today.isoformat():
                continue
            try:
                st = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if st.get("phase") == "OPEN" and st.get("expiry"):
                return path, st
            return None  # the newest earlier state is closed: nothing to carry
        return None

    # ------------------------------------------------------------------ hooks
    @property
    def watch_from_hm(self):
        return MARKET_OPEN_HM if self.s.phase == "OPEN" else self.p.entry_hm

    def _exit_due(self, m: int, exit_m: int) -> bool:
        return self.s.expiry == self.today.isoformat() and m >= exit_m

    def _prepare_legs(self, spot: float) -> None:
        exp = self.chain.nearest_expiry(self.p.symbol, self.today)
        if exp is None:
            self.s.phase, self.s.exit_reason = "SKIPPED", "no_expiry_in_scrip_master"
            self.ledger.event("skipped", reason=self.s.exit_reason)
            return
        days = (exp - self.today).days
        if days != self.p.entry_days_before_expiry:
            self.s.phase, self.s.exit_reason = "SKIPPED", f"not_entry_day_dte{days}"
            self.ledger.event("skipped", reason=self.s.exit_reason, expiry=exp.isoformat())
            return
        super()._prepare_legs(spot)
        if self.s.phase == "READY":
            self.s.extra["entry_date"] = self.today.isoformat()
