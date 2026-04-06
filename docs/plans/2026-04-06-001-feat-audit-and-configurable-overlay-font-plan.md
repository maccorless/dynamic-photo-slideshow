---
title: "feat: Full Project Audit + Configurable Overlay Font Size"
type: feat
status: active
date: 2026-04-06
---

# Full Project Audit + Configurable Overlay Font Size

## Overview

Two-part plan: (1) a comprehensive audit of the photo slideshow project addressing bugs, dead code, unnecessary dependencies, performance, and maintainability — with a conservative posture that avoids structural changes unless the ROI is clear; (2) a new feature allowing the user to configure overlay font size for readability from a distance, with text that wraps to a second line rather than exceeding the photo width.

## Problem Frame

The project has evolved through significant iteration (v2.0 photo-only -> v3.0 with video + voice). Each iteration introduced learnings that are baked into the current code. The user wants to preserve stability while cleaning up accumulated issues and adding one targeted feature.

The overlay text (date, location) is currently hardcoded at 36px with auto-shrink down to 12px. For a picture-frame use case viewed from across a room, this is too small — but simply increasing the font risks text overflowing the photo width.

## Requirements Trace

- R1. Remove dead code and unused imports without changing working behavior
- R2. Fix concrete bugs that could cause runtime crashes or incorrect behavior
- R3. Remove or justify every dependency — no unnecessary libraries
- R4. Improve performance in hot paths without structural rewrites
- R5. Add configurable overlay font size (user-settable, persisted in config)
- R6. Overlay text must never exceed photo width — wrap to second line if needed
- R7. No major structural changes unless 100% confident in ROI
- R8. Preserve installability and simplicity of the project
- R9. Ensure smooth upgrade path for existing installations (old builds) and clean installs (new builds)

## Scope Boundaries

- No refactoring of the threading model (timer, voice, video threads) — it works and has been battle-tested
- No replacing pygame-gui with manual drawing — the settings UI works
- No introducing new dependencies
- No changing the navigation/history system — complex but functional
- No changes to install.sh or launcher.sh — both are already solid
- No changes to photo_manager.py or photo filtering logic

## Context & Research

### Relevant Code and Patterns

- `pygame_display_manager.py:837` — overlay font size hardcoded to 36
- `pygame_display_manager.py:1519-1547` — `_calculate_optimal_font_size()` shrinks font to fit width
- `pygame_display_manager.py:830` — overlay text joined with ' . ' separator, rendered as single line
- `pygame_display_manager.py:887-960` — margin overlay for videos, also hardcoded to 36px
- `config.py:18-74` — DEFAULT_CONFIG dict with all settings
- `config_schema.json` — schema for settings UI
- `settings_window.py` — pygame-gui settings interface reads schema to build UI

### Key Findings from Audit

**Critical bugs (will crash at runtime):**
- `slideshow_controller.py` has orphaned `_start_timer()` method referencing undefined attributes (`timer_id_counter`, `active_countdown_threads`)
- Dead method `_display_photo_pair()` (~lines 876-930) calls `_display_video_content()` with wrong signature (4 args vs 1)
- Several attributes used in methods but never initialized in `__init__` (`last_advance_time`, `slideshow_timer`, `paused_timer_manager_id`)

**Dead code:**
- Multiple "REMOVED" comment blocks with orphaned methods still present in `slideshow_controller.py`
- Unused `import numpy as np` in `pygame_display_manager.py`
- `imageio` in requirements.txt is a transitive dep of moviepy, not directly imported

**Dependency assessment:**
- All core deps justified: osxphotos, Pillow, pygame-ce, pyvidplayer2, requests
- `pygame-gui` justified for settings UI
- `moviepy` justified as video metadata fallback (OpenCV removed due to SDL2 conflict)
- `imageio` redundant in requirements.txt (transitive via moviepy)
- `pillow-heif` and `SpeechRecognition` optional but properly feature-flagged with graceful fallback
- No unused dependencies found

