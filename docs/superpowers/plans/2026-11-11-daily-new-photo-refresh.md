# Daily New-Photo Refresh Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Once per day the slideshow re-queries the Photos library, appends any new photos to the in-memory cache, and the Settings page shows the capture date of the newest photo in the cache.

**Architecture:** `PhotoManager` gets a background, append-only refresh. A scratch `PhotoManager` loads the library with the existing, unchanged loading logic; only items whose uuid is not yet cached are appended to the live list. The controller triggers it from `_check_cache_refresh` (cheap time compare). The Settings Display tab shows a read-only info line.

**Tech Stack:** Python 3.13 (`slideshow_env`), osxphotos, pygame-ce/pygame_gui, unittest.

## Global Constraints
- Do not change `load_photos`, `_load_photos_with_filters`, or the signal-file path (`check_and_load_new_photos`).
- Slide history stores integer indices into `photos_cache`: existing indices must never move (append only, never reshuffle/replace order).
- Nothing in the refresh may run on the display thread except a time comparison; no exception may escape into the slideshow.
- New config key: `new_photo_check_interval` (seconds, int > 0, default 86400).

## Files
- Modify `photo_manager.py`: `refresh_new_photos()`, `maybe_start_daily_refresh()`, `get_newest_photo_date()`, `get_last_refresh_check()`.
- Modify `config.py`: default + validation for `new_photo_check_interval`.
- Modify `slideshow_controller.py:_check_cache_refresh`: call `maybe_start_daily_refresh()` in try/except.
- Modify `settings_window.py:_create_display_tab`: info label.
- Create `tests/test_daily_refresh.py`.

## Tasks
### Task 1: PhotoManager refresh (TDD)
- [ ] Tests (fake scratch manager): appends only new uuids; existing indices unchanged; empty scratch result changes nothing; failure leaves cache intact and sets retry in 1h; not re-entrant; `maybe_start_daily_refresh` is a no-op before the interval; `get_newest_photo_date` handles tz-aware/naive/None dates and an empty cache.
- [ ] Implement:
  - `self._refresh_lock`, `self._refresh_running`, `self._next_refresh_at = time.time() + interval` (startup already did a full load), `self._last_refresh_check = None`.
  - `maybe_start_daily_refresh()`: return if time < `_next_refresh_at` or running; set running; start daemon thread running `refresh_new_photos()`.
  - `refresh_new_photos()` (synchronous, testable): build `scratch = self._make_scratch_manager()` (= `PhotoManager(self.config, self.path_config)`), `scratch.load_photos()`; `known = {p['uuid'] for p in self.photos_cache}`; `new = [p for p in scratch.photos_cache if p['uuid'] not in known]`; if new: `self.photos_cache = self.photos_cache + new` (atomic rebind under lock), `self.photos_db = scratch.photos_db`. Always: `_last_refresh_check = now`, `_next_refresh_at = now + interval`. On exception: log, `_next_refresh_at = now + 3600`. `finally`: running = False. Returns number added.
  - `get_newest_photo_date()`: max `date_taken` by `.timestamp()` (naive treated as local), memoized on `(id(cache), len(cache))`.
- [ ] Run tests; commit.

### Task 2: Config + controller wiring
- [ ] Add default and validation in `config.py` (same list as `cache_refresh_check_interval`).
- [ ] In `_check_cache_refresh`, first line: `try: self.photo_manager.maybe_start_daily_refresh() except Exception: log`.
- [ ] Test wiring with a Mock photo_manager; commit.

### Task 3: Settings page text
- [ ] After the settings loop in `_create_display_tab`, add a full-width `UILabel` at `y_offset + 10`: `Newest photo in cache: <Mon D, YYYY>   (library last checked: <date time or 'at startup'>)`. Entire block in try/except so the settings window cannot fail on it. Controller may be None / lack `photo_manager`: show nothing.
- [ ] Verify the fit: 5 rows (20 + 5x50 = 270px) fits in the tab area. Commit.

### Task 4: Verify
- [ ] `slideshow_env/bin/python -m unittest tests.test_daily_refresh`, plus an import/compile check of all modified modules and a headless pygame_gui build of the settings window if feasible.

## Adversarial Review (done before implementing)
| # | Risk | Resolution |
|---|------|-----------|
| 1 | Reusing `_load_photos_with_filters` reshuffles and replaces the list, so back-navigation and `recent_photos` indices point at the wrong photos | Append-only diff by uuid; order never changes |
| 2 | That function sets `photos_cache = None` momentarily; the display thread calling `len(None)` would crash | Load runs in a scratch `PhotoManager`; the live cache is only ever rebound to a complete list |
| 3 | A full load of 119k items blocks the display for tens of seconds | Background daemon thread; the display thread does only a float compare |
| 4 | Overlapping refreshes (called per slide) | `_refresh_running` flag under lock |
| 5 | Library unreadable gives an empty result, which could wipe the cache | We never replace, only append: an empty result is a no-op |
| 6 | Persistent failure retried on every slide | `_next_refresh_at` pushed 1h on failure, 24h on success |
| 7 | New `PhotosDB` needed to see new photos (osxphotos snapshots at open) | Scratch manager opens a fresh DB; swapped into `self.photos_db` (used by the controller's video selection) only on success |
| 8 | Album mode vs filter mode differ | The scratch manager calls the real `load_photos()`, so it matches whichever mode is configured |
| 9 | Mixed tz-aware/naive datetimes break `max()` | Compare by `.timestamp()`, skip unparseable |
| 10 | Existing tests/mocks of photo_manager | Controller call wrapped in try/except; Mock safe |
| 11 | Settings UI breakage | try/except and read-only label; no layout changes to existing rows |
| 12 | The user's config file lacks the new key | Default in `DEFAULT_CONFIG`; read with `.get(..., 86400)` |
| 13 | Photos deleted from the library stay in the cache until restart | Accepted limitation (append-only); a restart does a full reload |
| 14 | GIL contention from the background parse could cause brief stutter | Accepted: once per day; elapsed time is logged |
| 15 | Fallback (missing album) mode shuffles a random subset, so "new" items may be random library photos | Accepted: only occurs when the album is missing; bounded by the fallback limits |
| 16 | The hourly signal-file path still reshuffles on the display thread | Pre-existing; untouched, and inert without the signal file |
