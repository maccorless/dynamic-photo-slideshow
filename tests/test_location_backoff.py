import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from location_service import LocationService


def make_service(tmp):
    pc = MagicMock()
    pc.cache_file = Path(tmp) / "cache.json"
    svc = LocationService({}, pc)
    svc.min_request_interval = 0  # no sleeping in tests
    return svc


class GeocoderBackoffTests(unittest.TestCase):
    def test_network_failure_backs_off_instead_of_retrying_every_slide(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            with patch("location_service.requests.get",
                       side_effect=requests.exceptions.ConnectionError("offline")) as get:
                self.assertIsNone(svc.get_location_string(33.75, -78.81))
                self.assertIsNone(svc.get_location_string(40.0, -70.0))   # different place, same outage
                self.assertIsNone(svc.get_location_string(33.75, -78.81))
            self.assertEqual(get.call_count, 1)

    def test_failures_are_not_cached_and_recover_after_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            with patch("location_service.requests.get",
                       side_effect=requests.exceptions.ConnectionError("offline")):
                svc.get_location_string(33.75, -78.81)
            self.assertEqual(svc.cache, {})
            svc._backoff_until = time.time() - 1          # backoff elapsed
            ok = MagicMock()
            ok.json.return_value = {"address": {"city": "Myrtle Beach", "country_code": "us", "state": "South Carolina"}}
            with patch("location_service.requests.get", return_value=ok) as get:
                self.assertTrue(svc.get_location_string(33.75, -78.81))
            self.assertEqual(get.call_count, 1)
            self.assertEqual(svc._consecutive_failures, 0)

    def test_backoff_grows_and_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            with patch("location_service.requests.get",
                       side_effect=requests.exceptions.Timeout("slow")):
                for _ in range(8):
                    svc._backoff_until = 0
                    svc.get_location_string(1.0, 2.0)
            self.assertLessEqual(svc._backoff_until - time.time(), svc.backoff_max + 1)
            self.assertEqual(svc._consecutive_failures, 8)

    def test_no_result_is_asked_only_once_per_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            empty = MagicMock()
            empty.json.return_value = {"address": {}}
            with patch("location_service.requests.get", return_value=empty) as get:
                svc.get_location_string(0.0, 0.0)
                svc.get_location_string(0.0, 0.0)
            self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