**Performance:**
- Font recreation in `_render_photo_overlay()` and `_render_margin_overlay()` creates new font objects on every call — should cache by size
- `_calculate_optimal_font_size()` creates test fonts in a loop, could be optimized

**Config inconsistency:**
- `video_playback_enabled` in DEFAULT_CONFIG but `video_support_enabled` checked in code
- Validation for `portrait_pairing` (lowercase) but config key is `PORTRAIT_PHOTO_PAIRING`

**Install/update infrastructure:**
- `install.sh` — solid; handles existing installs, auto-installs Python via Homebrew, creates venv, desktop shortcut. No changes needed.
- `launcher.sh` — solid; auto-rebuilds broken venv, auto-creates missing config. No changes needed.
- `update.sh` — solid; preserves config/cache, updates deps, detects new config keys, handles stashed changes. No changes needed.
- `patch.sh` — solid; lightweight fast-forward-only code pull. No changes needed.
- `deploy.sh` — **bug**: hardcodes `photo-video-voice` branch (line 13) which is stale. Should use `main`.
- Config migration is automatic: `config.py` merges user config over DEFAULT_CONFIG, so new keys like `OVERLAY_FONT_SIZE` get their default automatically on existing installs.
- `photo_slideshow_config.json` template — needs updating to include new config key so fresh installs get it in their config file.

## Key Technical Decisions

- **Text wrapping over font shrinking**: When the configured font size produces text wider than the photo, wrap to multiple lines rather than shrinking the font. This preserves the user's readability intent. The existing auto-shrink algorithm remains as a final safety net for very long single words.
- **Single config key `OVERLAY_FONT_SIZE`**: Integer, default 36 (preserving current behavior), range 12-120. Exposed in settings UI under Display section.
- **Font caching**: Cache pygame font objects by size to avoid recreation every frame. Simple dict keyed by `(font_name, size)`.
- **Conservative dead code removal**: Remove only methods/imports that are provably unreachable. Verify each removal by grep for callers.
- **imageio stays in requirements.txt**: While transitive, pinning it explicitly prevents version drift issues with moviepy. Low cost to keep.

## Open Questions

### Resolved During Planning

- **Q: Should font size apply to margin overlays too?** Yes — both photo overlays and video margin overlays should respect the configured font size for consistency.
- **Q: How should multi-line wrapping work?** Word-wrap the overlay text at the photo width boundary. Each line gets its own text surface, stacked vertically within the same white background box. Separator ' . ' between date and location is a natural wrap point.
- **Q: Should we split the overlay into date line + location line by default?** No — keep the current joined format. Only wrap when the text exceeds available width at the configured font size.

### Deferred to Implementation

- **Q: Exact pixel spacing between wrapped lines** — will need visual tuning at implementation time
- **Q: Whether the margin overlay needs wrapping too** — margins are narrow, may need different treatment; assess during implementation

## Implementation Units

- [ ] **Unit 1: Remove dead code from slideshow_controller.py**

**Goal:** Clean up orphaned methods and undefined attribute references to eliminate crash risks

**Requirements:** R1, R2

**Dependencies:** None

**Files:**
- Modify: `slideshow_controller.py`

**Approach:**
- Remove orphaned `_start_timer()` method (references undefined `timer_id_counter`, `active_countdown_threads`)
- Remove dead `_display_photo_pair()` method (calls methods with wrong signatures)
- Remove any other methods with "REMOVED" comments that are still present as code blocks
- Grep for all callers before removing anything to confirm unreachability
- Initialize missing attributes in `__init__` with safe defaults: `self.last_advance_time = 0`, `self.slideshow_timer = None`, `self.paused_timer_manager_id = None`

**Patterns to follow:**
- Existing pattern of "# REMOVED: ..." comments marking deprecated code

**Test scenarios:**
- Happy path: App starts and runs slideshow without AttributeError crashes after dead code removal
- Happy path: Navigation (next/previous) still works after removing orphaned methods
- Edge case: Video playback still works after dead method removal (verify `_display_video_content` is not called via removed paths)

