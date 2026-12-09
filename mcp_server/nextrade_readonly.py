"""
Read-only MCP server for NexTrade.

Lets Claude look at what the running NexTrade dashboard already knows — paper positions,
opportunity signals, scheduled orders, the options paper lane, live prices and daily candles —
through the dashboard's own HTTP API on this computer.

Safety by construction:
  * Only HTTP GET, only to a fixed allowlist of read endpoints (no rescan, no downloads,
    nothing that arms, executes, cancels or closes anything). There is no order tool.
  * Only talks to the local dashboard (127.0.0.1 / localhost). A non-local NEXTRADE_URL is refused.
  * Holds no credentials and makes no Angel login: prices come through the dashboard's
    existing session, so there is never a second Angel login.

Run: python mcp_server/nextrade_readonly.py   (stdio; registered for this project in .mcp.json)
Optional: NEXTRADE_URL=http://127.0.0.1:8580 to skip port discovery.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from mcp.server.fastmcp import FastMCP

# The dashboard binds the first free port of these (web_dashboard.py candidate_ports).
CANDIDATE_PORTS = (8580, 8581, 8582, 8590)
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
TIMEOUT_SEC = 10.0
MAX_CHARS = 60_000  # keep big payloads (journal, reports) from flooding the conversation

# Every endpoint this server may call. Read-only GETs only.
READ_ENDPOINTS = frozenset({
    "/api/heartbeat",
    "/api/status",
    "/api/positions",
    "/api/opportunities",
    "/api/scheduled_paper_trades",
    "/api/options_paper/status",
    "/api/options_paper/report",
    "/api/ltp",
    "/api/terminal/ohlc",
    "/api/journal",
    "/api/premarket",
    "/api/watchlist",
    "/api/mandate/today",
    "/api/external_scan",
})

SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,24}$")

mcp = FastMCP("nextrade-readonly")
_base_url: Optional[str] = None


class DashboardUnavailable(RuntimeError):
    pass


def _check_local(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http" or (parts.hostname or "") not in LOCAL_HOSTS:
        raise ValueError(f"NEXTRADE_URL must be a local http address (127.0.0.1 or localhost), got {url!r}")
    return f"http://{parts.hostname}:{parts.port or 80}"


def _get_raw(base: str, path: str, params: Optional[Dict[str, Any]] = None, timeout: float = TIMEOUT_SEC) -> Any:
    if path not in READ_ENDPOINTS:
        raise ValueError(f"{path} is not a read-only endpoint this server may call")
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local, allowlisted)
        return json.loads(resp.read().decode("utf-8"))


def _find_dashboard() -> str:
    global _base_url
    if _base_url:
        return _base_url
    env = os.environ.get("NEXTRADE_URL", "").strip()
    candidates = [_check_local(env)] if env else [f"http://127.0.0.1:{p}" for p in CANDIDATE_PORTS]
    for base in candidates:
        try:
            _get_raw(base, "/api/heartbeat", timeout=2.0)
            _base_url = base
            return base
        except (urllib.error.URLError, OSError, ValueError):
            continue
    raise DashboardUnavailable(
        "NexTrade dashboard is not running (tried " + ", ".join(candidates) + "). Start it, then ask again."
    )


def _fetch(path: str, params: Optional[Dict[str, Any]] = None) -> str:
    """GET an allowlisted endpoint and return compact JSON text (truncated if huge)."""
    global _base_url
    try:
        base = _find_dashboard()
        data = _get_raw(base, path, params)
    except DashboardUnavailable as exc:
        return json.dumps({"error": str(exc)})
    except (urllib.error.URLError, OSError) as exc:
        _base_url = None  # dashboard may have restarted on another port
        return json.dumps({"error": f"NexTrade request failed: {exc}"})
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    text = json.dumps(data, default=str, ensure_ascii=False)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f'... [truncated: {len(text) - MAX_CHARS} more characters]'
    return text


def _symbol(value: str) -> str:
    sym = str(value or "").strip().upper()
    if not SYMBOL_RE.match(sym):
        raise ValueError(f"Not a valid NSE symbol: {value!r}")
    return sym


# --------------------------------------------------------------------------- tools (all read-only)

@mcp.tool()
def system_status() -> str:
    """NexTrade dashboard status: market open/closed, capital, today's paper P&L, Angel connection."""
    return _fetch("/api/status")


@mcp.tool()
def paper_positions() -> str:
    """Open equity paper positions with entry, stop, target and live mark."""
    return _fetch("/api/positions")


@mcp.tool()
def opportunities() -> str:
    """Today's Opportunities scanner signals (from the morning scan) with live Angel prices."""
    return _fetch("/api/opportunities")


@mcp.tool()
def scheduled_paper_orders() -> str:
    """Scheduled paper orders: armed, filled (with how each ended) or expired."""
    return _fetch("/api/scheduled_paper_trades")


@mcp.tool()
def options_paper_status() -> str:
    """Options paper lane right now: each strategy's phase, live legs, MTM and today's events."""
    return _fetch("/api/options_paper/status")


@mcp.tool()
def options_paper_report() -> str:
    """Options paper lane results to date: per-strategy P&L, win rate, drawdown, peak MTM given back."""
    return _fetch("/api/options_paper/report")


@mcp.tool()
def live_price(symbol: str) -> str:
    """Live NSE price for one symbol through the dashboard's Angel session (e.g. "RELIANCE")."""
    try:
        sym = _symbol(symbol)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return _fetch("/api/ltp", {"symbol": sym, "exchange": "NSE"})


@mcp.tool()
def daily_candles(symbol: str, bars: int = 80) -> str:
    """Daily OHLCV candles for one NSE symbol (1 to 400 bars)."""
    try:
        sym = _symbol(symbol)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return _fetch("/api/terminal/ohlc", {"symbol": sym, "bars": max(1, min(int(bars), 400))})


@mcp.tool()
def trade_journal() -> str:
    """Closed paper trades and journal analytics (large; may be truncated)."""
    return _fetch("/api/journal")


@mcp.tool()
def premarket() -> str:
    """Pre-market briefing the dashboard prepared for today."""
    return _fetch("/api/premarket")


@mcp.tool()
def watchlist() -> str:
    """The watchlist the scanner uses."""
    return _fetch("/api/watchlist")


@mcp.tool()
def day_mandate() -> str:
    """Today's trading mandate: regime, allowed styles and day risk limits."""
    return _fetch("/api/mandate/today")


@mcp.tool()
def breakout_scan() -> str:
    """Today's NIFTY 500 opening-range breakouts (india-scanner) with their time-machine replays,
    plus the pre-market daily setups. Read-only: what the Opportunities tab shows."""
    return _fetch("/api/external_scan")


if __name__ == "__main__":
    mcp.run()
