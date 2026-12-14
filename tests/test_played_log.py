import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from played_log import PlayedLog, _is_lock_error

DAY = 86400.0
NOW = 1_800_000_000.0


class PlayedLogBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "played.db"
        self.now = NOW
        self.release = threading.Event()   # set in tearDown so a blocked writer can never hang close()
        self.logs = []

    def tearDown(self):
        self.release.set()
        for log in self.logs:
            log.close()
        self._tmp.cleanup()

    def make(self, path=None, **kw):
        kw.setdefault("clock", lambda: self.now)
        log = PlayedLog(self.path if path is None else path, **kw)
        self.logs.append(log)
        return log


class TestPlayedLog(PlayedLogBase):
    def test_record_and_summary_counts(self):
        log = self.make()
        for i in range(3):
            log.record_play(f"u{i}", f"f{i}.jpg", "photo", "shown")
        self.now -= 8 * DAY
        log.record_play("old", "old.jpg", "photo", "shown")
        self.now = NOW
        self.assertTrue(log.flush(2))
        s = log.summary()
        self.assertEqual((s["shown_today"], s["shown_7d"], s["shown_total"]), (3, 3, 4))
        self.assertIsNone(s["never_shown"])
        self.assertEqual(s["photos_ever_shown"], 4)

    def test_top_shown_and_failures(self):
        log = self.make()
        for _ in range(3):
            log.record_play("a", "a.jpg", "photo", "shown")
        log.record_play("b", "b.jpg", "photo", "shown")
        log.record_play("c", "c.jpg", "photo", "file_missing", error="gone")
        log.record_play("c", "c.jpg", "photo", "file_missing")
        self.now -= 40 * DAY
        log.record_play("d", "d.jpg", "photo", "load_failed")
        self.now = NOW
        log.flush(2)
        s = log.summary()
        self.assertEqual(s["top_shown"][0], {"filename": "a.jpg", "count": 3})
        self.assertEqual(s["failures_by_reason"], {"file_missing": 2})
        self.assertEqual(s["shown_total"], 4)

    def test_never_shown_uses_library(self):
        log = self.make()
        log.record_play("u0", "0.jpg", "photo", "shown")
        log.record_play("u1", "1.jpg", "photo", "shown")
        log.flush(2)
        s = log.summary([f"u{i}" for i in range(5)])
        self.assertEqual(s["never_shown"], 3)

    def test_state_roundtrip_survives_reopen(self):
        log = self.make()
        state = {"uuid": "u1", "filename": "a.jpg", "first_seen": 1.0, "last_shown": 2.0,
                 "show_count": 3, "fail_streak": 1, "total_fails": 2, "episodes": 1,
                 "status": "active", "quarantined_at": None, "last_error": "x",
                 "last_reason": "r", "last_strike_ts": 5.0}
        log.save_state(state)
        self.assertTrue(log.flush(2))
        log.close()
        log2 = self.make()
        self.assertEqual(log2.load_states(), {"u1": state})
        state2 = dict(state, show_count=9)
        log2.save_state(state2)
        log2.flush(2)
        self.assertEqual(log2.load_states()["u1"]["show_count"], 9)

    def test_set_seconds_updates_row(self):
        log = self.make()
        pid = log.record_play("u", "a.jpg", "video", "shown")
        self.assertIsInstance(pid, int)
        log.set_seconds(pid, 12.5)
        log.flush(2)
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT seconds FROM plays WHERE id=?", (pid,)).fetchone()[0], 12.5)

    def test_play_ids_continue_after_reopen(self):
        log = self.make()
        a = log.record_play("u", "a", "photo", "shown")
        log.flush(2)
        log.close()
        b = self.make().record_play("u", "a", "photo", "shown")
        self.assertGreater(b, a)

    def test_prune_removes_old_rows_keeps_state(self):
        log = self.make(retention_days=365)
        self.now = NOW - 400 * DAY
        log.record_play("old", "o.jpg", "photo", "shown")
        self.now = NOW
        log.record_play("new", "n.jpg", "photo", "shown")
        log.save_state({"uuid": "old", "filename": "o.jpg", "show_count": 1})
        log.flush(2)
        self.assertEqual(log.prune(), 1)
        self.assertEqual(log.summary()["shown_total"], 1)
        self.assertIn("old", log.load_states())

    def test_corrupt_file_moved_aside_and_recreated(self):
        self.path.write_bytes(b"this is definitely not a sqlite database" * 50)
        Path(str(self.path) + "-wal").write_bytes(b"junk")
        Path(str(self.path) + "-shm").write_bytes(b"junk")
        log = self.make()
        self.assertTrue(log.ok)
        names = sorted(p.name for p in self.dir.iterdir())
        self.assertTrue(any(n.startswith("played.db.corrupt-") for n in names), names)
        self.assertTrue(any(n.startswith("played.db-wal.corrupt-") for n in names), names)
        self.assertTrue(any(n.startswith("played.db-shm.corrupt-") for n in names), names)
        log.record_play("u", "a", "photo", "shown")
        log.flush(2)
        self.assertEqual(log.summary()["shown_total"], 1)

    def test_unwritable_path_is_not_fatal(self):
        blocker = self.dir / "afile"
        blocker.write_text("x")     # a regular file where a directory is needed
        bad = blocker / "sub" / "played.db"
        log = self.make(path=bad)
        self.assertFalse(log.ok)
        self.assertIsInstance(log.record_play("u", "a", "photo", "shown"), int)
        log.set_seconds(1, 2.0)
        log.save_state({"uuid": "u"})
        self.assertEqual(log.load_states(), {})
        self.assertIsInstance(log.summary(), dict)
        self.assertEqual(log.prune(), 0)
        self.assertIn(log.flush(0.1), (True, False))
        log.close()

    def test_none_path_is_noop(self):
        log = PlayedLog(None)
        self.logs.append(log)
        self.assertFalse(log.ok)
        self.assertIsInstance(log.record_play("u", "a", "photo", "shown"), int)
        self.assertEqual(log.summary()["shown_total"], 0)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_queue_full_drops_and_counts(self):
        started = threading.Event()

        def blocked(batch):
            started.set()
            self.release.wait(10)

        log = self.make(queue_max=2)
        with mock.patch.object(log, "_write_batch", blocked):
            log.record_play("u", "a", "photo", "shown")
            self.assertTrue(started.wait(2))
            t0 = time.monotonic()
            for _ in range(10):
                log.record_play("u", "a", "photo", "shown")
            self.assertLess(time.monotonic() - t0, 0.1)
            self.assertGreater(log.dropped, 0)
            self.release.set()
            log.close()

    def test_enqueue_paths_do_not_wait_for_db_lock(self):
        log = self.make()
        held, done = threading.Event(), threading.Event()

        def hold():
            with log._lock:
                held.set()
                done.wait(5)

        t = threading.Thread(target=hold)
        t.start()
        try:
            self.assertTrue(held.wait(2))
            t0 = time.monotonic()
            pid = log.record_play("u", "a", "photo", "shown")
            log.set_seconds(pid, 1.0)
            log.save_state({"uuid": "u"})
            self.assertLess(time.monotonic() - t0, 0.1)
        finally:
            done.set()
            t.join(2)

    def test_record_after_close_counts_dropped(self):
        log = self.make()
        log.close()
        before = log.dropped
        self.assertIsInstance(log.record_play("u", "a", "photo", "shown"), int)
        log.set_seconds(1, 1.0)
        log.save_state({"uuid": "u"})
        self.assertEqual(log.dropped, before + 3)

    def test_close_counts_items_stuck_behind_blocked_writer(self):
        started = threading.Event()

        def blocked(batch):
            started.set()
            self.release.wait(10)

        log = self.make(queue_max=10)
        with mock.patch.object(log, "_write_batch", blocked), \
                mock.patch("played_log.CLOSE_JOIN_S", 0.2):
            log.record_play("u", "a", "photo", "shown")
            self.assertTrue(started.wait(2))
            for _ in range(3):
                log.record_play("u", "a", "photo", "shown")
            t0 = time.monotonic()
            log.close()
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(log.dropped, 3)
            self.assertTrue(log.flush(0.1))     # _pending reset
            self.release.set()

    def test_db_error_disables_after_repeated_failures(self):
        log = self.make()
        calls = []

        def boom(batch):
            calls.append(1)
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(log, "_write_batch", boom):
            for _ in range(5):
                log.record_play("u", "a", "photo", "shown")
                log.flush(2)
            self.assertFalse(log.ok)
            n = len(calls)
            pid = log.record_play("u", "a", "photo", "shown")
            self.assertIsInstance(pid, int)
            log.flush(0.2)
            self.assertEqual(len(calls), n)

    def test_concurrent_reads_and_writes(self):
        log = self.make(queue_max=5000)
        errors = []

        def writer():
            try:
                for i in range(200):
                    log.record_play(f"u{i}", "f", "photo", "shown")
            except Exception as e:
                errors.append(e)

        def reader():
            try:
                for _ in range(20):
                    log.summary()
            except Exception as e:
                errors.append(e)

        ts = [threading.Thread(target=writer) for _ in range(4)] + [threading.Thread(target=reader)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        self.assertTrue(log.flush(10))
        self.assertEqual(errors, [])
        self.assertEqual(log.summary()["shown_total"], 800)
        self.assertEqual(log.dropped, 0)

    def test_flush_and_close_drain_queue(self):
        log = self.make()
        for i in range(120):
            log.record_play("u", "a", "photo", "shown")
        log.close()
        log.close()   # idempotent
        with sqlite3.connect(self.path) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM plays").fetchone()[0], 120)
        self.assertIsInstance(log.record_play("u", "a", "photo", "shown"), int)


class TestPlayedLogResilience(PlayedLogBase):
    def test_close_twice_is_safe(self):
        log = self.make()
        log.record_play("u", "a", "photo", "shown")
        log.close()
        log.close()

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_readonly_db_drops_without_raising(self):
        log = self.make()
        log.record_play("u", "a", "photo", "shown")
        self.assertTrue(log.flush(2))
        log.close()
        files = [p for p in self.dir.iterdir() if p.name.startswith("played.db")]
        for p in files:
            os.chmod(p, 0o444)
        os.chmod(self.dir, 0o555)
        try:
            log2 = self.make()
            t0 = time.monotonic()
            for _ in range(20):
                log2.record_play("u", "a", "photo", "shown")
            self.assertLess(time.monotonic() - t0, 0.5)
            log2.flush(1)
            self.assertFalse(log2.ok)
            self.assertEqual(log2.dropped, 20)
            self.assertIsInstance(log2.summary(), dict)
        finally:
            os.chmod(self.dir, 0o755)
            for p in files:
                os.chmod(p, 0o644)

    def test_readonly_write_errors_disable_after_five_batches(self):
        log = self.make()
        err = sqlite3.OperationalError("attempt to write a readonly database")
        with mock.patch.object(log, "_write_batch", side_effect=err):
            for _ in range(6):
                log.record_play("u", "a", "photo", "shown")
                log.flush(2)
        self.assertFalse(log.ok)
        self.assertGreaterEqual(log.dropped, 5)

    def test_locked_db_does_not_block_and_recovers(self):
        t_start = time.monotonic()
        with mock.patch("played_log.BUSY_TIMEOUT_MS", 50):
            log = self.make()
            log.record_play("u", "before", "photo", "shown")
            self.assertTrue(log.flush(2))
            locker = sqlite3.connect(str(self.path), timeout=0.1, isolation_level=None)
            locker.execute("BEGIN EXCLUSIVE")
            try:
                t0 = time.monotonic()
                log.record_play("u", "during", "photo", "shown")
                self.assertLess(time.monotonic() - t0, 0.2)
                self.assertTrue(log.flush(2))       # writer gave up on the batch quickly
                self.assertEqual(log.dropped, 1)
                self.assertTrue(log.ok, "a lock must not permanently disable the log")
            finally:
                locker.execute("ROLLBACK")
                locker.close()
            log.record_play("u", "after", "photo", "shown")
            self.assertTrue(log.flush(3))
        conn = sqlite3.connect(str(self.path))
        rows = conn.execute("SELECT filename FROM plays").fetchall()
        conn.close()
        self.assertIn(("after",), rows)
        self.assertNotIn(("during",), rows)
        self.assertLess(time.monotonic() - t_start, 2.5)

    def test_valid_header_corrupt_body_moved_aside(self):
        log = self.make()
        for i in range(30):
            log.record_play(f"u{i}", "a", "photo", "shown")
        log.flush(2)
        log.close()
        for suffix in ("-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        data = bytearray(self.path.read_bytes())
        self.assertGreater(len(data), 8192)
        for i in range(4096, len(data), 7):
            data[i] = 0xFF
        self.path.write_bytes(bytes(data))
        Path(str(self.path) + "-wal").write_bytes(b"junk")
        log2 = self.make()
        self.assertTrue(log2.ok)
        names = [p.name for p in self.dir.iterdir()]
        self.assertTrue(any(n.startswith("played.db.corrupt-") for n in names), names)
        log2.record_play("u", "a", "photo", "shown")
        self.assertTrue(log2.flush(2))   # recreated DB is usable

    def test_operational_error_does_not_move_files(self):
        log = self.make()
        log.record_play("u", "a", "photo", "shown")
        log.flush(2)
        log.close()
        with mock.patch.object(PlayedLog, "_connect",
                               side_effect=sqlite3.OperationalError("database is locked")):
            log2 = self.make()
        self.assertFalse(log2.ok)
        names = [p.name for p in self.dir.iterdir()]
        self.assertFalse(any("corrupt" in n for n in names), names)
        self.assertTrue(self.path.exists())

    def test_lock_errors_never_disable_the_log(self):
        log = self.make()
        with mock.patch.object(log, "_write_batch",
                               side_effect=sqlite3.OperationalError("database is locked")):
            for _ in range(8):
                log.record_play("u", "a", "photo", "shown")
                log.flush(2)
            self.assertTrue(log.ok)
        self.assertEqual(log.dropped, 8)
        log.record_play("u", "ok", "photo", "shown")
        self.assertTrue(log.flush(2))
        self.assertEqual(log.summary()["shown_total"], 1)

    def test_lock_detected_by_error_code_not_text(self):
        e = sqlite3.OperationalError("something unrelated")
        e.sqlite_errorcode = 5
        self.assertTrue(_is_lock_error(e))
        e6 = sqlite3.OperationalError("x")
        e6.sqlite_errorcode = 262            # SQLITE_LOCKED_SHAREDCACHE
        self.assertTrue(_is_lock_error(e6))
        e1 = sqlite3.OperationalError("database is locked")
        e1.sqlite_errorcode = 10             # code wins over text
        self.assertFalse(_is_lock_error(e1))
        self.assertFalse(_is_lock_error(ValueError("locked")))

    def test_lock_errors_neither_count_nor_reset_real_streak(self):
        log = self.make()
        real = sqlite3.OperationalError("disk I/O error")
        locked = sqlite3.OperationalError("database is locked")
        seq = [real] * 4 + [locked] * 3 + [real]
        it = iter(seq)

        def boom(batch):
            raise next(it)

        with mock.patch.object(log, "_write_batch", boom):
            for i, _ in enumerate(seq):
                log.record_play("u", "a", "photo", "shown")
                log.flush(2)
                if i < len(seq) - 1:
                    self.assertTrue(log.ok, f"disabled too early at {i}")
        self.assertFalse(log.ok)


if __name__ == "__main__":
    unittest.main()
