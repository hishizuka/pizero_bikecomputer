import asyncio
import inspect
from math import isfinite

from modules.app_logger import app_logger
from modules.qt._qt_qtwidgets import QT_ALIGN_CENTER, QtCore, QtWidgets, QtGui, qasync
from modules.pyqt.components import SECONDARY_BACKGROUND_COLOR, icons
from modules.pyqt.components.battery_indicator import SensorBatteryIndicator
from modules.sensor.ble.identity import format_ble_identity
from .pyqt_menu_button import MenuButton
from .pyqt_menu_widget import MenuWidget, ListWidget, ListItemWidget

STATUS_CONNECTED = "connected"
STATUS_CONNECTING = "connecting"
STATUS_DISCONNECTED = "disconnected"
STATUS_INACTIVE = "inactive"


class ConnectionStatusIndicator(QtWidgets.QWidget):
    COLORS = {
        STATUS_CONNECTED: QtGui.QColor("#15904E"),
        STATUS_CONNECTING: QtGui.QColor("#15904E"),
        STATUS_DISCONNECTED: QtGui.QColor("#C33D3D"),
        STATUS_INACTIVE: QtGui.QColor("#8D9791"),
    }
    TOOLTIPS = {
        STATUS_CONNECTED: "Connected",
        STATUS_CONNECTING: "Connecting",
        STATUS_DISCONNECTED: "Disconnected",
        STATUS_INACTIVE: "Not configured or inactive",
    }

    def __init__(self, status=None, parent=None):
        super().__init__(parent=parent)
        self.status = None
        self.angle = 0
        self.setFixedSize(22, 22)
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(120)
        self.timer.timeout.connect(self.rotate)
        self.setVisible(False)
        self.set_status(status)

    def set_status(self, status):
        if status == self.status:
            return
        if status not in self.COLORS:
            self.status = None
            self.setVisible(False)
            self.timer.stop()
            return

        self.status = status
        self.setToolTip(self.TOOLTIPS[status])
        self.setVisible(True)
        if status == STATUS_CONNECTING and self.isVisible():
            self.timer.start()
        else:
            self.timer.stop()
        self.update()

    def rotate(self):
        self.angle = (self.angle + 30) % 360
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self.status == STATUS_CONNECTING:
            self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    @staticmethod
    def _rounded_pen(color, width):
        pen = QtGui.QPen(color)
        pen.setWidthF(width)
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        return pen

    def paintEvent(self, event):
        if self.status is None:
            return

        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height())
        rect = QtCore.QRectF(2.5, 2.5, side - 5, side - 5)
        color = self.COLORS[self.status]

        if self.status == STATUS_CONNECTED:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(rect)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(self._rounded_pen(QtGui.QColor("#FFFFFF"), 2.0))
            path = QtGui.QPainterPath()
            path.moveTo(side * 0.30, side * 0.51)
            path.lineTo(side * 0.44, side * 0.65)
            path.lineTo(side * 0.70, side * 0.36)
            painter.drawPath(path)
        elif self.status == STATUS_CONNECTING:
            painter.translate(side / 2, side / 2)
            painter.rotate(self.angle)
            painter.translate(-side / 2, -side / 2)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(self._rounded_pen(color, 2.2))
            painter.drawArc(rect, 25 * 16, 125 * 16)
            painter.drawArc(rect, 205 * 16, 125 * 16)
            painter.drawLine(
                QtCore.QPointF(side * 0.69, side * 0.20),
                QtCore.QPointF(side * 0.77, side * 0.31),
            )
            painter.drawLine(
                QtCore.QPointF(side * 0.69, side * 0.20),
                QtCore.QPointF(side * 0.58, side * 0.22),
            )
            painter.drawLine(
                QtCore.QPointF(side * 0.31, side * 0.80),
                QtCore.QPointF(side * 0.23, side * 0.69),
            )
            painter.drawLine(
                QtCore.QPointF(side * 0.31, side * 0.80),
                QtCore.QPointF(side * 0.42, side * 0.78),
            )
        elif self.status == STATUS_DISCONNECTED:
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(rect)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(self._rounded_pen(QtGui.QColor("#FFFFFF"), 2.0))
            painter.drawLine(
                QtCore.QPointF(side * 0.34, side * 0.34),
                QtCore.QPointF(side * 0.66, side * 0.66),
            )
            painter.drawLine(
                QtCore.QPointF(side * 0.66, side * 0.34),
                QtCore.QPointF(side * 0.34, side * 0.66),
            )
        else:
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.setPen(self._rounded_pen(color, 1.8))
            painter.drawEllipse(rect)
            painter.drawLine(
                QtCore.QPointF(side * 0.34, side * 0.50),
                QtCore.QPointF(side * 0.66, side * 0.50),
            )


class FullWidthSeparatorListItemWidget(ListItemWidget):
    def get_title_style(self):
        return "padding-left: 14px;"

    def setup_ui(self):
        super().setup_ui()
        if self.has_detail_row:
            self.detail_row.setStyleSheet("")

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        pen = QtGui.QPen(QtGui.QColor("#AAAAAA"))
        pen.setWidthF(1.0)
        painter.setPen(pen)
        y = self.height() - 0.5
        painter.drawLine(QtCore.QPointF(0.5, y), QtCore.QPointF(self.width() - 0.5, y))


