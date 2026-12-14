# Played Log, Photo Health, Recent Shuffle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record every photo/video show in a SQLite played log, quarantine photos that repeatedly fail to display (retry after 7 days, then lock), show it all on a dashboard, and weight the shuffle 3x toward the last 30 days.

**Architecture:** `played_log.py` is dumb storage (SQLite + background writer thread). `photo_health.py` holds the quarantine rules and an in-memory state dict mirrored to the log. `PhotoManager` owns both and exposes `is_excluded()` (blocked OR quarantined/locked) used by every selection path. The display manager is changed to *report* per-photo failures (today it swallows them and the controller thinks the slide succeeded). The controller records outcomes, exposes `get_stats()`, and the remote server/overlay show them.

**Tech Stack:** Python 3.13, stdlib `sqlite3`/`threading`/`queue`, pygame-ce, unittest (no pytest). Run tests: `venv/bin/python -W ignore -m unittest <module> -q`. All work in `/Applications/PhotoSlideshow`.

**Spec:** `docs/superpowers/specs/2026-12-14-played-log-health-design.md`

## Global Constraints
- Repo is **public**: no real person/album names or `/Users/<name>` paths in code, tests, docs (use Alice/Bob/placeholders). CI greps for this.
- Never edit the live `~/.photo_slideshow_config.json`; tests and smoke runs use isolated config/cache dirs. Own slideshow runs use a **5 s** timer (`PHOTO_TIMER=5`), never 90.
- pygame only on the **main thread**; background threads (writer, remote server) must not touch the display.
- Logging/DB failures must **never** stop or visibly slow the slideshow.
- Settings: `config.py` DEFAULT_CONFIG, `config_schema.json` must agree (`tests/test_settings_schema.py` enforces).
- Quarantine rules (from spec): 3 consecutive failures -> `quarantined` (excluded); after 7 days retried with streak reset to 0; 3 more consecutive failures -> `locked` until manual unlock; any success -> `ok`, history cleared.
- Recent shuffle: capture date within last 30 days -> 3x weight; settings `RECENT_SHUFFLE_ENABLED`, `RECENT_SHUFFLE_DAYS`=30, `RECENT_SHUFFLE_WEIGHT`=3.
- Played-log file: `<cache_dir>/.photo_slideshow_played.db`; detail rows pruned after 365 days, per-photo totals kept.
- Work on temp branch `feat/played-log`; merge fast-forward to `main` and delete it. **No push without the user's explicit OK.** Commits end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus (failure modes the spec implies but does not state)
1. **Network/iCloud outage must not mass-quarantine the library** -> a failure only counts as a strike if the previous 3 attempts did not all fail (amendment 3).
2. **Weighted bag repeats a recent photo up to 3x in one cycle**, so three quick failures could quarantine it instantly -> max one strike per photo per 5 min (amendment 3).
3. **`date_taken` can be timezone-aware, naive, `None`, or in the future**; comparing with `datetime.now()` raises `TypeError` -> normalize (Task 5).
4. **Filenames are attacker-/camera-controlled text shown on a web page** (`<img onerror=...>`) -> dashboard uses `textContent` only (Task 6).
5. **DB locked / corrupt / read-only / disk full / writer queue backed up** -> slideshow unaffected, `played_log_ok=false` in health (Tasks 1, 8).
6. A failed pair partner must not penalise or count-as-shown the good partner (Task 3/4); exhausting the 3 auto-skips must not stall the show (Task 4).

## File Structure
- Create `played_log.py` (storage), `photo_health.py` (rules), `tests/test_played_log.py`, `tests/test_photo_health.py`, `tests/test_recent_shuffle.py`, `tests/test_dashboard.py`, `tests/test_health_integration.py`, `tests/test_watchdog.py`.
- Modify `photo_manager.py`, `pygame_display_manager.py`, `slideshow_controller.py`, `remote_server.py`, `blocklist.py`, `main_pygame.py`, `health.py`, `config.py`, `config_schema.json`, `scripts/watchdog.sh`, `DEVELOPMENT.md`.

