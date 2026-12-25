import asyncio
import logging
from functools import partial

from modules.app_logger import app_logger
from modules.board_config import BridgeType
from modules.qt._qt_qtwidgets import (
    QT_TEXTEDIT_NOWRAP,
    QT_SCROLLBAR_ALWAYSOFF,
    QtWidgets,
    QtCore,
    qasync,
)
from modules.helper.network.wifi_manager import get_wifi_bt_status
from modules.utils.network import detect_network
from .pyqt_menu_widget import MenuWidget, ListWidget


def _power_buttons(config, confirm):
    actions = []
    if config.board_preset.bridge == BridgeType.ANDROID:
        actions.append(("Quit", config.gui.quit_application))
        power_actions = config.android_power_actions
        if "poweroff" in power_actions:
            actions.append(("Power Off", config.gui.power_off))
        if "reboot" in power_actions:
            actions.append(("Reboot", config.gui.reboot))
    else:
        if config.can_quit_to_launcher():
            actions.append(("Quit", config.gui.quit_to_launcher))
        actions.append(("Power Off", config.gui.power_off))
    return [
        (name, "dialog", partial(confirm, name, action)) for name, action in actions
    ]


class SystemMenuWidget(MenuWidget):
    DISPLAY_BUTTON = "Display"

    def setup_menu(self):
        button_conf = [
            # Name(page_name), button_attribute, connected functions, layout
            ("Network", "submenu", self.network),
            (self.DISPLAY_BUTTON, "submenu", self.display_settings),
            ("Language", None, None),
            (
                "Update",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    self.config.update_application, "Update"
                ),
            ),
            ("Debug", "submenu", self.debug),
        ]
        button_conf.extend(_power_buttons(self.config, self.confirm_power_action))
        self.add_buttons(button_conf)

    def network(self):
        self.change_page("Network", preprocess=True)

    def display_settings(self):
        self.change_page("Display")

    def debug(self):
        self.change_page("Debug", preprocess=True)

    def confirm_power_action(self, name, action):
        self.config.gui.show_dialog(action, f"{name}?")


class QuickActionsMenuWidget(MenuWidget):
    TOUCH_BUTTON = "Touch"
    return_index = 1

    def setup_menu(self):
        buttons = _power_buttons(self.config, self.confirm_power_action)
        if self.config.display.has_touch:
            buttons.append((self.TOUCH_BUTTON, None, self.toggle_touch))
        self.add_buttons(buttons)

    def preprocess(self):
        if self.config.display.has_touch:
            state = "Off" if self.config.gui.touch_enabled else "On"
            self.buttons[self.TOUCH_BUTTON].setText(f"Touch {state}")

    def back(self):
        self.config.gui.change_menu_page(self.return_index)

    def confirm_power_action(self, name, action):
        self.back()
        self.config.gui.show_dialog(action, f"{name}?")

    def toggle_touch(self):
        gui = self.config.gui
        gui.set_touch_enabled(not gui.touch_enabled)
        self.back()


class DisplayMenuWidget(MenuWidget):
    AUTO_BRIGHTNESS_BUTTON = "Auto Brightness"
    BRIGHTNESS_BUTTON = "Brightness"
    DITHERING_BUTTON = "Dithering (MIP)"

    def setup_menu(self):
        button_conf = (
            (
                self.AUTO_BRIGHTNESS_BUTTON,
                "toggle",
                self.onoff_auto_brightness,
            ),
            (self.BRIGHTNESS_BUTTON, "submenu", self.brightness),
            (self.DITHERING_BUTTON, "submenu", self.dithering),
            ("Font", "submenu", self.font_settings),
        )
        self.add_buttons(button_conf)
        self.update_button_status()

    def showEvent(self, event):
        self.update_button_status()
        super().showEvent(event)

    def onoff_auto_brightness(self):
        display = self.config.display
        display.set_auto_backlight(not display.use_auto_backlight)
        self.update_button_status()
        self.config.setting.write_config()

    def brightness(self):
        self.change_page("Brightness", preprocess=True)

    def font_settings(self):
        self.change_page("Font", preprocess=True, reset=True)

    @qasync.asyncSlot()
    async def dithering(self):
        await self.config.display.refresh_dithering()
        self.update_button_status()
        if self.config.display.dithering_modes:
            self.change_page(self.DITHERING_BUTTON, preprocess=True, reset=True)

    def update_button_status(self):
        display = self.config.display
        has_brightness = display.has_backlight and bool(display.brightness_table)
        light_sensors = self.sensor_i2c.available_sensors["LIGHT"]
        self.buttons[self.AUTO_BRIGHTNESS_BUTTON].onoff_button(
            display.allow_auto_backlight
            and (display.use_auto_backlight or any(light_sensors.values()))
        )
        self.buttons[self.AUTO_BRIGHTNESS_BUTTON].change_toggle(
            display.use_auto_backlight
        )
        self.buttons[self.BRIGHTNESS_BUTTON].onoff_button(
            has_brightness and not display.use_auto_backlight
        )
        self.buttons[self.DITHERING_BUTTON].onoff_button(bool(display.dithering_modes))


