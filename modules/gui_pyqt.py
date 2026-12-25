import sys
import os

from datetime import datetime
import asyncio
from html import escape
from math import degrees

from modules.app_logger import app_logger
from modules.board_config import BridgeType
from modules.logger.mag_calibration import format_mag_calibration_feedback
import modules.qt._qt_ver as _qt_ver

_qt_ver.QtMode = "QtWidgets"

from modules.qt._qt_qtwidgets import (
    QT_ALIGN_CENTER,
    QT_PE_WIDGET,
    QT_KEY_RELEASE,
    QT_KEY_SPACE,
    QT_KEY_PRESS,
    QT_KEY_BACKTAB,
    QT_KEY_TAB,
    QT_NO_MODIFIER,
    QtCore,
    QtWidgets,
    QtGui,
    qasync,
    Signal,
)
from modules.gui_qt_base import GUI_Qt_Base
from modules.utils.timer import Timer, log_timers
from modules.pyqt.pyqt_status_bar import StatusBarWidget
from modules.pyqt.pyqt_dialog import CachedDialog


class SplashScreen(QtWidgets.QWidget):
    STYLES = """
        background: black;
    """
    # gradient style
    #    qlineargradient(
    #        x1:0 y1:0, x2:0 y2:1.0,
    #        stop:0 blue, stop:0.19 blue, stop:0.2 red, stop:0.39 red, stop:0.4 black, stop:0.59 black, stop:0.6 yellow, stop:0.79 yellow, stop:0.8 green
    #    );

    def __init__(self, *__args):
        super().__init__(*__args)
        self.setContentsMargins(0, 0, 0, 0)
        self.setStyleSheet(self.STYLES)


class BootStatus(QtWidgets.QLabel):
    STYLES = """
      color: white;
      font-size: 20px;
    """

    def __init__(self, *__args):
        super().__init__(*__args)
        self.setStyleSheet(self.STYLES)
        self.setAlignment(QT_ALIGN_CENTER)


class MainWindow(QtWidgets.QMainWindow):
    gui = None

    def __init__(self, title, size, parent=None):
        super().__init__(parent=parent)
        self.setWindowTitle(title)
        self.setMinimumSize(*size)
        self.set_color()
        self._paint_delegate = self._default_paint_delegate

    # TODO, daylight does not seem to be used at all,
    #  Could/Should be replaced by setting stylesheet on init
    def set_color(self, daylight=True):
        if daylight:
            self.setStyleSheet("color: black; background-color: white")
        else:
            self.setStyleSheet("color: white; background-color: #222222")

    def set_gui(self, gui):
        self.gui = gui

    def _default_paint_delegate(self, event):
        pass

    def set_paint_delegate(self, delegate):
        self._paint_delegate = delegate

    def clear_paint_delegate(self):
        self._paint_delegate = self._default_paint_delegate

    # override from QtWidget
    @qasync.asyncClose
    async def closeEvent(self, event):
        await self.gui.quit()

    # override from QtWidget
    def paintEvent(self, event):
        self._paint_delegate(event)


class DualDisplayWidget(QtWidgets.QWidget):
    def __init__(self, left_widget, right_widget, parent=None):
        super().__init__(parent=parent)
        self.left_widget = left_widget
        self.right_widget = right_widget

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.left_widget)
        layout.addWidget(self.right_widget)

    def resizeEvent(self, event):
        total_w = self.width()
        left_w = total_w // 2
        right_w = total_w - left_w
        self.left_widget.setFixedWidth(left_w)
        self.right_widget.setFixedWidth(right_w)
        super().resizeEvent(event)