---
## Adversarial-review amendments (BINDING: these override anything contradictory in the tasks below)
Source: fresh-context adversarial review; blockers 1-2 verified against the code.
1. **(blocker) Do not build the log inside `PhotoManager.__init__`.** `_make_scratch_manager()` (photo_manager.py:859) builds a new `PhotoManager` on every refresh, and tests/utilities build one with the default `$HOME` path. `PhotoManager` gets `photo_health = PhotoHealth(None)` (in-memory, no-op log) by default and `attach_health(path_config, config)` which the controller calls once at startup (`_init_services`). Scratch managers never attach. Test: `_make_scratch_manager()` and `PhotoManager(cfg)` create no `.db` file and no thread. (Task 4)
2. **(blocker) Keep `ALLOWED_COMMANDS` unchanged** (tests/test_features.py:436 posts each with no arg). Add `ARG_COMMANDS = ("unlock", "unblock_id")`, accepted only with a uuid; validate with `re.fullmatch(r"[A-Za-z0-9-]{1,64}", uuid)` (not `^...$`). (Task 6)
3. **Outage detection by attempts, not wall time** (the 10-minute window is unreachable with `PHOTO_TIMER` up to 86400 s or after pause/sleep). A failure is NOT a strike if the previous 3 slide attempts (any photos) all failed with no success between (`PhotoHealth` tracks `consecutive_failed_attempts`; resets on any success). Replace `success_window_s` with `outage_attempts=3`. The per-photo cooldown becomes **5 minutes** (only guards back/forward re-display and retry bursts; three genuine draws of a bad photo are legitimately "3 in a row"). Tests: `PHOTO_TIMER=3600`-style spacing (failures hours apart) still reach quarantine; 50 consecutive failures across different photos never quarantine; failure after a long pause counts. (Task 2, 9)
4. **Latency and visibility.** `problems()` and `/api/stats` also return `failing` (streak >= 1, not yet excluded) so one-strike photos are visible. Probation photos are re-inserted into the bag when their retry time passes (checked in `periodic_maintenance`, via `PhotoManager.reinstate_due()`), honouring "put back in the shuffle". `DEVELOPMENT.md` states the expected latency (quarantine takes ~3 bag cycles for a normal photo; weighted recent photos sooner). (Tasks 2, 4, 6, 9)
5. **`_record_outcome` runs in its own try/except that only logs** (a bug there must never turn a displayed slide into a failure or skip its timer). Test: patch `photo_health.note_success` to raise; slide still advances and a timer exists. (Task 4)
6. **`_retry_advance_at` rules:** cleared at the start of `_advance_slideshow_locked` and on any success; exponential backoff 5, 15, 60, 300 s (reset on success); failure `plays` rows are written only when the failure counted as a strike or is the first of a streak (no row per retry), so an outage cannot write ~70k rows/day. Tests: success clears pending retry; backoff grows; outage row count bounded. (Task 4)
7. **Settings wiring:** recent-shuffle settings go in schema group `photos` (next to `SMART_SHUFFLE`; there is no `playback` group). Health settings also go in `photos` (no new settings tab) unless the user asks for one. Add explicit branches in `config.py::_validate_config_value`: `QUARANTINE_AFTER_FAILURES` 1-10, `QUARANTINE_RETRY_DAYS` 1-90, `PLAYED_LOG_RETENTION_DAYS` 30-3650, `RECENT_SHUFFLE_DAYS` 1-365, `RECENT_SHUFFLE_WEIGHT` int 1-10; add `PLAYED_LOG_ENABLED`, `RECENT_SHUFFLE_ENABLED` to `BOOL_KEYS`. `tests/test_settings_schema.py` (which probes -1/0/11) must pass. A live toggle takes effect at the next cycle/bag rebuild (documented). (Tasks 4, 5)
8. **Failure taxonomy (Task 3):** map `MemoryError` -> `memory` in the display manager (it is an `Exception` and is swallowed there); `OSError` with errno ENOENT-on-unmounted/EIO/ETIMEDOUT/EHOSTDOWN/ENOTCONN -> `transient` (never a strike); video test-mode simulated failures (`_test_video_failure_mode`) -> `test` (never a strike); keep decode failures (`load_failed`) separate from overlay/fade errors (`display_error`, not a strike against the photo). Tests for each mapping.
9. **Deterministic lifecycle test (Task 9):** one fake clock shared by `PhotoHealth` and the controller; selection scripted by patching `get_random_photo_index` (good, bad, good, bad, ...); clock advanced between slides, not rounds.
10. **Watchdog test (Task 8):** `watchdog.sh` finds the app with `pgrep -f main_pygame.py` and never reads a pid. Add overridable `WATCHDOG_PGREP_PATTERN` and `WATCHDOG_LOG`; dry run writes nothing outside the temp dir. Cases: process present+fresh -> OK; present+stale -> RESTART; no process -> RESTART; health file missing -> RESTART. Test spawns `bash -c 'sleep 30' fake_marker`. Skip on non-Darwin (BSD `stat -f`).
11. **Corrupt DB (Task 1):** detect with `PRAGMA quick_check` / first query (`connect` does not fail on garbage); move `*.db`, `*.db-wal`, `*.db-shm` together; test with sidecar files.
12. **Overlay (Task 7):** `tick_overlays` returns early during video, so `h` on a video slide must still work (draw over the current video frame or show after; implement and test); restore rect must cover the whole info box; slide change resets overlay state; tests: `h` during video, slide changes under open overlay, `h` while input blocked.
13. **Selection paths missed:** re-check `is_excluded` when consuming `_next_candidate` (slideshow_controller ~857-865); route `_get_filtered_video` through exclusion; `get_random_photo_index` fallback must prefer a non-excluded photo and only return an excluded one when literally everything is excluded.
14. `never_shown` is a Python set difference over in-memory state vs `photo_manager.get_cached_photos()` (no SQL `IN (...)`).
15. Small: `BlockList.entries()` takes `self._lock`; `flush(timeout)` default 1.0 s and `close()` idempotent (stop() is called repeatedly; watchdog kills after ~3 s); `test_page_never_uses_innerHTML` also bans `insertAdjacentHTML`, `outerHTML`, `document.write`, `eval`, `setAttribute('on`; the 3x statistical test also checks a partial cycle and a mid-cycle append; the inline bag refill in `_next_from_bag` (photo_manager.py:692-693) must also use `_build_bag`; PlayedLog tests that patch `_write_batch` synchronise with `threading.Event` and release it in tearDown.

