"""Stats API, arg commands and the dashboard section of the remote page."""
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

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

    def test_never_shown_cached_60s(self):
        c = make_ctl()
        self.assertEqual(c.get_stats()["never_shown"], 5)
        c.photo_manager.photo_health.note_success("u0", "p0.jpg")
        self.assertEqual(c.get_stats()["never_shown"], 5)       # cached
        c._never_shown_cache = (c._never_shown_cache[0] - 61, c._never_shown_cache[1])
        self.assertEqual(c.get_stats()["never_shown"], 4)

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

    def test_page_is_served_without_stats_html_injection(self):
        code, body = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Photo health", body)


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


if __name__ == "__main__":
    unittest.main()
