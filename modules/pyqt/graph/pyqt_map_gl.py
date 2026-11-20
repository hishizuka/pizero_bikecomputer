"""Small QWidget page for the shared GPU map, with CPU image composition."""

import asyncio
import signal

from modules.display.sharp_presenter import presenter_paths
from modules.qt._qt_qtwidgets import QtCore, QtGui, QtWidgets
from modules.app_logger import app_logger
from modules.qt.qt_map import MapController, MapImage
from modules.pyqt.components.map_hud_label import MapHudLabel
from .pyqt_map_button import (
    LockButton,
    ZoomInButton,
    ZoomOutButton,
    create_map_controls,
)


class GpuMapWidget(QtWidgets.QWidget):

    def __init__(self, parent, config):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_NoSystemBackground)
        self.controller = MapController(config, self)
        self.output = MapImage()
        self.image = QtGui.QImage()
        self.presenter = None
        self._prepared_presenter = None
        self._presenter_close = None
        self.presenter_failed = False
        self.render_pending = False
        self._warming_up = False
        self.capturing_overlay = False
        self._overlay_timer = QtCore.QTimer(self)
        self._overlay_timer.setSingleShot(True)
        self._overlay_timer.timeout.connect(self._render)
        self._render_timer = QtCore.QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._render_timer.timeout.connect(self._render)
        self.use_presenter = (
            config.G_USE_PYQT_GPU_MAP_PRESENTER
            and config.G_IS_RASPI
            and config.G_DISPLAY_PARAM["USE_DRM"]
            and not config.show_button_box
            and all(path.exists() for path in presenter_paths().values())
        )
        self._drag = None
        self.buttons = [LockButton(self), ZoomInButton(self), ZoomOutButton(self)]
        self.buttons[0].clicked.connect(self.controller.toggleFollow)
        self.buttons[1].clicked.connect(lambda: self.controller.zoom(1))
        self.buttons[2].clicked.connect(lambda: self.controller.zoom(-1))
        self.controls_layout = QtWidgets.QGridLayout(self)
        self.controls_layout.setContentsMargins(0, 0, 0, 0)
        self.controls_layout.setSpacing(0)
        controls = dict(zip(("lock", "zoomup", "zoomdown"), self.buttons))
        (
            self.button_group_left,
            self.button_group_right,
            self.time_button_group,
        ) = create_map_controls(
            self,
            self.controls_layout,
            controls,
            self.controller,
            self.controller.hasRouteSearch,
        )
        self.route_button = controls.get("go")
        self.layer_button = controls["layers"]
        self.time_buttons = [controls["prev_time"], controls["next_time"]]
        self.hud_overlay = MapHudLabel(self)
        self.fixed_hud = {
            kind: MapHudLabel(self) for kind in ("scale", "attribution", "legend")
        }
        self.controller.followingChanged.connect(self._update_lock)
        self.controller.frameReady.connect(self._render)
        self.controller.errorChanged.connect(self.update)
        self._update_lock()
        config.map.register(self.controller)
        if self.use_presenter:
            if config.gui.status_bar is not None:
                config.gui.status_bar.changed.connect(
                    self._render
                )
            config.gui._dialog.changed.connect(self._overlay_timer.start)

    @property
    def lock_status(self):
        return self.controller.following

    def _update_lock(self):
        self.buttons[0].change_status(self.controller.following)
        if self.route_button is not None:
            self.route_button.setEnabled(self.controller.canSearchRoute)

    def _pan(self, dx, dy):
        ratio = self.devicePixelRatioF()
        self.controller.pan(dx * ratio, dy * ratio)

    def start(self):
        self.controller.setActive(True)

    def stop(self):
        self._drag = None
        self._overlay_timer.stop()
        self._render_timer.stop()
        self.render_pending = False
        self.controller.setActive(False)
        if self.presenter is not None:
            self.presenter.stop()
            self.presenter = None
        self.output.close()
        self.image = QtGui.QImage()
        self.hud_overlay.clear()
        for label in self.fixed_hud.values():
            label.clear()
            label.hide()

    async def close_map(self):
        self.stop()
        self._close_prepared_presenter()
        if self._presenter_close is not None:
            try:
                await asyncio.wrap_future(self._presenter_close)
            except Exception:
                app_logger.exception("Could not close GPU map presenter")
        await self.controller.close()

    def showEvent(self, event):
        if self._warming_up:
            super().showEvent(event)
            return
        self._resize_map()
        self.start()
        super().showEvent(event)

    def hideEvent(self, event):
        if not self._warming_up:
            self.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        if self.presenter is not None:
            self.presenter.stop()
            self.presenter = None
        self._resize_map()
        self._layout_controls()
        super().resizeEvent(event)

    def _layout_controls(self):
        self.button_group_left.setVisible(self.controller.pointerControls)
        self.button_group_right.setVisible(self.controller.pointerControls)
        self.layer_button.setEnabled(self.controller.hasOverlays)
        self.time_button_group.setVisible(self.controller.hasTimes)
        if self.route_button is not None:
            self.route_button.setEnabled(self.controller.canSearchRoute)

    def _resize_map(self):
        ratio = self.devicePixelRatioF()
        size = self.size() * ratio
        self.controller.resize(size.width(), size.height(), ratio)

    def _close_prepared_presenter(self):
        if self._prepared_presenter is not None:
            self._presenter_close = self._prepared_presenter.close()
            self._prepared_presenter = None

    def prepare_presenter(self, *, warm_up=False):
        if not self.use_presenter or self.presenter_failed:
            return
        gui = self.controller.session.config.gui
        root = gui.root_widget
        ratio = self.devicePixelRatioF()
        width, height = round(root.width() * ratio), round(root.height() * ratio)
        if width <= 0 or height <= 0:
            return
        prepared = self._prepared_presenter
        if prepared is not None:
            if (prepared.width, prepared.height) == (width, height):
                return
            self._close_prepared_presenter()
        try:
            from .pyqt_map_presenter import ThreadedPresentedMap

            prepared = ThreadedPresentedMap(
                width, height, self, previous_close=self._presenter_close
            )
            prepared.buffer_available.connect(
                lambda: self._render(True)
            )
            prepared.failed.connect(lambda exc: self._presenter_error(prepared, exc))
            self._prepared_presenter = prepared
            if warm_up:
                status_height = gui.status_bar.height() if gui.status_bar else 0
                self.resize(root.width(), root.height() - status_height)
                self._resize_map()
                frame = self.controller.prepare_frame()
                self._warm_up_presenter(prepared, frame, status_height, ratio)
        except Exception:
            self._close_prepared_presenter()
            self.presenter_failed = True
            app_logger.exception("PyQt GPU map preparation failed; using QImage")

    def _warm_up_presenter(self, presenter, frame, status_height, ratio):
        # Initialize visible child widgets while suppressing tile requests.
        hidden = self.isHidden()
        self._warming_up = True
        try:
            if hidden:
                self.show()
            self._update_controls_and_hud()
            self.controls_layout.activate()
            overlay = self._overlay_image(full_screen=True)
        finally:
            if hidden:
                self.hide()
            self._warming_up = False
        presenter.warm_up(frame, overlay, (0, round(status_height * ratio)))

    def event(self, event):
        result = super().event(event)
        if event.type() == QtCore.QEvent.Type.DevicePixelRatioChange:
            self._resize_map()
        return result


    def _render(self, retry=False):
        if retry and not self.render_pending:
            return
        self.render_pending = False
        fallback = False
        try:
            if self.controller.frame is None or not self.isVisible():
                return
            view = self.controller.frame.snapshot.view
            ratio = self.devicePixelRatioF()
            if (view.width, view.height) != (
                round(self.width() * ratio),
                round(self.height() * ratio),
            ):
                return
            if self.use_presenter and not self.presenter_failed:
                if self._render_timer.isActive():
                    return
                config = self.controller.session.config
                if (
                    hasattr(signal, "getitimer")
                    and config.G_STOPWATCH_STATUS == "START"
                ):
                    # QWidget painting stays on the GUI thread. Leave time for
                    # the logger's 1 Hz alarm and its queued record callback.
                    remaining, period = signal.getitimer(signal.ITIMER_REAL)
                    if 0 < remaining < 0.20:
                        self._render_timer.start(round(remaining * 1000) + 15)
                        return
                    if period and period - remaining < 0.025:
                        self._render_timer.start(25)
                        return
            # Hidden stacked pages still have provisional sizes when start() runs.
            if self.presenter is None and self.use_presenter:
                self.prepare_presenter()
                if self._prepared_presenter is not None:
                    self.presenter = self._prepared_presenter
                    self.presenter.start()
                    app_logger.debug(
                        "PyQt GPU map Sharp presenter enabled: %dx%d",
                        self.presenter.width,
                        self.presenter.height,
                    )
            if self.presenter is not None and self.presenter.busy:
                self.render_pending = True
                return
            self._update_controls_and_hud()
            if self.presenter is not None:
                root = self.controller.session.config.gui.root_widget
                position = self.mapTo(root, QtCore.QPoint())
                overlay = self._overlay_image()
                if not self.presenter.render(
                    self.controller.frame,
                    overlay,
                    (round(position.x() * ratio), round(position.y() * ratio)),
                ):
                    self.render_pending = True
                    return
            else:
                self.image = self.output.render(self.controller.frame)
                self.update()
        except Exception as exc:
            app_logger.exception("GPU map rendering failed")
            if self.presenter is not None:
                self._close_prepared_presenter()
                self.presenter = None
                self.presenter_failed = True
                fallback = True
            else:
                self.controller.set_error(str(exc))
                self.controller.setActive(False)
                self.output.close()
        if fallback:
            self._render()

    def _presenter_error(self, presenter, error):
        if presenter is not self._prepared_presenter:
            return
        app_logger.error("GPU map rendering failed", exc_info=error)
        self._close_prepared_presenter()
        self.presenter = None
        self.presenter_failed = True
        self._render()

    def _update_controls_and_hud(self):
        for button, enabled in zip(
            self.time_buttons,
            (self.controller.hasPreviousTime, self.controller.hasNextTime),
        ):
            button.setEnabled(enabled)
        self._layout_controls()
        for kind, label in self.fixed_hud.items():
            part = self.controller.hud.fixed_parts.get(kind)
            label.setVisible(part is not None)
            if part is not None:
                image, pos = part
                label.set_image(image)
                label.move(pos.toPoint())
                label.raise_()
        self.hud_overlay.set_image(self.controller.hud.instruction_image)
        self.hud_overlay.setGeometry(
            self.controller.hud.instruction_rect.toAlignedRect()
        )
        self.hud_overlay.raise_()
        self.hud_overlay.show()

    def _overlay_image(self, *, full_screen=False):
        ratio = self.devicePixelRatioF()
        root, status_bar, background = self, None, None
        if full_screen or self.presenter is not None:
            gui = self.controller.session.config.gui
            root, status_bar = gui.root_widget, gui.status_bar
            if gui._dialog is not None:
                background = gui._dialog.background
        image = QtGui.QImage(
            round(root.width() * ratio),
            round(root.height() * ratio),
            QtGui.QImage.Format.Format_RGBA8888,
        )
        image.setDevicePixelRatio(ratio)
        image.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(image)
        self.capturing_overlay = True
        try:
            self.render(painter, self.mapTo(root, QtCore.QPoint()))
            if status_bar is not None:
                status_bar.render(painter, status_bar.mapTo(root, QtCore.QPoint()))
            if background is not None and background.isVisible():
                # Draw sibling popup children without filling the map background.
                background.render(
                    painter,
                    background.mapTo(root, QtCore.QPoint()),
                    QtGui.QRegion(),
                    QtWidgets.QWidget.RenderFlag.DrawChildren,
                )
        finally:
            self.capturing_overlay = False
            painter.end()
        return image

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        if not self.capturing_overlay:
            painter.fillRect(self.rect(), QtCore.Qt.GlobalColor.white)
            painter.drawImage(self.rect(), self.image)
        painter.drawImage(self.rect(), self.controller.hud_image)
        if self.controller.error:
            painter.drawText(
                self.rect(),
                int(QtCore.Qt.AlignmentFlag.AlignCenter),
                "地図を描画できません\n" + self.controller.error,
            )

    def mousePressEvent(self, event):
        if (
            event.button() == QtCore.Qt.MouseButton.LeftButton
            and not self.controller.following
        ):
            self._drag = event.position()

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            if self.controller.following:
                self._drag = None
                return
            delta = event.position() - self._drag
            self._drag = event.position()
            self._pan(delta.x(), delta.y())

    def mouseReleaseEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            self._drag = None

    def wheelEvent(self, event):
        if self.controller.following:
            event.ignore()
        else:
            self.controller.wheelZoom(event.angleDelta().y())
            event.accept()