### Task 0: Branch
- [ ] `git checkout -b feat/played-log` ; run baseline `venv/bin/python -W ignore -m unittest discover -s tests -q` -> expect `OK` (161 tests).

### Task 1: PlayedLog storage
**Files:** Create `played_log.py`, `tests/test_played_log.py`.
**Produces:**
```python
class PlayedLog:
    def __init__(self, path: Optional[Path], retention_days: int = 365,
                 clock: Callable[[], float] = time.time, queue_max: int = 1000)
    ok: bool                      # False if DB unusable / disabled (path None -> in-memory no-op, ok=False)
    dropped: int                  # writes dropped (queue full or DB failing)
    def record_play(self, uuid: str, filename: str, kind: str, outcome: str,
                    error: str = "", seconds: Optional[float] = None) -> int   # returns client-assigned play id
    def set_seconds(self, play_id: int, seconds: float) -> None
    def save_state(self, state: Dict[str, Any]) -> None   # full photo_state row, keyed by state["uuid"]
    def load_states(self) -> Dict[str, Dict[str, Any]]    # blocking read, {} on failure
    def summary(self, library_uuids: Optional[Iterable[str]] = None) -> Dict[str, Any]
    def prune(self) -> int
    def flush(self, timeout: float = 5.0) -> bool
    def close(self) -> None
```
Tables: `plays(id INTEGER PRIMARY KEY, uuid, filename, ts REAL, kind, outcome, error, seconds REAL)` + index on `ts`, `uuid`; `photo_state(uuid PRIMARY KEY, filename, first_seen, last_shown, show_count, fail_streak, total_fails, episodes, status, quarantined_at, last_error, last_reason, last_strike_ts)`. `kind` in {photo,video,pair}; `outcome` in {shown,file_missing,export_failed,load_failed,unsupported,video_failed,display_error}. WAL, `busy_timeout=2000`, one connection `check_same_thread=False` guarded by an `RLock`; one daemon writer thread drains a bounded `queue.Queue`; play ids come from a counter seeded with `MAX(id)+1`.
`summary()` returns: `shown_today`, `shown_7d`, `shown_total`, `photos_ever_shown`, `never_shown` (count of `library_uuids` with no `show_count>0`; `None` if not given), `top_shown` (5 x `{filename,count}`), `failures_by_reason` (last 30 days).

