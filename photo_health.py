"""Per-photo health: strike counting, quarantine and lock rules.

A photo that fails to load ``strikes`` times is quarantined for ``retry_days``; after that it
is on probation (allowed again, still marked quarantined). A success clears it; failing
``strikes`` more times locks it until someone unlocks it. State is persisted through
PlayedLog (best effort; log errors never propagate).
"""
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from played_log import STATE_COLUMNS

STATUS_OK, STATUS_QUARANTINED, STATUS_LOCKED = "ok", "quarantined", "locked"
DAY = 86400.0
# Reasons that say nothing about the photo itself: never a strike, never part of an outage run.
NEUTRAL_REASONS = frozenset({"memory", "shutdown", "transient", "test", "display_error"})


def mount_vanished(path: Optional[str]) -> bool:
    """True if path lives under a /Volumes mount point that is no longer there."""
    if not path:
        return False
    parts = os.path.abspath(path).split(os.sep)
    if len(parts) > 3 and parts[1] == 'Volumes':
        return not os.path.isdir(os.sep.join(parts[:3]))
    return False


class PhotoHealth:
    def __init__(self, log=None, strikes: int = 3, retry_days: float = 7,
                 strike_cooldown_s: float = 300, outage_attempts: int = 3,
                 clock: Callable[[], float] = time.time):
        self.log = log
        self.strikes = max(1, int(strikes))
        self.retry_days = retry_days
        self.strike_cooldown_s = strike_cooldown_s
        self.outage_attempts = outage_attempts
        self._clock = clock
        self._lock = threading.RLock()
        # Outage detection counts DISTINCT consecutive failing photos since the last success
        # (re-attempts of the same photo do not bump it). Limitation: 4+ adjacent bad photos
        # in a row are indistinguishable from an outage and are not struck.
        self._consec_failed = 0
        self._last_failed_uuid: Optional[str] = None
        # Strikes taken during the current failure run are provisional: a success commits
        # them, detecting an outage rolls them back. Entries: (uuid, pre-strike state copy).
        self._provisional: List[Any] = []
        self.logger = logging.getLogger(__name__)
        self._states: Dict[str, Dict[str, Any]] = {}
        if log is not None:
            try:
                for uuid, st in (log.load_states() or {}).items():
                    row = {k: st.get(k) for k in STATE_COLUMNS}
                    row["uuid"] = uuid
                    for k in ("show_count", "fail_streak", "total_fails", "episodes"):
                        row[k] = row[k] or 0
                    row["status"] = row["status"] or STATUS_OK
                    self._states[uuid] = row
            except Exception as e:
                self.logger.warning(f"Could not load photo health state: {e}")

    # ---- recording -------------------------------------------------------------------------
    def note_success(self, uuid: str, filename: str) -> None:
        if not uuid:
            return
        with self._lock:
            now = self._clock()
            self._consec_failed = 0
            self._last_failed_uuid = None
            self._provisional.clear()
            st = self._state(uuid, filename)
            st.update(status=STATUS_OK, fail_streak=0, episodes=0, quarantined_at=None,
                      show_count=(st["show_count"] or 0) + 1, last_shown=now)
            self._save(st)

    def note_failure(self, uuid: str, filename: str, reason: str, error: str = "") -> str:
        if not uuid:
            return STATUS_OK
        with self._lock:
            if reason in NEUTRAL_REASONS:
                st = self._states.get(uuid)
                return st["status"] if st else STATUS_OK
            now = self._clock()
            st = self._state(uuid, filename)
            if self._excluded(st, now):
                return st["status"]
            in_outage = self._consec_failed >= self.outage_attempts
            if uuid != self._last_failed_uuid:
                self._consec_failed += 1
                self._last_failed_uuid = uuid
            if in_outage:
                self._rollback_provisional()
                return st["status"]
            last = st["last_strike_ts"]
            if last is not None and now - last < self.strike_cooldown_s:
                return st["status"]
            self._provisional.append((uuid, dict(st)))
            st["total_fails"] = (st["total_fails"] or 0) + 1
            st["last_error"], st["last_reason"] = error, reason
            st["last_strike_ts"] = now
            st["fail_streak"] = (st["fail_streak"] or 0) + 1
            if st["fail_streak"] >= self.strikes:
                st["fail_streak"] = 0
                if (st["episodes"] or 0) >= 1:
                    st["status"] = STATUS_LOCKED
                else:
                    st["status"] = STATUS_QUARANTINED
                    st["quarantined_at"] = now
                    st["episodes"] = 1
            self._save(st)
            return st["status"]

    def _rollback_provisional(self) -> None:
        for uuid, snap in reversed(self._provisional):
            st = self._states.get(uuid)
            if st is not None:
                st.clear()
                st.update(snap)
                self._save(st)
        self._provisional.clear()

    # ---- queries ---------------------------------------------------------------------------
    def is_excluded(self, uuid: Optional[str]) -> bool:
        if not uuid:
            return False
        with self._lock:
            return self._excluded(self._states.get(uuid), self._clock())

    def total_fails(self, uuid: Optional[str]) -> int:
        """Strikes recorded so far for a photo (0 if unknown); lets callers see if a failure counted."""
        with self._lock:
            st = self._states.get(uuid) if uuid else None
            return int((st or {}).get("total_fails") or 0)

    def quarantined_at(self, uuid: Optional[str]):
        with self._lock:
            st = self._states.get(uuid) if uuid else None
            return (st or {}).get("quarantined_at")

    def due_for_retry(self) -> List[str]:
        """Quarantined photos whose retry time has passed (on probation)."""
        with self._lock:
            now = self._clock()
            return [u for u, st in self._states.items()
                    if st["status"] == STATUS_QUARANTINED and not self._excluded(st, now)]

    def shown_uuids(self) -> set:
        """Uuids of photos that have been shown at least once (in-memory snapshot)."""
        with self._lock:
            return {u for u, st in self._states.items() if (st.get("show_count") or 0) > 0}

    def unlock(self, uuid: str) -> bool:
        with self._lock:
            st = self._states.get(uuid)
            if not st or st["status"] == STATUS_OK:
                return False
            st.update(status=STATUS_OK, fail_streak=0, episodes=0, quarantined_at=None)
            # A later outage rollback must not restore the old quarantined snapshot.
            self._provisional = [(u, snap) for u, snap in self._provisional if u != uuid]
            self._save(st)
            return True

    def problems(self) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {"quarantined": [], "failing": [], "locked": []}
        with self._lock:
            now = self._clock()
            for st in self._states.values():
                if st["status"] == STATUS_LOCKED:
                    key, since, retry = "locked", st["quarantined_at"], None
                elif st["status"] == STATUS_QUARANTINED and self._excluded(st, now):
                    key, since = "quarantined", st["quarantined_at"]
                    retry = since + self.retry_days * DAY
                elif (st["fail_streak"] or 0) >= 1:
                    key, since, retry = "failing", st["last_strike_ts"], None
                else:
                    continue
                out[key].append({"uuid": st["uuid"], "filename": st["filename"],
                                 "reason": st["last_reason"], "error": st["last_error"],
                                 "since": since, "retry_at": retry})
        return out

    def counts(self) -> Dict[str, int]:
        with self._lock:
            now = self._clock()
            q = sum(1 for s in self._states.values()
                    if s["status"] == STATUS_QUARANTINED and self._excluded(s, now))
            n_locked = sum(1 for s in self._states.values() if s["status"] == STATUS_LOCKED)
            return {"quarantined": q, "locked": n_locked}

    # ---- internals -------------------------------------------------------------------------
    def _excluded(self, st: Optional[Dict[str, Any]], now: float) -> bool:
        if not st:
            return False
        if st["status"] == STATUS_LOCKED:
            return True
        if st["status"] == STATUS_QUARANTINED:
            return now < (st["quarantined_at"] or 0) + self.retry_days * DAY
        return False

    def _state(self, uuid: str, filename: str) -> Dict[str, Any]:
        st = self._states.get(uuid)
        if st is None:
            st = {k: None for k in STATE_COLUMNS}
            st.update(uuid=uuid, first_seen=self._clock(), show_count=0, fail_streak=0,
                      total_fails=0, episodes=0, status=STATUS_OK)
            self._states[uuid] = st
        if filename:
            st["filename"] = filename
        return st

    def _save(self, st: Dict[str, Any]) -> None:
        if self.log is None:
            return
        try:
            self.log.save_state(dict(st))
        except Exception as e:
            self.logger.warning(f"Could not save photo health state: {e}")
