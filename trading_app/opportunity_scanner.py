"""
Background watchlist scanner for Phase 7 Opportunities.

Historical candle fetch policy (desktop-parity / rate-limit safe):
  - Prefer local daily OHLC under research/data/feature_store/ohlc_cache/*.csv
    (same speed class as the old PyQt AnalyzerTab — no Angel candle storm),
    but only while its last candle is recent (see _MAX_STALE_BUSINESS_DAYS).
    That cache is filled by research backfills, not daily, so it goes stale;
    scoring stale candles repeats the same signals every day.
  - Otherwise use today's Angel ONE_DAY fetch, kept in storage/scanner_ohlc_cache/
    (separate from the research cache: research prices are split/dividend
    adjusted, Angel's are not, so the two must not be mixed in one file).
  - Fall back to Angel ONE_DAY REST on a miss, and save it for the rest of the day.
  - Live Angel LTP is still used only for BUY/SELL candidates (EnhancedAnalyzer).
  - Once per IST day on first launch; again on Rescan Watchlist.
  - Between scans, /api/opportunities serves cached signals + live LTP only.

Paper trading is unaffected — execution uses WebSocket LTP authority, not historical REST.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("OpportunityScanner")

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCAN_STATE_PATH = os.path.join(_root, "storage", "opportunity_scan_state.json")
_OHLC_CACHE_DIR = os.path.join(_root, "research", "data", "feature_store", "ohlc_cache")
_SCANNER_OHLC_DIR = os.path.join(_root, "storage", "scanner_ohlc_cache")
# A research-cache file is usable only if its last candle is at most this many
# business days before today (2 = yesterday's candle, plus one market holiday).
_MAX_STALE_BUSINESS_DAYS = 2
# Daily bars the analyzer scores on (matches the old local-cache path).
_DAILY_BARS = 50
_PAPER_TRADES_PATH = os.path.join(_root, "paper_trades.json")
_ANALYZER_CONFIG_PATH = os.path.join(_root, "analyzer_config.json")

_lock = threading.Lock()
_started = False
_scan_thread: Optional[threading.Thread] = None

# Cache
_signals: List[Dict[str, Any]] = []
_status: Dict[str, Any] = {
    "state": "idle",  # idle | scanning | ready | error
    "message": "Analyzer not started",
    "symbols_total": 0,
    "symbols_done": 0,
    "current_symbol": "",
    "signals_found": 0,
    "last_scan_ts": None,
    "last_scan_ist": None,
    "last_scan_date_ist": None,
    "scan_mode": "daily_once",  # daily_once | manual_rescan
    "error": None,
    "engine": "EnhancedAnalyzer",
}

# Align with EnhancedAnalyzer / analyzer_config confidence_threshold (0.60)
_MIN_CONFIDENCE = 0.60
_TOP_N = 10

_CONCENTRATION_DEFAULTS = {
    "max_trades_per_symbol_per_day": 2,
    "symbol_cooldown_minutes": 60,
    "pause_symbol_after_consecutive_losses": 2,
    "max_symbols_per_day": 8,
}


def _now_ist() -> datetime:
    """Naive IST clock (entry_time in paper_trades.json is naive IST)."""
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)


def _load_concentration_cfg() -> Dict[str, Any]:
    cfg = dict(_CONCENTRATION_DEFAULTS)
    try:
        with open(_ANALYZER_CONFIG_PATH, "r", encoding="utf-8") as fh:
            block = (json.load(fh) or {}).get("concentration_control", {})
        for k in _CONCENTRATION_DEFAULTS:
            if isinstance(block.get(k), (int, float)):
                cfg[k] = block[k]
    except Exception as exc:
        logger.debug("concentration cfg load failed, using defaults: %s", exc)
    return cfg


def _todays_trades() -> List[Dict[str, Any]]:
    """Closed + active paper trades whose entry is today (IST)."""
    try:
        with open(_PAPER_TRADES_PATH, "r", encoding="utf-8") as fh:
            book = json.load(fh) or {}
    except Exception:
        return []
    today = _now_ist().date()
    out: List[Dict[str, Any]] = []
    for bucket in ("closed_trades", "active_trades"):
        for t in book.get(bucket, []) or []:
            raw = str(t.get("entry_time") or "")[:19]
            try:
                et = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if et.date() == today:
                out.append({"symbol": str(t.get("symbol") or "").upper(),
                            "entry_time": et,
                            "pnl": float(t.get("pnl") or 0.0)})
    return out


def apply_concentration_guard(
    signals: List[Dict[str, Any]],
    todays_trades: Optional[List[Dict[str, Any]]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Drop signals that would over-concentrate the day into a few names.

    Caps repeat entries per symbol, enforces a cooldown after a fresh trade,
    pauses a symbol after consecutive losses, and limits distinct symbols/day.
    Signals are assumed pre-sorted best-first so survivors keep their ranking.
    """
    if todays_trades is None:
        todays_trades = _todays_trades()
    if cfg is None:
        cfg = _load_concentration_cfg()

    now = _now_ist()
    counts = Counter(t["symbol"] for t in todays_trades)
    symbols_today = set(counts)
    max_per = int(cfg["max_trades_per_symbol_per_day"])
    cooldown_s = float(cfg["symbol_cooldown_minutes"]) * 60.0
    loss_pause = int(cfg["pause_symbol_after_consecutive_losses"])
    max_symbols = int(cfg["max_symbols_per_day"])

    kept: List[Dict[str, Any]] = []
    for s in signals:
        sym = str(s.get("symbol") or "").upper()
        recent = [t for t in todays_trades if t["symbol"] == sym]

        if counts.get(sym, 0) >= max_per:
            continue
        last = max((t["entry_time"] for t in recent), default=None)
        if last is not None and (now - last).total_seconds() < cooldown_s:
            continue
        streak = 0
        for t in sorted(recent, key=lambda x: x["entry_time"], reverse=True):
            if t["pnl"] < 0:
                streak += 1
            else:
                break
        if streak >= loss_pause:
            continue
        if sym not in symbols_today and len(symbols_today) >= max_symbols:
            continue

        kept.append(s)
        symbols_today.add(sym)  # taking this name counts against the daily breadth cap
    return kept