- [ ] **Step 1: Failing tests** in `tests/test_played_log.py` (temp dir, injected clock): `test_record_and_summary_counts` (3 plays today, 1 eight days ago -> `shown_today==3`, `shown_7d==3`, `shown_total==4`); `test_never_shown_uses_library` (library of 5 uuids, 2 shown -> 3); `test_state_roundtrip_survives_reopen` (save_state, flush, close, reopen, `load_states()` equal); `test_set_seconds_updates_row`; `test_prune_removes_old_rows_keeps_state` (row 400 days old pruned, `photo_state` kept); `test_corrupt_file_moved_aside_and_recreated` (garbage bytes in file -> `.corrupt-<ts>` sibling exists, `ok is True`); `test_unwritable_path_is_not_fatal` (path under a non-existent read-only dir -> `ok is False`, every method returns without raising, `record_play` returns an int); `test_queue_full_drops_and_counts` (queue_max=2, writer blocked via patched `_write_batch` -> `dropped>0`, no exception, call returns in <0.1 s); `test_db_error_disables_after_repeated_failures` (patched `_write_batch` raises `sqlite3.OperationalError` 5x -> `ok is False`, later calls no-ops); `test_concurrent_reads_and_writes` (4 threads x 200 `record_play` + `summary()` loop -> no exception, `shown_total==800` after flush); `test_flush_and_close_drain_queue`.
- [ ] **Step 2:** `venv/bin/python -W ignore -m unittest tests.test_played_log -q` -> FAIL (ImportError).
- [ ] **Step 3:** Implement `played_log.py` per Produces. Corrupt handling mirrors `blocklist.py` (move to `.corrupt-<ts>`). Writer batches up to 50 items per transaction. 5 consecutive writer exceptions -> `ok=False`. All public methods wrap in try/except and log at `warning` once per minute (no log spam).
- [ ] **Step 4:** tests pass.
- [ ] **Step 5:** `git add played_log.py tests/test_played_log.py && git commit -m "Add PlayedLog SQLite storage"`.

### Task 2: PhotoHealth rules
**Files:** Create `photo_health.py`, `tests/test_photo_health.py`.
**Consumes:** `PlayedLog.save_state/load_states`.
**Produces:**
```python
STATUS_OK, STATUS_QUARANTINED, STATUS_LOCKED = "ok", "quarantined", "locked"
class PhotoHealth:
    def __init__(self, log: Optional[PlayedLog], strikes: int = 3, retry_days: float = 7,
                 strike_cooldown_s: float = 6*3600, success_window_s: float = 600,
                 clock: Callable[[], float] = time.time)
    def note_success(self, uuid: str, filename: str) -> None
    def note_failure(self, uuid: str, filename: str, reason: str, error: str = "") -> str  # resulting status
    def is_excluded(self, uuid: Optional[str]) -> bool
    def unlock(self, uuid: str) -> bool
    def problems(self) -> Dict[str, List[Dict[str, Any]]]   # {"quarantined":[...], "locked":[...]}; each {uuid,filename,reason,error,since,retry_at(None if locked)}
    def counts(self) -> Dict[str, int]                       # {"quarantined":n,"locked":n}
```
Rules: `note_failure` counts a strike only if (a) a `note_success` happened within `success_window_s` of now (never-succeeded-yet counts as no) and (b) `now - last_strike_ts >= strike_cooldown_s`; reasons `memory`/`shutdown` never count. On reaching `strikes`: if `episodes>=1` -> `locked`; else `quarantined` (`quarantined_at=now`, `episodes=1`); streak reset to 0 either way. `is_excluded`: locked -> True; quarantined -> `now < quarantined_at + retry_days*86400`; otherwise False (a quarantined photo past its retry time is on probation: allowed, still `status=quarantined, episodes=1`). `note_success` -> status ok, streak 0, episodes 0, `show_count+=1`, `last_shown=now`. Unknown/empty uuid ignored. State loaded from `log.load_states()` at construction; every change `log.save_state(...)`. Thread-safe (single `RLock`).

