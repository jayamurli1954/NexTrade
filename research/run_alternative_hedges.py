"""Hedge-only, matched-short-tape replay using actual option bars.

The original strategy entry and short-exit fills are frozen (including any position MTM
exit); each alternative changes only the protection. This explicitly screens hedge
economics and marked risk, without claiming to retest hedge-dependent short signals.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.arass.excel_index_loader import DEFAULT_INDEX_EXCEL, SHEET_MAP, load_excel_sheet_ohlcv
from research.real_options.daily_proxy import daily_from_bhavcopy
from research.real_options.engine import C, O, RealPriceEngine
from research.real_options.store import iter_days
from research.real_options.variants import PositionalStraddleEngine
from research.timed_straddle.costs import fill_cost
from trading_app.options_paper.runner import spec_to_params

ROOT = Path(__file__).resolve().parents[1]
POLICIES = ("current", "daily_fixed", "weekly_reuse", "shared_pool", "premium_10pct", "premium_5pct")


class MissingData(Exception):
    pass


@dataclass
class LegTape:
    opt: str
    strike: float
    side: int
    entry: float
    exit: float
    entry_day: date
    exit_day: date
    entry_index: int
    exit_index: int
    exit_field: int
    reason: str

    @classmethod
    def from_real(cls, leg):
        return cls(leg["opt"], leg["strike"], leg["side"], leg["entry_raw"], leg["exit_raw"],
                   date.fromisoformat(leg["entry_day"]), date.fromisoformat(leg["exit_day"]),
                   leg["entry_index"], leg["exit_index"], leg["exit_field"], leg["why"])


@dataclass
class Ticket:
    ident: str
    name: str
    product: str
    qty: int
    width: float
    slip: float
    wing_slip: float
    brokerage: float
    keep_wings: bool
    legs: list[LegTape]

    @property
    def shorts(self):
        return [leg for leg in self.legs if leg.side < 0]


@dataclass
class Holding:
    opt: str
    strike: float
    owner: str
    qty: int
    product: str
    mark: float
    slip: float
    brokerage: float
    assignment: str | None = None
    side: int = 1


class MinuteMarket:
    def __init__(self, day):
        self.day, self.expiry = day.day, day.expiry
        self.last = len(day.spot) - 1
        self.raw = day

    def available(self, opt):
        return self.raw.available(opt)

    def price(self, opt, strike, minute, field):
        bars = self.raw.series(strike, opt)
        if bars is None or not np.isfinite(bars[minute, field]) or bars[minute, field] <= 0:
            raise MissingData(f"{self.day} {opt} {strike:g} minute {minute}")
        return float(bars[minute, field])


class DailyMarket:
    def __init__(self, day):
        self.day, self.expiry = day.day, day.expiry
        self.last = 374
        self.rows = {(r.option_type, float(r.strike)): r for r in day.chain.itertuples()}
        self.spot = day.spot_open

    def available(self, opt):
        return [strike for side, strike in self.rows if side == opt]

    def price(self, opt, strike, minute, field):
        row = self.rows.get((opt, float(strike)))
        if row is None:
            raise MissingData(f"{self.day} {opt} {strike:g}")
        value = row.open if minute == 0 else row.close
        if not np.isfinite(value) or value <= 0:
            raise MissingData(f"{self.day} {opt} {strike:g} price")
        return float(value)


class Replay:
    """Single-writer lot ledger. A long lot is assigned to at most one short lot at a time."""
    def __init__(self, policy, markets, tickets):
        self.policy, self.markets, self.tickets = policy, markets, tickets
        self.wings: list[Holding] = []
        self.short_holdings: dict[str, Holding] = {}
        self.original_longs: dict[str, Holding] = {}
        self.active: dict[str, Ticket] = {}
        self.daily = defaultdict(float)
        self.stats = defaultdict(lambda: defaultdict(float))
        self.day = None

    def pnl(self, owner, value):
        self.daily[self.day, owner] += value

    def mark(self, holding, price):
        self.pnl(holding.owner, (price-holding.mark)*holding.qty*holding.side)
        holding.mark = price

    def fee(self, holding, price, side):
        charge = fill_cost(price, holding.qty, side, holding.brokerage)
        self.pnl(holding.owner, -charge)
        self.stats[holding.owner]["charges"] += charge

    def sell_wing(self, holding, market, minute, field):
        price = max(market.price(holding.opt, holding.strike, minute, field)-holding.slip, .05)
        self.mark(holding, price)
        self.fee(holding, price, "SELL")
        self.wings.remove(holding)
        self.stats[holding.owner]["hedge_sell_orders"] += 1

    def choose(self, ticket, leg, market):
        sign = 1 if leg.opt == "CE" else -1
        compatible = [wing for wing in self.wings if wing.assignment is None and wing.opt == leg.opt and
                      wing.qty == ticket.qty and wing.product == ticket.product and
                      0 < (wing.strike-leg.strike)*sign <= ticket.width and
                      (self.policy == "shared_pool" or wing.owner == ticket.name)]
        if self.policy in ("weekly_reuse", "shared_pool") and compatible:
            # Re-use the closest compatible free lot. Never allocate a lot twice.
            chosen = min(compatible, key=lambda wing: abs(wing.strike-leg.strike))
            return chosen, chosen.strike
        if self.policy.startswith("premium_"):
            fraction = .10 if self.policy == "premium_10pct" else .05
            cap = leg.entry*fraction
            for strike in sorted((k for k in market.available(leg.opt)
                                  if 0 < (k-leg.strike)*sign <= ticket.width), key=lambda k: abs(k-leg.strike)):
                try:
                    price = market.price(leg.opt, strike, leg.entry_index, O)
                except MissingData:
                    continue
                if price+ticket.wing_slip <= cap:
                    return None, float(strike)
            return None, None
        return None, leg.strike+sign*ticket.width

    def open_ticket(self, ticket, market):
        """Buy or reserve both wings before either short is opened."""
        if self.policy == "current":
            self.active[ticket.ident] = ticket
            self.stats[ticket.name]["trades"] += 1
            return
        plans = [(leg, *self.choose(ticket, leg, market)) for leg in ticket.shorts]
        if any(strike is None for _, _, strike in plans):
            self.stats[ticket.name]["budget_skipped"] += 1
            return
        # A missing fixed wing means this ticket/cycle cannot be priced on these historical data.
        prices = [market.price(leg.opt, strike, leg.entry_index, O) for leg, _, strike in plans]
        for (leg, existing, strike), price in zip(plans, prices):
            tag = f"{ticket.ident}:{leg.opt}"
            if existing is not None:
                self.mark(existing, price)
                existing.owner, existing.assignment = ticket.name, tag
                self.stats[ticket.name]["hedge_reuses"] += 1
            else:
                price += ticket.wing_slip
                wing = Holding(leg.opt, strike, ticket.name, ticket.qty, ticket.product, price,
                               ticket.wing_slip, ticket.brokerage, tag)
                self.wings.append(wing)
                self.fee(wing, price, "BUY")
                self.stats[ticket.name]["hedge_buy_orders"] += 1
                if self.policy == "weekly_reuse":
                    for old in list(self.wings):
                        if old is not wing and old.owner == ticket.name and old.opt == leg.opt and old.assignment is None:
                            self.sell_wing(old, market, leg.entry_index, O)
            width = abs(strike-leg.strike)
            self.stats[ticket.name]["max_spread_width"] = max(self.stats[ticket.name]["max_spread_width"], width)
            self.stats[ticket.name]["max_width_rupees_per_leg"] = max(self.stats[ticket.name]["max_width_rupees_per_leg"], width*ticket.qty)
        self.active[ticket.ident] = ticket
        self.stats[ticket.name]["trades"] += 1

    def open_leg(self, ticket, leg):
        if ticket.ident not in self.active or (leg.side > 0 and self.policy != "current"):
            return
        h = Holding(leg.opt, leg.strike, ticket.name, ticket.qty, ticket.product, leg.entry,
                    ticket.wing_slip, ticket.brokerage, side=leg.side)
        book = self.short_holdings if leg.side < 0 else self.original_longs
        book[f"{ticket.ident}:{leg.opt}"] = h
        self.fee(h, leg.entry, "SELL" if leg.side < 0 else "BUY")
        if leg.side<0 and self.policy != "current":
            matches=[w for w in self.wings if w.assignment==f"{ticket.ident}:{leg.opt}"]
            assert len(matches)==1 and matches[0].qty==ticket.qty
        if leg.side<0 and self.policy == "current":
            original=self.original_longs.get(f"{ticket.ident}:{leg.opt}")
            if original and (original.strike-leg.strike)*(1 if leg.opt=="CE" else -1)>0:
                width=abs(original.strike-leg.strike)
                self.stats[ticket.name]["max_spread_width"]=max(self.stats[ticket.name]["max_spread_width"],width)
                self.stats[ticket.name]["max_width_rupees_per_leg"]=max(self.stats[ticket.name]["max_width_rupees_per_leg"],width*ticket.qty)
            else:
                self.stats[ticket.name]["unhedged_short_entries"]+=1
        self.stats[ticket.name]["peak_short_qty"] = max(self.stats[ticket.name]["peak_short_qty"],
                                                        sum(x.qty for x in self.short_holdings.values() if x.owner==ticket.name))
        self.stats["PORTFOLIO"]["peak_short_qty"] = max(self.stats["PORTFOLIO"]["peak_short_qty"], sum(x.qty for x in self.short_holdings.values()))
        self.stats["PORTFOLIO"]["peak_hedge_qty"] = max(self.stats["PORTFOLIO"]["peak_hedge_qty"], sum(x.qty for x in self.wings)+sum(x.qty for x in self.original_longs.values()))

    def close_leg(self, ticket, leg, market):
        if ticket.ident not in self.active or (leg.side>0 and self.policy!="current"):
            return
        tag=f"{ticket.ident}:{leg.opt}"
        h=(self.short_holdings if leg.side<0 else self.original_longs).pop(tag)
        self.mark(h, leg.exit)
        self.fee(h, leg.exit, "BUY" if leg.side<0 else "SELL")
        if leg.side<0 and self.policy!="current":
            wing=next(w for w in self.wings if w.assignment==tag)
            wing.assignment=None
            if self.policy in ("daily_fixed", "premium_10pct", "premium_5pct") and not ticket.keep_wings:
                self.sell_wing(wing,market,leg.exit_index,leg.exit_field)

    def finish_ticket(self, ticket, market, minute, field):
        if ticket.ident not in self.active:
            return
        if self.policy in ("daily_fixed", "premium_10pct", "premium_5pct") and ticket.keep_wings:
            for wing in list(self.wings):
                if wing.owner==ticket.name and wing.assignment is None:
                    self.sell_wing(wing,market,minute,field)
        self.active.pop(ticket.ident,None)

    def run(self):
        events = defaultdict(list)
        for ticket in self.tickets:
            first=min((leg.entry_day,leg.entry_index) for leg in ticket.shorts)
            events[first[0],first[1]].append((0,ticket,None))
            for leg in ticket.legs:
                if self.policy!="current" and leg.side>0:
                    continue
                events[leg.entry_day,leg.entry_index].append((1,ticket,leg))
                events[leg.exit_day,leg.exit_index].append((2,ticket,leg))
            last=max((leg.exit_day,leg.exit_index,leg.exit_field) for leg in (ticket.legs if self.policy=="current" else ticket.shorts))
            events[last[0],last[1]].append((3,ticket,last[2]))
        for k,market in enumerate(self.markets):
            self.day=market.day
            for minute in sorted(i for d,i in events if d==self.day):
                for kind,ticket,leg in sorted(events[self.day,minute],key=lambda e:e[0]):
                    if kind==0:self.open_ticket(ticket,market)
                    elif kind==1:self.open_leg(ticket,leg)
                    elif kind==2:self.close_leg(ticket,leg,market)
                    else:self.finish_ticket(ticket,market,minute,leg)
            # Shared inventory is reusable intra-session; weekly inventory is held to cycle/week end.
            for wing in list(self.wings):
                if wing.assignment is None and (self.policy!="weekly_reuse" or k==len(self.markets)-1):
                    self.sell_wing(wing,market,market.last,C)
                else:
                    self.mark(wing,market.price(wing.opt,wing.strike,market.last,C))
            for holding in list(self.short_holdings.values())+list(self.original_longs.values()):
                self.mark(holding,market.price(holding.opt,holding.strike,market.last,C))
            for name in {ticket.name for ticket in self.tickets}:
                self.daily.setdefault((market.day,name),0.)
        # The replay never claims a closed cycle if a short or assigned protection remains.
        if self.short_holdings or self.original_longs or self.wings:
            raise MissingData("Incomplete expiry/carry cycle")
        return self.daily,self.stats


def make_ticket(name, spec, width, result, ident):
    _,params,_=spec_to_params(spec)
    keep=spec["type"]=="premium_strangle" or spec["symbol"]=="BANKNIFTY"
    product="CARRYFORWARD" if spec["type"]=="positional_straddle" else "INTRADAY"
    return Ticket(ident,name,product,params.qty,width,params.slip,params.wing_slip,params.brokerage_per_order,keep,
                  [LegTape.from_real(leg) for leg in result.legs if "opt" in leg])


def nifty_cycles(specs,widths):
    intraday={s["name"]:RealPriceEngine(spec_to_params(s)[1],paper_selection=True) for s in specs if s["type"]!="positional_straddle"}
    positional={s["name"]:PositionalStraddleEngine(spec_to_params(s)[1]) for s in specs if s["type"]=="positional_straddle"}
    specs={s["name"]:s for s in specs}
    def build(days):
        if not days or days[-1].day!=days[-1].expiry:return None
        tickets=[]
        for day in days:
            for name,engine in intraday.items():
                dte=(day.expiry-day.day).days
                if day.day.weekday() not in engine.p.trade_weekdays or dte<0 or (engine.p.max_dte is not None and dte>engine.p.max_dte):continue
                result=engine._run_day(day,dte)
                if result:tickets.append(make_ticket(name,specs[name],widths[name],result,f"{name}:{day.day}"))
        for name,engine in positional.items():
            for result in engine._cycle(days):
                if result.dte==engine.p.entry_days_before_expiry and result.date.weekday()<5 and result.expiry.weekday()<5:
                    tickets.append(make_ticket(name,specs[name],widths[name],result,f"{name}:{result.date.date()}"))
        return [MinuteMarket(d) for d in days],tickets
    buf=[]
    for day in iter_days("nifty"):
        if day.day.weekday()>=5:continue
        if buf and day.expiry!=buf[-1].expiry:
            yield build(buf);buf=[]
        buf.append(day)
    if buf:yield build(buf)


def bank_cycles(spec, width):
    _,params,_=spec_to_params(spec)
    spot=load_excel_sheet_ohlcv(DEFAULT_INDEX_EXCEL,SHEET_MAP["BANKNIFTY"])["open"]
    markets=[];tickets=[];key=None
    for d in daily_from_bhavcopy("BANKNIFTY",spot,start="2024-11-21",end=str(spot.index.max().date())):
        if d.day.weekday()>=5 or (d.expiry-d.day).days>spec["max_dte"]:continue
        group=(d.expiry,d.day.isocalendar()[:2])
        if key is not None and group!=key:
            yield markets,tickets;markets=[];tickets=[]
        key=group;m=DailyMarket(d);markets.append(m)
        atm=round(d.spot_open/params.strike_step)*params.strike_step
        legs=[]
        for opt in ("CE","PE"):
            row=m.rows.get((opt,float(atm)))
            if row is None:break
            entry=max(float(row.open)-params.slip,.05);stop=entry*(1+params.sl_pct/100)
            hit=float(row.high)>=stop
            exitp=(stop if hit else float(row.close))+params.slip
            legs.append(LegTape(opt,atm,-1,entry,exitp,d.day,d.day,0,374,C,"sl" if hit else "time"))
        if len(legs)==2:
            tickets.append(Ticket(f"{spec['name']}:{d.day}",spec["name"],"INTRADAY",params.qty,width,params.slip,
                                  params.wing_slip,params.brokerage_per_order,True,legs))
    if markets:yield markets,tickets


def evaluate(cycles,dataset):
    all_daily={p:defaultdict(float) for p in POLICIES};all_stats={p:defaultdict(lambda:defaultdict(float)) for p in POLICIES}
    accepted=excluded=missing_tickets=0;skipped_reasons=defaultdict(int)
    for cycle in cycles:
        if not cycle:continue
        markets,tickets=cycle
        if not tickets:continue
        market_by_day={m.day:m for m in markets}
        # Keep the tape matched across policies, and exclude only unpriceable *tickets*
        # rather than a whole weekly/monthly cycle just because one fixed wing is absent.
        matched=[]
        for ticket in tickets:
            try:
                for leg in ticket.shorts:
                    strike=leg.strike+(ticket.width if leg.opt=="CE" else -ticket.width)
                    market_by_day[leg.entry_day].price(leg.opt,strike,leg.entry_index,O)
                    # Daily-reference wings are closed either with the short, or with the last short.
                    final=max(ticket.shorts,key=lambda x:(x.exit_day,x.exit_index)) if ticket.keep_wings else leg
                    market_by_day[final.exit_day].price(leg.opt,strike,final.exit_index,final.exit_field)
                matched.append(ticket)
            except MissingData:
                missing_tickets+=1
        if not matched:continue
        result={}
        for policy in POLICIES:
            try:
                result[policy]=Replay(policy,markets,matched).run()
            except MissingData:
                skipped_reasons[policy]+=1
                break
        if len(result)!=len(POLICIES):
            excluded+=1;continue
        accepted+=1
        for policy,(daily,stats) in result.items():
            for key,pnl in daily.items():all_daily[policy][key]+=pnl
            for name,fields in stats.items():
                for field,value in fields.items():
                    if field.startswith("max_") or field.startswith("peak_"):
                        all_stats[policy][name][field]=max(all_stats[policy][name][field],value)
                    else:all_stats[policy][name][field]+=value
    print(dataset,"accepted cycles",accepted,"excluded cycles",excluded,"unpriceable tickets",missing_tickets,
          "cycle exclusions by first failing policy",dict(skipped_reasons),flush=True)
    records=[];daily_rows=[]
    for policy,daily in all_daily.items():
        names=sorted({name for _,name in daily}); portfolio=defaultdict(float)
        for (day,name),pnl in sorted(daily.items()):
            daily_rows.append({"dataset":dataset,"policy":policy,"date":day,"strategy":name,"pnl":round(pnl,2)})
            portfolio[day]+=pnl
        for name in names+["PORTFOLIO"]:
            pnl=np.array([pnl for (day,strategy),pnl in sorted(daily.items()) if strategy==name] if name!="PORTFOLIO" else [pnl for _,pnl in sorted(portfolio.items())])
            if len(pnl)==0:continue
            accum=np.cumsum(pnl);dd=accum-np.maximum.accumulate(np.r_[0,accum])[1:]
            s=all_stats[policy][name]
            if name=="PORTFOLIO":
                s.update({f:sum(all_stats[policy][n][f] for n in names) for f in ("trades","budget_skipped","charges","hedge_buy_orders","hedge_sell_orders","hedge_reuses","unhedged_short_entries")})
                s["max_spread_width"]=max(all_stats[policy][n]["max_spread_width"] for n in names)
                s["max_width_rupees_per_leg"]=max(all_stats[policy][n]["max_width_rupees_per_leg"] for n in names)
            records.append({"dataset":dataset,"policy":policy,"strategy":name,"cycles":accepted,"data_excluded_cycles":excluded,
                            "data_excluded_tickets":missing_tickets,"unhedged_short_entries":int(s["unhedged_short_entries"]),
                            "days":len(pnl),"trades":int(s["trades"]),"budget_skipped":int(s["budget_skipped"]),"net_pnl":round(pnl.sum(),2),
                            "max_drawdown":round(dd.min(),2),"worst_marked_day":round(pnl.min(),2),"charges":round(s["charges"],2),
                            "hedge_buy_orders":int(s["hedge_buy_orders"]),"hedge_sell_orders":int(s["hedge_sell_orders"]),
                            "hedge_reuses":int(s["hedge_reuses"]),"peak_short_qty":int(s["peak_short_qty"]),
                            "peak_hedge_qty":int(s["peak_hedge_qty"]),"max_spread_width":s["max_spread_width"] if not s["unhedged_short_entries"] else None,
                            "max_width_rupees_per_leg":s["max_width_rupees_per_leg"] if not s["unhedged_short_entries"] else None})
    return records,daily_rows


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out",type=Path,default=ROOT/"reports/options/alternative_hedges")
    args=ap.parse_args();args.out.mkdir(parents=True,exist_ok=True)
    specs=json.loads((ROOT/"config/options_paper.json").read_text())["strategies"]
    widths={s["name"]:s["wings"] for s in json.loads((ROOT/"config/options_paper_hedged.json").read_text())["strategies"]}
    records,daily=evaluate(nifty_cycles([s for s in specs if s["symbol"]=="NIFTY"],widths),"NIFTY minute short-tape 2020-2024")
    bank=next(s for s in specs if s["symbol"]=="BANKNIFTY")
    r,d=evaluate(bank_cycles(bank,widths[bank["name"]]),"BANKNIFTY monthly daily OHLC proxy")
    records.extend(r);daily.extend(d)
    pd.DataFrame(records).to_csv(args.out/"comparison.csv",index=False)
    pd.DataFrame(daily).to_csv(args.out/"daily_marked_pnl.csv",index=False)
    print(pd.DataFrame(records).query('strategy == "PORTFOLIO"').to_string(index=False))


if __name__=="__main__":
    main()
