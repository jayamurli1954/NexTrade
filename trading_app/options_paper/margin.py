"""Read-only margin estimates for paper option baskets (never submits orders)."""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from trading_app.options_paper.ledger import DEFAULT_DIR

MARGIN_PATH = DEFAULT_DIR / "margin_estimates.json"


def estimate_margin(api, legs, qty, product, quotes, rest_call=None):
    if rest_call is None:
        from trading_app.angel_rest_limiter import angel_rest_call
        rest_call = angel_rest_call
    positions = []
    for leg in legs:
        quote = quotes.get(leg.token)
        if quote is None or quote.ltp <= 0:
            raise ValueError(f"No current quote for {leg.symbol}")
        positions.append({"exchange": "NFO", "token": leg.token, "qty": int(qty),
                          "price": quote.buy_price if leg.side > 0 else quote.sell_price,
                          "productType": product, "tradeType": "BUY" if leg.side > 0 else "SELL",
                          "orderType": "LIMIT"})
    return _margin_request(api, positions, rest_call)


def _margin_request(api, positions, rest_call):
    result = rest_call("options_paper.margin", lambda: api.getMarginApi({"positions": positions}))
    if not result or not result.get("status") or not isinstance(result.get("data"), dict):
        raise RuntimeError("Broker margin estimate unavailable")
    data = result["data"]
    total = float(data.get("totalMarginRequired") or 0)
    if total <= 0:
        raise RuntimeError("Broker returned zero or missing margin; estimate unavailable")
    return {"required_margin": round(total, 2), "components": data.get("marginComponents", {}),
            "positions": positions}


def combined_margin(api, estimates, quote_source, rest_call=None):
    if rest_call is None:
        from trading_app.angel_rest_limiter import angel_rest_call
        rest_call = angel_rest_call
    if not estimates or any(item.get("required_margin") is None for item in estimates):
        raise ValueError("All individual baskets must be available before estimating combined margin")
    combined = {}
    for item in estimates:
        for position in item["positions"]:
            key = position["token"], position["productType"], position["tradeType"]
            combined.setdefault(key, {**position, "qty": 0})["qty"] += position["qty"]
    positions = list(combined.values())
    quotes = quote_source.fetch([], [position["token"] for position in positions])
    for position in positions:
        q = quotes.get(position["token"])
        if q is None or q.ltp <= 0:
            raise ValueError("Combined basket is missing a current quote")
        position["price"] = q.buy_price if position["tradeType"] == "BUY" else q.sell_price
    result = _margin_request(api, positions, rest_call)
    return {"as_of": datetime.now().isoformat(timespec="seconds"), "required_margin": result["required_margin"],
            "components": result["components"], "position_count": len(positions)}


def load_margin_estimates(path=MARGIN_PATH):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"as_of": None, "strategies": []}


