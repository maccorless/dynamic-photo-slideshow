"""
Settings Window - pygame_gui based settings interface.

Layout (all sizes computed from the real screen size when the window opens):

    +-----------+------------------------------------------------+
    | SETTINGS  |  Page title (selected group)                   |
    | Display   |  Label              [control] unit             |
    | Video     |  description, wrapped, muted                   |
    | Photos    |  -------------------------------------------   |
    | ...       |  (one scrolling page per schema group)         |
    |           +------------------------------------------------+
    |           |  status line                         [ Done ]  |
    +-----------+------------------------------------------------+

Every group's page is built when the window opens (so ``setting_widgets`` holds every setting);
only the selected page is visible. Colours and fonts live in settings_theme.json.
"""

import os
import time
import pygame
import pygame_gui
import logging
from typing import Optional, Callable, Dict, Any, List
from settings_manager import SettingsManager


# Fonts (must match settings_theme.json; all are pygame_gui's bundled Noto Sans)
FONT_NAME = "noto_sans"
FONT_TITLE = (15, True)       # setting label
FONT_DESC = (13, False)       # description under the label
FONT_HEADING = (22, True)     # page title
FONT_NAV = (15, False)        # sidebar buttons (selected: bold)
FONT_SMALL = (12, False)      # unit, info line, sidebar header
FONT_TAG = (11, True)         # "Restart needed"
FONT_CONTROL = (14, False)    # entries, dropdowns, toggles, Done

# Shorter sidebar names for groups whose schema label does not fit
NAV_SHORT_LABELS = {"voice": "Voice"}

RESTART_TAG_TEXT = "Restart needed"


