"""Select the sensor readings used for ride metrics."""

import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from modules.sensor.motion_state import MotionState
from modules.utils.gps_position_quality import DistanceSource
from modules.utils.sensor_samples import SpeedSample

_WHEEL_TIMEOUT_S = 5


def timestamp_age(now, data, key="timestamp"):
    timestamp = data.get(key)
    return math.inf if timestamp is None else (now - timestamp).total_seconds()


@dataclass(frozen=True, slots=True)
class WheelInput:
    protocol: str
    data: dict
    use_measured_speed: bool
    measurement_age: float
    packet_age: float
    packet_time: datetime | None

    @property
    def speed_age(self):
        return self.measurement_age if self.packet_time is None else self.packet_age

    @property
    def packet_recent(self):
        return self.packet_age < _WHEEL_TIMEOUT_S

    @property
    def distance_source(self):
        if self.protocol == "ANT+":
            return DistanceSource.ANT
        return DistanceSource.BLE if self.use_measured_speed else DistanceSource.NONE

    def motion_observation(self) -> SpeedSample[datetime] | None:
        if not 0 <= self.packet_age < _WHEEL_TIMEOUT_S:
            return None
        speed = self.data["speed"]
        if self.protocol == "ANT+" and not 0 <= self.measurement_age < _WHEEL_TIMEOUT_S:
            speed = 0.0
        return SpeedSample.from_reading(speed, self.packet_time)


@dataclass(frozen=True, slots=True)
class PowerInput:
    protocol: str | None
    value: float
    live: bool = False
    work: float | None = None


class RideSensorInputs:
    ANT_CADENCE_PAGES = (0x12, 0x10)
    ANT_POWER_PAGES = (0x12, 0x11, 0x10)
    ANT_TIMEOUT_S = {"HR": 15, "CDC": 3, "PWR": 3, "TEMP": 45}

    def __init__(self, config, values, ant, ble):
        self.config = config
        self.values = values
        self.ant = ant
        self.ble = ble

    def _input(self, role):
        if self.ant.is_sensor_available(role):
            return "ANT+", self.values["ANT+"][self.config.get_ant_id_type(role)]
        if self.ble.is_sensor_available(role):
            return "BLE", self.values["BLE"][role]
        return None, None

    def _ble_has_value(self, role, value):
        return self.ble.is_sensor_connected(role) and not math.isnan(value)

    def _ant_paged_value(self, now, pages, field, max_age):
        for page in pages:
            if timestamp_age(now, page) < max_age:
                return page[field], True
        if any(not math.isnan(page[field]) for page in pages):
            return 0, False
        return self.config.G_SENSOR_NULLVALUE, False

    def heart_rate(self, now):
        protocol, data = self._input("HR")
        if protocol == "ANT+" and timestamp_age(now, data) < self.ANT_TIMEOUT_S["HR"]:
            return data["heart_rate"]
        if protocol == "BLE" and self._ble_has_value("HR", data["heart_rate"]):
            return data["heart_rate"]
        return self.config.G_SENSOR_NULLVALUE

    def cadence(self, now):
        protocol, data = self._input("CDC")
        if protocol == "ANT+":
            max_age = self.ANT_TIMEOUT_S["CDC"]
            if self.config.G_SENSORS["CDC"]["TYPE"] == 0x0B:
                pages = tuple(data[page] for page in self.ANT_CADENCE_PAGES)
                return self._ant_paged_value(now, pages, "cadence", max_age)[0]
            return data["cadence"] if timestamp_age(now, data) < max_age else 0
        if protocol == "BLE" and self._ble_has_value("CDC", data["cadence"]):
            return data["cadence"]
        return self.config.G_SENSOR_NULLVALUE

    def power(self, now):
        protocol, data = self._input("PWR")
        if protocol == "ANT+":
            pages = tuple(data[page] for page in self.ANT_POWER_PAGES)
            value, live = self._ant_paged_value(
                now, pages, "power", self.ANT_TIMEOUT_S["PWR"]
            )
            # Accumulated work keeps its page priority when instantaneous power expires.
            work = next(
                (
                    page["accumulated_power"]
                    for page in pages
                    if page.get("timestamp") is not None
                ),
                None,
            )
            return PowerInput(protocol, value, live, work)
        if protocol == "BLE":
            live = self._ble_has_value("PWR", data["power"])
            value = data["power"] if live else self.config.G_SENSOR_NULLVALUE
            return PowerInput(protocol, value, live, data["accumulated_power"])
        return PowerInput(None, self.config.G_SENSOR_NULLVALUE)

    def wheel(self, now):
        protocol, data = self._input("SPD")
        if protocol == "ANT+":
            if self.config.G_SENSORS["SPD"]["TYPE"] == 0x0B:
                data = data[0x11]
            measurement_age = timestamp_age(now, data)
            packet_time = data["on_data_timestamp"]
            packet_age = (
                math.inf if packet_time is None else (now - packet_time).total_seconds()
            )
            return WheelInput(
                protocol,
                data,
                measurement_age < _WHEEL_TIMEOUT_S,
                measurement_age,
                packet_age,
                packet_time,
            )
        if protocol == "BLE" and self.ble.is_sensor_connected("SPD"):
            received_at = data["received_at"]
            packet_age = (
                math.inf if received_at is None else time.monotonic() - received_at
            )
            packet_time = (
                None if received_at is None else now - timedelta(seconds=packet_age)
            )
            return WheelInput(
                protocol,
                data,
                not math.isnan(data["speed"]),
                packet_age,
                packet_age,
                packet_time,
            )
        return None

    def speed(self, now, wheel, gps, motion: MotionState):
        gps_speed = gps["speed"]
        if wheel is not None:
            if wheel.use_measured_speed:
                return wheel.data["speed"], wheel.speed_age
            # A silent ANT+ wheel only falls back to GPS with evidence of motion.
            if wheel.protocol == "ANT+" and (
                wheel.packet_recent
                or motion is not MotionState.MOVING
                or not (gps_speed > 0)
            ):
                return 0, wheel.speed_age
        if not math.isnan(gps_speed):
            return gps_speed, timestamp_age(now, gps)
        return self.config.G_SENSOR_NULLVALUE, math.inf

    def temperature(self, now, i2c):
        protocol, data = self._input("TEMP")
        if protocol == "ANT+":
            age = timestamp_age(now, data)
            value = data["temperature"]
            if age < self.ANT_TIMEOUT_S["TEMP"] and math.isfinite(value):
                return value, protocol, age
            return math.nan, None, age
        value = i2c["temperature"]
        if math.isfinite(value):
            return value, i2c["temperature_source"], None
        return math.nan, None, None
