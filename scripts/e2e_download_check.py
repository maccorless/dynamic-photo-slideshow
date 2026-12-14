import os, sys, logging, warnings, tempfile
warnings.filterwarnings("ignore"); os.environ["SDL_VIDEODRIVER"]="dummy"
sys.path.insert(0,"/Applications/PhotoSlideshow")
logging.basicConfig(level=logging.INFO, format="%(message)s")
from config import SlideshowConfig; from path_config import PathConfig; from photo_manager import PhotoManager
cfg=SlideshowConfig(); cfg.load_config()
pm=PhotoManager(cfg, PathConfig()); pm.load_photos()
# Pick 3 REAL local iCloud-backed items (2 photos + 1 video) and pretend they are missing,
# so the real refresh -> real PhotoKit export -> real re-query path runs.
import osxphotos
targets=[]
want={"photo":2,"video":1}
for p in pm.photos_db.photos():
    kind="video" if p.ismovie else "photo"
    if want.get(kind) and p.iscloudasset and not p.shared and not p.hidden and p.path and os.path.exists(p.path):
        targets.append(p); want[kind]-=1
    if not any(want.values()): break
tids={p.uuid for p in targets}
orig=PhotoManager._is_unavailable
PhotoManager._is_unavailable=staticmethod(lambda it: (it.get('uuid') if isinstance(it,dict) else it.uuid) in tids or orig(it))
real_scratch=pm._make_scratch_manager
def scratch():
    s=real_scratch(); s.photos_db and None
    return s
orig_list=PhotoManager._get_filtered_photos_including_missing
PhotoManager._get_filtered_photos_including_missing=lambda self: [p for p in orig_list(self)] + targets
n=pm._download_missing_originals(pm._make_scratch_manager())
print(f"RESULT: {n}/{len(targets)} real PhotoKit downloads succeeded:", [("video" if p.ismovie else "photo", p.original_filename) for p in targets])
assert n>=len(targets), "PhotoKit downloads failed"