def _today_ist_date():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


def _is_recent_candle(last_date, today=None) -> bool:
    """True if a daily candle dated last_date is recent enough to score on today."""
    import numpy as np

    today = today or _today_ist_date()
    try:
        gap = int(np.busday_count(last_date, today))
    except Exception:
        return False
    return gap <= _MAX_STALE_BUSINESS_DAYS


def _completed_candles(df, column: str):
    """
    Drop today's candle. During the session it holds only the volume and range so far, which
    reads as a dead day and hid most signals; the live price already covers today.
    """
    import pandas as pd

    dates = pd.to_datetime(df[column], errors="coerce").dt.date
    return df[dates < _today_ist_date()]


def _read_daily_csv(path: str, period_days: int):
    """Read completed daily OHLCV candles; returns (bars_df, last_date) or (None, None)."""
    import pandas as pd

    df = pd.read_csv(path)
    if df is None or df.empty:
        return None, None
    df = df.rename(columns={c: str(c).strip().lower() for c in df.columns})
    need = {"open", "high", "low", "close", "volume"}
    if "date" not in df.columns or not need.issubset(set(df.columns)):
        return None, None
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for col in need:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["date", "open", "high", "low", "close"]).sort_values("date")
    df = _completed_candles(df, "date")
    if len(df) < 30:
        return None, None
    take = max(int(period_days) or _DAILY_BARS, _DAILY_BARS)
    out = df.tail(take).reset_index(drop=True)
    return out[["open", "high", "low", "close", "volume"]], out["date"].iloc[-1].date()


def _load_local_daily_ohlc(symbol: str, period_days: int = 50):
    """
    Load daily OHLCV from the research feature-store cache (desktop-speed path).
    Returns a DataFrame with open/high/low/close/volume, or None on a miss —
    including when the file's last candle is too old to score on today.
    """
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    path = os.path.join(_OHLC_CACHE_DIR, f"{sym}.csv")
    if not os.path.isfile(path):
        return None
    try:
        bars, last_date = _read_daily_csv(path, period_days)
    except Exception as exc:
        logger.debug("local OHLC miss for %s: %s", sym, exc)
        return None
    if bars is None:
        return None
    if not _is_recent_candle(last_date):
        logger.debug("local OHLC for %s is stale (last candle %s)", sym, last_date)
        return None
    return bars


