"""Launcher input: GPIO buttons from the board preset and optional touch taps."""

import fcntl
import os
import struct
import time
from dataclasses import dataclass
from datetime import timedelta

from modules.board_config import BoardPreset
from modules.button_config import ButtonPress, build_gpio_button_profile
from modules.display.display_core import TOUCHSCREEN_INPUT_DEVICE
from modules.helper.gpio import GPIOPin

# App MENU page actions and their meaning in the launcher.
MENU_ACTIONS = {
    "press_shift_tab": "prev",
    "press_tab": "next",
    "press_space": "select",
    "back_menu": "back",
    "brightness_control": "light",
}
GPIO_CONSUMER = "pizero_launcher"
# Ignore a second edge from the same pin within this time.
REPEAT_GUARD_SEC = 0.2

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
BTN_TOUCH = 330
ABS_X, ABS_Y = 0, 1
INPUT_EVENT = struct.Struct("llHHi")
ABSINFO = struct.Struct("6i")
EVIOCGABS_BASE = 0x80184540


@dataclass(frozen=True)
class ButtonSet:
    actions: dict[GPIOPin, str]  # GPIO pin -> launcher action
    pull_up: bool
    help_text: str


def resolve_buttons(board: BoardPreset | None):
    """Return the launcher buttons of the board preset, or None."""
    if board is None or board.gpio_buttons is None:
        return None
    gpio = board.gpio_buttons
    menu = build_gpio_button_profile(gpio.template, gpio.pins, gpio.overrides)["MENU"]
    actions, names = {}, {}
    for name, assignment in menu.items():
        action = MENU_ACTIONS.get(assignment[ButtonPress.SHORT])
        if action is not None:
            actions[gpio.pins[name]] = action
            names.setdefault(action, []).append(name)
    move = names.get("prev", []) + names.get("next", [])
    hints = (
        ("move", move),
        ("select", names.get("select")),
        ("back", names.get("back")),
    )
    help_text = "   ".join(
        f"{'/'.join(keys)}: {label}" for label, keys in hints if keys
    )
    return ButtonSet(actions, gpio.pull_up, help_text)


class GpioButtons:
    def __init__(self, chip_path, actions, pull_up):
        import gpiod
        from gpiod.line import Bias, Direction, Edge

        self.actions = actions
        settings = gpiod.LineSettings(
            direction=Direction.INPUT,
            edge_detection=Edge.FALLING,
            bias=Bias.PULL_UP if pull_up else Bias.AS_IS,
            debounce_period=timedelta(milliseconds=10),
        )
        self.request = gpiod.request_lines(
            chip_path,
            consumer=GPIO_CONSUMER,
            config={tuple(actions): settings},
        )
        self.fd = self.request.fd
        self._last = {}

    def read(self):
        pressed = []
        now = time.monotonic()
        for event in self.request.read_edge_events():
            pin = event.line_offset
            if now - self._last.get(pin, 0.0) < REPEAT_GUARD_SEC:
                continue
            self._last[pin] = now
            pressed.append(self.actions[pin])
        return pressed

    def close(self):
        self.request.release()


class Touch:
    """Single-point taps from an evdev touchscreen, scaled to the screen."""

    def __init__(self, size, fd):
        self.fd = fd
        self.size = size
        self.ranges = [self._abs_range(axis) for axis in (ABS_X, ABS_Y)]
        self.x = self.y = 0
        self._down = None

    @classmethod
    def open(cls, size, path=TOUCHSCREEN_INPUT_DEVICE):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            return cls(size, fd)
        except OSError:
            os.close(fd)
            return None

    def _abs_range(self, axis):
        buf = bytearray(ABSINFO.size)
        fcntl.ioctl(self.fd, EVIOCGABS_BASE + axis, buf)
        _, minimum, maximum, *_ = ABSINFO.unpack(buf)
        return minimum, maximum

    def _scale(self, value, axis):
        minimum, maximum = self.ranges[axis]
        span = max(1, maximum - minimum)
        return (value - minimum) * (self.size[axis] - 1) // span

    def read(self):
        """Return ("down"|"up", x, y) events completed by EV_SYN."""
        try:
            data = os.read(self.fd, INPUT_EVENT.size * 64)
        except BlockingIOError:
            return []
        events = []
        for _, _, ev_type, code, value in INPUT_EVENT.iter_unpack(data):
            if ev_type == EV_ABS and code == ABS_X:
                self.x = self._scale(value, 0)
            elif ev_type == EV_ABS and code == ABS_Y:
                self.y = self._scale(value, 1)
            elif ev_type == EV_KEY and code == BTN_TOUCH:
                self._down = "down" if value else "up"
            elif ev_type == EV_SYN and self._down is not None:
                events.append((self._down, self.x, self.y))
                self._down = None
        return events

    def close(self):
        os.close(self.fd)