class GUI_PyQt(GUI_Qt_Base):
    _MENU_BATCH_SIZE = 4

    main_window = None

    stack_widget = None
    root_widget = None
    root_layout = None
    status_bar = None
    button_box_widget = None
    main_page = None
    main_page_index = -1
    altitude_graph_widget = None
    acc_graph_widget = None
    performance_graph_widget = None
    course_profile_graph_widget = None
    map_widget = None
    gpu_map_widget = None
    cuesheet_widget = None
    multi_scan_widget = None
    dual_mode = False

    # signal
    signal_next_button = Signal(int)
    signal_prev_button = Signal(int)
    signal_menu_button = Signal(int)
    signal_menu_back_button = Signal()
    signal_get_screenshot = Signal()
    signal_multiscan = Signal()
    signal_calib_mag = Signal()
    signal_calib_motion = Signal(str)
    signal_motion_calibration_completed = Signal(str, str)
    signal_mag_calibration_timed_out = Signal()
    signal_start_and_stop_manual = Signal()
    signal_count_laps = Signal()
    signal_reset_count = Signal()
    signal_boot_status = Signal(str)
    signal_change_overlay = Signal()
    signal_overlay_prev_time = Signal()
    signal_overlay_next_time = Signal()
    signal_turn_on_off_light = Signal()
    signal_tb_message = Signal(str, str, bool)

    # for dialog
    _dialog = None
    display_dialog = False
    _mag_calibration_dialog_active = False
    _shown_mag_calibration_result = None
    _motion_calibration_dialog = None
    _axis_diagnostics_session = None

    @property
    def grab_func(self):
        if self.root_widget is not None:
            return self.root_widget.grab().toImage()
        return self.stack_widget.grab().toImage()

    def __init__(self, config):
        super().__init__(config)

    def init_window(self):
        self.msg_queue = asyncio.Queue()
        self.msg_event = asyncio.Event()
        self.app = qasync.QApplication(sys.argv)
        self.config.qt_platform = self.app.platformName()
        android = self.config.board_preset.bridge == BridgeType.ANDROID
        if android:
            size = self.app.primaryScreen().availableGeometry().size()
            self.config.display.set_screen_size(size.width(), size.height())
        self.touch_enabled = True
        self._touch_input_filter = None

        self.main_window = MainWindow(
            self.config.G_PRODUCT, self.config.display.resolution
        )
        self.main_window.set_gui(self)
        if android:
            self.main_window.setCursor(QtCore.Qt.CursorShape.BlankCursor)
        self.main_window.show()

        self.root_widget = QtWidgets.QWidget(self.main_window)
        self.root_layout = QtWidgets.QVBoxLayout(self.root_widget)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(0)

        if self.config.display.has_status_bar:
            self.status_bar = StatusBarWidget(self.root_widget, self.config)
            self.status_bar.setVisible(True)
            self.root_layout.addWidget(self.status_bar)
        else:
            self.status_bar = None

        self.stack_widget = QtWidgets.QStackedWidget(self.root_widget)
        self.root_layout.addWidget(self.stack_widget)
        self.root_layout.setStretch(self.root_layout.count() - 1, 1)

        self.main_window.setCentralWidget(self.root_widget)
        self.stack_widget.setContentsMargins(0, 0, 0, 0)
        self.set_render_widget(self.root_widget)

        # stack_widget elements (splash)
        splash_widget = SplashScreen(self.stack_widget)
        self.stack_widget.addWidget(splash_widget)

        splash_layout = QtWidgets.QVBoxLayout(splash_widget)
        splash_layout.setContentsMargins(0, 0, 0, 0)
        splash_layout.setSpacing(0)

        boot_status = BootStatus()
        self.signal_boot_status.connect(boot_status.setText)
        splash_layout.addWidget(boot_status)

        # for draw_display
        self.init_buffer(self.config.display)
        if self.display_active:
            self.main_window.set_paint_delegate(lambda event: self.draw_display())

        self.stack_widget.currentChanged.connect(self.on_change_stack_widget)
        self.app.fontChanged.connect(self._refresh_fonts)

        try:
            self.exec()
        finally:
            # Release widgets before QApplication tears down platform resources.
            self.main_window.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(
                self.main_window, QtCore.QEvent.Type.DeferredDelete
            )

    def _refresh_fonts(self, _font):
        # Re-resolve inherited font attributes cached by styled widgets.
        for widget in [
            self.main_window,
            *self.main_window.findChildren(QtWidgets.QWidget),
        ]:
            widget.setFont(widget.font())

    def check_resolution(self):
        self.horizontal = self.main_window.width() >= self.main_window.height()

    async def set_boot_status(self, text):
        self.signal_boot_status.emit(text)
        self.draw_display(direct_update=True)
        await asyncio.sleep(0.01)

    async def _init_checkpoint(self):
        await asyncio.sleep(0)
        # A native close event can run while the splash is still visible.
        if self._quit_requested:
            raise asyncio.CancelledError

    async def delay_init(self):
        qzss_dcr_supported = bool(
            getattr(self.sensor.sensor_gps, "supports_qzss_dcr", False)
        )

        # ensure visually alignment for log
        timers = [
            Timer(auto_start=False, text="  misc  : {0:.3f} sec"),
            Timer(auto_start=False, text="  import: {0:.3f} sec"),
            Timer(auto_start=False, text="  menu  : {0:.3f} sec"),
            Timer(auto_start=False, text="  main  : {0:.3f} sec"),
        ]

        with timers[0]:
            self.add_font()
            # Create the hidden dialog before page widgets (e.g. GpuMapWidget)
            # connect to its changed signal during construction.
            self._dialog = CachedDialog(
                self.stack_widget,
                self.main_window,
                QT_PE_WIDGET,
                dual_mode=bool(self.config.G_DUAL_DISPLAY_MODE),
            )
            self._dialog.background.hide()

        await self._init_checkpoint()
        with timers[1]:
            import modules.pyqt.graph.pyqt_map as pyqt_map
            import modules.pyqt.graph.pyqt_course_profile as pyqt_course_profile
            import modules.pyqt.graph.pyqt_value_graph as pyqt_value_graph
            from modules.pyqt.pyqt_values_widget import ValuesWidget

            await self._init_checkpoint()
            from modules.pyqt.menu.pyqt_menu_widget import (
                TopMenuWidget,
                ConnectivityMenuWidget,
                LiveTrackMenuWidget,
                RideInfoMenuWidget,
                UploadActivityMenuWidget,
                RpiBleTunnelMenuWidget,
            )
            from modules.pyqt.menu.pyqt_system_menu_widget import (
                SystemMenuWidget,
                QuickActionsMenuWidget,
                NetworkMenuWidget,
                BluetoothPairingListWidget,
                BluetoothPairedDeviceListWidget,
                BluetoothTetheringListWidget,
                DisplayMenuWidget,
                BrightnessListWidget,
                DitheringListWidget,
                DebugMenuWidget,
                DebugLogViewerWidget,
            )
            from modules.pyqt.menu.pyqt_profile_widget import ProfileWidget
            from modules.pyqt.menu.pyqt_font_menu import FontListWidget
            from modules.pyqt.menu.pyqt_sensor_menu_widget import (
                SensorMenuWidget,
                InternalSensorMenuWidget,
                SensorValuesWidget,
                HeartRateMenuWidget,
                SpeedMenuWidget,
                CadenceMenuWidget,
                PowerMenuWidget,
                LightMenuWidget,
                RadarMenuWidget,
                ControlMenuWidget,
                TemperatureMenuWidget,
                SensorProtocolMenuWidget,
                ANTListWidget,
                BLEListWidget,
            )
            await self._init_checkpoint()
            from modules.pyqt.menu.pyqt_course_menu_widget import (
                CoursesMenuWidget,
                CourseListWidget,
                CourseDetailWidget,
                CourseTrafficSideListWidget,
                # GoogleRoutesAPISettingMenuWidget
            )
            from modules.pyqt.menu.pyqt_map_menu_widget import (
                MapMenuWidget,
                MapListWidget,
                MapOverlayMenuWidget,
                HeatmapListWidget,
                RainmapListWidget,
                WindmapListWidget,
                ExternalDataSourceMenuWidget,
                WindSourceListWidget,
                DEMTileListWidget,
            )
            from modules.pyqt.menu.pyqt_adjust_widget import (
                AdjustAltitudeWidget,
                AdjustWheelCircumferenceWidget,
                AdjustAutoStopCutoffWidget,
                AdjustGrossAverageSpeedWidget,
                AdjustCPWidget,
                AdjustWPrimeBalanceWidget,
            )
            from modules.pyqt.pyqt_cuesheet_widget import CueSheetWidget

            if qzss_dcr_supported:
                from modules.pyqt.menu.pyqt_qzss_menu import (
                    GPSMenuWidget as QzssGPSMenuWidget,
                    QzssDcrDetailWidget,
                    QzssDcrEventListWidget,
                    QzssDcrViewerWidget,
                    start_qzss_dcr_popup_monitor,
                )

                GPSMenuWidget = QzssGPSMenuWidget

            if qzss_dcr_supported and getattr(
                self.sensor.sensor_gps, "supports_ublox_settings", False
            ):
                from modules.pyqt.menu.pyqt_ublox_menu import (
                    GPSMenuWidget as UbloxGPSMenuWidget,
                )

                GPSMenuWidget = UbloxGPSMenuWidget

        await self._init_checkpoint()
        with timers[2]:
            # self.main_window
            #  stack_widget
            #    splash_widget
            #    main_widget
            #      main_layout
            #        main_page
            #        button_box_widget
            #    menu_widget
            #    ant_menu_widget
            #    ant_detail_widget
            #    adjust_wheel_circumference_widget
            #    adjust_atitude_widget
            #    debug_log_viewer_widget

            # stack_widget elements (main)
            main_widget = QtWidgets.QWidget(self.stack_widget)
            main_widget.setContentsMargins(0, 0, 0, 0)
            self.stack_widget.addWidget(main_widget)

            # reverse order (make children widget first, then make parent widget)
            menus = [
                ("Pair BLE Sensor", BLEListWidget),
                ("Pair ANT+ Sensor", ANTListWidget),
                ("Pair Sensor Protocol", SensorProtocolMenuWidget),
                ("Heart Rate", HeartRateMenuWidget),
                ("Wheel Size", AdjustWheelCircumferenceWidget),
                ("Auto Stop Cutoff", AdjustAutoStopCutoffWidget),
                ("Gross Ave Speed", AdjustGrossAverageSpeedWidget),
                ("Speed", SpeedMenuWidget),
                ("Cadence", CadenceMenuWidget),
                ("Power", PowerMenuWidget),
                ("Light", LightMenuWidget),
                ("Radar", RadarMenuWidget),
                ("Control", ControlMenuWidget),
                ("Temperature", TemperatureMenuWidget),
                ("Adjust Altitude", AdjustAltitudeWidget),
                (SensorValuesWidget.PAGE_NAME, SensorValuesWidget),
                ("Internal Sensors", InternalSensorMenuWidget),
                ("Sensors", SensorMenuWidget),
                ("BT Pairing", BluetoothPairingListWidget),
                ("BT Paired Devices", BluetoothPairedDeviceListWidget),
                ("BT Tethering", BluetoothTetheringListWidget),
                ("Network", NetworkMenuWidget),
                ("Debug Log", DebugLogViewerWidget),
                ("Debug", DebugMenuWidget),
                ("Brightness", BrightnessListWidget),
                (DisplayMenuWidget.DITHERING_BUTTON, DitheringListWidget),
                ("Font Weight", FontListWidget),
                ("Font", FontListWidget),
                ("Display", DisplayMenuWidget),
                ("System", SystemMenuWidget),
                ("Quick Actions", QuickActionsMenuWidget),
                ("CP", AdjustCPWidget),
                ("W Prime Balance", AdjustWPrimeBalanceWidget),
                ("Profile", ProfileWidget),
                ("Live Track", LiveTrackMenuWidget),
                ("BLE Tunnel", RpiBleTunnelMenuWidget),
                ("Connectivity", ConnectivityMenuWidget),
                ("Upload Activity", UploadActivityMenuWidget),
                ("DEM Tile source", DEMTileListWidget),
                ("Wind Source", WindSourceListWidget),
                ("External Data Sources", ExternalDataSourceMenuWidget),
                ("Wind map List", WindmapListWidget),
                ("Rain map List", RainmapListWidget),
                ("Heatmap List", HeatmapListWidget),
                ("Map Overlay", MapOverlayMenuWidget),
                ("Course Traffic Side", CourseTrafficSideListWidget),
                ("Select Map", MapListWidget),
                ("Map and Data", MapMenuWidget),
                # ("Google Routes API mode", GoogleRoutesAPISettingMenuWidget),
                ("Course Detail", CourseDetailWidget),
                ("Courses List", CourseListWidget),
                ("Courses", CoursesMenuWidget),
                ("Ride Info", RideInfoMenuWidget),
                ("Menu", TopMenuWidget),
            ]
            if qzss_dcr_supported:
                menus[0:0] = [
                    ("GPS", GPSMenuWidget),
                    ("QZSS DCR Detail", QzssDcrDetailWidget),
                    (QzssDcrViewerWidget.ACTIVE_PAGE, QzssDcrEventListWidget),
                    (QzssDcrViewerWidget.HISTORY_PAGE, QzssDcrEventListWidget),
                    ("QZSS DC Report", QzssDcrViewerWidget),
                ]
            if self.config.bridge is not None:
                overrides = self.config.bridge.sensor_menu_classes(self.sensor)
                menus = [(name, overrides.get(name, widget)) for name, widget in menus]
            for index, (name, widget) in enumerate(menus, 1):
                m_widget = widget(self.stack_widget, name, self.config)
                m_widget.setContentsMargins(0, 0, 0, 0)
                self.gui_config.G_GUI_INDEX[name] = self.stack_widget.addWidget(
                    m_widget
                )
                if index % self._MENU_BATCH_SIZE == 0:
                    await self._init_checkpoint()

        await self._init_checkpoint()
        with timers[3]:
            # main layout
            main_layout = QtWidgets.QVBoxLayout(main_widget)
            main_layout.setContentsMargins(0, 0, 0, 0)
            main_layout.setSpacing(0)

            self.dual_mode = bool(self.config.G_DUAL_DISPLAY_MODE)
            if self.dual_mode:
                if self.status_bar is not None and self.root_layout is not None:
                    self.root_layout.removeWidget(self.status_bar)
                    self.status_bar.setParent(None)

                self.map_widget = pyqt_map.MapWidget(main_widget, self.config)
                await self._init_checkpoint()
                self.main_page = QtWidgets.QStackedWidget(main_widget)
                self.main_page.setContentsMargins(0, 0, 0, 0)

                right_widget = QtWidgets.QWidget(main_widget)
                right_layout = QtWidgets.QVBoxLayout(right_widget)
                right_layout.setContentsMargins(0, 0, 0, 0)
                right_layout.setSpacing(0)
                if self.status_bar is not None:
                    self.status_bar.setParent(right_widget)
                    right_layout.addWidget(self.status_bar)
                right_layout.addWidget(self.main_page)
                right_layout.setStretch(right_layout.count() - 1, 1)

                dual_widget = DualDisplayWidget(
                    self.map_widget,
                    right_widget,
                    parent=main_widget,
                )

                main_layout.addWidget(dual_widget)
            else:
                # main Widget
                self.main_page = QtWidgets.QStackedWidget(main_widget)
                self.main_page.setContentsMargins(0, 0, 0, 0)

            page_classes = {}
            if self.config.bridge is not None:
                page_classes = self.config.bridge.gui_page_classes()
                for name in page_classes:
                    self.gui_config.layout.setdefault(name, {"STATUS": True})
                self.gui_config.G_ITEM_DEF = {
                    **self.gui_config.G_ITEM_DEF,
                    **self.config.bridge.gui_item_definitions(self.gui_config),
                }

            for k, v in self.gui_config.layout.items():
                if not v["STATUS"]:
                    continue
                await self._init_checkpoint()
                if "LAYOUT" in v:
                    self.main_page.addWidget(
                        ValuesWidget(
                            self.main_page,
                            self.config,
                            v["LAYOUT"],
                        )
                    )
                else:
                    if k in page_classes:
                        self.main_page.addWidget(
                            page_classes[k](self.main_page, self.config)
                        )
                    elif (
                        k == "ALTITUDE_GRAPH"
                        and "i2c_baro_temp" in self.sensor.sensor_i2c.sensor
                    ):
                        self.altitude_graph_widget = (
                            pyqt_value_graph.AltitudeGraphWidget(
                                self.main_page, self.config
                            )
                        )
                        self.main_page.addWidget(self.altitude_graph_widget)
                    elif (
                        k == "ACC_GRAPH" and self.sensor.sensor_i2c.motion_sensor["ACC"]
                    ):
                        self.acc_graph_widget = (
                            pyqt_value_graph.AccelerationGraphWidget(
                                self.main_page, self.config
                            )
                        )
                        self.main_page.addWidget(self.acc_graph_widget)
                    elif k == "PERFORMANCE_GRAPH" and self.config.G_ANT["STATUS"]:
                        self.performance_graph_widget = (
                            pyqt_value_graph.PerformanceGraphWidget(
                                self.main_page, self.config
                            )
                        )
                        self.main_page.addWidget(self.performance_graph_widget)
                    elif k == "COURSE_PROFILE_GRAPH":
                        self.course_profile_graph_widget = (
                            pyqt_course_profile.CourseProfileGraphWidget(
                                self.main_page, self.config
                            )
                        )
                        self.main_page.addWidget(self.course_profile_graph_widget)
                    elif k == "SIMPLE_MAP":
                        if not self.dual_mode:
                            self.map_widget = pyqt_map.MapWidget(
                                self.main_page, self.config
                            )
                            self.main_page.addWidget(self.map_widget)
                    elif k == "GPU_MAP":
                        from modules.pyqt.graph.pyqt_map_gl import GpuMapWidget

                        self.gpu_map_widget = GpuMapWidget(self.main_page, self.config)
                        self.main_page.addWidget(self.gpu_map_widget)
                    elif k == "CUESHEET":
                        self.cuesheet_widget = CueSheetWidget(
                            self.main_page, self.config
                        )
                        self.main_page.addWidget(self.cuesheet_widget)

            await self._init_checkpoint()
            # integrate main_layout
            if not self.dual_mode:
                main_layout.addWidget(self.main_page)
            if self.config.show_button_box:
                from modules.pyqt.pyqt_button_box_widget import ButtonBoxWidget

                self.button_box_widget = ButtonBoxWidget(main_widget, self.config)
                main_layout.addWidget(self.button_box_widget)

            app_logger.info(
                f"Input capabilities: platform={self.app.platformName()}, "
                f"display={type(self.config.display).__name__}, "
                f"touch={self.config.display.has_touch}, "
                f"mouse={self.config.has_mouse}, buttons={self.config.has_buttons}, "
                f"button_box={self.config.show_button_box}"
            )

            # Publish the complete stack in one turn. The splash remains active
            # and incoming messages stay queued throughout construction.
            self._dialog.add_to_stack()
            self._connect_controls()
            self.stack_widget.setCurrentIndex(self.gui_config.G_GUI_INDEX["Main"])

            # fullscreen
            if self.config.G_FULLSCREEN:
                self.main_window.showFullScreen()

            if self.gpu_map_widget is not None:
                self.gpu_map_widget.prepare_presenter(warm_up=True)
            if self.dual_mode and self.map_widget is not None:
                self.map_widget.start()

            await super().delay_init()
            asyncio.create_task(self.msg_worker())
            if qzss_dcr_supported:
                start_qzss_dcr_popup_monitor(self)

            if self.config.display.has_touch:
                from modules.pyqt.pyqt_touch_input import TouchInputFilter

                self._touch_input_filter = TouchInputFilter(self)
                self.app.installEventFilter(self._touch_input_filter)

        app_logger.info("Drawing components:")
        log_timers(timers, text_total="  total : {0:.3f} sec")

    def _connect_controls(self):
        # physical button
        self.signal_next_button.connect(self.scroll)
        self.signal_prev_button.connect(self.scroll)
        self.signal_menu_button.connect(self.change_menu_page)
        self.signal_menu_back_button.connect(self.change_menu_back)
        # other
        self.signal_get_screenshot.connect(self.screenshot)
        self.signal_multiscan.connect(self.multiscan_internal)
        self.signal_calib_mag.connect(self.signal_calib_mag_internal)
        self.signal_calib_motion.connect(self.signal_calib_motion_internal)
        self.signal_motion_calibration_completed.connect(
            self.motion_calibration_completed_internal
        )
        self.signal_mag_calibration_timed_out.connect(
            self.mag_calibration_timed_out_internal
        )

        self.signal_start_and_stop_manual.connect(self.start_and_stop_manual_internal)
        self.signal_count_laps.connect(self.count_laps_internal)
        self.signal_reset_count.connect(self.reset_count_internal)

        self.signal_change_overlay.connect(self.change_map_overlays_internal)
        self.signal_overlay_prev_time.connect(self.map_overlay_prev_time_internal)
        self.signal_overlay_next_time.connect(self.map_overlay_next_time_internal)

        self.signal_turn_on_off_light.connect(self.turn_on_off_light_internal)
        self.signal_tb_message.connect(self.popup_tb_message_internal)

    # for main_page page transition
    def on_change_main_page(self, index):
        if self.main_page_index >= 0:
            self.main_page.widget(self.main_page_index).stop()
        self.main_page_index = index
        if index >= 0:
            self.main_page.setCurrentIndex(index)
            self.main_page.widget(index).start()
        self.main_page.setVisible(index >= 0)

    def refresh_main_page(self):
        page = self.main_page.currentWidget()
        if page is None or not self._is_main_page_available(page):
            self.scroll(1)
        elif self.main_page_index < 0:
            self.on_change_main_page(self.main_page.currentIndex())

    async def quit_internal(self):
        if self.gpu_map_widget is not None:
            await self.gpu_map_widget.close_map()
        await super().quit_internal()

    def start_and_stop_manual(self):
        self.signal_start_and_stop_manual.emit()

    def start_and_stop_manual_internal(self):
        self.logger.start_and_stop_manual()

    def count_laps(self):
        self.signal_count_laps.emit()

    def count_laps_internal(self):
        self.logger.count_laps()

    def reset_count(self):
        self.signal_reset_count.emit()

    def reset_count_internal(self):
        had_record = self.logger.values["count"] > 0
        if not super().reset_count_internal():
            return

        self.show_popup("RESET", 3, buzzer_sound=None)
        if (
            had_record
            and self.config.G_AUTO_UPLOAD
            and any(self.config.G_AUTO_UPLOAD_SERVICE.values())
        ):
            self.show_dialog(self.upload_activity, "Upload Activity?")

    @qasync.asyncSlot()
    async def upload_activity(self):
        f_name = self.upload_activity.__name__
        upload_func = {
            "STRAVA": self.config.api.strava_upload,
            "RWGPS": self.config.api.rwgps_upload,
            "GARMIN": self.config.api.garmin_upload,
        }

        res_status = False
        async with self.config.network.bt_tethering_session(f_name) as connected:
            if not connected:
                self.show_dialog_ok_only(None, "No network.")
                return
            for k, v in self.config.G_AUTO_UPLOAD_SERVICE.items():
                if v:
                    self.show_forced_message(f"Upload to {k}...")
                    await asyncio.sleep(1.0)
                    # need to select service with loading images
                    res_status |= await upload_func[k]()

        self.delete_popup()
        if res_status:
            preset = self.config.board_preset
            if preset.bridge == BridgeType.ANDROID and not preset.power_session:
                self.show_dialog(self.quit_application, "Quit?")
            else:
                self.show_dialog(self.power_off, "Power Off?")
        else:
            self.show_dialog_ok_only(None, "Upload failed.")

    @qasync.asyncSlot()
    async def power_off(self):
        await self._device_power_action(self.config.power_off, "Power off failed")

    @qasync.asyncSlot()
    async def reboot(self):
        await self._device_power_action(self.config.reboot, "Reboot failed")

    async def _device_power_action(self, action, failure_message):
        try:
            await action()
        except (OSError, RuntimeError):
            app_logger.exception(failure_message)
            if self.config._quit_task is None:
                self.show_dialog_ok_only(None, failure_message)

    @qasync.asyncSlot()
    async def quit_application(self):
        await self.quit()

    @qasync.asyncSlot()
    async def quit_to_launcher(self):
        self.config.request_launcher_on_exit()
        await self.quit()

    @staticmethod
    def press_key(key):
        e_press = QtGui.QKeyEvent(QT_KEY_PRESS, key, QT_NO_MODIFIER, None)
        e_release = QtGui.QKeyEvent(QT_KEY_RELEASE, key, QT_NO_MODIFIER, None)
        QtCore.QCoreApplication.postEvent(QtWidgets.QApplication.focusWidget(), e_press)
        QtCore.QCoreApplication.postEvent(
            QtWidgets.QApplication.focusWidget(), e_release
        )

    def press_shift_tab(self):
        self.press_key(QT_KEY_BACKTAB)
        # self.stack_widget.currentWidget().focusPreviousChild()

    def press_tab(self):
        self.press_key(QT_KEY_TAB)
        # self.stack_widget.currentWidget().focusNextChild()

    def press_space(self):
        self.press_key(QT_KEY_SPACE)

    # numeric entry pages (button mode ADJUST)
    def input_digit(self, digit):
        self.stack_widget.currentWidget().input_digit(int(digit))

    def delete_digit(self):
        self.stack_widget.currentWidget().delete_digit()

    def clear_digits(self):
        self.stack_widget.currentWidget().clear()

    def set_adjust_value(self):
        self.stack_widget.currentWidget().set_value()

    def scroll_next(self):
        self.signal_next_button.emit(1)

    def scroll_prev(self):
        self.signal_next_button.emit(-1)

    def enter_menu(self):
        i = self.stack_widget.currentIndex()
        if i == 1:
            # goto_menu:
            self.signal_menu_button.emit(self.gui_config.G_GUI_INDEX["Menu"])
        elif i >= 2:
            # back
            self.back_menu()

    def open_quick_actions(self):
        if self.dialog_exists():
            self.delete_popup()
        index = self.gui_config.G_GUI_INDEX["Quick Actions"]
        menu = self.stack_widget.widget(index)
        if self.stack_widget.currentIndex() == index:
            menu.back()
            return
        menu.return_index = self.stack_widget.currentIndex()
        menu.preprocess()
        self.change_menu_page(index)

    def set_touch_enabled(self, enabled):
        self.touch_enabled = bool(enabled)
        if self._touch_input_filter is not None:
            self._touch_input_filter.reset_swipe()

    def back_menu(self):
        self.signal_menu_back_button.emit()

    def change_mode(self):
        # check MAIN
        if self.stack_widget.currentIndex() != 1:
            return
        self.config.button_config.change_mode()

    @property
    def current_navigation_page(self):
        if self.main_page is None:
            return None
        page = self.main_page.currentWidget()
        if page is not None and page is self.gpu_map_widget:
            return page.controller
        return page

    @property
    def current_map_page(self):
        if self.dual_mode:
            return self.map_widget
        page = self.current_navigation_page
        if page in self.config.map.pages:
            return page
        return None

    def change_map_overlays(self):
        self.signal_change_overlay.emit()

    def change_map_overlays_internal(self):
        self.call_map("change_map_overlays")

    def map_overlay_prev_time(self):
        self.signal_overlay_prev_time.emit()

    def map_overlay_prev_time_internal(self):
        self.call_map("update_overlay_time", False)

    def map_overlay_next_time(self):
        self.signal_overlay_next_time.emit()

    def map_overlay_next_time_internal(self):
        self.call_map("update_overlay_time", True)

    def _is_main_page_available(self, page):
        if page is self.course_profile_graph_widget:
            return (
                self.course.is_set
                and self.course.has_altitude
                and self.config.G_COURSE_INDEXING
            )
        if page is self.cuesheet_widget:
            return (
                self.course.course_points.is_set
                and self.config.G_COURSE_INDEXING
                and self.config.G_CUESHEET_DISPLAY_NUM
            )
        is_available = getattr(page, "is_page_available", None)
        return is_available is None or is_available()

    def scroll(self, delta):
        count = self.main_page.count()
        index = self.main_page.currentIndex()
        for _ in range(count):
            index = (index + delta) % count
            page = self.main_page.widget(index)
            if page is not self.multi_scan_widget and self._is_main_page_available(
                page
            ):
                self.on_change_main_page(index)
                return
        self.on_change_main_page(-1)

    def multiscan(self):
        self.signal_multiscan.emit()

    def multiscan_internal(self):
        if self.multi_scan_widget is None or self.main_page_index != self.multiscan_index:
            if self.main_page is None or not self.sensor.sensor_ant.can_start_multiscan():
                return
            if self.multi_scan_widget is None:
                from modules.pyqt.pyqt_multiscan_widget import MultiScanWidget

                self.multi_scan_widget = MultiScanWidget(self.main_page, self.config)
                self.multiscan_index = self.main_page.addWidget(self.multi_scan_widget)
            self.multiscan_back_index = self.main_page_index
            self.on_change_main_page(self.multiscan_index)
        elif self.multiscan_back_index < 0 or not self._is_main_page_available(
            self.main_page.widget(self.multiscan_back_index)
        ):
            self.scroll(1)
        else:
            self.on_change_main_page(self.multiscan_back_index)

    def calib_mag(self):
        self.signal_calib_mag.emit()

    def signal_calib_mag_internal(self):
        if not self.display_dialog:
            self._enqueue_msg({"mag_calibration": True})

    def finish_mag_calibration(self):
        self._mag_calibration_dialog_active = False
        sensor_i2c = self.sensor.sensor_i2c
        if sensor_i2c.do_mag_calibration:
            sensor_i2c.update_mag_calibration_state(show_popup=False)
        self._show_mag_calibration_feedback()

    def _show_mag_calibration_feedback(self):
        result = self.sensor.sensor_i2c.last_mag_calibration_result
        if result is None or result is self._shown_mag_calibration_result:
            return
        self._shown_mag_calibration_result = result
        feedback = format_mag_calibration_feedback(result.get("quality_check"))
        if feedback:
            title, message, sound = feedback
            self.show_popup_multiline(title, message, timeout=8, buzzer_sound=sound)
        elif result["status"] == "timeout":
            self.show_popup("[MAG] calibration finished (5 min limit)", 5)

    def mag_calibration_timed_out(self):
        self.signal_mag_calibration_timed_out.emit()

    def mag_calibration_timed_out_internal(self):
        if self._mag_calibration_dialog_active:
            # The sensor already finished; closing must not cancel it.
            self._mag_calibration_dialog_active = False
            self.delete_popup()
        self._show_mag_calibration_feedback()

    def axis_diagnostics(self):
        if not self.display_dialog:
            self._enqueue_msg({"axis_diagnostics": True, "buzzer_sound": None})

    def _axis_diagnostics_message(self, title, lines, buttons, action=None):
        message = {
            "title": title,
            "message": "\n".join(lines),
            "button_num": len(buttons),
            "button_label": buttons,
            "fn": action,
            "keep_open_on_ok": action is not None,
        }
        if self.main_window.height() <= 122:
            content = "<br>".join(map(escape, lines))
            pixel_size = 9 if len(lines) > 5 else 11
            message["title"] = (
                f'<span style="font-size:{pixel_size}px"><b>{escape(title)}</b><br>'
                f'{content}</span>'
            )
            del message["message"]
            message["compact"] = True
        return message

    def _axis_diagnostics_step(self, error=""):
        session = self._axis_diagnostics_session
        lines = session.INSTRUCTIONS[session.step].splitlines()
        if error:
            lines.append(error)
        title = f"Axis Diagnostics · {session.step + 1}/{len(session.INSTRUCTIONS)}"
        return self._axis_diagnostics_message(
            title, lines, ["Capture", "Cancel"], self._capture_axis_diagnostics,
        )

    def _update_axis_diagnostics_dialog(self, message):
        self._dialog.configure(message, self.close_dialog)
        self._dialog.show(self.stack_widget_current_index)

    def _repeat_axis_diagnostics(self, error=""):
        self._axis_diagnostics_session = self.sensor.sensor_i2c.start_axis_test()
        self._update_axis_diagnostics_dialog(self._axis_diagnostics_step(error))

    def _capture_axis_diagnostics(self):
        session = self._axis_diagnostics_session
        if session.interrupted:
            self._repeat_axis_diagnostics("Sensor restarted. Begin again.")
            return
        message = session.capture()
        if session.result is None:
            self._update_axis_diagnostics_dialog(self._axis_diagnostics_step(message))
        else:
            self._show_axis_diagnostics_result()

    def _show_axis_diagnostics_result(self):
        session = self._axis_diagnostics_session
        lines = list(session.result)
        acc, gyro = (line.partition(": ")[2] for line in lines[:2])
        if lines[1].startswith("Gyro: ") and acc == gyro:
            lines[:2] = [f"Acc/Gyro: {acc}"]
        if any("←" in line for line in lines):
            lines.insert(0, "Output axis ← sensor axis")
        if session.changes:
            groups = [label for key, label in (("acc_gyro", "Acc/Gyro"), ("mag", "Mag"))
                      if key in session.changes]
            lines.append("Apply: " + " + ".join(groups))
            buttons, action = ["Save", "Cancel"], self._save_axis_diagnostics
        else:
            buttons, action = ["Repeat", "Close"], self._repeat_axis_diagnostics
        self._update_axis_diagnostics_dialog(
            self._axis_diagnostics_message("Axis Diagnostics", lines, buttons, action)
        )

    def _save_axis_diagnostics(self):
        session = self._axis_diagnostics_session
        if session.interrupted:
            self._repeat_axis_diagnostics("Sensor restarted. Begin again.")
            return
        try:
            self.sensor.sensor_i2c.save_axis_test(session)
        except (ValueError, OSError) as error:
            if isinstance(error, OSError):
                app_logger.warning("Could not save IMU axis settings: %s", error)
                message = "Could not save the settings."
            else:
                message = str(error)
            self._update_axis_diagnostics_dialog(self._axis_diagnostics_message(
                "Axis settings", [message], ["Retry", "Cancel"], self._save_axis_diagnostics,
            ))
            return
        calibration = [label for key, label in (("acc_gyro", "tilt"), ("mag", "mag"))
                       if key in session.changes]
        self._update_axis_diagnostics_dialog(self._axis_diagnostics_message(
            "Settings saved and applied", ["Recalibrate " + " and ".join(calibration) + "."],
            ["OK"],
        ))

    def calib_pitch_roll(self):
        self.signal_calib_motion.emit("Tilt")

    def calib_gyro(self):
        self.signal_calib_motion.emit("Gyro")

    def signal_calib_motion_internal(self, calibration):
        if self._motion_calibration_dialog is None:
            self._enqueue_msg(
                {
                    "title": f"{calibration} calibration in progress\nKeep the unit still.",
                    "button_num": 1,
                    "button_label": ["Cancel"],
                    "motion_calibration": calibration,
                }
            )

    def pitch_roll_calibration_completed(self, error=""):
        self.signal_motion_calibration_completed.emit("Tilt", error)

    def gyro_calibration_completed(self, error=""):
        self.signal_motion_calibration_completed.emit("Gyro", error)

    def motion_calibration_completed_internal(self, calibration, error):
        if self._motion_calibration_dialog != calibration:
            return
        self.delete_popup()
        if error:
            self.show_dialog_ok_only(None, error)
            return
        sensor_i2c = self.sensor.sensor_i2c
        separator = "  " if self.horizontal else "\n"
        lines = []
        if calibration == "Tilt":
            pitch = degrees(sensor_i2c.values["fixed_pitch"])
            roll = degrees(sensor_i2c.values["fixed_roll"])
            lines.append(f"Pitch: {pitch:+.1f}°{separator}Roll: {roll:+.1f}°")
        bias = sensor_i2c.host_gyro_bias
        if bias is not None:
            axes = separator.join(
                f"{axis}\u202f{value:+.4f}"
                for axis, value in zip("XYZ", bias, strict=True)
            )
            lines.append(f"Gyro bias (rad/s)\n{axes}")
        message = ("\n" if self.horizontal else "\n\n").join(lines)
        if bias is not None and self.main_window.height() <= 122:
            # Keep the three axes visible on short displays.
            message = message.replace("\n", "<br>")
            message = f'<span style="font-size: 12px">{message}</span>'
        self.show_popup_multiline(
            f"{calibration} calibration complete",
            message,
            timeout=5,
            buzzer_sound=None,
        )

    def get_screenshot(self):
        self.signal_get_screenshot.emit()

    @qasync.asyncSlot()
    async def screenshot(self):
        filename = datetime.now().strftime("%Y-%m-%d_%H-%M-%S.png")
        app_logger.info(f"screenshot: {filename}")
        try:
            gpu_map = self.gpu_map_widget
            if (
                gpu_map is not None
                and gpu_map.isVisible()
                and gpu_map.presenter is not None
            ):
                image = await gpu_map.presenter.grab()
            else:
                image = (self.root_widget or self.stack_widget).grab().toImage()
            if not await asyncio.to_thread(
                image.save, os.path.join(self.config.G_SCREENSHOT_DIR, filename), "png"
            ):
                raise OSError("Could not save screenshot")
        except Exception:
            app_logger.exception("Screenshot failed")
            return
        self.config.display.screen_flash_short()

    def change_start_stop_button(self, status):
        if self.button_box_widget is not None:
            self.button_box_widget.change_start_stop_button(status)

    def brightness_control(self):
        self.config.display.change_brightness()

    def turn_on_off_light(self):
        self.signal_turn_on_off_light.emit()

    def popup_tb_message(self, name, body, limit):
        self.signal_tb_message.emit(name, body, limit)

    def popup_tb_message_internal(self, name, body, limit):
        self.show_message(name, body, limit)

    def turn_on_off_light_internal(self):
        self.sensor.set_light_mode("ON_OFF_FLASH_LOW")

    def change_menu_page(self, page, focus_reset=True):
        self.stack_widget.setCurrentIndex(page)
        # Default focus is required for keyboard-driven navigation, including headless mode.
        focus_widget = getattr(self.stack_widget.widget(page), "focus_widget", None)
        if focus_widget:
            if focus_reset:
                focus_widget.setFocus()
        elif not self.config.uses_keyboard_navigation:
            # reset automatic focus there might not be one
            focus_widget = QtWidgets.QApplication.focusWidget()
            if focus_widget:
                focus_widget.clearFocus()

    def on_change_stack_widget(self, index):
        if self.main_page is not None and index == self.gui_config.G_GUI_INDEX["Main"]:
            self.refresh_main_page()
        if self.status_bar is None:
            return
        self.status_bar.setVisible(True)

    def change_menu_back(self):
        current_widget = self.stack_widget.currentWidget()
        back_method = getattr(current_widget, "back", None)
        if callable(back_method):
            back_method()
        else:
            app_logger.warning(
                f"change_menu_back skipped: current widget {type(current_widget).__name__} has no back() method"
                # "change_menu_back skipped: current widget QWidget                         has no back() method"
            )

    def goto_menu(self):
        self.change_menu_page(self.gui_config.G_GUI_INDEX["Menu"])

    def delete_popup(self):
        if not self.display_dialog:
            return

        # Close active dialog directly instead of delegating to menu back.
        # Menu back can be unavailable on plain QWidget and leave popup stuck.
        self.close_dialog(self.stack_widget_current_index)

    def show_forced_message(self, msg):
        if self.dialog_exists():
            self.change_dialog(title=msg, button_label="OK")
        else:
            self.show_dialog_ok_only(None, msg)

    def _resolve_dialog_return_index(self, index):
        if self.stack_widget is None:
            return index

        count = self.stack_widget.count()
        if count <= 0:
            return 0

        splash_hidden = False
        if count > 0:
            splash_widget = self.stack_widget.widget(0)
            splash_hidden = splash_widget is not None and not splash_widget.isVisible()

        current_index = self.stack_widget.currentIndex()
        fallback_index = current_index
        if fallback_index < 0 or fallback_index >= count:
            fallback_index = 1 if count > 1 else 0
        if count > 1 and fallback_index == 0 and splash_hidden:
            fallback_index = 1

        resolved_index = fallback_index
        if isinstance(index, int):
            if 0 <= index < count:
                resolved_index = index
        else:
            try:
                candidate = int(index)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and 0 <= candidate < count:
                resolved_index = candidate

        if count > 1 and resolved_index == 0 and splash_hidden:
            resolved_index = fallback_index

        if resolved_index != index:
            app_logger.warning(
                f"dialog return index adjusted: {index} -> {resolved_index}"
            )
        return resolved_index

    async def show_dialog_base(self, msg):
        if self.display_dialog:
            return
        if msg.get("axis_diagnostics"):
            self._axis_diagnostics_session = self.sensor.sensor_i2c.start_axis_test()
            msg = self._axis_diagnostics_step()
        if msg.get("mag_calibration"):
            sensor_i2c = self.sensor.sensor_i2c
            if not sensor_i2c.do_mag_calibration:
                sensor_i2c.update_mag_calibration_state(show_popup=False)
            self._mag_calibration_dialog_active = sensor_i2c.do_mag_calibration
            msg = (
                {
                    "fn": self.finish_mag_calibration,
                    "title": "[MAG] calibration started",
                    "button_num": 2,
                    "button_label": ["Finish", "Cancel"],
                    "buzzer_sound": "beep",
                }
                if self._mag_calibration_dialog_active
                else {"title": "Mag calibration is unavailable.", "button_num": 1}
            )
        if calibration := msg.get("motion_calibration"):
            sensor_i2c = self.sensor.sensor_i2c
            update_calibration = (
                sensor_i2c.update_gyro_calibration_state
                if calibration == "Gyro"
                else sensor_i2c.update_pitch_roll_calibration_state
            )
            if not sensor_i2c.do_stationary_calibration and update_calibration(
                show_popup=False
            ):
                self._motion_calibration_dialog = calibration
            else:
                msg = {
                    "title": f"{calibration} calibration is unavailable.",
                    "button_num": 1,
                }
        self.display_dialog = True

        title_raw = msg.get("title", "")
        title_preview = str(title_raw).replace("\n", " ")
        if len(title_preview) > 80:
            title_preview = title_preview[:80] + "..."

        self.stack_widget_current_index = self._resolve_dialog_return_index(
            self.stack_widget.currentIndex()
        )
        app_logger.debug(
            "[DIALOG] show "
            f"title={title_preview!r}, button_num={msg.get('button_num', 0)}, "
            f"stack_index={self.stack_widget.currentIndex()}, "
            f"return_index={self.stack_widget_current_index}, "
            f"dual_mode={self.dual_mode}"
        )
        self._dialog.configure(msg, self.close_dialog)
        self._dialog.show(self.stack_widget_current_index)

    def change_dialog(self, title=None, button_label=None):
        if title:
            self._dialog.change_title(title)
        if button_label:
            self._dialog.change_button_label(button_label)

    def dialog_exists(self):
        if self._dialog is None or self._dialog.background is None:
            return False
        return self._dialog.background.isVisible()

    def close_dialog(self, index):
        if self._axis_diagnostics_session is not None:
            self._axis_diagnostics_session = None
            self.sensor.sensor_i2c.axis_test = None
        if self._mag_calibration_dialog_active:
            self._mag_calibration_dialog_active = False
            self.sensor.sensor_i2c.finish_mag_calibration("cancelled")
        if self._motion_calibration_dialog is not None:
            calibration = self._motion_calibration_dialog
            self._motion_calibration_dialog = None
            sensor_i2c = self.sensor.sensor_i2c
            if calibration == "Gyro" and sensor_i2c.do_gyro_calibration:
                sensor_i2c.update_gyro_calibration_state(show_popup=False)
            elif calibration == "Tilt" and sensor_i2c.do_pitch_roll_calibration:
                sensor_i2c.update_pitch_roll_calibration_state(show_popup=False)
        current_index = self.stack_widget.currentIndex()
        resolved_index = self._resolve_dialog_return_index(index)
        app_logger.debug(
            "[DIALOG] close "
            f"requested_index={index}, resolved_index={resolved_index}, "
            f"current_index={current_index}"
        )
        self.stack_widget.setCurrentIndex(resolved_index)
        self._dialog.hide()
        self.display_dialog = False
        self.msg_event.set()
