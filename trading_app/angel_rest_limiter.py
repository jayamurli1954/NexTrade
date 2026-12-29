"""
OIE-001 — Central Angel REST rate limiter with cooldown on rate-limit / reset.

All Angel REST calls from the web dashboard / bridge should go through
`angel_rest_call` so UI polling cannot storm the broker API.

Cooldowns are kept per group of calls. Angel limits each endpoint separately, so a refused
candle request (opportunity scan) must not stop the option quotes that watch open positions.
An invalid API key blocks every group.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple, TypeVar

logger = logging.getLogger("AngelRestLimiter")

T = TypeVar("T")

_lock = threading.Lock()
_min_interval_sec = 0.35  # ~2.8 req/s hard ceiling across process
_last_call_ts = 0.0
GENERAL, HISTORICAL, OPTIONS = "general", "historical", "options"
ALL_GROUPS = (GENERAL, HISTORICAL, OPTIONS)
# Option quotes are one call per poll and watch open positions, so they retry sooner.
_RATE_LIMIT_COOLDOWN_SEC = {GENERAL: 45.0, HISTORICAL: 45.0, OPTIONS: 10.0}
_NETWORK_COOLDOWN_SEC = {GENERAL: 20.0, HISTORICAL: 20.0, OPTIONS: 5.0}
_cooldowns: Dict[str, Tuple[float, Optional[str]]] = {g: (0.0, None) for g in ALL_GROUPS}


def group_for_label(label: str) -> str:
    if label.startswith("historical:"):
        return HISTORICAL
    if label.startswith("options_paper."):
        return OPTIONS
    return GENERAL


def rest_in_cooldown(group: str = GENERAL) -> bool:
    return time.time() < _cooldowns[group][0]


def rest_cooldown_remaining(group: str = GENERAL) -> float:
    return max(0.0, _cooldowns[group][0] - time.time())


def trip_rest_cooldown(seconds: float = 30.0, reason: str = "rate_limit", group: Optional[str] = GENERAL) -> None:
    """Pause one group of calls; ``group=None`` pauses all of them."""
    with _lock:
        for g in ALL_GROUPS if group is None else (group,):
            _cooldowns[g] = (max(_cooldowns[g][0], time.time() + float(seconds)), reason)
    logger.warning("Angel REST cooldown (%s) %.0fs — %s", group or "all", seconds, reason)


def _looks_rate_limited(exc_or_msg: Any) -> bool:
    text = str(exc_or_msg or "").lower()
    return any(
        k in text
        for k in (
            "access rate",
            "rate limit",
            "too many",
            "exceeding access",
            "10054",
            "connection reset",
            "connection aborted",
            "timed out",
            "timeout",
        )
    )


def _looks_invalid_api_key(exc_or_msg: Any) -> bool:
    text = str(exc_or_msg or "").lower()
    return "invalid api key" in text or "ag8004" in text


def angel_rest_call(label: str, fn: Callable[[], T], *, bypass_cooldown: bool = False) -> T:
    """
    Serialize Angel REST calls with min spacing + cooldown on broker rejection.
    Raises RuntimeError if in cooldown (unless bypass_cooldown).
    """
    global _last_call_ts
    group = group_for_label(label)
    with _lock:
        now = time.time()
        if not bypass_cooldown and now < _cooldowns[group][0]:
            raise RuntimeError(
                f"Angel REST cooldown ({rest_cooldown_remaining(group):.0f}s left): {_cooldowns[group][1]}"
            )
        wait = float(_min_interval_sec) - (now - float(_last_call_ts))
        if wait > 0:
            time.sleep(wait)
        _last_call_ts = time.time()

    try:
        result = fn()
        # SmartAPI often returns AG8004 in the body without raising
        try:
            if isinstance(result, dict):
                blob = f"{result.get('message','')} {result.get('errorCode','')} {result.get('errorcode','')}"
                if _looks_invalid_api_key(blob):
                    trip_rest_cooldown(
                        300.0,
                        "AG8004 Invalid API Key — whitelist public IP on Trading app / verify ANGEL_API_KEY",
                        group=None,
                    )
        except Exception:
            pass
        return result
    except Exception as exc:
        if _looks_invalid_api_key(exc):
            trip_rest_cooldown(
                300.0,
                "AG8004 Invalid API Key — whitelist public IP on Trading app / verify ANGEL_API_KEY",
                group=None,
            )
        elif _looks_rate_limited(exc):
            text = str(exc).lower()
            table = _RATE_LIMIT_COOLDOWN_SEC if "rate" in text or "access" in text else _NETWORK_COOLDOWN_SEC
            trip_rest_cooldown(table[group], str(exc)[:120], group=group)
        raise
