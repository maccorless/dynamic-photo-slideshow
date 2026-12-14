"""config_schema.json (Settings UI) must agree with config.py (what the app enforces).

If they disagree, a value the app accepts gets silently reset by the UI on the next save
(or the UI offers values the app rejects)."""
import glob
import json
import logging
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config import SlideshowConfig
from settings_manager import SettingsManager

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "config_schema.json"


def _cfg_validator():
    c = SlideshowConfig.__new__(SlideshowConfig)
    c.logger = logging.getLogger("t")
    return c._validate_config_value


def _schema_settings():
    data = json.loads(SCHEMA.read_text())
    return {name: s for g in data["schema"].values() for name, s in g["settings"].items()}


PROBES = [0, 1, 2, 5, 10, 11, 100, 500, 501, 600, 601, 1000, 2000, 2001, 3600, 3601,
          10000, 10001, 86400, 86401, -1, 0.0, 0.3, 0.5, 0.7, 1.0, 1.1, 36, 72, 120, 121]


class SchemaMatchesConfigTests(unittest.TestCase):
    def setUp(self):
        self.settings = _schema_settings()
        self.valid_cfg = _cfg_validator()
        self.defaults = SlideshowConfig.DEFAULT_CONFIG

    def test_schema_defaults_equal_config_defaults(self):
        for name, s in self.settings.items():
            if name in self.defaults:
                self.assertEqual(s["default"], self.defaults[name],
                                 f"{name}: schema default differs from config.py default")

    def test_every_schema_setting_has_a_config_default(self):
        missing = [n for n in self.settings if n not in self.defaults]
        self.assertEqual(missing, [], "schema settings with no DEFAULT_CONFIG entry")

    def test_schema_defaults_are_accepted_by_both(self):
        sm = _manager_for_schema()
        for name, s in self.settings.items():
            self.assertTrue(self.valid_cfg(name, s["default"]), f"config.py rejects default of {name}")
            self.assertTrue(sm.validate_setting(_group_of(name), name, s["default"]), name)

    def test_enum_options_agree(self):
        for name, s in self.settings.items():
            if s["type"] == "enum":
                for opt in s["options"]:
                    self.assertTrue(self.valid_cfg(name, opt), f"{name}: config.py rejects UI option {opt!r}")
        self.assertIn("crossfade", self.settings["TRANSITION_EFFECT"]["options"])

    def test_anything_config_accepts_the_ui_accepts(self):
        """Otherwise the Settings UI resets valid hand-edited values to defaults."""
        sm = _manager_for_schema()
        for name, s in self.settings.items():
            if s["type"] not in ("integer", "float"):
                continue
            for v in PROBES:
                if s["type"] == "integer" and not isinstance(v, int):
                    continue
                if self.valid_cfg(name, v):
                    self.assertTrue(sm.validate_setting(_group_of(name), name, v),
                                    f"{name}={v!r}: accepted by config.py but rejected by the Settings schema")

    def test_no_duplicate_or_dead_history_setting(self):
        self.assertNotIn("navigation_history_size", self.settings)


def _group_of(setting):
    data = json.loads(SCHEMA.read_text())
    for g, gd in data["schema"].items():
        if setting in gd["settings"]:
            return g


_TMP = []


def _manager_for_schema(config_path=None):
    if config_path is None:
        d = tempfile.mkdtemp()
        _TMP.append(d)
        config_path = os.path.join(d, "cfg.json")
    return SettingsManager(schema_path=str(SCHEMA), config_path=config_path)


class SettingsPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "cfg.json")

    def test_save_keeps_keys_the_schema_does_not_know(self):
        """Saving from the UI used to delete hand-set options."""
        json.dump({"PHOTO_TIMER": 90, "OVERLAY_PLACEMENT": "BOTTOM", "shuffle_photos": False,
                   "custom_voice_variants": {"next": ["onward"]}}, open(self.path, "w"))
        sm = _manager_for_schema(self.path)
        self.assertTrue(sm.set_setting("display", "PHOTO_TIMER", 5))
        saved = json.load(open(self.path))
        self.assertEqual(saved["PHOTO_TIMER"], 5)
        self.assertEqual(saved["OVERLAY_PLACEMENT"], "BOTTOM")
        self.assertIs(saved["shuffle_photos"], False)
        self.assertEqual(saved["custom_voice_variants"], {"next": ["onward"]})

    def test_corrupt_file_is_moved_aside_not_overwritten(self):
        open(self.path, "w").write('{"PHOTO_TIMER": 90,')   # truncated JSON
        sm = _manager_for_schema(self.path)
        backups = glob.glob(self.path + ".corrupt-*")
        self.assertEqual(len(backups), 1)
        self.assertIn("PHOTO_TIMER", open(backups[0]).read())
        self.assertFalse(os.path.exists(self.path))          # nothing written until the user changes something
        self.assertEqual(sm.get_setting("display", "PHOTO_TIMER"), 10)

    def test_non_object_json_is_treated_as_corrupt(self):
        open(self.path, "w").write("[]")
        sm = _manager_for_schema(self.path)
        self.assertEqual(len(glob.glob(self.path + ".corrupt-*")), 1)
        self.assertEqual(sm.get_setting("display", "PHOTO_TIMER"), 10)

    def test_save_is_atomic_and_leaves_no_temp_files(self):
        sm = _manager_for_schema(self.path)
        sm.set_setting("display", "PHOTO_TIMER", 7)
        self.assertEqual(json.load(open(self.path))["PHOTO_TIMER"], 7)
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_failed_save_is_reported(self):
        sm = _manager_for_schema(self.path)
        blocker = Path(self.dir) / "blocker"
        blocker.write_text("x")                      # a file where a directory is needed
        sm.config_path = blocker / "x.json"
        self.assertFalse(sm.set_setting("display", "PHOTO_TIMER", 8))

    def test_nan_and_bool_are_rejected(self):
        sm = _manager_for_schema(self.path)
        self.assertFalse(sm.validate_setting("video", "VIDEO_VOLUME", float("nan")))
        self.assertFalse(sm.validate_setting("video", "VIDEO_VOLUME", True))
        self.assertFalse(sm.validate_setting("display", "PHOTO_TIMER", True))
        self.assertTrue(sm.validate_setting("video", "VIDEO_VOLUME", 0.5))

    def test_relative_schema_path_resolves_next_to_module(self):
        cwd = os.getcwd()
        os.chdir(tempfile.mkdtemp())
        try:
            sm = SettingsManager(schema_path="config_schema.json", config_path=self.path)
            self.assertTrue(sm.schema_path.is_absolute())
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()


class StringFormatTests(unittest.TestCase):
    def test_time_and_host_formats_agree_between_schema_and_config(self):
        sm = _manager_for_schema()
        v = _cfg_validator()
        for name, group in (("SCHEDULE_SLEEP_START", "schedule"), ("SCHEDULE_SLEEP_END", "schedule"),
                            ("REMOTE_CONTROL_BIND", "remote")):
            probes = ["23:00", "7:05", "24:00", "12:60", "noon", "", "0.0.0.0", "127.0.0.1",
                      "localhost", "999.1.1.1", "::1"]
            for value in probes:
                self.assertEqual(sm.validate_setting(group, name, value), v(name, value),
                                 f"{name}={value!r}: schema and config.py disagree")
        self.assertTrue(sm.validate_setting("schedule", "SCHEDULE_SLEEP_START", "23:00"))
        self.assertFalse(sm.validate_setting("schedule", "SCHEDULE_SLEEP_START", "25:00"))
