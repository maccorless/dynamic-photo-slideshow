# Development Guide

How to work on the Photo Slideshow. For installing and using it, see `README.md` and `INSTALL.md`.

## Repository rules

- **One branch: `main`.** Do work on a short-lived branch, merge it, then delete it (local and remote). No long-lived feature, hotfix or release branches, and no worktrees.
- **Tags** `v1.0`, `v2.0` mark old baselines. Roll back with `git checkout <tag>`; don't keep branches for them.
- **The repo is public.** No real names, album names, or `/Users/<name>` paths in code, docs, tests, commits or fixtures. Use `Alice`, `Bob`, `/Users/alice/...`. The live `~/.photo_slideshow_config.json` is personal and is never committed or touched by tests.
- Pushing to GitHub is a deliberate step; CI runs on every push to `main` and on pull requests.

## Layout

| File | Role |
|---|---|
| `main_pygame.py` | Entry point and the **main loop** (the only place pygame is driven) |
| `slideshow_controller.py` | One entry point, `advance_slideshow`, for every trigger (timer, keys, remote); history, pause, sleep, block list, stall recovery, commands |
| `photo_manager.py` | Photos library access, filtering, cache, shuffle bag, On This Day, portrait pairing |
| `pygame_display_manager.py`, `video_manager.py` | Rendering, overlays, video playback |
| `slide_timer_manager.py` | Per-slide timers. Timers only set `controller.timer_advance_requested`; the main loop acts on it |
| `config.py`, `settings_manager.py`, `settings_window.py`, `config_schema.json` | Settings (see below) |
| `blocklist.py` | "Never show again" list (persistent, atomic, undoable) |
| `schedule.py` | Night sleep window (`23:00`-`07:00`, overnight aware) |
| `health.py` | Heartbeat file and stall detection |
| `played_log.py` | SQLite play history and per-photo health state (best effort; its errors never reach the show) |
| `photo_health.py` | Strike, quarantine and lock rules on top of the played log; answers "is this photo excluded?" |
| `remote_server.py` | Optional phone control page + JSON API (off by default) |
| `location_service.py` | Reverse geocoding with backoff |
| `voice_*.py` | Voice commands. **On hold** (not working on this hardware; see backlog) |

### Threading rule
pygame must only be touched from the **main thread** on macOS. Anything running elsewhere (timer threads, the remote server, voice) must queue work: `controller.submit_command(...)`, or set a flag the main loop reads. The main loop calls `process_pending_commands()` and `periodic_maintenance()` about once a second for the sleep schedule, stall recovery and heartbeat.

## Settings

Three places must agree, and a test enforces it (`tests/test_settings_schema.py`):

1. `config.py` `SlideshowConfig.DEFAULT_CONFIG` + `_validate_config_value` (what the app uses)
2. `config_schema.json` (what the Settings window shows: type, range, default, `requires_restart`)
3. The live file `~/.photo_slideshow_config.json` (flat keys; unknown keys are preserved on save; a corrupt file is moved to `*.corrupt-<time>` and defaults are used)

To add a setting: add it to `DEFAULT_CONFIG` (+ validation), add it to the schema with the **same default**, add a test if it has behavior. Settings the app only reads at startup get `"requires_restart": true` (shown with a "Restart needed" tag).

### The Settings window (`settings_window.py`)
- **Layout**, computed from the real screen size when it opens: the window is ~85% of the screen, capped at 1100x760 and centred. A left sidebar has one button per schema group (`label`; "Voice Commands" shortens to "Voice" only if it does not fit); Up/Down switch pages when no text field has focus. The right side shows the selected group's page: a large title, then one row per setting in a scrolling container (scrollbar appears when needed). A row is the label (bold), the schema `description` wrapped underneath in muted text, the control in a fixed right-hand column with the schema `unit` next to numbers, and a "Restart needed" tag for `requires_restart`. Booleans are On/Off toggle buttons (plain text, no glyphs), enums are dropdowns (they open upwards when the list would not fit below), other types are text fields with the same validation as before. The footer holds the status line (bad input, value restored) and the Done button; Esc also closes. The Display page ends with the read-only "Newest photo taken ... last check: ..." line.
- Every page is built when the window opens (so `setting_widgets` has every `"group.setting"`); only the selected one is visible. `select_group(name)` switches pages.
- **Theme**: `settings_theme.json` (pygame_gui theme; dark palette, accent `#4f8cff`, bundled `noto_sans` font only, so nothing depends on system fonts). Object ids used by the code: `#settings_window`, `#sidebar`, `#nav_button`/`#nav_selected`, `#page_title`, `#setting_title`, `#setting_desc`, `#unit_label`, `#restart_tag`, `#toggle_on`/`#toggle_off`, `#setting_entry`, `#setting_dropdown`, `#divider`, `#info_text`, `#status_label`, `#done_button`.
- **Render tool**: `venv/bin/python scripts/render_settings.py OUT_DIR [--size WxH]` renders every page (plus a scrolled page, a flipped toggle, open dropdowns and a validation error) to PNGs headlessly, with temp dirs and an isolated config; it exits 1 if pygame_gui warns that a label is too small. Check 1024x768 and 1440x900 after layout or theme changes; `tests/test_integration_headless.py` checks the same things automatically.