**Verification:**
- `grep -rn` for all removed method names returns zero results (no callers)
- App launches and displays photos/videos without errors

---

- [ ] **Unit 2: Remove unused imports and clean up requirements.txt**

**Goal:** Remove unused `numpy` import and fix minor dependency hygiene

**Requirements:** R1, R3

**Dependencies:** None

**Files:**
- Modify: `pygame_display_manager.py`
- Modify: `requirements.txt`

**Approach:**
- Remove `import numpy as np` from `pygame_display_manager.py` (unused)
- Add comment to `imageio` in requirements.txt clarifying it's pinned as a transitive dep of moviepy
- Verify no other unused imports across all source files

**Patterns to follow:**
- Existing comment style in requirements.txt (e.g., `# Removed: opencv-python-headless ...`)

**Test scenarios:**
- Happy path: App imports all modules without ImportError after numpy removal
- Edge case: Video playback still works (numpy was unused but verify no indirect usage through array operations)

**Verification:**
- `python -c "import pygame_display_manager"` succeeds
- No `numpy` references remain in production code

---

- [ ] **Unit 3: Fix config key inconsistencies**

**Goal:** Align config keys between DEFAULT_CONFIG, validation, and usage in code

**Requirements:** R2

**Dependencies:** None

**Files:**
- Modify: `config.py`

**Approach:**
- Fix validation: `portrait_pairing` -> `PORTRAIT_PHOTO_PAIRING` in `_validate_config_value()`
- Verify `video_playback_enabled` vs `video_support_enabled` usage — if one is dead, remove it; if both are used, alias them
- Search all `.py` files for each config key to map actual usage

**Patterns to follow:**
- Existing validation pattern in `_validate_config_value()`

**Test scenarios:**
- Happy path: Setting `PORTRAIT_PHOTO_PAIRING: false` in config file is respected at runtime
- Edge case: Setting `video_playback_enabled: false` in config actually disables video playback

**Verification:**
- Config keys in DEFAULT_CONFIG match keys checked in validation and keys read in code

---

- [ ] **Unit 4: Add font caching to overlay rendering**

**Goal:** Cache pygame font objects to avoid recreation on every overlay render call

**Requirements:** R4

**Dependencies:** None

**Files:**
- Modify: `pygame_display_manager.py`

**Approach:**
- Add `self._font_cache = {}` in `__init__`
- Create helper `_get_font(self, size: int) -> pygame.font.Font` that checks cache first, creates and caches on miss
- Replace all `pygame.font.SysFont('Arial', font_size)` / `pygame.font.Font(None, font_size)` calls in `_render_photo_overlay()`, `_render_margin_overlay()`, and `_calculate_optimal_font_size()` with `self._get_font(size)`
- Keep the Arial-with-fallback logic inside `_get_font()`

**Patterns to follow:**
- Existing `self.font` and `self.small_font` cached in `__init__` (lines 75-76) — extend this pattern

**Test scenarios:**
- Happy path: Overlay renders identically before and after caching (visual parity)
- Happy path: Second call with same font size returns cached object (no new Font creation)
- Edge case: Different font sizes in `_calculate_optimal_font_size` loop all get cached correctly

**Verification:**
- Overlays display correctly on photos and videos
- No visible rendering difference

---

- [ ] **Unit 5: Add `OVERLAY_FONT_SIZE` config setting**

**Goal:** Allow user to configure overlay font size via config file and settings UI

**Requirements:** R5

**Dependencies:** Unit 4 (font caching should be in place)

**Files:**
- Modify: `config.py`
- Modify: `config_schema.json`

**Approach:**
- Add `'OVERLAY_FONT_SIZE': 36` to DEFAULT_CONFIG (preserves current default)
- Add validation: integer, range 12-120
- Add to config_schema.json under "display" section with label "Overlay Font Size", description "Font size for date/location overlay text. Increase for readability from a distance.", unit "px"
- The settings UI will auto-discover it from the schema

**Patterns to follow:**
- Existing integer settings like `PHOTO_TIMER` and `TRANSITION_DURATION` in both config.py and config_schema.json

