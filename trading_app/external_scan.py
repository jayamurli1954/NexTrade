"""Run the vendored india-scanner and india-timemachine tools next to the dashboard.

Once per IST weekday a background thread:
  1. refreshes the NIFTY 500 universe (scan.py universe),
  2. runs the daily-setups scan (scan.py daily),
  3. after the opening-range cut (default 10:15) runs the breakout scan (scan.py orb),
  4. replays the top breakouts through the time machine (timemachine.py run) with a plan of
     entry = breakout price, stop = opening-range midpoint, target = 1R, flat by 15:20.

Everything is written to storage/external_scan/YYYY-MM-DD.json, which the dashboard serves at
/api/external_scan and shows on the Opportunities tab. Nothing here places an order: the tools
only fetch public market data (Yahoo, NSE archives) and the dashboard only pre-fills a ticket.

The tools run as subprocesses with ``python -I -X utf8`` so their imports cannot pick up anything
from the working folder and the rupee sign does not crash a cp1252 console.
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = ROOT / "third_party" / "india_day_trader"
SCAN_PY = VENDOR_DIR / "scan.py"
TIMEMACHINE_PY = VENDOR_DIR / "timemachine.py"
CONFIG_PATH = ROOT / "config" / "external_scan.json"
STORE_DIR = ROOT / "storage" / "external_scan"
WORK_DIR = STORE_DIR / "work"

IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "index": "nifty500",
    "run_daily_scan": True,
    "orb_at": "10:15",
    "or_minutes": 15,
    "max_replays_per_day": 15,
    "replays": 300,
    "until": "15:20",
    "latest_start": "15:00",
    "poll_seconds": 60,
    "timeouts": {"universe": 300, "daily": 1800, "orb": 1800, "replay": 300},
}

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_force = threading.Event()
_running = threading.Event()

Runner = Callable[[List[str], int], "subprocess.CompletedProcess[str]"]


# ----------------------------------------------------------------- config and storage

def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
        if isinstance(user, dict):
            timeouts = user.pop("timeouts", None)
            cfg.update(user)
            if isinstance(timeouts, dict):
                cfg["timeouts"].update(timeouts)
    except FileNotFoundError:
        pass
    except Exception as exc:  # a broken config must not stop the dashboard
        logger.warning("external_scan: could not read %s: %s", path, exc)
    return cfg


def now_ist() -> datetime:
    return datetime.now(IST)


def _hhmm_to_minutes(text: str) -> int:
    h, m = str(text).strip().split(":")
    return int(h) * 60 + int(m)


def result_path(day: str, store_dir: Path = STORE_DIR) -> Path:
    return store_dir / f"{day}.json"


def load_result(day: Optional[str] = None, store_dir: Path = STORE_DIR) -> Dict[str, Any]:
    day = day or now_ist().strftime("%Y-%m-%d")
    path = result_path(day, store_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        data = {"date": day, "status": "not_run", "stages": {}, "daily": [], "breakouts": []}
    except Exception as exc:
        data = {"date": day, "status": "error", "error": f"unreadable result file: {exc}",
                "stages": {}, "daily": [], "breakouts": []}
    data["running"] = _running.is_set()
    return data


def _save_result(data: Dict[str, Any], store_dir: Path = STORE_DIR) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    path = result_path(data["date"], store_dir)
    tmp = path.with_suffix(".tmp")
    data["updated_at"] = now_ist().isoformat(timespec="seconds")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


# ----------------------------------------------------------------- subprocess helpers

def _default_runner(cmd: List[str], timeout: int) -> "subprocess.CompletedProcess[str]":
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, cwd=str(WORK_DIR), env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, creationflags=flags)


def _tool_cmd(script: Path, args: List[str]) -> List[str]:
    return [sys.executable, "-I", "-X", "utf8", str(script)] + list(args)


def _parse_json(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        raise ValueError("no output")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            raise
        return json.loads(text[start:])


def _run_stage(runner: Runner, name: str, cmd: List[str], timeout: int,
               now: Optional[datetime] = None) -> Dict[str, Any]:
    started = time.monotonic()
    stage: Dict[str, Any] = {"started_at": (now or now_ist()).isoformat(timespec="seconds")}
    try:
        proc = runner(cmd, timeout)
        stage["rc"] = proc.returncode
        stage["ok"] = proc.returncode == 0
        stage["stdout"] = proc.stdout or ""
        if proc.returncode != 0:
            stage["error"] = ((proc.stderr or "").strip() or (proc.stdout or "").strip())[-800:]
    except subprocess.TimeoutExpired:
        stage.update(ok=False, error=f"{name} timed out after {timeout}s")
    except Exception as exc:
        stage.update(ok=False, error=f"{name} failed: {exc}")
    stage["seconds"] = round(time.monotonic() - started, 1)
    return stage


def _public(stage: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in stage.items() if k != "stdout"}


MAX_STAGE_ATTEMPTS = 3
STAGE_RETRY_SECONDS = 900


def _stage_due(stages: Dict[str, Any], name: str, now: datetime) -> bool:
    """Run a stage that never ran, or retry a failed one (3 tries, 15 minutes apart)."""
    st = stages.get(name)
    if not st:
        return True
    if st.get("ok"):
        return False
    if int(st.get("attempts", 1)) >= MAX_STAGE_ATTEMPTS:
        return False
    try:
        last = datetime.fromisoformat(st["started_at"])
    except Exception:
        return True
    return (now - last).total_seconds() >= STAGE_RETRY_SECONDS


def _record(stages: Dict[str, Any], name: str, st: Dict[str, Any]) -> None:
    prev = stages.get(name) or {}
    st["attempts"] = int(prev.get("attempts", 0)) + 1
    stages[name] = _public(st)


def _scan_json(st: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """scan.py --json exits 1 when nothing matched; that is a result, not a failure."""
    if st.get("rc") in (0, 1):
        try:
            parsed = _parse_json(st.get("stdout", ""))
        except Exception as exc:
            st.update(ok=False, error=st.get("error") or f"output unreadable: {exc}")
            return None
        if isinstance(parsed, dict) and "hits" in parsed:
            st["ok"] = True
            st.pop("error", None)
            return parsed
    return None


# ----------------------------------------------------------------- plan building

def _tick_size(price: float) -> float:
    """NSE equity tick by price band (same table as the vendored tools)."""
    if price < 250:
        return 0.01
    if price < 1000:
        return 0.05
    if price < 5000:
        return 0.10
    if price < 10000:
        return 0.50
    if price < 20000:
        return 1.00
    return 5.00


def _round_tick(price: float, mode: str) -> float:
    t = int(round(_tick_size(price) * 100))
    n = round(price * 100, 4) / t
    k = math.floor(n + 1e-9) if mode == "down" else math.ceil(n - 1e-9)
    return round(k * t / 100.0, 2)


def clock_24h(at: str) -> Optional[str]:
    """'9:35 AM' -> '09:35'; '13:05' stays '13:05'."""
    text = str(at or "").strip().upper()
    if not text:
        return None
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return None


def build_plan(hit: Dict[str, Any], qty_for: Callable[[float], int]) -> Optional[Dict[str, Any]]:
    """Long ORB plan: buy the breakout price, stop at the opening-range midpoint, target 1R."""
    try:
        entry = float(hit["price"])
        or_high = float(hit["or_high"])
        or_low = float(hit["or_low"])
    except (KeyError, TypeError, ValueError):
        return None
    entry_time = clock_24h(hit.get("at"))
    if not entry_time or entry <= 0 or or_high <= or_low:
        return None
    stop = _round_tick((or_high + or_low) / 2.0, "down")
    if stop >= entry:
        return None
    risk = entry - stop
    target = _round_tick(entry + risk, "up")
    return {
        "direction": "BUY",
        "entry": round(entry, 2),
        "stop": stop,
        "target": target,
        "risk_pct": round(risk / entry * 100.0, 2),
        "entry_time": entry_time,
        "qty": int(qty_for(entry)),
    }


def summarize_replay(report: Dict[str, Any]) -> Dict[str, Any]:
    mc = report.get("mc") or {}
    hist = report.get("history") or {}

    def pct(x: Any) -> Optional[float]:
        return None if x is None else round(float(x) * 100.0, 1)

    def num(x: Any, nd: int = 3) -> Optional[float]:
        return None if x is None else round(float(x), nd)

    return {
        "replay": {
            "p_target": pct(mc.get("p_target")),
            "p_stop": pct(mc.get("p_stop")),
            "p_neither": pct(mc.get("p_neither")),
            "p_green": pct(mc.get("p_green")),
            "avg_R_net": num(mc.get("avg_R_net")),
            "pool_sessions": mc.get("pool_sessions"),
            "charges_round_trip": num(mc.get("charges_round_trip"), 2),
        },
        "history": {
            "sessions": hist.get("sessions"),
            "triggered": hist.get("triggered"),
            "target": hist.get("target"),
            "stop": hist.get("stop"),
            "close": hist.get("close"),
            "avg_R_net": num(hist.get("avg_R_net")),
        },
        "verdict": report.get("verdict"),
        "verdict_notes": report.get("verdict_notes") or [],
        "warnings": report.get("warnings") or [],
    }


# ----------------------------------------------------------------- one day's work

def _default_qty_for(price: float) -> int:
    from trading_app.paper_capital_policy import qty_for_scrip_allocation
    return qty_for_scrip_allocation(price)


def _default_checker(symbol: str, day: str, plan: Dict[str, Any], day_low: float) -> Dict[str, Any]:
    from trading_app import breakout_checks

    result = breakout_checks.check_plan(symbol, day, plan, day_low)
    time.sleep(0.3)  # be polite to Yahoo
    return result


def run_day(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[datetime] = None,
    runner: Runner = _default_runner,
    qty_for: Callable[[float], int] = _default_qty_for,
    store_dir: Path = STORE_DIR,
    force_orb: bool = False,
    checker: Callable[[str, str, Dict[str, Any], float], Dict[str, Any]] = _default_checker,
) -> Dict[str, Any]:
    """Run whatever is due today and has not run yet; returns the saved result."""
    cfg = cfg or load_config()
    now = now or now_ist()
    day = now.strftime("%Y-%m-%d")
    data = load_result(day, store_dir)
    data.pop("running", None)
    if data.get("status") in ("not_run", "error") and not data.get("stages"):
        data = {"date": day, "status": "running", "stages": {}, "daily": [], "breakouts": []}
    data["status"] = "running"
    data["config"] = {k: cfg[k] for k in ("index", "orb_at", "or_minutes", "until", "max_replays_per_day")}
    stages = data.setdefault("stages", {})
    if force_orb:
        # "Run now": redo the breakout scan and its replays with the latest bars.
        for name in ("orb", "checks", "replays"):
            stages.pop(name, None)
        data["breakouts"] = []
    timeouts = cfg.get("timeouts", {})
    universe = "trader-in/universe.txt"

    def save() -> None:
        _save_result(data, store_dir)

    # 1. universe
    if not stages.get("universe", {}).get("ok"):
        if not _stage_due(stages, "universe", now):
            data["status"] = "error"
            save()
            return data
        st = _run_stage(runner, "universe",
                        _tool_cmd(SCAN_PY, ["universe", "--index", str(cfg["index"]), "--out", universe]),
                        int(timeouts.get("universe", 300)), now)
        _record(stages, "universe", st)
        save()
        if not st["ok"]:
            data["status"] = "error"
            data["error"] = st.get("error")
            save()
            return data

    # 2. daily setups (pre-market list)
    if cfg.get("run_daily_scan", True) and _stage_due(stages, "daily", now):
        out = f"trader-in/daily-{day}.json"
        st = _run_stage(runner, "daily",
                        _tool_cmd(SCAN_PY, ["daily", "--universe", universe, "--out", out, "--json",
                                            "--quiet"]),
                        int(timeouts.get("daily", 1800)), now)
        parsed = _scan_json(st)
        if parsed is not None:
            data["daily"] = list(parsed.get("hits") or [])
            data["daily_as_of"] = parsed.get("as_of")
        _record(stages, "daily", st)
        save()

    # 3. opening-range breakouts, once the cut time has passed
    orb_at = str(cfg.get("orb_at", "10:15"))
    minutes_now = now.hour * 60 + now.minute
    orb_due = force_orb or minutes_now >= _hhmm_to_minutes(orb_at) + 1
    if orb_due and _stage_due(stages, "orb", now):
        out = f"trader-in/orb-{day}.json"
        st = _run_stage(runner, "orb",
                        _tool_cmd(SCAN_PY, ["orb", "--universe", universe, "--at", orb_at,
                                            "--or-minutes", str(cfg.get("or_minutes", 15)),
                                            "--out", out, "--json", "--quiet"]),
                        int(timeouts.get("orb", 1800)), now)
        parsed = _scan_json(st)
        if parsed is not None:
            hits = list(parsed.get("hits") or [])
            data["orb_as_of"] = parsed.get("as_of")
            data["orb_scanned"] = parsed.get("scanned")
            data["breakouts"] = [{"symbol": h.get("symbol"), "hit": h,
                                  "plan": build_plan(h, qty_for)} for h in hits]
        _record(stages, "orb", st)
        save()

    # 4. trend / range / zone checks from daily bars (trading_app.breakout_checks)
    if stages.get("orb", {}).get("ok") and not stages.get("checks", {}).get("ok"):
        n_ok = 0
        for b in data.get("breakouts", []):
            if not b.get("plan") or "checks" in b:
                continue
            try:
                b["checks"] = checker(b["symbol"], day, b["plan"], float(b["hit"].get("or_low")))
                n_ok += 0 if b["checks"].get("error") else 1
            except Exception as exc:
                b["checks"] = {"error": str(exc)[:200]}
        stages["checks"] = {"ok": True, "done": n_ok}
        save()

    # 5. replay the strongest breakouts through the time machine. The checks are shown, not used
    #    for ranking: research/orb_3r_filter (10,187 NIFTY 500 breakouts) found they did not help.
    if stages.get("orb", {}).get("ok"):
        limit = int(cfg.get("max_replays_per_day", 15))
        candidates = [b for b in data.get("breakouts", []) if b.get("plan")]
        candidates.sort(key=lambda b: -(float(b["hit"].get("pct_over") or 0)))
        done = 0
        for b in candidates[:limit]:
            if "replay" in b or "replay_error" in b:
                done += 1
                continue
            p = b["plan"]
            args = ["run", "--symbol", b["symbol"], "--date", day,
                    "--entry", f"{p['entry']}", "--stop", f"{p['stop']}", "--target", f"{p['target']}",
                    "--entry-time", p["entry_time"], "--until", str(cfg.get("until", "15:20")),
                    "--qty", str(p["qty"]), "--replays", str(cfg.get("replays", 300)),
                    "--seed", "19", "--json"]
            st = _run_stage(runner, "replay", _tool_cmd(TIMEMACHINE_PY, args),
                            int(timeouts.get("replay", 300)), now)
            if st["ok"]:
                try:
                    b.update(summarize_replay(_parse_json(st["stdout"])))
                except Exception as exc:
                    b["replay_error"] = f"output unreadable: {exc}"
            else:
                b["replay_error"] = st.get("error") or "failed"
            done += 1
            stages["replays"] = {"ok": True, "done": done, "of": min(limit, len(candidates))}
            save()
        stages["replays"] = {"ok": True, "done": done, "of": min(limit, len(candidates))}
        data["status"] = "done"
    elif not orb_due:
        data["status"] = "waiting_for_orb"
    else:
        tries = int(stages.get("orb", {}).get("attempts", 0))
        data["status"] = "error" if tries >= MAX_STAGE_ATTEMPTS else "retrying"
        data["error"] = stages.get("orb", {}).get("error")
    save()
    return data


# ----------------------------------------------------------------- background loop

def _should_work(now: datetime, data: Dict[str, Any]) -> bool:
    """Weekdays from 08:00; stop once the day is done or has failed for good."""
    if now.weekday() >= 5 or now.hour < 8:
        return False
    return data.get("status") not in ("done", "error")


def _loop() -> None:
    while not _stop.is_set():
        cfg = load_config()
        forced = _force.is_set()
        if cfg.get("enabled", True) or forced:
            now = now_ist()
            if forced or _should_work(now, load_result(now.strftime("%Y-%m-%d"))):
                _force.clear()
                _running.set()
                try:
                    run_day(cfg, now=now, force_orb=forced)
                except Exception:
                    logger.exception("external_scan: run failed")
                finally:
                    _running.clear()
        _stop.wait(1 if _force.is_set() else max(15, int(cfg.get("poll_seconds", 60))))


def start_external_scan() -> bool:
    """Start the background thread once; safe to call more than once."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        if not SCAN_PY.exists() or not TIMEMACHINE_PY.exists():
            logger.warning("external_scan: vendored tools missing under %s", VENDOR_DIR)
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="external-scan", daemon=True)
        _thread.start()
        logger.info("external_scan: started (india-scanner + india-timemachine)")
        return True


def request_run() -> Dict[str, Any]:
    """Ask the loop to run now (the orb stage runs even before its cut time)."""
    if _running.is_set():
        return {"ok": False, "message": "A scan is already running."}
    _force.set()
    if _thread is None or not _thread.is_alive():
        start_external_scan()
    return {"ok": True, "message": "Scan requested; results appear as each stage finishes."}
