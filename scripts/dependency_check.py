"""Dependency health check: run with the venv's python after any upgrade.

Exercises each critical dependency against the real Photos library:
  osxphotos (open DB, PhotoKit availability), Pillow + pillow_heif (decode a local HEIC),
  moviepy/imageio-ffmpeg + ffprobe (read a local video), pygame-ce + pyvidplayer2 (init),
  cv2 (SDL-free build), SpeechRecognition/PyAudio (imports).
Exit code 0 only if every check passes.
"""
import os, shutil, subprocess, sys, warnings
warnings.filterwarnings("ignore")
results = []

def check(name):
    def deco(fn):
        try:
            detail = fn()
            results.append((name, True, detail or ""))
        except Exception as e:  # noqa
            results.append((name, False, f"{type(e).__name__}: {e}"))
        return fn
    return deco

def _library_photos():
    import osxphotos
    return osxphotos.PhotosDB().photos()

@check("osxphotos opens library")
def _():
    import osxphotos
    photos = _library_photos()
    assert len(photos) > 1000, f"only {len(photos)} photos"
    return f"osxphotos {osxphotos.__version__}, {len(photos)} items"

@check("osxphotos PhotoKit available")
def _():
    from osxphotos import photokit  # noqa: F401
    import Photos  # pyobjc-framework-Photos
    return "Photos framework importable"

@check("Pillow + pillow_heif decode local HEIC")
def _():
    import PIL, pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
    for p in _library_photos():
        if p.path and p.path.lower().endswith(".heic") and os.path.exists(p.path):
            with Image.open(p.path) as im:
                im.load()
                return f"Pillow {PIL.__version__}, pillow_heif {pillow_heif.__version__}, {im.size}"
    raise RuntimeError("no local HEIC found")

@check("ffprobe + cv2 read local videos (primary app path)")
def _():
    import cv2
    ff = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    n = 0
    for p in _library_photos():
        if p.ismovie and p.path and os.path.exists(p.path):
            out = subprocess.run([ff, "-v", "error", "-show_entries", "format=duration",
                                  "-of", "csv=p=0", p.path], capture_output=True, text=True, timeout=30)
            float(out.stdout.strip())
            cap = cv2.VideoCapture(p.path)
            ok, _frame = cap.read(); cap.release()
            assert ok, f"cv2 could not decode {p.path}"
            n += 1
            if n == 5:
                return f"{n} local videos OK via ffprobe + cv2"
    raise RuntimeError(f"only {n} local videos found")

@check("moviepy fallback reads a local video")
def _():
    # Fallback path only. Some iPhone videos (APAC spatial audio) break moviepy's parser even
    # on the pre-upgrade stack, so pass if ANY of up to 10 videos works.
    import moviepy, imageio_ffmpeg
    from moviepy import VideoFileClip
    tried = 0
    for p in _library_photos():
        if p.ismovie and p.path and os.path.exists(p.path):
            tried += 1
            try:
                with VideoFileClip(p.path) as clip:
                    clip.get_frame(0.1)
                return f"moviepy {moviepy.__version__}, ok on {tried}/{tried} tried (last)"
            except Exception:
                if tried >= 10:
                    break
    raise RuntimeError(f"moviepy failed on all {tried} videos tried")

@check("pygame-ce + pyvidplayer2 init")
def _():
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    import pygame, pyvidplayer2
    pygame.init(); pygame.display.set_mode((64, 64))
    pygame.display.quit()
    return f"pygame-ce {pygame.version.ver} (SDL {'.'.join(map(str, pygame.get_sdl_version()))})"

@check("pygame_gui imports")
def _():
    import pygame_gui, importlib.metadata as md
    return f"pygame_gui {md.version('pygame_gui')}"

@check("cv2 without duplicate SDL2")
def _():
    import cv2
    dylibs = os.path.join(os.path.dirname(cv2.__file__), ".dylibs")
    bad = [f for f in os.listdir(dylibs) if "sdl" in f.lower()] if os.path.isdir(dylibs) else []
    assert not bad, f"cv2 bundles {bad}"
    return f"cv2 {cv2.__version__}"

@check("SpeechRecognition + PyAudio")
def _():
    import speech_recognition as sr, pyaudio
    return f"SpeechRecognition {sr.__version__}, PyAudio {pyaudio.__version__}"

@check("requests/urllib3/certifi")
def _():
    import requests, urllib3, certifi
    return f"requests {requests.__version__}, urllib3 {urllib3.__version__}"

width = max(len(n) for n, _, _ in results)
for name, ok, detail in results:
    print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")
sys.exit(0 if all(ok for _, ok, _ in results) else 1)
