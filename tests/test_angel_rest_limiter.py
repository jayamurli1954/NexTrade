"""A refused candle request must not stop option quotes; a bad API key must stop everything."""
import pytest

from trading_app import angel_rest_limiter as lim


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(lim, "_cooldowns", {g: (0.0, None) for g in lim.ALL_GROUPS})
    monkeypatch.setattr(lim, "_min_interval_sec", 0.0)


def refuse():
    raise RuntimeError("Access denied because of exceeding access rate")


def test_candle_refusal_only_pauses_candles():
    with pytest.raises(RuntimeError):
        lim.angel_rest_call("historical:getCandleData:NSE:ABB:ONE_DAY", refuse)
    assert lim.rest_in_cooldown("historical") and not lim.rest_in_cooldown()
    assert lim.angel_rest_call("options_paper.getMarketData", lambda: "ok") == "ok"
    assert lim.angel_rest_call("ltp:NSE:ABB", lambda: "ok") == "ok"
    with pytest.raises(RuntimeError, match="cooldown"):
        lim.angel_rest_call("historical:getCandleData:NSE:BEL:ONE_DAY", lambda: "ok")


def test_option_quotes_retry_well_inside_the_45s_outage_limit():
    with pytest.raises(RuntimeError):
        lim.angel_rest_call("options_paper.getMarketData", refuse)
    assert 0 < lim.rest_cooldown_remaining("options") <= 10


def test_invalid_api_key_pauses_every_group():
    lim.angel_rest_call("ltp:NSE:ABB", lambda: {"message": "Invalid API Key", "errorCode": "AG8004"})
    assert all(lim.rest_in_cooldown(g) for g in lim.ALL_GROUPS)


def test_indices_subscribe_on_the_nse_cash_segment():
    from ui_new.connection_manager import ConnectionManager
    sent = []
    cm = ConnectionManager.__new__(ConnectionManager)
    cm.websocket = type("WS", (), {"subscribe": lambda self, cid, mode, data: sent.extend(data)})()
    cm._ws_socket_alive = lambda: True
    cm.ensure_tokens_loaded = lambda: None
    cm.token_map = {}
    assert cm.subscribe_symbols([("NIFTY", "NSE", "99926000"), ("NIFTY29DEC2625200CE", "NFO", "777")])
    assert {d["exchangeType"]: d["tokens"] for d in sent} == {1: ["99926000"], 2: ["777"]}
