"""Resolve board GPIO wiring to Linux character devices."""

import sys
from collections.abc import Mapping
from functools import cache
from pathlib import Path

type GPIOPin = int | tuple[str, int]
type GPIOLine = tuple[str, int]

_PI_HEADER_LABELS = frozenset(("pinctrl-bcm2835", "pinctrl-bcm2711", "pinctrl-rp1"))


class GPIOChips:
    def __init__(self, chips: tuple[tuple[str, str, int], ...]):
        self._chips = chips

    def resolve(self, pin: GPIOPin) -> GPIOLine | None:
        """Accept a Pi BCM pin or an explicit (chip label, offset) pair."""
        if isinstance(pin, int):
            labels, offset = _PI_HEADER_LABELS, pin
        else:
            label, offset = pin
            labels = (label,)
        matches = [(path, size) for path, label, size in self._chips if label in labels]
        if len(matches) == 1:
            path, num_lines = matches[0]
            if 0 <= offset < num_lines:
                return path, offset
        return None

    def group[T](self, pins: Mapping[GPIOPin, T]) -> dict[str, dict[int, T]]:
        groups: dict[str, dict[int, T]] = {}
        for pin, value in pins.items():
            line = self.resolve(pin)
            if line is None:
                raise RuntimeError(f"GPIO line {pin!r} could not be resolved")
            path, offset = line
            offsets = groups.setdefault(path, {})
            if offset in offsets:
                raise RuntimeError(f"GPIO line {path}:{offset} is assigned more than once")
            offsets[offset] = value
        return groups


@cache
def detect_gpio() -> GPIOChips:
    if sys.platform != "linux":
        return GPIOChips(())
    try:
        from gpiod import Chip, ChipInfo
    except ImportError:
        return GPIOChips(())

    chips = {}
    for candidate in Path("/dev").glob("gpiochip*"):
        try:
            path = str(candidate.resolve(strict=True))
            if path in chips:
                continue
            with Chip(path) as chip:
                info: ChipInfo = chip.get_info()
                chips[path] = (path, info.label, info.num_lines)
        except OSError:
            continue
    return GPIOChips(tuple(chips.values()))