class DitheringListWidget(ListWidget):
    def __init__(self, parent, page_name, config):
        self.settings = {}
        self._changing = False
        super().__init__(parent, page_name, config)

    def preprocess_extra(self):
        self.settings = self.config.display.dithering_modes
        self.update_list()
        super().preprocess_extra()

    def get_default_value(self):
        return self.setting_label(self.config.display.dithering_mode)

    @qasync.asyncSlot()
    async def button_func(self):
        if self._changing or self.selected_item is None:
            return
        self._changing = True
        self.list.setEnabled(False)
        self.back_button.setEnabled(False)
        try:
            mode = self.settings[self.selected_item.title]
            if await self.config.display.set_dithering(mode):
                await asyncio.to_thread(self.config.setting.write_config)
                self.back()
            else:
                self.config.gui.show_popup("Dithering change failed")
        finally:
            self.list.setEnabled(True)
            self.back_button.setEnabled(True)
            self._changing = False


class BrightnessListWidget(ListWidget):
    def __init__(self, parent, page_name, config):
        self._preview_brightness = None
        self.settings = {
            self._brightness_label(value): value
            for value in config.display.brightness_table
        }
        super().__init__(parent, page_name, config)

    @staticmethod
    def _brightness_label(value):
        return "Off (0%)" if value == 0 else f"{value}%"

    def get_default_value(self):
        return self._brightness_label(self.config.display.manual_brightness)

    def preprocess_extra(self):
        self._preview_brightness = None
        super().preprocess_extra()

    def eventFilter(self, watched, event):
        if event.type() == QtCore.QEvent.Type.FocusIn:
            self._apply_brightness(watched)
        return super().eventFilter(watched, event)

    def changed_item(self):
        super().changed_item()
        self._apply_brightness(self.selected_item)

    def _apply_brightness(self, item):
        if item is None:
            return
        brightness = self.settings[item.title]
        if brightness == self._preview_brightness:
            return
        if self.config.display.set_manual_brightness(brightness):
            self._preview_brightness = brightness

    async def button_func_extra(self):
        self._apply_brightness(self.selected_item)

    def on_back_menu(self):
        if self._preview_brightness is not None:
            # Keep focus navigation responsive and persist the final level once.
            self.config.setting.write_config()
            self._preview_brightness = None


