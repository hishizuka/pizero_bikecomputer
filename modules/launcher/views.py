"""Launcher screens drawn with Pillow for the 64-color MIP panel.

Colors use only the panel levels 0/85/170/255 and text is drawn without
antialiasing. Each view returns the image and its selectable items, which both
buttons (focus) and touch (hit test) use.
"""

from dataclasses import dataclass

from PIL import Image, ImageDraw

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GRAY = (170, 170, 170)
DARK_GRAY = (85, 85, 85)
ACCENT = (0, 85, 255)
ALERT = (255, 0, 0)

MARGIN = 12
HEADER_H = 44
CARD_TOP, CARD_BOTTOM = 56, 196
STATUS_Y = 208
ROW_H = 52
HOME_ROWS = ((300, "maintenance", "Maintenance"), (364, "power", "Power"))
SHEET_TOP = 214
# Bottom row of the Power sheet and Maintenance (Cancel / Back).
BOTTOM_ROW_Y = SHEET_TOP + 44 + 2 * 56
PATH_TOP = 154
PATH_ROW_H = 50
PATH_LABELS = {
    "wifi": "Wi-Fi",
    "bt": "BT tethering",
    "tunnel": "BLE tunnel",
    "tailcat": "Remote SSH",
}
DETAIL_MAX_CHARS = 32


@dataclass(frozen=True)
class Item:
    name: str
    box: tuple[int, int, int, int]
    enabled: bool = True

    def contains(self, x, y):
        x0, y0, x1, y1 = self.box
        return x0 <= x <= x1 and y0 <= y <= y1


@dataclass(frozen=True)
class PathRow:
    name: str
    value: str
    detail: str
    enabled: bool = True


# Shown until the network worker has read the real state.
PATH_PLACEHOLDERS = tuple(
    PathRow(name, "…", "Reading…", enabled=False) for name in PATH_LABELS
)


