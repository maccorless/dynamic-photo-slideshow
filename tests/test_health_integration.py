"""Display manager failure reporting (real PygameDisplayManager under SDL dummy drivers)."""
import errno
import logging
import os
import json
import shutil
import sqlite3
import sys
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import pygame
    from PIL import Image
    HAVE_DEPS = True
except ImportError:
    HAVE_DEPS = False

if HAVE_DEPS:
    from config import SlideshowConfig
    from path_config import PathConfig
    import pygame_display_manager
    from pygame_display_manager import PygameDisplayManager
    from photo_manager import PhotoManager
    from slideshow_controller import SlideshowController, TriggerType, Direction
    from remote_server import RemoteServer


def make_photo(folder: Path, name: str, portrait=False):
    path = folder / name
    size = (300, 400) if portrait else (400, 300)
    Image.new("RGB", size, (40, 90, 200)).save(path, "JPEG")
    return {"uuid": name, "filename": name, "path": str(path), "media_type": "image",
            "orientation": "portrait" if portrait else "landscape",
            "width": size[0], "height": size[1], "needs_export": False}


def make_garbage(folder: Path, name: str, portrait=False):
    path = folder / name
    path.write_bytes(b"this is not an image at all" * 10)
    return {"uuid": name, "filename": name, "path": str(path), "media_type": "image",
            "orientation": "portrait" if portrait else "landscape",
            "width": 300, "height": 400, "needs_export": False}


