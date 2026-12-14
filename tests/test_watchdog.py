import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "watchdog.sh"


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("bash"),
                     "watchdog.sh uses BSD stat (macOS) and bash")
class TestWatchdogDecision(unittest.TestCase):
    """Runs the real script in dry-run mode against a fake process (never the real app)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.health = self.dir / ".photo_slideshow_health.json"
        self.log = self.dir / "wd.log"
        self.marker = f"fake_slideshow_marker_{uuid.uuid4().hex}"
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, 15)    # only the group we started
            except OSError:
                pass
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        self._tmp.cleanup()

    def spawn_fake(self):
        p = subprocess.Popen(["bash", "-c", "sleep 30; true", self.marker],
                             start_new_session=True)
        self.procs.append(p)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:   # wait until pgrep can see it
            r = subprocess.run(["pgrep", "-f", self.marker], capture_output=True, text=True)
            if r.stdout.strip():
                return p
            time.sleep(0.05)
        self.fail("fake process not visible to pgrep")

    def write_health(self, age):
        self.health.write_text("{}")
        t = time.time() - age
        os.utime(self.health, (t, t))

    def run_watchdog(self):
        env = dict(os.environ,
                   PHOTO_SLIDESHOW_CACHE_DIR=str(self.dir),
                   WATCHDOG_LOG=str(self.log),
                   WATCHDOG_DRY_RUN="1",
                   WATCHDOG_PGREP_PATTERN=self.marker,
                   WATCHDOG_MAX_AGE="180")
        r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.log.exists(), "dry run must not write the log")
        return r.stdout.strip()

    def test_running_and_fresh_is_ok(self):
        self.spawn_fake()
        self.write_health(0)
        self.assertEqual(self.run_watchdog(), "OK")

    def test_running_and_stale_restarts(self):
        p = self.spawn_fake()
        self.write_health(1000)
        self.assertEqual(self.run_watchdog(), "RESTART")
        self.assertIsNone(p.poll(), "dry run must not kill the process")

    def test_not_running_restarts(self):
        self.write_health(0)
        r = subprocess.run(["pgrep", "-f", self.marker], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "")
        self.assertEqual(self.run_watchdog(), "RESTART")

    def test_missing_health_file_restarts(self):
        self.spawn_fake()
        self.assertFalse(self.health.exists())
        self.assertEqual(self.run_watchdog(), "RESTART")


if __name__ == "__main__":
    unittest.main()
