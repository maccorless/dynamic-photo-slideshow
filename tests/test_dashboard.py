"""Stats API, arg commands and the dashboard section of the remote page."""
import json
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from blocklist import BlockList
from photo_health import PhotoHealth
from remote_server import RemoteServer, PAGE, ALLOWED_COMMANDS, ARG_COMMANDS
import test_features as tf

HOUR = 3600.0
EVIL = "<img src=x onerror=alert(1)>"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def make_ctl():
    c = tf.bare_controller()
    c.clock = Clock()
    c.photo_manager.photo_health = PhotoHealth(None, clock=c.clock)
    c.photo_manager.played_log = None
    return c


def fail_n(c, uuid, filename, n):
    for _ in range(n):
        c.clock.t += 7 * HOUR
        c.photo_manager.photo_health.note_failure(uuid, filename, "load_failed", "boom")


class StatsTests(unittest.TestCase):
    def test_keys_and_counts(self):
        c = make_ctl()
        fail_n(c, "u1", EVIL, 3)
        fail_n(c, "u2", "two.jpg", 1)
        c.photo_manager.blocklist.add("u3", "three.jpg")
        c.photo_manager.photo_health.note_success("u0", "p0.jpg")
        s = c.get_stats()
        for k in ("library", "shown_today", "shown_7d", "shown_total", "never_shown", "top_shown",
                  "failures_by_reason", "quarantined", "failing", "locked", "blocked", "generated_at"):
            self.assertIn(k, s)
        self.assertEqual(len(s["quarantined"]), 1)
        self.assertEqual([e["uuid"] for e in s["failing"]], ["u2"])
        self.assertEqual([e["uuid"] for e in s["blocked"]], ["u3"])
        self.assertEqual(s["library"], 5)
        self.assertEqual(s["never_shown"], 4)   # only u0 has been shown
        for e in s["quarantined"]:
            self.assertNotIn("path", e)

    def test_lists_capped_at_200(self):
        c = make_ctl()
        for i in range(250):
            c.photo_manager.blocklist.add(f"b{i}", f"b{i}.jpg")
        self.assertEqual(len(c.get_stats()["blocked"]), 200)

    def test_expensive_part_cached_30s(self):
        c = make_ctl()
        now = [100.0]
        c._stats_clock = lambda: now[0]
        c.photo_manager.played_log = MagicMock()
        c.photo_manager.played_log.summary.return_value = {"shown_today": 7}
        self.assertEqual(c.get_stats()["never_shown"], 5)
        c.photo_manager.photo_health.note_success("u0", "p0.jpg")
        now[0] += 29
        s = c.get_stats()
        self.assertEqual((s["never_shown"], s["shown_today"]), (5, 7))
        c.photo_manager.played_log.summary.assert_called_once_with(with_ever=False)
        now[0] += 2
        self.assertEqual(c.get_stats()["never_shown"], 4)
        self.assertEqual(c.photo_manager.played_log.summary.call_count, 2)

    def test_error_text_not_exposed(self):
        c = make_ctl()
        c.clock.t += 7 * HOUR
        c.photo_manager.photo_health.note_failure(
            "u1", "a.jpg", "load_failed", "OSError: /Volumes/SomeDrive/secret name.jpg")
        s = c.get_stats()
        self.assertNotIn("SomeDrive", json.dumps(s))
        self.assertEqual(s["failing"][0]["error_type"], "OSError")

    def test_unlock_reinstates_into_bag_once(self):
        c = make_ctl()
        pm = c.photo_manager
        pm._refresh_bag(pm.photos_cache)
        fail_n(c, "u1", "one.jpg", 3)
        pm._bag = [i for i in pm._bag if i != 1]          # drained
        c.submit_command("unlock", "u1")
        c.process_pending_commands()
        self.assertEqual(pm._bag.count(1), 1)
        c.submit_command("unlock", "u1")
        c.process_pending_commands()
        self.assertEqual(pm._bag.count(1), 1)
        picked = [pm._next_from_bag(pm.photos_cache) for _ in range(len(pm._bag))]
        self.assertIn(1, picked)

    def test_unblock_id_reinstates_into_bag(self):
        c = make_ctl()
        pm = c.photo_manager
        pm.blocklist.add("u2", "p2.jpg")
        pm._refresh_bag(pm.photos_cache)
        pm._bag = [i for i in pm._bag if i != 2]
        c.submit_command("unblock_id", "u2")
        c.process_pending_commands()
        self.assertEqual(pm._bag.count(2), 1)

    def test_blocklist_entries_newest_first(self):
        b = BlockList(Path(tempfile.mkdtemp()) / "b.json")
        b.add("a", "a.jpg")
        b._items["a"]["added"] = 100
        b.add("b", "b.jpg")
        self.assertEqual([e["uuid"] for e in b.entries()], ["b", "a"])
        self.assertEqual(set(b.entries()[0]), {"uuid", "filename", "added"})


