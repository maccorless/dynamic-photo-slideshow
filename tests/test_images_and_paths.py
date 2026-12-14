import os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import MagicMock
os.environ.setdefault("SDL_VIDEODRIVER", "dummy"); os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from PIL import Image
from path_config import PathConfig
from photo_manager import PhotoManager
from pygame_display_manager import PygameDisplayManager


class NormalizeImageTests(unittest.TestCase):
    def test_all_exif_orientations_end_upright(self):
        # A 40x20 image whose left half is red; orientation tag says how the camera held it.
        for orient, size in {1: (40, 20), 3: (40, 20), 6: (20, 40), 8: (20, 40), 2: (40, 20), 5: (20, 40)}.items():
            img = Image.new("RGB", (40, 20), (0, 0, 255)); img.paste((255, 0, 0), (0, 0, 20, 20))
            exif = Image.Exif(); exif[274] = orient
            path = Path(tempfile.mkdtemp()) / "a.jpg"; img.save(path, exif=exif)
            out = PygameDisplayManager._normalize_image(Image.open(path))
            self.assertEqual(out.size, size, f"orientation {orient}")
            self.assertEqual(out.mode, "RGB")

    def test_other_modes_become_rgb(self):
        for mode in ("L", "P", "CMYK", "RGBA", "LA"):
            self.assertEqual(PygameDisplayManager._normalize_image(Image.new(mode, (4, 4))).mode, "RGB", mode)

    def test_corrupt_exif_does_not_raise(self):
        img = Image.new("RGB", (4, 4)); img.getexif = MagicMock(side_effect=ValueError("bad exif"))
        self.assertEqual(PygameDisplayManager._normalize_image(img).size, (4, 4))


class PathConfigTests(unittest.TestCase):
    def test_tilde_is_expanded(self):
        old = os.environ.get("HOME"); tmp = tempfile.mkdtemp(); os.environ["HOME"] = tmp
        try:
            pc = PathConfig(config_dir="~/frame/cfg", cache_dir="~/frame/cache", log_dir="~/frame/log")
            self.assertEqual(pc.config_dir, Path(tmp) / "frame/cfg")
            self.assertTrue(pc.config_dir.is_dir())
        finally:
            os.environ["HOME"] = old

    def test_new_dirs_are_private_existing_untouched(self):
        base = Path(tempfile.mkdtemp()); os.chmod(base, 0o755)
        pc = PathConfig(base_dir=base, cache_dir=base / "newcache")
        self.assertEqual(os.stat(pc.cache_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(base).st_mode & 0o777, 0o755)

    def test_from_dict_honors_base_dir_and_roundtrips(self):
        base = Path(tempfile.mkdtemp())
        pc = PathConfig.from_dict({"base_dir": str(base)})
        self.assertEqual((pc.config_dir, pc.cache_dir, pc.log_dir), (base, base, base))
        again = PathConfig.from_dict(PathConfig.create_for_testing(base).to_dict())
        self.assertEqual(again.cache_dir, base / "cache")


class ExportCacheTests(unittest.TestCase):
    def pm(self):
        return PhotoManager({}, PathConfig.create_for_testing(Path(tempfile.mkdtemp())))

    def test_failed_export_leaves_no_final_file(self):
        pm, cache = self.pm(), tempfile.mkdtemp()
        def boom(dest, filename, **kw):
            (Path(dest) / filename).write_bytes(b"half")      # partial file, then crash
            raise OSError("network dropped")
        photo = MagicMock(); photo.export.side_effect = boom
        with self.assertRaises(OSError):
            pm._atomic_export(photo, cache, "x.jpg")
        self.assertEqual(os.listdir(cache), [])               # nothing under the final name, temp removed

    def test_successful_export_is_moved_into_place(self):
        pm, cache = self.pm(), tempfile.mkdtemp()
        def ok(dest, filename, **kw):
            p = Path(dest) / filename; p.write_bytes(b"data"); return [str(p)]
        photo = MagicMock(); photo.export.side_effect = ok
        self.assertEqual(pm._atomic_export(photo, cache, "x.jpg"), [os.path.join(cache, "x.jpg")])
        self.assertEqual(os.listdir(cache), ["x.jpg"])

    def test_empty_export_is_not_returned(self):
        pm, cache = self.pm(), tempfile.mkdtemp()
        def empty(dest, filename, **kw):
            p = Path(dest) / filename; p.write_bytes(b""); return [str(p)]
        photo = MagicMock(); photo.export.side_effect = empty
        self.assertEqual(pm._atomic_export(photo, cache, "x.jpg"), [])

    def test_prune_removes_oldest_first_and_stale_part_dirs(self):
        pm, home = self.pm(), tempfile.mkdtemp()
        pm._export_cache_root = staticmethod(lambda: home)
        folder = Path(home) / "photos"; folder.mkdir()
        now = time.time()
        for i, name in enumerate(("old", "mid", "new")):
            f = folder / name; f.write_bytes(b"x" * 100); os.utime(f, (now - 300 + i * 100,) * 2)
        stale = folder / ".part-dead"; stale.mkdir(); os.utime(stale, (now - 7200,) * 2)
        self.assertEqual(pm.prune_export_cache(max_bytes=150), 200)
        self.assertEqual(sorted(os.listdir(folder)), ["new"])


if __name__ == "__main__":
    unittest.main()