**Test scenarios:**
- Happy path: Default config loads with `OVERLAY_FONT_SIZE: 36` — no behavior change
- Happy path: Setting `OVERLAY_FONT_SIZE: 72` in config file is loaded and validated
- Edge case: Setting `OVERLAY_FONT_SIZE: 0` is rejected by validation
- Edge case: Setting `OVERLAY_FONT_SIZE: 200` is rejected by validation (exceeds max 120)
- Happy path: Setting appears in settings UI under Display tab

**Verification:**
- Config loads without errors
- Setting visible and editable in settings window

---

- [ ] **Unit 6: Implement multi-line text wrapping for overlays**

**Goal:** When overlay text at the configured font size exceeds photo width, wrap to multiple lines instead of shrinking the font

**Requirements:** R5, R6

**Dependencies:** Unit 4, Unit 5

**Files:**
- Modify: `pygame_display_manager.py`

**Approach:**
- Read `OVERLAY_FONT_SIZE` from config instead of hardcoded 36 in `_render_photo_overlay()` and `_render_margin_overlay()`
- Replace `_calculate_optimal_font_size()` with `_wrap_overlay_text()` that:
  1. Gets the font at configured size
  2. Measures total text width
  3. If it fits, return as single-line list
  4. If not, split at ' . ' separators first (natural content boundaries)
  5. If any line still exceeds width, word-wrap that line
  6. As a final safety net, if a single word exceeds width, fall back to font shrinking for that line only
- Update `_render_photo_overlay()` to render multiple text surfaces stacked vertically within one white background box
- Calculate background height as `(line_count * line_height) + ((line_count - 1) * line_spacing) + (2 * padding)`
- Each line centered horizontally within the background
- Preserve existing placement (TOP/BOTTOM) and alignment (LEFT/CENTER/RIGHT) logic

**Patterns to follow:**
- Existing `_render_photo_overlay()` structure for single-line rendering — extend it rather than rewrite
- Keep the same visual style: black text, white background, 8px padding, 20px screen edge margin

**Test scenarios:**
- Happy path: Short text at default 36px renders identically to current behavior (single line)
- Happy path: Font size set to 72px on a typical date+location overlay wraps to two lines
- Happy path: Each wrapped line is centered within the white background
- Edge case: Very long location name wraps to 3+ lines at large font size
- Edge case: Single word longer than photo width triggers font shrinking for that word
- Edge case: Empty overlay text (no date, no location) renders nothing (no crash)
- Edge case: Very small photo width (portrait pair) still wraps correctly
- Integration: Video margin overlay also respects configured font size
- Integration: Overlay placement TOP vs BOTTOM correctly accounts for multi-line height

**Verification:**
- Overlay text never extends beyond photo boundaries
- Text is readable at configured size from across a room
- Visual appearance matches current style (white box, black text, same positioning)

---

- [ ] **Unit 7: Fix deploy.sh branch and update config template for install/upgrade**

**Goal:** Ensure both fresh installs and upgrades of existing builds get the new config seamlessly

**Requirements:** R8, R9

**Dependencies:** Unit 5 (new config key must be defined first)

**Files:**
- Modify: `deploy.sh`
- Modify: `photo_slideshow_config.json` (template config copied during install)

**Approach:**
- Fix `deploy.sh` line 13: change hardcoded `photo-video-voice` branch to `main`
- Fix `deploy.sh` line 22: change `git checkout photo-video-voice` to `git checkout main`
- Fix `deploy.sh` line 23: change `git pull origin photo-video-voice` to `git pull origin main`
- Add `OVERLAY_FONT_SIZE: 36` to `photo_slideshow_config.json` template so fresh installs include it
- Verify that existing installs (users who already have `~/.photo_slideshow_config.json` without `OVERLAY_FONT_SIZE`) will get the default value of 36 automatically via `config.py` DEFAULT_CONFIG fallback