class SettingsWindow:
    """Settings window overlay for slideshow configuration."""

    # Window size relative to the screen, and its upper bound
    SIZE_FRACTION = 0.85
    MAX_SIZE = (1100, 760)
    FOOTER_HEIGHT = 64
    SCROLLBAR_ROOM = 34      # pygame_gui's vertical scrollbar (20px) plus a gap

    def __init__(self, screen: pygame.Surface, settings_manager: SettingsManager, controller=None):
        """
        Initialize settings window.

        Args:
            screen: Pygame display surface
            settings_manager: SettingsManager instance
            controller: Optional slideshow controller for live updates
        """
        self.logger = logging.getLogger(__name__)
        self.screen = screen
        self.settings_manager = settings_manager
        self.controller = controller

        self._compute_geometry()

        # Window state
        self.is_visible = False
        self.manager: Optional[pygame_gui.UIManager] = None
        self.window: Optional[pygame_gui.elements.UIPanel] = None

        # Callback for when window closes
        self.on_close_callback: Optional[Callable] = None

        # UI elements (will be created in show())
        self.done_button: Optional[pygame_gui.elements.UIButton] = None
        self.ok_button: Optional[pygame_gui.elements.UIButton] = None   # old name of done_button
        self.nav_buttons: Dict[str, pygame_gui.elements.UIButton] = {}  # group -> sidebar button
        self.pages: Dict[str, pygame_gui.elements.UIScrollingContainer] = {}  # group -> page
        self.page_title = None
        self.current_group: Optional[str] = None
        self.setting_widgets: Dict[str, Any] = {}  # Track all setting widgets ("group.setting")
        self.row_parts: Dict[str, Dict[str, Any]] = {}  # "group.setting" -> title/desc/unit/tag
        self.status_label = None                    # one-line feedback (bad input etc.)
        self._status_until = 0.0
        self._backdrop: Optional[pygame.Surface] = None   # the slide as it was when we opened

        self.logger.debug(f"Settings window initialized: {self.window_width}x{self.window_height}")

    # ---- geometry ----------------------------------------------------------------------------
    def _compute_geometry(self) -> None:
        """Size the window from the current screen: ~85% of it, capped, centred, never clipped."""
        self.screen_width = self.screen.get_width()
        self.screen_height = self.screen.get_height()
        max_w, max_h = self.MAX_SIZE
        self.window_width = max(1, min(int(self.screen_width * self.SIZE_FRACTION), max_w,
                                       self.screen_width))
        self.window_height = max(1, min(int(self.screen_height * self.SIZE_FRACTION), max_h,
                                        self.screen_height))
        self.window_x = (self.screen_width - self.window_width) // 2
        self.window_y = (self.screen_height - self.window_height) // 2

        # Inner layout
        self.sidebar_width = 200 if self.window_width >= 1000 else (176 if self.window_width >= 760 else 150)
        self.content_pad = 32 if self.window_width >= 1000 else 24
        rows_width = self.window_width - self.sidebar_width - 2 * self.content_pad - self.SCROLLBAR_ROOM
        self.control_col_width = max(180, min(280, int(rows_width * 0.42)))

        # Background overlay surface (semi-transparent)
        self.overlay = pygame.Surface((self.screen_width, self.screen_height))
        self.overlay.set_alpha(128)  # 50% transparency
        self.overlay.fill((0, 0, 0))  # Black

    # ---- fonts ---------------------------------------------------------------------------------
    def _font(self, spec):
        size, bold = spec
        return self.manager.get_theme().get_font_dictionary().find_font(size, FONT_NAME, bold=bold)

    def _text_width(self, text: str, spec) -> int:
        return self._font(spec).get_rect(text).width

    def _line_height(self, spec) -> int:
        f = self._font(spec)
        return max(f.get_rect("Agjy|").height, spec[0]) + 4

    def _wrap(self, text: str, spec, width: int) -> List[str]:
        """Greedy word wrap so every line fits ``width`` pixels in the given font."""
        lines: List[str] = []
        for paragraph in str(text).split("\n"):
            current = ""
            for word in paragraph.split():
                trial = f"{current} {word}" if current else word
                if current and self._text_width(trial, spec) > width:
                    lines.append(current)
                    current = word
                else:
                    current = trial
            lines.append(current)
        return [ln for ln in lines if ln] or [""]

    def _label(self, rect, text, container, object_id, spec=None):
        """A UILabel whose rect is at least as large as its text (no 'too small' warnings)."""
        rect = pygame.Rect(rect)
        if spec is not None:
            r = self._font(spec).get_rect(text)
            rect.width = max(rect.width, r.width + 2)
            rect.height = max(rect.height, r.height + 2)
        return pygame_gui.elements.UILabel(relative_rect=rect, text=text, manager=self.manager,
                                           container=container, object_id=object_id)

    # ---- building the window ---------------------------------------------------------------------
    def show(self) -> None:
        """Show the settings window."""
        if self.is_visible:
            self.logger.warning("Settings window already visible")
            return

        self.logger.info("Showing settings window")
        self._compute_geometry()           # the screen may have changed since we were created
        # Remember the slide so each frame starts from it (re-blitting the dimming layer onto the
        # previous frame would darken the picture to black) and so we can restore it on close.
        self._backdrop = self.screen.copy()

        # Create UI manager with custom theme
        theme_path = os.path.join(os.path.dirname(__file__), "settings_theme.json")
        self.manager = pygame_gui.UIManager(
            (self.screen_width, self.screen_height),
            theme_path=theme_path
        )
        self._preload_fonts()

        W, H = self.window_width, self.window_height
        self.window = pygame_gui.elements.UIPanel(
            relative_rect=pygame.Rect(self.window_x, self.window_y, W, H),
            manager=self.manager,
            object_id="#settings_window",
            margins={"left": 0, "right": 0, "top": 0, "bottom": 0},
        )
        self._build_sidebar()

        # Content area (right of the sidebar)
        cx = self.sidebar_width + self.content_pad
        cw = W - self.sidebar_width - 2 * self.content_pad
        heading_h = self._line_height(FONT_HEADING) + 4
        self.page_title = self._label(pygame.Rect(cx, 22, cw, heading_h), "", self.window,
                                      "#page_title")
        page_top = 22 + heading_h + 14
        page_rect = pygame.Rect(self.sidebar_width + 1, page_top,
                                W - self.sidebar_width - 1 - 8,
                                H - self.FOOTER_HEIGHT - page_top - 1)

        schema = self.settings_manager.get_schema()
        self.pages.clear()
        for group_name, group_data in schema["schema"].items():
            self._create_page(group_name, group_data, page_rect)

        self._build_footer()
        first = next(iter(self.pages), None)
        if first is not None:
            self.select_group(first)
        self.is_visible = True
        self.logger.info("Settings window shown")

    def _preload_fonts(self) -> None:
        fonts = []
        for size, bold in {FONT_TITLE, FONT_DESC, FONT_HEADING, FONT_NAV, (FONT_NAV[0], True),
                           FONT_SMALL, FONT_TAG, FONT_CONTROL, (FONT_CONTROL[0], True)}:
            fonts.append({"name": FONT_NAME, "point_size": size, "style": "bold" if bold else "regular"})
        try:
            self.manager.preload_fonts(fonts)
        except Exception as e:                       # cosmetic: fonts load lazily otherwise
            self.logger.debug(f"Font preload failed: {e}")

    def _build_sidebar(self) -> None:
        H, S = self.window_height, self.sidebar_width
        pygame_gui.elements.UIPanel(
            relative_rect=pygame.Rect(0, 0, S, H), manager=self.manager, container=self.window,
            object_id="#sidebar", margins={"left": 0, "right": 0, "top": 0, "bottom": 0})
        self._label(pygame.Rect(22, 24, S - 30, self._line_height(FONT_SMALL)), "SETTINGS",
                    self.window, "#sidebar_header", FONT_SMALL)
        schema = self.settings_manager.get_schema()["schema"]
        self.nav_buttons.clear()
        y, h, gap = 56, 38, 4
        for group_name, group_data in schema.items():
            label = group_data.get("label", group_name.title())
            if self._text_width(label, (FONT_NAV[0], True)) > S - 24 - 32:
                label = NAV_SHORT_LABELS.get(group_name, label.split()[0])
            btn = pygame_gui.elements.UIButton(
                relative_rect=pygame.Rect(12, y, S - 24, h), text=label, manager=self.manager,
                container=self.window, object_id="#nav_button")
            btn.nav_group = group_name
            self.nav_buttons[group_name] = btn
            y += h + gap

    def _build_footer(self) -> None:
        W, H, S = self.window_width, self.window_height, self.sidebar_width
        top = H - self.FOOTER_HEIGHT
        pygame_gui.elements.UIPanel(
            relative_rect=pygame.Rect(S, top, W - S, 1), manager=self.manager,
            container=self.window, object_id="#divider",
            margins={"left": 0, "right": 0, "top": 0, "bottom": 0})
        bw, bh = 112, 38
        bx = W - self.content_pad - bw
        by = top + (self.FOOTER_HEIGHT - bh) // 2
        self.done_button = pygame_gui.elements.UIButton(
            relative_rect=pygame.Rect(bx, by, bw, bh), text="Done", manager=self.manager,
            container=self.window, object_id="#done_button",
            tool_tip_text="Close Settings (Esc). Changes are saved as you make them.")
        self.ok_button = self.done_button
        sx = S + self.content_pad
        self.status_label = pygame_gui.elements.UILabel(
            relative_rect=pygame.Rect(sx, by, max(100, bx - sx - 16), bh),
            text='', manager=self.manager, container=self.window, object_id="#status_label")

    def select_group(self, group_name: str) -> None:
        """Show the page of one schema group and highlight its sidebar button."""
        if group_name not in self.pages:
            return
        self.current_group = group_name
        for name, page in self.pages.items():
            if name == group_name:
                page.show()
            else:
                page.hide()
        for name, btn in self.nav_buttons.items():
            btn.change_object_id("#nav_selected" if name == group_name else "#nav_button")
        label = self.settings_manager.get_schema()["schema"][group_name].get("label", group_name.title())
        if self.page_title is not None:
            self.page_title.set_text(label)

    def _step_group(self, delta: int) -> None:
        names = list(self.pages)
        if not names:
            return
        i = names.index(self.current_group) if self.current_group in names else 0
        self.select_group(names[(i + delta) % len(names)])

    def _create_page(self, group_name: str, group_data: Dict[str, Any], page_rect: pygame.Rect) -> None:
        """Create the scrolling page for one schema group (hidden until selected)."""
        page = pygame_gui.elements.UIScrollingContainer(
            relative_rect=page_rect, manager=self.manager, container=self.window,
            object_id="#settings_page", allow_scroll_x=False, visible=0)
        self.pages[group_name] = page

        pad = self.content_pad - 1
        row_w = page_rect.width - pad - self.SCROLLBAR_ROOM   # scrollbar sits right of the rows
        ctrl_w = self.control_col_width
        gap = 24
        label_w = row_w - ctrl_w - gap
        ctrl_x = pad + label_w + gap
        title_h = self._line_height(FONT_TITLE)
        desc_h = self._line_height(FONT_DESC)
        control_h = 32
        v_pad = 14

        y = 0
        settings = list(group_data["settings"].items())
        for index, (setting_name, setting_data) in enumerate(settings):
            key = f"{group_name}.{setting_name}"
            top = y + v_pad
            parts: Dict[str, Any] = {}

            # Label (+ "Restart needed" tag inline when it fits, else on its own line)
            title = setting_data["label"]
            parts["title"] = self._label(pygame.Rect(pad, top, label_w, title_h), title, page,
                                         "#setting_title", FONT_TITLE)
            text_y = top + title_h
            if setting_data.get("requires_restart"):
                tag_w = self._text_width(RESTART_TAG_TEXT, FONT_TAG) + 18
                title_w = self._text_width(title, FONT_TITLE)
                if title_w + 10 + tag_w <= label_w:
                    tag_rect = pygame.Rect(pad + title_w + 10, top + (title_h - 20) // 2, tag_w, 20)
                else:
                    tag_rect = pygame.Rect(pad, text_y + 2, tag_w, 20)
                    text_y += 24
                tag = pygame_gui.elements.UIButton(
                    relative_rect=tag_rect, text=RESTART_TAG_TEXT, manager=self.manager,
                    container=page, object_id="#restart_tag",
                    tool_tip_text="Saved now; takes effect the next time the slideshow starts.")
                tag.disable()
                parts["tag"] = tag

            # Description, wrapped, muted
            desc_lines = self._wrap(setting_data.get("description", ""), FONT_DESC, label_w)
            parts["desc"] = []
            for line in desc_lines:
                if line:
                    parts["desc"].append(self._label(pygame.Rect(pad, text_y, label_w, desc_h), line,
                                                     page, "#setting_desc", FONT_DESC))
                text_y += desc_h

            # Control
            control_y = top + (title_h - control_h) // 2 if title_h < control_h else top
            control_y = max(y + 6, control_y)
            control = self._create_control(group_name, setting_name, setting_data, page,
                                           ctrl_x, control_y, ctrl_w, control_h, parts)
            if control is not None:
                self.setting_widgets[key] = control
            self.row_parts[key] = parts

            y = max(text_y, control_y + control_h) + v_pad
            if index < len(settings) - 1 or group_name == "display":
                pygame_gui.elements.UIPanel(
                    relative_rect=pygame.Rect(pad, y, row_w, 1), manager=self.manager,
                    container=page, object_id="#divider",
                    margins={"left": 0, "right": 0, "top": 0, "bottom": 0})
                y += 1

        if group_name == "display":
            y = self._add_cache_info_label(page, y + 14, pad, row_w)
        page.set_scrollable_area_dimensions((page_rect.width - 20, y + 16))
        self.logger.info(f"{group_data.get('label', group_name)} page created with "
                         f"{len(group_data['settings'])} settings")

    def _create_control(self, group_name, setting_name, setting_data, page, x, y, w, h, parts):
        setting_type = setting_data["type"]
        current_value = self.settings_manager.get_setting(group_name, setting_name)
        tip = self._control_tooltip(setting_data)
        control = None

        if setting_type in ("integer", "float"):
            unit = setting_data.get("unit")
            entry_w = 140
            control = pygame_gui.elements.UITextEntryLine(
                relative_rect=pygame.Rect(x, y, entry_w, h), manager=self.manager,
                container=page, object_id="#setting_entry")
            control.set_text(str(current_value))
            if unit:
                lh = self._line_height(FONT_SMALL)
                parts["unit"] = self._label(pygame.Rect(x + entry_w + 10, y + (h - lh) // 2,
                                                        w - entry_w - 10, lh),
                                            unit, page, "#unit_label", FONT_SMALL)

        elif setting_type == "boolean":
            control = pygame_gui.elements.UIButton(
                relative_rect=pygame.Rect(x, y, 76, h),
                text=self._toggle_text(current_value), manager=self.manager, container=page,
                object_id=self._toggle_id(current_value), tool_tip_text=tip)
            control.setting_value = current_value

        elif setting_type == "enum":
            control = pygame_gui.elements.UIDropDownMenu(
                options_list=setting_data["options"], starting_option=str(current_value),
                relative_rect=pygame.Rect(x, y, min(w, 180), h), manager=self.manager,
                container=page, object_id="#setting_dropdown")

        elif setting_type == "string":
            control = pygame_gui.elements.UITextEntryLine(
                relative_rect=pygame.Rect(x, y, w, h), manager=self.manager, container=page,
                object_id="#setting_entry")
            control.set_text(str(current_value) if current_value else "")

        elif setting_type == "array":
            # Array displayed as comma-separated text
            control = pygame_gui.elements.UITextEntryLine(
                relative_rect=pygame.Rect(x, y, w, h), manager=self.manager, container=page,
                object_id="#setting_entry")
            display_value = ", ".join(current_value) if isinstance(current_value, list) else str(current_value)
            control.set_text(display_value)

        if control is not None:
            control.setting_group = group_name
            control.setting_name = setting_name
            control.setting_type = setting_type
            if setting_type not in ("boolean",):
                try:
                    control.set_tooltip(tip)
                except Exception:
                    pass
        return control

    @staticmethod
    def _control_tooltip(setting_data: Dict[str, Any]) -> str:
        tip = f"Default: {setting_data.get('default')}"
        if "min" in setting_data and "max" in setting_data:
            tip += f"   Range: {setting_data['min']}-{setting_data['max']}"
            if "unit" in setting_data:
                tip += f" {setting_data['unit']}"
        return tip

    @staticmethod
    def _toggle_text(value: bool) -> str:
        return "On" if value else "Off"

    @staticmethod
    def _toggle_id(value: bool) -> str:
        return "#toggle_on" if value else "#toggle_off"

    def _add_cache_info_label(self, parent, y: int, x: int = 20, width: Optional[int] = None) -> int:
        """Read-only line: newest locally-available photo (by taken date) and last library check.
        Returns the y below what was added."""
        try:
            pm = getattr(self.controller, 'photo_manager', None)
            if pm is None:
                return y
            newest = pm.get_newest_photo_date()
            newest_txt = newest.strftime("%b %d, %Y").replace(" 0", " ") if newest else "unknown"
            checked = pm.get_last_refresh_check()
            checked_txt = checked.strftime("%b %d, %Y %I:%M %p").replace(" 0", " ") if checked else "not yet"
            text = f"Newest photo taken: {newest_txt}   (library checked daily; last check: {checked_txt})"
            width = width or (self.window_width - 80)
            lines = [text]
            if self._text_width(text, FONT_SMALL) > width:     # split at the bracket, never mid-date
                lines = [f"Newest photo taken: {newest_txt}",
                         f"(library checked daily; last check: {checked_txt})"]
            lh = self._line_height(FONT_SMALL)
            for line in lines:
                self._label(pygame.Rect(x, y, width, lh), line, parent, "#info_text", FONT_SMALL)
                y += lh
        except Exception as e:
            self.logger.debug(f"Could not add cache info label: {e}")
        return y

    def _save_pending_changes(self) -> None:
        """Save any pending changes from text entry fields before closing."""
        if not self.manager:
            return

        for widget_key, widget in self.setting_widgets.items():
            if not isinstance(widget, pygame_gui.elements.UITextEntryLine):
                continue
            if not hasattr(widget, 'setting_type'):
                continue

            try:
                group = widget.setting_group
                setting = widget.setting_name
                stype = widget.setting_type
                text = widget.get_text()
                old_value = self.settings_manager.get_setting(group, setting)

                if stype == "integer":
                    new_value = int(text)
                elif stype == "float":
                    new_value = float(text)
                elif stype == "string":
                    new_value = text
                elif stype == "array":
                    new_value = [s.strip() for s in text.split(",") if s.strip()]
                else:
                    continue

                if new_value != old_value:
                    self.logger.info(f"Saving pending change: {group}.{setting} = {new_value}")
                    success = self.settings_manager.set_setting(group, setting, new_value)
                    if success:
                        self._apply_live_setting(group, setting, new_value)
                    else:
                        self.logger.warning(
                            f"Value {new_value} rejected for {group}.{setting}; keeping previous value {old_value}")
            except (ValueError, AttributeError) as e:
                self.logger.debug(f"Skipping widget {widget_key}: {e}")
    
    def hide(self) -> None:
        """Hide the settings window."""
        if not self.is_visible:
            return
        
        self.logger.info("Hiding settings window")
        
        # Save any pending text entry changes before closing
        self._save_pending_changes()
        
        # Mark as not visible first
        self.is_visible = False
        
        # Clean up UI elements
        if self.window:
            self.window.kill()
            self.window = None
        
        if self.manager:
            self.manager.clear_and_reset()
            self.manager = None
        
        # Clear the setting widgets dictionary and the references into the killed UI
        self.setting_widgets.clear()
        self.row_parts.clear()
        self.nav_buttons.clear()
        self.pages.clear()
        self.page_title = None
        self.done_button = self.ok_button = None
        self.current_group = None
        self.status_label = None

        # Put the undimmed slide back (the paused overlay, if any, is redrawn by the callback)
        if self._backdrop is not None:
            self.screen.blit(self._backdrop, (0, 0))
            pygame.display.flip()
            self._backdrop = None

        # Reload photos if filter settings changed
        if getattr(self, '_filter_reload_pending', False):
            self._filter_reload_pending = False
            self._reload_photos_with_new_filters()

        # Call close callback if set (this will trigger resume)
        if self.on_close_callback:
            self.on_close_callback()
        
        self.logger.info("Settings window hidden")
    
    def handle_event(self, event: pygame.event.Event) -> bool:
        """
        Handle pygame events for the settings window.
        
        Args:
            event: Pygame event to handle
            
        Returns:
            True if event was handled, False otherwise
        """
        if not self.is_visible or not self.manager:
            return False
        
        if event.type == pygame.MOUSEBUTTONDOWN and getattr(event, "pos", None) is not None:
            self._aim_dropdowns(event.pos)

        # Let UI manager process the event
        handled = self.manager.process_events(event)
        
        # Handle keyboard events
        if event.type == pygame.KEYDOWN:
            if event.key == pygame.K_ESCAPE:
                self.logger.info("ESC pressed - closing settings window")
                self.hide()
                return True
            elif event.key in (pygame.K_UP, pygame.K_DOWN) and not self._text_entry_focused():
                # Up/Down move between pages unless the user is typing in a field
                self._step_group(-1 if event.key == pygame.K_UP else 1)
                return True
            # Tab is left to pygame_gui for field navigation
        
        # Handle UI button clicks
        if event.type == pygame_gui.UI_BUTTON_PRESSED:
            if event.ui_element is not None and event.ui_element == self.done_button:
                self.logger.info("Done button clicked - closing settings window")
                self.hide()
                return True
            group = getattr(event.ui_element, 'nav_group', None)
            if group is not None:
                self.select_group(group)
                return True
            # Handle checkbox toggles
            elif hasattr(event.ui_element, 'setting_type') and event.ui_element.setting_type == "boolean":
                self._handle_checkbox_toggle(event.ui_element)
                return True
        
        # Handle text entry changes (for integer, float, string, array inputs)
        if event.type == pygame_gui.UI_TEXT_ENTRY_FINISHED:
            if hasattr(event.ui_element, 'setting_type'):
                stype = event.ui_element.setting_type
                if stype == "integer":
                    self._handle_integer_change(event.ui_element)
                    return True
                elif stype == "float":
                    self._handle_float_change(event.ui_element)
                    return True
                elif stype == "string":
                    self._handle_string_change(event.ui_element)
                    return True
                elif stype == "array":
                    self._handle_array_change(event.ui_element)
                    return True
        
        # Handle dropdown changes (for enum inputs)
        if event.type == pygame_gui.UI_DROP_DOWN_MENU_CHANGED:
            if hasattr(event.ui_element, 'setting_type') and event.ui_element.setting_type == "enum":
                self._handle_enum_change(event.ui_element)
                return True
        
        # Handle window close button
        if event.type == pygame_gui.UI_WINDOW_CLOSE:
            if event.ui_element == self.window:
                self.logger.info("Window close button clicked")
                self.hide()
                return True
        
        return handled
    
    def _handle_checkbox_toggle(self, checkbox) -> None:
        """Handle checkbox toggle for boolean settings."""
        group = checkbox.setting_group
        setting = checkbox.setting_name
        
        # Toggle value
        new_value = not checkbox.setting_value
        checkbox.setting_value = new_value
        
        # Update text and styling (the object_id selects the accent/grey theme block)
        checkbox.set_text(self._toggle_text(new_value))
        checkbox.change_object_id(self._toggle_id(new_value))
        
        # Save to settings manager (auto-saves)
        success = self.settings_manager.set_setting(group, setting, new_value)
        if success:
            self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
            # Apply live if controller is available and setting doesn't require restart
            self._apply_live_setting(group, setting, new_value)
        else:
            checkbox.setting_value = not new_value          # not saved: put the button back
            checkbox.set_text(self._toggle_text(not new_value))
            checkbox.change_object_id(self._toggle_id(not new_value))
            self._notify(f"{self._label_for(group, setting)}: could not be saved")
    
    def _notify(self, message: str, seconds: float = 5.0) -> None:
        """Show a short message in the footer, next to the Done button (and log it)."""
        self.logger.warning(message)
        if self.status_label is not None:
            self.status_label.set_text(message[:70])
            self._status_until = time.time() + seconds

    def _aim_dropdowns(self, pos) -> None:
        """Open a dropdown upwards when its list would not fit below it inside the visible page
        (the scrolling page clips anything that sticks out)."""
        page = self.pages.get(self.current_group)
        if page is None:
            return
        view = page.rect
        for widget in self.setting_widgets.values():
            if (not isinstance(widget, pygame_gui.elements.UIDropDownMenu)
                    or widget.setting_group != self.current_group or not widget.rect.collidepoint(pos)):
                continue
            list_h = len(widget.options_list) * 32 + 6
            room_below = view.bottom - widget.rect.bottom
            room_above = widget.rect.top - view.top
            direction = "up" if room_below < list_h and room_above > room_below else "down"
            widget.expand_direction = direction
            for state in widget.menu_states.values():
                state.expand_direction = direction

    def _text_entry_focused(self) -> bool:
        if not self.manager:
            return False
        focused = self.manager.get_focus_set() or set()
        return any(isinstance(e, pygame_gui.elements.UITextEntryLine) for e in focused)

    def _label_for(self, group: str, setting: str) -> str:
        s = self.settings_manager.get_schema()["schema"].get(group, {}).get("settings", {}).get(setting, {})
        return s.get("label", setting)

    def _handle_integer_change(self, text_entry) -> None:
        """Handle integer input change."""
        group = text_entry.setting_group
        setting = text_entry.setting_name
        
        try:
            new_value = int(text_entry.get_text())
            
            # Validate and save
            success = self.settings_manager.set_setting(group, setting, new_value)
            if success:
                self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
                # Apply live if controller is available and setting doesn't require restart
                self._apply_live_setting(group, setting, new_value)
            else:
                # Validation failed, restore previous value and warn with valid range
                old_value = self.settings_manager.get_setting(group, setting)
                text_entry.set_text(str(old_value))
                schema = self.settings_manager.get_schema()
                s = schema["schema"].get(group, {}).get("settings", {}).get(setting, {})
                lo, hi = s.get("min", "?"), s.get("max", "?")
                self._notify(f"{self._label_for(group, setting)}: use {lo} to {hi} (kept {old_value})")
        except ValueError:
            # Not a valid integer, restore previous value
            old_value = self.settings_manager.get_setting(group, setting)
            text_entry.set_text(str(old_value))
            self._notify(f"{self._label_for(group, setting)}: enter a whole number (kept {old_value})")
    
    def _handle_float_change(self, text_entry) -> None:
        """Handle float input change."""
        group = text_entry.setting_group
        setting = text_entry.setting_name

        try:
            new_value = float(text_entry.get_text())
            success = self.settings_manager.set_setting(group, setting, new_value)
            if success:
                self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
                self._apply_live_setting(group, setting, new_value)
            else:
                old_value = self.settings_manager.get_setting(group, setting)
                text_entry.set_text(str(old_value))
                self._notify(f"{self._label_for(group, setting)}: value not allowed (kept {old_value})")
        except ValueError:
            old_value = self.settings_manager.get_setting(group, setting)
            text_entry.set_text(str(old_value))
            self._notify(f"{self._label_for(group, setting)}: enter a number (kept {old_value})")

    def _handle_string_change(self, text_entry) -> None:
        """Handle string input change."""
        group = text_entry.setting_group
        setting = text_entry.setting_name
        new_value = text_entry.get_text()

        success = self.settings_manager.set_setting(group, setting, new_value)
        if success:
            self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
            self._apply_live_setting(group, setting, new_value)
        else:
            old_value = self.settings_manager.get_setting(group, setting)
            text_entry.set_text(str(old_value))
            self._notify(f"{self._label_for(group, setting)}: value not allowed (kept {old_value})")

    def _handle_array_change(self, text_entry) -> None:
        """Handle array input change (comma-separated values)."""
        group = text_entry.setting_group
        setting = text_entry.setting_name
        text = text_entry.get_text()
        new_value = [s.strip() for s in text.split(",") if s.strip()]

        success = self.settings_manager.set_setting(group, setting, new_value)
        if success:
            self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
            self._apply_live_setting(group, setting, new_value)
        else:
            old_value = self.settings_manager.get_setting(group, setting)
            text_entry.set_text(", ".join(old_value) if isinstance(old_value, list) else str(old_value))
            self._notify(f"{self._label_for(group, setting)}: value not allowed (kept previous)")

    def _handle_enum_change(self, dropdown) -> None:
        """Handle dropdown selection change."""
        group = dropdown.setting_group
        setting = dropdown.setting_name
        new_value = dropdown.selected_option
        # pygame_gui may return a tuple (text, id) - extract text
        if isinstance(new_value, tuple):
            new_value = new_value[0]
        
        # Save to settings manager (auto-saves)
        success = self.settings_manager.set_setting(group, setting, new_value)
        if success:
            self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
            # Apply live if controller is available and setting doesn't require restart
            self._apply_live_setting(group, setting, new_value)
        else:
            self._notify(f"{self._label_for(group, setting)}: '{new_value}' not allowed")
    
    def _apply_live_setting(self, group: str, setting: str, value: Any) -> None:
        """
        Apply settings that can be changed without restart.
        Updates the controller's config so changes take effect on next slide.
        Filter changes trigger an immediate photo reload.

        Args:
            group: Setting group name
            setting: Setting name
            value: New value
        """
        if not self.controller:
            self.logger.debug(f"No controller available, cannot apply {group}.{setting} live")
            return

        try:
            # Apply directly to the controller's config — all settings take effect on next slide
            self.controller.config.set(setting, value)
            self.logger.info(f"Applied live: {setting} = {value} (takes effect on next slide)")

            # Filter changes require reloading the photo list
            if group == 'filters':
                self._schedule_filter_reload()
        except Exception as e:
            self.logger.error(f"Error applying live setting {group}.{setting}: {e}")

    def _schedule_filter_reload(self) -> None:
        """Schedule a photo reload after filter settings change.
        Uses a flag so multiple filter changes batch into one reload on close."""
        self._filter_reload_pending = True
        self.logger.info("Filter change detected — photos will reload when settings window closes")

    def _reload_photos_with_new_filters(self) -> None:
        """Reload photos from Apple Photos using updated filter settings."""
        if not self.controller:
            return
        try:
            import threading
            self.logger.info("Reloading photos with updated filters...")

            def reload_in_background():
                try:
                    pm = self.controller.photo_manager
                    new_photos = pm.load_photos_off_thread()
                    # Never touch the live cache from this thread: hand the result to the main loop.
                    if pm.stage_replacement(new_photos):
                        self.logger.info(f"Filter reload complete: {len(new_photos)} photos match new filters")
                except Exception as e:
                    self.logger.error(f"Error reloading photos with new filters: {e}")

            thread = threading.Thread(target=reload_in_background, daemon=True)
            thread.start()
        except Exception as e:
            self.logger.error(f"Error starting filter reload: {e}")

    def update(self, time_delta: float) -> None:
        """
        Update the settings window.
        
        Args:
            time_delta: Time since last update in seconds
        """
        if not self.is_visible or not self.manager:
            return
        
        if self.status_label is not None and self._status_until and time.time() > self._status_until:
            self.status_label.set_text('')
            self._status_until = 0.0
        self.manager.update(time_delta)
    
    def draw(self) -> None:
        """Draw the settings window."""
        if not self.is_visible or not self.manager:
            return
        
        # Frozen slide, dimmed once per frame
        if self._backdrop is not None:
            self.screen.blit(self._backdrop, (0, 0))
        self.screen.blit(self.overlay, (0, 0))
        
        # Draw UI elements
        self.manager.draw_ui(self.screen)
    
    def set_on_close_callback(self, callback: Callable) -> None:
        """
        Set callback to be called when window closes.
        
        Args:
            callback: Function to call when window closes
        """
        self.on_close_callback = callback
    
    def is_open(self) -> bool:
        """Check if settings window is currently open."""
        return self.is_visible