class NetworkMenuWidget(MenuWidget):
    def setup_menu(self):
        wifi_bt_button_func_wifi = None
        wifi_bt_button_func_bt = None
        auto_wifi_off_func = None

        if self.config.G_IS_RASPI:
            wifi_bt_button_func_wifi = lambda: self.onoff_wifi_bt(True, "Wifi")
            wifi_bt_button_func_bt = lambda: self.onoff_wifi_bt(True, "Bluetooth")
            auto_wifi_off_func = lambda: self.onoff_auto_wifi_off(True)

        button_conf = (
            # Name(page_name), button_attribute, connected functions, layout
            ("Wifi", "toggle", wifi_bt_button_func_wifi),
            (
                "connect Wifi via WPS",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    self.wifi_connect_with_wps, "Connect to Wifi with WPS?"
                ),
            ),
            ("Auto Wifi Off", "toggle", auto_wifi_off_func),
            ("Bluetooth", "toggle", wifi_bt_button_func_bt),
            ("BT Pairing", "submenu", self.bt_pairing),
            ("BT Paired Devices", "submenu", self.bt_paired_devices),
            ("BT Tethering", "submenu", self.bt_tething),
            (
                "Reset Bluetooth",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    self.config.network.reset_bluetooth, "Reset Bluetooth"
                ),
            ),
        )
        self.add_buttons(button_conf)

        if self.config.bt_pan is None:
            self.buttons["BT Tethering"].disable()

        android_bt = (
            self.config.bt_pan is not None and self.config.bt_pan.uses_android_network
        )
        if not self.config.G_IS_RASPI and not android_bt:
            self.buttons["BT Tethering"].disable()
            self.buttons["BT Paired Devices"].disable()
            self.buttons["BT Pairing"].disable()
        if android_bt:
            if not self.config.bt_pan.supports_automatic_tethering:
                self.buttons["BT Tethering"].disable()
            self.buttons["Bluetooth"].disable()
            self.buttons["Reset Bluetooth"].disable()

    def preprocess(self):
        # initialize toggle button status
        if self.config.G_IS_RASPI:
            self.onoff_wifi_bt(change=False, key="Wifi")
            self.onoff_auto_wifi_off(change=False)
            self.onoff_wifi_bt(change=False, key="Bluetooth")

    @qasync.asyncSlot()
    async def onoff_wifi_bt(self, change=True, key=None):
        if change:
            self.buttons[key].onoff_button(False)
            try:
                await self.config.network.onoff_wifi_bt(key)
            finally:
                self.buttons[key].onoff_button(True)
        status = {}
        status["Wifi"], status["Bluetooth"] = await asyncio.to_thread(
            get_wifi_bt_status
        )
        self.buttons[key].change_toggle(status[key])

    def onoff_auto_wifi_off(self, change=True):
        if change:
            self.config.G_AUTO_WIFI_OFF = not self.config.G_AUTO_WIFI_OFF
            if self.config.G_MANUAL_STATUS == "START":
                self.config.network.set_wifi_enabled(not self.config.G_AUTO_WIFI_OFF)
        self.buttons["Auto Wifi Off"].change_toggle(self.config.G_AUTO_WIFI_OFF)

    def bt_pairing(self):
        self.change_page("BT Pairing", preprocess=True)

    def bt_paired_devices(self):
        self.change_page("BT Paired Devices", preprocess=True)

    def bt_tething(self):
        self.change_page("BT Tethering", preprocess=True)

    @qasync.asyncSlot()
    async def wifi_connect_with_wps(self):
        self.config.gui.show_dialog_cancel_only(None, "Trying to connect...")
        await asyncio.sleep(1)  # wait for dialog to show
        connect_status = await self.config.network.wifi_connect_with_wps()

        # Show final result
        if connect_status:
            self.config.gui.change_dialog(
                title="Connection succeeded!", button_label="OK"
            )
        else:
            self.config.gui.change_dialog(
                title="Connection failed for some reason!", button_label="OK"
            )


class BluetoothTetheringListWidget(ListWidget):
    run_bt_tethering = False

    def __init__(self, parent, page_name, config):
        # keys are used for item label
        self.settings = {}
        super().__init__(parent=parent, page_name=page_name, config=config)

    def preprocess(self, run_bt_tethering=True):
        super().preprocess(reset=True)
        if self.config.bt_pan is not None:
            self.settings = self.config.bt_pan.get_bt_pan_devices()
            self.update_list()
            # run default selection logic again after items exist so focus is applied
            self.preprocess_extra()
        self.run_bt_tethering = run_bt_tethering

    def get_default_value(self):
        return self.config.G_BT_PAN_DEVICE

    async def button_func_extra(self):
        self.config.G_BT_PAN_DEVICE = self.selected_item.title
        if self.run_bt_tethering:
            await self.config.network.bluetooth_tethering()
            self.config.setting.write_config()


class BluetoothPairingListWidget(ListWidget):

    def __init__(self, parent, page_name, config):
        self.settings = {}
        self.use_detail = True
        super().__init__(parent, page_name, config)

    def setup_menu(self):
        super().setup_menu()
        # update panel for every 1 seconds
        self.timer = QtCore.QTimer(parent=self)
        self.timer.timeout.connect(self.update_display)

    @qasync.asyncSlot()
    async def button_func(self):
        if self.selected_item is None:
            return
        self.config.gui.show_dialog(
            self.pair_bt_device,
            "Pair with this device?",
        )

    @qasync.asyncSlot()
    async def pair_bt_device(self):
        self.config.gui.show_dialog_cancel_only(self.back, "Pair with your phone.")
        res = await self.config.network.pair_bt_device(self.selected_item.detail)
        await asyncio.sleep(2)
        msg = ""
        if res:
            msg = "Bluetooth pairing successful!"
        else:
            msg = "Bluetooth pairing failed."
        self.config.gui.show_forced_message(msg)

    def on_back_menu(self):
        self.timer.stop()
        asyncio.create_task(self.config.network.stop_bt_pairing())

    def preprocess(self):
        super().preprocess(reset=True)

    def preprocess_extra(self):
        self.settings.clear()
        asyncio.create_task(self.config.network.start_bt_pairing())
        self.timer.start(self.config.G_DRAW_INTERVAL)
        super().preprocess_extra()

    def update_display(self):
        self.add_list(self.config.network.get_bt_pairing_list())