### Settings added with the recent feature batch
| Key | Default | Meaning |
|---|---|---|
| `SMART_SHUFFLE` | true | Every photo once per cycle before repeats |
| `ON_THIS_DAY_MODE` | off | `off` / `mixed` / `only`: photos from today's date in earlier years |
| `ON_THIS_DAY_WEIGHT` | 0.25 | Mixed mode: share of slides that are memories |
| `ON_THIS_DAY_WINDOW_DAYS` | 3 | +/- days around today |
| `SCHEDULE_ENABLED` | false | Blank the frame overnight |
| `SCHEDULE_SLEEP_START` / `_END` | 23:00 / 07:00 | Sleep window (24h `HH:MM`) |
| `SCHEDULE_DISPLAY_SLEEP` | false | Also sleep the Mac's display (`pmset displaysleepnow`) |
| `REMOTE_CONTROL_ENABLED` | false | Serve the phone remote (restart needed) |
| `REMOTE_CONTROL_PORT` / `_BIND` | 8765 / 0.0.0.0 | Use `127.0.0.1` to keep it on this Mac |
| `STALL_RECOVERY_ENABLED` | true | Force a new slide if the show stops advancing |
| `PLAYED_LOG_ENABLED` | true | Keep the play history database (off: health runs in memory only) Needs restart. |
| `PLAYED_LOG_RETENTION_DAYS` | 365 | Play rows older than this are pruned at startup (30-3650) Needs restart. |
| `QUARANTINE_AFTER_FAILURES` | 3 | Strikes before a photo is quarantined (1-10) Needs restart. |
| `QUARANTINE_RETRY_DAYS` | 7 | How long a quarantined photo is left out before one more chance (1-90) Needs restart. |
| `RECENT_SHUFFLE_ENABLED` | true | Recent photos appear more often (needs `SMART_SHUFFLE`) |
| `RECENT_SHUFFLE_DAYS` | 30 | "Recent" = capture date within this many days (1-365) |
| `RECENT_SHUFFLE_WEIGHT` | 3 | Copies of a recent photo per shuffle cycle (1-10; 1 = off) |
| `ANNIVERSARY_HIGHLIGHT` | true | A photo taken on today's month/day in an earlier year (`anniversary.py`; Feb 29 counts on Feb 28 in non-leap years) shows its date in a bright yellow box, regardless of On This Day. Photos and videos. |
| `ANNIVERSARY_FRAME` | true | Also a thin yellow frame around the photo (photos only; each photo of a pair is judged on its own) |
| `ANNIVERSARY_BOOST` | 1 | Shuffle copies of an anniversary photo (1-10; 1 = off, needs `SMART_SHUFFLE`). A photo that is also recent gets the larger weight, not the product. When the date rolls over mid-cycle, that day's anniversary photos are mixed into the running bag. |
| `include_unanalyzed_recent_days` | 7 | With a People filter, photos newer than this many days that Photos has not face-scanned yet are also shown (0-365; 0 = off). Faceless photos (scenery, screenshots) match too, so keep it short. On the Settings window's Filters page; applies when Settings closes (the list is reloaded from album + filters, like startup). |
| `log_level` | INFO | `DEBUG`/`INFO`/`WARNING`/`ERROR` |

## Controls

`Space` pause/resume, `Left`/`Right` back/next, `X` never show this photo again (all photos on the slide), `U` undo the last never-show, `Shift` filename overlay, `H` library health overlay, `Esc` quit. Any key or the remote wakes a sleeping frame.

The block list is `~/.photo_slideshow_blocklist.json` (UUIDs only; nothing is changed in the Photos library). Delete an entry or the file to show a photo again.

## Played log and photo health

