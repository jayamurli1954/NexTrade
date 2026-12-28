"""
Single-owner lock for the options paper lane, so the dashboard and the scheduled task never run it twice
(two runs would mean two Angel logins and duplicate paper ledgers).

The owner refreshes the lock file on every poll (heartbeat). A separate OS file lock prevents a second
writer even when a live owner is stalled. The OS releases that guard when the owner process exits.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from trading_app.options_paper.ledger import DEFAULT_DIR

LOCK_PATH = DEFAULT_DIR / "runner.lock"
STALE_SEC = 120.0


class LaneLock:
    def __init__(self, owner: str, path: Path = LOCK_PATH, stale_sec: float = STALE_SEC):
        self.owner = owner
        self.path = Path(path)
        self.stale_sec = stale_sec
        self.held = False
        self._guard = None

    def current(self) -> Optional[dict]:
        """Live lock info, or None if free/stale."""
        try:
            info = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - float(info.get("heartbeat", 0)) > self.stale_sec:
            return None
        return info

    def acquire(self) -> bool:
        if self.held:
            return True
        cur = self.current()
        if cur is not None and not (cur.get("pid") == os.getpid() and cur.get("owner") == self.owner):
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        guard = self.path.with_suffix(".guard").open("a+b")
        try:
            guard.seek(0, os.SEEK_END)
            if guard.tell() == 0:
                guard.write(b"\0")
                guard.flush()
            guard.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            guard.close()
            return False
        self._guard = guard
        try:
            self._write(started=time.time())
        except Exception:
            guard.close()
            self._guard = None
            raise
        self.held = True
        return True

    def heartbeat(self) -> None:
        if self.held:
            self._write()

    def release(self) -> None:
        if self.held:
            cur = self.current()
            if cur is None or (cur.get("pid") == os.getpid() and cur.get("owner") == self.owner):
                try:
                    self.path.unlink()
                except OSError:
                    pass
            self.held = False
            if self._guard is not None:
                self._guard.close()
                self._guard = None

    def _write(self, started: Optional[float] = None) -> None:
        try:
            prev = json.loads(self.path.read_text(encoding="utf-8")) if started is None else {}
        except (OSError, ValueError):
            prev = {}
        info = {"owner": self.owner, "pid": os.getpid(), "started": started or prev.get("started", time.time()),
                "heartbeat": time.time()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        tmp.replace(self.path)
