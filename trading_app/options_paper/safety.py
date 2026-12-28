"""Paper-lane safety policy and independent heartbeat watchdog.

The watchdog signals emergency exits; the lane remains the only writer of paper fills.
There are no broker order calls in this module.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import queue
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger("options_paper.safety")


@dataclass(frozen=True)
class SafetyPolicy:
    quote_max_age_seconds: float = 20
    clock_skew_seconds: float = 5
    outage_seconds: float = 45
    fetch_timeout_seconds: float = 15
    heartbeat_timeout_seconds: float = 60
    max_daily_loss_rupees: float = 5000
    stop_limit_buffer_pct: float = 2
    emergency_cutoff: str = "15:20"
    require_defined_risk: bool = False

    @classmethod
    def from_config(cls, config):
        policy = cls(**(config or {}))
        for name, value in vars(policy).items():
            if name == "emergency_cutoff":
                datetime.strptime(value, "%H:%M")
            elif name == "require_defined_risk":
                if not isinstance(value, bool):
                    raise ValueError("require_defined_risk must be boolean")
            elif not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"Invalid options safety setting {name}")
        return policy


def has_protective_wings(legs):
    shorts = [leg for leg in legs if leg.side < 0]
    return bool(shorts) and all(any(wing.side > 0 and wing.opt == short.opt and
                                    (wing.strike > short.strike if short.opt == "CE" else wing.strike < short.strike)
                                    for wing in legs) for short in shorts)


def audit_position_fills(strategy):
    """Reconcile persisted paper exposure with its simulated execution journal.

    Positional strategies carry the original entry date across daily state files.
    A discrepancy blocks execution until reviewed; guessing an exit quantity can duplicate fills.
    """
    if strategy.s.phase not in ("OPEN", "READY", "DONE") or not strategy.s.legs:
        return []
    totals = {}
    first = strategy.entry_date
    last = strategy.ledger.day.isoformat()
    for path in strategy.ledger.root.glob(f"*_{strategy.name}_events.jsonl"):
        if not first <= path.name[:10] <= last:
            continue
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except ValueError:
                    return ["Invalid fill journal JSON"]
                if event.get("kind") == "fill":
                    counts = totals.setdefault(event["symbol"], [0, 0])
                    counts[0 if event.get("reason") == "entry" else 1] += int(event["qty"])
    issues = []
    for leg in strategy.s.legs:
        actual = totals.pop(leg.symbol, [0, 0])
        expected = [0 if strategy.s.phase == "READY" else strategy.p.qty,
                    strategy.p.qty if leg.exit is not None else leg.exit_filled_qty]
        if actual != expected:
            issues.append(f"{leg.symbol}: journal {actual}, state {expected}")
    if totals:
        issues.append(f"Unexpected journal contracts: {', '.join(totals)}")
    return issues


def safety_path(root, day):
    return Path(root) / f"{day.isoformat()}_safety.json"


def read_safety(root, day):
    try:
        return json.loads(safety_path(root, day).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def alert_path(root, day):
    return Path(root) / f"{day.isoformat()}_safety_alerts.jsonl"


def emit_alert(root, day, reason, detail, notify=None, asynchronous=False):
    record = {"ts": datetime.now().isoformat(timespec="seconds"), "reason": reason,
              "detail": detail, "mode": "PAPER_NO_ORDERS"}
    with alert_path(root, day).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    log.warning("Options paper safety: %s — %s", reason, detail)
    if notify:
        def dispatch():
            try:
                notify(record)
            except Exception:
                log.warning("Options safety notification delivery failed")
        if asynchronous:
            threading.Thread(target=dispatch, name="options-paper-alert", daemon=True).start()
        else:
            dispatch()


def configured_notification(record):
    """Optional mobile/push webhook explicitly configured by the operator."""
    url = os.environ.get("NEXTRADE_OPTIONS_ALERT_WEBHOOK")
    if not url:
        return
    import urllib.request
    if not url.startswith("https://"):
        raise ValueError("Options alert webhook must use HTTPS")
    req = urllib.request.Request(url, json.dumps(record).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5):
        pass


class SafetySupervisor:
    def __init__(self, root, day, policy, *, notify=configured_notification,
                 clock=datetime.now, monotonic=time.monotonic):
        self.root, self.day, self.policy = Path(root), day, policy
        self.root.mkdir(parents=True, exist_ok=True)
        self.clock, self.monotonic, self.notify = clock, monotonic, notify
        self.mx = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.last_loop = self.monotonic()
        self.bad_since = None
        self.pending_fetch = None
        self.state = read_safety(root, day)
        interrupted = bool(self.state.get("active"))
        self.state.update(active=True, heartbeat=self.clock().isoformat(), mode="PAPER_NO_ORDERS",
                          max_daily_loss_rupees=policy.max_daily_loss_rupees)
        self.state.setdefault("trip_reason", None)
        self.state.setdefault("data_status", "WAITING")
        self._save()
        if interrupted:
            self.trip("prior_session_interrupted", "Previous paper session ended without a clean shutdown; reconcile and exit exposure.")

    def _save(self, attempts: int = 5, delay: float = 0.05):
        path = safety_path(self.root, self.day)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
            for attempt in range(attempts):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    # Windows: another reader (dashboard/watchdog) briefly holds the target open.
                    if attempt == attempts - 1:
                        break
                    time.sleep(delay * (attempt + 1))
            log.warning("Could not persist %s after %d attempts; keeping state in memory", path.name, attempts)
        except OSError:
            log.exception("Could not write safety state %s", path.name)

    def trip(self, reason, detail):
        with self.mx:
            if self.state.get("trip_reason"):
                return
            self.state.update(trip_reason=reason, trip_time=self.clock().isoformat(), detail=detail)
            self._save()
        emit_alert(self.root, self.day, reason, detail, self.notify, asynchronous=True)

    @property
    def tripped(self):
        return bool(self.state.get("trip_reason"))

    def beat(self):
        signal = read_external_trip(self.root, self.day)
        if signal:
            self.trip(signal["reason"], signal["detail"])
        with self.mx:
            self.last_loop = self.monotonic()
            self.state["heartbeat"] = self.clock().isoformat()
            self._save()

    def watchdog_check(self):
        if self.monotonic() - self.last_loop >= self.policy.heartbeat_timeout_seconds:
            self.trip("runner_stalled", "Strategy loop stopped reporting. Block new entries and square off on recovery.")

    def start(self, external=False):
        if self.thread is not None:
            return
        def watch():
            while not self.stop.wait(1):
                self.watchdog_check()
        self.thread = threading.Thread(target=watch, name="options-paper-risk-watchdog", daemon=True)
        self.thread.start()
        if external:
            import subprocess
            import sys
            try:
                subprocess.Popen([sys.executable, "-m", "trading_app.options_paper.watchdog", str(self.root),
                                  self.day.isoformat(), str(self.policy.heartbeat_timeout_seconds)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError:
                self.trip("watchdog_start_failed", "Independent process watchdog could not be started.")

    def finish(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=1)
        with self.mx:
            self.state["active"] = False
            self._save()

    def fresh(self, quotes, now):
        def usable(q):
            if q.feed_time is None or q.feed_time.date() != now.date() or q.ltp <= 0:
                return False
            age = (now - q.feed_time).total_seconds()
            # Exchange timestamps can run a few seconds ahead of the local clock;
            # tolerate bounded skew but reject genuinely stale or far-future timestamps.
            return -self.policy.clock_skew_seconds <= age <= self.policy.quote_max_age_seconds
        return {token: q for token, q in quotes.items() if usable(q)}

    def bounded_fetch(self, source, nse, nfo):
        """One in-flight REST request; a stuck request cannot stall the risk loop or spawn retries."""
        if self.pending_fetch is None:
            response = queue.Queue(maxsize=1)
            def worker():
                try:
                    response.put((source.fetch(nse, nfo), None))
                except Exception as exc:
                    response.put(({}, exc))
            self.pending_fetch = response
            threading.Thread(target=worker, name="options-paper-quote-fetch", daemon=True).start()
        try:
            quotes, error = self.pending_fetch.get(timeout=self.policy.fetch_timeout_seconds)
        except queue.Empty:
            return {}, TimeoutError("paper quote request timed out")
        self.pending_fetch = None
        return quotes, error

    def observe(self, strategies, quotes, now, required, error=None):
        missing = set(required) - set(quotes)
        open_tokens = {leg.token for s in strategies if s.s.phase == "OPEN" for leg in s.s.legs if leg.open}
        # Any gap pauses new entries. Only an open leg with no fresh price from REST or
        # WebSocket runs the emergency clock: a missing index, or a REST refusal covered by
        # WebSocket prices, leaves every stop still being watched.
        unpriced = open_tokens - set(quotes)
        degraded = bool(error or missing or unpriced)
        alert_degraded = False
        with self.mx:
            self.state["data_status"] = "DEGRADED" if degraded else "FRESH"
            self.state["missing_tokens"] = sorted(missing | unpriced)
            if unpriced and self.bad_since is None:
                self.bad_since = now
                alert_degraded = True
            elif not unpriced:
                self.bad_since = None
            self._save()
        if alert_degraded:
            emit_alert(self.root, self.day, "data_degraded", "An open position has a missing or interrupted quote feed.", self.notify, asynchronous=True)
        if self.bad_since is not None and (now - self.bad_since).total_seconds() >= self.policy.outage_seconds:
            self.trip("quote_outage", "An open leg had no fresh price beyond the configured outage limit.")
        return not degraded and not self.tripped

    def daily_pnl(self, strategies, quotes):
        today = self.day.isoformat()
        realised = {}
        summary = self.root / "summary.csv"
        if summary.exists():
            with summary.open(encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    # Attribute realised P&L to the day the position belongs to (the "date"
                    # column), not the day a stale/missed position happened to be settled.
                    # Old recovered exits booked today must not consume today's loss budget.
                    if row.get("date") == today:
                        realised[(row["date"], row["strategy"])] = float(row["net_pnl"])
        realised_pnl = sum(realised.values())
        open_pnl = [s._mtm(quotes) for s in strategies if s.s.phase == "OPEN"]
        complete = all(value is not None for value in open_pnl)
        known_pnl = realised_pnl + sum(value for value in open_pnl if value is not None)
        with self.mx:
            self.state["marked_pnl"] = round(known_pnl, 2)
            self.state["pnl_complete"] = complete
            self._save()
        # Trip only on fully-observed P&L. Missing quotes make open P&L incomplete; the
        # quote-outage trip in observe() covers that case without a phantom loss breach.
        if realised_pnl <= -self.policy.max_daily_loss_rupees or (
                complete and known_pnl <= -self.policy.max_daily_loss_rupees):
            self.trip("daily_loss_limit", f"Marked paper P&L reached {known_pnl:.2f} INR.")
        return known_pnl


def external_watchdog_check(root, day, timeout, now=None, notify=configured_notification):
    """Sidecar process only raises an alert and writes a durable trip signal; it never writes fills."""
    state = read_safety(root, day)
    if not state.get("active"):
        return False
    heartbeat = datetime.fromisoformat(state["heartbeat"])
    if ((now or datetime.now()) - heartbeat).total_seconds() < timeout:
        return False
    signal = Path(root) / f"{day.isoformat()}_watchdog_trip.json"
    try:
        with signal.open("x", encoding="utf-8") as fh:
            json.dump({"reason": "process_heartbeat_lost", "detail": "Paper lane heartbeat missing; inspect broker connectivity."}, fh)
    except FileExistsError:
        return False
    emit_alert(root, day, "process_heartbeat_lost", "Paper lane heartbeat missing; inspect positions.", notify)
    return True


def read_external_trip(root, day):
    try:
        return json.loads((Path(root) / f"{day.isoformat()}_watchdog_trip.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