`played_log.py` writes `~/.photo_slideshow_played.db` (in the cache directory) from one background thread; a full queue drops the write rather than slow the show, and any database trouble turns the log into a no-op. A file that is not a valid database is moved aside (with its `-wal`/`-shm` files) and recreated.

- **`plays`**: `id, uuid, filename, ts, kind` (`photo`/`pair`/`video`), `outcome` (`shown`, a failure reason, or a neutral reason), `error`, `seconds` (how long it stayed up, capped at one hour, filled in when the next slide replaces it). Rows older than `PLAYED_LOG_RETENTION_DAYS` are pruned at startup. The database and its `-wal`/`-shm` files are created mode 0600.
- **`photo_state`**: one row per photo, `uuid` primary key: `filename, first_seen, last_shown, show_count, fail_streak, total_fails, episodes, status` (`ok`/`quarantined`/`locked`), `quarantined_at, last_error, last_reason, last_strike_ts`. Never pruned.

### Health rules
- A failed display (`load_failed`, `file_missing`, `export_failed`, `unsupported`, ...) is a **strike**. A shown photo clears its streak, status and episodes.
- **3 strikes in a row** (`QUARANTINE_AFTER_FAILURES`) quarantine the photo: it is never selected for `QUARANTINE_RETRY_DAYS` (7). After that it is back on probation (selectable and re-added to the shuffle bag); **3 more strikes lock it** until someone unlocks it; one success clears it.
- Not strikes: `memory`, `shutdown` (reserved, not produced yet), `transient` (I/O errors, a vanished `/Volumes` mount), `test`, `display_error`. Strikes on the same photo are at least 5 minutes apart.
- **Outage guard:** 3 distinct photos failing one after another with no success in between look like an outage (disk gone, no memory), so further failures are not struck and the provisional strikes of that run are rolled back.
- **Latency, in plain words:** a failure happens only when the photo comes up, so a normal photo needs about 3 shuffle cycles (3 appearances) to be quarantined; recent photos (several copies per cycle) get there sooner. Locking takes about 3 more cycles after the 7-day retry. Failed slides are skipped immediately; if everything fails in a row the controller retries after 5, 15, 60, then every 300 s.

### Dashboard
- The remote page has a library-health section fed by `GET /api/stats` (token required; only served when the app supplies stats): one summary line (library size, never shown, shown today / 7 days / total) and the quarantined, failing, locked and blocked lists (capped at 200). `GET /api/stats` additionally returns top shown, failures by reason and the true list counts (`counts`); the page does not render those. `unlock` and `unblock_id` are commands that carry a photo id (`[A-Za-z0-9-]`, up to 64 chars) and run on the main thread, which also puts the photo back into the bag.
- Key **`h`** shows a read-only health summary on the frame for 15 s (press again to dismiss). It also works over a video.

### Recent shuffle
Applies only to the Smart Shuffle bag (`SMART_SHUFFLE` on). Photos whose **capture date** is within `RECENT_SHUFFLE_DAYS` get `RECENT_SHUFFLE_WEIGHT` copies in each cycle (shuffled in with the rest; a repeat right after itself is avoided), so they show about 3x as often. It takes effect when the next cycle's bag is built, not mid-cycle. Photos without a date count as not recent.

### Accepted gaps
- Rows for photos deleted from the library stay in the database (orphans).
- Failures during video playback after it started are not counted; only a clip that fails to start is.
- A photo's first failure inside an outage is not recorded (outage guard).
- 4 or more adjacent bad photos, or bad photos alternating with each other, look like an outage and are not struck.
- Failure rows exist only for strikes plus rate-limited rows (one per reason per 5 min) for neutral reasons; unlock/unblock leave no row.
- `never_shown` is an approximation (library minus photos the health state has seen shown; it restarts from zero if the log is disabled or reset).
- The stats numbers are cached for 30 s.
- Long Wi-Fi outage with a mixed library: cloud-only photos fail with `export_failed` between local successes, so the outage guard (3 consecutive distinct failures) may not trip and those photos can be quarantined and eventually locked; unlock them from the dashboard (or the `unlock` command).
- Export cache pruning (over ~4 GB) triggers a re-export of an export-backed photo or video, not a strike.
- The app does not install the frame's watchdog LaunchAgent; use `scripts/install_watchdog.sh --load`.

## Remote control (optional)

Set `REMOTE_CONTROL_ENABLED` and restart. The URL, including a secret token, is written to `~/.photo_slideshow_remote_url.txt` (mode 0600; the token is never logged). Open it on a phone on the same network. Commands: next, back, pause/resume, never-show, undo, sleep, wake. Traffic is plain HTTP, so only use it on a network you trust, or bind to `127.0.0.1` and tunnel in.

