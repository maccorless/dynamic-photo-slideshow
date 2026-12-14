"""Headless end-to-end test: the REAL controller + pygame display manager + photo manager,
driven against a fake library of generated JPEGs, using SDL's dummy video/audio drivers.
No screen, Photos library, or network is needed."""
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import pygame
    from PIL import Image
    HAVE_DEPS = True
except ImportError:                       # e.g. a minimal CI image
    HAVE_DEPS = False

if HAVE_DEPS:
    from config import SlideshowConfig
    from path_config import PathConfig
    from photo_manager import PhotoManager
    from pygame_display_manager import PygameDisplayManager
    from slideshow_controller import SlideshowController, TriggerType, Direction


def make_library(folder: Path, landscape=6, portrait=4):
    photos = []
    for i in range(landscape + portrait):
        is_portrait = i >= landscape
        size = (300, 400) if is_portrait else (400, 300)
        path = folder / f"img{i}.jpg"
        Image.new("RGB", size, (40 + i * 15, 90, 200 - i * 10)).save(path, "JPEG")
        photos.append({"uuid": f"u{i}", "filename": path.name, "path": str(path), "media_type": "image",
                       "orientation": "portrait" if is_portrait else "landscape",
                       "width": size[0], "height": size[1], "date_taken": None, "date": None,
                       "needs_export": False})
    return photos


