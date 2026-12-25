import asyncio
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from time import monotonic

from gadgetbridge_rpi_link import (
    F_BYTE_MARKER,
    L_BYTE_MARKER,
    RX_CHARACTERISTIC_UUID,
    SERVICE_UUID,
    TX_CHARACTERISTIC_UUID,
    FindDeviceEvent,
    GadgetbridgeEvent,
    GadgetbridgeProtocol,
    GadgetbridgeSession,
    GpsActiveQueryEvent,
    GpsFixEvent,
    HttpResponseEvent,
    NavigationEvent,
    NotificationAddEvent,
    NotificationRemoveEvent,
    NotificationUpdateEvent,
    ParseErrorEvent,
    SetTimeEvent,
    UnknownGBEvent,
    UnknownRawEvent,
)

from modules.app_logger import app_logger
from modules.sensor.ble.discovery import get_ble_discovery_coordinator
from modules.sensor.gps.android import apply_android_location
from modules.utils.time import is_recording_active, set_time


class GadgetbridgeService:
    ANDROID_VOICE_COMMAND_ACTION = "android.intent.action.VOICE_COMMAND"
    ANDROID_ACTIVITY_NEW_TASK_FLAG = "FLAG_ACTIVITY_NEW_TASK"
    TERMUX_RUN_COMMAND_ACTION = "com.termux.RUN_COMMAND"
    TERMUX_RUN_COMMAND_CLASS = "com.termux.app.RunCommandService"
    TERMUX_RUN_COMMAND_PATH_EXTRA = "com.termux.RUN_COMMAND_PATH"
    TERMUX_RUN_COMMAND_BACKGROUND_EXTRA = "com.termux.RUN_COMMAND_BACKGROUND"

    _ASYNC_SESSION_METHODS = {
        "download_http_file",
        "download_http_files",
        "download_http_text_sample",
        "request_http",
        "request_http_json",
    }
    _SYNC_SESSION_METHODS = {
        "send_intent",
        "send_message",
    }

    service_uuid = SERVICE_UUID
    rx_characteristic_uuid = RX_CHARACTERISTIC_UUID
    tx_characteristic_uuid = TX_CHARACTERISTIC_UUID

    def __init__(
        self,
        product,
        sensor,
        gui,
        init_statuses=False,
        adapter_name=None,
        ble_sensor=None,
        server_factory=None,
    ):
        init_statuses = init_statuses or []
        self.product = product
        self.sensor = sensor
        self.gui = gui
        self.adapter_name = adapter_name
        self.ble_sensor = ble_sensor
        self.server_factory = server_factory
        self.status = False
        self.gps_status = False
        self.auto_connect_gps = False
        self.server = None
        self.bus = None
        self.protocol = GadgetbridgeProtocol()
        self.session = GadgetbridgeSession(
            sender=self._send_message,
            protocol=self.protocol,
        )
        self.termux_command = None
        self.logger = app_logger
        self._startup_task = None
        self._nav_message_cache = None
        self._gps_update_lock = None
        self._set_time_task = None

        if init_statuses and init_statuses[0]:
            self.auto_connect_gps = init_statuses[1]
            self.logger.info(
                "[GB] auto-start requested: "
                f"product={self.product!r}, gps={self.auto_connect_gps}"
            )
            self._startup_task = asyncio.create_task(self.on_off_uart_service())
            self._startup_task.add_done_callback(self._log_startup_task_result)

    def _log_startup_task_result(self, task):
        try:
            status = task.result()
        except asyncio.CancelledError:
            self.logger.debug("[GB] auto-start cancelled")
        except Exception:
            self.logger.exception("[GB] auto-start failed")
        else:
            self.logger.info(f"[GB] auto-start completed: status={status}")

    async def quit(self):
        if self._startup_task is not None and not self._startup_task.done():
            self._startup_task.cancel()
            await asyncio.gather(self._startup_task, return_exceptions=True)
        if self.status:
            self.status = False
            await self._stop_server()

    def _send_message(self, value):
        if self.server is None:
            raise RuntimeError("Gadgetbridge UART service is not started")
        return self.server.send(value)

    def start_termux_voice_command(self):
        if not self.termux_command:
            self.logger.warning("[GB] Termux command is not configured")
            return None
        self._ensure_uart_enabled()
        return self.session.send_intent(
            self.TERMUX_RUN_COMMAND_ACTION,
            target="service",
            package="com.termux",
            class_name=self.TERMUX_RUN_COMMAND_CLASS,
            extra={
                self.TERMUX_RUN_COMMAND_PATH_EXTRA: self.termux_command,
                self.TERMUX_RUN_COMMAND_BACKGROUND_EXTRA: True,
            },
        )

    def start_google_assistant(self):
        self._ensure_uart_enabled()
        return self.session.send_intent(
            self.ANDROID_VOICE_COMMAND_ACTION,
            flags=[self.ANDROID_ACTIVITY_NEW_TASK_FLAG],
        )

    def _ensure_uart_enabled(self):
        if not self.status:
            raise RuntimeError("Gadgetbridge UART service is disabled")

    def __getattr__(self, name):
        if name in self._ASYNC_SESSION_METHODS:
            method = getattr(self.session, name)

            async def async_session_method(*args, **kwargs):
                self._ensure_uart_enabled()
                return await method(*args, **kwargs)

            return async_session_method

        if name in self._SYNC_SESSION_METHODS:
            method = getattr(self.session, name)

            def session_method(*args, **kwargs):
                self._ensure_uart_enabled()
                return method(*args, **kwargs)

            return session_method

        raise AttributeError(f"{type(self).__name__!s} has no attribute {name!r}")

    async def show_gadgetbridge_download(
        self,
        url,
        output_dir="tmp",
        save_name=None,
        binary=True,
        timeout=600,
    ):
        try:
            self._ensure_uart_enabled()
            output_path = Path(output_dir)
            output_path.mkdir(parents=True, exist_ok=True)
            if save_name is None:
                save_name = (
                    "gadgetbridge_http_test_"
                    f"{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                )
            save_path = output_path / save_name
            await self.session.download_http_file(
                url,
                save_path,
                headers={"User-Agent": self.gui.config.G_USER_AGENT},
                timeout=timeout,
                binary=binary,
            )
        except Exception as exc:
            self.logger.error(f"Gadgetbridge HTTP test error: {exc!r}")
            return None

        result = str(save_path)
        self.logger.debug(f"[GB][HTTP][TEST] result: {result!r}")
        return result

    @classmethod
    def _format_received_message_for_log(cls, message_str):
        message_str = message_str.lstrip(chr(F_BYTE_MARKER)).rstrip(chr(L_BYTE_MARKER))

        if len(message_str) <= 512:
            return message_str

        if '"t":"http"' in message_str or 't:"http"' in message_str:
            return f"[GB][HTTP][RX] len={len(message_str)}, payload omitted"

        return f"{message_str[:256]}... (truncated, len={len(message_str)})"

    def _log_http_response_event(self, event):
        pending = getattr(self.session, "_http_pending", {})
        request_id = str(event.request_id) if event.request_id is not None else None
        pending_status = "pending" if request_id in pending else "no-pending"
        response = event.response
        if isinstance(response, bytes | bytearray):
            response_info = f"type=bytes, len={len(response)}"
        elif isinstance(response, str):
            response_info = f"type=str, len={len(response)}"
        elif response is None:
            response_info = "type=None, len=0"
        else:
            response_info = f"type={type(response).__name__}"

        log_message = (
            f"[GB][HTTP][RX] id={request_id!r}, {pending_status}, "
            f"error={event.error!r}, {response_info}"
        )
        if event.error:
            self.logger.warning(log_message)
        else:
            self.logger.debug(log_message)

    def rx_characteristic(self, value, options=None):
        del options
        self._dispatch_events(self.protocol.feed_rx(bytes(value)))

    async def on_off_uart_service(self):
        self.status = not self.status

        if not self.status:
            await self._stop_server()
            self.logger.info("[GB] Gadgetbridge UART service stopped")
            return self.status

        try:
            self.logger.info(
                f"[GB] starting Gadgetbridge UART service: product={self.product!r}"
            )
            factory = self.server_factory
            if factory is None:
                from gadgetbridge_rpi_link.bluez import BluezGadgetbridgeUartServer

                factory = BluezGadgetbridgeUartServer
            self.server = factory(
                product=self.product,
                on_event=self._handle_event,
                protocol=self.protocol,
            )
            async with AsyncExitStack() as stack:
                if self.server_factory is not None:
                    await self.server.start()
                else:
                    await self._start_native_server(stack)
            self.bus = self.server.bus
        except Exception:
            self.status = False
            if self.server is not None:
                await self.server.stop()
            self.server = None
            self.bus = None
            raise
        self.logger.info("[GB] Gadgetbridge UART service started")
        return self.status

    async def _start_native_server(self, stack):
        if self.ble_sensor is not None and self.adapter_name is not None:
            await stack.enter_async_context(self.ble_sensor.paused_zwift_click_v2())
        await stack.enter_async_context(
            get_ble_discovery_coordinator(self.adapter_name).paused()
        )
        await self._start_server()

    async def _start_server(self):
        from bluez_peripheral.advert import Advertisement
        from bluez_peripheral.agent import NoIoAgent
        from bluez_peripheral.util import Adapter, get_message_bus

        if self.adapter_name is None:
            await self.server.start()
            return

        bus = await get_message_bus()
        self.server.bus = bus
        path = f"/org/bluez/{self.adapter_name}"
        adapter = Adapter(
            bus.get_proxy_object(
                "org.bluez", path, await bus.introspect("org.bluez", path)
            )
        )
        await self.server.service.register(bus, adapter=adapter)
        agent = NoIoAgent()
        await agent.register(bus)
        name = getattr(self.server, "advertised_name", self.product)
        # A single persistent advertisement does not need BlueZ's rotation timer.
        self.server.advert = Advertisement(
            name,
            [SERVICE_UUID],
            0,
            timeout=0,
            duration=0,
        )
        await self.server.advert.register(bus, adapter)

    async def _stop_server(self):
        if self.server is not None:
            await self.server.stop()
            self.server = None
            self.bus = None
            return

        if self.bus is not None:
            self.bus.disconnect()
            self.bus = None

    def on_off_gadgetbridge_gps(self):
        next_status = not self.gps_status
        try:
            self._ensure_uart_enabled()
            self.logger.info(f"[GB][GPS] send gps_power: status={next_status}")
            self.session.gps_power(next_status)
        except Exception as exc:
            self.logger.error(
                "[GB] failed to toggle Gadgetbridge GPS: "
                f"{type(exc).__name__}: {exc!r}"
            )
            return self.gps_status

        self.gps_status = next_status
        return self.gps_status

    def decode_message(self, raw_message: str):
        self._dispatch_events(self.protocol.parse_text(raw_message))

    def _dispatch_events(self, events):
        for event in events:
            raw_text = getattr(event, "raw_text", "")
            if raw_text:
                self.logger.debug(
                    "Received message: "
                    f"{self._format_received_message_for_log(raw_text)}"
                )
            self._handle_event(event)

    def _handle_event(self, event: GadgetbridgeEvent):
        if isinstance(event, HttpResponseEvent):
            self._log_http_response_event(event)

        self.session.handle_event(event)

        if isinstance(event, NotificationAddEvent | NotificationUpdateEvent):
            self._show_notification(event)
        elif isinstance(event, NotificationRemoveEvent):
            self._remove_notification(event)
        elif isinstance(event, FindDeviceEvent) and event.active:
            self._show_find_device_dialog(event)
        elif isinstance(event, GpsFixEvent):
            asyncio.create_task(self._update_sensor_gps(event, monotonic()))
        elif isinstance(event, GpsActiveQueryEvent):
            if self.auto_connect_gps:
                self.logger.info("[GB][GPS] active query received; request GPS ON")
                self.auto_connect_gps = False
                self._call_gps_power_soon()
            else:
                self.logger.debug("[GB][GPS] active query received; auto GPS disabled")
        elif isinstance(event, NavigationEvent):
            self._handle_navigation(event)
        elif isinstance(event, SetTimeEvent):
            received_at = monotonic()
            self.logger.info(f"[GB] setTime received: utc={event.utc_time.isoformat()}")
            self._set_system_time(event, received_at=received_at)
        elif isinstance(event, ParseErrorEvent):
            self.logger.error(
                "[GB] failed to parse message: "
                f"{event.error}; raw={event.raw_text!r}"
            )
        elif isinstance(event, UnknownGBEvent):
            self.logger.warning(f"[GB] unknown message received: {event.raw!r}")
        elif isinstance(event, UnknownRawEvent):
            self.logger.warning(f"{event.raw_text} unknown message received")

    def _call_gps_power_soon(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.on_off_gadgetbridge_gps()
            return
        loop.call_soon(self.on_off_gadgetbridge_gps)

    def _show_notification(self, event):
        if event.title or event.body:
            self.gui.show_message(event.title, event.body, limit_length=True)

    def _remove_notification(self, event):
        app_logger.debug(f"[GB][NOTIFY] remove notification: id={event.id!r}")

    def _show_find_device_dialog(self, _event):
        self.gui.show_dialog_ok_only(fn=None, title="Gadgetbridge")

    async def _update_sensor_gps(self, event, received_at):
        sensor = self.sensor
        if sensor is None:
            return
        if self._gps_update_lock is None:
            self._gps_update_lock = asyncio.Lock()

        async with self._gps_update_lock:
            values = {
                "latitude_deg": event.lat,
                "longitude_deg": event.lon,
                "altitude_m": event.alt_m,
                "speed_m_s": event.speed_mps,
                "bearing_deg": event.course_deg,
                # Gadgetbridge's wire field contains Android accuracy in meters.
                "horizontal_accuracy_m": event.raw.get("hdop"),
                "used_satellites": event.satellites,
                "utc_time_ms": event.raw.get("time"),
            }
            await apply_android_location(
                sensor,
                values,
                timestamp=datetime.now(),
                received_at=received_at,
                source="gadgetbridge",
            )

    def _handle_navigation(self, event):
        if self._has_active_course():
            return

        cache_key = (event.action, event.distance_text, event.instruction)
        if cache_key == self._nav_message_cache:
            return
        self._nav_message_cache = cache_key

        if event.should_clear:
            self.gui.clear_external_instruction()
            app_logger.debug(
                "[GB][NAV] clear instruction: "
                f"action={event.action!r}, distance={event.distance_text!r}, "
                f"instr={event.instruction!r}"
            )
            return

        self.gui.set_external_instruction(event.turn_type, event.distance_m)
        app_logger.debug(
            "[GB][NAV] update instruction: "
            f"action={event.action!r}, distance={event.distance_text!r}, "
            f"instr={event.instruction!r}, turn_type={event.turn_type!r}, "
            f"distance_m={event.distance_m:.1f}"
        )

    def _has_active_course(self):
        try:
            return bool(self.gui.config.logger.course.is_set)
        except Exception:
            return False

    def _set_time_skip_reason(self):
        config = getattr(self.gui, "config", None)
        if is_recording_active(config):
            return "while recording is active"
        logger = getattr(config, "logger", None)
        if logger is not None and logger.values.get("start_time") is not None:
            return "while an open ride exists"
        if getattr(self.sensor, "is_time_modified", False) or getattr(
            self.sensor, "_utc_time_confirmed", False
        ):
            return "because GNSS already synced time"
        return None

    def _can_set_system_time(self):
        return self._set_time_skip_reason() is None

    def _set_system_time(self, event, *, received_at=None):
        reason = self._set_time_skip_reason()
        if reason is not None:
            self.logger.info("[GB] setTime skipped %s", reason)
            return False
        iso_time = event.utc_time.isoformat()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return set_time(
                iso_time,
                received_monotonic=received_at,
                allow_check=self._can_set_system_time,
            )
        task = self._set_time_task
        if task is not None and not task.done():
            return False
        self._set_time_task = asyncio.create_task(
            asyncio.to_thread(
                set_time,
                iso_time,
                received_monotonic=received_at,
                allow_check=self._can_set_system_time,
            )
        )
        return True