class Painter:
    def __init__(self, size, fonts, footer=""):
        self.size = size
        self.fonts = fonts
        self.width = size[0]
        # Button help drawn on the last line of every screen that takes input.
        self.footer = footer

    def _new(self, title):
        image = Image.new("RGB", self.size, WHITE)
        draw = ImageDraw.Draw(image)
        draw.fontmode = "1"
        self._header(draw, title)
        return image, draw

    def _header(self, d, title):
        d.rectangle((0, 0, self.width - 1, HEADER_H - 1), fill=BLACK)
        d.text(
            (MARGIN, HEADER_H // 2),
            title,
            font=self.fonts.head,
            fill=WHITE,
            anchor="lm",
        )

    def _footer(self, d):
        if self.footer:
            d.text(
                (MARGIN + 2, self.size[1] - 16),
                self.footer,
                font=self.fonts.small,
                fill=DARK_GRAY,
                anchor="lm",
            )

    @staticmethod
    def _chevron(d, x, y, color):
        d.line((x - 6, y - 10, x + 4, y, x - 6, y + 10), fill=color, width=3)

    @staticmethod
    def _focus_ring(d, box, radius):
        x0, y0, x1, y1 = box
        d.rounded_rectangle(
            (x0 - 5, y0 - 5, x1 + 5, y1 + 5), radius + 5, outline=ACCENT, width=3
        )

    def _card(self, d, starting, focused, enabled=True):
        box = (MARGIN, CARD_TOP, self.width - MARGIN, CARD_BOTTOM)
        x0, y0, x1, y1 = box
        if starting:
            d.rounded_rectangle(box, 14, fill=BLACK)
            fg = WHITE
        else:
            fg = BLACK if enabled else GRAY
            d.rounded_rectangle(box, 14, outline=fg, width=3, fill=WHITE)
        d.text((x0 + 18, y0 + 62), "pizero", font=self.fonts.card, fill=fg, anchor="ls")
        if starting:
            d.text(
                (x0 + 18, y1 - 22),
                "Starting…",
                font=self.fonts.body_bold,
                fill=fg,
                anchor="ls",
            )
        elif enabled:
            self._chevron(d, x1 - 22, (y0 + y1) // 2, fg)
        if focused:
            self._focus_ring(d, box, 14)
        return box

    def _status(self, d, lines, alert=False):
        x = MARGIN + 2
        if alert:
            d.ellipse((x, STATUS_Y + 1, x + 18, STATUS_Y + 19), fill=ALERT)
            d.text(
                (x + 9, STATUS_Y + 10),
                "!",
                font=self.fonts.body_bold,
                fill=WHITE,
                anchor="mm",
            )
            x += 26
        for i, line in enumerate(lines):
            d.text(
                (x, STATUS_Y + 10 + i * 21),
                line,
                font=self.fonts.body,
                fill=BLACK,
                anchor="lm",
            )

    def _row(self, d, y, label, enabled=True, focused=False, chevron=True):
        box = (MARGIN, y, self.width - MARGIN, y + ROW_H - 4)
        color = BLACK if enabled else GRAY
        d.rounded_rectangle(box, 10, outline=color, width=2, fill=WHITE)
        mid = y + (ROW_H - 4) // 2
        d.text((MARGIN + 16, mid), label, font=self.fonts.row, fill=color, anchor="lm")
        # Rows that open a screen or act show a chevron; Back and Cancel do not.
        if enabled and chevron:
            self._chevron(d, self.width - MARGIN - 20, mid, color)
        if focused:
            self._focus_ring(d, box, 10)
        return box

    def home(self, title, alert, focus, *, starting=False):
        image, d = self._new(title)
        card = self._card(d, starting, not starting and focus == 0)
        items = [Item("start", card)]
        lines = (
            ["Starting pizero.", "The app takes over in ~20 s."]
            if starting
            else alert or ["Ready."]
        )
        self._status(d, lines, alert=not starting and bool(alert))
        for i, (y, name, label) in enumerate(HOME_ROWS, 1):
            box = self._row(
                d, y, label, enabled=not starting, focused=not starting and focus == i
            )
            items.append(Item(name, box))
        if starting:
            return image, []
        self._footer(d)
        return image, items

    def power(self, title, focus):
        image, d = self._new(title)
        # HOME underneath, drawn faint because the panel has no alpha blending.
        self._card(d, False, False, enabled=False)
        d.line((0, SHEET_TOP, self.width - 1, SHEET_TOP), fill=BLACK, width=3)
        d.text(
            (MARGIN + 2, SHEET_TOP + 22),
            "Power",
            font=self.fonts.head,
            fill=BLACK,
            anchor="lm",
        )
        items = []
        # Cancel sits where HOME's Power row was, so a double tap lands on it.
        for i, (name, label) in enumerate(
            (("poweroff", "Power off"), ("restart", "Restart"), ("cancel", "Cancel"))
        ):
            box = self._row(
                d,
                SHEET_TOP + 44 + i * 56,
                label,
                focused=focus == i,
                chevron=name != "cancel",
            )
            items.append(Item(name, box))
        self._footer(d)
        return image, items

    def _path_row(self, d, y, row, focused):
        box = (MARGIN, y, self.width - MARGIN, y + PATH_ROW_H - 6)
        color = BLACK if row.enabled else GRAY
        d.rounded_rectangle(box, 10, outline=color, width=2, fill=WHITE)
        d.text(
            (MARGIN + 14, y + 15),
            PATH_LABELS[row.name],
            font=self.fonts.row,
            fill=color,
            anchor="lm",
        )
        d.text(
            (self.width - MARGIN - 14, y + 15),
            row.value,
            font=self.fonts.body_bold,
            fill=color,
            anchor="rm",
        )
        detail = row.detail
        if len(detail) > DETAIL_MAX_CHARS:
            detail = detail[: DETAIL_MAX_CHARS - 1] + "…"
        d.text(
            (MARGIN + 14, y + 34),
            detail,
            font=self.fonts.small,
            fill=DARK_GRAY if row.enabled else GRAY,
            anchor="lm",
        )
        if focused:
            self._focus_ring(d, box, 10)
        return box

    def maintenance(self, info, paths, focus):
        image, d = self._new("Maintenance")
        y = 62
        for label, value in (
            ("Host", info.host),
            ("SSH", info.ssh),
            ("Storage", info.storage),
        ):
            d.text(
                (MARGIN + 2, y),
                label,
                font=self.fonts.small,
                fill=DARK_GRAY,
                anchor="lm",
            )
            d.text((84, y), value, font=self.fonts.mono, fill=BLACK, anchor="lm")
            y += 24
        d.text(
            (MARGIN + 2, 140),
            "Network",
            font=self.fonts.small,
            fill=DARK_GRAY,
            anchor="lm",
        )
        items = []
        for i, row in enumerate(paths):
            y = PATH_TOP + i * PATH_ROW_H
            box = self._path_row(d, y, row, focused=focus == i and row.enabled)
            items.append(Item(row.name, box, row.enabled))
        # Back sits where the Power sheet has Cancel.
        box = self._row(
            d, BOTTOM_ROW_Y, "Back", focused=focus == len(items), chevron=False
        )
        items.append(Item("back", box))
        self._footer(d)
        return image, items

    def message(self, title, heading, lines):
        image, d = self._new(title)
        d.text((MARGIN + 2, 90), heading, font=self.fonts.row, fill=BLACK, anchor="lm")
        for i, line in enumerate(lines):
            d.text(
                (MARGIN + 2, 124 + i * 22),
                line,
                font=self.fonts.body,
                fill=BLACK,
                anchor="lm",
            )
        return image, []
