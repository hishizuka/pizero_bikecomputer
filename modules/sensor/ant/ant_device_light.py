import array
import asyncio
import threading
from dataclasses import dataclass

from modules.app_logger import app_logger
from modules.sensor.light_control import LightControlState

from . import ant_device


@dataclass(eq=False, slots=True)
class _PendingSetting:
    mode: str
    payload: array.array
    response: asyncio.Event | None = None
    sent: bool = False


class ANT_Device_Light(ant_device.ANT_Device):
    # Control a paired light directly (Bike Lights 5.6), without a shared network.
    ant_config = {
        "interval": (4084, 8168, 16336),  # 4084 for 8.02Hz / 8168 / 16336 / 32672
        "type": 0x23,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    metadata_pages = (0x50, 0x51, 0x13)
    battery_page = 0x13
    # Bike Lights profile Rev 2.0 (section 5.4.1) suggests retrying a command
    # (using the same sequence number) if the sequence number in Data Page 1
    # does not match the sequence number that was sent.
    light_retry_timeout = 1.0  # [s]
    auto_light_min_duration = 5  # [s]
    controller_id = 0x5A

    flare_rt_model = (81, 1)
    sr_mini_model = (115, 30)
    light_profiles = {
        flare_rt_model: (
            "FLASH_LOW",
            {
                "OFF": 0,
                "STEADY_HIGH": 1,  # 4.5 hours
                "STEADY_MID": 5,  # 13.5 hours
                "FLASH_HIGH": 7,  # 6 hours
                "FLASH_MID": 8,  # 12 hours
                "FLASH_LOW": 63,  # 15 hours
            },
        ),
        sr_mini_model: (
            "CUSTOM",
            {
                "OFF": 0,
                "STEADY_HIGH": 2,
                "STEADY_MID": 3,
                "DAY_FLASH": 7,
                "NIGHT_FLASH": 6,
                "CUSTOM": 63,
                "COMET_FLASH": 62,
                "WATERFALL_FLASH": 61,
            },
        ),
    }

    battery_levels = {
        0x00: "Not Use",
        0x01: "New/Full",
        0x02: "Good",
        0x03: "OK",
        0x04: "Low",
        0x05: "Critical",
        0x06: "Charging",
        0x07: "Invalid",
    }

    def init_value(self):
        self.state_lock = threading.RLock()
        self.light_model = self.flare_rt_model
        default_mode, modes = self.light_profiles[self.flare_rt_model]
        # Keep the existing button and automatic-light requests across models.
        self.light_control = LightControlState(
            modes,
            default_mode,
            auto_min_duration=self.auto_light_min_duration,
        )
        self._pending_light_setting = None
        self.page_34_count = 0
        self._light_index = 0
        self._send_task = None
        super().init_value()

    def setup_channel_extra(self):
        # All light control messages go through a single queue/loop to keep
        # ordering and sequence numbers consistent.
        self.send_queue = asyncio.Queue()
        self._send_task = asyncio.create_task(self.send_worker())

    def _queue_send(self, payload, pending=None):
        """Enqueue payload on the configured event loop in a thread-safe way."""
        item = payload if pending is None else pending
        self.config.loop.call_soon_threadsafe(self.send_queue.put_nowait, item)

    def _send_queued(self, pending):
        # Check in the executor too: a command can become obsolete while waiting.
        with self.send_lock:
            with self.state_lock:
                if self._pending_light_setting is not pending:
                    return
                # The light index or model may have been discovered since queuing.
                payload = pending.payload
                code = self._light_mode_code(pending.mode)
                if (payload[1], payload[6]) != (self._light_index, code):
                    payload = pending.payload = payload[:]
                    payload[1], payload[6] = self._light_index, code
                pending.sent = True
            self._send_acknowledged(payload)

    async def send_worker(self):
        while True:
            item = await self.send_queue.get()
            if item is None:
                self.send_queue.task_done()
                break
            try:
                if not isinstance(item, _PendingSetting):
                    sent = await self.send_acknowledged(item)
                    if not sent and not self._closing and self.is_transport_available():
                        app_logger.error(
                            "ANT+ light acknowledged_data retry exhausted: [%s]",
                            bytes(item).hex(" "),
                        )
                    continue
                pending = item
                with self.state_lock:
                    if self._pending_light_setting is not pending:
                        continue
                    response = pending.response = asyncio.Event()
                for attempt in range(self.ack_retry_max):
                    try:
                        # openant waits for a radio event; keep it off the UI loop.
                        await asyncio.to_thread(self._send_queued, pending)
                    except Exception as exc:
                        app_logger.warning("ANT+ light send failed: %s", exc)

                    with self.state_lock:
                        if self._pending_light_setting is not pending:
                            break
                    # ACK loss and missing state share one total send budget.
                    try:
                        await asyncio.wait_for(
                            response.wait(), self.light_retry_timeout
                        )
                    except TimeoutError:
                        pass
                    with self.state_lock:
                        if self._pending_light_setting is not pending:
                            break
                        if attempt + 1 == self.ack_retry_max:
                            self._finish_pending_setting("failed")
                            app_logger.error(
                                "ANT+ light command retry exhausted: %s",
                                pending.mode,
                            )
                        else:
                            app_logger.warning(
                                "ANT+ light command unconfirmed (attempt %s/%s): %s",
                                attempt + 1,
                                self.ack_retry_max,
                                pending.mode,
                            )
            finally:
                self.send_queue.task_done()

    def _finish_pending_setting(self, status):
        with self.state_lock:
            pending = self._pending_light_setting
            self._pending_light_setting = None
            self.values["command_status"] = status
            if pending is not None and pending.response is not None:
                self.config.loop.call_soon_threadsafe(pending.response.set)

    def reset_value(self):
        with self.state_lock:
            self.light_control.reset(self.config.G_AUTO_LIGHT)
            self.values["pre_light_mode"] = None
            self._sync_light_control_values()
            self._finish_pending_setting("idle")
            self.values["actual_light_mode"] = None
        super().reset_value()

    def close_extra(self):
        self._finish_pending_setting("idle")
        try:
            if self.values["pre_light_mode"] not in (None, "OFF"):
                # Turn off our beam without dismantling another controller's network.
                self.page_34_count = (self.page_34_count + 1) % 256
                self.channel.send_acknowledged_data_with_retry(
                    self._build_light_setting_payload("OFF", self.page_34_count),
                    retry_max=self.ack_retry_max,
                )
        finally:
            if self.ant_state == "quit":
                self._stop_workers()
            self.reset_value()

    def _stop_workers(self):
        with self.state_lock:
            self._finish_pending_setting("idle")
            task, self._send_task = self._send_task, None
            if task is not None and not task.done():
                self.config.loop.call_soon_threadsafe(self.send_queue.put_nowait, None)

    def delete(self):
        self._closing = True
        self._stop_workers()
        super().delete()

    def get_light_mode(self, mode_number):
        _, modes = self.light_profiles[self.light_model]
        for mode, number in modes.items():
            if number == mode_number:
                return mode

    def on_data(self, data):
        page = data[0]
        if page == 0x01:
            if data[1] not in (0, 1):
                return
            mode_number = data[6] >> 2
            seq_no = data[4]
            with self.state_lock:
                mode = self.get_light_mode(mode_number)
                self._light_index = data[1]
                self.values["actual_light_mode"] = mode
                self.values["battery_status"] = self.battery_levels[
                    (data[2] >> 5) & 0b111
                ]
                pending = self._pending_light_setting
                if pending is None or data[1] != pending.payload[1]:
                    return
                mode_matches = mode_number == (pending.payload[6] >> 2)
                if self.light_model == self.sr_mini_model and seq_no == 0xFF:
                    # SR mini can report the new mode without echoing the sequence.
                    if pending.sent and mode_matches:
                        self._finish_pending_setting("success")
                elif seq_no == pending.payload[3]:
                    # A matching sequence confirms receipt, even if another
                    # controller changed the mode (Bike Lights 5.4.1).
                    if not mode_matches:
                        app_logger.warning(
                            "ANT+ light command observed but state mismatch: "
                            f"requested={pending.mode}, actual={mode}, "
                            f"seq_no={seq_no}"
                        )
                    self._finish_pending_setting(
                        "success" if mode_matches else "state_mismatch"
                    )
        elif page == 0x13 and data[1] == self._light_index and data[2] & 0x07 == 0:
            self.values["battery_percentage"] = (
                data[7] if data[7] <= 100 else self.config.G_SENSOR_NULLVALUE
            )
        elif page in (0x50, 0x51) and not self.values["stored_page"][page]:
            with self.state_lock:
                self.set_common_info_page(data)
                if page == 0x50:
                    model = self.values["manu_id"], self.values["model_num"]
                    if model in self.light_profiles:
                        self.light_model = model

    def _light_mode_code(self, mode):
        default_mode, modes = self.light_profiles[self.light_model]
        number = modes.get(mode, modes[default_mode])
        return ((number << 2) | 0x02) if number else 0x01

    def _build_light_setting_payload(self, mode, seq_no):
        return array.array(
            "B",
            [
                0x22,
                self._light_index,
                0x28,
                seq_no,
                self.controller_id,
                0x10,
                self._light_mode_code(mode),
                0xFF,  # No beam adjustment (Table 7-39)
            ],
        )

    def build_page_request(self, page, descriptor1=0xFF, descriptor2=0xFF):
        request = super().build_page_request(page, descriptor1, descriptor2)
        # Common pages have no light index (Bike Lights 7.22.3.1).
        if page == self.battery_page:
            request[1] = self._light_index
        return request

    async def request_battery_status(self):
        if self._closing or not self.is_transport_available():
            return False
        self._queue_send(self.build_page_request(self.battery_page))
        return True

    async def request_device_information(self):
        if self._closing or not self.is_transport_available():
            return False
        for page in self.metadata_pages:
            self._queue_send(self.build_page_request(page))
        return True

    def send_light_setting(self, mode):
        with self.state_lock:
            self._finish_pending_setting("idle")
            self.page_34_count = (self.page_34_count + 1) % 256
            payload = self._build_light_setting_payload(mode, self.page_34_count)
            pending = self._pending_light_setting = _PendingSetting(mode, payload)
            self.values["command_status"] = "pending"

        self._queue_send(payload, pending)

    def send_light_mode(self, mode, auto=False):
        with self.state_lock:
            changed = self.light_control.request_mode(
                mode,
                auto=auto,
                auto_enabled=self.config.G_AUTO_LIGHT,
            )
            self._sync_light_control_values()
        if changed:
            self.change_light_mode()

    def set_light_state(self, state):
        with self.state_lock:
            changed = self.light_control.set_state(
                state,
                auto_enabled=self.config.G_AUTO_LIGHT,
            )
            self._sync_light_control_values()
        if changed:
            self.change_light_mode()

    def _sync_light_control_values(self):
        self.values["light_mode"] = self.light_control.desired_mode
        self.values["light_state"] = self.light_control.state
        self.values["button_state"] = self.light_control.button_state
        self.values["auto_state"] = self.light_control.auto_state

    def change_light_mode(self):
        with self.state_lock:
            mode = self.values["light_mode"]
            if mode is None or mode == self.values["pre_light_mode"]:
                return
            self.values["pre_light_mode"] = mode
        self.send_light_setting(mode)