class SectionListItemWidget(QtWidgets.QWidget):
    BACKGROUND_COLOR = QtGui.QColor(SECONDARY_BACKGROUND_COLOR)

    def __init__(self, parent, title):
        super().__init__(parent=parent)
        self.setEnabled(False)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 0, 0)
        self.label = QtWidgets.QLabel(title)
        self.label.setStyleSheet(
            "color: black; background-color: transparent; letter-spacing: 1px;"
        )
        layout.addWidget(self.label)

    def set_selected(self, selected):
        pass

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), self.BACKGROUND_COLOR)
        super().paintEvent(event)

    def resizeEvent(self, event):
        q = self.label.font()
        q.setPixelSize(max(9, min(12, int(self.height() * 0.48))))
        self.label.setFont(q)
        super().resizeEvent(event)


class SensorActionListItemWidget(FullWidthSeparatorListItemWidget):
    def __init__(
        self,
        parent,
        title,
        action=None,
        button_type="submenu",
        value="",
        enabled=True,
    ):
        self.action = action
        self.button_type = button_type
        self.value = value
        self.toggle_status = False
        super().__init__(parent, title)
        self.onoff_button(enabled)

    def setup_ui(self):
        super().setup_ui()
        self.outer_layout.setStretch(0, 1)
        self.value_label = QtWidgets.QLabel(self.value)
        self.value_label.setContentsMargins(4, 0, 4, 0)
        self.value_label.setStyleSheet("color: #15904E;")
        self.outer_layout.addWidget(self.value_label)
        self.right_icon = None
        if self.button_type == "toggle":
            self.right_icon = icons.MenuToggleIcon(self)
        elif self.button_type == "submenu":
            self.right_icon = icons.MenuRightIcon(self)
        if self.right_icon is not None:
            self.outer_layout.addWidget(self.right_icon)
            self.right_icon.apply_trailing_margin(self.outer_layout)

    def setText(self, text):
        self.title = text
        self.title_label.setText(text)

    def text(self):
        return self.title_label.text()

    def set_value(self, value):
        self.value = value
        self.value_label.setText(value)

    def change_toggle(self, status):
        self.toggle_status = bool(status)
        if self.button_type == "toggle" and self.right_icon is not None:
            self.right_icon.toggle(self.toggle_status, self.selected or self.hasFocus())

    def onoff_button(self, status):
        self.setEnabled(bool(status))
        self.update_selection_style()

    def disable(self):
        self.onoff_button(False)

    def enable(self):
        self.onoff_button(True)

    def update_selection_style(self):
        active = self.selected or self.hasFocus()
        if active:
            style = "color: white;"
        elif not self.isEnabled():
            style = "color: #AAAAAA;"
        else:
            style = ""
        self.setStyleSheet(style)
        self.update()
        if self.right_icon is None:
            return
        if self.button_type == "toggle":
            self.right_icon.toggle(self.toggle_status, active)
        else:
            self.right_icon.hover(active)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.value_label.setFont(self.title_label.font())


class SensorPairingListItemWidget(SensorActionListItemWidget):
    def get_title_style(self):
        return (
            f"{super().get_title_style()} "
            "padding-top: 2%; border-bottom: 1px solid #AAAAAA;"
        )

    def setup_ui(self):
        super().setup_ui()
        self.protocol_icon = ProtocolIconLabel(parent=self)
        self.outer_layout.insertWidget(0, self.protocol_icon)
        self.status_indicator = ConnectionStatusIndicator(parent=self)
        self.outer_layout.insertWidget(
            self.outer_layout.indexOf(self.right_icon), self.status_indicator
        )
        self.set_pairing()

    def set_pairing(self, protocol=None, sensor_id="", sensor_name=""):
        paired = protocol is not None
        if paired and protocol in ("Bluetooth", "BLE"):
            self.setText(sensor_name or sensor_id)
            self.setToolTip(format_ble_identity(sensor_name, sensor_id))
        elif paired and protocol == "ANT+":
            self.setText(sensor_id)
            self.setToolTip(f"ANT+ {sensor_id}")
        else:
            self.setText("Pair Sensor")
            self.setToolTip("")
        self.set_value("")
        self.value_label.setVisible(False)
        self.right_icon.setVisible(not paired)
        self.protocol_icon.set_protocol(protocol)
        self.update_selection_style()

    def set_connection_status(self, status):
        self.status_indicator.set_status(status)

    def update_selection_style(self):
        super().update_selection_style()
        self.protocol_icon.set_reverse(self.selected or self.hasFocus())