@unittest.skipUnless(HAVE_DEPS, "pygame/Pillow not installed")
class HeadlessSlideshowTests(unittest.TestCase):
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
        for k, v in {"PHOTO_TIMER": 3, "show_countdown_timer": False, "voice_commands_enabled": False,
                     "TRANSITION_EFFECT": "cut", "PORTRAIT_PHOTO_PAIRING": True}.items():
            self.cfg.config[k] = v
        self.pm = PhotoManager(self.cfg, self.paths)
        self.pm.photos_cache = make_library(self.dir)
        self.display = PygameDisplayManager(self.cfg)
        self.c = SlideshowController(self.cfg, self.pm, self.display, self.paths)
        self.blocked_log = []
        self.c.block_input = lambda reason: self.blocked_log.append(("block", reason))
        self.c.unblock_input = lambda: self.blocked_log.append(("unblock", None))
        self.c.is_running = True
        self.c.is_playing = True

    def tearDown(self):
        try:
            self.c.is_running = False
            if self.c.current_timer_manager:
                self.c.current_timer_manager.cancel_all_timers(wait_for_threads=False)
            pygame.quit()
        finally:
            pass

    def show_next(self, direction=Direction.NEXT, trigger=TriggerType.KEY_NEXT):
        return self.c.advance_slideshow(trigger, direction)

    def assert_input_balanced(self):
        kinds = [k for k, _ in self.blocked_log]
        self.assertEqual(kinds.count("block"), kinds.count("unblock"), "input left blocked")

    def uuids(self):
        return [p["uuid"] for p in (self.c.current_slide or {}).get("photos", [])]

    # ---- navigation ------------------------------------------------------------------------
    def test_first_slide_then_forward_and_back_return_the_same_slides(self):
        self.assertTrue(self.c.advance_slideshow(TriggerType.STARTUP, Direction.NEXT))
        first = self.uuids()
        self.assertTrue(first)
        self.assertTrue(self.show_next())
        second = self.uuids()
        self.assertTrue(self.show_next())
        third = self.uuids()
        self.assertTrue(self.show_next(Direction.PREVIOUS, TriggerType.KEY_PREVIOUS))
        self.assertEqual(self.uuids(), second)
        self.assertTrue(self.show_next(Direction.PREVIOUS, TriggerType.KEY_PREVIOUS))
        self.assertEqual(self.uuids(), first)
        self.assertTrue(self.show_next())            # forward again replays history in order
        self.assertEqual(self.uuids(), second)
        self.assertNotEqual(third, [])
        self.assert_input_balanced()

    def test_back_at_the_oldest_slide_does_not_lock_input(self):
        self.c.advance_slideshow(TriggerType.STARTUP, Direction.NEXT)
        self.assertFalse(self.show_next(Direction.PREVIOUS, TriggerType.KEY_PREVIOUS))
        self.assert_input_balanced()
        self.assertTrue(self.show_next())            # and navigation still works afterwards

    def test_no_photo_repeats_before_the_library_is_exhausted(self):
        seen = []
        for _ in range(30):
            self.show_next()
            seen.extend(self.uuids())
        self.assertGreaterEqual(len(set(seen)), 10)  # all 10 photos appeared across 30 slides
        # within the first full cycle (10 photos, some shown as pairs) nothing repeats:
        cycle, total = [], set()
        for u in seen:
            if u in total:
                break
            total.add(u); cycle.append(u)
        self.assertEqual(len(cycle), 10, f"photo repeated before the cycle ended: {cycle}")

    def test_many_rapid_navigations_stay_consistent(self):
        for i in range(60):
            direction = Direction.PREVIOUS if i % 5 == 4 else Direction.NEXT
            self.show_next(direction)
            self.assertTrue(len(self.c.slide_history) <= self.c.max_history)
        self.assert_input_balanced()

    # ---- pause / resume --------------------------------------------------------------------
    def test_pause_and_resume_keep_the_same_slide_and_timer_running(self):
        self.show_next()
        slide = self.uuids()
        self.c.toggle_pause()
        self.assertTrue(self.c.is_paused)
        self.assertIsNotNone(self.c.paused_remaining_time)
        self.c.toggle_pause()
        self.assertFalse(self.c.is_paused)
        self.assertEqual(self.uuids(), slide)
        self.assertTrue(self.c.current_timer_manager.is_active)
        self.assert_input_balanced()

    def test_timer_expiry_while_paused_resumes_to_a_new_slide(self):
        """The regression behind the 'resume stalls forever on a photo' bug."""
        self.show_next()
        self.c.toggle_pause()
        self.c.paused_remaining_time = 0.0           # slide's time ran out while paused
        self.c.timer_advance_requested = False
        self.c.toggle_pause()
        self.assertTrue(self.c.timer_advance_requested, "photo never advanced after resume")

    def test_paused_slideshow_ignores_timer_ticks_but_accepts_user_navigation(self):
        self.show_next()
        self.c.toggle_pause()
        before = self.uuids()
        self.assertFalse(self.show_next(trigger=TriggerType.TIMER))
        self.assertEqual(self.uuids(), before)
        self.assertTrue(self.show_next(trigger=TriggerType.KEY_NEXT))
        self.assert_input_balanced()

    def test_slide_timer_fires_and_requests_an_advance(self):
        self.cfg.config["PHOTO_TIMER"] = 1
        self.show_next()
        deadline = time.time() + 3
        while not self.c.timer_advance_requested and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.c.timer_advance_requested)

    # ---- never show again ------------------------------------------------------------------
    def test_block_current_slide_never_returns(self):
        self.show_next()
        victim = self.uuids()
        self.assertGreaterEqual(self.c.block_current_slide(), 1)
        self.assertNotEqual(self.uuids(), victim)
        for _ in range(40):
            self.show_next()
            self.assertFalse(set(self.uuids()) & set(victim), "blocked photo came back")
        self.assertEqual(self.c.undo_last_block(), len(victim))

    def test_x_and_u_keys(self):
        class Key:
            def __init__(self, k): self.keysym = k
        self.show_next()
        victim = self.uuids()
        self.c._handle_key_event(Key("x"))
        self.assertTrue(set(victim) <= self.pm.blocklist.uuids())
        self.c._handle_key_event(Key("u"))
        self.assertFalse(set(victim) & self.pm.blocklist.uuids())

    # ---- sleep ---------------------------------------------------------------------------------
    def screen_is_black(self):
        surf = pygame.display.get_surface()
        w, h = surf.get_size()
        return all(surf.get_at((x, y))[:3] == (0, 0, 0)
                   for x in range(0, w, max(1, w // 7)) for y in range(0, h, max(1, h // 7)))

    def test_sleep_blanks_the_screen_and_wake_shows_a_new_slide(self):
        self.show_next()
        before = self.uuids()
        self.c.enter_sleep(manual=True)
        self.assertTrue(self.c.is_asleep)
        self.assertTrue(self.screen_is_black())
        self.assertFalse(self.c.is_playing)
        self.assertFalse(self.show_next(trigger=TriggerType.TIMER))     # timer ticks ignored
        self.assertTrue(self.screen_is_black())
        self.c.wake(manual=True)
        self.assertFalse(self.c.is_asleep)
        self.assertTrue(self.c.is_playing)
        self.assertFalse(self.screen_is_black())
        self.assertTrue(self.uuids())
        self.assert_input_balanced()

    def test_user_input_while_asleep_wakes_the_frame(self):
        self.show_next()
        self.c.enter_sleep(manual=True)
        self.assertTrue(self.show_next(trigger=TriggerType.KEY_NEXT))
        self.assertFalse(self.c.is_asleep)
        self.assertFalse(self.screen_is_black())

    # ---- overlays are drawn on the main thread only -----------------------------------------------
    def corner_pixels(self):
        surf = pygame.display.get_surface()
        r = pygame.Rect(surf.get_width() - 420, 0, 420, 130)
        return surf.subsurface(r).copy()

    def test_countdown_set_from_a_thread_is_drawn_by_the_main_thread_and_restores_the_photo(self):
        import threading
        self.cfg.config["show_countdown_timer"] = True
        self.show_next()
        self.c.current_timer_manager.cancel_all_timers(wait_for_threads=True)   # no real timer noise
        d = self.display
        d._pending_countdown = None
        d.tick_overlays()
        clean = pygame.image.tobytes(self.corner_pixels(), "RGB")
        flips = []
        real_flip = pygame.display.flip
        pygame.display.flip = lambda: flips.append(threading.current_thread()) or real_flip()
        try:
            t = threading.Thread(target=lambda: d.show_countdown(4)); t.start(); t.join()
            self.assertEqual(flips, [], "a background thread drew to the screen")
            self.assertTrue(d.tick_overlays())
            self.assertEqual(flips, [threading.main_thread()])
            self.assertNotEqual(pygame.image.tobytes(self.corner_pixels(), "RGB"), clean)
            self.assertFalse(d.tick_overlays())            # unchanged: no redundant redraw
            d.clear_countdown_timer()
            self.assertTrue(d.tick_overlays())
            self.assertEqual(pygame.image.tobytes(self.corner_pixels(), "RGB"), clean,
                             "clearing the countdown left a patch on the photo")
        finally:
            pygame.display.flip = real_flip

    def test_voice_overlay_appears_then_expires_without_a_timer_thread(self):
        import threading
        self.show_next(); d = self.display
        self.c.current_timer_manager.cancel_all_timers(wait_for_threads=True)
        d._pending_countdown = None
        d.tick_overlays()
        clean = pygame.image.tobytes(self.corner_pixels(), "RGB")
        before = threading.active_count()
        d.show_voice_command_overlay("next")
        self.assertEqual(threading.active_count(), before)
        self.assertTrue(d.tick_overlays())
        self.assertNotEqual(pygame.image.tobytes(self.corner_pixels(), "RGB"), clean)
        d._voice_overlay_until = 0                         # time passes
        self.assertTrue(d.tick_overlays())
        self.assertEqual(pygame.image.tobytes(self.corner_pixels(), "RGB"), clean)

    # ---- commands / status ----------------------------------------------------------------------
    def test_remote_commands_drive_the_real_controller(self):
        self.show_next()
        for cmd in ("next", "next", "back", "pause", "resume", "block", "unblock"):
            self.assertTrue(self.c.submit_command(cmd))
        self.assertEqual(self.c.process_pending_commands(), 7)
        st = self.c.get_status()
        self.assertEqual(st["photo_count"], 10)
        self.assertTrue(st["current"]["filename"])
        self.assert_input_balanced()

    def test_health_counts_slides_and_writes_a_heartbeat(self):
        for _ in range(3):
            self.show_next()
        self.assertEqual(self.c.health.slides_shown, 3)
        self.c.periodic_maintenance(force=True)
        self.assertTrue(self.c.health.path.exists())

    def test_failed_slide_is_skipped_once(self):
        self.show_next()
        bad = self.pm.photos_cache[0]
        os.unlink(bad["path"])                        # a photo whose file vanished
        for _ in range(25):
            self.assertTrue(self.show_next(), "slideshow got stuck on a missing file")
        self.assert_input_balanced()


if __name__ == "__main__":
    unittest.main()
