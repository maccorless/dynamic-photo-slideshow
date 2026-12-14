"""Tests for: block list, no-repeat shuffle, On This Day, sleep schedule, health/stall
recovery, command queue, and the remote-control server."""
import json
import logging
import os
import stat
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from blocklist import BlockList
from health import HealthMonitor
from path_config import PathConfig
from photo_manager import PhotoManager
from remote_server import RemoteServer, load_or_create_token, ALLOWED_COMMANDS
from schedule import SleepWindow, parse_hhmm
from slideshow_controller import SlideshowController, TriggerType, Direction


class _Cfg(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


def tmp_paths():
    return PathConfig.create_for_testing(Path(tempfile.mkdtemp()))


def photo(i, date=None, orientation="landscape", media="image"):
    return {"uuid": f"u{i}", "filename": f"p{i}.jpg", "path": f"/x/p{i}.jpg", "media_type": media,
            "orientation": orientation, "date_taken": date, "needs_export": False}


def make_pm(n=10, cfg=None, photos=None):
    pm = PhotoManager(_Cfg(**(cfg or {})), tmp_paths())
    pm.photos_cache = photos if photos is not None else [photo(i) for i in range(n)]
    return pm


class BlockListTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "bl.json"

    def test_add_persist_reload(self):
        b = BlockList(self.path)
        self.assertTrue(b.add("a", "a.jpg"))
        self.assertFalse(b.add("a", "a.jpg"))
        self.assertFalse(b.add(None))
        self.assertIn("a", BlockList(self.path))

    def test_undo_restores_most_recent_first(self):
        b = BlockList(self.path)
        b.add("a"); b.add("b")
        self.assertEqual(b.undo_last(), ["b"])
        self.assertNotIn("b", b)
        self.assertIn("a", BlockList(self.path))
        self.assertEqual(BlockList(self.path).uuids(), {"a"})

    def test_corrupt_file_is_kept_and_list_starts_empty(self):
        self.path.write_text("{not json")
        b = BlockList(self.path)
        self.assertEqual(len(b), 0)
        self.assertTrue(list(self.path.parent.glob("bl.json.corrupt-*")))
        b.add("a")
        self.assertIn("a", BlockList(self.path))

    def test_no_temp_files_left(self):
        b = BlockList(self.path)
        b.add("a")
        self.assertEqual([f for f in os.listdir(self.path.parent) if f.endswith(".tmp")], [])


class ShuffleTests(unittest.TestCase):
    def test_no_repeats_within_a_cycle(self):
        pm = make_pm(50)
        seen = [pm.get_random_photo_index() for _ in range(50)]
        self.assertEqual(sorted(seen), list(range(50)))

    def test_every_photo_shown_equally_over_cycles(self):
        pm = make_pm(20)
        counts = Counter(pm.get_random_photo_index() for _ in range(20 * 5))
        self.assertEqual(set(counts.values()), {5})

    def test_blocked_photos_never_selected(self):
        pm = make_pm(10)
        pm.blocklist.add("u3"); pm.blocklist.add("u7")
        picks = {pm.get_random_photo_index() for _ in range(200)}
        self.assertFalse(picks & {3, 7})
        self.assertEqual(picks, set(range(10)) - {3, 7})

    def test_everything_blocked_does_not_hang(self):
        pm = make_pm(3)
        for i in range(3):
            pm.blocklist.add(f"u{i}")
        self.assertIn(pm.get_random_photo_index(), (0, 1, 2))

    def test_new_photos_join_the_current_cycle(self):
        pm = make_pm(5)
        first = [pm.get_random_photo_index() for _ in range(2)]
        pm._merge_fresh([photo(i) for i in range(5)] + [photo(5), photo(6)])   # appended
        rest = [pm.get_random_photo_index() for _ in range(5)]
        self.assertEqual(sorted(first + rest), list(range(7)))

    def test_replaced_list_restarts_the_cycle(self):
        pm = make_pm(5)
        pm.get_random_photo_index()
        pm.photos_cache = [photo(100 + i) for i in range(4)]       # e.g. filters changed
        picks = sorted(pm.get_random_photo_index() for _ in range(4))
        self.assertEqual(picks, [0, 1, 2, 3])

    def test_plain_random_mode_still_skips_blocked(self):
        pm = make_pm(10, {"SMART_SHUFFLE": False})
        pm.blocklist.add("u0")
        self.assertNotIn(0, {pm.get_random_photo_index() for _ in range(100)})

    def test_empty_cache(self):
        self.assertEqual(make_pm(0).get_random_photo_index(), 0)

    def test_portrait_partner_skips_blocked_and_recent(self):
        ps = [photo(i, orientation="portrait") for i in range(4)]
        pm = make_pm(photos=ps)
        pm.blocklist.add("u0")
        got = [pm.get_random_portrait_image_index() for _ in range(3)]
        self.assertNotIn(0, got)
        self.assertEqual(len(set(got)), 3)       # recently used partners are avoided


class OnThisDayTests(unittest.TestCase):
    TODAY = datetime(2026, 12, 14)

    def photos(self):
        return [photo(0, datetime(2020, 12, 14)),   # exact day, earlier year
                photo(1, datetime(2019, 12, 16)),   # within +-3 days
                photo(2, datetime(2019, 12, 20)),   # too far
                photo(3, datetime(2026, 12, 14)),   # this year: not a memory
                photo(4, datetime(2018, 6, 1))]

    def test_window_and_year_rules(self):
        pm = make_pm(photos=self.photos(), cfg={"ON_THIS_DAY_WINDOW_DAYS": 3})
        got = {pm.get_on_this_day_index(self.TODAY) for _ in range(60)}
        self.assertEqual(got, {0, 1})

    def test_wraps_across_year_end(self):
        pm = make_pm(photos=[photo(0, datetime(2020, 1, 1))], cfg={"ON_THIS_DAY_WINDOW_DAYS": 3})
        self.assertEqual(pm.get_on_this_day_index(datetime(2026, 12, 30)), 0)

    def test_none_when_no_memories_or_blocked(self):
        pm = make_pm(photos=self.photos())
        pm.blocklist.add("u0"); pm.blocklist.add("u1")
        self.assertIsNone(pm.get_on_this_day_index(self.TODAY))

    def test_only_mode_picks_memories(self):
        pm = make_pm(photos=[photo(0, datetime(2020, 12, 14)), photo(1, datetime(2018, 6, 1))],
                     cfg={"ON_THIS_DAY_MODE": "only"})
        real = pm.get_on_this_day_index
        pm.get_on_this_day_index = lambda today=None: real(self.TODAY)   # pin "today"
        picks = {pm.get_random_photo_index() for _ in range(30)}
        self.assertEqual(picks, {0})

    def test_mixed_mode_falls_back_to_bag_without_memories(self):
        pm = make_pm(5, {"ON_THIS_DAY_MODE": "mixed", "ON_THIS_DAY_WEIGHT": 1.0})
        self.assertEqual(sorted(pm.get_random_photo_index() for _ in range(5)), [0, 1, 2, 3, 4])


class SleepWindowTests(unittest.TestCase):
    def at(self, h, m=0):
        return datetime(2026, 12, 14, h, m)

    def test_overnight_window(self):
        w = SleepWindow("23:00", "07:00")
        self.assertTrue(w.is_asleep(self.at(23, 0)))
        self.assertTrue(w.is_asleep(self.at(3)))
        self.assertTrue(w.is_asleep(self.at(6, 59)))
        self.assertFalse(w.is_asleep(self.at(7, 0)))
        self.assertFalse(w.is_asleep(self.at(12)))
        self.assertFalse(w.is_asleep(self.at(22, 59)))

    def test_same_day_window(self):
        w = SleepWindow("09:00", "17:00")
        self.assertTrue(w.is_asleep(self.at(9)))
        self.assertFalse(w.is_asleep(self.at(17)))
        self.assertFalse(w.is_asleep(self.at(20)))

    def test_disabled_or_bad_settings_never_sleep(self):
        self.assertFalse(SleepWindow("23:00", "07:00", enabled=False).is_asleep(self.at(2)))
        self.assertFalse(SleepWindow("bogus", "07:00").is_asleep(self.at(2)))
        self.assertFalse(SleepWindow("08:00", "08:00").is_asleep(self.at(8)))

    def test_parse(self):
        self.assertIsNotNone(parse_hhmm("7:05"))
        self.assertIsNone(parse_hhmm("24:00"))
        self.assertIsNone(parse_hhmm(None))


class HealthTests(unittest.TestCase):
    def test_stalled_threshold(self):
        now = [0.0]
        h = HealthMonitor(None, clock=lambda: now[0])
        now[0] = 79; self.assertFalse(h.stalled(10))
        now[0] = 81; self.assertTrue(h.stalled(10))
        h.note_advance()
        self.assertFalse(h.stalled(10))
        self.assertEqual(h.slides_shown, 1)

    def test_heartbeat_file_is_written_atomically_and_rate_limited(self):
        path = Path(tempfile.mkdtemp()) / "health.json"
        now = [0.0]
        h = HealthMonitor(path, write_interval=10, clock=lambda: now[0])
        self.assertTrue(h.beat(photo_count=5))
        self.assertFalse(h.beat(photo_count=6))          # too soon
        now[0] = 11
        self.assertTrue(h.beat(photo_count=7))
        data = json.loads(path.read_text())
        self.assertEqual(data["photo_count"], 7)
        self.assertIn("timestamp", data)
        self.assertEqual([f for f in os.listdir(path.parent) if f.endswith(".tmp")], [])


_OPEN_PMS = []


def tearDownModule():
    for pm in _OPEN_PMS:
        log = getattr(pm, "played_log", None)
        if log is not None:
            log.close()


def bare_controller(**cfg):
    c = object.__new__(SlideshowController)
    c.logger = logging.getLogger("test")
    c.config = _Cfg(**cfg)
    c.is_running = True
    c.is_playing = True
    c.is_paused = False
    c.current_slide = None
    c.display_manager = MagicMock()
    c.photo_manager = make_pm(5)
    c._init_services(tmp_paths())
    _OPEN_PMS.append(c.photo_manager)

    def toggle():
        c.is_playing = not c.is_playing
        c.is_paused = not c.is_playing
    c._toggle_play_pause = MagicMock(side_effect=toggle)
    c.advance_slideshow = MagicMock(return_value=True)
    return c


class CommandTests(unittest.TestCase):
    def test_unknown_commands_rejected_known_queued(self):
        c = bare_controller()
        self.assertFalse(c.submit_command("rm -rf"))
        self.assertTrue(c.submit_command("next"))
        self.assertEqual(c.process_pending_commands(), 1)
        c.advance_slideshow.assert_called_once_with(TriggerType.REMOTE, Direction.NEXT)

    def test_pause_and_resume_are_idempotent(self):
        c = bare_controller()
        for cmd in ("pause", "pause", "resume", "resume"):
            c.submit_command(cmd)
        c.process_pending_commands()
        self.assertEqual(c._toggle_play_pause.call_count, 2)    # pause once, resume once
        self.assertTrue(c.is_playing)

    def test_a_failing_command_does_not_stop_the_queue(self):
        c = bare_controller()
        c.advance_slideshow.side_effect = [RuntimeError("boom"), True]
        c.submit_command("next"); c.submit_command("back")
        self.assertEqual(c.process_pending_commands(), 2)
        self.assertEqual(c.health.errors, 1)

    def test_block_current_slide_blocks_every_photo_and_advances(self):
        c = bare_controller()
        c.current_slide = {"photos": [photo(1), photo(2)], "type": "portrait_pair"}
        self.assertEqual(c.block_current_slide(), 2)
        self.assertEqual(c.photo_manager.blocklist.uuids(), {"u1", "u2"})
        c.advance_slideshow.assert_called_once()
        self.assertEqual(c.undo_last_block(), 2)
        self.assertEqual(len(c.photo_manager.blocklist), 0)
        self.assertEqual(c.undo_last_block(), 0)

    def test_block_with_no_slide_is_harmless(self):
        c = bare_controller()
        self.assertEqual(c.block_current_slide(), 0)


class SleepTests(unittest.TestCase):
    NIGHT = datetime(2026, 12, 14, 2, 0)
    DAY = datetime(2026, 12, 14, 12, 0)

    def cfg(self, **kw):
        base = dict(SCHEDULE_ENABLED=True, SCHEDULE_SLEEP_START="23:00", SCHEDULE_SLEEP_END="07:00")
        base.update(kw)
        return base

    def test_sleeps_in_window_and_wakes_after(self):
        c = bare_controller(**self.cfg())
        c.periodic_maintenance(self.NIGHT, force=True)
        self.assertTrue(c.is_asleep)
        c.display_manager.blank_screen.assert_called_once()
        self.assertFalse(c.is_playing)
        c.periodic_maintenance(self.DAY, force=True)
        self.assertFalse(c.is_asleep)
        self.assertTrue(c.is_playing)                 # resumed, and moved to a fresh slide
        c.advance_slideshow.assert_called_with(TriggerType.REMOTE, Direction.NEXT)

    def test_manual_wake_sticks_until_window_ends(self):
        c = bare_controller(**self.cfg())
        c.periodic_maintenance(self.NIGHT, force=True)
        with patch.object(c, "_schedule_says_asleep", return_value=True):   # it is night right now
            c.wake(manual=True)
            self.assertFalse(c.is_asleep)
            c.periodic_maintenance(self.NIGHT, force=True)       # still night: must not re-sleep
            self.assertFalse(c.is_asleep)
        c.periodic_maintenance(self.DAY, force=True)             # window over: override clears
        c.periodic_maintenance(self.NIGHT, force=True)
        self.assertTrue(c.is_asleep)

    def test_user_pause_before_sleep_is_kept_after_wake(self):
        c = bare_controller(**self.cfg())
        c.is_playing, c.is_paused = False, True
        c.periodic_maintenance(self.NIGHT, force=True)
        c.periodic_maintenance(self.DAY, force=True)
        self.assertFalse(c.is_playing)                # still paused: the user paused it

    def test_manual_sleep_ignores_schedule_until_wake(self):
        c = bare_controller()                         # schedule disabled
        c.submit_command("sleep")
        c.process_pending_commands()
        self.assertTrue(c.is_asleep)
        c.periodic_maintenance(self.DAY, force=True)
        self.assertTrue(c.is_asleep)
        c.submit_command("wake"); c.process_pending_commands()
        self.assertFalse(c.is_asleep)

    def test_display_sleep_option_runs_pmset_and_caffeinate(self):
        c = bare_controller(SCHEDULE_DISPLAY_SLEEP=True)
        with patch("slideshow_controller.subprocess.Popen") as popen:
            c.enter_sleep(manual=True)
            c.exit_sleep()
        cmds = [call.args[0][0] for call in popen.call_args_list]
        self.assertEqual(cmds, ["pmset", "caffeinate"])

    def test_key_while_asleep_wakes_instead_of_navigating(self):
        c = bare_controller()
        c.enter_sleep(manual=True)
        c._handle_key_event(MagicMock(keysym="Right"))
        self.assertFalse(c.is_asleep)

    def test_disabled_schedule_never_sleeps(self):
        c = bare_controller()
        c.periodic_maintenance(self.NIGHT, force=True)
        self.assertFalse(c.is_asleep)


class StallRecoveryTests(unittest.TestCase):
    def test_stalled_show_is_advanced_and_counted(self):
        c = bare_controller()
        c.current_slide = {"slide_timer": 10}
        clock = [0.0]
        c.health = HealthMonitor(None, clock=lambda: clock[0])
        clock[0] = 500
        c.periodic_maintenance(force=True)
        c.advance_slideshow.assert_called_once_with(TriggerType.TIMER, Direction.NEXT)
        self.assertEqual(c.health.stall_recoveries, 1)
        c.periodic_maintenance(force=True)                 # clock was reset: no second recovery
        self.assertEqual(c.advance_slideshow.call_count, 1)

    def test_no_recovery_while_paused_or_disabled(self):
        for kw, paused in (({}, True), ({"STALL_RECOVERY_ENABLED": False}, False)):
            c = bare_controller(**kw)
            c.is_paused = paused
            clock = [0.0]
            c.health = HealthMonitor(None, clock=lambda: clock[0])
            clock[0] = 500
            c.periodic_maintenance(force=True)
            c.advance_slideshow.assert_not_called()

    def test_heartbeat_written(self):
        c = bare_controller()
        c.periodic_maintenance(force=True)
        self.assertTrue(c.health.path.exists())

    def test_status_shape(self):
        c = bare_controller()
        c.current_slide = {"type": "landscape", "photos": [photo(1, datetime(2020, 1, 2))]}
        st = c.get_status()
        self.assertEqual(st["current"]["filename"], "p1.jpg")
        self.assertEqual(st["photo_count"], 5)
        self.assertNotIn("pid", st)
        json.dumps(st)                                      # must be serialisable


class RemoteServerTests(unittest.TestCase):
    def setUp(self):
        self.received = []
        self.token = "t" * 32
        self.srv = RemoteServer(lambda cmd: self.received.append(cmd) or True,
                                lambda: {"photo_count": 3, "current": {"filename": "a.jpg"}},
                                self.token, "127.0.0.1", 0)
        self.assertTrue(self.srv.start())
        self.base = f"http://127.0.0.1:{self.srv.bound_port}"

    def tearDown(self):
        self.srv.stop()

    def call(self, path, method="GET", body=None, token=None, header=True):
        headers = {}
        url = self.base + path
        if token is not None:
            if header:
                headers["X-Token"] = token
            else:
                url += ("&" if "?" in url else "?") + "t=" + token
        data = json.dumps(body).encode() if body is not None else None
        if data:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_api_requires_the_token(self):
        self.assertEqual(self.call("/api/status")[0], 401)
        self.assertEqual(self.call("/api/status", token="wrong")[0], 401)
        self.assertEqual(self.call("/api/command", "POST", {"cmd": "next"})[0], 401)
        self.assertEqual(self.received, [])

    def test_status_with_header_or_query_token(self):
        code, body = self.call("/api/status", token=self.token)
        self.assertEqual((code, json.loads(body)["photo_count"]), (200, 3))
        self.assertEqual(self.call("/api/status", token=self.token, header=False)[0], 200)

    def test_commands_are_queued(self):
        for cmd in ALLOWED_COMMANDS:
            code, body = self.call("/api/command", "POST", {"cmd": cmd}, self.token)
            self.assertEqual((code, json.loads(body)["ok"]), (200, True))
        self.assertEqual(self.received, list(ALLOWED_COMMANDS))

    def test_unknown_and_malformed_commands_rejected(self):
        self.assertEqual(self.call("/api/command", "POST", {"cmd": "shutdown"}, self.token)[0], 400)
        self.assertEqual(self.call("/api/command", "POST", {"nope": 1}, self.token)[0], 400)
        req = urllib.request.Request(self.base + "/api/command", data=b"not json", method="POST",
                                     headers={"X-Token": self.token})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.received, [])

    def test_oversized_body_rejected(self):
        code, _ = self.call("/api/command", "POST", {"cmd": "next", "pad": "x" * 5000}, self.token)
        self.assertEqual(code, 413)
        self.assertEqual(self.received, [])

    def test_page_is_served_without_data_and_unknown_paths_404(self):
        code, body = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Photo Frame", body)
        self.assertNotIn(self.token.encode(), body)
        self.assertEqual(self.call("/etc/passwd", token=self.token)[0], 404)

    def test_token_file_is_private_and_stable(self):
        path = Path(tempfile.mkdtemp()) / "tok"
        t1 = load_or_create_token(path)
        self.assertGreaterEqual(len(t1), 24)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(load_or_create_token(path), t1)

    def test_port_in_use_fails_cleanly(self):
        other = RemoteServer(lambda c: True, dict, self.token, "127.0.0.1", self.srv.bound_port)
        self.assertFalse(other.start())

    def test_controller_wiring_end_to_end(self):
        c = bare_controller(REMOTE_CONTROL_ENABLED=True, REMOTE_CONTROL_BIND="127.0.0.1", REMOTE_CONTROL_PORT=0)
        # port 0 is not valid config, but the server accepts it for tests
        server = c.start_remote_control()
        try:
            self.assertIsNotNone(server)
            tok = load_or_create_token(c.path_config.get_custom_path('.photo_slideshow_remote_token', 'cache'))
            req = urllib.request.Request(f"http://127.0.0.1:{server.bound_port}/api/command",
                                         data=b'{"cmd":"next"}', method="POST", headers={"X-Token": tok})
            self.assertEqual(urllib.request.urlopen(req, timeout=5).status, 200)
            c.process_pending_commands()
            c.advance_slideshow.assert_called_once_with(TriggerType.REMOTE, Direction.NEXT)
            url = c.path_config.get_custom_path('.photo_slideshow_remote_url.txt', 'cache')
            self.assertEqual(stat.S_IMODE(os.stat(url).st_mode), 0o600)
            self.assertIn("?t=", url.read_text())
        finally:
            c.stop = None
            server.stop()

    def test_remote_disabled_by_default(self):
        self.assertIsNone(bare_controller().start_remote_control())


if __name__ == "__main__":
    unittest.main()


class PartnerConsumesBagTests(unittest.TestCase):
    def test_partner_counts_as_shown_this_cycle(self):
        photos = [photo(i, orientation="portrait") for i in range(6)]
        pm = make_pm(photos=photos)
        shown = []
        for _ in range(3):                       # each "slide" = a bag pick + a partner
            first = pm.get_random_photo_index()
            partner = pm.get_random_portrait_image_index()
            shown += [first, partner]
        self.assertEqual(sorted(shown), list(range(6)))     # nothing repeated, nothing missed