class ProtocolIconLabel(QtWidgets.QLabel):
    ICON_SIZE = 24
    LABEL_WIDTH = 38

    def __init__(self, protocol=None, parent=None):
        super().__init__(parent=parent)
        self.protocol = None
        self.reverse = False
        self.setFixedSize(self.LABEL_WIDTH, self.ICON_SIZE)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setVisible(False)
        self.set_protocol(protocol)

    def set_protocol(self, protocol):
        if protocol == self.protocol:
            return
        self.protocol = protocol
        self.setVisible(protocol is not None)
        self.setToolTip(protocol or "")
        self.update_icon()

    def set_reverse(self, reverse):
        reverse = bool(reverse)
        if reverse == self.reverse:
            return
        self.reverse = reverse
        self.update_icon()

    def update_icon(self):
        self.setContentsMargins(0, 0, 0, 0)
        if self.protocol == "ANT+":
            icon_cls = (
                icons.AntPlusReverseIcon if self.reverse else icons.AntPlusStandardIcon
            )
            color = None
            if icons.ANT_PLUS_ICONS_AVAILABLE:
                # Asymmetric margins shift the wider artwork four pixels right.
                self.setContentsMargins(8, 0, 0, 0)
                self.setText("")
                self.setStyleSheet("")
            else:
                self.clear()
                self.setText("(ANT+)")
                color = "#FFFFFF" if self.reverse else "#000000"
                self.setStyleSheet(
                    f"color: {color}; font-size: 8px; font-weight: bold;"
                )
                return
        elif self.protocol in ("Bluetooth", "BLE"):
            self.setText("")
            self.setStyleSheet("")
            color = "#FFFFFF" if self.reverse else "#000000"
            icon_cls = icons.BluetoothIcon
        else:
            self.clear()
            self.setStyleSheet("")
            return
        self.setPixmap(icons.get_pixmap(icon_cls, self.ICON_SIZE, color))


class SensorMenuButton(MenuButton):
    def paintEvent(self, event):
        option = QtWidgets.QStyleOptionButton()
        self.initStyleOption(option)
        content = self.style().subElementRect(
            QtWidgets.QStyle.SubElement.SE_PushButtonContents, option, self
        )
        right = self.width()
        layout = self.layout()
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if widget is not None and widget.isVisible():
                right = min(right, widget.x() - layout.spacing())
        option.text = self.fontMetrics().elidedText(
            self.text(), QtCore.Qt.TextElideMode.ElideRight, max(0, right - content.x())
        )
        painter = QtWidgets.QStylePainter(self)
        painter.drawControl(QtWidgets.QStyle.ControlElement.CE_PushButton, option)
        painter.end()


class SensorMenuWidget(MenuWidget):
    BUTTON_CLASS = SensorMenuButton
    PAGE_ROLES = {
        "Heart Rate": "HR",
        "Speed": "SPD",
        "Cadence": "CDC",
        "Power": "PWR",
        "Light": "LGT",
        "Radar": "RDR",
        "Control": "CTRL",
        "Temperature": "TEMP",
    }
    PAGES = (*PAGE_ROLES, "Internal Sensors")

    def setup_menu(self):
        self.add_buttons(
            tuple(
                (
                    page,
                    "submenu",
                    lambda _checked=False, page=page: self.change_page(
                        page, preprocess=True
                    ),
                )
                for page in self.PAGES
            )
        )
        self.status_indicators = {}
        self.battery_indicators = {}
        for page, role in self.PAGE_ROLES.items():
            indicator = ConnectionStatusIndicator(
                self.get_role_connection_status(role),
                parent=self.buttons[page],
            )
            button_layout = self.buttons[page].layout()
            button_layout.insertStretch(0, 1)
            button_layout.insertWidget(1, indicator)
            self.status_indicators[page] = indicator
            battery = SensorBatteryIndicator(self.buttons[page])
            button_layout.insertWidget(1, battery)
            self.battery_indicators[page] = battery

        self.update_connection_statuses()

        self.status_timer = QtCore.QTimer(parent=self)
        self.status_timer.setInterval(500)
        self.status_timer.timeout.connect(self.update_connection_statuses)

    def preprocess(self):
        self.update_connection_statuses()
        self.status_timer.start()

    def on_back_menu(self):
        self.status_timer.stop()

    def get_role_connection_status(self, role):
        if self.config.sensor_uses(role, self.config.SENSOR_PROTOCOL_BLE):
            return self.sensor_ble.get_sensor_connection_status(role)
        return self.sensor_ant.get_sensor_connection_status(role)

    def update_connection_statuses(self):
        for page, role in self.PAGE_ROLES.items():
            self.status_indicators[page].set_status(
                self.get_role_connection_status(role)
            )
            paired = self.config.is_sensor_configured(role)
            values = {}
            if paired:
                if self.config.sensor_uses(role, self.config.SENSOR_PROTOCOL_BLE):
                    values = self.sensor_ble.values.get(role, {})
                else:
                    values = self.sensor_ant.values.get(
                        self.config.get_ant_id_type(role), {}
                    )
            self.battery_indicators[page].set_reading(
                paired,
                values.get("battery_percentage"),
                values.get("battery_status"),
            )