class CommandTests(unittest.TestCase):
    def test_allowed_commands_unchanged_and_arg_commands(self):
        self.assertNotIn("unlock", ALLOWED_COMMANDS)
        self.assertEqual(ARG_COMMANDS, ("unlock", "unblock_id"))

    def test_submit_validation(self):
        c = make_ctl()
        self.assertFalse(c.submit_command("unlock"))
        self.assertFalse(c.submit_command("unlock", "../x"))
        self.assertFalse(c.submit_command("unlock", "a" * 65))
        self.assertFalse(c.submit_command("unlock", "abc\n"))
        self.assertTrue(c.submit_command("unlock", "abc-123"))
        self.assertEqual(c.command_queue.get_nowait(), ("unlock", "abc-123"))

    def test_unlock_runs_on_main_thread_queue(self):
        c = make_ctl()
        fail_n(c, "u1", "one.jpg", 3)
        self.assertTrue(c.photo_manager.is_excluded("u1"))
        self.assertTrue(c.submit_command("unlock", "u1"))
        self.assertTrue(c.photo_manager.is_excluded("u1"))     # not yet executed
        c.process_pending_commands()
        self.assertFalse(c.photo_manager.is_excluded("u1"))

    def test_unblock_id_removes_only_that_uuid(self):
        c = make_ctl()
        c.photo_manager.blocklist.add("a", "a.jpg")
        c.photo_manager.blocklist.add("b", "b.jpg")
        c.submit_command("unblock_id", "a")
        c.process_pending_commands()
        self.assertNotIn("a", c.photo_manager.blocklist)
        self.assertIn("b", c.photo_manager.blocklist)

    def test_bare_strings_still_accepted(self):
        c = make_ctl()
        c.command_queue.put("pause")
        self.assertEqual(c.process_pending_commands(), 1)


class HttpBase(unittest.TestCase):
    def start(self, submit, stats):
        self.token = "t" * 32
        self.srv = RemoteServer(submit, lambda: {"photo_count": 1}, self.token, "127.0.0.1", 0, stats=stats)
        self.assertTrue(self.srv.start())
        self.addCleanup(self.srv.stop)
        self.base = f"http://127.0.0.1:{self.srv.bound_port}"

    def call(self, path, method="GET", body=None, token=None):
        headers = {"X-Token": token} if token else {}
        data = json.dumps(body).encode() if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()


class HttpTests(HttpBase):
    def setUp(self):
        self.c = make_ctl()
        fail_n(self.c, "u1", EVIL, 3)
        self.start(self.c.submit_command, self.c.get_stats)

    def test_stats_auth(self):
        self.assertEqual(self.call("/api/stats")[0], 401)
        code, body = self.call("/api/stats", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["quarantined"]), 1)

    def test_filename_round_trips_as_plain_text(self):
        _, body = self.call("/api/stats", token=self.token)
        self.assertEqual(json.loads(body)["quarantined"][0]["filename"], EVIL)

    def test_unlock_via_http(self):
        code, body = self.call("/api/command", "POST", {"cmd": "unlock", "uuid": "u1"}, self.token)
        self.assertEqual((code, json.loads(body)["ok"]), (200, True))
        self.c.process_pending_commands()
        self.assertFalse(self.c.photo_manager.is_excluded("u1"))

    def test_bad_args_rejected(self):
        for body in ({"cmd": "unlock"}, {"cmd": "unlock", "uuid": "../x"},
                     {"cmd": "unlock", "uuid": "a" * 65}, {"cmd": "unlock", "uuid": "ab\n"},
                     {"cmd": "unblock_id", "uuid": 5}, {"cmd": "unlock", "uuid": ""}):
            self.assertEqual(self.call("/api/command", "POST", body, self.token)[0], 400, body)
        self.assertTrue(self.c.command_queue.empty())

    def test_page_is_served_with_health_section(self):
        code, body = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Photo health", body)