- [ ] **Step 1: Failing tests** (fake clock, `log=None`, plus one with a real PlayedLog for persistence): `test_three_failures_quarantine` (success, then fail x3 spaced 7 h -> quarantined and excluded); `test_failure_without_recent_success_is_not_a_strike` (outage: 50 failures with no success -> still ok, streak 0); `test_success_window_expires` (success, advance 11 min, failure not counted); `test_cooldown_limits_one_strike_per_6h` (3 failures within 1 h -> streak 1); `test_retry_after_seven_days` (excluded at day 6.9, allowed at 7.1); `test_probation_three_failures_locks` (after retry, 3 spaced failures -> locked, excluded forever); `test_probation_success_clears` (after retry, success -> ok, episodes 0, a later 3 failures quarantines again not locks); `test_unlock_returns_to_ok_from_locked_and_quarantined`; `test_memory_reason_never_counts`; `test_state_persists_across_instances` (reopen with same PlayedLog path); `test_problems_lists_retry_at`; `test_none_uuid_ignored`.
- [ ] **Step 2:** run -> FAIL. **Step 3:** implement. **Step 4:** pass. **Step 5:** commit `"Add PhotoHealth quarantine rules"`.

### Task 3: Display manager reports per-photo failures
**Files:** Modify `pygame_display_manager.py` (`display_photo` :174, `_display_single_photo`, `_display_paired_photos`); Test `tests/test_health_integration.py`.
**Produces:** `display_photo(...) -> bool` (True only if every photo in the slide was drawn); `self.last_display_failures: List[Tuple[Dict, str, str]]` = `(photo_dict, reason, error_text)`, reset at the start of every `display_photo`. Reasons: `file_missing` (no path / not on disk, not exportable), `export_failed` (iCloud export returned None), `unsupported` (HEIC without support), `load_failed` (any other exception opening/decoding/resizing). A paired slide with either partner failing returns False and lists only the failing partner(s). `_display_error_message` is still called so something sensible is on screen if skipping is exhausted (verify it does not sleep/block; if it does, make it non-blocking).
- [ ] **Step 1: Failing tests** (real `PygameDisplayManager` under SDL dummy drivers as in `tests/test_integration_headless.py`; generated JPEGs): good photo -> `True`, failures `[]`; garbage-bytes `.jpg` -> `False`, `[(photo,'load_failed',...)]`; non-existent path without `needs_export` -> `file_missing`; pair with one garbage partner -> `False`, exactly one failure entry (the garbage one); failures list reset by the next successful call.
- [ ] **Step 2:** FAIL. **Step 3:** implement (replace every swallowed-error `return`/`except` in the two display paths with recorded failure + `False`; keep logging). **Step 4:** run new tests + `tests.test_integration_headless` -> pass. **Step 5:** commit `"Display manager reports per-photo failures"`.

