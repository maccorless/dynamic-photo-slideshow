"""Persistent play history and per-photo health state, stored in SQLite.

Everything here is best effort: the slideshow must never stall or crash because of its log.
Writes go through a bounded queue drained by one daemon thread (a full queue drops the write
and counts it), reads happen on the caller's thread under a lock, and any database trouble
flips ``ok`` to False so later calls become cheap no-ops. A file that is not a valid database
is moved aside (together with its -wal/-shm sidecars) and recreated, like ``blocklist.py``.
"""
import itertools
import logging
import os
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

DAY = 86400.0
BATCH_MAX = 50
MAX_CONSECUTIVE_FAILURES = 5
WARN_INTERVAL_S = 60.0
CLOSE_JOIN_S = 1.0
BUSY_TIMEOUT_MS = 2000

STATE_COLUMNS = ("uuid", "filename", "first_seen", "last_shown", "show_count", "fail_streak",
                 "total_fails", "episodes", "status", "quarantined_at", "last_error",
                 "last_reason", "last_strike_ts")
_STATE_DEFAULTS = {"show_count": 0, "fail_streak": 0, "total_fails": 0, "episodes": 0}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plays(
    id INTEGER PRIMARY KEY, uuid TEXT, filename TEXT, ts REAL, kind TEXT,
    outcome TEXT, error TEXT, seconds REAL);
CREATE INDEX IF NOT EXISTS idx_plays_ts ON plays(ts);
CREATE INDEX IF NOT EXISTS idx_plays_uuid ON plays(uuid);
CREATE INDEX IF NOT EXISTS idx_plays_outcome_ts ON plays(outcome, ts);
CREATE TABLE IF NOT EXISTS photo_state(
    uuid TEXT PRIMARY KEY, filename TEXT, first_seen REAL, last_shown REAL,
    show_count INTEGER, fail_streak INTEGER, total_fails INTEGER, episodes INTEGER,
    status TEXT, quarantined_at REAL, last_error TEXT, last_reason TEXT, last_strike_ts REAL);
