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

To add a setting: add it to `DEFAULT_CONFIG` (+ validation), add it to the schema with the **same default**, add a test if it has behavior. Settings the app only reads at startup get `"requires_restart": true` (shown with `*`).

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
| `log_level` | INFO | `DEBUG`/`INFO`/`WARNING`/`ERROR` |

## Controls

`Space` pause/resume, `Left`/`Right` back/next, `X` never show this photo again (all photos on the slide), `U` undo the last never-show, `Shift` filename overlay, `Esc` quit. Any key or the remote wakes a sleeping frame.

The block list is `~/.photo_slideshow_blocklist.json` (UUIDs only; nothing is changed in the Photos library). Delete an entry or the file to show a photo again.

## Remote control (optional)

Set `REMOTE_CONTROL_ENABLED` and restart. The URL, including a secret token, is written to `~/.photo_slideshow_remote_url.txt` (mode 0600; the token is never logged). Open it on a phone on the same network. Commands: next, back, pause/resume, never-show, undo, sleep, wake. Traffic is plain HTTP, so only use it on a network you trust, or bind to `127.0.0.1` and tunnel in.

## Resilience

- The app writes `~/.photo_slideshow_health.json` about every 10 s.
- If no slide is shown for `2 x slide time + 60 s` while playing, the controller logs an error and forces an advance (`STALL_RECOVERY_ENABLED`).
- `scripts/install_watchdog.sh --load` installs a LaunchAgent that restarts the app if the heartbeat goes stale or the process is gone (`scripts/watchdog.sh`).
- The log is `~/.photo_slideshow.log` (rotating, 5 MB x 3).

## Testing

```bash
venv/bin/python -W ignore -m unittest discover -s tests      # ~160 tests, about 15 seconds
```

- **Unit tests** cover each module. **`tests/test_integration_headless.py`** drives the real controller + pygame display + photo manager against generated JPEGs using SDL's dummy drivers (no screen, Photos library or network): navigation, history, pause/resume, timer expiry, block list, sleep, commands.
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
