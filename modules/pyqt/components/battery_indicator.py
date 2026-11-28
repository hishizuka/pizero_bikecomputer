from math import isfinite

from modules.qt._qt_qtwidgets import QT_ALIGN_CENTER, QtCore, QtGui, QtWidgets

from . import icons


class BatteryIndicator(QtWidgets.QLabel):
    NORMAL_COLOR = "#f5f5f5"
    LOW_COLOR = "#ffd166"
    CRITICAL_COLOR = "#ff4d4d"
    CHARGING_COLOR = "#2ecc71"
    TRACK_COLOR = "#555555"
    LIGHT_NORMAL_COLOR = "#333333"
    LIGHT_TRACK_COLOR = "#cccccc"
    ICON_WIDTH = 30
    ICON_HEIGHT = 16
    BODY_WIDTH = ICON_WIDTH * 780 / 880
    CHARGING_WIDTH = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        # The two-pixel bottom inset aligns the icon with the text's visible center.
        self.setFixedSize(self.ICON_WIDTH, self.ICON_HEIGHT + 2)
        self._state = None
        self.hide()

    def set_level(self, percentage, charge_state):
        state = (percentage, charge_state)
        if state != self._state:
            self._state = state
            self.setFixedWidth(
                self.ICON_WIDTH
                + (self.CHARGING_WIDTH if charge_state == "charging" else 0)
            )
            self.setPixmap(self._render(percentage, charge_state))
            description = {
                "charging": "Charging",
                "discharging": "Discharging",
                "full": "Fully charged",
                "not_charging": "Not charging",
                "unknown": "Charge state unknown",
            }[charge_state]
            self.setAccessibleName(f"Battery {percentage}%, {description}")
            self.setToolTip(self.accessibleName())
        self.show()

    def _render(self, percentage, charge_state, *, dark=True, low_battery=False):
        charging = charge_state == "charging"
        if charging:
            color = self.CHARGING_COLOR
        elif low_battery or percentage < 10:
            color = self.CRITICAL_COLOR
        elif percentage < 20:
            color = self.LOW_COLOR
        else:
            color = self.NORMAL_COLOR if dark else self.LIGHT_NORMAL_COLOR
        warning = not charging and (low_battery or percentage < 20)

        # Render at device resolution so the small numerals stay sharp on HiDPI screens.
        ratio = self.devicePixelRatioF()
        pixmap = QtGui.QPixmap(
            round(self.width() * ratio), round(self.height() * ratio)
        )
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        offset = self.CHARGING_WIDTH if charging else 0
        bounds = QtCore.QRect(offset, 0, self.ICON_WIDTH, self.ICON_HEIGHT)
        size = bounds.size()
        track_color = self.TRACK_COLOR if dark else self.LIGHT_TRACK_COLOR
        if warning:
            track_color = "#242424"
        track = icons.BatteryIcon(color=track_color).pixmap(size)
        foreground = icons.BatteryIcon(color=color).pixmap(size)
        painter.drawPixmap(bounds, track)
        # Use the same silhouette for both layers, without a separate inner border.
        fill_rect = QtCore.QRectF(
            offset, 0, self.BODY_WIDTH * percentage / 100, self.ICON_HEIGHT
        )
        painter.save()
        painter.setClipRect(fill_rect)
        painter.drawPixmap(bounds, foreground)
        painter.restore()

        interior = QtCore.QRectF(offset, 0, self.BODY_WIDTH, self.ICON_HEIGHT)
        font = self.font()
        font.setPixelSize(11)
        font.setBold(True)
        painter.setFont(font)
        empty_text_color = color if warning else ("#ffffff" if dark else "#222222")
        painter.setPen(QtGui.QColor(empty_text_color))
        painter.drawText(interior, QT_ALIGN_CENTER, str(percentage))
        # Cut the dark numerals out of the filled portion, as in phone status bars.
        painter.save()
        painter.setClipRect(fill_rect)
        painter.setPen(
            QtGui.QColor("#101010" if dark or warning or charging else "#ffffff")
        )
        painter.drawText(interior, QT_ALIGN_CENTER, str(percentage))
        painter.restore()

        if charging:
            bolt = icons.BatteryBoltIcon(color=color).pixmap(QtCore.QSize(8, 12))
            painter.drawPixmap(0, 2, bolt)
        painter.end()
        return pixmap