class InternalSensorMenuWidget(MenuWidget):
    MAG_CALIBRATION_BUTTON = "Mag Calibration"
    TILT_CALIBRATION_BUTTON = "Tilt Calibration"
    GYRO_CALIBRATION_BUTTON = "Gyro Calibration"
    AXIS_DIAGNOSTICS_BUTTON = "Axis Diagnostics"

    def setup_menu(self):
        gps_action = (
            self.gps_menu if "GPS" in self.config.gui.gui_config.G_GUI_INDEX else None
        )
        values_page = SensorValuesWidget.PAGE_NAME
        button_conf = (
            # Name(page_name), button_attribute, connected functions, layout
            ("GPS", "submenu", gps_action),
            ("Adjust Altitude", "submenu", self.adjust_altitude),
            (self.MAG_CALIBRATION_BUTTON, "dialog", self.calib_mag),
            (
                self.TILT_CALIBRATION_BUTTON,
                "dialog",
                self.calib_pitch_roll,
            ),
            (self.GYRO_CALIBRATION_BUTTON, "dialog", self.calib_gyro),
            (values_page, "submenu", lambda: self.change_page(values_page)),
            (
                self.AXIS_DIAGNOSTICS_BUTTON,
                "dialog",
                lambda: self.config.gui.axis_diagnostics(),
            ),
        )
        self.add_buttons(button_conf)
        self.update_button_status()

    def preprocess(self):
        self.update_button_status()

    def gps_menu(self):
        self.change_page("GPS", preprocess=True)

    def adjust_altitude(self):
        self.change_page("Adjust Altitude")

    def calib_mag(self):
        self.config.gui.calib_mag()
        self.update_button_status()

    def calib_pitch_roll(self):
        self.config.gui.calib_pitch_roll()
        self.update_button_status()

    def calib_gyro(self):
        self.config.gui.calib_gyro()
        self.update_button_status()

    def update_button_status(self):
        sensor_i2c = self.sensor_i2c
        self.buttons[self.MAG_CALIBRATION_BUTTON].onoff_button(
            sensor_i2c.can_calibrate_mag
        )
        self.buttons[self.TILT_CALIBRATION_BUTTON].onoff_button(
            sensor_i2c.can_calibrate_pitch_roll
        )
        gyro_button = self.buttons[self.GYRO_CALIBRATION_BUTTON]
        gyro_button.onoff_button(sensor_i2c.can_calibrate_gyro)