### Task 4: PhotoManager + controller integration
**Files:** Modify `photo_manager.py` (:51 next to `self.blocklist`, `is_blocked` :666 and all callers in selection), `slideshow_controller.py` (`_display_slide_with_timer` ~:495-560, `_display_*_content` :718-840, `advance_slideshow` skip loop :171, `periodic_maintenance`, shutdown), `health.py`, `config.py`, `config_schema.json`; Test `tests/test_health_integration.py`.
**Produces:**
- Settings (config + schema, group `health`): `PLAYED_LOG_ENABLED` True; `PLAYED_LOG_RETENTION_DAYS` 365 (30-3650); `QUARANTINE_AFTER_FAILURES` 3 (1-10); `QUARANTINE_RETRY_DAYS` 7 (1-90).
- `PhotoManager.played_log: PlayedLog`, `PhotoManager.photo_health: PhotoHealth` (path `None` if `PLAYED_LOG_ENABLED` false -> in-memory only), `PhotoManager.is_excluded(photo_or_uuid) -> bool` = `is_blocked(...) or photo_health.is_excluded(uuid)`. **Every** selection path (`_next_from_bag`, non-smart loop, `get_on_this_day_index`, `_get_random_portrait_index_by_type`) switches from `is_blocked` to `is_excluded`; `is_blocked` stays for the dashboard/blocklist semantics.
- Controller: `_record_outcome(slide, ok: bool)` called from `_display_slide_with_timer` right after `_display_slide_content`: on success -> for each photo `photo_health.note_success` + `played_log.record_play(uuid, filename, kind, 'shown')`, storing `self._current_plays = [(play_id, time.monotonic())]`; on failure -> for each `(photo, reason, err)` in `display_manager.last_display_failures` (videos: set `self._last_video_failure=(photo,'video_failed'|'file_missing'|'export_failed',err)` inside `_display_video_content`; controller exceptions -> reason `display_error`, `MemoryError` -> `memory`) call `note_failure` and `record_play(..., outcome=reason, error=err)`. `_finish_current_play()` (sets `seconds`, capped at 3600) is called before showing the next slide, in `enter_sleep`, and in shutdown/`stop`.
- `_display_single_photo_content` / `_display_portrait_pair_content` return the bool from `display_photo` (stats counters only on True).
- After the skip loop is exhausted (`max_skips`), set `self._retry_advance_at = time.monotonic()+5`; `periodic_maintenance` calls `advance_slideshow(TriggerType.TIMER)` when due and not paused/asleep (so the show cannot stall on N consecutive bad slides).
- `HealthMonitor.snapshot` state gains `quarantined`, `locked`, `played_log_ok`, `plays_dropped` (passed through `_health_state()`).
- [ ] **Step 1: Failing tests** (headless controller + `PhotoManager` over generated JPEGs as in `tests/test_integration_headless.py`, injected fake clock into `photo_manager.photo_health._clock`): `test_shown_photo_is_logged` (advance 3 slides -> `plays` has 3 `shown` rows, `show_count` correct); `test_corrupt_photo_is_skipped_and_logged` (library of 5 + 1 garbage jpg: advancing 20 times never leaves a failed slide on screen, the garbage photo has a `load_failed` row, good photos still show); `test_failed_pair_partner_not_credited` (pair with one bad partner -> only bad one has failure, good one has no `shown` row and no strike); `test_exhausted_skips_schedule_retry` (library of only bad photos -> `advance_slideshow` returns False and `_retry_advance_at` set; `periodic_maintenance` later advances); `test_seconds_recorded_on_next_slide`; `test_sleep_closes_play`; `test_excluded_never_selected` (quarantine a photo; 200 `get_random_photo_index` + portrait picks never return it); `test_played_log_disabled_setting_runs_in_memory`; `test_health_file_contains_counts`.
- [ ] **Step 2:** FAIL. **Step 3:** implement. **Step 4:** whole suite `discover -s tests -q` -> OK. **Step 5:** commit `"Record plays and quarantine failing photos"`.

