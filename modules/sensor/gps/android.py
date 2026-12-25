"""Android GPS backend and shared Location observation conversion."""

import asyncio
from datetime import datetime, timezone
from functools import partial
import math
from time import monotonic
from typing import cast

from ..bridge.android_sensor_values import sample_number
from ..bridge.bridge_android import AndroidBridge
from .base import AbstractSensorGPS, NMEA_MODE_2D, NMEA_MODE_3D, NMEA_MODE_NO_FIX

_location_number = partial(sample_number, missing=None)


def _satellite_count(values, key):
    value = values.get(key)
    return value if type(value) is int and value >= 0 else None


def _location_utc(values):
    utc_ms = _location_number(values, "utc_time_ms")
    if utc_ms is not None:
        try:
            return datetime.fromtimestamp(utc_ms / 1000, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return None


def _location_mode(sensor, lat, lon, fix_valid, fix_dimension):
    valid = fix_valid is True and sensor.is_coordinates_valid(lat, lon)
    if not valid or (type(fix_dimension) is int and fix_dimension == NMEA_MODE_NO_FIX):
        return NMEA_MODE_NO_FIX
    if type(fix_dimension) is int and fix_dimension in (NMEA_MODE_2D, NMEA_MODE_3D):
        return fix_dimension
    # Android does not report fix dimension; use the shared API's compatibility mode.
    return NMEA_MODE_3D


async def apply_android_location(sensor, values, **metadata):
    _publish_android_location(sensor, values, **metadata)
    await sensor._update_course_altitude()


def _publish_android_location(
    sensor, values, *, source, received_at, timestamp, fix_valid=True, fix_dimension=None
):
    lat = _location_number(values, "latitude_deg")
    lon = _location_number(values, "longitude_deg")
    mode = _location_mode(sensor, lat, lon, fix_valid, fix_dimension)
    stamp = _location_utc(values)
    gps_time_s = stamp.timestamp() if stamp is not None else None
    altitude = _location_number(values, "altitude_m")
    speed = _location_number(values, "speed_m_s")
    bearing = _location_number(values, "bearing_deg")
    used = _satellite_count(values, "used_satellites")
    pdop = _location_number(values, "pdop")
    horizontal_accuracy = _location_number(values, "horizontal_accuracy_m")
    vertical_accuracy = _location_number(values, "vertical_accuracy_m")
    speed_accuracy = _location_number(values, "speed_accuracy_m_s")
    bearing_accuracy = _location_number(values, "bearing_accuracy_deg")

    sensor._record_gnss_fix(
        source,
        received_at,
        gps_time_s,
        heading_fix_id=gps_time_s if source == "gadgetbridge" else None,
        receiver_fix_id=gps_time_s,
        fix_type=mode,
        lat=lat,
        lon=lon,
        h_msl=_location_number(values, "msl_altitude_m"),
        height=altitude,
        num_sv=used,
        h_acc=horizontal_accuracy,
        v_acc=vertical_accuracy,
        g_speed=speed,
        head_mot=bearing,
        s_acc=speed_accuracy,
        head_acc=bearing_accuracy,
        p_dop=pdop,
    )
    valid = mode != NMEA_MODE_NO_FIX
    if not valid:
        for key in ("lat", "lon", "pre_lat", "pre_lon", "alt", "pre_alt"):
            sensor.values[key] = math.nan

    extra_values = {
        key: value if value is not None else math.nan
        for key, value in (
            ("horizontal_accuracy_m", horizontal_accuracy),
            ("vertical_accuracy_m", vertical_accuracy),
            ("speed_accuracy_m_s", speed_accuracy),
            ("bearing_accuracy_deg", bearing_accuracy),
        )
    }
    sensor._publish_basic_values(
        lat,
        lon,
        altitude,
        speed,
        bearing,
        mode,
        None,
        (horizontal_accuracy, horizontal_accuracy, vertical_accuracy),
        (
            pdop,
            _location_number(values, "hdop"),
            _location_number(values, "vdop"),
        ),
        (used, _satellite_count(values, "total_satellites")),
        stamp,
        position_valid=valid,
        head_acc=bearing_accuracy,
        speed_acc=speed_accuracy,
        received_at=received_at,
        receiver_fix_id=gps_time_s,
        gps_source=source,
        gps_time_s=gps_time_s,
        fix_timestamp=timestamp,
        extra_values=extra_values,
        normalize_none_elements=True,
    )


class AndroidGPS(AbstractSensorGPS):
    @property
    def is_utc_ready(self) -> bool:
        # Android manages UTC independently of the first Location fix.
        return True

    def __init__(self, config, values):
        self.bridge = cast(AndroidBridge, config.bridge)
        self._seen = None
        self._task = None
        super().__init__(config, values)
        self.values["mode"] = NMEA_MODE_NO_FIX
        self.values["position_basic_valid"] = False
        # Android owns system time and timezone; Python has no privileged clock work.
        self.is_fixed = True
        self.quit_status = False

    def start_coroutine(self):
        self.bridge.listeners.add(self._on_bridge_sample)
        self._task = asyncio.create_task(self.update())

    async def quit(self):
        self.quit_status = True
        self.bridge.listeners.discard(self._on_bridge_sample)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def get_utc_time(self, gps_time, mode):
        if gps_time is not None:
            self.values["time"] = gps_time.strftime(self.datetime_format)
            self.values["utctime"] = gps_time

    async def update(self):
        while not self.quit_status:
            await self.poll()
            await asyncio.sleep(self.config.G_GPS_INTERVAL)

    def _sample_identity(self, sample):
        return self.bridge.epoch, sample.source_id, sample.stream_epoch, sample.seq

    def _on_bridge_sample(self, feature, sample):
        if feature != "sample" or sample.kind != "gnss":
            return
        # BridgeSample.received_at may use BOOTTIME; the IMU uses MONOTONIC.
        received_at = monotonic()
        identity = self._sample_identity(sample)
        if self._seen is None or identity[:3] != self._seen[:3]:
            self._start_gnss_connection_epoch()
            for key in (
                "lat", "lon", "pre_lat", "pre_lon", "alt", "pre_alt",
                "heading_gps_deg", "pre_heading_gps_deg",
            ):
                self.values[key] = math.nan
        self._seen = identity
        _publish_android_location(
            self,
            sample.values,
            source="android",
            timestamp=sample.timestamp,
            received_at=received_at,
            fix_valid=sample.quality.get("fix_valid"),
            fix_dimension=sample.quality.get("fix_dimension"),
        )

    async def poll(self):
        sample = self.bridge.samples.get("gnss")
        if sample is None:
            return
        if self._sample_identity(sample) != self._seen:
            self._on_bridge_sample("sample", sample)
        await self._update_course_altitude()