class SensorValuesWidget(MenuWidget):
    PAGE_NAME = "Sensor Values"
    ROWS = {
        "acc": "Acc (g)",
        "gyro": "Gyro (rad/s)",
        "mag": "Mag (µT)",
        "acc_gyro_axes": "Acc/Gyro axes",
        "mag_axes": "Mag axes",
    }

    def setup_menu(self):
        # The text scales to the display, so it must not set the stack's minimum size.
        ignored = QtWidgets.QSizePolicy.Policy.Ignored
        self.setSizePolicy(ignored, ignored)
        self.make_menu_layout(QtWidgets.QGridLayout)
        self.menu_layout.setContentsMargins(5, 2, 5, 2)
        self.menu_layout.setVerticalSpacing(2)
        self.top_bar_layout.setContentsMargins(5, 2, 5, 2)
        font = self.menu.font()
        font.setPixelSize(9)
        self.menu.setFont(font)
        self.labels = {}
        for col, text in enumerate(("Latest", "X Forward", "Y Left", "Z Up")):
            self._add_label(text, 0, col)
            if col:
                self.menu_layout.setColumnStretch(col, 1)
        for row, (key, title) in enumerate(self.ROWS.items(), 1):
            name = self._add_label(title, row, 0)
            columns = [self._add_label("—", row, col) for col in (1, 2, 3)]
            self.labels[key] = (name, columns)
        self.hint = QtWidgets.QLabel()
        self.hint.setAlignment(QT_ALIGN_CENTER)
        self.menu_layout.addWidget(self.hint, len(self.ROWS) + 1, 0, 1, 4)
        self.menu_layout.setRowStretch(len(self.ROWS) + 2, 1)
        self.focus_widget = self.back_button
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.refresh)

    def _add_label(self, text, row, col):
        label = QtWidgets.QLabel(text)
        if col:
            label.setAlignment(QT_ALIGN_CENTER)
        self.menu_layout.addWidget(label, row, col)
        return label

    def refresh(self):
        diagnostics = self.sensor_i2c.axis_diagnostics()
        mirrored = False
        for key, (label, columns) in self.labels.items():
            data = diagnostics[key]
            if key.endswith("_axes"):
                values, valid = data
                label.setText(self.ROWS[key] if valid else self.ROWS[key] + " (!)")
                mirrored |= not valid
            else:
                values = (
                    ("—", "—", "—")
                    if data is None
                    else tuple(
                        f"{value:+.2f}" if isfinite(value) else "—" for value in data
                    )
                )
            for column, value in zip(columns, values, strict=True):
                column.setText(value)
        self.hint.setText(
            "(!) Axis transform is not a rotation"
            if mirrored
            else "Flat: Acc Z ≈ +1 g    Right turn: Gyro Z < 0"
        )

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        button_height = min(self.icon_y, max(1, self.top_bar.height() - 4))
        self.back_button.setFixedHeight(button_height)
        self.right_button_container.setFixedHeight(button_height)
        pixels = max(9, min(self.width() // 29, self.height() // 10))
        for index in range(self.menu_layout.count()):
            label = self.menu_layout.itemAt(index).widget()
            font = label.font()
            font.setPixelSize(pixels)
            label.setFont(font)


class SensorConnectionMenuWidget(ListWidget):
    SENSOR_BUTTON = "Sensor"
    REMOVE_SENSOR_BUTTON = "Remove Sensor"
    SENSOR_ROLE = None

    def setup_menu(self):
        super().setup_menu()
        self.list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.status_timer = QtCore.QTimer(parent=self)
        self.status_timer.setInterval(500)
        self.status_timer.timeout.connect(self.update_connection_status)
        self.refresh_sensor_state()

    def update_list(self):
        self.add_section("SENSOR")
        self.sensor_item = SensorPairingListItemWidget(
            self,
            "Pair Sensor",
            action=self.open_sensor_pairing,
            button_type="submenu",
        )
        self.buttons[self.SENSOR_BUTTON] = self.sensor_item
        self.sensor_list_item = self.add_connection_row(self.sensor_item)

        self.remove_sensor_item = SensorActionListItemWidget(
            self,
            self.REMOVE_SENSOR_BUTTON,
            action=self.confirm_remove_sensor,
            button_type=None,
            enabled=False,
        )
        self.buttons[self.REMOVE_SENSOR_BUTTON] = self.remove_sensor_item
        self.add_connection_row(self.remove_sensor_item)

        extra_items = list(self.extra_button_conf())
        if extra_items:
            self.add_section("SETTINGS")
        for name, button_type, func, *rest in extra_items:
            item = SensorActionListItemWidget(
                self,
                name,
                action=func,
                button_type=button_type,
                enabled=func is not None,
            )
            self.buttons[name] = item
            self.add_connection_row(item)

    def add_section(self, title):
        list_item = QtWidgets.QListWidgetItem(self.list)
        list_item.setData(QtCore.Qt.ItemDataRole.UserRole, "section")
        list_item.setFlags(QtCore.Qt.ItemFlag.NoItemFlags)
        widget = SectionListItemWidget(self, title)
        self.list.setItemWidget(list_item, widget)

    def add_connection_row(self, widget):
        list_item = QtWidgets.QListWidgetItem(self.list)
        list_item.setData(QtCore.Qt.ItemDataRole.UserRole, "row")
        self.list.setItemWidget(list_item, widget)
        widget.enter_signal.connect(self.button_func)
        return list_item

    def extra_button_conf(self):
        return []

    def preprocess_extra(self):
        self.refresh_sensor_state()
        self.status_timer.start()
        if self.config.uses_keyboard_navigation:
            self.focus_sensor_item()

    def focus_sensor_item(self):
        self.list.setCurrentItem(self.sensor_list_item)
        self.focus_widget = self.sensor_item
        self.sensor_item.setFocus()

    def on_back_menu(self):
        self.status_timer.stop()

    @qasync.asyncSlot()
    async def button_func(self):
        item = self.selected_item
        if not isinstance(item, SensorActionListItemWidget):
            self.selected_item = None
            self.list.clearSelection()
            return
        if not item.isEnabled():
            return
        result = item.action()
        if inspect.isawaitable(result):
            await result

    def open_sensor_pairing(self):
        if self.config.G_BLE_SENSOR_TYPES[self.SENSOR_ROLE]:
            self.change_page(
                "Pair Sensor Protocol",
                preprocess=True,
                sensor_role=self.SENSOR_ROLE,
            )
            return
        self.open_ant_sensor_pairing()

    def open_ant_sensor_pairing(self):
        if self.sensor_ant.scanner.isUse:
            return
        if not self.sensor_ant.is_transport_available():
            return
        self.change_page(
            "Pair ANT+ Sensor",
            preprocess=True,
            reset=True,
            list_type=self.SENSOR_ROLE,
        )

    def confirm_remove_sensor(self):
        if not self.config.is_sensor_configured(self.SENSOR_ROLE):
            return
        self.config.gui.show_dialog(
            self.remove_sensor,
            "Remove paired sensor?",
        )

    def remove_sensor(self):
        protocol = self.config.G_SENSORS[self.SENSOR_ROLE]["PROTOCOL"]
        write_config = True
        if protocol == self.config.SENSOR_PROTOCOL_ANT:
            if not self.sensor_ant.remove_ant_sensor(self.SENSOR_ROLE):
                return
        elif protocol == self.config.SENSOR_PROTOCOL_BLE:
            self.sensor_ble.remove_ble_sensor(self.SENSOR_ROLE)
            write_config = False
        else:
            return
        if write_config:
            self.config.setting.write_config()
        self.refresh_sensor_state()
        self.list.clearSelection()
        self.selected_item = None
        if self.config.uses_keyboard_navigation:
            self.focus_sensor_item()

    def refresh_sensor_state(self):
        sensor = self.config.G_SENSORS[self.SENSOR_ROLE]
        protocol = sensor["PROTOCOL"]
        paired = self.config.is_sensor_configured(self.SENSOR_ROLE)
        if protocol == self.config.SENSOR_PROTOCOL_ANT:
            sensor_id = f"{sensor['ID']:05d}" if paired else ""
        elif protocol == self.config.SENSOR_PROTOCOL_BLE:
            sensor_id = sensor["ID"] if paired else ""
        else:
            sensor_id = ""
        self.sensor_item.set_pairing(
            protocol=protocol if paired else None,
            sensor_id=sensor_id,
            sensor_name=sensor["NAME"],
        )
        self.sensor_item.onoff_button(self.can_pair_sensor())
        self.remove_sensor_item.onoff_button(paired)
        self.update_connection_status()

    def can_pair_sensor(self):
        ant_pairing_available = (
            self.sensor_ant.is_transport_available()
            and not self.sensor_ant.scanner.isUse
        )
        ble_pairing_available = self.sensor_ble.can_scan_sensor(self.SENSOR_ROLE)
        return ant_pairing_available or ble_pairing_available

    def update_connection_status(self):
        if not self.config.is_sensor_configured(self.SENSOR_ROLE):
            status = None
        elif self.config.sensor_uses(self.SENSOR_ROLE, self.config.SENSOR_PROTOCOL_ANT):
            status = self.sensor_ant.get_sensor_connection_status(self.SENSOR_ROLE)
        else:
            status = self.sensor_ble.get_sensor_connection_status(self.SENSOR_ROLE)
        self.sensor_item.set_connection_status(status)

    def resizeEvent(self, event):
        ListWidget.resizeEvent(self, event)
        row_height = self.size_hint.height()
        section_height = max(20, min(26, row_height // 2))
        for index in range(self.list.count()):
            list_item = self.list.item(index)
            if list_item.data(QtCore.Qt.ItemDataRole.UserRole) == "section":
                height = section_height
            else:
                height = row_height
            list_item.setSizeHint(QtCore.QSize(self.top_bar.width(), height))


class HeartRateMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "HR"


class CadenceMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "CDC"


class PowerMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "PWR"


class TemperatureMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "TEMP"


class RadarMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "RDR"


class SpeedMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "SPD"
    AUTO_WHEEL_SIZE_BUTTON = "Auto Wheel Size"

    def extra_button_conf(self):
        return [
            ("Wheel Size", "submenu", self.adjust_wheel_circumference),
            (
                self.AUTO_WHEEL_SIZE_BUTTON,
                "toggle",
                self.onoff_auto_wheel_circumference,
            ),
            ("Auto Stop", "toggle", lambda: self.onoff_auto_stop(True)),
            ("Auto Stop Cutoff", "submenu", self.adjust_autostop_cutoff),
            ("Gross Ave Speed", "submenu", self.adjust_gross_average_speed),
        ]

    def preprocess(self):
        super().preprocess()
        self.onoff_auto_stop(False)

    def refresh_sensor_state(self):
        super().refresh_sensor_state()
        self.onoff_auto_wheel_circumference(False)
        self.buttons[self.AUTO_WHEEL_SIZE_BUTTON].onoff_button(
            self.config.is_sensor_configured(self.SENSOR_ROLE)
        )
        self.onoff_auto_stop(False)

    def adjust_wheel_circumference(self):
        self.change_page("Wheel Size", preprocess=True)

    def adjust_autostop_cutoff(self):
        self.change_page("Auto Stop Cutoff", preprocess=True)

    def adjust_gross_average_speed(self):
        self.change_page("Gross Ave Speed", preprocess=True)

    def onoff_auto_wheel_circumference(self, change=True):
        if change:
            pre_status = self.config.G_WHEEL_CIRCUMFERENCE_AUTO
            self.config.G_WHEEL_CIRCUMFERENCE_AUTO = not pre_status
            app_logger.info(
                "Auto Wheel Size changed from %s to %s",
                self.onoff_status_text(pre_status),
                self.onoff_status_text(self.config.G_WHEEL_CIRCUMFERENCE_AUTO),
            )
            self.config.setting.write_config()
        self.buttons[self.AUTO_WHEEL_SIZE_BUTTON].change_toggle(
            self.config.G_WHEEL_CIRCUMFERENCE_AUTO
        )

    def onoff_auto_stop(self, change=True):
        if change:
            pre_status = self.config.G_AUTOSTOP_STATUS
            self.config.G_AUTOSTOP_STATUS = not pre_status
            app_logger.info(
                "Auto Stop changed from "
                f"{self.onoff_status_text(pre_status)} to "
                f"{self.onoff_status_text(self.config.G_AUTOSTOP_STATUS)}"
            )
            self.config.logger.sync_stopwatch_status_to_manual()
            self.config.setting.write_config()
        self.buttons["Auto Stop"].change_toggle(self.config.G_AUTOSTOP_STATUS)
        self.buttons["Auto Stop Cutoff"].onoff_button(self.config.G_AUTOSTOP_STATUS)

    @staticmethod
    def onoff_status_text(status):
        return "ON" if status else "OFF"


class LightMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "LGT"
    AUTO_CONTROL_BUTTON = "Auto Control"

    def extra_button_conf(self):
        return [
            (
                self.AUTO_CONTROL_BUTTON,
                "toggle",
                lambda: self.onoff_auto_control(True),
            )
        ]

    def onoff_auto_control(self, change=True):
        if change:
            enabled = not self.config.G_AUTO_LIGHT
            self.config.G_AUTO_LIGHT = enabled
            self.sensor.set_auto_light_enabled(enabled)
            self.config.setting.write_config()
        self.buttons[self.AUTO_CONTROL_BUTTON].change_toggle(self.config.G_AUTO_LIGHT)

    def refresh_sensor_state(self):
        super().refresh_sensor_state()
        self.onoff_auto_control(False)

    def update_connection_status(self):
        super().update_connection_status()
        self.buttons[self.AUTO_CONTROL_BUTTON].onoff_button(
            self.sensor.is_light_available()
        )


class SensorProtocolMenuWidget(MenuWidget):
    ANT_BUTTON = "ANT+"
    BLE_BUTTON = "Bluetooth"

    def __init__(self, parent, page_name, config):
        self.sensor_role = None
        super().__init__(parent, page_name, config)

    def setup_menu(self):
        self.add_buttons(
            (
                (self.ANT_BUTTON, "submenu", self.open_ant_pairing),
                (self.BLE_BUTTON, "submenu", self.open_ble_pairing),
            )
        )

    def preprocess(self, sensor_role=None):
        self.sensor_role = sensor_role
        self.refresh_sensor_state()

    def refresh_sensor_state(self):
        sensor_role = self.sensor_role
        self.buttons[self.ANT_BUTTON].setEnabled(
            bool(
                sensor_role
                and self.sensor_ant.is_transport_available()
                and not self.sensor_ant.scanner.isUse
            )
        )
        self.buttons[self.BLE_BUTTON].setEnabled(
            bool(sensor_role and self.sensor_ble.can_scan_sensor(sensor_role))
        )
        if self.config.uses_keyboard_navigation:
            for name in (self.ANT_BUTTON, self.BLE_BUTTON):
                button = self.buttons[name]
                if button.isEnabled():
                    self.focus_widget = button
                    break

    def open_ant_pairing(self):
        self._open_pairing(self.ANT_BUTTON, "Pair ANT+ Sensor")

    def open_ble_pairing(self):
        self._open_pairing(self.BLE_BUTTON, "Pair BLE Sensor")

    def _open_pairing(self, button, page):
        if self.sensor_role is None or not self.buttons[button].isEnabled():
            return
        self.change_page(
            page,
            preprocess=True,
            reset=True,
            list_type=self.sensor_role,
            paired_return_page=self.back_index_key,
        )


class SensorPairingListWidget(ListWidget):
    def __init__(self, parent, page_name, config):
        self.paired_return_page = None
        super().__init__(parent, page_name, config)

    def preprocess(self, **kwargs):
        self.paired_return_page = kwargs.pop("paired_return_page", None)
        super().preprocess(**kwargs)

    def on_back_menu(self):
        index = self.config.gui.gui_config.G_GUI_INDEX[self.back_index_key]
        self.parentWidget().widget(index).refresh_sensor_state()


class ANTListWidget(SensorPairingListWidget):
    def __init__(self, parent, page_name, config):
        self.ant_sensor_types = {}
        super().__init__(parent, page_name, config)

    def setup_menu(self):
        super().setup_menu()
        self.list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.search_indicator = ConnectionStatusIndicator(parent=self)
        self.right_button_layout.addWidget(self.search_indicator)
        self.timer = QtCore.QTimer(parent=self)
        self.timer.timeout.connect(self.update_display)

    async def button_func_extra(self):
        if self.selected_item is None:
            return
        if not self.sensor_ant.is_transport_available():
            return

        app_logger.info(f"connect {self.list_type}: {self.selected_item.id}")

        ant_id = int(self.selected_item.id)
        previous_sensor = self.config.G_SENSORS[self.list_type].copy()
        connected = self.sensor_ant.connect_ant_sensor(
            self.list_type,  # sensor type
            ant_id,  # ID
            self.ant_sensor_types[ant_id][0],  # id_type
            self.ant_sensor_types[ant_id][1],  # connection status
        )
        if not connected or not self.sensor_ant.is_transport_available():
            self.config.G_SENSORS[self.list_type].update(previous_sensor)
            self.stop_search()
            if self.sensor_ant.is_transport_available():
                self.config.gui.show_dialog_ok_only(
                    None, "ANT+ sensor connection failed."
                )
            return
        if previous_sensor["PROTOCOL"] == self.config.SENSOR_PROTOCOL_BLE:
            self.sensor_ble.remove_ble_sensor(self.list_type)
        self.sensor_ble.connect_cycling_sensors()
        self.config.setting.write_config()
        if self.paired_return_page is not None:
            self.back_index_key = self.paired_return_page

    def on_back_menu(self):
        self.stop_search()
        super().on_back_menu()

    def stop_search(self):
        self.timer.stop()
        self.search_indicator.set_status(None)
        self.selected_item = None
        self.ant_sensor_types.clear()
        self.list.clear()
        self.sensor_ant.searcher.stop_search(
            transport_available=self.sensor_ant.is_transport_available()
        )

    def preprocess_extra(self):
        self.search_indicator.set_status(None)
        if not self.sensor_ant.is_transport_available():
            self.stop_search()
            return
        self.ant_sensor_types.clear()
        if (
            self.sensor_ant.searcher.search(self.list_type)
            and self.sensor_ant.is_transport_available()
        ):
            self.search_indicator.set_status(STATUS_CONNECTING)
            self.timer.start(self.config.G_DRAW_INTERVAL)
        else:
            self.stop_search()
            if self.sensor_ant.is_transport_available():
                self.config.gui.show_dialog_ok_only(None, "ANT+ search failed.")

    def update_display(self):
        if (
            not self.sensor_ant.is_transport_available()
            or not self.sensor_ant.searcher.searchState
        ):
            self.stop_search()
            return
        detected_sensors = self.sensor_ant.searcher.getSearchList()

        for ant_id, (ant_type, connected) in detected_sensors.items():
            self.add_detected_sensor(ant_id, ant_type, connected)

    def add_detected_sensor(self, ant_id, ant_type, connected, detail=None):
        if ant_id in self.ant_sensor_types:
            return
        ant_id_str = f"{ant_id:05d}"
        self.ant_sensor_types[ant_id] = (ant_type, connected)
        ant_item = ANTListItemWidget(
            self, ant_id_str, STATUS_CONNECTED if connected else None, detail=detail
        )
        self.add_list_item(ant_item)
        app_logger.debug(f"Adding ANT+ sensor: {self.list_type} {ant_id_str}")


class ANTListItemWidget(FullWidthSeparatorListItemWidget):
    id = None

    def __init__(self, parent, ant_id, status=None, detail=None):
        self.id = ant_id
        self.connection_status = status
        super().__init__(parent, ant_id, detail=detail)

    def setup_ui(self):
        super().setup_ui()
        self.outer_layout.setStretch(0, 1)
        self.status_indicator = ConnectionStatusIndicator(
            self.connection_status, parent=self
        )
        self.outer_layout.addWidget(self.status_indicator)
        self.right_icon = icons.MenuRightIcon(self)
        self.outer_layout.addWidget(self.right_icon)
        self.right_icon.apply_trailing_margin(self.outer_layout)
        self.enter_signal.connect(self.parentWidget().button_func)

    def update_selection_style(self):
        super().update_selection_style()
        self.right_icon.hover(self.selected or self.hasFocus())


class BLEListWidget(SensorPairingListWidget):
    SCAN_TIMEOUT = 10.0

    def __init__(self, parent, page_name, config):
        self.candidates = {}
        self.scan_task = None
        self.scan_generation = 0
        super().__init__(parent, page_name, config)

    def setup_menu(self):
        super().setup_menu()
        self.list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.search_indicator = ConnectionStatusIndicator(parent=self)
        self.right_button_layout.addWidget(self.search_indicator)

    def preprocess_extra(self):
        self.cancel_scan()
        self.candidates.clear()
        for candidate in self.sensor_ble.known_sensor_candidates(self.list_type):
            self.add_candidate(candidate)
        self.scan_generation += 1
        generation = self.scan_generation
        self.search_indicator.set_status(STATUS_CONNECTING)
        self.scan_task = asyncio.create_task(self.scan(generation))

    async def scan(self, generation):
        try:
            candidates = await self.sensor_ble.discover_sensors(
                self.list_type, timeout=self.SCAN_TIMEOUT
            )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            app_logger.warning(f"BLE sensor scan failed: {exc}")
            candidates = []

        if generation != self.scan_generation:
            return
        self.search_indicator.set_status(None)
        if not candidates and not self.candidates:
            item = FullWidthSeparatorListItemWidget(self, "No sensors found")
            item.setEnabled(False)
            self.add_list_item(item)
            return

        for candidate in candidates:
            self.add_candidate(candidate)

        if self.config.uses_keyboard_navigation and self.list.count():
            self.list.setCurrentRow(0)
            item = self.list.itemWidget(self.list.item(0))
            if item is not None:
                item.setFocus()

    async def button_func_extra(self):
        if self.selected_item is None:
            return
        self.scan_generation += 1
        self.cancel_scan()
        self.search_indicator.set_status(None)
        candidate = self.selected_item.candidate
        profiles = candidate.profiles
        profile = profiles[0] if len(profiles) == 1 else None
        if self.config.sensor_uses(self.list_type, self.config.SENSOR_PROTOCOL_ANT):
            self.sensor_ant.remove_ant_sensor(self.list_type)
        self.sensor_ble.set_ble_sensor(
            self.list_type,
            candidate.identifier,
            candidate.name or "",
            profile,
        )
        if self.paired_return_page is not None:
            self.back_index_key = self.paired_return_page

    def add_candidate(self, candidate):
        if candidate.identifier in self.candidates:
            return
        self.candidates[candidate.identifier] = candidate
        item = BLEListItemWidget(self, candidate)
        self.add_list_item(item)
        app_logger.debug(
            f"Adding BLE sensor: {candidate.identifier} {candidate.name or ''}"
        )

    def cancel_scan(self):
        if self.scan_task is not None and not self.scan_task.done():
            self.scan_task.cancel()
        self.scan_task = None

    def on_back_menu(self):
        self.scan_generation += 1
        self.cancel_scan()
        self.search_indicator.set_status(None)
        super().on_back_menu()


class BLEListItemWidget(FullWidthSeparatorListItemWidget):
    def __init__(self, parent, candidate):
        self.candidate = candidate
        rssi = "" if candidate.rssi is None else f"  {candidate.rssi} dBm"
        detail = f"{candidate.identifier}{rssi}"
        super().__init__(parent, candidate.name or "Unnamed sensor", detail=detail)

    def setup_ui(self):
        super().setup_ui()
        self.outer_layout.setStretch(0, 1)
        self.right_icon = icons.MenuRightIcon(self)
        self.outer_layout.addWidget(self.right_icon)
        self.right_icon.apply_trailing_margin(self.outer_layout)
        self.enter_signal.connect(self.parentWidget().button_func)

    def update_selection_style(self):
        super().update_selection_style()
        self.right_icon.hover(self.selected or self.hasFocus())


class ControlMenuWidget(SensorConnectionMenuWidget):
    SENSOR_ROLE = "CTRL"
