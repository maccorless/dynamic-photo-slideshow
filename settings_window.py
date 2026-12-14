"""
Settings Window - pygame_gui based settings interface
"""

import time
import pygame
import pygame_gui
import logging
from typing import Optional, Callable, Dict, Any
from settings_manager import SettingsManager


class SettingsWindow:
    """Settings window overlay for slideshow configuration."""
    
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
        
        # Get screen dimensions
        self.screen_width = screen.get_width()
        self.screen_height = screen.get_height()
        
        # Calculate window size (80% of screen)
        self.window_width = int(self.screen_width * 0.8)
        self.window_height = int(self.screen_height * 0.8)
        
        # Calculate window position (centered)
        self.window_x = (self.screen_width - self.window_width) // 2
        self.window_y = (self.screen_height - self.window_height) // 2
        
        # Window state
        self.is_visible = False
        self.manager: Optional[pygame_gui.UIManager] = None
        self.window: Optional[pygame_gui.elements.UIWindow] = None
        
        # Background overlay surface (semi-transparent)
        self.overlay = pygame.Surface((self.screen_width, self.screen_height))
        self.overlay.set_alpha(128)  # 50% transparency
        self.overlay.fill((0, 0, 0))  # Black
        
        # Callback for when window closes
        self.on_close_callback: Optional[Callable] = None
        
        # UI elements (will be created in show())
        self.tab_container: Optional[pygame_gui.elements.UITabContainer] = None
        self.ok_button: Optional[pygame_gui.elements.UIButton] = None
        self.setting_widgets: Dict[str, Any] = {}  # Track all setting widgets
        self.status_label = None                    # one-line feedback (bad input etc.)
        self._status_until = 0.0
        self._backdrop: Optional[pygame.Surface] = None   # the slide as it was when we opened
        
        self.logger.debug(f"Settings window initialized: {self.window_width}x{self.window_height}")
    
    def show(self) -> None:
        """Show the settings window."""
        if self.is_visible:
            self.logger.warning("Settings window already visible")
            return
        
        self.logger.info("Showing settings window")
        # Remember the slide so each frame starts from it (re-blitting the dimming layer onto the
        # previous frame would darken the picture to black) and so we can restore it on close.
        self._backdrop = self.screen.copy()
        
        # Create UI manager with custom theme
        import os
        theme_path = os.path.join(os.path.dirname(__file__), "settings_theme.json")
        self.manager = pygame_gui.UIManager(
            (self.screen_width, self.screen_height),
            theme_path=theme_path
        )
        
        # Create main window
        self.window = pygame_gui.elements.UIWindow(
            rect=pygame.Rect(self.window_x, self.window_y, 
                           self.window_width, self.window_height),
            manager=self.manager,
            window_display_title="Slideshow Settings",
            object_id="#settings_window",
            resizable=False
        )
        
        # Calculate content area (leave space for OK button at bottom)
        button_height = 40
        button_margin = 20
        content_height = self.window_height - button_height - button_margin - 40
        
        # Create tab container
        tab_rect = pygame.Rect(10, 10, self.window_width - 20, content_height)
        self.tab_container = pygame_gui.elements.UITabContainer(
            relative_rect=tab_rect,
            manager=self.manager,
            container=self.window,
            object_id="#tab_container"
        )
        
        # Create tabs dynamically from schema
        schema = self.settings_manager.get_schema()
        tab_index = 0
        for group_name, group_data in schema["schema"].items():
            self._create_tab(group_name, group_data, tab_index)
            tab_index += 1
        
        # Add OK button at bottom
        button_width = 100
        button_x = (self.window_width - button_width) // 2
        button_y = self.window_height - button_height - button_margin
        
        self.ok_button = pygame_gui.elements.UIButton(
            relative_rect=pygame.Rect(button_x, button_y, button_width, button_height),
            text='OK',
            manager=self.manager,
            container=self.window,
            object_id="#ok_button"
        )
        
        self.status_label = pygame_gui.elements.UILabel(
            relative_rect=pygame.Rect(15, button_y + 5, max(100, button_x - 30), 30),
            text='', manager=self.manager, container=self.window)
        self.is_visible = True
        self.logger.info("Settings window shown")
    
    def _create_tab(self, group_name: str, group_data: Dict[str, Any], tab_index: int) -> None:
        """Create a settings tab for a schema group.

        Args:
            group_name: Schema group key (e.g., 'display', 'video', 'filters')
            group_data: Schema group data with 'label' and 'settings'
            tab_index: Tab index for accessing the container
        """
        tab_label = group_data.get("label", group_name.title())
        tab_id = f"{group_name}_tab"
        self.tab_container.add_tab(tab_label, tab_id)
        tab_container = self.tab_container.tabs[tab_index]['container']

        # Layout parameters
        y_offset = 20
        label_width = 200
        control_width = 300
        row_height = 50
        spacing = 10

        for setting_name, setting_data in group_data["settings"].items():
            setting_type = setting_data["type"]
            current_value = self.settings_manager.get_setting(group_name, setting_name)
            control = None

            # Create label
            pygame_gui.elements.UILabel(
                relative_rect=pygame.Rect(20, y_offset, label_width, 30),
                text=setting_data["label"] + (" *" if setting_data.get("requires_restart") else "") + ":",
                manager=self.manager,
                container=tab_container
            )

            control_x = 20 + label_width + spacing

            if setting_type == "integer":
                control = pygame_gui.elements.UITextEntryLine(
                    relative_rect=pygame.Rect(control_x, y_offset, control_width, 30),
                    manager=self.manager,
                    container=tab_container
                )
                control.set_text(str(current_value))
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "integer"

            elif setting_type == "float":
                control = pygame_gui.elements.UITextEntryLine(
                    relative_rect=pygame.Rect(control_x, y_offset, control_width, 30),
                    manager=self.manager,
                    container=tab_container
                )
                control.set_text(str(current_value))
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "float"

            elif setting_type == "boolean":
                checkbox_text = "\u2713 ON" if current_value else "OFF"
                checkbox_id = "#checkbox_on" if current_value else "#checkbox_off"
                control = pygame_gui.elements.UIButton(
                    relative_rect=pygame.Rect(control_x, y_offset, 100, 30),
                    text=checkbox_text,
                    manager=self.manager,
                    container=tab_container,
                    object_id=checkbox_id
                )
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "boolean"
                control.setting_value = current_value

            elif setting_type == "enum":
                control = pygame_gui.elements.UIDropDownMenu(
                    options_list=setting_data["options"],
                    starting_option=str(current_value),
                    relative_rect=pygame.Rect(control_x, y_offset, control_width, 30),
                    manager=self.manager,
                    container=tab_container
                )
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "enum"

            elif setting_type == "string":
                control = pygame_gui.elements.UITextEntryLine(
                    relative_rect=pygame.Rect(control_x, y_offset, control_width, 30),
                    manager=self.manager,
                    container=tab_container
                )
                control.set_text(str(current_value) if current_value else "")
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "string"

            elif setting_type == "array":
                # Array displayed as comma-separated text
                control = pygame_gui.elements.UITextEntryLine(
                    relative_rect=pygame.Rect(control_x, y_offset, control_width, 30),
                    manager=self.manager,
                    container=tab_container
                )
                display_value = ", ".join(current_value) if isinstance(current_value, list) else str(current_value)
                control.set_text(display_value)
                control.setting_group = group_name
                control.setting_name = setting_name
                control.setting_type = "array"

            # Info icon with tooltip
            if control:
                info_x = control_x + control_width + spacing
                tooltip_text = setting_data["description"]
                if "default" in setting_data:
                    tooltip_text += f"\n\nDefault: {setting_data['default']}"
                if "min" in setting_data and "max" in setting_data:
                    tooltip_text += f"\nRange: {setting_data['min']}-{setting_data['max']}"
                if "unit" in setting_data:
                    tooltip_text += f" {setting_data['unit']}"

                pygame_gui.elements.UIButton(
                    relative_rect=pygame.Rect(info_x, y_offset + 3, 24, 24),
                    text="?",
                    manager=self.manager,
                    container=tab_container,
                    tool_tip_text=tooltip_text,
                    object_id="#info_icon"
                )

                widget_key = f"{group_name}.{setting_name}"
                self.setting_widgets[widget_key] = control

            y_offset += row_height

        if group_name == "display":
            self._add_cache_info_label(tab_container, y_offset + 10)
        self.logger.info(f"{tab_label} tab created with {len(group_data['settings'])} settings")

    def _add_cache_info_label(self, parent, y: int) -> None:
        """Read-only line: newest locally-available photo (by taken date) and last library check."""
        try:
            pm = getattr(self.controller, 'photo_manager', None)
            if pm is None:
                return
            newest = pm.get_newest_photo_date()
            newest_txt = newest.strftime("%b %d, %Y").replace(" 0", " ") if newest else "unknown"
            checked = pm.get_last_refresh_check()
            checked_txt = checked.strftime("%b %d, %Y %I:%M %p") if checked else "at startup"
            pygame_gui.elements.UILabel(
                relative_rect=pygame.Rect(20, y, self.window_width - 80, 30),
                text=f"Newest photo taken: {newest_txt}   (library checked daily; last check: {checked_txt})",
                manager=self.manager,
                container=parent
            )
        except Exception as e:
            self.logger.debug(f"Could not add cache info label: {e}")
    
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
        
        # Clear the setting widgets dictionary
        self.setting_widgets.clear()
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
        
        # Let UI manager process the event
        handled = self.manager.process_events(event)
        
        # Handle keyboard events
        if event.type == pygame.KEYDOWN:
            if event.key == pygame.K_ESCAPE:
                self.logger.info("ESC pressed - closing settings window")
                self.hide()
                return True
            elif event.key == pygame.K_TAB:
                # Tab key should be handled by pygame_gui for field navigation
                # Just let it pass through to the UI manager
                pass
        
        # Handle UI button clicks
        if event.type == pygame_gui.UI_BUTTON_PRESSED:
            if event.ui_element == self.ok_button:
                self.logger.info("OK button clicked - closing settings window")
                self.hide()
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
        
        # Update text and styling
        checkbox.set_text("✓ ON" if new_value else "OFF")
        # Change the object_id to apply different styling
        new_id = "#checkbox_on" if new_value else "#checkbox_off"
        checkbox.change_object_id(new_id)
        
        # Save to settings manager (auto-saves)
        success = self.settings_manager.set_setting(group, setting, new_value)
        if success:
            self.logger.info(f"Setting changed: {group}.{setting} = {new_value}")
            # Apply live if controller is available and setting doesn't require restart
            self._apply_live_setting(group, setting, new_value)
        else:
            checkbox.setting_value = not new_value          # not saved: put the button back
            checkbox.set_text("✓ ON" if not new_value else "OFF")
            checkbox.change_object_id("#checkbox_on" if not new_value else "#checkbox_off")
            self._notify(f"{self._label_for(group, setting)}: could not be saved")
    
    def _notify(self, message: str, seconds: float = 5.0) -> None:
        """Show a short message next to the OK button (and log it)."""
        self.logger.warning(message)
        if self.status_label is not None:
            self.status_label.set_text(message[:70])
            self._status_until = time.time() + seconds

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
                    new_photos = pm._load_photos_with_filters(log_search=True)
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