def _load_scanner_daily_ohlc(symbol: str, period_days: int = 50):
    """Today's Angel ONE_DAY candles saved by an earlier scan this IST day, or None."""
    sym = str(symbol or "").strip().upper()
    path = os.path.join(_SCANNER_OHLC_DIR, f"{sym}.csv")
    if not sym or not os.path.isfile(path):
        return None
    try:
        saved_on = datetime.fromtimestamp(
            os.path.getmtime(path), timezone(timedelta(hours=5, minutes=30))
        ).date()
        if saved_on != _today_ist_date():
            return None
        bars, _ = _read_daily_csv(path, period_days)
        return bars
    except Exception as exc:
        logger.debug("scanner OHLC miss for %s: %s", sym, exc)
        return None


def _save_scanner_daily_ohlc(symbol: str, df) -> None:
    """Keep an Angel ONE_DAY fetch on disk so restarts/rescans today skip the REST call."""
    try:
        import pandas as pd

        if df is None or df.empty or "timestamp" not in df.columns:
            return
        out = df[["timestamp", "open", "high", "low", "close", "volume"]].copy()
        out["date"] = pd.to_datetime(out.pop("timestamp")).dt.strftime("%Y-%m-%d")
        out = out[["date", "open", "high", "low", "close", "volume"]]
        os.makedirs(_SCANNER_OHLC_DIR, exist_ok=True)
        path = os.path.join(_SCANNER_OHLC_DIR, f"{str(symbol).upper()}.csv")
        tmp = path + ".tmp"
        out.to_csv(tmp, index=False)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("scanner OHLC save failed for %s: %s", symbol, exc)


