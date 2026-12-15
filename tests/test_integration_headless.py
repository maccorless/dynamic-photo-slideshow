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
    from settings_manager import SettingsManager
    from main_pygame import PygameSlideshowController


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
            for w in getattr(self, "_extra_windows", []):
                if w.is_open():
                    w.hide()
            self.c.is_running = False
            if self.c.current_timer_manager:
                self.c.current_timer_manager.cancel_all_timers(wait_for_threads=False)
            log = getattr(self.pm, "played_log", None)
            if log is not None:
                log.close()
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

    # ---- Settings window ------------------------------------------------------------------------
    def open_settings(self):
        sm = SettingsManager(schema_path=str(Path(__file__).resolve().parent.parent / "config_schema.json"),
                             config_path=str(self.cfg.config_path))
        self.display.set_controller(self.c, sm)
        app = PygameSlideshowController(self.cfg, self.pm, self.display, self.paths)
        app.controller = self.c
        return app, sm

    def ev(self, kind, **kw):
        return pygame.event.Event(kind, **kw)

    def test_settings_blocks_slideshow_input_but_lets_quit_through(self):
        self.show_next()
        app, _ = self.open_settings()
        app._open_settings()
        self.assertTrue(self.display.is_settings_open())
        pygame.event.clear()
        for e in (self.ev(pygame.MOUSEBUTTONDOWN, pos=(5, 5), button=1), self.ev(pygame.MOUSEWHEEL, x=0, y=1),
                  self.ev(pygame.KEYDOWN, key=pygame.K_s, mod=pygame.KMOD_META, unicode="s"),
                  self.ev(pygame.QUIT)):
            pygame.event.post(e)
        passed = self.display.handle_events()
        self.assertEqual([e.type for e in passed], [pygame.QUIT])

    def test_closing_settings_resumes_only_if_it_paused_the_show(self):
        self.show_next()
        app, _ = self.open_settings()
        app._open_settings()                                   # was playing: Settings pauses it
        self.assertTrue(self.c.is_paused)
        self.display.settings_window.hide()
        self.assertFalse(self.c.is_paused, "show should resume after Settings")
        self.c.toggle_pause()                                  # user pauses on purpose
        app._open_settings()
        self.display.settings_window.hide()
        self.assertTrue(self.c.is_paused, "closing Settings resumed a show the user had paused")

    def test_settings_dimming_does_not_accumulate_and_close_restores_the_slide(self):
        self.show_next()
        app, _ = self.open_settings()
        surf = pygame.display.get_surface()
        w_, h_ = surf.get_size()
        # a bright, visible pixel of the slide that lies outside the settings window
        probe = max(((x, y) for x in range(2, 80, 7) for y in range(2, h_, 41)),
                    key=lambda p: sum(surf.get_at(p)[:3]))
        original = surf.get_at(probe)[:3]
        self.assertTrue(any(original), "test slide has no visible pixel at the probe")
        shown_before = pygame.image.tobytes(surf, "RGB")
        app._open_settings()
        w = self.display.settings_window
        w.update(0.016); w.draw()
        first = surf.get_at(probe)[:3]
        for _ in range(30):
            w.update(0.016); w.draw()
        self.assertEqual(surf.get_at(probe)[:3], first, "dimming accumulates every frame")
        self.assertTrue(any(first), "slide went black behind Settings")
        self.assertLess(sum(first), sum(original))             # but it is dimmed
        w.hide()
        self.assertEqual(surf.get_at(probe)[:3], original, "slide not restored after closing Settings")

    def test_bad_input_is_reported_in_the_window_and_value_restored(self):
        self.show_next()
        app, sm = self.open_settings()
        app._open_settings()
        w = self.display.settings_window
        entry = next(wd for wd in w.setting_widgets.values()
                     if getattr(wd, "setting_name", "") == "PHOTO_TIMER")
        old = sm.get_setting(entry.setting_group, "PHOTO_TIMER")
        entry.set_text("99999999"); w._handle_integer_change(entry)
        self.assertEqual(sm.get_setting(entry.setting_group, "PHOTO_TIMER"), old)
        self.assertEqual(entry.get_text(), str(old))
        self.assertIn("use", w.status_label.text)
        entry.set_text("abc"); w._handle_integer_change(entry)
        self.assertIn("whole number", w.status_label.text)

    def test_filter_reload_result_is_applied_on_the_main_thread_and_empty_is_refused(self):
        self.show_next(); self.show_next()
        self.assertGreater(len(self.c.slide_history), 0)
        self.assertFalse(self.pm.stage_replacement([]))        # empty filter result: keep what we have
        self.assertIsNone(self.pm.apply_staged())
        self.assertEqual(self.pm.get_photo_count(), 10)
        import threading
        t = threading.Thread(target=lambda: self.pm.stage_replacement(make_library(self.dir / "x", 2, 1)
                                                                      if (self.dir / "x").mkdir() is None else []))
        t.start(); t.join()
        self.assertEqual(self.pm.get_photo_count(), 10, "cache changed off the main thread")
        self.c.periodic_maintenance(force=True)
        self.assertEqual(self.pm.get_photo_count(), 3)
        self.assertEqual(self.c.slide_history, [])
        self.assertTrue(self.show_next())                      # and the show carries on

    def test_filter_reload_uses_the_full_loader_and_never_touches_the_live_cache(self):
        """Changing a filter must reload album + filters exactly like startup (album-only photos
        survive), via a scratch manager, never writing the live cache from the reload thread."""
        import time
        self.show_next()
        app, sm = self.open_settings()
        app._open_settings()
        w = self.display.settings_window
        full = make_library(self.dir / "full", 3, 1) if (self.dir / "full").mkdir() is None else []

        class Scratch:
            def load_photos(self_inner):
                return full
        calls = []
        self.pm._make_scratch_manager = lambda: (calls.append(1), Scratch())[1]
        live = self.pm.photos_cache
        w._reload_photos_with_new_filters()
        deadline = time.time() + 3
        while self.pm._staged_cache is None and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(calls, [1], "reload must go through the scratch manager's full load_photos()")
        self.assertIs(self.pm.photos_cache, live, "live cache replaced from the reload thread")
        self.assertEqual(self.pm.get_photo_count(), 10)
        self.c.periodic_maintenance(force=True)
        self.assertEqual(self.pm.get_photo_count(), 4)

    def test_last_check_shows_a_date_and_time_once_the_library_was_queried(self):
        self.assertIsNone(self.pm.get_last_refresh_check())
        self.show_next()
        app, sm = self.open_settings(); app._open_settings()
        self.display.settings_window.hide()
        self.pm.mark_library_checked()
        stamp = self.pm.get_last_refresh_check()
        self.assertIsNotNone(stamp)
        app._open_settings()
        labels = []
        def walk(c):
            for e in getattr(c, "elements", []) or []:
                labels.append(getattr(e, "text", "") or "")
                walk(e)
        walk(self.display.settings_window.manager.get_root_container())
        line = next((t for t in labels if "last check:" in t), "")
        self.assertIn(str(stamp.year), line)
        self.assertNotIn("at startup", line)
        self.assertRegex(line, r"last check: [A-Z][a-z]{2} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M")

    def test_picker_diagnostics_describe_the_state_and_never_raise(self):
        self.show_next()
        line = self.c._picker_diagnostics()
        self.assertIn(f"photos={len(self.pm.photos_cache)}", line)
        for part in ("bag=", "last_pick=", "candidate=", "staged="):
            self.assertIn(part, line)
        self.pm.photos_cache = None
        self.assertIn("photos=None", self.c._picker_diagnostics())
        self.c.photo_manager = None
        self.assertIsInstance(self.c._picker_diagnostics(), str)

    def test_unanalyzed_window_setting_is_in_the_filters_tab_and_applies_live(self):
        self.show_next()
        app, sm = self.open_settings()
        app._open_settings()
        w = self.display.settings_window
        entry = next(wd for wd in w.setting_widgets.values()
                     if getattr(wd, "setting_name", "") == "include_unanalyzed_recent_days")
        self.assertEqual(entry.setting_group, "filters")
        entry.set_text("14"); w._handle_integer_change(entry)
        self.assertEqual(sm.get_setting("filters", "include_unanalyzed_recent_days"), 14)
        self.assertEqual(self.c.config.get("include_unanalyzed_recent_days"), 14)
        self.assertTrue(w._filter_reload_pending)
        entry.set_text("366"); w._handle_integer_change(entry)        # above the allowed maximum
        self.assertEqual(sm.get_setting("filters", "include_unanalyzed_recent_days"), 14)

    # ---- Settings window layout (sidebar, rows, footer) -------------------------------------------
    def settings_at(self, size):
        """A Settings window on an off-screen surface of the given size (real schema/config)."""
        from settings_window import SettingsWindow
        _, sm = self.open_settings()
        surf = pygame.Surface(size)
        surf.fill((90, 120, 160))
        w = SettingsWindow(surf, sm, self.c)
        w.show()
        self._extra_windows = getattr(self, "_extra_windows", []) + [w]   # closed in tearDown
        return w, sm

    def test_sidebar_has_one_button_per_group_and_each_shows_only_its_settings(self):
        import pygame_gui
        w, sm = self.settings_at((1024, 768))
        groups = list(sm.get_schema()["schema"])
        self.assertEqual(list(w.nav_buttons), groups)
        for group in groups:
            # select the page the way a click on the sidebar does
            w.handle_event(self.ev(pygame_gui.UI_BUTTON_PRESSED, ui_element=w.nav_buttons[group]))
            self.assertEqual(w.current_group, group)
            label = sm.get_schema()["schema"][group]["label"]
            self.assertEqual(w.page_title.text, label)
            for name, btn in w.nav_buttons.items():
                self.assertIn("#nav_selected" if name == group else "#nav_button", btn.object_ids)
            for key, widget in w.setting_widgets.items():
                self.assertEqual(bool(widget.visible), key.startswith(group + "."), key)
            expected = {f"{group}.{s}" for s in sm.get_schema()["schema"][group]["settings"]}
            self.assertTrue(expected <= set(w.setting_widgets), f"{group}: missing widgets")
        # Up/Down step through the pages when no text field has focus
        w.select_group(groups[0])
        w.handle_event(self.ev(pygame.KEYDOWN, key=pygame.K_DOWN, mod=0, unicode=""))
        self.assertEqual(w.current_group, groups[1])
        w.handle_event(self.ev(pygame.KEYDOWN, key=pygame.K_UP, mod=0, unicode=""))
        self.assertEqual(w.current_group, groups[0])

    def test_toggle_flips_the_setting_and_shows_its_state_in_plain_text(self):
        import pygame_gui
        w, sm = self.settings_at((1024, 768))
        toggle = w.setting_widgets["display.show_date_overlay"]
        start = sm.get_setting("display", "show_date_overlay")
        for expected in (not start, start):
            w.handle_event(self.ev(pygame_gui.UI_BUTTON_PRESSED, ui_element=toggle))
            self.assertEqual(sm.get_setting("display", "show_date_overlay"), expected)
            self.assertEqual(self.c.config.get("show_date_overlay"), expected)
            self.assertEqual(toggle.text, "On" if expected else "Off")
            self.assertIn("#toggle_on" if expected else "#toggle_off", toggle.object_ids)
        for key, widget in w.setting_widgets.items():          # no glyphs the font may lack
            if widget.setting_type == "boolean":
                self.assertIn(widget.text, ("On", "Off"), key)

    def test_every_page_renders_without_label_warnings_and_the_footer_fits(self):
        import warnings
        for size in ((1024, 768), (1440, 900)):
            with self.subTest(size=size), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                w, _ = self.settings_at(size)
                for group in list(w.pages):
                    w.select_group(group)
                    w.update(0.05); w.draw()
                w._notify("Slideshow Interval: use 1 to 86400 (kept 10)")
                w.update(0.05); w.draw()
                too_small = [str(c.message) for c in caught if "Label Rect is too small" in str(c.message)]
                self.assertEqual(too_small, [])
                screen = pygame.Rect(0, 0, *size)
                win = w.window.rect
                self.assertTrue(screen.contains(win), f"window {win} outside the screen")
                self.assertLessEqual(win.width, 1100); self.assertLessEqual(win.height, 760)
                for el in (w.done_button, w.status_label):
                    self.assertTrue(win.contains(el.rect), f"{el.rect} not inside the window {win}")
                self.assertEqual(w.done_button.text, "Done")
                for page in w.pages.values():
                    self.assertLessEqual(page.rect.bottom, w.done_button.rect.top)
                w.hide()

    def test_rows_show_description_unit_and_restart_tag(self):
        w, sm = self.settings_at((1024, 768))
        for group, gd in sm.get_schema()["schema"].items():
            for name, s in gd["settings"].items():
                parts = w.row_parts[f"{group}.{name}"]
                self.assertEqual(parts["title"].text, s["label"])
                shown = " ".join(lbl.text for lbl in parts["desc"])
                self.assertEqual(shown.split(), s["description"].split(), f"{name}: description")
                if s.get("unit") and s["type"] in ("integer", "float"):
                    self.assertEqual(parts["unit"].text, s["unit"])
                self.assertEqual("tag" in parts, bool(s.get("requires_restart")), name)
                if "tag" in parts:
                    self.assertEqual(parts["tag"].text, "Restart needed")
                    self.assertFalse(parts["title"].text.endswith("*"))

    def test_done_and_escape_close_the_window(self):
        import pygame_gui
        w, _ = self.settings_at((1024, 768))
        w.handle_event(self.ev(pygame_gui.UI_BUTTON_PRESSED, ui_element=w.done_button))
        self.assertFalse(w.is_open())
        w.show()
        w.handle_event(self.ev(pygame.KEYDOWN, key=pygame.K_ESCAPE, mod=0, unicode="\x1b"))
        self.assertFalse(w.is_open())

    # ---- video: non-blocking playback ------------------------------------------------------------
    def make_clip(self, seconds=2.0):
        try:
            import cv2, numpy as np
        except ImportError:
            self.skipTest("opencv not installed")
        path = str(self.dir / f"clip{seconds}.mp4")
        w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 15, (320, 240))
        for i in range(int(15 * seconds)):
            frame = np.zeros((240, 320, 3), np.uint8); frame[:] = (30 + i * 3 % 200, 80, 160); w.write(frame)
        w.release()
        import shutil
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("ffmpeg/ffprobe not installed (pyvidplayer2 needs them)")
        return path

    def run_ticks(self, until, timeout=10):
        deadline = time.time() + timeout
        while not until() and time.time() < deadline:
            self.display.tick_video(); time.sleep(0.03)
        return until()

    def test_video_starts_without_blocking_and_completes_exactly_once(self):
        clip = self.make_clip(2.0)
        done = []
        t0 = time.time()
        self.assertTrue(self.display.play_video(clip, 3, lambda: done.append(1)))
        self.assertLess(time.time() - t0, 1.0, "play_video blocked until the video ended")
        self.assertTrue(self.display.video_playing)
        self.assertTrue(self.run_ticks(lambda: done))
        self.assertEqual(done, [1])
        self.assertFalse(self.display.video_playing)
        self.assertIsNone(self.display.current_video)
        self.display.tick_video(); self.assertEqual(done, [1])      # nothing fires twice

    def test_main_loop_keeps_serving_input_while_a_video_plays(self):
        clip = self.make_clip(2.0)
        self.show_next()
        self.display.play_video(clip, 6, None)
        self.c.current_slide = {"type": "video", "photos": [], "slide_timer": 6}
        self.assertTrue(self.c.submit_command("pause"))
        self.assertEqual(self.c.process_pending_commands(), 1)       # would never run if the loop were blocked
        self.assertTrue(self.c.is_paused)

    def test_pause_freezes_the_video_and_resume_continues_it_without_skipping_ahead(self):
        clip = self.make_clip(2.0)
        done = []
        self.display.play_video(clip, 8, lambda: done.append(1))
        self.c.current_slide = {"type": "video", "photos": [], "slide_timer": 8}
        self.c.is_playing, self.c.is_paused = False, True            # user pauses
        self.c._pause_timer_new()
        start = self.display._video["start"]
        self.display.tick_video()                                    # the loop notices the pause
        time.sleep(1.2)
        for _ in range(5):
            self.display.tick_video()
        self.assertIsNotNone(self.display._video["paused_at"])
        self.assertEqual(done, [])
        self.c.is_playing, self.c.is_paused = True, False            # and resumes
        self.c.timer_advance_requested = False
        self.c._resume_timer_new()
        self.display.tick_video()
        self.assertFalse(self.c.timer_advance_requested, "resuming a paused video must not trigger an advance")
        self.assertGreater(self.display._video["start"] - start, 1.0, "paused time was counted as playing time")
        self.assertTrue(self.run_ticks(lambda: done))

    def test_navigating_away_mid_video_stops_it_and_never_fires_its_callback(self):
        clip = self.make_clip(2.0)
        done = []
        self.display.play_video(clip, 8, lambda: done.append(1))
        self.assertTrue(self.display.video_playing)
        self.assertTrue(self.show_next())                            # user presses next: a photo appears
        self.assertFalse(self.display.video_playing)
        self.assertIsNone(self.display._video)
        for _ in range(5):
            self.display.tick_video()
        self.assertEqual(done, [])

    def test_unplayable_video_returns_false_and_leaves_nothing_open(self):
        bad = self.dir / "broken.mov"; bad.write_bytes(b"not a video")
        t0 = time.time()
        self.assertFalse(self.display.play_video(str(bad), 5, lambda: self.fail("callback for a failed video")))
        self.assertLess(time.time() - t0, 5, "failure screen blocked the loop")
        self.assertFalse(self.display.video_playing)
        self.assertIsNone(self.display._video)
        self.assertFalse(self.display.play_video(str(self.dir / "missing.mov"), 5))

    def test_sleep_stops_a_playing_video(self):
        clip = self.make_clip(2.0)
        self.show_next()
        self.display.play_video(clip, 8, None)
        self.c.enter_sleep(manual=True)
        self.assertFalse(self.display.video_playing)
        self.assertTrue(self.screen_is_black())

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
