from itertools import pairwise

from modules.qt._qt_qtwidgets import QT_EXPANDING, QtCore, QtGui, QtWidgets
from modules.sensor.ant.ant_device_radar import RadarStatus, RadarThreat
from modules.utils import round_half_away_from_zero


class RadarPanel(QtWidgets.QWidget):
    RANGE_METRES = 160.0
    REFRESH_MS = 250
    BACKGROUND = QtGui.QColor("#161616")
    FOREGROUND = QtGui.QColor("#ffffff")
    MUTED = QtGui.QColor("#8e8e8e")
    FAST_COLOR = QtGui.QColor("#ffda00")
    STATUS_TEXT = {
        RadarStatus.UNAVAILABLE: "No radar signal",
        RadarStatus.CLEAR: "No targets",
        RadarStatus.UNKNOWN: "Radar status unknown",
        RadarStatus.ERROR: "Radar error",
    }

    def __init__(self, get_snapshot, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QT_EXPANDING, QT_EXPANDING)
        self._get_snapshot = get_snapshot
        self._display_state = (None, False, ())
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(self.REFRESH_MS)
        self._timer.timeout.connect(self._refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _refresh(self):
        snapshot = self._get_snapshot()
        state = (None, False, ())
        if snapshot is not None:
            # Sort from far to near and compare only fields used for drawing.
            targets = tuple(
                sorted(
                    ((target.distance, target.threat) for target in snapshot.targets),
                    key=lambda target: (-target[0], target[1]),
                )
            )
            state = (snapshot.status, snapshot.has_unknown_targets, targets)
        if self._display_state != state:
            self._display_state = state
            self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), self.BACKGROUND)
        margin = min(13, self.width() * 0.05)
        status, unknown_targets, targets = self._display_state
        priority = min(
            targets, key=lambda target: (-target[1], target[0]), default=None
        )
        if status is None:
            label = "Radar not paired"
        elif priority is None:
            label = self.STATUS_TEXT[status]
        else:
            label = (
                "Fast approach"
                if priority[1] == RadarThreat.FAST_APPROACH
                else "Approaching"
            )
            if unknown_targets:
                label += " !"
        distance = priority[0] if priority is not None else None
        self._paint_header(painter, margin, label, distance)
        self._paint_track(
            painter,
            margin,
            bool(targets) or status == RadarStatus.CLEAR,
            targets,
            priority,
        )
        painter.end()

    def _set_font(self, painter, size, *, bold=False):
        font = self.font()
        font.setPixelSize(max(1, round(size)))
        font.setBold(bold)
        painter.setFont(font)
        return painter.fontMetrics()

    def _paint_header(self, painter, margin, label, distance):
        height = self.height()
        center_y = height * 0.30
        right = self.width() - margin
        painter.setPen(self.FOREGROUND)
        if distance is not None:
            distance_text = str(round_half_away_from_zero(distance))
            unit_size = min(16, height * 0.22)
            unit_width = self._set_font(painter, unit_size).horizontalAdvance("m")
            metrics = self._set_font(painter, min(35, height * 0.48), bold=True)
            baseline = center_y + (metrics.ascent() - metrics.descent()) / 2
            distance_x = (
                right - unit_width - 4 - metrics.horizontalAdvance(distance_text)
            )
            painter.drawText(QtCore.QPointF(distance_x, baseline), distance_text)
            self._set_font(painter, unit_size)
            painter.drawText(QtCore.QPointF(right - unit_width, baseline), "m")
            right = distance_x - 8

        metrics = self._set_font(painter, min(19, height * 0.27), bold=True)
        label = metrics.elidedText(
            label, QtCore.Qt.TextElideMode.ElideRight, max(0, int(right - margin))
        )
        baseline = center_y + (metrics.ascent() - metrics.descent()) / 2
        painter.drawText(QtCore.QPointF(margin, baseline), label)

    def _paint_track(self, painter, margin, active, targets, priority):
        height = self.height()
        center_y = height * 0.73
        marker_size = min(22, height * 0.36)
        bike_size = min(20, height * 0.34, self.width() * 0.09)
        bike_x = self.width() - margin - bike_size / 2
        track_right = bike_x - bike_size / 2 - 3
        track_height = min(20, height * 0.30)
        if active:
            painter.setPen(QtGui.QPen(QtGui.QColor("#515151"), 1))
            painter.setBrush(QtGui.QColor("#2e2e2e"))
            rail = QtCore.QRectF(
                margin, center_y - track_height / 2, track_right - margin, track_height
            )
            painter.drawRoundedRect(rail, track_height / 2, track_height / 2)
        else:
            painter.setPen(
                QtGui.QPen(QtGui.QColor("#555555"), 1, QtCore.Qt.PenStyle.DashLine)
            )
            painter.drawLine(
                QtCore.QPointF(margin, center_y), QtCore.QPointF(track_right, center_y)
            )
        self._draw_bike(
            painter,
            bike_x,
            center_y,
            bike_size,
            self.FOREGROUND if active else self.MUTED,
        )
        if targets:
            self._paint_targets(
                painter,
                targets,
                priority,
                margin + 11,
                track_right - 11,
                center_y,
                marker_size,
            )

    def _paint_targets(self, painter, targets, priority, left, right, y, size):
        positions = [
            right - (right - left) * min(distance / self.RANGE_METRES, 1.0)
            for distance, _ in targets
        ]
        if len(positions) > 1:
            positions = self._separate_markers(positions, left, right)

        for index, (x, target) in enumerate(zip(positions, targets)):
            previous = positions[index - 1] if index else -float("inf")
            following = (
                positions[index + 1] if index + 1 < len(positions) else float("inf")
            )
            clearance = min(x - previous, following - x)
            _, threat = target
            fast = threat == RadarThreat.FAST_APPROACH
            if clearance >= size or (target is priority and clearance >= size / 2 + 4):
                if fast:
                    painter.setPen(QtCore.Qt.PenStyle.NoPen)
                    painter.setBrush(self.FAST_COLOR)
                    badge = QtCore.QRectF(x - size / 2, y - size / 2, size, size)
                    painter.drawRoundedRect(badge, 5, 5)
                color = self.BACKGROUND if fast else self.FOREGROUND
                self._draw_car(painter, x, y, size * 0.75, color)
            else:
                self._draw_small_marker(painter, x, y, fast)

    @staticmethod
    def _separate_markers(positions, left, right):
        # Keep touching markers visible while keeping each group near its true range.
        gap = min(7.0, (right - left) / (len(positions) - 1))
        if all(b - a >= gap for a, b in pairwise(positions)):
            return positions
        forward = positions.copy()
        backward = positions.copy()
        for index in range(1, len(positions)):
            forward[index] = max(forward[index], forward[index - 1] + gap)
        for index in range(len(positions) - 2, -1, -1):
            backward[index] = min(backward[index], backward[index + 1] - gap)
        merged = [(a + b) / 2 for a, b in zip(forward, backward)]
        shift = max(0, left - merged[0]) + min(0, right - merged[-1])
        return [x + shift for x in merged]

    def _draw_small_marker(self, painter, x, y, fast):
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(self.FAST_COLOR if fast else self.FOREGROUND)
        point = QtCore.QPointF
        if fast:
            painter.drawPolygon(
                QtGui.QPolygonF(
                    [point(x, y - 4), point(x + 3, y + 2.5), point(x - 3, y + 2.5)]
                )
            )
        else:
            painter.drawEllipse(point(x, y), 2, 2)

    @staticmethod
    def _draw_car(painter, x, y, size, color):
        point = QtCore.QPointF
        painter.save()
        painter.translate(x - size / 2, y - size / 2)
        painter.scale(size / 24, size / 24)
        painter.setPen(QtGui.QPen(color, 1.75, cap=QtCore.Qt.PenCapStyle.RoundCap))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QtCore.QRectF(3.5, 9, 17, 8.5), 2, 2)
        painter.drawPolyline(
            QtGui.QPolygonF(
                [point(5.5, 9), point(8, 4.7), point(16, 4.7), point(18.5, 9)]
            )
        )
        for edge in (6, 18):
            painter.drawLine(point(edge, 18), point(edge, 20))
        painter.drawLine(point(6.5, 13.3), point(8.4, 13.3))
        painter.drawLine(point(15.6, 13.3), point(17.5, 13.3))
        painter.restore()

    @staticmethod
    def _draw_bike(painter, x, y, size, color):
        point = QtCore.QPointF
        painter.save()
        painter.translate(x - size / 2, y - size / 2)
        painter.scale(size / 24, size / 24)
        painter.setPen(QtGui.QPen(color, 1.85, cap=QtCore.Qt.PenCapStyle.RoundCap))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for wheel in (5.4, 18.8):
            painter.drawEllipse(point(wheel, 16.8), 3.75, 3.75)
        painter.drawPolyline(
            QtGui.QPolygonF(
                [
                    point(5.4, 16.8),
                    point(9, 10.5),
                    point(12.3, 16.8),
                    point(15.5, 10.4),
                    point(9, 10.5),
                ]
            )
        )
        painter.drawPolyline(
            QtGui.QPolygonF([point(18.8, 16.8), point(14.7, 7.4), point(17.6, 7.4)])
        )
        painter.drawLine(point(7.8, 8.6), point(10.8, 8.6))
        painter.restore()