@unittest.skipUnless(HAVE_DEPS, "pygame/Pillow not installed")
class DisplayFailureReportingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)

    @classmethod
    def tearDownClass(cls):
        logging.disable(logging.NOTSET)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.paths = PathConfig.create_for_testing(self.dir)
        self.cfg = SlideshowConfig(self.paths)
        for k, v in {"PHOTO_TIMER": 5, "show_countdown_timer": False, "voice_commands_enabled": False,
                     "TRANSITION_EFFECT": "cut"}.items():
            self.cfg.config[k] = v
        self.display = PygameDisplayManager(self.cfg)

    def tearDown(self):
        pygame.quit()
        shutil.rmtree(self.dir, ignore_errors=True)

    def reasons(self):
        return [(p["uuid"], r) for p, r, _ in self.display.last_display_failures]

    def test_good_photo_true_and_no_failures(self):
        p = make_photo(self.dir, "ok.jpg")
        self.assertIs(self.display.display_photo(p, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_garbage_jpg_is_load_failed(self):
        p = make_garbage(self.dir, "bad.jpg")
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("bad.jpg", "load_failed")])
        self.assertIs(self.display.last_display_failures[0][0], p)
        self.assertTrue(self.display.last_display_failures[0][2])

    def test_missing_path_is_file_missing(self):
        p = make_photo(self.dir, "gone.jpg")
        os.remove(p["path"])
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("gone.jpg", "file_missing")])

    def test_no_path_is_file_missing(self):
        p = {"uuid": "nopath", "filename": "x.jpg", "needs_export": False}
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("nopath", "file_missing")])

    def test_export_returning_none_is_export_failed(self):
        p = make_photo(self.dir, "cloud.jpg")
        os.remove(p["path"])
        p["needs_export"] = True
        self.display.controller = mock.Mock()
        self.display.controller.photo_manager._export_photo_temporarily.return_value = None
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("cloud.jpg", "export_failed")])

    def test_heic_without_support_is_unsupported(self):
        p = make_garbage(self.dir, "pic.heic")
        with mock.patch.object(pygame_display_manager, "HEIC_SUPPORTED", False):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("pic.heic", "unsupported")])

    def test_memory_error_is_memory(self):
        p = make_photo(self.dir, "big.jpg")
        with mock.patch.object(pygame_display_manager.Image, "open", side_effect=MemoryError("boom")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("big.jpg", "memory")])

    def test_memory_error_during_resize_is_memory(self):
        p = make_photo(self.dir, "big2.jpg")
        with mock.patch.object(pygame_display_manager.Image.Image, "resize", side_effect=MemoryError()):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("big2.jpg", "memory")])

    def test_io_errors_are_transient(self):
        for code in (errno.EIO, errno.ETIMEDOUT, errno.EHOSTDOWN, errno.ENOTCONN):
            p = make_photo(self.dir, f"io{code}.jpg")
            with mock.patch.object(pygame_display_manager.Image, "open", side_effect=OSError(code, "x")):
                self.assertIs(self.display.display_photo(p, "", 5), False)
            self.assertEqual(self.reasons(), [(f"io{code}.jpg", "transient")], code)

    def test_enoent_on_vanished_mount_is_transient(self):
        p = make_photo(self.dir, "m.jpg")
        p["path"] = "/Volumes/NoSuchDrive_xyz/pics/m.jpg"
        self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("m.jpg", "transient")])

    def test_enoent_raised_while_opening_existing_path_dir_is_file_missing(self):
        p = make_photo(self.dir, "race.jpg")
        with mock.patch.object(pygame_display_manager.Image, "open",
                               side_effect=OSError(errno.ENOENT, "gone")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("race.jpg", "file_missing")])

    def test_pair_with_one_garbage_partner(self):
        good = make_photo(self.dir, "g.jpg", portrait=True)
        bad = make_garbage(self.dir, "b.jpg", portrait=True)
        self.assertIs(self.display.display_photo([good, bad], "", 5), False)
        self.assertEqual(self.reasons(), [("b.jpg", "load_failed")])
        self.assertIs(self.display.display_photo([bad, good], "", 5), False)
        self.assertEqual(self.reasons(), [("b.jpg", "load_failed")])

    def test_good_pair_true(self):
        a = make_photo(self.dir, "a.jpg", portrait=True)
        b = make_photo(self.dir, "b.jpg", portrait=True)
        self.assertIs(self.display.display_photo([a, b], "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_failures_reset_by_next_call(self):
        bad = make_garbage(self.dir, "bad.jpg")
        good = make_photo(self.dir, "ok.jpg")
        self.display.display_photo(bad, "", 5)
        self.assertEqual(len(self.display.last_display_failures), 1)
        self.assertIs(self.display.display_photo(good, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_overlay_error_after_good_decode_is_not_a_photo_failure(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_add_photo_overlays", side_effect=RuntimeError("overlay")):
            result = self.display.display_photo(p, "", 5)
        self.assertEqual(self.display.last_display_failures, [])
        self.assertIs(result, True)

    def test_stopped_overlay_error_not_a_photo_failure_in_pair(self):
        a = make_photo(self.dir, "a.jpg", portrait=True)
        b = make_photo(self.dir, "b.jpg", portrait=True)
        with mock.patch.object(self.display, "_refresh_stopped_overlay", side_effect=RuntimeError("x")):
            result = self.display.display_photo([a, b], "", 5)
        self.assertEqual(self.display.last_display_failures, [])
        self.assertIs(result, True)

    def test_error_message_still_shown_on_failure(self):
        p = make_garbage(self.dir, "bad.jpg")
        with mock.patch.object(self.display, "_display_error_message") as m:
            self.display.display_photo(p, "", 5)
        m.assert_called_once()

    def test_heif_without_support_is_unsupported(self):
        p = make_garbage(self.dir, "pic.heif")
        with mock.patch.object(pygame_display_manager, "HEIC_SUPPORTED", False):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("pic.heif", "unsupported")])

    def test_fade_out_error_does_not_abort_draw(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "fade_out", side_effect=RuntimeError("fade")):
            self.assertIs(self.display.display_photo(p, "", 5), True)
        self.assertEqual(self.display.last_display_failures, [])

    def test_end_video_error_does_not_escape(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_end_video", side_effect=RuntimeError("v")):
            self.assertIs(self.display.display_photo(p, "", 5), True)

    def test_reset_countdown_error_is_display_error(self):
        p = make_photo(self.dir, "ok.jpg")
        with mock.patch.object(self.display, "_reset_countdown_state", side_effect=RuntimeError("c")):
            self.assertIs(self.display.display_photo(p, "", 5), False)
        self.assertEqual(self.reasons(), [("ok.jpg", "display_error")])

    def test_bad_input_is_display_error_not_exception(self):
        for bad in (None, [make_photo(self.dir, "one.jpg")]):
            self.assertIs(self.display.display_photo(bad, "", 5), False)
            self.assertEqual(len(self.display.last_display_failures), 1)
            self.assertEqual(self.display.last_display_failures[0][1], "display_error")

    # ---- video -------------------------------------------------------------------------
    def test_video_missing_file_records_failure_with_video_dict(self):
        video = {"uuid": "v1", "path": str(self.dir / "nope.mov"), "media_type": "video"}
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v1", "file_missing")])
        self.assertIs(self.display.last_display_failures[0][0], video)

    def test_video_test_mode_is_reason_test(self):
        video = {"uuid": "v2", "path": str(self.dir / "x.mov"), "media_type": "video"}
        self.display._test_video_failure_mode = True
        self.display._test_failure_type = "load"
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v2", "test")])

    def test_video_failures_reset_each_call(self):
        video = {"uuid": "v3", "path": str(self.dir / "nope.mov")}
        self.display.display_video(video["path"], [], 5, None, video)
        self.assertEqual(len(self.display.last_display_failures), 1)
        with mock.patch.object(pygame_display_manager, "Video", side_effect=MemoryError()):
            self.display.display_video(video["path"], [], 5, None, video)
        self.assertEqual(self.reasons(), [("v3", "memory")])

    def test_video_on_vanished_mount_is_transient(self):
        video = {"uuid": "v4", "path": "/Volumes/NoSuchDrive_xyz/v.mov"}
        self.assertFalse(self.display.display_video(video["path"], [], 5, None, video))
        self.assertEqual(self.reasons(), [("v4", "transient")])

    def test_video_without_metadata_still_records(self):
        self.assertFalse(self.display.play_video(str(self.dir / "nope.mov"), 5))
        self.assertEqual(len(self.display.last_display_failures), 1)


DAYS = 86400.0


@unittest.skipUnless(HAVE_DEPS, "pygame/Pillow not installed")
class ControllerHealthIntegrationTests(unittest.TestCase):
    """Real controller + display manager + PhotoManager over generated JPEGs (SDL dummy)."""
    GOOD = 5

    @classmethod
    def setUpClass(cls):
        logging.disable(logging.CRITICAL)

    @classmethod
    def tearDownClass(cls):
        logging.disable(logging.NOTSET)

    def build(self, photos, **cfg_over):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.paths = PathConfig.create_for_testing(self.dir)
        self.cfg = SlideshowConfig(self.paths)
        settings = {"PHOTO_TIMER": 5, "show_countdown_timer": False, "voice_commands_enabled": False,
                    "TRANSITION_EFFECT": "cut", "PORTRAIT_PHOTO_PAIRING": False}
        settings.update(cfg_over)
        self.cfg.config.update(settings)
        self.pm = PhotoManager(self.cfg, self.paths)
        self.pm.photos_cache = [p(self.dir) if callable(p) else p for p in photos]
        self.display = PygameDisplayManager(self.cfg)
        self.c = SlideshowController(self.cfg, self.pm, self.display, self.paths)
        self.c.block_input = lambda reason: None
        self.c.unblock_input = lambda: None
        self.c.is_running = True
        self.c.is_playing = True
        self.now = [1_000_000.0]
        self.pm.photo_health._clock = lambda: self.now[0]
        self.addCleanup(self.cleanup)
        return self.c

    def cleanup(self):
        self.c.is_running = False
        if self.c.current_timer_manager:
            self.c.current_timer_manager.cancel_all_timers(wait_for_threads=False)
        if self.pm.played_log is not None:
            self.pm.played_log.close()
        pygame.quit()

    @staticmethod
    def good(i, portrait=False):
        return lambda d: make_photo(d, f"good{i}.jpg", portrait)

    @staticmethod
    def bad(i, portrait=False):
        return lambda d: make_garbage(d, f"bad{i}.jpg", portrait)

    def advance(self, n=1):
        res = []
        for _ in range(n):
            self.now[0] += 400          # past the per-photo strike cooldown
            res.append(self.c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT))
        return res

    def rows(self, where="1", args=()):
        log = self.pm.played_log
        log.flush(2.0)
        conn = sqlite3.connect(str(log.path))
        try:
            return conn.execute(f"SELECT uuid, outcome, kind, error, seconds, id FROM plays WHERE {where}",
                                args).fetchall()
        finally:
            conn.close()

    def shown_uuids(self):
        return [r[0] for r in self.rows("outcome='shown'")]

    # ---- recording ---------------------------------------------------------------------
    def test_shown_photo_is_logged(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        self.assertEqual(self.advance(3), [True] * 3)
        self.assertEqual(len(self.rows("outcome='shown' AND kind='photo'")), 3)
        total = sum((self.pm.photo_health._states[u]["show_count"] for u in self.pm.photo_health._states))
        self.assertEqual(total, 3)

    def test_corrupt_photo_is_skipped_and_logged(self):
        self.build([self.good(i) for i in range(self.GOOD)] + [self.bad(0)])
        for _ in range(20):
            self.assertEqual(self.advance(), [True])
            self.assertNotIn("bad0.jpg", [p["uuid"] for p in self.c.current_slide["photos"]])
        self.assertGreaterEqual(len(self.rows("uuid='bad0.jpg' AND outcome='load_failed'")), 1)
        self.assertEqual(self.rows("uuid='bad0.jpg' AND outcome='shown'"), [])
        self.assertGreaterEqual(len(set(self.shown_uuids())), 3)

    def test_failed_pair_partner_not_credited(self):
        self.build([self.bad(0, True), self.good(1, True)] + [self.good(i) for i in range(2, 6)],
                   PORTRAIT_PHOTO_PAIRING=True)
        calls = []
        def pick():
            calls.append(1)
            return 0 if len(calls) == 1 else 2 + len(calls) % 4
        self.pm.get_random_photo_index = pick
        self.pm.get_random_portrait_image_index = lambda: 1
        self.assertEqual(self.advance(), [True])
        self.assertEqual(len(self.rows("uuid='bad0.jpg' AND outcome='load_failed'")), 1)
        self.assertEqual(self.rows("uuid='good1.jpg'"), [])
        self.assertEqual(self.pm.photo_health.total_fails("good1.jpg"), 0)
        self.assertNotIn("good1.jpg", self.pm.photo_health._states)

    def test_pair_success_logs_each_partner_as_pair(self):
        self.build([self.good(0, True), self.good(1, True)], PORTRAIT_PHOTO_PAIRING=True)
        self.assertEqual(self.advance(), [True])
        self.assertEqual(sorted(r[0] for r in self.rows("kind='pair'")), ["good0.jpg", "good1.jpg"])
        self.assertEqual(len(self.c._current_plays), 2)

    def test_exhausted_skips_schedule_retry_and_maintenance_advances(self):
        self.build([self.bad(i) for i in range(3)])
        self.assertIsNone(self.c._retry_advance_at)
        self.assertEqual(self.advance(), [False])
        self.assertIsNotNone(self.c._retry_advance_at)
        self.pm.photos_cache = [make_photo(self.dir, f"g{i}.jpg") for i in range(3)]
        self.c._retry_advance_at = time.monotonic() - 1
        self.c.periodic_maintenance(force=True)
        self.assertIsNone(self.c._retry_advance_at)
        self.assertIsNotNone(self.c.current_slide)
        self.assertEqual(len(self.rows("outcome='shown'")), 1)

    def test_retry_waits_while_paused_or_asleep(self):
        self.build([self.bad(0)])
        self.advance()
        self.pm.photos_cache = [make_photo(self.dir, "g.jpg")]
        self.c._retry_advance_at = time.monotonic() - 1
        self.c.is_paused = True
        self.c.periodic_maintenance(force=True)
        self.assertIsNotNone(self.c._retry_advance_at)
        self.c.is_paused = False
        self.c.is_asleep = True
        self.c._manual_sleep = True
        self.c.periodic_maintenance(force=True)
        self.assertIsNotNone(self.c._retry_advance_at)

    def test_retry_backoff_grows_and_success_resets(self):
        self.build([self.bad(i) for i in range(3)])
        delays = []
        for _ in range(5):
            self.advance()
            delays.append(self.c._retry_delay)
        self.assertEqual(delays, [5, 15, 60, 300, 300])
        self.assertAlmostEqual(self.c._retry_advance_at - time.monotonic(), 300, delta=5)
        self.pm.photos_cache = [make_photo(self.dir, "g.jpg")]
        self.c._retry_advance_at = time.monotonic() + 999
        self.assertEqual(self.advance(), [True])          # success clears the pending retry
        self.assertIsNone(self.c._retry_advance_at)
        self.pm.photos_cache = [make_garbage(self.dir, "b.jpg")]
        self.advance()
        self.assertEqual(self.c._retry_delay, 5)

    def test_outage_writes_bounded_rows(self):
        self.build([self.bad(i) for i in range(30)])
        self.advance(40)                                  # ~160 failed attempts
        failures = self.rows("outcome!='shown'")
        self.assertLessEqual(len(failures), 8, len(failures))
        self.assertGreaterEqual(len(failures), 1)

    def test_seconds_recorded_on_next_slide(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        self.advance()
        pid = self.c._current_plays[0][0]
        self.c._current_plays = [(pid, time.monotonic() - 42)]
        self.advance()
        seconds = [r[4] for r in self.rows("id=?", (pid,))]
        self.assertAlmostEqual(seconds[0], 42, delta=2)

    def test_sleep_closes_play_and_caps_seconds(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        self.advance()
        pid = self.c._current_plays[0][0]
        self.c._current_plays = [(pid, time.monotonic() - 99999)]
        self.c.enter_sleep(manual=True)
        self.assertEqual(self.c._current_plays, [])
        self.assertEqual(self.rows("id=?", (pid,))[0][4], 3600)

    def test_stop_finishes_play_closes_log_and_is_idempotent(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        self.advance()
        pid = self.c._current_plays[0][0]
        self.c._current_plays = [(pid, time.monotonic() - 7)]
        log = self.pm.played_log
        self.c.stop()
        self.c.stop()
        self.assertFalse(log.ok)
        conn = sqlite3.connect(str(log.path))
        try:
            self.assertAlmostEqual(conn.execute("SELECT seconds FROM plays WHERE id=?", (pid,)).fetchone()[0],
                                   7, delta=2)
        finally:
            conn.close()

    def test_vanished_mount_video_is_transient_never_quarantined(self):
        vid = {"uuid": "vol.mov", "filename": "vol.mov", "path": "/Volumes/NoSuchDrive_xyz/vol.mov",
               "media_type": "video", "orientation": "landscape", "needs_export": False}
        self.build([self.good(0), vid])
        slide = {"type": "video", "photos": [vid], "photo_indices": [1], "location_string": "",
                 "slide_timer": 5, "slide_id": 99}
        for _ in range(10):
            self.c._slide_failures = []
            self.assertFalse(self.c._display_video_content(slide))
            self.assertEqual(self.c._slide_failures[0][1], "transient")
            self.c._record_outcome(slide, False)
            self.advance()                      # interleave successes
        self.assertEqual(self.pm.photo_health.total_fails("vol.mov"), 0)
        self.assertFalse(self.pm.photo_health.is_excluded("vol.mov"))
        self.assertEqual(self.rows("uuid='vol.mov' AND outcome='file_missing'"), [])

    def test_video_fallback_reason_is_video_failed(self):
        self.build([self.good(0)])
        vid = {"uuid": "v.mov", "filename": "v.mov", "path": str(self.dir / "exists.mov"),
               "media_type": "video", "needs_export": False}
        Path(vid["path"]).write_bytes(b"x")
        slide = {"type": "video", "photos": [vid], "photo_indices": [0], "location_string": "",
                 "slide_timer": 5, "slide_id": 98}
        self.display.last_display_failures = []
        with mock.patch.object(self.display, "display_video", return_value=False):
            self.assertFalse(self.c._display_video_content(slide))
        self.assertEqual(self.c._slide_failures[0][1], "video_failed")

    def test_no_slide_determined_keeps_a_retry_pending(self):
        self.build([self.good(0)])
        with mock.patch.object(self.c, "_determine_next_slide", return_value=None):
            self.assertFalse(self.c.advance_slideshow(TriggerType.TIMER))
        self.assertIsNotNone(self.c._retry_advance_at)

    def test_stall_recovery_waits_for_pending_retry(self):
        self.build([self.good(0)])
        self.c._retry_advance_at = time.monotonic() + 100
        with mock.patch.object(self.c.health, "stalled", return_value=True), \
                mock.patch.object(self.c, "advance_slideshow") as adv:
            self.c.periodic_maintenance(force=True)
        adv.assert_not_called()
        self.c._retry_advance_at = None
        with mock.patch.object(self.c.health, "stalled", return_value=True), \
                mock.patch.object(self.c, "advance_slideshow") as adv:
            self.c.periodic_maintenance(force=True)
        adv.assert_called_once()

    def test_attach_health_is_idempotent(self):
        self.build([self.good(0)])
        log = self.pm.played_log
        before = len([t for t in threading.enumerate() if t.name == "PlayedLogWriter"])
        self.pm.attach_health(self.paths, self.cfg)
        self.assertIs(self.pm.played_log, log)
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "PlayedLogWriter"]), before)

    def test_neutral_reasons_shared_and_lazy_row_state(self):
        self.build([self.good(0)])
        del self.c.__dict__["_last_neutral_row"]
        slide = {"type": "landscape", "photos": [self.pm.photos_cache[0]]}
        self.c._slide_failures = [(self.pm.photos_cache[0], "shutdown", "bye")]
        self.c._record_outcome(slide, False)
        self.assertEqual(len(self.rows("outcome='shutdown'")), 1)

    def test_reinstate_due_inserts_once_per_probation(self):
        self.build([self.good(i) for i in range(4)])
        self.quarantine("good1.jpg")
        self.now[0] += 8 * DAYS
        self.pm.get_random_photo_index()
        self.pm._bag = [i for i in self.pm._bag if i != 1]
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 1)
        self.pm._bag = [i for i in self.pm._bag if i != 1]      # shown and consumed
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 0)   # same probation: no repeat
        self.assertNotIn(1, self.pm._bag)
        self.pm.photo_health._states["good1.jpg"]["quarantined_at"] += 1   # new episode
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 1)

    def test_played_log_ok_is_none_when_disabled(self):
        self.build([self.good(0)], PLAYED_LOG_ENABLED=False)
        self.assertIsNone(self.c._health_state()["played_log_ok"])

    # ---- exclusion ---------------------------------------------------------------------
    def quarantine(self, uuid):
        for _ in range(3):
            self.now[0] += 400
            self.pm.photo_health.note_failure(uuid, uuid, "load_failed", "x")
            self.pm.photo_health._consec_failed = 0
        self.assertTrue(self.pm.photo_health.is_excluded(uuid))

    def test_excluded_never_selected(self):
        self.build([self.good(i) for i in range(6)] + [self.good(6, True), self.good(7, True)])
        self.quarantine("good0.jpg")
        self.quarantine("good6.jpg")
        self.assertTrue(self.pm.is_excluded("good0.jpg"))
        self.assertFalse(self.pm.is_blocked("good0.jpg"))
        for smart in (True, False):
            self.cfg.config["SMART_SHUFFLE"] = smart
            for _ in range(200):
                self.assertNotEqual(self.pm.get_photo_by_index(self.pm.get_random_photo_index())["uuid"], "good0.jpg")
                self.assertEqual(self.pm.get_photo_by_index(self.pm.get_random_portrait_index())["uuid"], "good7.jpg")

    def test_everything_excluded_fallback_prefers_non_excluded(self):
        self.build([self.good(i) for i in range(3)])
        self.quarantine("good0.jpg")
        self.quarantine("good1.jpg")
        self.pm._bag = []
        for _ in range(30):
            self.assertEqual(self.pm._fallback_index(self.pm.photos_cache), 2)

    def test_on_this_day_skips_excluded(self):
        from datetime import datetime
        today = datetime.now()
        photos = []
        for i in range(2):
            photos.append(self.good(i))
        self.build(photos)
        self.pm.photos_cache = [dict(p, uuid=f"o{i}.jpg") for i, p in enumerate(self.pm.photos_cache)]
        for ph in self.pm.photos_cache:
            ph["date_taken"] = today.replace(year=today.year - 2)
        self.quarantine("o0.jpg")
        for _ in range(30):
            self.assertEqual(self.pm.get_on_this_day_index(), 1)

    def test_precomputed_candidate_rechecked_when_consumed(self):
        self.build([self.good(i) for i in range(4)])
        self.c._next_candidate = (0, "good0.jpg")
        self.quarantine("good0.jpg")
        for _ in range(20):
            photo, _ = self.c._get_random_photo()
            self.assertNotEqual(photo["uuid"], "good0.jpg")
            self.c._next_candidate = (0, "good0.jpg")

    def test_filtered_video_respects_exclusion(self):
        self.build([self.good(0), self.good(1)])
        self.pm.photos_cache = [dict(p, uuid=f"v{i}.jpg", media_type="video")
                                for i, p in enumerate(self.pm.photos_cache)]
        self.quarantine("v0.jpg")
        for _ in range(20):
            self.assertEqual(self.c._get_filtered_video()["uuid"], "v1.jpg")

    def test_reinstate_due_puts_probation_photos_back_in_bag(self):
        self.build([self.good(i) for i in range(4)])
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 0)       # nothing due: cheap no-op
        self.quarantine("good1.jpg")
        self.pm.get_random_photo_index()
        self.pm._bag = [i for i in self.pm._bag if i != 1]
        self.now[0] += 8 * DAYS
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 1)
        self.assertIn(1, self.pm._bag)
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 0)       # not duplicated

    def test_periodic_maintenance_calls_reinstate_due(self):
        self.build([self.good(i) for i in range(2)])
        with mock.patch.object(self.pm, "reinstate_due") as m:
            self.c.periodic_maintenance(force=True)
        m.assert_called()

    # ---- robustness ---------------------------------------------------------------------
    def test_record_outcome_bug_never_breaks_a_displayed_slide(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        with mock.patch.object(self.pm.photo_health, "note_success", side_effect=RuntimeError("boom")):
            self.assertEqual(self.advance(), [True])
        self.assertIsNotNone(self.c.current_timer_manager)
        self.assertIsNotNone(self.c.current_slide)

    def test_memory_error_is_recorded_without_a_strike(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        with mock.patch.object(self.display, "display_photo", side_effect=MemoryError("no")):
            self.assertEqual(self.advance(), [False])
        rows = self.rows("outcome='memory'")
        self.assertTrue(rows)
        self.assertEqual(self.pm.photo_health.counts(), {"quarantined": 0, "locked": 0})
        self.assertFalse(self.pm.photo_health.problems()["failing"])

    def test_display_failure_does_not_count_stats(self):
        self.build([self.bad(0)])
        self.advance()
        self.assertEqual(self.c.stats_photos_displayed, 0)

    # ---- export cache pruning, permissions, misc -------------------------------------------
    @staticmethod
    def _exportable(name, media="image"):
        """Export-backed photo whose exported file was pruned: needs_export False, osxphoto_object kept."""
        ext = ".jpg" if media == "image" else ".mov"
        return lambda d: {"uuid": name, "filename": name + ext, "path": str(d / "pruned" / (name + ext)),
                          "media_type": media, "orientation": "landscape", "width": 400, "height": 300,
                          "needs_export": False, "osxphoto_object": object()}

    def test_pruned_export_is_reexported_not_a_strike(self):
        photo = self._exportable("icloud1")
        self.build([self.good(0), photo])
        photo = self.pm.photos_cache[1]
        exports = []

        def fake_export(p):
            exports.append(p["uuid"])
            (self.dir / "pruned").mkdir(exist_ok=True)
            Image.new("RGB", (400, 300), (1, 2, 3)).save(p["path"], "JPEG")
            return p["path"]
        with mock.patch.object(self.pm, "_export_photo_temporarily", side_effect=fake_export):
            for _ in range(2):                        # export, prune (delete), display again
                self.assertIs(self.display.display_photo(photo, "", 5), True)
                os.remove(photo["path"])
        self.assertEqual(exports, ["icloud1", "icloud1"])
        self.assertEqual(self.display.last_display_failures, [])
        self.assertEqual(self.pm.photo_health.total_fails("icloud1"), 0)

    def test_pruned_export_reexport_failure_is_export_failed(self):
        photo = self._exportable("icloud2")
        self.build([self.good(0), photo])
        with mock.patch.object(self.pm, "_export_photo_temporarily", return_value=None):
            self.assertIs(self.display.display_photo(self.pm.photos_cache[1], "", 5), False)
        self.assertEqual([r for _, r, _ in self.display.last_display_failures], ["export_failed"])

    def test_pruned_video_export_is_reexported(self):
        vid = self._exportable("icloudv", "video")
        self.build([self.good(0), vid])
        vid = self.pm.photos_cache[1]
        slide = {"type": "video", "photos": [vid], "photo_indices": [1], "location_string": "",
                 "slide_timer": 5, "slide_id": 97}
        calls = []

        def fake_export(p):
            calls.append(1)
            (self.dir / "pruned").mkdir(exist_ok=True)
            Path(p["path"]).write_bytes(b"x")
            return p["path"]
        with mock.patch.object(self.pm, "_export_video_temporarily", side_effect=fake_export), \
                mock.patch.object(self.display, "display_video", return_value=True):
            self.c._slide_failures = []
            self.assertTrue(self.c._display_video_content(slide))
            os.remove(vid["path"])
            self.assertTrue(self.c._display_video_content(slide))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.c._slide_failures, [])

    def test_played_log_files_are_private(self):
        self.build([self.good(i) for i in range(3)])
        self.advance(2)
        self.pm.played_log.flush(2.0)
        base = str(self.pm.played_log.path)
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(base + suffix):
                self.assertEqual(os.stat(base + suffix).st_mode & 0o777, 0o600, suffix)
        self.assertTrue(os.path.exists(base))

    def test_unlock_drops_provisional_entries_so_outage_rollback_cannot_resurrect(self):
        self.build([self.good(0)])
        h = self.pm.photo_health
        for _ in range(3):
            self.now[0] += 400
            h.note_failure("u1", "u1", "load_failed", "x")
            h._consec_failed = 0          # keep these strikes without tripping the outage guard
        self.assertTrue(h.is_excluded("u1"))
        self.assertTrue(h.unlock("u1"))
        self.assertFalse(any(u == "u1" for u, _ in h._provisional))
        h._rollback_provisional()
        self.assertFalse(h.is_excluded("u1"))
        self.assertEqual(h._states["u1"]["status"], "ok")

    def test_overlay_uses_true_counts_beyond_the_list_cap(self):
        self.build([self.good(0)])
        h = self.pm.photo_health
        for i in range(205):
            st = h._state(f"q{i}", f"q{i}.jpg")
            st.update(status="locked", quarantined_at=1.0)
        self.c._stats_cache = None
        lines = self.c.health_overlay_lines()
        self.assertIn("locked 205", lines[4])
        self.assertLessEqual(len(self.c.get_stats()["locked"]), 200)

    def test_heartbeat_skips_state_when_not_due(self):
        self.build([self.good(0)])
        self.c.health.beat(force=True, **self.c._health_state())
        with mock.patch.object(self.pm.photo_health, "counts") as counts:
            self.c.periodic_maintenance(force=True)
        counts.assert_not_called()

    # ---- setup / settings ----------------------------------------------------------------
    def test_played_log_disabled_setting_runs_in_memory(self):
        self.build([self.good(i) for i in range(self.GOOD)], PLAYED_LOG_ENABLED=False)
        self.assertIsNone(self.pm.played_log)
        self.assertEqual(self.advance(3), [True] * 3)
        self.assertFalse(list(self.dir.glob(".photo_slideshow_played.db*")))
        self.assertEqual(sum(s["show_count"] for s in self.pm.photo_health._states.values()), 3)

    def test_health_file_contains_counts(self):
        self.build([self.good(i) for i in range(self.GOOD)])
        self.advance()
        self.quarantine("good0.jpg")
        self.c.health.beat(force=True, **self.c._health_state())
        data = json.loads(self.c.health.path.read_text())
        self.assertEqual(data["quarantined"], 1)
        self.assertEqual(data["locked"], 0)
        self.assertIs(data["played_log_ok"], True)
        self.assertEqual(data["plays_dropped"], 0)

    def test_attach_health_builds_real_log_at_cache_path(self):
        self.build([self.good(0)])
        self.assertIsNotNone(self.pm.played_log)
        self.assertEqual(self.pm.played_log.path, Path(self.paths.get_custom_path(".photo_slideshow_played.db", "cache")))
        self.assertTrue(self.pm.played_log.ok)
        self.assertEqual(self.pm.photo_health.strikes, 3)
        self.assertEqual(self.pm.photo_health.retry_days, 7)

    def test_bare_and_scratch_managers_create_no_db_and_no_thread(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        paths = PathConfig.create_for_testing(d)
        cfg = SlideshowConfig(paths)
        before = [t for t in threading.enumerate() if t.name == "PlayedLogWriter"]
        pm = PhotoManager(cfg, paths)
        scratch = pm._make_scratch_manager()
        for m in (pm, scratch):
            self.assertIsNone(m.played_log)
            self.assertFalse(m.photo_health.is_excluded("x"))
        self.assertEqual([t for t in threading.enumerate() if t.name == "PlayedLogWriter"], before)
        self.assertEqual([f.name for f in d.rglob("*") if f.name.endswith(".db")], [])

    def test_new_settings_validate(self):
        cfg = SlideshowConfig.__new__(SlideshowConfig)
        cases = {"PLAYED_LOG_ENABLED": ([True, False], [1, "yes", None]),
                 "PLAYED_LOG_RETENTION_DAYS": ([30, 365, 3650], [29, 3651, 0, -1, True, 1.5]),
                 "QUARANTINE_AFTER_FAILURES": ([1, 3, 10], [0, 11, -1, True]),
                 "QUARANTINE_RETRY_DAYS": ([1, 7, 90], [0, 91, -1, False])}
        for key, (good, bad) in cases.items():
            for v in good:
                self.assertTrue(cfg._validate_config_value(key, v), (key, v))
            for v in bad:
                self.assertFalse(cfg._validate_config_value(key, v), (key, v))
        for key in cases:
            self.assertIn(key, SlideshowConfig.DEFAULT_CONFIG)


@unittest.skipUnless(HAVE_DEPS, "pygame/Pillow not installed")
class HealthLifecycleTests(unittest.TestCase):
    """Deterministic end-to-end lifecycle: one fake clock, scripted selection, real controller,
    display, PhotoManager and RemoteServer."""
    _H = ControllerHealthIntegrationTests.__dict__
    setUpClass = classmethod(_H["setUpClass"].__func__)
    tearDownClass = classmethod(_H["tearDownClass"].__func__)
    build = _H["build"]
    cleanup = _H["cleanup"]
    good = _H["good"]
    bad = _H["bad"]
    rows = _H["rows"]
    del _H

    TOKEN = "t" * 32
    BAD = ("garbage-1", "deleted-2")

    def setUp(self):
        def gone(d):
            p = make_photo(d, "deleted.jpg")
            os.remove(p["path"])
            return dict(p, uuid=self.BAD[1])

        photos = [(lambda d, i=i: dict(make_photo(d, f"good{i}.jpg"), uuid=f"good-{i}")) for i in range(4)]
        photos.append(lambda d: dict(make_garbage(d, "garbage.jpg"), uuid=self.BAD[0]))
        photos.append(gone)
        self.build(photos)
        self.pm.played_log.flush(2.0)
        self.c._stats_clock = lambda: self.now[0]       # the 30 s stats cache follows the fake clock
        self.c._prefetch_upcoming_content = lambda: None   # selection happens on demand: no lookahead
        self.script = []
        orig = self.pm.get_random_photo_index
        by_uuid = {p["uuid"]: i for i, p in enumerate(self.pm.photos_cache)}

        def select():
            if self.script:
                return by_uuid[self.script.pop(0)]
            return orig()
        patcher = mock.patch.object(self.pm, "get_random_photo_index", side_effect=select)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.shown = []
        real_display = self.display.display_photo

        def spy(photo, *a, **kw):
            ok = real_display(photo, *a, **kw)
            self.shown.append((photo["uuid"], ok))
            return ok
        self.display.display_photo = spy
        self.srv = RemoteServer(self.c.submit_command, lambda: {}, self.TOKEN, "127.0.0.1", 0,
                                stats=self.c.get_stats)
        self.assertTrue(self.srv.start())
        self.addCleanup(self.srv.stop)

    def api_stats(self):
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.bound_port}/api/stats",
                                     headers={"X-Token": self.TOKEN})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def advance_one(self):
        """One advance; the fake clock moves between slides. The show must keep moving."""
        self.now[0] += 400
        before = self.c.current_slide
        self.assertTrue(self.c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT))
        self.assertIsNot(self.c.current_slide, before)
        for photo in self.c.current_slide["photos"]:
            self.assertNotIn(photo["uuid"], self.BAD)      # no failed slide stays current

    def round(self):
        """Each bad photo fails once, each followed by a good photo (the skip loop's next pick)."""
        self.script += [self.BAD[0], "good-0", self.BAD[1], "good-1"]
        self.advance_one()
        self.advance_one()
        self.assertEqual(self.script, [])

    def check_stats(self, quarantined, locked):
        health = self.pm.photo_health
        self.assertEqual(health.counts(), {"quarantined": quarantined, "locked": locked})
        for st in (self.c.get_stats(), self.api_stats()):
            self.assertEqual(len(st["quarantined"]), quarantined)
            self.assertEqual(len(st["locked"]), locked)
            self.assertEqual(len(st["failing"]), len(health.problems()["failing"]))
            self.assertEqual(st["library"], 6)

    def run_real_selection(self, n):
        """n slides through the real selector (script empty); returns uuids that were attempted."""
        start = len(self.shown)
        for _ in range(n):
            self.now[0] += 400
            self.assertTrue(self.c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT))
        return [u for u, _ in self.shown[start:]]

    def test_quarantine_retry_lock_lifecycle(self):
        health = self.pm.photo_health
        self.check_stats(0, 0)
        for n in range(3):
            self.round()
            self.check_stats(*((0, 0) if n < 2 else (2, 0)))
            if n == 0:
                self.assertEqual(len(health.problems()["failing"]), 2)
                self.assertEqual(len(self.api_stats()["failing"]), 2)
        for u in self.BAD:
            self.assertTrue(health.is_excluded(u))
            self.assertTrue(self.pm.is_excluded(u))
        # Quarantined photos are never selected, through the real selector, for many cycles.
        attempted = self.run_real_selection(30)
        self.assertFalse(set(attempted) & set(self.BAD), attempted)
        self.check_stats(2, 0)

        # +7 days: both are on probation and back in rotation.
        self.now[0] += 7 * DAYS + 1
        self.assertEqual(len(health.due_for_retry()), 2)
        self.check_stats(0, 0)                      # no longer excluded, so not "quarantined" now
        self.pm._bag = [i for i, p in enumerate(self.pm.photos_cache) if p["uuid"] not in self.BAD]
        self.assertEqual(self.pm.reinstate_due(min_interval=0), 2)
        self.assertTrue({i for i, p in enumerate(self.pm.photos_cache) if p["uuid"] in self.BAD}
                        <= set(self.pm._bag))
        for _ in range(3):
            self.round()
        for u in self.BAD:
            self.assertEqual(health._states[u]["status"], "locked")
        self.check_stats(0, 2)
        attempted = self.run_real_selection(30)
        self.assertFalse(set(attempted) & set(self.BAD), attempted)

        # Unlock through the controller command path: back in rotation, once, within a cycle.
        self.c.submit_command("unlock", self.BAD[0])
        self.assertEqual(self.c.process_pending_commands(), 1)
        self.check_stats(0, 1)
        self.assertFalse(health.is_excluded(self.BAD[0]))
        idx = next(i for i, p in enumerate(self.pm.photos_cache) if p["uuid"] == self.BAD[0])
        self.assertEqual(self.pm._bag.count(idx), 1)
        attempted = self.run_real_selection(len(self.pm.photos_cache) + 2)
        self.assertIn(self.BAD[0], attempted)
        self.assertNotIn(self.BAD[1], attempted)
        self.check_stats(*(lambda c: (c["quarantined"], c["locked"]))(health.counts()))

    def test_outage_does_not_quarantine(self):
        """A real outage: every file vanishes, so every display records file_missing."""
        health = self.pm.photo_health
        paths = [p["path"] for p in self.pm.photos_cache]
        saved = {p: Path(p).read_bytes() for p in paths if os.path.exists(p)}
        for p in saved:
            os.remove(p)
        calls = []
        real = health.note_failure

        def spy(*a, **kw):
            calls.append(a)
            return real(*a, **kw)
        with mock.patch.object(health, "note_failure", side_effect=spy):
            for _ in range(50):
                self.now[0] += 400
                self.c.advance_slideshow(TriggerType.KEY_NEXT, Direction.NEXT)
        self.assertGreaterEqual(len(calls), 50)
        self.assertTrue(all(a[2] == "file_missing" for a in calls))
        problems = health.problems()
        self.assertEqual((problems["quarantined"], problems["locked"]), ([], []))
        self.assertEqual(health.counts(), {"quarantined": 0, "locked": 0})
        for st in health._states.values():
            self.assertLessEqual(st["fail_streak"], 2)       # nobody reached the strike limit
        self.assertLessEqual(len(self.rows("outcome!='shown'")), 12)
        # Recovery: the files are back, the show resumes and nothing is excluded.
        for p, data in saved.items():
            Path(p).write_bytes(data)
        self.script += ["good-0", "good-1", "good-2"]
        for _ in range(3):
            self.advance_one()
        self.assertEqual(health.counts(), {"quarantined": 0, "locked": 0})
        self.assertEqual(health.problems()["quarantined"], [])

    def test_recent_shuffle_end_to_end(self):
        from datetime import datetime, timedelta
        now = datetime(2026, 6, 1, 12, 0)
        self.pm._now = lambda: now
        cache = self.pm.photos_cache
        for i, p in enumerate(cache):
            p["date_taken"] = now - timedelta(days=(2 if i < 2 else 400 + i))
        self.pm._bag = []
        counts = {}
        cycles = 12
        for _ in range(cycles):
            for _ in range(len(cache) + 4):          # one bag cycle: 4 + 2 * 3 = 10 entries
                idx = self.pm.get_random_photo_index()
                u = cache[idx]["uuid"]
                counts[u] = counts.get(u, 0) + 1
        recent = sum(counts.get(cache[i]["uuid"], 0) for i in range(2)) / 2
        older = sum(counts.get(cache[i]["uuid"], 0) for i in range(2, 4)) / 2
        self.assertAlmostEqual(recent / older, 3.0, delta=0.5)


if __name__ == "__main__":
    unittest.main()