"""


def _is_lock_error(e: Exception) -> bool:
    """SQLITE_BUSY (5) / SQLITE_LOCKED (6), by error code when available, else by message."""
    if not isinstance(e, sqlite3.OperationalError):
        return False
    code = getattr(e, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in (5, 6)
    msg = str(e).lower()
    return "locked" in msg or "busy" in msg


class PlayedLog:
    def __init__(self, path: Optional[Path], retention_days: int = 365,
                 clock: Callable[[], float] = time.time, queue_max: int = 1000):
        self.path = Path(path) if path else None
        self.retention_days = retention_days
        self._clock = clock
        self.logger = logging.getLogger(__name__)
        self.ok = False
        self.dropped = 0
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._queue: "queue.Queue" = queue.Queue(maxsize=max(1, queue_max))
        self._pending = 0
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._closed = False
        self._thread: Optional[threading.Thread] = None
        self._last_warn = 0.0
        self._ids = itertools.count(1)
        if self.path is None:
            return
        try:
            self._open()
            self.ok = True
        except Exception as e:
            self._warn(f"Played log unavailable ({e}); continuing without it")
            self._drop_connection()
            return
        self._thread = threading.Thread(target=self._run, name="PlayedLogWriter", daemon=True)
        self._thread.start()

    # ---- public API ----------------------------------------------------------------------
    def record_play(self, uuid: str, filename: str, kind: str, outcome: str,
                    error: str = "", seconds: Optional[float] = None) -> int:
        play_id = next(self._ids)      # atomic; must not take the DB lock (writer holds it)
        self._enqueue(("play", play_id, uuid, filename, self._clock(), kind, outcome, error, seconds))
        return play_id

    def set_seconds(self, play_id: int, seconds: float) -> None:
        self._enqueue(("seconds", play_id, seconds))

    def save_state(self, state: Dict[str, Any]) -> None:
        if state and state.get("uuid"):
            self._enqueue(("state", dict(state)))

    def load_states(self) -> Dict[str, Dict[str, Any]]:
        if not self._usable():
            return {}
        try:
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT {', '.join(STATE_COLUMNS)} FROM photo_state").fetchall()
            return {r[0]: dict(zip(STATE_COLUMNS, r)) for r in rows}
        except Exception as e:
            self._warn(f"Played log read failed: {e}")
            return {}

    def summary(self, library_uuids: Optional[Iterable[str]] = None,
                with_ever: bool = True) -> Dict[str, Any]:
        """Aggregates. with_ever=False skips the 'ever shown' scans (only needed for never_shown)."""
        out: Dict[str, Any] = {"shown_today": 0, "shown_7d": 0, "shown_total": 0,
                               "photos_ever_shown": 0, "never_shown": None,
                               "top_shown": [], "failures_by_reason": {}}
        library = set(library_uuids) if library_uuids is not None else None
        if not self._usable():
            if library is not None:
                out["never_shown"] = len(library)
            return out
        try:
            now = self._clock()
            lt = time.localtime(now)
            midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
            with self._lock:
                c = self._conn
                shown = "outcome='shown'"
                out["shown_today"] = c.execute(
                    f"SELECT COUNT(*) FROM plays WHERE {shown} AND ts>=?", (midnight,)).fetchone()[0]
                out["shown_7d"] = c.execute(
                    f"SELECT COUNT(*) FROM plays WHERE {shown} AND ts>=?", (now - 7 * DAY,)).fetchone()[0]
                out["shown_total"] = c.execute(
                    f"SELECT COUNT(*) FROM plays WHERE {shown}").fetchone()[0]
                ever = set()
                if with_ever or library is not None:
                    ever = {r[0] for r in c.execute(f"SELECT DISTINCT uuid FROM plays WHERE {shown}")}
                    ever |= {r[0] for r in c.execute("SELECT uuid FROM photo_state WHERE show_count>0")}
                out["top_shown"] = [
                    {"filename": r[1], "count": r[2]} for r in c.execute(
                        f"SELECT uuid, MAX(filename), COUNT(*) AS n FROM plays WHERE {shown} "
                        "GROUP BY uuid ORDER BY n DESC, MAX(ts) DESC LIMIT 5")]
                out["failures_by_reason"] = {r[0]: r[1] for r in c.execute(
                    "SELECT outcome, COUNT(*) FROM plays WHERE outcome<>'shown' AND ts>=? "
                    "GROUP BY outcome", (now - 30 * DAY,))}
            out["photos_ever_shown"] = len(ever)
            if library is not None:
                out["never_shown"] = len(library - ever)
        except Exception as e:
            self._warn(f"Played log summary failed: {e}")
        return out

    def prune(self) -> int:
        if not self._usable():
            return 0
        try:
            cutoff = self._clock() - self.retention_days * DAY
            with self._lock:
                cur = self._conn.execute("DELETE FROM plays WHERE ts<?", (cutoff,))
                self._conn.commit()
                return max(0, cur.rowcount)
        except Exception as e:
            self._warn(f"Played log prune failed: {e}")
            return 0

    def flush(self, timeout: float = 1.0) -> bool:
        """Wait until queued writes are done. True if the queue drained in time."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def close(self) -> None:
        if self._closed:
            return
        with self._cond:
            self._closed = True     # from here on _enqueue rejects (and counts) new items
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(CLOSE_JOIN_S)
        leftovers = 0
        while True:
            try:
                self._queue.get_nowait()
                leftovers += 1
            except queue.Empty:
                break
        with self._cond:
            self.dropped += leftovers
            self._pending = 0
            self._cond.notify_all()
        if thread is not None and thread.is_alive():
            return          # writer is stuck; leave the connection to it rather than hang
        self._drop_connection()
        self.ok = False

    # ---- internals -----------------------------------------------------------------------
    def _usable(self) -> bool:
        return self.ok and self._conn is not None

    def _warn(self, msg: str) -> None:
        now = time.monotonic()
        if now - self._last_warn >= WARN_INTERVAL_S or self._last_warn == 0.0:
            self._last_warn = now
            self.logger.warning(msg)

    def _drop_connection(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _restrict_permissions(self) -> None:
        """The log lists what was shown: keep the database and its sidecars private (0600)."""
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(self.path) + suffix, 0o600)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        try:
            if not self.path.exists():      # create it private from the start; sqlite copies the mode to -wal/-shm
                os.close(os.open(str(self.path), os.O_CREAT | os.O_WRONLY, 0o600))
        except OSError:
            pass
        conn = sqlite3.connect(str(self.path), timeout=BUSY_TIMEOUT_MS / 1000.0, check_same_thread=False)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_MS)}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            row = conn.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                raise sqlite3.DatabaseError(f"quick_check: {row[0] if row else 'no result'}")
            conn.executescript(_SCHEMA)
            conn.commit()
            self._restrict_permissions()
            return conn
        except Exception:
            conn.close()
            raise

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self._bad_header():
                raise sqlite3.DatabaseError("file is not a database")
            conn = self._connect()
        except sqlite3.DatabaseError as e:
            if isinstance(e, sqlite3.OperationalError):
                raise       # locked / cannot open: not corruption, do not move anything
            self._move_aside(e)
            conn = self._connect()
        self._conn = conn
        max_id = conn.execute("SELECT MAX(id) FROM plays").fetchone()[0] or 0
        self._ids = itertools.count(max_id + 1)

    def _bad_header(self) -> bool:
        """True if the file exists, is non-empty and does not start with the SQLite magic."""
        try:
            with open(self.path, "rb") as f:
                head = f.read(16)
        except OSError:
            return False
        return bool(head) and head != b"SQLite format 3\x00"

    def _move_aside(self, err: Exception) -> None:
        stamp = int(time.time())
        self.logger.error(f"Played log unreadable ({err}); moving aside and recreating")
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(self.path) + suffix)
            try:
                if src.exists():
                    os.replace(src, src.with_name(f"{src.name}.corrupt-{stamp}"))
            except OSError:
                pass

    def _enqueue(self, item) -> None:
        with self._cond:
            if not self._usable() or self._closed:
                if self.path is not None:
                    self.dropped += 1
                return
            try:
                self._queue.put_nowait(item)
                self._pending += 1
            except queue.Full:
                self.dropped += 1

    def _count_dropped(self, n: int) -> None:
        with self._cond:
            self.dropped += n

    def _done(self, n: int) -> None:
        with self._cond:
            self._pending = max(0, self._pending - n)
            self._cond.notify_all()

    def _run(self) -> None:
        failures = 0
        while True:
            try:
                batch = [self._queue.get(timeout=0.05)]
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            while len(batch) < BATCH_MAX:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                if self.ok:
                    self._write_batch(batch)
                    failures = 0
                else:
                    self._count_dropped(len(batch))
            except Exception as e:
                self._count_dropped(len(batch))
                if _is_lock_error(e):
                    # Another process holds the file; drop this batch but keep trying later.
                    self._warn(f"Played log busy, batch dropped: {e}")
                    continue
                failures += 1
                self._warn(f"Played log write failed ({failures}/{MAX_CONSECUTIVE_FAILURES}): {e}")
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    self.ok = False
                    self.logger.error("Played log disabled after repeated write failures")
            finally:
                self._done(len(batch))

    def _write_batch(self, batch) -> None:
        with self._lock:
            conn = self._conn
            if conn is None:
                raise sqlite3.OperationalError("connection closed")
            try:
                conn.execute("BEGIN")
                for op in batch:
                    if op[0] == "play":
                        conn.execute("INSERT OR REPLACE INTO plays"
                                     "(id, uuid, filename, ts, kind, outcome, error, seconds) "
                                     "VALUES(?,?,?,?,?,?,?,?)", op[1:])
                    elif op[0] == "seconds":
                        conn.execute("UPDATE plays SET seconds=? WHERE id=?", (op[2], op[1]))
                    elif op[0] == "state":
                        vals = [op[1].get(k, _STATE_DEFAULTS.get(k)) for k in STATE_COLUMNS]
                        conn.execute(f"INSERT OR REPLACE INTO photo_state({', '.join(STATE_COLUMNS)}) "
                                     f"VALUES({', '.join('?' * len(STATE_COLUMNS))})", vals)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
