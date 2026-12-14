# Played log, photo health, recent shuffle (design)

## Intent
The frame should remember what it has shown and what it could not show. Today a photo that
fails to load is skipped (max 3 in a row) and forgotten, so it is retried every cycle and nobody
can see which photos are broken. Goal: a per-photo history, self-healing handling of broken
photos, a dashboard that shows counts and problem photos, and a shuffle that favours new photos.

## Goals
- Played log: a record for every time a photo/video is shown, with summaries.
- Photo health: failed loads are counted, repeat offenders are quarantined, then locked.
- Dashboard of counts plus quarantined, locked and blocked photos, with unlock actions.
- Recent shuffle: photos/videos from the last 30 days get 3x chance.
- Resilience and a fuller test harness covering all of the above.

## Non-goals / anti-goals
- No background scanner that opens every photo up front (iCloud download cost). Possible later
  on top of the same database.
- Voice stays deferred.
- The log must never stop or slow the slideshow: any database failure is logged and ignored.
- No personal names or paths in the repo, tests or docs (public repo).

## Approaches considered
A. Failure counts in the played-log DB, quarantine rules (CHOSEN by user).
B. Background scanner of all photos: rejected (iCloud downloads, can still miss display failures).
C. Blocklist + manual report only: rejected (no self-healing, manual cleanup).

## Design (decided with the user)
**Health rules**
1. A photo that fails to display 3 times in a row becomes `quarantined` and is left out of the shuffle.
2. After 7 days it is retried (put back in the shuffle with its failure streak reset to 0).
3. If it then fails 3 more times in a row it becomes `locked`: excluded until manually unlocked.
4. A successful display at any time sets it back to `ok` and clears the streak.
Manual unlock returns a quarantined or locked photo to `ok`. Blocked photos (X key) stay in the
existing blocklist and are also shown on the dashboard.

**Played log**: SQLite file in the cache dir (`.photo_slideshow_played.db`, WAL).
- `plays`: id, photo uuid, filename, time, kind (photo/video/pair), outcome (shown/load_failed/
  file_missing/video_failed), error text, seconds on screen.
- `photo_state`: uuid, filename, first_seen, last_shown, show_count, fail_streak, total_fails,
  status (ok/quarantined/locked), quarantined_at, last_error.
- Summaries: totals today / 7 days / all time, number of photos never shown, most and least
  shown, failures by reason.

**Recent shuffle**: new settings `RECENT_SHUFFLE_ENABLED`, `RECENT_SHUFFLE_DAYS` (30),
`RECENT_SHUFFLE_WEIGHT` (3). "Recent" = capture date within the window. Recent photos are
entered into the shuffle bag `weight` times; pair partners and On This Day picks still consume
one copy; the same photo is never shown twice in a row.

**Dashboard**: a section on the existing remote page (token-protected `GET /api/stats`) showing
the summaries above and lists of quarantined, locked and blocked photos, each with an Unlock /
Unblock button (new allowed commands `unlock`, `unblock` by id). Also a key (`H`) that draws a
compact on-frame summary overlay (main thread only).

**Resilience**: DB corruption is moved aside (`.corrupt-<ts>`) and recreated; writes go through a
queue and a writer thread so the display loop never waits on disk; `plays` rows older than 365
days are pruned (per-photo totals kept). The watchdog scripts are tested against a fake health
file; installing the LaunchAgent on the frame is left to the user.

**Tests**: unit tests for rules and DB (including corruption, pruning, thread safety), weighted
shuffle statistics, remote `/api/stats` and unlock commands, a headless run with deliberately
corrupt and missing photos proving quarantine -> retry -> lock, settings-schema tests, and the
existing 161 tests stay green. DEVELOPMENT.md updated.

## My calls (please check)
- Quarantine counts consecutive failures; a success resets everything.
- Capture date (not date added) defines "recent".
- Unlock/unblock work from the remote page only when remote control is enabled; the on-frame
  overlay is read-only.
- 365-day retention for `plays`.

- Outage guard: a failure is not counted if the previous 3 slide attempts all failed (stops an
  iCloud/network outage quarantining the library); a photo gets at most one strike per 5 minutes.
- A "failing" list (1-2 strikes, not yet quarantined) is also shown on the dashboard.
- Recent shuffle works with Smart Shuffle (the bag) only.

## Left to the builder
Exact hook points in the controller, SQL, setting labels, dashboard layout.