**Upgrade path verification:**
- **New install:** `install.sh` clones repo, copies `photo_slideshow_config.json` -> `~/.photo_slideshow_config.json`. Template now includes `OVERLAY_FONT_SIZE`.
- **Existing install via update.sh:** Pulls new code, installs new deps (none in this case). User's config is preserved. Missing `OVERLAY_FONT_SIZE` key falls back to default 36 via `config.py`. `update.sh` will show "New configuration options available" if template has more keys than user config.
- **Existing install via patch.sh:** Pulls code only, no dep update. Same config fallback applies.

**Patterns to follow:**
- Existing branch references in `install.sh` (already uses `main`)

**Test scenarios:**
- Happy path: `deploy.sh` in a fresh clone checks out and pulls from `main` branch
- Happy path: Fresh install gets `OVERLAY_FONT_SIZE` in config template
- Happy path: Existing user config without `OVERLAY_FONT_SIZE` loads successfully with default 36
- Edge case: User has hand-edited config with extra keys — preserved after update

**Verification:**
- `grep "photo-video-voice" deploy.sh` returns zero matches
- `photo_slideshow_config.json` contains `OVERLAY_FONT_SIZE`
- App starts correctly with both a fresh config and an existing config missing the new key

---

- [ ] **Unit 8: Verify and test end-to-end**

**Goal:** Validate all changes work together without regressions

**Requirements:** R7, R8

**Dependencies:** Units 1-7

**Files:**
- Test: manual testing with `python main_pygame.py`

**Approach:**
- Run the slideshow with default config — verify identical behavior to pre-change
- Set `OVERLAY_FONT_SIZE: 72` and verify wrapping works on photos with long overlay text
- Set `OVERLAY_FONT_SIZE: 12` and verify small text still works
- Test with videos (pillarbox/letterbox margins)
- Test settings window — verify new font size setting appears and can be changed
- Navigate forward/back to verify no crashes from dead code removal
- Check logs for any new warnings or errors

**Test expectation: none** — manual integration testing, no automated test files

**Verification:**
- App starts cleanly
- Photos display with correctly sized, wrapped overlays
- Videos play with margin overlays at configured size
- Settings window shows and saves font size
- No crashes during extended slideshow run
- Simulate upgrade: remove `OVERLAY_FONT_SIZE` from user config, restart — app uses default 36

## System-Wide Impact

- **Interaction graph:** Overlay rendering is called from `_display_photo_with_overlay()` and video display paths. Font caching is shared across all overlay rendering. Config change propagates through settings_manager -> config -> display_manager.
- **Error propagation:** Font wrapping failures should fall back to single-line shrinking (existing behavior). Config validation rejects out-of-range values at load time.
- **State lifecycle risks:** Font cache grows with distinct sizes used; bounded by the `_calculate_optimal_font_size` loop range (12 to configured max). No cleanup needed — cache lives for app lifetime.
- **API surface parity:** Settings window auto-discovers new config from schema — no separate UI code needed.
- **Unchanged invariants:** Photo loading, video playback, voice commands, timer management, navigation history — all unchanged. The overlay is purely a rendering concern.

## Risks & Dependencies

| Risk | Mitigation |
|------|------------|
| Dead code removal accidentally removes something that IS called | Grep for every method name before removing; test immediately after |
| Font wrapping changes overlay appearance for existing users | Default font size 36 preserves current behavior exactly; wrapping only activates when text exceeds width |
| Large font sizes make overlay box too tall, covering too much photo | Natural constraint: user controls the size, and the box is semi-transparent white — they can adjust to taste |
| Config migration: existing user configs won't have OVERLAY_FONT_SIZE | DEFAULT_CONFIG provides fallback; missing keys use defaults automatically (existing pattern in config.py:106-114) |
| deploy.sh branch change could confuse users on photo-video-voice branch | All active work is on main now; photo-video-voice was merged long ago |

## Sources & References

- Related code: `pygame_display_manager.py` overlay rendering (lines 800-960, 1519-1547)
- Related code: `config.py` DEFAULT_CONFIG and validation
- Related code: `config_schema.json` settings UI schema
- Related code: `slideshow_controller.py` dead code areas
