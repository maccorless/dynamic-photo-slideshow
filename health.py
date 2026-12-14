"""Heartbeat + stall detection so a picture frame that hangs gets noticed and recovered.

* The main loop calls beat(); a small JSON file is rewritten (atomically, at most every few
  seconds). scripts/watchdog.sh and the remote /api/health endpoint read it.
* note_advance() is called whenever a slide is shown; stalled() says whether too long has
  passed without one while the show is supposed to be running.
"""
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional


class HealthMonitor:
    def __init__(self, path: Optional[Path], write_interval: float = 10.0, clock=time.monotonic):
        self.path = Path(path) if path else None
        self.write_interval = write_interval
        self._clock = clock
        self.logger = logging.getLogger(__name__)
        self.started_at = time.time()
        self._last_advance = clock()
        self._last_write = float("-inf")
        self.slides_shown = 0
        self.errors = 0
        self.stall_recoveries = 0

    def note_advance(self) -> None:
        self._last_advance = self._clock()
        self.slides_shown += 1

    def note_error(self) -> None:
        self.errors += 1

    def seconds_since_advance(self) -> float:
        return self._clock() - self._last_advance

    def stalled(self, expected_slide_seconds: float, grace: float = 60.0, factor: float = 2.0) -> bool:
        """True if no slide has been shown for factor x the slide time plus a grace period."""
        return self.seconds_since_advance() > expected_slide_seconds * factor + grace

    def reset_advance_clock(self) -> None:
        """Call after sleep/pause ends so the quiet period isn't mistaken for a stall."""
        self._last_advance = self._clock()

    def snapshot(self, **state: Any) -> Dict[str, Any]:
        data = {
            "timestamp": time.time(),
            "pid": os.getpid(),
            "uptime_seconds": int(time.time() - self.started_at),
            "slides_shown": self.slides_shown,
            "seconds_since_advance": int(self.seconds_since_advance()),
            "errors": self.errors,
            "stall_recoveries": self.stall_recoveries,
        }
        data.update(state)
        return data

    def beat_due(self) -> bool:
        """True if a non-forced beat() would write now (lets callers skip building the state)."""
        return self._clock() - self._last_write >= self.write_interval

    def beat(self, force: bool = False, **state: Any) -> bool:
        """Write the heartbeat file if due. Returns True if a write happened."""
        now = self._clock()
        if not force and now - self._last_write < self.write_interval:
            return False
        self._last_write = now
        if not self.path:
            return False
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(self.snapshot(**state), f)
            os.replace(tmp, self.path)
            tmp = None
            return True
        except Exception as e:
            self.logger.debug(f"Heartbeat write failed: {e}")
            return False
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