class RobustnessTests(HttpBase):
    def test_stats_exception_gives_500_and_server_survives(self):
        def boom():
            raise RuntimeError("/Volumes/SomeDrive/secret name.jpg")
        self.start(lambda c, a=None: True, boom)
        code, body = self.call("/api/stats", token=self.token)
        self.assertEqual(code, 500)
        self.assertNotIn(b"SomeDrive", body)
        self.assertEqual(self.call("/api/status", token=self.token)[0], 200)

    def test_submit_exception_gives_ok_false(self):
        def boom(*a):
            raise RuntimeError("x")
        self.start(boom, None)
        code, body = self.call("/api/command", "POST", {"cmd": "next"}, self.token)
        self.assertEqual((code, json.loads(body)["ok"]), (200, False))

    def test_malformed_bodies_400(self):
        self.start(lambda c, a=None: True, None)
        for body in ({"cmd": ["x"]}, [1, 2], "str", 5):
            self.assertEqual(self.call("/api/command", "POST", body, self.token)[0], 400, body)


class CompatTests(HttpBase):
    def test_stats_404_when_not_configured(self):
        self.start(lambda cmd: True, None)
        self.assertEqual(self.call("/api/stats", token=self.token)[0], 404)

    def test_old_one_arg_submit_still_works(self):
        got = []
        self.start(lambda cmd: got.append(cmd) or True, None)
        self.assertEqual(self.call("/api/command", "POST", {"cmd": "next"}, self.token)[0], 200)
        self.assertEqual(got, ["next"])

    def test_arg_passed_as_second_parameter(self):
        got = []
        self.start(lambda cmd, arg=None: got.append((cmd, arg)) or True, None)
        self.call("/api/command", "POST", {"cmd": "unlock", "uuid": "u-1"}, self.token)
        self.assertEqual(got, [("unlock", "u-1")])


class PageSafetyTests(unittest.TestCase):
    def test_page_never_uses_innerHTML(self):
        for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval(",
                       "setAttribute('on", 'setAttribute("on'):
            self.assertNotIn(banned, PAGE)
        self.assertIsNone(re.search(r"\.on\w+\s*=\s*['\"]", PAGE))


# ---- on-frame health overlay (key h), headless display + controller -------------------------------
try:
    import test_integration_headless as th
    import pygame
    HAVE_HEADLESS = th.HAVE_DEPS
except ImportError:
    HAVE_HEADLESS = False


class FakeKey:
    def __init__(self, k):
        self.keysym = k


