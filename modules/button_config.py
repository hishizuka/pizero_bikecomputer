import copy
from enum import IntEnum

from modules.app_logger import app_logger
from modules.board_config import ButtonTemplate


class ButtonPress(IntEnum):
    SHORT = 0
    LONG = 1


def _button_key_map(*button_names):
    return {button_name: button_name for button_name in button_names}


def _expand_button_template(button_template, button_map, pages=None):
    button_def = {}
    page_names = pages if pages is not None else button_template.keys()
    for page_name in page_names:
        if page_name not in button_template:
            continue
        button_def[page_name] = {
            button_map[button_name]: copy.deepcopy(actions)
            for button_name, actions in button_template[page_name].items()
            if button_name in button_map
        }
    return button_def


def _build_key_profile(keys, pages):
    """Expand space-separated key aliases and keep unassigned keys as no-ops."""
    profile = {}
    for page_name, assignments in pages.items():
        page = dict.fromkeys(keys, ("", ""))
        for page_keys, actions in assignments.items():
            for key in page_keys.split():
                page[key] = actions
        profile[page_name] = page
    return profile


# CardputerZero built-in keyboard keys, named by their physical position.
CARDPUTERZERO_DIGIT_KEYS = tuple("1234567890")
CARDPUTERZERO_KEYS = (
    "ESC",
    *CARDPUTERZERO_DIGIT_KEYS,
    "BACKSPACE",
    "F",
    "Z",
    "X",
    "C",
    "ENTER",
    "SPACE",
)


def _build_button_profiles(button_templates, profile_defs):
    button_profiles = {}
    for profile_name, profile_def in profile_defs.items():
        button_profile = _expand_button_template(
            button_templates[profile_def["TEMPLATE"]],
            profile_def["BUTTONS"],
            profile_def.get("PAGES"),
        )
        for page_name, page_buttons in profile_def.get("OVERRIDES", {}).items():
            if page_name not in button_profile:
                button_profile[page_name] = {}
            button_profile[page_name].update(copy.deepcopy(page_buttons))
        button_profiles[profile_name] = button_profile
    return button_profiles


