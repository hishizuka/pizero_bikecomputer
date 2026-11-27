"""Framebuffer output, backlight and fonts for the launcher on the MIP panel."""

import fcntl
from pathlib import Path

from PIL import ImageFont

from modules.display.mip_backlight import MIP_BACKLIGHT_PATH, write_mip_backlight
from modules.display.mip_display_drm import clear_sharp_drm

FB_DEVICE = Path("/dev/fb0")
FB_SYSFS = Path("/sys/class/graphics/fb0")
FBIOBLANK = 0x4611
FB_BLANK_UNBLANK = 0
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
DEFAULT_SIZE = (272, 451)

# Views draw with the 64-color levels 0/85/170/255. sharp-drm treats its input
# as sRGB and dithers between linear levels, so the middle levels go out as
# 156/213 to stay solid.
_PANEL_LEVELS = {85: 156, 170: 213}
_PANEL_LUT = [_PANEL_LEVELS.get(value, value) for value in range(256)] * 3


def framebuffer_geometry(sysfs=FB_SYSFS):
    try:
        width, height = map(int, (sysfs / "virtual_size").read_text().split(","))
        stride = int((sysfs / "stride").read_text())
    except (OSError, ValueError):
        return DEFAULT_SIZE, DEFAULT_SIZE[0] * 4
    return (width, height), stride


class Framebuffer:
    def __init__(self, path=FB_DEVICE):
        self.path = path
        self.size, self.stride = framebuffer_geometry()

    def show(self, image):
        data = image.point(_PANEL_LUT).convert("RGBA").tobytes("raw", "BGRA")
        row = self.size[0] * 4
        if self.stride != row:
            padding = bytes(self.stride - row)
            padded = bytearray()
            for start in range(0, len(data), row):
                end = start + row
                padded.extend(data[start:end])
                padded.extend(padding)
            data = padded
        with open(self.path, "wb") as fb:
            # Activate the DRM fbdev plane before drawing.
            fcntl.ioctl(fb, FBIOBLANK, FB_BLANK_UNBLANK)
            fb.write(data)

    def clear(self):
        clear_sharp_drm()


class PngOutput:
    """Writes the frame to a PNG file (development and screen checks)."""

    def __init__(self, path, size=DEFAULT_SIZE):
        self.path = Path(path)
        self.size = size

    def show(self, image):
        image.save(self.path)


class Backlight:
    def __init__(self, percent, enabled=True, path=MIP_BACKLIGHT_PATH):
        self.path = path
        self.percent = percent
        self.on = False
        self.max_brightness = 0
        if not enabled:
            return
        try:
            self.max_brightness = int((path / "max_brightness").read_text())
        except (OSError, ValueError):
            pass

    def set(self, on):
        if self.max_brightness <= 0 or on == self.on:
            return
        try:
            write_mip_backlight(
                self.path, self.max_brightness, self.percent if on else 0
            )
        except OSError:
            self.max_brightness = 0
            return
        self.on = on


class Fonts:
    def __init__(self, font_dir=None):
        font_dir = Path(font_dir) if font_dir else FONT_DIR
        self.head = self._load(font_dir, "DejaVuSans-Bold.ttf", 16)
        self.card = self._load(font_dir, "DejaVuSans-Bold.ttf", 40)
        self.body = self._load(font_dir, "DejaVuSans.ttf", 15)
        self.body_bold = self._load(font_dir, "DejaVuSans-Bold.ttf", 15)
        self.row = self._load(font_dir, "DejaVuSans-Bold.ttf", 17)
        self.mono = self._load(font_dir, "DejaVuSansMono.ttf", 14)
        self.small = self._load(font_dir, "DejaVuSans.ttf", 13)

    @staticmethod
    def _load(font_dir, name, size):
        try:
            return ImageFont.truetype(font_dir / name, size)
        except OSError:
            return ImageFont.load_default(size)