class BluetoothPairedDeviceListWidget(ListWidget):
    settings = {}

    def preprocess(self):
        super().preprocess(reset=True)
        self.settings = self.config.network.get_paired_bt_devices()
        self.update_list()

    @qasync.asyncSlot()
    async def button_func(self):
        self.config.gui.show_dialog(
            self.remove_bt_device,
            "Delete this device?",
        )

    @qasync.asyncSlot()
    async def remove_bt_device(self):
        await self.config.network.remove_bt_device(
            self.settings[self.selected_item.title]
        )
        self.back()


class DebugMenuWidget(MenuWidget):
    def setup_menu(self):
        button_conf = (
            # Name(page_name), button_attribute, connected functions, layout
            ("Debug Log", "submenu", self.debug_log),
            ("Debug", "toggle", lambda: self.set_debug(True)),
            (
                "Disable Wifi/BT",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    partial(self.config.network.hardware_wifi_bt, False),
                    "Disable Wifi/BT\n(need reboot)",
                ),
            ),
            (
                "Enable Wifi/BT",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    partial(self.config.network.hardware_wifi_bt, True),
                    "Enable Wifi/BT\n(need reboot)",
                ),
            ),
            ("IP Address", "dialog", self.show_ip_address),
            (
                "Restart",
                "dialog",
                lambda: self.config.gui.show_dialog(
                    self.config.restart_application, "Restart Application"
                ),
            ),
            (
                "Reboot",
                "dialog",
                lambda: self.config.gui.show_dialog(self.config.gui.reboot, "Reboot"),
            ),
        )
        if self.config.board_preset.bridge == BridgeType.ANDROID:
            button_conf = button_conf[:-2]
        self.add_buttons(button_conf)

    def preprocess(self):
        # initialize toggle button status
        self.set_debug(change=False)

    def debug_log(self):
        self.change_page("Debug Log", preprocess=True)

    def set_debug(self, change=True):
        if change:
            self.config.G_DEBUG = not self.config.G_DEBUG
        app_logger.setLevel(
            level=logging.DEBUG if self.config.G_DEBUG else logging.INFO
        )
        self.buttons["Debug"].change_toggle(self.config.G_DEBUG)

    def show_ip_address(self):
        address = detect_network() or "No address"
        # Button is OK only
        self.config.gui.show_dialog_ok_only(None, address)


class DebugLogViewerWidget(MenuWidget):
    def setup_menu(self):
        self.make_menu_layout(QtWidgets.QVBoxLayout)

        # self.scroll_area = QtWidgets.QScrollArea()
        # self.scroll_area.setWidgetResizable(True)
        self.debug_log_screen = QtWidgets.QTextEdit()
        self.debug_log_screen.setReadOnly(True)
        self.debug_log_screen.setLineWrapMode(QT_TEXTEDIT_NOWRAP)
        self.debug_log_screen.setHorizontalScrollBarPolicy(QT_SCROLLBAR_ALWAYSOFF)
        # self.debug_log_screen.setVerticalScrollBarPolicy(QT_SCROLLBAR_ALWAYSOFF)
        # QtWidgets.QScroller.grabGesture(self, QtWidgets.QScroller.LeftMouseButtonGesture)
        # self.scroll_area.setWidget(self.debug_log_screen) if USE_PYQT6 else self.menu_layout.addWidget(self.debug_log_screen)
        # self.menu_layout.addWidget(self.scroll_area)
        self.menu_layout.addWidget(self.debug_log_screen)

    def preprocess(self):
        try:
            with open(self.config.G_LOG_DEBUG_FILE) as f:
                self.debug_log_screen.setText(f.read())
        except FileNotFoundError:
            self.debug_log_screen.setText("No logs found")