### Task 5: Recent shuffle
**Files:** Modify `photo_manager.py` (`_refresh_bag` :670, `_next_from_bag`, `_consume_from_bag`), `config.py`, `config_schema.json`; Test `tests/test_recent_shuffle.py`.
**Produces:** settings `RECENT_SHUFFLE_ENABLED` True, `RECENT_SHUFFLE_DAYS` 30 (1-365), `RECENT_SHUFFLE_WEIGHT` 3 (1-10, integer) in group `playback` next to `SMART_SHUFFLE`; `PhotoManager._is_recent(photo, now: datetime) -> bool` (module-level helper OK): converts tz-aware `date_taken` to naive local time; `None`/non-datetime -> False; recent iff `now-days <= d <= now+1 day`. Bag construction becomes `_build_bag(cache) -> List[int]`: every index once, plus `weight-1` extra copies of each recent index, shuffled; used by `_refresh_bag` (initial/reset/refill) and for newly appended photos. `_next_from_bag` never returns the same index twice in a row (skip/push back) unless it is the only candidate. `_consume_from_bag` still removes one copy. Applies only when `SMART_SHUFFLE` is on (document in schema description).
- [ ] **Step 1: Failing tests:** `test_recent_photos_about_3x_as_often` (100 old + 20 recent photos, dates relative to a pinned `now`, run 20 full cycles, mean shows of recent / old within 2.7-3.3); `test_old_photos_still_show_once_per_cycle`; `test_weight_one_equals_plain_shuffle` (bag length == n); `test_disabled_setting_plain_shuffle`; `test_no_immediate_repeat` (5000 picks, no two equal adjacent); `test_tz_aware_naive_none_and_future_dates` (mix of aware/naive/None/year-2099 dates: no exception, only in-window ones recent); `test_video_dates_count_too`; `test_excluded_recent_photo_skipped`; `test_partner_consumes_one_copy`.
- [ ] **Step 2:** FAIL. **Step 3:** implement. **Step 4:** full suite OK. **Step 5:** commit `"Add recent-photo shuffle weighting"`.

### Task 6: Stats + dashboard (remote page)
**Files:** Modify `slideshow_controller.py` (`get_stats`, `_execute_command`, `submit_command`, `COMMANDS`), `remote_server.py`, `blocklist.py`; Test `tests/test_dashboard.py`.
**Produces:**
- `BlockList.entries() -> List[Dict]` (`{uuid, filename, added}` newest first).
- `Controller.get_stats() -> Dict` : `{library, shown_today, shown_7d, shown_total, never_shown, top_shown[5], failures_by_reason, quarantined[...], locked[...], blocked[...]}`; each problem list capped at 200 entries; `never_shown` cached 60 s.
- `Controller.submit_command(cmd: str, arg: Optional[str] = None) -> bool`; queue holds `(cmd, arg)` tuples (also accept bare strings). New commands `unlock` (arg=uuid -> `photo_health.unlock`) and `unblock_id` (arg=uuid -> `blocklist.remove`); both require an arg matching `^[A-Za-z0-9-]{1,64}$`, else rejected. Existing `unblock` (undo last block) unchanged.
- `RemoteServer(submit, status, token, host, port, stats=None)`; `GET /api/stats` (token required; 404 when `stats` is None); `POST /api/command` accepts `{"cmd":..., "uuid":...}`; calls `submit(cmd)` when no arg, `submit(cmd, arg)` when present; unknown cmd -> 400; bad/missing required arg -> 400.
- Page: a "Photo health" section built **only with `textContent`/`createElement`** (never `innerHTML`); lists quarantined/locked/blocked with Unlock/Unblock buttons posting `{cmd, uuid}`.
- [ ] **Step 1: Failing tests** (ephemeral-port server as in `tests/test_features.py`): `/api/stats` 401 without token, 200 with; stats JSON has the keys above; `unlock` with valid uuid reaches controller and un-quarantines it; `unlock` without arg -> 400; uuid `"../x"` or 65 chars -> 400; filename `<img src=x onerror=alert(1)>` round-trips as plain JSON text; `test_page_never_uses_innerHTML` (page source from `GET /` contains no `innerHTML`); `unblock_id` removes only that uuid; old `submit(cmd)` one-arg callables still work; counts after 3 spaced failures show 1 quarantined.
- [ ] **Step 2:** FAIL. **Step 3:** implement. **Step 4:** full suite OK. **Step 5:** commit `"Add stats API, unlock commands and dashboard section"`.