@unittest.skipUnless(HAVE_HEADLESS, "pygame/Pillow not installed")
class HealthOverlayTests(unittest.TestCase):
    setUpClass = th.HeadlessSlideshowTests.setUpClass
    tearDownClass = th.HeadlessSlideshowTests.tearDownClass
    show_next = th.HeadlessSlideshowTests.show_next
    make_clip = th.HeadlessSlideshowTests.make_clip
    tearDown = th.HeadlessSlideshowTests.tearDown

    def setUp(self):
        th.HeadlessSlideshowTests.setUp(self)
        self.cfg.config["PHOTO_TIMER"] = 5
        self.now = [1000.0]
        self.display._clock = lambda: self.now[0]
        self.show_next()
        self.c.current_timer_manager.cancel_all_timers(wait_for_threads=True)
        self.display.tick_overlays()

    def frame(self):
        return pygame.image.tobytes(pygame.display.get_surface(), "RGB")

    def surface_of(self, data):
        return pygame.image.frombytes(data, pygame.display.get_surface().get_size(), "RGB")

    def test_h_draws_box_and_second_h_restores_whole_frame_exactly(self):
        clean = self.frame()
        self.c._handle_key_event(FakeKey("h"))
        self.assertTrue(self.display.tick_overlays())
        r = self.display._info_rect
        self.assertIsNotNone(r)
        self.assertNotEqual(pygame.image.tobytes(pygame.display.get_surface().subsurface(r).copy(), "RGB"),
                            pygame.image.tobytes(self.surface_of(clean).subsurface(r).copy(), "RGB"))
        self.c._handle_key_event(FakeKey("h"))
        self.assertTrue(self.display.tick_overlays())
        self.assertEqual(self.frame(), clean, "dismiss left residue on the frame")

    def test_whole_box_is_restored_even_with_countdown_and_voice_overlays(self):
        clean = self.frame()
        self.display._pending_countdown = 3
        self.display.show_voice_command_overlay("next")
        self.c._handle_key_event(FakeKey("h"))
        self.display.tick_overlays()
        self.c._handle_key_event(FakeKey("h"))
        self.display._pending_countdown = None
        self.display._voice_overlay_until = 0
        self.display.tick_overlays()
        self.assertEqual(self.frame(), clean)

    def test_auto_clears_after_15_seconds_with_fake_time(self):
        clean = self.frame()
        self.c._handle_key_event(FakeKey("h"))
        self.display.tick_overlays()
        self.assertNotEqual(self.frame(), clean)
        self.now[0] += 14.0
        self.assertFalse(self.display.tick_overlays())
        self.assertNotEqual(self.frame(), clean)
        self.now[0] += 1.5
        self.assertTrue(self.display.tick_overlays())
        self.assertEqual(self.frame(), clean)
        self.assertFalse(self.display.info_overlay_active())

    def test_background_thread_only_stores_state(self):
        import threading
        calls = []
        real_flip = pygame.display.flip
        pygame.display.flip = lambda: calls.append(threading.current_thread()) or real_flip()
        try:
            clean = self.frame()
            t = threading.Thread(target=lambda: self.c.toggle_health_overlay())
            t.start(); t.join()
            self.assertEqual(calls, [])
            self.assertEqual(self.frame(), clean)
            self.assertTrue(self.display.tick_overlays())
            self.assertEqual(calls, [threading.main_thread()])
        finally:
            pygame.display.flip = real_flip

    def test_slide_change_under_open_overlay_resets_it(self):
        self.c._handle_key_event(FakeKey("h"))
        self.display.tick_overlays()
        self.assertTrue(self.display.info_overlay_active())
        self.show_next()
        self.c.current_timer_manager.cancel_all_timers(wait_for_threads=True)
        self.assertFalse(self.display.info_overlay_active())
        self.assertIsNone(self.display._info_rect)
        shown = self.frame()
        self.display.tick_overlays()
        self.assertEqual(self.frame(), shown, "stale overlay painted over the new slide")
        self.c._handle_key_event(FakeKey("h"))         # and it can be opened again afterwards
        self.assertTrue(self.display.tick_overlays())
        self.assertNotEqual(self.frame(), shown)

    def test_h_ignored_while_input_is_blocked_but_works_when_not(self):
        from main_pygame import PygameSlideshowController
        app = PygameSlideshowController(self.cfg, self.pm, self.display, self.paths)
        app.controller = self.c
        self.display.set_controller_reference(self.c)
        self.display.cleanup = lambda: None           # keep pygame alive after the loop exits

        def one_pass():
            passes = [1]
            self.display.is_running = lambda: bool(passes.pop()) if passes else False
            pygame.event.clear()
            pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_h, mod=0, unicode="h"))
            app._pygame_event_loop(lambda e: self.c._handle_key_event(e))
        app.input_blocked = True
        one_pass()
        self.assertFalse(self.display.info_overlay_active())
        app.input_blocked = False
        one_pass()
        self.assertTrue(self.display.info_overlay_active())

    def test_lines_are_short_capped_and_sanitised(self):
        self.pm.blocklist.add("ux", "evil\x1b[31m\x07" + "N" * 300 + ".jpg")
        for i in range(8):
            self.pm.blocklist.add(f"b{i}", f"blocked{i}.jpg")
        self.c.toggle_health_overlay()
        lines = self.display._info_lines
        self.assertLessEqual(len(lines), 12)
        self.assertTrue(any("Library" in l for l in lines))
        for l in lines:
            self.assertLessEqual(len(l), 80)
            self.assertTrue(all(ch.isprintable() for ch in l), repr(l))
        self.assertLessEqual(sum(1 for l in lines if ".jpg" in l.lower()), 5)

    def test_h_works_during_a_video_and_dismisses(self):
        clip = self.make_clip(2.0)
        d = self.display
        self.assertTrue(d.play_video(clip, 6, None))
        self.c.current_slide = {"type": "video", "photos": [], "slide_timer": 6}
        d.tick_video()
        self.assertTrue(d.video_playing)
        self.c._handle_key_event(FakeKey("h"))
        d.tick_video()
        r = d._info_rect
        self.assertIsNotNone(r)
        probe = (r.x + 4, r.y + 4)
        surf = pygame.display.get_surface()
        self.assertEqual(surf.get_at(probe)[:3], tuple(d.INFO_BG[:3]))
        self.c._handle_key_event(FakeKey("h"))
        d.tick_video()
        self.assertNotEqual(surf.get_at(probe)[:3], tuple(d.INFO_BG[:3]))
        self.assertTrue(d.video_playing)
        d.stop_video()

    def test_h_works_on_a_paused_video_without_ending_it(self):
        clip = self.make_clip(2.0)
        d = self.display
        self.assertTrue(d.play_video(clip, 6, None))
        d.tick_video()
        self.c.is_paused = True
        d.set_controller_reference(self.c)
        d.tick_video()
        self.c._handle_key_event(FakeKey("h"))
        d.tick_video()
        self.assertTrue(d.video_playing)
        r = d._info_rect
        self.assertEqual(pygame.display.get_surface().get_at((r.x + 4, r.y + 4))[:3], tuple(d.INFO_BG[:3]))
        d.stop_video()


if __name__ == "__main__":
    unittest.main()