def _fetch_yahoo_daily(symbol: str):
    """Daily candles from Yahoo in the shape ``_save_scanner_daily_ohlc`` expects, or None."""
    import pandas as pd
    from trading_app.breakout_checks import scan_module

    scan = scan_module()
    series = scan.parse_chart(scan.yahoo_get(scan.chart_path(scan.norm(symbol), "6mo", "1d")), symbol)
    df = pd.DataFrame({name: series.get(key) for name, key in
                       (("timestamp", "t"), ("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))})
    df = df.dropna().reset_index(drop=True)
    if len(df) < 30:
        return None
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    if not _is_recent_candle(df["timestamp"].iloc[-1].date()):
        return None
    return df


def _prefetch_daily_ohlc(symbols: List[str]) -> int:
    """
    Fill today's candle cache from Yahoo for symbols that have none.

    Angel refuses candle requests after a few symbols, which stretched a 105-stock scan past an
    hour. Yahoo's NSE daily OHLC matched Angel's exactly when compared on 2026-12-28 (19 symbols).
    Symbols that fail here still fall back to Angel in the scan.
    """
    from concurrent.futures import ThreadPoolExecutor

    missing = [s for s in symbols if not _has_fresh_daily_ohlc(s)]
    if not missing:
        return 0
    try:
        from trading_app.breakout_checks import scan_module
        scan_module()  # load once, before the threads need it
    except Exception as exc:
        logger.warning("Yahoo candle prefetch unavailable: %s", exc)
        return 0

    def one(sym: str) -> bool:
        try:
            df = _fetch_yahoo_daily(sym)
            if df is None:
                return False
            _save_scanner_daily_ohlc(sym, df)
            return _load_scanner_daily_ohlc(sym) is not None
        except Exception as exc:
            logger.debug("Yahoo candles failed for %s: %s", sym, exc)
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        done = sum(pool.map(one, missing))
    logger.info("Yahoo candle prefetch: %d/%d symbols", done, len(missing))
    return done


def _has_fresh_daily_ohlc(symbol: str) -> bool:
    return (
        _load_local_daily_ohlc(symbol) is not None
        or _load_scanner_daily_ohlc(symbol) is not None
    )


class _AngelHistDataProvider:
    """Adapter: local daily OHLC first, Angel fallback + LTP for EnhancedAnalyzer."""

    def __init__(self, conn):
        self._conn = conn
        self.local_hist_hits = 0
        self.angel_hist_hits = 0

    def get_ltp(self, symbol: str, exchange: str = "NSE"):
        try:
            from trading_app.angel_market_data_bridge import get_ltp_quote
            q = get_ltp_quote(symbol, exchange)
            if q and float(q.get("ltp") or 0) > 0:
                return float(q["ltp"])
        except Exception:
            pass
        # Fall back to connection manager (WS cache) — never invent sample prices here
        try:
            with self._conn.ltp_lock:
                row = self._conn.ltp_data.get(symbol.upper())
            if row and float(row.get("ltp") or 0) > 0:
                age = time.time() - float(row.get("timestamp") or 0)
                if age <= 60:
                    return float(row["ltp"])
        except Exception:
            pass
        return None

    def get_historical(self, symbol: str, exchange: str = "NSE", period_days: int = 50, **kwargs):
        """
        Default: ONE_DAY (local OHLC cache first).
        Explicit interval (e.g. FIVE_MINUTE for stop/target ATR) goes to Angel —
        do not force the 40-day floor or local daily CSV for intraday intervals.
        """
        interval = str(kwargs.get("interval") or "ONE_DAY").upper()
        if interval in ("ONE_DAY", "DAY", "1D", "D"):
            bars = max(int(period_days), 40)
            local = _load_local_daily_ohlc(symbol, period_days=bars)
            if local is None:
                local = _load_scanner_daily_ohlc(symbol, period_days=bars)
            if local is not None and not local.empty:
                self.local_hist_hits += 1
                return local
            self.angel_hist_hits += 1
            # Angel counts calendar days; ask for enough to cover _DAILY_BARS trading days.
            df = self._conn.get_historical(
                symbol=symbol,
                exchange=exchange,
                interval="ONE_DAY",
                period_days=max(int(bars * 1.6), 80),
            )
            if df is not None and not df.empty:
                _save_scanner_daily_ohlc(symbol, df)
                if "timestamp" in df.columns:
                    df = _completed_candles(df, "timestamp")
                df = df.tail(max(bars, _DAILY_BARS)).reset_index(drop=True)
            return df
        # Intraday (candidates only) — narrow lookback, rate-limit-safe path
        try:
            from trading_app.angel_rest_limiter import rest_in_cooldown
            if rest_in_cooldown("historical"):
                return __import__("pandas").DataFrame()
        except Exception:
            pass
        self.angel_hist_hits += 1
        return self._conn.get_historical(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            period_days=max(int(period_days), 1),
        )


def get_scan_status() -> Dict[str, Any]:
    with _lock:
        return dict(_status)


def get_cached_signals() -> List[Dict[str, Any]]:
    with _lock:
        return [dict(s) for s in _signals]


def _set_status(**kwargs) -> None:
    with _lock:
        _status.update(kwargs)


def _ist_now_str() -> str:
    try:
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.now(ist).strftime("%d %b %Y %I:%M:%S %p IST")
    except Exception:
        return time.strftime("%Y-%m-%d %H:%M:%S")


def _ist_today() -> str:
    try:
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.now(ist).strftime("%Y-%m-%d")
    except Exception:
        return time.strftime("%Y-%m-%d")


def _load_scan_state() -> bool:
    """Load persisted signals if today's IST scan has any saved progress (complete or partial)."""
    global _signals
    if not os.path.exists(_SCAN_STATE_PATH):
        logger.info("No opportunity scan cache on disk — morning historical scan will run")
        return False
    try:
        with open(_SCAN_STATE_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f) or {}
        if str(payload.get("scan_date_ist") or "") != _ist_today():
            logger.info(
                "Opportunity scan cache is for %s (today %s) — morning scan will run",
                payload.get("scan_date_ist"),
                _ist_today(),
            )
            return False
        completed = bool(payload.get("scan_completed"))
        symbols_done = int(payload.get("symbols_done") or 0)
        symbols_total = int(payload.get("symbols_total") or 0)
        signals = list(payload.get("signals") or [])
        if not completed and symbols_done <= 0 and not signals:
            return False
        _signals = signals
        if completed:
            msg = (
                "Today's analyzer scan restored from disk — live LTP refreshed on demand. "
                "Click Rescan Watchlist to fetch fresh historical candles."
            )
        else:
            msg = (
                f"Partial scan restored ({symbols_done}/{symbols_total} symbols) — "
                "live LTP only. Click Rescan Watchlist to finish historical fetch."
            )
        _set_status(
            state="ready",
            message=msg,
            symbols_total=symbols_total,
            symbols_done=symbols_done,
            signals_found=int(payload.get("signals_found") or len(signals)),
            last_scan_ts=payload.get("last_scan_ts"),
            last_scan_ist=payload.get("last_scan_ist"),
            last_scan_date_ist=payload.get("scan_date_ist"),
            scan_mode=str(payload.get("scan_mode") or "daily_once"),
            error=None,
        )
        logger.info(
            "Restored %d cached opportunity signals for %s (%s, no historical rescan)",
            len(signals),
            _ist_today(),
            "complete" if completed else f"partial {symbols_done}/{symbols_total}",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to load opportunity scan state: %s", exc)
        return False


def _save_scan_state(
    signals: List[Dict[str, Any]],
    *,
    symbols_total: int,
    symbols_done: int,
    scan_mode: str = "daily_once",
    scan_completed: bool = True,
) -> None:
    try:
        os.makedirs(os.path.dirname(_SCAN_STATE_PATH), exist_ok=True)
        payload = {
            "scan_date_ist": _ist_today(),
            "scan_completed": bool(scan_completed),
            "scan_mode": scan_mode,
            "last_scan_ts": time.time(),
            "last_scan_ist": _ist_now_str(),
            "symbols_total": symbols_total,
            "symbols_done": symbols_done,
            "signals_found": len(signals),
            "signals": signals,
        }
        tmp_path = _SCAN_STATE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, _SCAN_STATE_PATH)
    except Exception as exc:
        logger.warning("Failed to persist opportunity scan state: %s", exc)


def _wait_rest_ready(max_wait_sec: float = 120.0) -> None:
    """Block until Angel REST cooldown clears (or timeout) before historical scan."""
    try:
        from trading_app.angel_rest_limiter import rest_in_cooldown, rest_cooldown_remaining
    except Exception:
        return
    deadline = time.time() + float(max_wait_sec)
    while rest_in_cooldown("historical") and time.time() < deadline:
        wait = float(rest_cooldown_remaining("historical") or 0.0)
        _set_status(
            message=f"Waiting for Angel REST cooldown ({wait:.0f}s) before historical scan…",
        )
        time.sleep(min(wait + 1.0, 15.0))


def run_scan_once(max_symbols: Optional[int] = None, *, scan_mode: str = "daily_once") -> List[Dict[str, Any]]:
    """Synchronous watchlist scan — used by background loop and manual refresh."""
    from ui_new.connection_manager import get_connection_manager
    from analyzer.enhanced_analyzer import EnhancedAnalyzer

    conn = get_connection_manager()
    if not conn.is_connected:
        conn.load_config()
        conn.connect_broker()

    symbols = list(conn.stock_list or [])
    if not symbols:
        # Fallback: watchlist.json
        try:
            import json
            with open(os.path.join(_root, "watchlist.json"), "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                symbols = [str(s).upper() for s in raw]
            elif isinstance(raw, dict):
                symbols = [str(s).upper() for s in raw.keys()]
        except Exception as exc:
            logger.warning("watchlist load failed: %s", exc)

    symbols = [s for s in symbols if s and isinstance(s, str)]
    if max_symbols:
        symbols = symbols[: int(max_symbols)]

    _set_status(state="scanning", message=f"Loading daily candles for {len(symbols)} symbols…",
                symbols_total=len(symbols), symbols_done=0, scan_mode=scan_mode, error=None)
    _prefetch_daily_ohlc(symbols)

    # Count only symbols whose daily candles are recent — a stale cache file is a miss.
    local_ready = sum(1 for s in symbols if _has_fresh_daily_ohlc(s))
    if symbols and local_ready < len(symbols):
        logger.info(
            "Opportunity scan: %d/%d symbols have recent local candles; "
            "the rest fetch Angel ONE_DAY (saved for today)",
            local_ready, len(symbols),
        )
    use_local_primary = local_ready >= max(1, int(0.8 * len(symbols))) if symbols else False

    # Only wait on Angel REST when we expect candle REST traffic (cache miss path).
    if not use_local_primary:
        _set_status(
            state="scanning",
            message="Waiting for Angel REST (rate-limit safe) before historical scan…",
            symbols_total=len(symbols),
            symbols_done=0,
            current_symbol="",
            signals_found=0,
            scan_mode=scan_mode,
            error=None,
        )
        _wait_rest_ready(max_wait_sec=180.0)

    hist_msg = (
        f"Scanning {len(symbols)} symbols via local daily OHLC "
        f"({local_ready}/{len(symbols)} cached) — Angel LTP for candidates only…"
        if use_local_primary
        else f"Scanning {len(symbols)} watchlist symbols (Angel ONE_DAY candles)…"
    )
    _set_status(
        state="scanning",
        message=hist_msg,
        symbols_total=len(symbols),
        symbols_done=0,
        current_symbol="",
        signals_found=0,
        scan_mode=scan_mode,
        error=None,
    )

    provider = _AngelHistDataProvider(conn)
    config_path = os.path.join(_root, "config.json")
    analyzer = EnhancedAnalyzer(provider, config_file=config_path if os.path.exists(config_path) else None)
    # Desktop AnalyzerTab paced ~0.5s/symbol (analyzer sleep) + 0.01s between.
    # Old web path forced 1.8–2.5s and waited 45s on every rate-limit → multi-hour scans.
    analyzer.rate_limit_sec = 0.05 if use_local_primary else 0.55
    original_sleep = time.sleep

    def _paced_sleep(sec):
        # Cap per-symbol delay inside analyze_symbol (normally 0.5s)
        if 0.4 <= float(sec) <= 0.6:
            return original_sleep(float(getattr(analyzer, "rate_limit_sec", 0.5)))
        return original_sleep(sec)

    try:
        from trading_app.angel_rest_limiter import rest_in_cooldown, rest_cooldown_remaining
    except Exception:
        rest_in_cooldown = lambda *_: False  # type: ignore
        rest_cooldown_remaining = lambda *_: 0.0  # type: ignore

    signals: List[Dict[str, Any]] = []
    symbols_done = 0
    scan_aborted = False
    cooldown_waits = 0
    try:
        time.sleep = _paced_sleep  # type: ignore
        for idx, sym in enumerate(symbols):
            # Local-primary scans barely touch Angel hist REST — don't abort on UI/other cooldowns.
            if rest_in_cooldown("historical") and not use_local_primary:
                wait = float(rest_cooldown_remaining("historical") or 0.0)
                cooldown_waits += 1
                _set_status(
                    current_symbol=str(sym).upper(),
                    message=f"Angel REST cooldown — pausing scan ({wait:.0f}s left) before {sym}",
                )
                if wait > 0:
                    original_sleep(min(wait + 1.0, 60.0))
                # Skip this symbol if still blocked — do not death-spiral retry into another 45s ban
                if rest_in_cooldown("historical"):
                    logger.warning("Skipping %s during Angel REST cooldown (continue scan)", sym)
                    symbols_done = idx + 1
                    continue
            try:
                _set_status(
                    current_symbol=str(sym).upper(),
                    message=f"Analyzing {sym} ({idx + 1}/{len(symbols)})…",
                )
                sig = analyzer.analyze_symbol(sym, "NSE")
                # Do not re-analyze the same symbol after a rate-limit trip — that re-bans Angel.
                if sig and float(sig.get("confidence") or 0) >= _MIN_CONFIDENCE:
                    if str(sig.get("action") or "").upper() in ("BUY", "SELL"):
                        signals.append(sig)
            except Exception as exc:
                logger.debug("scan skip %s: %s", sym, exc)

            symbols_done = idx + 1
            interim = sorted(signals, key=lambda x: float(x.get("confidence") or 0), reverse=True)[:_TOP_N]
            with _lock:
                global _signals
                _signals = interim

            pct = int(round(100.0 * symbols_done / max(len(symbols), 1)))
            _set_status(
                symbols_done=symbols_done,
                symbols_total=len(symbols),
                current_symbol=str(sym).upper(),
                signals_found=len(signals),
                message=(
                    f"Analyzed {symbols_done}/{len(symbols)} ({pct}%) — "
                    f"last {sym} — {len(signals)} signals"
                    + (
                        f" [local OHLC {provider.local_hist_hits}, Angel hist {provider.angel_hist_hits}]"
                        if (symbols_done % 10 == 0 or symbols_done == len(symbols))
                        else ""
                    )
                ),
            )

            # Persist every 5 symbols so same-day restart can skip historical rescan.
            if symbols_done % 5 == 0 or symbols_done == len(symbols):
                _save_scan_state(
                    interim,
                    symbols_total=len(symbols),
                    symbols_done=symbols_done,
                    scan_mode=scan_mode,
                    scan_completed=False,
                )
            # Tiny yield like desktop AnalyzerTab (0.01s) when on local path
            if use_local_primary:
                original_sleep(0.01)
    finally:
        time.sleep = original_sleep  # type: ignore

    logger.info(
        "Opportunity scan done: local_ohlc=%s angel_hist=%s cooldown_waits=%s signals=%s",
        provider.local_hist_hits,
        provider.angel_hist_hits,
        cooldown_waits,
        len(signals),
    )
    signals.sort(key=lambda x: float(x.get("confidence") or 0), reverse=True)
    pre_guard = len(signals)
    signals = apply_concentration_guard(signals)
    if len(signals) < pre_guard:
        logger.info(
            "Concentration guard filtered %s/%s signals (per-symbol cap / cooldown / loss-pause / breadth)",
            pre_guard - len(signals), pre_guard,
        )
    top = signals[:_TOP_N]
    scan_completed = not scan_aborted and symbols_done >= len(symbols)

    with _lock:
        _signals = top

    if scan_completed:
        ready_msg = (
            f"Ready — top {len(top)} of {len(signals)} signals from {len(symbols)} stocks"
            f" (local OHLC {provider.local_hist_hits}, Angel hist {provider.angel_hist_hits}). "
            "Further polls use live LTP only until manual rescan."
        )
    else:
        ready_msg = (
            f"Partial — {symbols_done}/{len(symbols)} symbols analyzed, "
            f"{len(signals)} signals. Restart will not rescan; use Rescan Watchlist to continue."
        )

    _set_status(
        state="ready",
        message=ready_msg,
        symbols_total=len(symbols),
        symbols_done=symbols_done,
        current_symbol="",
        signals_found=len(signals),
        last_scan_ts=time.time(),
        last_scan_ist=_ist_now_str(),
        last_scan_date_ist=_ist_today(),
        scan_mode=scan_mode,
        error=None,
    )
    _save_scan_state(
        top,
        symbols_total=len(symbols),
        symbols_done=symbols_done,
        scan_mode=scan_mode,
        scan_completed=scan_completed,
    )
    if scan_completed:
        logger.info("Opportunity scan complete: %d signals (showing top %d)", len(signals), len(top))
    else:
        logger.warning(
            "Opportunity scan incomplete: %d/%d symbols, %d signals saved to disk",
            symbols_done,
            len(symbols),
            len(signals),
        )
    return top


def _loop() -> None:
    # Let broker login + WS settle; wait out any startup rate-limit cooldown.
    time.sleep(60.0)
    _wait_rest_ready(max_wait_sec=120.0)
    try:
        run_scan_once(scan_mode="daily_once")
    except Exception as exc:
        logger.exception("Opportunity scan failed")
        _set_status(state="error", message=f"Scan error: {exc}", error=str(exc))


def start_opportunity_scanner() -> None:
    """Idempotent background scanner — call once when dashboard boots."""
    global _started, _scan_thread
    with _lock:
        if _started:
            return
        _started = True

    # Same-day restart: hydrate in-memory signals immediately — no historical rescan.
    if _load_scan_state():
        logger.info("Opportunity scanner ready from persisted cache (restart during market hours)")
        return

    _set_status(state="starting", message="Analyzer starting — morning historical scan pending…")
    _scan_thread = threading.Thread(target=_loop, daemon=True, name="OpportunityScanner")
    _scan_thread.start()
    logger.info("Opportunity scanner thread started (first scan of the day)")


def request_rescan_async() -> bool:
    """User-initiated full historical rescan (only path besides first launch of the day)."""
    with _lock:
        if _status.get("state") == "scanning":
            return False
        _status.update(
            {
                "state": "scanning",
                "message": "Rescan starting — fetching historical candles…",
                "symbols_done": 0,
                "current_symbol": "",
                "signals_found": 0,
                "error": None,
            }
        )

    def _run():
        try:
            run_scan_once(scan_mode="manual_rescan")
        except Exception as exc:
            _set_status(state="error", message=str(exc), error=str(exc), current_symbol="")

    threading.Thread(target=_run, daemon=True, name="OpportunityRescan").start()
    return True
