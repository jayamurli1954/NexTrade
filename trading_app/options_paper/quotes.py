"""Quote sources for the options paper lane. Read-only market data; no order endpoints are used."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Protocol

from trading_app.options_paper.instruments import INDEX_TOKENS

_INDEX_SYMBOL_BY_TOKEN = {token: symbol for symbol, token in INDEX_TOKENS.items()}


@dataclass(frozen=True)
class Quote:
    token: str
    ltp: float
    bid: Optional[float] = None
    ask: Optional[float] = None
    feed_time: Optional[datetime] = None   # exchange feed timestamp (detects stale/holiday data)
    source: str = "REST"

    @property
    def buy_price(self) -> float:
        """Price we would pay to buy now (ask, else LTP)."""
        return self.ask if self.ask and self.ask > 0 else self.ltp

    @property
    def sell_price(self) -> float:
        """Price we would receive selling now (bid, else LTP)."""
        return self.bid if self.bid and self.bid > 0 else self.ltp


class QuoteSource(Protocol):
    def fetch(self, nse_tokens: Iterable[str], nfo_tokens: Iterable[str]) -> Dict[str, Quote]: ...


class WebSocketQuoteSource:
    """Fallback to the dashboard's separately streaming option ticks; no REST or order calls."""
    def __init__(self, connection):
        self.connection = connection
        self.subscribed = set()
        self.socket = None

    def subscribe(self, nse_tokens, nfo_tokens):
        cm = self.connection
        if self.socket is not cm.websocket:
            self.subscribed.clear()
            self.socket = cm.websocket
        tokens = set(map(str, nse_tokens)) | set(map(str, nfo_tokens))
        new = tokens - self.subscribed
        if not new and cm.websocket_connected:
            return
        reverse = {}
        for key, token in cm.token_map.items():
            if str(token) in new and str(token) not in reverse and ":" in key:
                reverse[str(token)] = key
        # Index token keys collide with scrip-master aliases (e.g. NSE:NIFTY=26000);
        # always subscribe the canonical index symbol so the dashboard cache stores it.
        for token, symbol in _INDEX_SYMBOL_BY_TOKEN.items():
            if token in new:
                reverse[token] = f"NSE:{symbol}"
        pairs = []
        for token, key in reverse.items():
            exch, symbol = key.split(":", 1)
            pairs.append((symbol, exch, token))
        if pairs and cm.websocket_connected and cm.subscribe_symbols(pairs):
            self.subscribed.update(reverse)
        if not cm.websocket_connected:
            self.subscribed.clear()

    def fetch(self, nse_tokens, nfo_tokens):
        cm = self.connection
        if not cm.websocket_connected:
            return {}
        wanted = set(map(str, nse_tokens)) | set(map(str, nfo_tokens))
        with cm.ltp_lock:
            rows = [dict(row) for row in cm.ltp_data.values() if str(row.get("token")) in wanted]
        out = {}
        for row in rows:
            timestamp = row.get("exchange_ts")
            if timestamp and row.get("ltp", 0) > 0:
                token = str(row["token"])
                out[token] = Quote(token, row["ltp"], feed_time=datetime.fromtimestamp(timestamp), source="WEBSOCKET_LTP")
        return out


def _best(levels) -> Optional[float]:
    for lv in levels or []:
        try:
            px = float(lv.get("price") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if px > 0:
            return px
    return None


def _parse_time(v) -> Optional[datetime]:
    if not v:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(v).strip(), fmt)
        except ValueError:
            continue
    return None


def parse_market_data(resp: dict) -> Dict[str, Quote]:
    """Parse SmartAPI getMarketData('FULL', ...) response into {token: Quote}."""
    if not isinstance(resp, dict) or not resp.get("status"):
        msg = resp.get("message") if isinstance(resp, dict) else resp
        raise RuntimeError(f"getMarketData failed: {msg}")
    out: Dict[str, Quote] = {}
    for row in (resp.get("data") or {}).get("fetched") or []:
        tok = str(row.get("symbolToken"))
        depth = row.get("depth") or {}
        out[tok] = Quote(tok, float(row.get("ltp") or 0.0), _best(depth.get("buy")), _best(depth.get("sell")),
                         _parse_time(row.get("exchFeedTime") or row.get("exchTradeTime")))
    return out


class AngelQuoteSource:
    """One FULL-mode REST call per poll for index + all legs, via the shared Angel REST limiter."""

    def __init__(self, smart_api, rest_call: Optional[Callable] = None, clock: Callable[[], datetime] = datetime.now):
        self.api = smart_api
        self._clock = clock
        if rest_call is None:
            from trading_app.angel_rest_limiter import angel_rest_call

            rest_call = angel_rest_call
        self._call = rest_call

    MAX_TOKENS_PER_CALL = 50  # Angel market-data limit per request

    def _ltp_fallback(self, symbol: str, token: str, now: datetime) -> Optional[Quote]:
        """Index rows sometimes omit exchFeedTime; ltpData still gives the live index level."""
        if not hasattr(self.api, "ltpData"):
            return None
        try:
            resp = self._call("options_paper.ltpData", lambda: self.api.ltpData("NSE", symbol, token))
        except Exception:
            return None
        if not isinstance(resp, dict) or not resp.get("status"):
            return None
        data = resp.get("data") or {}
        try:
            ltp = float(data.get("ltp") or 0)
        except (TypeError, ValueError):
            return None
        if ltp <= 0:
            return None
        return Quote(token, ltp, feed_time=now, source="REST_LTP")

    def fetch(self, nse_tokens: Iterable[str], nfo_tokens: Iterable[str]) -> Dict[str, Quote]:
        nse = [str(t) for t in dict.fromkeys(nse_tokens)]
        nfo = [str(t) for t in dict.fromkeys(nfo_tokens)]
        items = [("NSE", t) for t in nse] + [("NFO", t) for t in nfo]
        out: Dict[str, Quote] = {}
        for i in range(0, len(items), self.MAX_TOKENS_PER_CALL):
            req: Dict[str, List[str]] = {}
            for exch, tok in items[i:i + self.MAX_TOKENS_PER_CALL]:
                req.setdefault(exch, []).append(tok)
            resp = self._call("options_paper.getMarketData", lambda r=req: self.api.getMarketData("FULL", r))
            out.update(parse_market_data(resp))
        now = self._clock()
        for tok in nse:
            symbol = _INDEX_SYMBOL_BY_TOKEN.get(tok)
            if not symbol:
                continue
            quote = out.get(tok)
            if quote is None:
                quote = self._ltp_fallback(symbol, tok, now)
                if quote is not None:
                    out[tok] = quote
            elif quote.feed_time is None:
                # Indices are not traded instruments and usually have no exchFeedTime;
                # the authenticated REST response we just received is our receipt time.
                out[tok] = replace(quote, feed_time=now)
        return out