def save_margin_estimates(result, path=MARGIN_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    tmp.replace(path)


def current_basket(spec, chain, quote_source, root, today, scratch):
    """Use the latest unexpired selected basket, or select a fresh representative paper basket."""
    from trading_app.options_paper.runner import spec_to_params
    from trading_app.options_paper.ledger import PaperLedger
    from trading_app.options_paper.straddle import PaperLeg, TimedStraddlePaper
    name, params, strategy_class = spec_to_params(spec)
    candidates = sorted(Path(root).glob(f"*_{name}_state.json"), reverse=True)
    if Path(root).resolve() != DEFAULT_DIR.resolve():
        candidates.extend(sorted(DEFAULT_DIR.glob(f"*_{name}_state.json"), reverse=True))
    for path in candidates:
        state = json.loads(path.read_text(encoding="utf-8"))
        expiry, legs = state.get("expiry"), state.get("legs", [])
        if not expiry or expiry < today.isoformat() or len(legs) < 2 or (spec.get("hedge_premium") and len(legs) < 4):
            continue
        contracts = [chain.get(params.symbol, date.fromisoformat(expiry), leg["strike"], leg["opt"]) for leg in legs]
        if all(contract and contract.symbol == leg["symbol"] for contract, leg in zip(contracts, legs)):
            basket = [PaperLeg(leg["opt"], leg["strike"], leg["side"], contract.token, contract.symbol)
                      for leg, contract in zip(legs, contracts)]
            if params.buy_wings:
                shorts = [leg for leg in basket if leg.side < 0]
                wings = []
                for leg in shorts:
                    strike = leg.strike + (params.wing_points if leg.opt == "CE" else -params.wing_points)
                    contract = chain.get(params.symbol, date.fromisoformat(expiry), strike, leg.opt)
                    if contract:
                        wings.append(PaperLeg(leg.opt, strike, 1, contract.token, contract.symbol))
                if len(wings) != 2:
                    continue
                basket = wings + shorts
            elif not spec.get("hedge_premium"):
                basket = [leg for leg in basket if leg.side < 0]
            return basket, params.qty
    sample_class = TimedStraddlePaper if spec["type"] == "positional_straddle" else strategy_class
    sample = sample_class(params, chain, PaperLedger(name, today, scratch), today, name=name)
    moment = datetime.combine(today, datetime.min.time()).replace(hour=params.entry_hm[0], minute=params.entry_hm[1])
    for _ in range(5):
        a, b = sample.required_tokens()
        sample.on_tick(moment, quote_source.fetch(a, b))
        if sample.s.phase in ("READY", "OPEN"):
            return sample.s.legs, params.qty
    raise RuntimeError("No representative current contracts could be selected")


def main():
    """Refresh the dashboard snapshot when the options paper lane is stopped."""
    import argparse
    import tempfile
    import time
    from trading_app.options_paper.lock import LaneLock
    from trading_app.options_paper.instruments import OptionChainIndex
    from trading_app.options_paper.quotes import AngelQuoteSource
    from ui_new.connection_manager import get_connection_manager
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_DIR.parents[1] / "config/options_paper.json")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    log_dir = Path(config.get("log_dir", DEFAULT_DIR))
    if not log_dir.is_absolute():
        log_dir = DEFAULT_DIR.parents[1] / log_dir
    lock = LaneLock("margin_review")
    if not lock.acquire():
        raise SystemExit("Options lane active. Refresh margin estimates when it is stopped.")
    today = date.today()
    result = {"as_of": datetime.now().isoformat(timespec="seconds"),
              "source": "Angel One SmartAPI margin calculator, representative current contracts", "strategies": []}
    try:
        cm = get_connection_manager()
        cm.start_websocket = lambda: None  # one read-only REST session for this short command
        if not cm.connect_broker():
            raise SystemExit("Market-data authentication failed")
        chain, source = OptionChainIndex.from_token_map(cm.token_map), AngelQuoteSource(cm.smart_api)
        with tempfile.TemporaryDirectory() as scratch:
            for spec in config["strategies"]:
                product = "CARRYFORWARD" if spec["type"] == "positional_straddle" else "INTRADAY"
                item = {"strategy": spec["name"], "product": product, "required_margin": None}
                try:
                    legs, qty = current_basket(spec, chain, source, log_dir, today, Path(scratch))
                    quotes = source.fetch([], [leg.token for leg in legs])
                    item.update(quantity_per_leg=qty, contracts=[leg.symbol for leg in legs],
                                **estimate_margin(cm.smart_api, legs, qty, product, quotes))
                except Exception as exc:
                    item.update(status="UNAVAILABLE", reason=type(exc).__name__)
                result["strategies"].append(item)
                time.sleep(2)
        estimates = [item["required_margin"] for item in result["strategies"]]
        result["sum_standalone_margins"] = round(sum(estimates), 2) if all(v is not None for v in estimates) else None
        try:
            result["combined_margin"] = combined_margin(cm.smart_api, result["strategies"], source)
        except Exception:
            result["combined_margin"] = {"required_margin": None, "status": "UNAVAILABLE"}
        save_margin_estimates(result, log_dir / "margin_estimates.json")
        print(json.dumps(result, indent=2))
    finally:
        lock.release()


if __name__ == "__main__":
    main()