## Resilience

- The app writes `~/.photo_slideshow_health.json` about every 10 s.
- If no slide is shown for `2 x slide time + 60 s` while playing, the controller logs an error and forces an advance (`STALL_RECOVERY_ENABLED`).
- `scripts/install_watchdog.sh --load` installs a LaunchAgent that restarts the app if the heartbeat goes stale or the process is gone (`scripts/watchdog.sh`).
- `scripts/watchdog.sh` can be dry-run for tests: `WATCHDOG_DRY_RUN=1` prints `OK` or `RESTART` and touches nothing; `WATCHDOG_PGREP_PATTERN` (default `main_pygame.py`) is what it looks for, and `WATCHDOG_LOG` redirects its log.
- The log is `~/.photo_slideshow.log` (rotating, 5 MB x 3).

## Testing

```bash
venv/bin/python -W ignore -m unittest discover -s tests      # ~340 tests, about 30 seconds
```

- **Unit tests** cover each module. **`tests/test_integration_headless.py`** drives the real controller + pygame display + photo manager against generated JPEGs using SDL's dummy drivers (no screen, Photos library or network): navigation, history, pause/resume, timer expiry, block list, sleep, commands. **`tests/test_health_integration.py`** adds the health lifecycle end to end (fake clock, scripted selection, real `/api/stats`).
- **Real-app smoke test:** `scripts/smoke_app.sh [seconds] [slide_timer]` runs the actual app for 45 s with a **5 s slide timer** on an **isolated copy of the config and log directory** (`PHOTO_SLIDESHOW_CONFIG_DIR`, `PHOTO_SLIDESHOW_LOG_DIR`), so the live config and its 90 s timer are never touched. It needs the Photos library and kills any running `main_pygame.py`, so don't run it while the frame is in use.
- **Test timer rule:** when running the app or an integration test, always use a **5 second** slide timer, never the live 90 s.
- Use env overrides (`PHOTO_SLIDESHOW_BASE_DIR`, `_CONFIG_DIR`, `_CACHE_DIR`, `_LOG_DIR`) or `PathConfig.create_for_testing(tmp)` to keep tests out of `$HOME`.
- For a regression, write the failing test first and confirm it fails on the old code.

## CI

`.github/workflows/ci.yml` (macOS, Python 3.13, `requirements-ci.txt`, dummy SDL drivers): compiles everything, syntax-checks the shell scripts, runs the full test suite, and fails if a hard-coded home-directory path appears in tracked files. Pushing a workflow file needs a token with the `workflow` scope (`gh auth refresh -s workflow`).

## Backlog (from the code review)

Fixed: slide-timer/pause races, video pairing, geocoder hammering, photo-cache merge, settings key loss and non-atomic saves, schema/config mismatches, destructive install scripts, personal data in the repo, overlays drawn from background threads (countdown/voice are now drawn by `tick_overlays()` on the main thread), Settings window (keeps a user's pause, swallows input while open, reports bad input, no cumulative dimming, filter reload applied on the main thread), blocking video playback (now `play_video` starts it and `tick_video()` runs it from the main loop, so keys, the remote and the sleep schedule keep working), EXIF rotation and non-RGB images, truncated/unbounded iCloud export cache, `path_config` (`~` expansion, private new dirs, `from_dict`).

Accepted / deferred:

1. **Deleted photos** stay in the cache until restart (accepted).
2. **Voice (deferred):** the `voice_*` keyword settings and threshold are ignored; any word in a sentence triggers an action; audio goes to Google. The smallest fix is an on-device provider (Vosk/whisper), or drop the feature.
3. **GitHub still serves pre-purge commits** by URL and via old pull-request refs (accepted; only GitHub Support or recreating the repo removes them).
4. Real-frame check still worth doing by eye: portrait iPhone clips (the `-noautorotate` patch), and a long video with pause/resume.

## Video playback model

`display_video` -> `play_video` loads the clip and returns immediately. Each main-loop iteration calls `display_manager.tick_video()`, which draws a frame, pauses/resumes when `controller.is_paused` changes (paused time is not counted), loops short clips up to half of `VIDEO_MAX_TIMER`, and on the natural end calls the completion callback, which sets `timer_advance_requested`. Showing a photo, sleeping or stopping calls `_end_video()` (no callback). A clip that fails to load returns `False`; the controller skips it (bounded auto-skip) with no blocking error screen.