class SensorBatteryIndicator(BatteryIndicator):
    LOW_COLOR = BatteryIndicator.CRITICAL_COLOR
    STATUS_LEVELS = {
        "New": 5,
        "New/Full": 5,
        "Good": 4,
        "Ok": 3,
        "OK": 3,
        "Low": 2,
        "Critical": 1,
    }

    def __init__(self, parent):
        super().__init__(parent)
        self._reading = (False, None, None)
        self.setStyleSheet("background-color: transparent;")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        parent.installEventFilter(self)

    def set_reading(self, paired, percentage=None, status=None):
        if percentage is not None and isfinite(percentage) and 0 <= percentage <= 100:
            percentage = round(percentage)
        else:
            percentage = None
        if status not in self.STATUS_LEVELS and status != "Charging":
            status = None
        reading = (paired, percentage, status)
        if reading == self._reading:
            return
        self._reading = reading
        self.setFixedWidth(
            self.ICON_WIDTH + (self.CHARGING_WIDTH if status == "Charging" else 0)
        )
        if percentage is not None:
            description = f"Battery {percentage}%"
            if status in ("Charging", "Low", "Critical"):
                description += f", {status}"
        elif status is not None:
            description = f"Battery {status}"
        else:
            description = "Battery status unavailable" if paired else ""
        self.setAccessibleName(description)
        self.setToolTip(description)
        self.setVisible(paired)
        self.update()

    def eventFilter(self, watched, event):
        if event.type() in (
            QtCore.QEvent.Type.FocusIn,
            QtCore.QEvent.Type.FocusOut,
            QtCore.QEvent.Type.MouseButtonPress,
            QtCore.QEvent.Type.MouseButtonRelease,
        ):
            self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        paired, percentage, status = self._reading
        if not paired:
            return
        button = self.parentWidget()
        dark = button.hasFocus() or button.isDown()
        painter = QtGui.QPainter(self)
        if percentage is not None:
            charge_state = "charging" if status == "Charging" else "unknown"
            painter.drawPixmap(
                0,
                0,
                self._render(
                    percentage,
                    charge_state,
                    dark=dark,
                    low_battery=status in ("Low", "Critical"),
                ),
            )
        elif status is not None:
            painter.drawPixmap(0, 0, self._render_status(status, dark))
        else:
            painter.setPen(QtGui.QColor("#aaaaaa" if dark else "#888888"))
            font = self.font()
            font.setPixelSize(16)
            painter.setFont(font)
            painter.drawText(self.rect(), QT_ALIGN_CENTER, "—")
        painter.end()

    def _render_status(self, status, dark):
        ratio = self.devicePixelRatioF()
        pixmap = QtGui.QPixmap(
            round(self.width() * ratio), round(self.height() * ratio)
        )
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        charging = status == "Charging"
        offset = self.CHARGING_WIDTH if charging else 0
        color = self.NORMAL_COLOR if dark else self.LIGHT_NORMAL_COLOR
        if status == "Low":
            color = self.LOW_COLOR
        elif status == "Critical":
            color = self.CRITICAL_COLOR
        elif charging:
            color = self.CHARGING_COLOR
        bounds = QtCore.QRect(offset, 0, self.ICON_WIDTH, self.ICON_HEIGHT)
        painter.drawPixmap(bounds, icons.BatteryIcon(color=color).pixmap(bounds.size()))
        interior = QtCore.QRectF(
            offset + 1.5, 1.5, self.BODY_WIDTH - 3, self.ICON_HEIGHT - 3
        )
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(self.TRACK_COLOR if dark else "#eeeeee"))
        painter.drawRoundedRect(interior, 1, 1)
        # These are categorical steps, not estimated percentages.
        if not charging:
            gap = 1.0
            width = (interior.width() - 4 * gap) / 5
            painter.setBrush(QtGui.QColor(color))
            for index in range(self.STATUS_LEVELS[status]):
                segment = QtCore.QRectF(
                    interior.x() + index * (width + gap),
                    interior.y(),
                    width,
                    interior.height(),
                )
                painter.drawRoundedRect(segment, 0.5, 0.5)
        else:
            bolt = icons.BatteryBoltIcon(color=color).pixmap(QtCore.QSize(8, 12))
            painter.drawPixmap(0, 2, bolt)
        painter.end()
        return pixmap