### Task 7: On-frame summary overlay (`h`)
**Files:** Modify `main_pygame.py` (key map ~:291; `h` is free), `slideshow_controller.py` (key handler), `pygame_display_manager.py` (`show_info_overlay(lines, seconds)` stores state; drawn/cleared in `tick_overlays()` using `_base_frame`); Test `tests/test_dashboard.py`.
**Produces:** `Controller.toggle_health_overlay()` builds up to 12 text lines from `get_stats()` (counts, quarantined/locked/blocked totals, top problems) and calls `display_manager.show_info_overlay(lines, seconds=15)`; pressing `h` again or any navigation dismisses it. Read-only. Drawing happens only on the main thread.
- [ ] **Step 1: Failing tests:** `h` key shows overlay (frame differs from base frame in the overlay rect); a second `h` restores the base frame exactly; overlay auto-clears after 15 s (fake time); overlay calls from a non-main thread only store state (no pygame calls — same pattern as existing overlay thread test).
- [ ] **Step 2-5:** FAIL, implement, pass, commit `"Add on-frame health summary overlay"`.

### Task 8: Resilience hardening + watchdog test
**Files:** Modify `scripts/watchdog.sh` (add `WATCHDOG_DRY_RUN=1`: print `RESTART`/`OK` instead of acting; no other behavior change), `played_log.py` if gaps found; Test `tests/test_watchdog.py`, extend `tests/test_played_log.py`.
- [ ] **Step 1: Failing tests:** watchdog: fresh heartbeat + live pid -> `OK`; heartbeat older than `WATCHDOG_MAX_AGE` -> `RESTART`; missing heartbeat file -> `RESTART`; dead pid -> `RESTART` (all with temp health file, `PHOTO_SLIDESHOW_CACHE_DIR`, subprocess + `WATCHDOG_DRY_RUN=1`, skip test if `bash` missing). PlayedLog: DB file made read-only after open -> writes drop, show loop unaffected; second connection holding `BEGIN EXCLUSIVE` for 3 s -> `record_play` returns immediately, writer retries/drops without raising, recovers when released; `close()` twice is safe; `record_play` after `close()` is a no-op.
- [ ] **Step 2-5:** FAIL, implement, pass, commit `"Harden played log; test watchdog decisions"`.

### Task 9: End-to-end, smoke, docs
**Files:** Test `tests/test_health_integration.py`; Modify `DEVELOPMENT.md`.
- [ ] **Step 1: Failing test** `test_quarantine_retry_lock_lifecycle` (headless controller, library = 4 good + 1 garbage jpg + 1 deleted-from-disk entry, fake clock advanced 7 h per round with good photos showing in between): after 3 rounds both bad photos quarantined and never selected; clock +7 days -> both back in rotation, fail 3 more rounds -> `locked`; `unlock` via command -> back in rotation; stats and `/api/stats` agree throughout; slideshow never stalls (slides keep advancing every round). Also `test_outage_does_not_quarantine` (all photos fail for 50 advances, then recover -> `problems()` empty).
- [ ] **Step 2:** FAIL until earlier tasks done; **Step 3:** fix any gaps.
- [ ] **Step 4:** Update `DEVELOPMENT.md`: new modules, settings table rows, health rules, DB schema, dashboard/commands, `h` key, recent-shuffle semantics (bag-only, capture date), accepted gaps (orphaned DB rows for deleted photos remain; mid-playback video failures are not counted).
- [ ] **Step 5:** Verify: full `discover -s tests -q`; CI-style clean-venv run (`requirements-ci.txt`, SDL dummy); `bash -n` all `*.sh`; privacy grep `grep -rnE '/Users/[a-z]+/' --include='*' . | grep -v -E 'venv|DEVELOPMENT.md|\.github|\.git/|you|name|USER|alice|bob|<'` -> no hits; `scripts/smoke_app.sh venv 45 5` passes (isolated config; confirm live config md5 unchanged before/after).
- [ ] **Step 6:** Commit `"Played log, photo health, recent shuffle: docs and e2e tests"`; `git checkout main && git merge --ff-only feat/played-log && git branch -d feat/played-log`. **Stop; ask the user before any push.**
