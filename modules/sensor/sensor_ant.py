from datetime import datetime
from functools import partial
import random
import struct
import time
import asyncio

import numpy as np

from modules.board_config import BridgeType
from modules.app_logger import app_logger
from modules.utils.gps_position_quality import DistanceSource
from .bridge import android_openant_backend
from .sensor import Sensor
from .ant import ant_device_heartrate
from .ant import ant_device_speed_cadence
from .ant import ant_device_power
from .ant import ant_device_light
from .ant import ant_device_radar
from .ant import ant_device_ctrl
from .ant import ant_device_temperature
from .ant import ant_device_multiscan
from .ant import ant_device_search

# ANT+
_SENSOR_ANT = False

CONNECTION_STATUS_CONNECTED = "connected"
CONNECTION_STATUS_CONNECTING = "connecting"
CONNECTION_STATUS_DISCONNECTED = "disconnected"
CONNECTION_STATUS_INACTIVE = "inactive"

try:
    from ant.easy.node import Node

    # Hardware discovery belongs to Node construction, after board selection.
    _SENSOR_ANT = True
except Exception:
    pass

if _SENSOR_ANT:
    app_logger.info("  ANT")


class SensorANT(Sensor):
    search_class = ant_device_search.ANT_Device_Search
    G_DEVICE_CLASSES = {
        0x78: ant_device_heartrate.ANT_Device_HeartRate,
        0x79: ant_device_speed_cadence.ANT_Device_Speed_Cadence,
        0x7A: ant_device_speed_cadence.ANT_Device_Cadence,
        0x7B: ant_device_speed_cadence.ANT_Device_Speed,
        0x0B: ant_device_power.ANT_Device_Power,
        0x23: ant_device_light.ANT_Device_Light,
        0x28: ant_device_radar.ANT_Device_Radar,
        0x10: ant_device_ctrl.ANT_Device_CTRL,
        0x19: ant_device_temperature.ANT_Device_Temperature,
    }
    # for openant
    node = None
    NETWORK_NUM = 0x00
    scanner = None
    searcher = None
    device = {}
    on_wheel_revolution = None
    on_wheel_disconnected = None

    def _init_runtime_state(self):
        self._init_transport_disconnect_state()
        self.requested_enabled = self.config.G_ANT["STATUS"]
        self._start_task = None
        self._discovery_task = None
        self._closing = False
        self.on_wheel_event = None
        self._wheel_connection_epoch = {}

    def _init_transport_disconnect_state(self):
        self.transport_disconnected = False
        self.transport_error = None
        self._transport_disconnect_popup_pending = False
        self._transport_disconnect_popup_shown = False
        self._transport_disconnect_logged = False

    @staticmethod
    def _dummy_timestamp_fields():
        return {
            "timestamp": None,
            "on_data_timestamp": None,
        }

    @classmethod
    def _dummy_speed_values(cls):
        return {
            "speed": 0,
            "cadence": 0,
            "distance": 0,
            **cls._dummy_timestamp_fields(),
        }

    @classmethod
    def _dummy_power_page_values(cls, page):
        values = {
            "power": 0,
            "accumulated_power": 0,
            "last_event_timestamp": None,
            "last_event_interval": None,
            **cls._dummy_timestamp_fields(),
        }
        if page == 0x10:
            values.update(
                {
                    "power_16_simple": 0,
                    "cadence": 0,
                    "power_r": 0,
                    "power_l": 0,
                    "lr_balance": ":",
                }
            )
        elif page == 0x11:
            values.update(
                {
                    "speed": 0,
                    "distance": 0,
                    "cadence": 0,
                }
            )
        elif page == 0x12:
            values["cadence"] = 0
        return values

    @staticmethod
    def _touch_dummy_timestamp(values, timestamp):
        values["timestamp"] = timestamp
        values["on_data_timestamp"] = timestamp

    @property
    def requested_enabled(self):
        return self.config.G_ANT["REQUESTED_STATUS"]

    @requested_enabled.setter
    def requested_enabled(self, enabled):
        self.config.G_ANT["REQUESTED_STATUS"] = enabled

    def sensor_init(self):
        self._init_runtime_state()

        self._discover_android_usb = (
            self.requested_enabled
            and _SENSOR_ANT
            and self.config.board_preset.bridge == BridgeType.ANDROID
            and android_openant_backend() == "auto"
            and not self.config.G_DUMMY_OUTPUT
            and bool(self.config.G_ANT["NETWORK_KEY"])
        )
        if self._discover_android_usb or not _SENSOR_ANT:
            self.config.G_ANT["STATUS"] = False
        elif self.requested_enabled:
            self._create_node()

        # Initialize ANT search and optional continuous scan.
        self._create_scan_search_devices()

        # auto connect ANT+ sensor from setting.conf
        if self.config.G_ANT["STATUS"] and not self.config.G_DUMMY_OUTPUT:
            self._connect_configured_sensors()
            return
        # otherwise, initialize
        elif self.config.G_DUMMY_OUTPUT:
            for key in self.config.G_SENSORS:
                self.config.clear_sensor(key)

        # for dummy output
        if not self.config.G_ANT["STATUS"] and self.config.G_DUMMY_OUTPUT:
            # need to set dummy ANT+ device id 0
            self.config.set_sensor("HR", self.config.SENSOR_PROTOCOL_ANT, 0, 0x78)
            self.config.set_sensor("SPD", self.config.SENSOR_PROTOCOL_ANT, 0, 0x79)
            self.config.set_sensor("CDC", self.config.SENSOR_PROTOCOL_ANT, 0, 0x79)
            self.config.set_sensor("PWR", self.config.SENSOR_PROTOCOL_ANT, 0, 0x0B)

            ac = {
                role: self.config.get_ant_id_type(role)
                for role in ("HR", "SPD", "CDC", "PWR")
            }
            self.values[ac["HR"]] = {
                "heart_rate": 0,
                **self._dummy_timestamp_fields(),
            }
            self.values[ac["SPD"]] = self._dummy_speed_values()
            self.values[ac["PWR"]] = {}
            for key in [0x10, 0x11, 0x12]:
                self.values[ac["PWR"]][key] = self._dummy_power_page_values(key)

        # for dummy device
        self.reset()

    def start_coroutine(self):
        if self._discover_android_usb:
            self._discovery_task = asyncio.create_task(self._discover_usb())
        else:
            self._start_task = asyncio.create_task(self.start())

    async def _discover_usb(self):
        ready = await asyncio.to_thread(self._create_node, prepare_channels=True)
        if ready and self.requested_enabled and not self._closing:
            self._connect_configured_sensors()
            self._start_task = asyncio.create_task(self.start())

    async def start(self):
        if self.config.G_ANT["STATUS"]:
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.node.start)
            finally:
                self._sync_transport_disconnect_from_node()
                self.notify_transport_disconnected()

    def update(self):
        self.notify_transport_disconnected()

        if self.config.G_ANT["STATUS"] or not self.config.G_DUMMY_OUTPUT:
            return

        hr_value = random.randint(70, 150)
        speed_value = random.randint(5, 30) / 3.6  # 5 - 30km/h [unit:m/s]
        cad_value = random.randint(60, 100)
        power_value = random.randint(0, 250)
        timestamp = datetime.now()

        ac = {
            role: self.config.get_ant_id_type(role)
            for role in ("HR", "SPD", "CDC", "PWR")
        }
        self.values[ac["HR"]]["heart_rate"] = hr_value
        self.values[ac["SPD"]]["speed"] = speed_value
        self.values[ac["CDC"]]["cadence"] = cad_value
        self.values[ac["PWR"]][0x10]["power"] = power_value

        # TIMESTAMP
        self._touch_dummy_timestamp(self.values[ac["HR"]], timestamp)
        self._touch_dummy_timestamp(self.values[ac["SPD"]], timestamp)
        self._touch_dummy_timestamp(self.values[ac["PWR"]][0x10], timestamp)
        # DISTANCE, TOTAL_WORK
        if self.config.G_STOPWATCH_STATUS == "START":
            # DISTANCE: unit: m
            if not np.isnan(self.values[ac["SPD"]]["speed"]):
                self.values[ac["SPD"]]["distance"] += (
                    self.values[ac["SPD"]]["speed"] * self.config.G_SENSOR_INTERVAL
                )
            # TOTAL_WORK: unit: j
            if not np.isnan(self.values[ac["PWR"]][0x10]["power"]):
                self.values[ac["PWR"]][0x10]["accumulated_power"] += (
                    self.values[ac["PWR"]][0x10]["power"]
                    * self.config.G_SENSOR_INTERVAL
                )

    def reset(self):
        self._advance_wheel_connection()
        for dv in self.device.values():
            dv.reset_value()

    def pause_recording(self):
        pass

    def _create_node(self, *, prepare_channels=False):
        if not _SENSOR_ANT or (
            self.config.board_preset.bridge == BridgeType.ANDROID
            and not android_openant_backend()
        ):
            self.config.G_ANT["STATUS"] = False
            return False
        network_key = self.config.G_ANT["NETWORK_KEY"]
        if not network_key:
            app_logger.warning("ANT+ unavailable: set [SENSOR_ANT] ant_network_key")
            self.config.G_ANT["STATUS"] = False
            return False
        try:
            self.node = Node()
            if self.config.board_preset.bridge == BridgeType.UART:
                self.node.ant.reset_system()
            self._register_transport_disconnect_callback()
            self.node.set_network_key(self.NETWORK_NUM, list(network_key))
            if prepare_channels and self.requested_enabled and not self._closing:
                # Channel allocation also waits for replies from the USB device.
                self.config.G_ANT["STATUS"] = True
                self._create_scan_search_devices()
            return True
        except Exception as e:
            app_logger.warning(f"ANT+ init failed: {e}")
            self._stop_node_quietly()
            self.node = None
            self.config.G_ANT["STATUS"] = False
            return False

    def _create_scan_search_devices(self):
        self.scanner = ant_device_multiscan.ANT_Device_MultiScan(self.node, self.config)
        self.scanner.dummyPowerDevice.on_wheel_event = self._record_wheel_event
        self.searcher = ant_device_search.ANT_Device_Search(
            self.node, self.config, self.values
        )
        self.scanner.set_main_ant_device(self.device)
        self.searcher.set_main_ant_device(self.device)

    def _drop_runtime_devices(self):
        self._advance_wheel_connection()
        for device in self.device.values():
            if isinstance(device, ant_device_light.ANT_Device_Light):
                device._stop_workers()
        self.device.clear()

    def _ensure_node_started(self):
        if not self.config.G_ANT["STATUS"] or self.node is None:
            return
        if self._start_task is not None and not self._start_task.done():
            return
        try:
            loop = self.config.loop
        except (RuntimeError, AttributeError):
            return
        if loop.is_running():
            self._start_task = loop.create_task(self.start())

    def is_transport_available(self):
        return (
            self.config.G_ANT["STATUS"]
            and self.node is not None
            and not self.transport_disconnected
        )

    def reconnect_if_requested(self):
        if self.requested_enabled and not self.is_transport_available():
            self.enable_ant()

    def is_sensor_available(self, ant_name):
        if self.config.G_DUMMY_OUTPUT and not self.config.G_ANT["STATUS"]:
            return self.config.sensor_uses(ant_name, self.config.SENSOR_PROTOCOL_ANT)
        return (
            self.is_transport_available()
            and self.config.is_sensor_configured(
                ant_name, self.config.SENSOR_PROTOCOL_ANT
            )
            and self.config.get_ant_id_type(ant_name) in self.device
        )

    def is_sensor_paired(self, ant_name):
        return self.config.is_sensor_configured(
            ant_name, self.config.SENSOR_PROTOCOL_ANT
        )

    def get_radar_snapshot(self):
        radar_id = self.config.get_ant_id_type("RDR")
        if not radar_id:
            return None
        device = self.device.get(radar_id)
        if device is None or not self.is_transport_available():
            return ant_device_radar.RADAR_UNAVAILABLE
        return device.get_snapshot()

    @staticmethod
    def _has_recent_data(device, now=None, now_s=None):
        valid_time = max(device.valid_time, 5)
        mono = getattr(device, "last_data_monotonic", None)
        if mono is not None:
            return ((time.monotonic() if now_s is None else now_s) - mono) <= valid_time
        timestamp = device.last_data_timestamp
        if timestamp is None:
            return False
        return ((now or datetime.now()) - timestamp).total_seconds() <= valid_time

    def is_receiving(self):
        """Return whether any ANT sensor has recently sent data."""
        if self.config.G_DUMMY_OUTPUT and not self.config.G_ANT["STATUS"]:
            return True
        if not self.is_transport_available():
            return False
        now = datetime.now()
        now_s = time.monotonic()
        return any(
            self._has_recent_data(device, now, now_s)
            for device in self.device.values()
        )

    def get_sensor_connection_status(self, ant_name):
        """Return the configured ANT sensor's live connection status."""
        if not self.config.sensor_uses(ant_name, self.config.SENSOR_PROTOCOL_ANT):
            return CONNECTION_STATUS_INACTIVE

        if self.config.G_DUMMY_OUTPUT and not self.config.G_ANT["STATUS"]:
            return CONNECTION_STATUS_CONNECTED

        if not self.config.G_ANT["STATUS"]:
            return CONNECTION_STATUS_INACTIVE

        if not self.is_transport_available():
            return CONNECTION_STATUS_DISCONNECTED

        ant_id_type = self.config.get_ant_id_type(ant_name)
        device = self.device.get(ant_id_type)
        if device is None:
            return CONNECTION_STATUS_CONNECTING
        if self._has_recent_data(device):
            return CONNECTION_STATUS_CONNECTED
        return CONNECTION_STATUS_CONNECTING

    def invalidate_sensor_values(self, ant_name=None):
        devices = []
        if ant_name is None:
            self._advance_wheel_connection()
            devices = list({id(dv): dv for dv in self.device.values()}.values())
        else:
            ant_id_type = self.config.get_ant_id_type(ant_name)
            device = self.device.get(ant_id_type)
            if device is not None:
                self._advance_wheel_connection(ant_id_type)
                devices.append(device)

        for dv in devices:
            try:
                dv.invalidate_values()
            except Exception:
                pass

    def enable_ant(self):
        self.requested_enabled = True
        if self._discovery_task is not None and not self._discovery_task.done():
            return False
        if self.is_transport_available():
            return True

        self.config.G_ANT["STATUS"] = True
        if self.node is None or self.transport_disconnected:
            self._stop_node_quietly()
            self.node = None
            # Cancel the stopped node's wrapper before scheduling its replacement.
            if self._start_task is not None:
                self._start_task.cancel()
            self._start_task = None
            self._drop_runtime_devices()
            self._init_transport_disconnect_state()
            if not self._create_node():
                return False
            self._create_scan_search_devices()
            self._ensure_node_started()

        self._connect_configured_sensors()
        return True

    def _connect_configured_sensors(self):
        for key, sensor in self.config.G_SENSORS.items():
            if self.config.is_sensor_configured(key, self.config.SENSOR_PROTOCOL_ANT):
                self.connect_ant_sensor(key, sensor["ID"], sensor["TYPE"], False)

    def disable_ant(self, reason="user"):
        self.requested_enabled = False
        if self.node is not None and not self.transport_disconnected:
            try:
                if self.scanner is not None:
                    self.scanner.stop()
            except Exception:
                pass
            try:
                if self.searcher is not None:
                    self.searcher.stop_search(resetWait=False)
            except Exception:
                pass
            for dv in list({id(dv): dv for dv in self.device.values()}.values()):
                try:
                    dv.ant_state = f"disable_ant:{reason}"
                    dv.disconnect(isCheck=False, isChange=False)
                except Exception:
                    pass

        self.invalidate_sensor_values()
        self.config.G_ANT["STATUS"] = False

    def _log_battery_status_on_quit(self):
        entries = []
        for dv in self.device.values():
            status = dv.values["battery_status"]
            if status is None:
                continue
            if isinstance(status, (float, np.floating)) and np.isnan(status):
                continue
            name = dv.name or "UNKNOWN"
            entries.append(f"{name}={status}")

        if entries:
            app_logger.info("ANT+ battery_status: " + ", ".join(entries))

    async def close(self):
        self._closing = True
        if self._discovery_task is not None:
            await self._discovery_task
        # A sender can hold its lock while awaiting a radio callback on this loop.
        await asyncio.to_thread(self.quit)

    def _stop_node_quietly(self):
        if self.node is not None:
            try:
                self.node.stop()
            except Exception:
                pass

    def quit(self):
        if self.node is None:
            return
        self._sync_transport_disconnect_from_node()
        if self.transport_disconnected or not self.config.G_ANT["STATUS"]:
            if self.transport_disconnected:
                app_logger.info("Skip ANT+ quit after transport disconnect")
            self._stop_node_quietly()
            return
        self.searcher.set_wait_quick_mode()
        self._log_battery_status_on_quit()
        # stop scanner and searcher
        if not self.scanner.stop():
            for dv in self.device.values():
                dv.ant_state = "quit"
                dv.disconnect(isCheck=True, isChange=False)  # USE: True -> True
            self.searcher.stop_search(resetWait=False)
        if (
            self.config.board_preset.bridge == BridgeType.UART
            or android_openant_backend() == "usb_android"
            or self._discover_android_usb
        ):
            try:
                self.node.ant.reset_system()
            except Exception as exc:
                app_logger.warning("ANT+ reset on quit failed: %s", exc)
        self.node.stop()

    def connect_ant_sensor(self, antName, antID, antType, connectStatus):
        if not self.is_transport_available():
            return False
        antIDType = struct.pack("<HB", antID, antType)
        previous_ant_id_type = self.config.get_ant_id_type(antName)
        previous_sensor = self.config.G_SENSORS[antName].copy()
        created = antIDType not in self.device
        try:
            self.searcher.stop_search(resetWait=False)
            self.searcher.set_wait_normal_mode()
            if not self.is_transport_available():
                return False
            self.config.set_sensor(
                antName, self.config.SENSOR_PROTOCOL_ANT, antID, antType
            )
            if not connectStatus or created:
                self._connect_ant_device(antName, antIDType, antType)
            elif antName == "SPD" and previous_ant_id_type != antIDType:
                self._advance_wheel_connection(antIDType)
            if previous_ant_id_type and previous_ant_id_type != antIDType:
                if antName == "SPD":
                    self._advance_wheel_connection(previous_ant_id_type)
                self._release_replaced_sensor(antName, previous_ant_id_type)
            if not self.is_transport_available():
                raise RuntimeError("Transport disconnected during pairing")
            return True
        except Exception as exc:
            self.config.G_SENSORS[antName].update(previous_sensor)
            if created:
                self._discard_pairing_device(antIDType)
            app_logger.warning("ANT+ %s pairing failed: %s", antName, exc)
            return False

    def _create_ant_device(self, ant_name, ant_id_type, ant_type):
        if ant_id_type not in self.device:
            device_class = self.G_DEVICE_CLASSES[ant_type]
            self.values[ant_id_type] = {}
            device = device_class(
                self.node,
                self.config,
                self.values[ant_id_type],
                ant_name,
                auto_connect=False,
            )
            device.device_id = int.from_bytes(ant_id_type[:2], "little")
            device.on_wheel_event = self._record_wheel_event
            device.on_wheel_revolution = partial(
                self._queue_wheel_revolution, ant_id_type, device
            )
            self.device[ant_id_type] = device
        return self.device[ant_id_type]

    def _record_wheel_event(self, *event):
        if self.on_wheel_event is not None:
            self.on_wheel_event(*event)

    def _dispatch_wheel_callback(self, callback, *args):
        try:
            loop = getattr(self.config, "loop", None)
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(callback, *args)
        else:
            callback(*args)

    def _queue_wheel_revolution(
        self, ant_id_type, device, received_at, rev_delta, **event
    ):
        if self.on_wheel_revolution is not None:
            epoch = self._wheel_connection_epoch.get(ant_id_type, 0)
            self._dispatch_wheel_callback(
                self._record_wheel_revolution, ant_id_type, device, epoch,
                received_at, rev_delta, event,
            )

    def _record_wheel_revolution(
        self, ant_id_type, device, epoch, received_at, rev_delta, event
    ):
        callback = self.on_wheel_revolution
        if (
            callback is not None and self.device.get(ant_id_type) is device
            and epoch == self._wheel_connection_epoch.get(ant_id_type, 0)
        ):
            callback(
                DistanceSource.ANT, struct.unpack("<HB", ant_id_type), epoch,
                received_at, rev_delta, **event,
            )

    def _advance_wheel_connection(self, ant_id_type=None):
        if self.on_wheel_revolution is None and self.on_wheel_disconnected is None:
            return
        keys = tuple(self.device) if ant_id_type is None else (ant_id_type,)
        for key in keys:
            self._wheel_connection_epoch[key] = self._wheel_connection_epoch.get(key, 0) + 1
        if self.on_wheel_disconnected is not None:
            key = struct.unpack("<HB", ant_id_type) if ant_id_type is not None else None
            self._dispatch_wheel_callback(self.on_wheel_disconnected, DistanceSource.ANT, key)

    def _connect_ant_device(self, ant_name, ant_id_type, ant_type):
        device = self._create_ant_device(ant_name, ant_id_type, ant_type)
        self._advance_wheel_connection(ant_id_type)
        if not device.connect(isCheck=False, isChange=False):
            raise RuntimeError("Sensor channel did not open")
        device.ant_state = "connect_ant_sensor"
        device.init_after_connect()

    def _discard_pairing_device(self, ant_id_type):
        device = self.device.pop(ant_id_type, None)
        self.values.pop(ant_id_type, None)
        if device is None:
            return
        if isinstance(device, ant_device_light.ANT_Device_Light):
            device._stop_workers()
        if self.is_transport_available():
            try:
                device.delete()
            except Exception as exc:
                app_logger.warning("ANT+ channel cleanup failed: %s", exc)

    def _configured_id_type(self, ant_name):
        return self.config.get_ant_id_type(ant_name)

    def _active_roles_for_id_type(self, ant_id_type, exclude=None):
        return [
            name
            for name in self.config.G_SENSORS
            if (
                name != exclude
                and self.config.sensor_uses(name, self.config.SENSOR_PROTOCOL_ANT)
                and self._configured_id_type(name) == ant_id_type
            )
        ]

    def _release_replaced_sensor(self, ant_name, ant_id_type):
        """Release an old channel when a role is paired with another sensor."""
        if not self.is_transport_available():
            return
        shared_names = self._active_roles_for_id_type(ant_id_type, exclude=ant_name)
        if shared_names:
            device = self.device.get(ant_id_type)
            if device is not None:
                device.name = shared_names[0]
            return

        device = self.device.get(ant_id_type)
        if device is not None:
            try:
                device.ant_state = "replace_ant_sensor"
                if self.is_transport_available():
                    device.disconnect(isCheck=False, isChange=False)
                if self.is_transport_available():
                    device.delete()
            except Exception:
                pass
        self.device.pop(ant_id_type, None)
        self.values.pop(ant_id_type, None)

    def remove_ant_sensor(self, ant_name):
        """Forget one ANT role while preserving any shared device channel."""
        ant_id_type = self._configured_id_type(ant_name)
        if not ant_id_type:
            return False

        shared_names = self._active_roles_for_id_type(ant_id_type, exclude=ant_name)
        device = self.device.get(ant_id_type)

        if ant_name == "SPD" or not shared_names:
            self._advance_wheel_connection(ant_id_type)
        self.config.clear_sensor(ant_name)

        if shared_names:
            if device is not None:
                device.name = shared_names[0]
            return True

        if device is not None:
            try:
                device.ant_state = "remove_ant_sensor"
                if self.is_transport_available():
                    device.disconnect(isCheck=False, isChange=False)
                device.delete()
            except Exception:
                pass
            try:
                device.reset_value()
                device.set_null_value()
            except Exception:
                pass
        self.device.pop(ant_id_type, None)
        self.values.pop(ant_id_type, None)
        return True

    def disconnect_ant_sensor(self, ant_name):
        return self.remove_ant_sensor(ant_name)

    def can_start_multiscan(self):
        return self.is_transport_available() and self.scanner.channel is not None

    def continuous_scan(self):
        if not self.can_start_multiscan() or self.scanner.isUse:
            return False
        self.scanner.set_wait_quick_mode()
        self._advance_wheel_connection()
        for dv in self.device.values():
            dv.ant_state = "continuous_scan"
            dv.disconnect(isCheck=True, isChange=False)  # USE: True -> True
        self.scanner.set_wait_scan_mode()
        self.scanner.scan()
        app_logger.info("START ANT+ multiscan")

    def stop_continuous_scan(self):
        if not self.can_start_multiscan() or not self.scanner.isUse:
            return
        self.scanner.set_wait_quick_mode()
        self.scanner.stop()
        self._advance_wheel_connection()
        antIDTypes = set()
        for k in self.config.G_SENSORS:
            antIDType = self.config.get_ant_id_type(k)
            if antIDType and antIDType not in antIDTypes:
                antIDTypes.add(antIDType)
                if self.device[antIDType].connect(isCheck=True, isChange=False):
                    self.device[antIDType].ant_state = "connect_ant_sensor"
                    self.device[antIDType].init_after_connect()
        self.scanner.set_wait_normal_mode()
        app_logger.info("STOP ANT+ multiscan")

    def set_light_mode(self, mode, auto=False):
        if not self.is_sensor_available("LGT"):
            return
        self.device[self.config.get_ant_id_type("LGT")].send_light_mode(mode, auto)

    async def calibrate_power_meter(self, timeout=30.0):
        if (
            not self.is_transport_available()
            or not self.is_sensor_available("PWR")
            or self.scanner.isUse
        ):
            return False
        return await self.device[self.config.get_ant_id_type("PWR")].calibrate(timeout)

    async def request_device_information(self, role):
        if (
            not self.is_transport_available()
            or not self.is_sensor_available(role)
            or self.scanner.isUse
        ):
            return False
        device = self.device[self.config.get_ant_id_type(role)]
        return await device.request_device_information()

    def set_auto_light_enabled(self, enabled):
        if not self.is_sensor_available("LGT"):
            return
        state = "AUTO" if enabled else "OFF"
        self.device[self.config.get_ant_id_type("LGT")].set_light_state(state)

    def _register_transport_disconnect_callback(self):
        if self.node is None:
            return
        try:
            self.node.on_transport_disconnect = self._on_transport_disconnect
        except AttributeError:
            pass

    def _on_transport_disconnect(self, error):
        notify_user = self.config.G_ANT["STATUS"]
        self.transport_disconnected = True
        self.transport_error = error
        if self.searcher is not None:
            self.searcher.stop_search(transport_available=False)
        self.invalidate_sensor_values()
        if not self._transport_disconnect_logged:
            app_logger.warning(f"ANT+ transport disconnected: {error!r}")
            self._transport_disconnect_logged = True
        if notify_user and not self._transport_disconnect_popup_shown:
            self._transport_disconnect_popup_pending = True

        try:
            loop = self.config.loop
        except RuntimeError:
            return
        except AttributeError:
            return
        if loop.is_running():
            loop.call_soon_threadsafe(self.notify_transport_disconnected)

    def _sync_transport_disconnect_from_node(self):
        if self.node is None:
            return
        if not getattr(self.node, "transport_disconnected", False):
            return
        self._on_transport_disconnect(getattr(self.node, "transport_error", None))

    def notify_transport_disconnected(self):
        if (
            not self._transport_disconnect_popup_pending
            or self._transport_disconnect_popup_shown
        ):
            return False

        gui = self.config.gui
        if gui is None:
            return False

        if gui.msg_queue is None:
            return False
        show_dialog = gui.show_dialog_ok_only

        self._transport_disconnect_popup_pending = False
        self._transport_disconnect_popup_shown = True

        show_dialog(None, "ANT+ connection lost.")
        return True