class Button_Config:
    config = None

    # long press threshold of buttons [sec]
    button_long_press = 1

    button_templates = {
        ButtonTemplate.FIVE_BUTTON: {
            "MAIN": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("count_laps", "reset_count"),
                "C": ("multiscan", ""),
                "D": ("start_and_stop_manual", ""),
                "E": ("scroll_next", "enter_menu"),
            },
            "MENU": {
                "A": ("back_menu", ""),
                "B": ("brightness_control", ""),
                "C": ("press_space", ""),
                "D": ("press_shift_tab", ""),
                "E": ("press_tab", ""),
            },
            "MAP": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("map_zoom_minus", "map_overlay_prev_time"),
                "C": ("change_map_overlays", "change_mode"),
                "D": ("map_zoom_plus", "map_overlay_next_time"),
                "E": ("scroll_next", ""),
            },
            "MAP_1": {
                "A": ("map_move_x_minus", "get_screenshot"),
                "B": ("map_move_y_minus", "map_zoom_minus"),
                "C": ("change_map_overlays", "change_mode"),
                "D": ("map_move_y_plus", "map_zoom_plus"),
                "E": ("map_move_x_plus", "map_search_route"),
                # todo: move_past, move_future
            },
            "COURSE_PROFILE": {
                "A": ("scroll_prev", ""),
                "B": ("map_zoom_minus", ""),
                "C": ("change_mode", ""),
                "D": ("map_zoom_plus", ""),
                "E": ("scroll_next", "enter_menu"),
            },
            "COURSE_PROFILE_1": {
                "A": ("map_move_x_minus", ""),
                "B": ("map_zoom_minus", ""),
                "C": ("change_mode", ""),
                "D": ("map_zoom_plus", ""),
                "E": ("map_move_x_plus", ""),
            },
        },
        ButtonTemplate.FOUR_BUTTON: {
            # Examples of Button Layouts
            #  A |-------| C
            #    |display|
            #  B |-------| D
            "MAIN": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("count_laps", "reset_count"),
                "C": ("scroll_next", "enter_menu"),
                "D": ("start_and_stop_manual", ""),
            },
            "MENU": {
                "A": ("press_shift_tab", ""),
                "B": ("back_menu", ""),
                "C": ("press_tab", ""),
                "D": ("press_space", ""),
            },
            "MAP": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("map_zoom_minus", ""),
                "C": ("scroll_next", "enter_menu"),
                "D": ("map_zoom_plus", "change_map_overlays"),
            },
            "COURSE_PROFILE": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("map_zoom_minus", ""),
                "C": ("scroll_next", "enter_menu"),
                "D": ("map_zoom_plus", ""),
            },
        },
        ButtonTemplate.THREE_BUTTON: {
            "MAIN": {
                "A": ("scroll_prev", "get_screenshot"),
                "B": ("recording_control:short", "recording_control:long"),
                "C": ("scroll_next", "enter_menu"),
            },
            "MENU": {
                "A": ("back_menu", ""),
                "B": ("press_space", ""),
                "C": ("press_tab", ""),
            },
            "MAP": {
                "A": ("scroll_prev", "map_overlay_prev_time"),
                "B": ("change_map_overlays", "change_mode"),
                "C": ("scroll_next", "map_overlay_next_time"),
            },
            "MAP_1": {
                "A": ("map_move_x_minus", "map_zoom_minus"),
                "B": ("change_map_overlays", "change_mode"),
                "C": ("map_move_x_plus", "map_zoom_plus"),
            },
            "COURSE_PROFILE": {
                "A": ("scroll_prev", ""),
                "B": ("change_mode", ""),
                "C": ("scroll_next", ""),
            },
            "COURSE_PROFILE_1": {
                "A": ("map_move_x_minus", ""),
                "B": ("change_mode", ""),
                "C": ("map_move_x_plus", ""),
            },
        },
        ButtonTemplate.TWO_BUTTON: {
            "MAIN": {
                "A": ("recording_control:short", "recording_control:long"),
                "B": ("scroll_next", "enter_menu"),
            },
            "MENU": {
                "A": ("press_space", ""),
                "B": ("press_tab", "back_menu"),
            },
        },
    }

    # BCM GPIO pin assignment by display profile.
    gpio_buttons = {
        "PiTFT": {"A": 5, "B": 6, "C": 12, "D": 13, "E": 16},
        "Papirus": {"A": 16, "B": 26, "C": 21, "D": 20},
        "DFRobot_RPi_Display": {"A": 21, "B": 20},
        # Pirate Audio C/D are X/Y buttons.
        "Pirate_Audio": {"A": 5, "B": 6, "C": 16, "D": 24},
        "Pirate_Audio_old": {"A": 5, "B": 6, "C": 16, "D": 20},
        "Display_HAT_Mini": {"A": 5, "B": 6, "C": 16, "D": 24},
    }

    custom_gpio_button_template: ButtonTemplate | None = None

    # Enable custom direct GPIO buttons defined below.
    use_custom_gpio_buttons = False

    # BCM GPIO pin assignment for Custom_GPIO.
    # Remove entries to use fewer physical buttons.
    custom_gpio_buttons = {}

    button_profile_defs = {
        "Button_Shim": {
            "TEMPLATE": ButtonTemplate.FIVE_BUTTON,
            "BUTTONS": _button_key_map("A", "B", "C", "D", "E"),
        },
        "IOExpander": {
            "TEMPLATE": ButtonTemplate.FIVE_BUTTON,
            "BUTTONS": {
                "A": "GP0",
                "B": "GP1",
                "C": "GP2",
                "D": "GP3",
                "E": "GP4",
            },
        },
        "PiTFT": {
            "TEMPLATE": ButtonTemplate.FIVE_BUTTON,
            "BUTTONS": gpio_buttons["PiTFT"],
            "PAGES": ("MAIN", "MENU"),
            "OVERRIDES": {
                "MAIN": {
                    #5: ("", ""),
                    #6: ("", ""),
                    12: ("brightness_control", ""),
                    #13: ("", ""),
                    #16: ("", ""),
                },
            },
        },
        "Papirus": {
            "TEMPLATE": ButtonTemplate.FOUR_BUTTON,
            "BUTTONS": gpio_buttons["Papirus"],
            "PAGES": ("MAIN", "MENU"),
            "OVERRIDES": {
                "MAIN": {
                    #16: ("", ""),  # SW1(left)
                    #26: ("", ""),  # SW2
                    #20: ("", ""),  # SW3
                    #21: ("", ""),  # SW4
                },
            },
        },
        "DFRobot_RPi_Display": {
            "TEMPLATE": ButtonTemplate.TWO_BUTTON,
            "BUTTONS": gpio_buttons["DFRobot_RPi_Display"],
        },
        "Pirate_Audio": {
            "TEMPLATE": ButtonTemplate.FOUR_BUTTON,
            "BUTTONS": gpio_buttons["Pirate_Audio"],
        },
        "Pirate_Audio_old": {
            "TEMPLATE": ButtonTemplate.FOUR_BUTTON,
            "BUTTONS": gpio_buttons["Pirate_Audio_old"],
        },
        "Display_HAT_Mini": {
            "TEMPLATE": ButtonTemplate.FOUR_BUTTON,
            "BUTTONS": gpio_buttons["Display_HAT_Mini"],
        },
    }

    button_def = _build_button_profiles(button_templates, button_profile_defs)
    button_def["Custom_GPIO"] = {}
    button_def.update({
        # call from sensor_ant
        "Edge_Remote": {
            "MAIN": {
                "PAGE": ("scroll_prev", "scroll_next"),
                "CUSTOM": ("turn_on_off_light", "enter_menu"),
                "LAP": ("count_laps",),
            },
            #"MAIN": {
            #    "PAGE": ("scroll_prev", "scroll_next"),
            #    "CUSTOM": ("start_and_stop_manual", "reset_count"),
            #    "LAP": ("count_laps",),
            #},
            "MENU": {
                "PAGE": ("press_tab", ""),
                "CUSTOM": ("press_shift_tab", "back_menu"),
                "LAP": ("press_space",),
            },
            "MAP": {
                "PAGE": ("scroll_prev", "scroll_next"),
                "CUSTOM": ("change_mode", "map_zoom_minus"),
                "LAP": ("map_zoom_plus",),
            },
            "MAP_1": {
                "PAGE": ("", ""),  # go along the route / back along the route
                "CUSTOM": ("change_mode", "map_zoom_minus"),
                "LAP": ("map_zoom_plus",),
            },
            "COURSE_PROFILE": {
                "PAGE": ("scroll_prev", "scroll_next"),
                "CUSTOM": ("change_mode", "map_zoom_minus"),
                "LAP": ("map_zoom_plus",),
            },
            "COURSE_PROFILE_1": {
                "PAGE": ("", ""),  # go along the route / back along the route
                "CUSTOM": ("change_mode", "map_move_x_minus"),
                "LAP": ("map_move_x_plus",),
            },
        },
        # Zwift Click V2 (BLE)
        "Zwift_Click_V2": {
            "MAIN": {
                "NAVIGATION_UP": ("", ""),
                "NAVIGATION_DOWN": ("", ""),
                "NAVIGATION_LEFT": ("", ""),
                "NAVIGATION_RIGHT": ("", ""),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("", ""),
                "B": ("", ""),
                "Y": ("change_mode", "enter_menu"),
                "Z": ("turn_on_off_light", ""),
            },
            "MENU": {
                "NAVIGATION_UP": ("press_shift_tab", ""),
                "NAVIGATION_DOWN": ("press_tab", ""),
                "NAVIGATION_LEFT": ("back_menu", ""),
                "NAVIGATION_RIGHT": ("press_space", ""),
                "SHIFT_UP_LEFT": ("press_tab", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("press_space", ""),
                "SHIFT_UP_BOTH": ("back_menu", ""),
                "A": ("press_space", ""),
                "B": ("back_menu", ""),
                "Y": ("", ""),
                "Z": ("", ""),
            },
            "DIALOG": {
                "NAVIGATION_UP": ("press_shift_tab", ""),
                "NAVIGATION_DOWN": ("press_tab", ""),
                "NAVIGATION_LEFT": ("press_shift_tab", ""),
                "NAVIGATION_RIGHT": ("press_tab", ""),
                "SHIFT_UP_LEFT": ("press_shift_tab", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("press_tab", ""),
                "SHIFT_UP_BOTH": ("press_space", ""),
                "A": ("press_space", ""),
                "B": ("", ""),
                "Y": ("", ""),
                "Z": ("", ""),
            },
            "MAP": {
                "NAVIGATION_UP": ("", ""),
                "NAVIGATION_DOWN": ("", ""),
                "NAVIGATION_LEFT": ("", "map_overlay_prev_time"),
                "NAVIGATION_RIGHT": ("", "map_overlay_next_time"),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", ""),
                "Z": ("change_map_overlays", ""),
            },
            "MAP_1": {
                "NAVIGATION_UP": ("map_move_y_plus", ""),
                "NAVIGATION_DOWN": ("map_move_y_minus", ""),
                "NAVIGATION_LEFT": ("map_move_x_minus", "map_overlay_prev_time"),
                "NAVIGATION_RIGHT": ("map_move_x_plus", "map_overlay_next_time"),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", ""),
                "Z": ("change_map_overlays", ""),
            },
            "COURSE_PROFILE": {
                "NAVIGATION_UP": ("", ""),
                "NAVIGATION_DOWN": ("", ""),
                "NAVIGATION_LEFT": ("", ""),
                "NAVIGATION_RIGHT": ("", ""),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", ""),
                "Z": ("", ""),
            },
            "COURSE_PROFILE_1": {
                "NAVIGATION_UP": ("", ""),
                "NAVIGATION_DOWN": ("", ""),
                "NAVIGATION_LEFT": ("map_move_x_minus", ""),
                "NAVIGATION_RIGHT": ("map_move_x_plus", ""),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", ""),
                "Z": ("", ""),
            },
        },
        # override from "Zwift Click V2 (BLE)"
        "Zwift_Click_V2_DUAL": {
            "MAIN": {
                "NAVIGATION_UP": ("", ""),
                "NAVIGATION_DOWN": ("", ""),
                "NAVIGATION_LEFT": ("", ""),
                "NAVIGATION_RIGHT": ("", ""),
                "SHIFT_UP_LEFT": ("scroll_prev", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("scroll_next", "start_and_stop_manual"),
                "SHIFT_UP_BOTH": ("count_laps", "reset_count"),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", "enter_menu"),
                "Z": ("turn_on_off_light", ""),
            },
            "MAP_1": {
                "NAVIGATION_UP": ("map_move_y_plus", ""),
                "NAVIGATION_DOWN": ("map_move_y_minus", ""),
                "NAVIGATION_LEFT": ("map_move_x_minus", ""),
                "NAVIGATION_RIGHT": ("map_move_x_plus", ""),
                "SHIFT_UP_LEFT": ("map_overlay_prev_time", "get_screenshot"),
                "SHIFT_UP_RIGHT": ("map_overlay_next_time", ""),
                "SHIFT_UP_BOTH": ("", ""),
                "A": ("map_zoom_plus", ""),
                "B": ("map_zoom_minus", ""),
                "Y": ("change_mode", ""),
                "Z": ("change_map_overlays", ""),
            },
        },
        # CardputerZero built-in keyboard (bridge_cardputerzero)
        # 4-8 sit below the display: 4 back, 5/7 previous/next, 6 select, 8 menu.
        "CardputerZero_Keyboard": _build_key_profile(
            CARDPUTERZERO_KEYS,
            {
                "MAIN": {
                    "4": ("count_laps", "reset_count"),
                    "5 Z": ("scroll_prev", "get_screenshot"),
                    "6 ENTER SPACE": ("start_and_stop_manual", ""),
                    "7 C": ("scroll_next", ""),
                    "8": ("enter_menu", "open_quick_actions"),
                },
                "MENU": {
                    "4 ESC": ("back_menu", ""),
                    "5 Z F": ("press_shift_tab", ""),
                    "6 ENTER SPACE": ("press_space", ""),
                    "7 C X": ("press_tab", ""),
                    "8": ("back_menu", ""),
                },
                "DIALOG": {
                    "4 ESC": ("delete_popup", ""),
                    "5 Z F": ("press_shift_tab", ""),
                    "6 ENTER SPACE": ("press_space", ""),
                    "7 C X": ("press_tab", ""),
                },
                # numeric entry pages (AdjustWidget)
                "ADJUST": {
                    **{
                        digit: (f"input_digit:{digit}", "")
                        for digit in CARDPUTERZERO_DIGIT_KEYS
                    },
                    "BACKSPACE": ("delete_digit", "clear_digits"),
                    "ENTER SPACE": ("set_adjust_value", ""),
                    "ESC": ("back_menu", ""),
                    "F Z": ("press_shift_tab", ""),
                    "X C": ("press_tab", ""),
                },
                "MAP": {
                    "4": ("map_zoom_minus", "map_overlay_prev_time"),
                    "5 Z": ("scroll_prev", "get_screenshot"),
                    "6 ENTER SPACE": ("change_mode", "change_map_overlays"),
                    "7 C": ("scroll_next", ""),
                    "8": ("map_zoom_plus", "enter_menu"),
                },
                "MAP_1": {
                    "F": ("map_move_y_plus", ""),
                    "X": ("map_move_y_minus", ""),
                    "5 Z": ("map_move_x_minus", ""),
                    "7 C": ("map_move_x_plus", ""),
                    "4": ("map_zoom_minus", ""),
                    "8": ("map_zoom_plus", "map_search_route"),
                    "6 ENTER SPACE ESC": ("change_mode", ""),
                },
                "COURSE_PROFILE": {
                    "4": ("map_zoom_minus", ""),
                    "5 Z": ("scroll_prev", "get_screenshot"),
                    "6 ENTER SPACE": ("change_mode", ""),
                    "7 C": ("scroll_next", ""),
                    "8": ("map_zoom_plus", "enter_menu"),
                },
                "COURSE_PROFILE_1": {
                    "4": ("map_zoom_minus", ""),
                    "5 Z": ("map_move_x_minus", ""),
                    "6 ENTER SPACE ESC": ("change_mode", ""),
                    "7 C": ("map_move_x_plus", ""),
                    "8": ("map_zoom_plus", ""),
                },
            },
        ),
    })

    # Build dedicated profile for dual display + Zwift Click V2.
    # 1) copy from base profile
    # 2) override only entries defined in Zwift_Click_V2_DUAL
    zwift_click_v2_dual_overrides = copy.deepcopy(
        button_def["Zwift_Click_V2_DUAL"]
    )
    button_def["Zwift_Click_V2_DUAL"] = copy.deepcopy(button_def["Zwift_Click_V2"])
    for page_name, page_overrides in zwift_click_v2_dual_overrides.items():
        if page_name not in button_def["Zwift_Click_V2_DUAL"]:
            button_def["Zwift_Click_V2_DUAL"][page_name] = {}
        button_def["Zwift_Click_V2_DUAL"][page_name].update(page_overrides)

    for profile_button_def in button_def.values():
        if "MENU" in profile_button_def and "DIALOG" not in profile_button_def:
            profile_button_def["DIALOG"] = copy.deepcopy(profile_button_def["MENU"])

    page_mode = "MAIN"

    # mode group setting changed by change_mode
    button_mode_is_change = False
    button_mode_pages = {
        "MAIN": ["MAIN", "MAIN_1"],
        "MAP": ["MAP", "MAP_1"],
        "COURSE_PROFILE": ["COURSE_PROFILE", "COURSE_PROFILE_1"],
    }
    button_mode_index = {
        "MAIN": 0,
        "MAP": 0,
        "COURSE_PROFILE": 0,
    }

    def __init__(self, config):
        self.config = config
        self._dual_map_mode_active = False
        self.button_mode_index = dict(type(self).button_mode_index)
        self.button_def = copy.deepcopy(type(self).button_def)
        self.custom_gpio_button_template = getattr(
            config,
            "custom_gpio_button_template",
            type(self).custom_gpio_button_template,
        )
        self.custom_gpio_buttons = dict(
            getattr(config, "custom_gpio_buttons", type(self).custom_gpio_buttons)
        )
        self.custom_gpio_button_overrides = copy.deepcopy(
            getattr(config, "custom_gpio_button_overrides", {})
        )
        if hasattr(config, "use_custom_gpio_buttons"):
            self.use_custom_gpio_buttons = config.use_custom_gpio_buttons

        self._set_custom_gpio_profile()

    def _set_custom_gpio_profile(self):
        if self.custom_gpio_button_template is None or not self.custom_gpio_buttons:
            self.button_def["Custom_GPIO"] = {}
            self.use_custom_gpio_buttons = False
            return

        try:
            template = ButtonTemplate(self.custom_gpio_button_template)
        except (TypeError, ValueError):
            app_logger.warning(
                "Unknown custom GPIO button template: "
                f"{self.custom_gpio_button_template!r}"
            )
            self.use_custom_gpio_buttons = False
            return

        self.custom_gpio_button_template = template
        self.button_def["Custom_GPIO"] = build_gpio_button_profile(
            template,
            self.custom_gpio_buttons,
            self.custom_gpio_button_overrides,
        )
        if "MENU" in self.button_def["Custom_GPIO"]:
            self.button_def["Custom_GPIO"]["DIALOG"] = copy.deepcopy(
                self.button_def["Custom_GPIO"]["MENU"]
            )

    def _resolve_button_profile(self, button_hard):
        if button_hard != "Zwift_Click_V2":
            return button_hard
        if not self.config.G_DUAL_DISPLAY_MODE:
            return button_hard
        if "Zwift_Click_V2_DUAL" not in self.button_def:
            return button_hard

        if not self.config.sensor_uses("CTRL", self.config.SENSOR_PROTOCOL_BLE):
            return button_hard

        return "Zwift_Click_V2_DUAL"

    def press_button(self, button_hard, press_button, index):
        gui = self.config.gui
        if gui is None:
            return
        profile = self._resolve_button_profile(button_hard)
        mode_resolver = getattr(gui, "get_button_mode", None)
        button_mode = mode_resolver() if callable(mode_resolver) else None
        if button_mode is not None:
            if button_mode not in self.button_def[profile]:
                button_mode = "MAIN"
            self.page_mode = button_mode
            self._dispatch_button_action(
                gui,
                profile,
                press_button,
                index,
            )
            return

        if getattr(gui, "stack_widget", None) is None:
            return
        stack_index = gui.stack_widget.currentIndex()
        if stack_index < 1:  # Splash screen or empty stack
            return
        dialog_active = gui.dialog_exists()

        if dialog_active:
            profile_buttons = self.button_def[profile]
            if "DIALOG" in profile_buttons:
                self.page_mode = "DIALOG"
            elif "MENU" in profile_buttons:
                self.page_mode = "MENU"
            else:
                self.page_mode = "MAIN"
        else:
            w_index = stack_index
            if w_index == 1:
                current_widget = gui.current_navigation_page
                if (
                    current_widget is not None
                    and current_widget == gui.course_profile_graph_widget
                ):
                    mode_key = "COURSE_PROFILE"
                elif current_widget in self.config.map.pages or (
                    self.config.G_DUAL_DISPLAY_MODE and self._dual_map_mode_active
                ):
                    mode_key = "MAP"
                else:
                    mode_key = "MAIN"

                pages = self.button_mode_pages[mode_key]
                if pages:
                    mode_index = self.button_mode_index[mode_key]
                    if mode_index < 0 or mode_index >= len(pages):
                        mode_index = 0
                    self.page_mode = pages[mode_index]
                else:
                    self.page_mode = mode_key
                # for no implementation
                if self.page_mode not in self.button_def[profile]:
                    self.page_mode = "MAIN"
                    if self.config.G_DUAL_DISPLAY_MODE and mode_key == "MAP":
                        self._dual_map_mode_active = False
                        map_widget = gui.current_map_page
                        if map_widget is not None:
                            map_widget.lock_on()
            elif w_index >= 2:
                # Menu pages can request their own mode, e.g. ADJUST.
                menu_mode = gui.stack_widget.currentWidget().button_mode
                self.page_mode = (
                    menu_mode if menu_mode in self.button_def[profile] else "MENU"
                )

        self._dispatch_button_action(
            gui,
            profile,
            press_button,
            index,
        )

    def _dispatch_button_action(self, gui, profile, press_button, index):
        profile_buttons = self.button_def.get(profile)
        if profile_buttons is None:
            app_logger.warning(f"Unknown button profile: {profile!r}")
            return

        page_buttons = profile_buttons.get(self.page_mode)
        if page_buttons is None:
            app_logger.warning(
                f"Button page mode {self.page_mode!r} is not defined "
                f"for profile {profile!r}"
            )
            return

        if press_button not in page_buttons:
            app_logger.warning(
                "button key error: "
                f"'{press_button}' is not defined in "
                f"self.button_def['{profile}']['{self.page_mode}']"
            )
            return

        actions = page_buttons[press_button]
        if not 0 <= index < len(actions):
            app_logger.warning(
                f"Button action index {index} is out of range for "
                f"{profile!r}/{self.page_mode!r}/{press_button!r}"
            )
            return

        func_str = actions[index]
        if func_str in ("", "dummy"):
            # app_logger.debug(
            #     "[BUTTON] noop "
            #     f"device={button_hard}, profile={profile}, page={self.page_mode}, "
            #     f"key={press_button}, index={index}, action={func_str!r}"
            # )
            return

        # app_logger.debug(
        #     "[BUTTON] dispatch "
        #     f"device={button_hard}, profile={profile}, "
        #     f"stack_index={stack_index}, main_page_index={main_page_index}, "
        #     f"dialog_active={dialog_active}, page={self.page_mode}, "
        #     f"key={press_button}, index={index}, action={func_str}"
        # )

        # "action:arg" passes one string argument, e.g. "input_digit:4".
        func_name, _, arg = func_str.partition(":")
        handler = getattr(gui, func_name, None)
        if not callable(handler):
            app_logger.warning(
                f"GUI action {func_name!r} is not available for "
                f"{type(gui).__name__}"
            )
            return
        if arg:
            handler(arg)
        else:
            handler()

    def change_mode(self):
        # check MAP
        w = self.config.gui.current_navigation_page
        map_widget = self.config.gui.current_map_page

        if self.config.G_DUAL_DISPLAY_MODE:
            if w is not None and w == self.config.gui.course_profile_graph_widget:
                self.change_mode_index("COURSE_PROFILE")
                if not self.button_mode_is_change:
                    w.lock_on()
                else:
                    w.lock_off()
                return

            map_pages = self.button_mode_pages["MAP"]
            if not map_pages or map_widget is None:
                self.change_mode_index("MAIN")
                return

            if not self._dual_map_mode_active:
                self._dual_map_mode_active = True
                # Start from MAP_1 behavior when switching from MAIN in dual mode.
                initial_map_mode_index = 1 if len(map_pages) > 1 else 0
                self.button_mode_index["MAP"] = initial_map_mode_index
                self.button_mode_is_change = True
                self.page_mode = map_pages[initial_map_mode_index]
                map_widget.lock_off()
                return

            self.change_mode_index("MAP")
            if not self.button_mode_is_change:
                self._dual_map_mode_active = False
                self.page_mode = "MAIN"
                map_widget.lock_on()
            else:
                map_widget.lock_off()
            return

        if w in self.config.map.pages:
            mode = "MAP"
        elif w is not None and w == self.config.gui.course_profile_graph_widget:
            mode = "COURSE_PROFILE"
        else:
            self.change_mode_index("MAIN")
            return
        self.change_mode_index(mode)
        if self.button_mode_is_change:
            w.lock_off()
        else:
            w.lock_on()

    def change_mode_index(self, mode):
        self.button_mode_index[mode] = self.button_mode_index[mode] + 1
        self.button_mode_is_change = True
        if self.button_mode_index[mode] >= len(self.button_mode_pages[mode]):
            self.button_mode_index[mode] = 0
            self.button_mode_is_change = False
        self.page_mode = self.button_mode_pages[mode][
            self.button_mode_index[mode]
        ]


def build_gpio_button_profile(template, button_names, overrides=None):
    """Expand a button template for GPIO buttons and apply per-page overrides.

    Shared by the app (Custom_GPIO) and the boot launcher, which uses the MENU
    page so that its buttons behave like the app menu.
    """
    profile = _expand_button_template(
        Button_Config.button_templates[ButtonTemplate(template)],
        _button_key_map(*button_names),
    )
    for page_name, page_overrides in (overrides or {}).items():
        page_buttons = profile.get(page_name)
        if page_buttons is None:
            app_logger.warning(f"Unknown Custom_GPIO override page: {page_name!r}")
            continue
        for button_name, actions in page_overrides.items():
            if button_name not in page_buttons:
                app_logger.warning(
                    f"Unknown Custom_GPIO override button: {button_name!r}"
                )
                continue
            page_buttons[button_name] = tuple(actions)
    return profile
