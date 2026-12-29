"""
In-dashboard controller for the options paper lane (OPT-PAPER). Paper only — never places orders.

Runs the same strategies as ``runner.py`` in a background thread inside the dashboard process, reusing
the dashboard's Angel connection (no second login). Shares the single-owner lock with the scheduled
task, so only one of them runs the lane on a given day.
"""

from __future__ import annotations

import csv
import json
import logging
import threading
import time
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from trading_app.options_paper.ledger import DEFAULT_DIR, unresolved_states
from trading_app.options_paper.lock import LaneLock

log = logging.getLogger("options_paper.service")

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "options_paper.json"
EDITABLE_KEYS = {"enabled"}  # the dashboard only toggles strategies on/off; edit JSON for parameters
AUTO_START_AT = dtime(9, 0)      # dashboard starts the lane itself from this time on weekdays...
AUTO_START_UNTIL = dtime(14, 30)  # ...until this time (later starts would skip every strategy anyway)


class OptionsPaperService:
    def __init__(self, config_path: Path = CONFIG_PATH, log_dir: Path = DEFAULT_DIR,
                 connect: Optional[Callable] = None, quote_source_factory: Optional[Callable] = None,
                 lock_path: Optional[Path] = None):
        self.config_path = Path(config_path)
        self.log_dir = Path(log_dir)
        self._connect = connect                  # -> (smart_api, chain); default uses dashboard connection
        self._qs_factory = quote_source_factory  # smart_api -> QuoteSource
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = LaneLock("dashboard", path=lock_path or self.log_dir / "runner.lock")
        self._strategies: List[Any] = []
        self._last_quotes: Dict[str, Any] = {}
        self._error: Optional[str] = None
        self._started_at: Optional[str] = None
        self._mx = threading.Lock()
        self._started_day: Optional[date] = None   # set by any successful start; auto-start never repeats a day
        self._retry_after: Optional[float] = None
        self._auto_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------ config
    def load_config(self) -> Dict[str, Any]:
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    @property
    def report_dir(self):
        from trading_app.options_paper.report import REPORT_DIR
        return REPORT_DIR if self.log_dir.resolve() == DEFAULT_DIR.resolve() else self.log_dir / "reports"

    def auto_start_enabled(self) -> bool:
        try:
            return bool(self.load_config().get("auto_start", False))
        except (OSError, ValueError):
            return False

    def set_auto_start(self, on: bool) -> Dict[str, Any]:
        cfg = self.load_config()
        cfg["auto_start"] = bool(on)
        self._save_config(cfg)
        return cfg

    def _save_config(self, cfg: Dict[str, Any]) -> None:
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    def set_enabled(self, name: str, enabled: bool) -> Dict[str, Any]:
        cfg = self.load_config()
        hit = False
        for s in cfg.get("strategies", []):
            if s.get("name") == name:
                s["enabled"] = bool(enabled)
                hit = True
        if not hit:
            raise KeyError(f"No strategy named {name!r}")
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)
        return cfg

    # ------------------------------------------------------------------ control
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> Dict[str, Any]:
        with self._mx:
            if self.running:
                return {"success": False, "message": "Already running in this dashboard."}
            if date.today().weekday() >= 5:
                return {"success": False, "message": "Weekend — markets closed."}
            if not self._lock.acquire():
                return {"success": False,
                        "message": f"Options paper lane is already running elsewhere ({self._lock.current()}). "
                                   "Wait for it to finish or stop it there."}
            self._stop.clear()
            self._error = None
            self._started_at = datetime.now().isoformat(timespec="seconds")
            self._started_day = date.today()
            self._retry_after = None
            self._thread = threading.Thread(target=self._run, name="options-paper-lane", daemon=True)
            self._thread.start()
            return {"success": True, "message": "Options paper lane started (paper only, no orders)."}

    # ------------------------------------------------------------------ auto-start
    def auto_start_tick(self, now: datetime) -> Optional[Dict[str, Any]]:
        """One check of the daily auto-start rule; returns start() result if it fired."""
        if not self.auto_start_enabled() or now.weekday() >= 5:
            return None
        if not (AUTO_START_AT <= now.time() < AUTO_START_UNTIL):
            return None
        if self.running or self._started_day == now.date() or self._lock.current() is not None:
            return None  # already ran / user stopped it today / another owner holds the lane
        if self._retry_after is not None and time.monotonic() < self._retry_after:
            return None
        res = self.start()
        log.info("Options paper auto-start: %s", res.get("message"))
        return res

    def start_auto_scheduler(self, check_every: float = 30.0, clock=datetime.now, sleep=time.sleep) -> None:
        """Background thread: the dashboard starts the lane itself each weekday morning (one Angel login)."""
        if self._auto_thread is not None and self._auto_thread.is_alive():
            return

        def loop():
            while True:
                try:
                    self.auto_start_tick(clock())
                except Exception:
                    log.exception("Options paper auto-start check failed")
                sleep(check_every)

        self._auto_thread = threading.Thread(target=loop, name="options-paper-autostart", daemon=True)
        self._auto_thread.start()

    def stop(self) -> Dict[str, Any]:
        if not self.running:
            return {"success": False, "message": "Not running."}
        self._stop.set()
        return {"success": True, "message": "Stopping — open paper legs will be squared off at current quotes."}

    def _default_connect(self):
        from ui_new.connection_manager import get_connection_manager
        from trading_app.options_paper.instruments import OptionChainIndex

        cm = get_connection_manager()
        if not cm.is_connected or not cm.smart_api:
            if not cm.connect_broker():
                raise RuntimeError(f"Angel login failed: {getattr(cm, 'last_connection_error', None)}")
        cm.ensure_tokens_loaded()
        return cm.smart_api, OptionChainIndex.from_token_map(cm.token_map)

    def _run(self) -> None:
        from trading_app.options_paper.quotes import AngelQuoteSource
        from trading_app.options_paper.safety import SafetyPolicy, SafetySupervisor
        from trading_app.options_paper.runner import (attach_daily_log, build_model_pricer, build_strategies,
                                                      run_strategies)

        supervisor = None
        connected = False
        try:
            cfg = self.load_config()
            specs = cfg.get("strategies", [])
            poll = float(cfg.get("poll_seconds", 5.0))
            today = date.today()
            smart_api, chain = (self._connect or self._default_connect)()
            connected = True
            if self._connect is None or "safety" in cfg:
                policy = SafetyPolicy.from_config(cfg.get("safety"))
                supervisor = SafetySupervisor(self.log_dir, today, policy)
                supervisor.start(external=self._connect is None)
            attach_daily_log(today, self.log_dir)
            strategies = build_strategies(specs, chain, today, build_model_pricer(), log_dir=self.log_dir)
            with self._mx:
                self._strategies = strategies
                self._last_quotes = {}
            if not strategies:
                self._error = "No enabled strategies could be loaded (check config / scrip master)."
                return
            qs = (self._qs_factory or AngelQuoteSource)(smart_api)

            def on_cycle(quotes):
                self._lock.heartbeat()
                with self._mx:
                    self._last_quotes = dict(quotes or {})

            fallback = None
            if self._connect is None:
                from ui_new.connection_manager import get_connection_manager
                from trading_app.options_paper.quotes import WebSocketQuoteSource
                fallback = WebSocketQuoteSource(get_connection_manager())
            run_strategies(strategies, qs, today, poll, sleep=time.sleep if supervisor else lambda sec: self._stop.wait(sec),
                           should_stop=self._stop.is_set, on_cycle=on_cycle, safety=supervisor,
                           fallback=fallback, external_watchdog=self._connect is None)
        except Exception as exc:  # surface in the UI rather than killing the dashboard
            log.exception("Options paper lane failed")
            self._error = str(exc)
            if not connected and not self._stop.is_set():
                # Pre-startup connection/DNS failure: allow auto-start to retry after a cooldown
                # rather than locking out the entire trading day.
                with self._mx:
                    self._started_day = None
                    self._retry_after = time.monotonic() + 60.0
            if supervisor is not None:
                supervisor.trip("paper_startup_or_runner_failed", f"Paper lane failed: {type(exc).__name__}")
        finally:
            if supervisor is not None and supervisor.state.get("active"):
                supervisor.finish()
            self._lock.release()
            try:  # end-of-run Excel report, like the equity daily log
                from trading_app.options_paper.report import write_excel

                write_excel(self.log_dir, out_dir=self.report_dir)
            except Exception:
                log.exception("Options paper Excel report failed")

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        import os
        from trading_app.options_paper.safety import read_safety, alert_path
        from trading_app.options_paper.margin import load_margin_estimates
        with self._mx:
            strategies = list(self._strategies)
            quotes = dict(self._last_quotes)
        cfg = {}
        try:
            cfg = self.load_config()
        except (OSError, ValueError) as exc:
            self._error = self._error or f"config: {exc}"
        other_owner = None
        if not self.running:
            cur = self._lock.current()
            if cur:
                other_owner = cur
        # If the lane is owned by the scheduled/CLI runner, show its persisted state
        # instead of any stale in-memory snapshot from an earlier dashboard run.
        if other_owner:
            live = self._external_live_status(cfg)
        else:
            live = [self._strategy_status(s, quotes) for s in strategies]
        specs = {s.get("name"): s for s in cfg.get("strategies", [])}
        current = {(s["name"], s["entry_date"]) for s in live}
        for name, entry, path, state in unresolved_states(self.log_dir, date.today()):
            if (name, entry) in current:
                continue
            expiry = state.get("expiry")
            overnight = specs.get(name, {}).get("type") == "positional_straddle"
            expired = expiry < date.today().isoformat()
            pending = bool((state.get("extra") or {}).get("pending_exit")) or (not overnight and entry < date.today().isoformat())
            mismatch = bool((state.get("extra") or {}).get("reconciliation_required"))
            label = "RECONCILIATION_REQUIRED" if expired or mismatch else "EXIT_PENDING" if pending else "OVERNIGHT_OPEN" if overnight else "OPEN"
            live.append({"name": name, "phase": "OPEN", "display_phase": label,
                         "entry_date": entry, "expiry": expiry, "reason": "awaiting verified settlement" if expired else "",
                         "atm": state.get("atm"), "mtm": None,
                         "legs": [{"symbol": leg["symbol"], "side": "SHORT" if leg["side"] < 0 else "LONG",
                                   "entry": leg["entry"], "stop": leg.get("stop"), "exit": leg.get("exit"),
                                   "why": leg.get("exit_reason"), "ltp": None, "pnl_points": None}
                                  for leg in state.get("legs", [])]})
        alerts = []
        try:
            alerts = [json.loads(line) for line in alert_path(self.log_dir, date.today()).read_text(encoding="utf-8").splitlines()[-20:]]
        except (OSError, ValueError):
            pass
        return {
            "running": self.running,
            "started_at": self._started_at,
            "error": self._error,
            "running_elsewhere": other_owner,
            "mode": "PAPER_NO_ORDERS",
            "profile": self.config_path.stem,
            "safety": read_safety(self.log_dir, date.today()),
            "safety_alerts": alerts,
            "mobile_alerts_configured": bool(os.environ.get("NEXTRADE_OPTIONS_ALERT_WEBHOOK", "").startswith("https://")),
            "margin_estimates": load_margin_estimates(self.log_dir / "margin_estimates.json"),
            "auto_start": bool(cfg.get("auto_start", False)),
            "auto_start_window": f"{AUTO_START_AT:%H:%M}-{AUTO_START_UNTIL:%H:%M} weekdays",
            "config": [{k: s.get(k) for k in ("name", "type", "enabled", "symbol", "entry", "exit", "sl_pct",
                                               "expiry_day_only", "max_dte", "target_premium", "hedge_premium", "wings", "keep_wings")}
                       for s in cfg.get("strategies", [])],
            "strategies": live,
            "today_events": self.today_events(limit=60),
            "summary": self.summary_rows(limit=30),
        }

    def _external_live_status(self, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Persisted today state of the lane when another process owns it (scheduled/CLI runner)."""
        today = date.today()
        specs = {s.get("name"): s for s in cfg.get("strategies", [])}
        rows: Dict[str, Dict[str, Any]] = {}
        for path in sorted(self.log_dir.glob(f"{today.isoformat()}_*_state.json")):
            name = path.name[11:-len("_state.json")]
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows[name] = self._snapshot_status(name, state, specs.get(name, {}))
        for name, spec in specs.items():
            if not name or not spec.get("enabled", True) or name in rows:
                continue
            event = self._latest_event(today, name)
            if event is None:
                continue
            kind = event.get("kind")
            if kind == "start":
                phase, reason = "WAIT_ENTRY", ""
            elif kind == "skipped":
                phase, reason = "SKIPPED", event.get("reason", "")
            else:
                continue
            rows[name] = {"name": name, "phase": phase, "display_phase": phase, "entry_date": today.isoformat(),
                          "expiry": spec.get("expiry"), "reason": reason, "atm": None, "mtm": None, "legs": []}
        order = [s.get("name") for s in cfg.get("strategies", [])]
        return sorted(rows.values(), key=lambda r: order.index(r["name"]) if r["name"] in order else len(order))

    def _latest_event(self, today: date, name: str) -> Optional[Dict[str, Any]]:
        path = self.log_dir / f"{today.isoformat()}_{name}_events.jsonl"
        last = None
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("ts", "").startswith(today.isoformat()):
                    last = rec
        except OSError:
            return None
        return last

    @staticmethod
    def _snapshot_status(name: str, state: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, Any]:
        phase = state.get("phase") or "WAIT_ENTRY"
        extra = state.get("extra") or {}
        expiry = state.get("expiry") or ""
        entry = extra.get("entry_date") or state.get("entry_date") or ""
        label = phase
        if extra.get("reconciliation_required"):
            label = "RECONCILIATION_REQUIRED"
        elif phase == "OPEN":
            if expiry and expiry < date.today().isoformat():
                label = "RECONCILIATION_REQUIRED"
            elif extra.get("pending_exit") or (spec.get("type") != "positional_straddle" and entry and entry < date.today().isoformat()):
                label = "EXIT_PENDING"
            elif spec.get("type") == "positional_straddle" and ((entry and entry < date.today().isoformat()) or expiry > date.today().isoformat()):
                label = "OVERNIGHT_OPEN"
        elif phase == "DONE":
            label = "CLOSED"
        return {"name": name, "phase": phase, "display_phase": label, "entry_date": entry,
                "expiry": expiry, "reason": extra.get("pending_exit", state.get("exit_reason")),
                "atm": state.get("atm"), "mtm": None,
                "legs": [{"symbol": leg["symbol"], "side": "SHORT" if leg["side"] < 0 else "LONG",
                          "entry": leg["entry"], "stop": leg.get("stop"), "exit": leg.get("exit"),
                          "why": leg.get("exit_reason"), "ltp": None, "pnl_points": None}
                         for leg in state.get("legs", [])]}

    @staticmethod
    def _strategy_status(s, quotes) -> Dict[str, Any]:
        legs = []
        for lg in s.s.legs:
            q = quotes.get(lg.token)
            mark = lg.exit if not lg.open else (q.ltp if q else None)
            legs.append({"symbol": lg.symbol, "side": "SHORT" if lg.side < 0 else "LONG", "entry": lg.entry,
                         "stop": lg.stop, "ltp": q.ltp if q else None, "exit": lg.exit, "why": lg.exit_reason,
                         "pnl_points": None if mark is None or not lg.entry else round((mark - lg.entry) * lg.side, 2)})
        mtm = None
        try:
            mtm = s._mtm(quotes) if s.s.legs else None
        except Exception:
            pass
        label = s.s.phase
        if s.s.extra.get("reconciliation_required"):
            label = "RECONCILIATION_REQUIRED"
        elif s.s.phase == "OPEN":
            if s.s.expiry < date.today().isoformat():
                label = "RECONCILIATION_REQUIRED"
            elif s.exit_pending or (s.strategy_id != "positional_straddle" and s.entry_date < date.today().isoformat()):
                label = "EXIT_PENDING"
            elif s.strategy_id == "positional_straddle" and (s.entry_date < date.today().isoformat() or s.s.expiry > date.today().isoformat()):
                label = "OVERNIGHT_OPEN"
        elif label == "DONE":
            label = "CLOSED"
        return {"name": s.name, "phase": s.s.phase, "display_phase": label, "entry_date": s.entry_date,
                "reason": s.s.extra.get("pending_exit", s.s.exit_reason), "expiry": s.s.expiry,
                "atm": s.s.atm, "mtm": None if mtm is None else round(mtm, 2), "legs": legs}

    def today_events(self, limit: int = 60) -> List[Dict[str, Any]]:
        out = []
        today = date.today().isoformat()
        for path in sorted(self.log_dir.glob("*_events.jsonl")):
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        event = json.loads(line)
                        if event.get("ts", "").startswith(today):
                            out.append(event)
                    except ValueError:
                        continue
            except OSError:
                continue
        out.sort(key=lambda e: e.get("ts", ""))
        return out[-limit:]

    def summary_rows(self, limit: int = 30) -> List[Dict[str, Any]]:
        path = self.log_dir / "summary.csv"
        if not path.exists():
            return []
        with path.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return rows[-limit:][::-1]


_SERVICE: Optional[OptionsPaperService] = None


def get_service() -> OptionsPaperService:
    global _SERVICE
    if _SERVICE is None:
        import os
        selected = Path(os.environ.get("NEXTRADE_OPTIONS_CONFIG", str(CONFIG_PATH)))
        if not selected.is_absolute():
            selected = ROOT / selected
        config = json.loads(selected.read_text(encoding="utf-8"))
        log_dir = Path(config.get("log_dir", DEFAULT_DIR))
        if not log_dir.is_absolute():
            log_dir = ROOT / log_dir
        _SERVICE = OptionsPaperService(config_path=selected, log_dir=log_dir, lock_path=DEFAULT_DIR / "runner.lock")
    return _SERVICE


_HTML_PATH = Path(__file__).with_name("options_paper.html")


def render_options_html() -> str:
    return _HTML_PATH.read_text(encoding="utf-8")
