"""Adapt Android internal sensor observations to the existing sensor API."""

from dataclasses import replace
from datetime import datetime
from functools import partial
import math
from time import monotonic
from typing import cast

import numpy as np

from modules.utils.sensor_samples import AccelerationSample, MagneticSample, TemperatureSample

from ..rotation_vector import ROTATION_VECTOR_FRAMES, RotationVectorObservation
from ..sensor_i2c import SensorI2C
from ..sensor_imu import G, GyroInterval, MotionUpdate
from .android_imu_log import AndroidImuLog
from .android_sensor_values import (
    G_SAMPLE_MAX_AGE,
    gyro_integral_endpoint,
    gyro_integral_interval,
    sample_number,
    sample_vector,
)
from .bridge_android import AndroidBridge
from .bridge_sample import clock_snapshot

G_BATTERY_MAX_AGE = 120.0
_MAG_CALIBRATION_SENSORS = {
    "acceleration": "acc",
    "gyroscope": "gyro",
    "magnetic_field": "mag",
    AndroidBridge.UNCALIBRATED_MAGNETIC_FIELD: "mag_uncalibrated",
    "pressure": "baro",
}


class SensorAndroid(SensorI2C):
    IMU_LOG_CLASS = AndroidImuLog
    MIN_TEMPERATURE_C = -273.15
    BATTERY_NUMBERS = (
        "battery_percentage",
        "battery_voltage_v",
        "battery_current_a",
        "battery_average_current_a",
        "battery_temperature_c",
        "remaining_charge_ah",
        "charge_time_remaining_s",
    )
    MOTION_VALUES = (
        "acc_raw",
        "acc_mod",
        "acc",
        "acc_graph",
        "gyro_raw",
        "gyro_mod",
        "mag_raw",
        "mag",
    )

    def __init__(self, config, values):
        self.bridge = cast(AndroidBridge, config.bridge)
        self._bridge_epoch = self.bridge.epoch
        self._seen = {}
        self._mag_source = None
        self._diagnostic_log = self.IMU_LOG_CLASS(self)
        super().__init__(config, values)

    def start_coroutine(self):
        self._diagnostic_log.start()
        super().start_coroutine()

    def quit(self):
        self._diagnostic_log.stop()
        super().quit()

    def reset(self):
        super().reset()
        self._gyro_sample = None
        self._gyro_endpoint = None
        self._heading_mag_endpoint = None
        self._boot_mono_delta = None
        self.update_capabilities()
        self.values["rotation_vectors"] = {
            kind: RotationVectorObservation(reference_frame=frame)
            for kind, frame in ROTATION_VECTOR_FRAMES.items()
        }
        self._invalidate_motion()
        self._seen.clear()
        self._read_battery(self.bridge.latest("battery", G_BATTERY_MAX_AGE))

    @property
    def supports_gyro_intervals(self):
        return any(
            self.bridge.capabilities.get(kind, {}).get("gyro_integral") is True
            for kind in (AndroidBridge.UNCALIBRATED_GYROSCOPE, "gyroscope")
        )

    @property
    def _magnetic_kind(self):
        return "magnetic_field"

    @property
    def magnetometer_present(self) -> bool | None:
        return self.bridge.capabilities.get(self._magnetic_kind, {}).get("present")

    @property
    def motion_interval(self):
        # Keep motion polling and gap checks at the normal cadence.
        return self.bridge.period_ms / 1000

    def _heading_gyro(self, samples):
        kind = AndroidBridge.UNCALIBRATED_GYROSCOPE
        sample = samples[kind]
        if sample is not None:
            label = "Android_" + sample.source_id
            if label != self.sensor_label["GYRO"]:
                self._heading_yaw.reset(physical=True, reason="gyro_source")
                self.sensor_label["GYRO"] = label
                self._imu_temperature = None
                self._restore_gyro_bias()
            return sample, sample_vector(sample)
        if self.bridge.capabilities.get(kind, {}).get("gyro_integral") is True:
            return None, None
        if self.host_gyro_bias is not None:
            self.sensor_label["GYRO"] = ""
            self.host_gyro_bias = self._manual_gyro_bias = None
            self._pending_stationary_bias = None
            self._heading_yaw.reset(physical=True, reason="gyro_source")
        sample = samples["gyroscope"]
        return sample, sample_vector(sample)

    def _sync_suspend_clock(self):
        """Reflect any BOOTTIME-minus-MONOTONIC suspend delta into cached freshness refs."""
        boottime_now, monotonic_now = clock_snapshot(monotonic)
        current_delta = boottime_now - monotonic_now
        if self._boot_mono_delta is not None:
            suspend_s = current_delta - self._boot_mono_delta
            if suspend_s > 1e-3:
                if self._m_stat_observed_s is not None:
                    self._m_stat_observed_s -= suspend_s
                if (
                    self._acceleration is not None
                    and self._acceleration.freshness_ref_s is not None
                ):
                    self._acceleration = replace(
                        self._acceleration,
                        freshness_ref_s=self._acceleration.freshness_ref_s - suspend_s,
                    )
                if (
                    self._magnetic is not None
                    and self._magnetic.freshness_ref_s is not None
                ):
                    self._magnetic = replace(
                        self._magnetic,
                        freshness_ref_s=self._magnetic.freshness_ref_s - suspend_s,
                    )
                self._heading_yaw.advance_freshness_clock(suspend_s)
        self._boot_mono_delta = current_delta
        return boottime_now, monotonic_now

    def acceleration_motion(self, now):
        # Compute suspend delta strictly from a paired (boottime, monotonic) snapshot,
        # not by mixing caller-captured `now` with a fresh BOOTTIME read.
        self._sync_suspend_clock()
        return super().acceleration_motion(now)

    def update_heading_motion(self, **kwargs):
        self._sync_suspend_clock()
        return super().update_heading_motion(**kwargs)

    def _read_gyro_interval(
        self, sample, gyro, acceleration, *, boottime_now, monotonic_now
    ):
        if sample is self._gyro_sample:
            return None, None
        self._gyro_sample = sample
        endpoint = gyro_integral_endpoint(sample, gyro)
        previous = self._gyro_endpoint
        self._gyro_endpoint = endpoint
        dt_us, rate = gyro_integral_interval(previous, endpoint)
        if dt_us <= 0 or (
            self.host_gyro_bias is not None and dt_us > G_SAMPLE_MAX_AGE * 1e6
        ):
            return None, partial(self._break_gyro_interval, gyro, previous)
        freshness_ref_s = sample.freshness_ref_monotonic(
            now_boottime=boottime_now, now_monotonic=monotonic_now
        )
        received_s = (
            sample.received_monotonic
            if sample.received_monotonic is not None
            else monotonic_now
        )
        interval = GyroInterval(
            sample.stream_epoch,
            # Android numbers sensor events, while the yaw filter numbers intervals.
            self._native_gyro_seq, endpoint[1] // 1_000_000, dt_us, rate,
            self._native_gyro_seq > 0, acceleration,
            received_s,
            uncalibrated_angular_velocity=(
                rate if sample.kind == AndroidBridge.UNCALIBRATED_GYROSCOPE else None
            ),
            freshness_ref_s=freshness_ref_s,
            observed_at_s=freshness_ref_s,
        )
        self._native_gyro_seq += 1
        return interval, None

    def _break_gyro_interval(self, gyro, previous):
        if gyro is None:
            self.values["gyro_raw"][:] = np.nan
            self.values["gyro_mod"][:] = np.nan
        else:
            self._set_gyro_rate(gyro)
            if not self.supports_gyro_intervals and self.axis_test is not None:
                self.axis_test.observe_gyro(gyro, self.motion_interval)
        if previous is not None:
            self._heading_yaw.reset()
            self._magnetic_observations.clear()
        self._native_gyro_seq = 0
        self._gyro_intervals.clear()

    def _gyro_calibration_temperature(self):
        sample = self._ambient_temperature()
        if sample is not None:
            return sample.value, "Android ambient_temperature"
        return super()._gyro_calibration_temperature()

    def _stationary_gyro_temperature_source(self):
        return "Android"

    def _break_heading_mag(self):
        if self._heading_mag_endpoint is not None:
            # Leave a gap in the observation sequence on a verified break.
            self._heading_mag_seq = (self._heading_mag_seq + 1) % 2**32
            self._heading_mag_endpoint = None

    def _queue_android_heading_mag(self, magnetic, sample, gyro_epoch, *, monotonic_now):
        stream = (sample.source_id, sample.stream_epoch, sample.clock_id, gyro_epoch)
        measured_at = sample.measured_at_ns
        previous = self._heading_mag_endpoint
        if previous is not None and (
            previous[0] != stream
            or not 0 < measured_at - previous[1] <= self.motion_observation_max_gap * 1e9
        ):
            self._break_heading_mag()
        self._heading_mag_endpoint = stream, measured_at
        received_s = (
            sample.received_monotonic
            if sample.received_monotonic is not None
            else monotonic_now
        )
        self._queue_heading_magnetic(
            magnetic, epoch=gyro_epoch,
            ts_ms=measured_at // 1_000_000,
            received_at=received_s,
            freshness_ref_s=magnetic.freshness_ref_s,
        )

    @property
    def can_calibrate_mag(self):
        if self._bridge_epoch != self.bridge.epoch or not super().can_calibrate_mag:
            return False
        sample = self.bridge.latest(self._magnetic_kind, G_SAMPLE_MAX_AGE)
        return (
            sample is not None
            and (sample.source_id, sample.stream_epoch) == self._mag_source
        )

    def mag_calibration_metadata(self):
        metadata = super().mag_calibration_metadata()
        sensors = {}
        for source, sensor in _MAG_CALIBRATION_SENSORS.items():
            capability = self.bridge.capabilities.get(source, {})
            if capability.get("present") is not True:
                continue
            item = {"name": capability.get("source_id", source)}
            sensors[sensor] = item
            sample = self.bridge.samples.get(source)
            if sample is not None:
                item["clock_id"] = sample.clock_id
            if sensor != "baro":
                item["frame"] = "android_device"
        metadata.update(
            connection="android",
            sensors=sensors,
            requested_output_period_ms=self.bridge.period_ms,
            normal_output_period_ms=self.bridge.period_ms,
            magnetic_input=_MAG_CALIBRATION_SENSORS[self._magnetic_kind],
        )
        return metadata

    def mag_calibration_started(self):
        self._mag_log_endpoint = None
        self.bridge.listeners.add(self._on_calibration_event)

    def mag_calibration_stopped(self):
        self.bridge.listeners.discard(self._on_calibration_event)

    def _on_calibration_event(self, feature, sample):
        if feature == "disconnected":
            self.finish_mag_calibration("disconnected")
            return
        if feature != "sample" or sample.quality.get("valid") is False:
            return
        received_s = monotonic()
        sensor = _MAG_CALIBRATION_SENSORS.get(sample.kind)
        if sensor is None:
            return
        capture = self.mag_calibration_log
        stamp = sample.measured_at_ns
        if sensor == "baro":
            pressure_pa = sample_number(sample.values, "pressure_pa")
            if pressure_pa > 0:
                capture.record(
                    "baro", "sample", stamp, received_s, (pressure_pa / 100, None, None)
                )
            return

        vector = sample_vector(sample)
        if vector is None:
            return
        if sensor in ("mag", "mag_uncalibrated"):
            if self.bridge.latest(sample.kind, G_SAMPLE_MAX_AGE) is not sample:
                return
            if sample.kind == self._magnetic_kind:
                if (sample.source_id, sample.stream_epoch) != self._mag_source:
                    self.finish_mag_calibration("disconnected")
                    return
                # Include every delivered sample from the selected stream between polls.
                self.update_mag_calibration(self.change_axis(vector, is_mag=True))
            capture.record(sensor, "sample", stamp, received_s, vector)
            if sensor == "mag_uncalibrated":
                bias = sample_vector(sample, bias=True)
                if bias is not None:
                    capture.record(sensor, "bias", stamp, received_s, bias)
            return
        if sensor == "acc":
            if sample.quality.get("includes_gravity") is not True:
                return
            vector = tuple(axis / G for axis in vector)
        if sensor == "gyro":
            self._record_calibration_gyro(capture, sample, received_s, vector)
        else:
            capture.record(sensor, "sample", stamp, received_s, vector)

    def _record_calibration_gyro(self, capture, sample, received_s, vector):
        previous = self._mag_log_endpoint
        current = gyro_integral_endpoint(sample, vector)
        if (
            current is not None
            and previous is not None
            and current[0] == previous[0]
            and current[1] <= previous[1]
        ):
            return
        self._mag_log_endpoint = current
        dt_us, rate = gyro_integral_interval(previous, current)
        stamp = sample.measured_at_ns
        if dt_us:
            capture.record("gyro", "interval", stamp, received_s, rate, dt_us)
        else:
            capture.record("gyro", "sample", stamp, received_s, vector)

    def update_capabilities(self):
        def available(kind):
            capability = self.bridge.capabilities.get(kind, {})
            return capability.get("present") is True and capability.get("implemented") is True

        self.motion_sensor["ACC"] = available("acceleration")
        self.available_sensors["LIGHT"]["Android"] = available("light")

    def _invalidate_motion(self):
        for key in self.MOTION_VALUES:
            self.values[key] = np.full(3, np.nan)
        for key in (
            "pitch",
            "grade_pitch",
            "roll",
            "heading_rotation_vector_true_deg",
            "m_stat",
        ):
            self.values[key] = np.nan
        self._acceleration = self._magnetic = None

    def _new(self, sample):
        identity = (sample.source_id, sample.stream_epoch, sample.seq)
        previous = self._seen.get(sample.kind)
        self._seen[sample.kind] = identity
        return previous != identity

    def _check_epoch(self):
        if self._bridge_epoch != self.bridge.epoch:
            self._bridge_epoch = self.bridge.epoch
            totals = {
                key: self.values[key]
                for key in (
                    "total_ascent",
                    "total_descent",
                    "accumulated_altitude",
                )
            }
            self.reset()
            self.values.update(totals)
            self.magnetic_heading_calibration_epoch += 1

    async def update_motion(self):
        self._check_epoch()
        mag_kind = self._magnetic_kind
        samples = {
            kind: self.bridge.latest(kind, G_SAMPLE_MAX_AGE)
            for kind in (
                "acceleration",
                "gyroscope",
                AndroidBridge.UNCALIBRATED_GYROSCOPE,
                mag_kind,
            )
        }
        for kind, sample in samples.items():
            if sample is None:
                self._seen.pop(kind, None)
        self._update_rotation_vectors()
        self._update_interval_motion((self._motion_update(samples, mag_kind),))
        await self._wait_calibration_save()
        self._publish_rotation_heading()

    def _update_rotation_vectors(self):
        for kind, frame in ROTATION_VECTOR_FRAMES.items():
            sample = self.bridge.samples.get(kind)
            state = self.bridge.sample_state(kind, G_SAMPLE_MAX_AGE)
            observation = RotationVectorObservation(
                state=state,
                reference_frame=frame,
                measured_at_ns=sample.measured_at_ns if sample is not None else None,
                seq=sample.seq if sample is not None else None,
                stream_epoch=sample.stream_epoch if sample is not None else None,
                source_id=sample.source_id if sample is not None else None,
                session_id=self.bridge.session_id,
                clock_id=sample.clock_id if sample is not None else None,
            )
            if state == "available":
                if (
                    sample.quality.get("coordinate_frame") != "android_device"
                    or sample.quality.get("reference_frame") != frame
                ):
                    observation = replace(observation, state="invalid")
                else:
                    accuracy = (
                        sample_number(sample.quality, "heading_accuracy_rad")
                        if kind == "rotation_vector"
                        else math.nan
                    )
                    observation = observation.with_quaternion(
                        tuple(
                            sample_number(sample.values, key) for key in ("w", "x", "y", "z")
                        ),
                        accuracy,
                    )
            previous = self.values["rotation_vectors"][kind]
            if self.imu_db is not None and self.imu_db.active and (
                observation.state != previous.state or observation.seq != previous.seq
                or observation.stream_epoch != previous.stream_epoch
                or observation.session_id != previous.session_id
                or observation.clock_id != previous.clock_id
            ):
                self.imu_db.put_rotation(kind, observation)
            self.values["rotation_vectors"][kind] = observation

    def _motion_update(self, samples, mag_kind):
        boottime_now, now_s = self._sync_suspend_clock()
        acc_sample = samples["acceleration"]
        acc = sample_vector(acc_sample)
        acceleration = None
        if acc is not None and acc_sample.quality.get("includes_gravity") is True:
            acc_ref_s = acc_sample.freshness_ref_monotonic(
                now_boottime=boottime_now, now_monotonic=now_s
            )
            acceleration = AccelerationSample(
                tuple(axis / G for axis in acc), acc_sample.timestamp, acc_ref_s, acc_ref_s
            )

        mag_sample = samples[mag_kind]
        mag = sample_vector(mag_sample)
        magnetic = None
        if mag is not None:
            mag_ref_s = mag_sample.freshness_ref_monotonic(
                now_boottime=boottime_now, now_monotonic=now_s
            )
            magnetic = MagneticSample(mag, mag_sample.timestamp, mag_ref_s, mag_ref_s)

        gyro_sample, gyro = self._heading_gyro(samples)
        self.update_capabilities()
        self.motion_sensor.update(MAG=magnetic is not None, GYRO=gyro is not None)
        self.available_sensors["MOTION"] = {
            "Android": acceleration is not None or magnetic is not None or gyro is not None
        }
        new_acc = None
        motion_time = None
        acc_recent = False
        if acceleration is not None:
            previous = self._seen.get("acceleration")
            if previous is not None and previous[:2] != (
                acc_sample.source_id, acc_sample.stream_epoch,
            ):
                self._reset_motion_history()
                self._acceleration = None
            if self._new(acc_sample) and (
                self._acceleration is None
                or acceleration.observed_at != self._acceleration.observed_at
            ):
                new_acc = acceleration
            acc_recent = acc_sample.age(now_boottime=boottime_now) <= self.motion_observation_max_gap
            if acc_recent:
                if new_acc is not None:
                    motion_time = acc_sample.measured_at_ns / 1e9
            elif self._motion_observations:
                self._reset_motion_history()
        else:
            self._acceleration = None
            for key in ("acc_raw", "acc_mod", "acc", "acc_graph"):
                self.values[key] = np.full(3, np.nan)
            if self._motion_observations:
                self._reset_motion_history()

        new_mag, sync_magnetic = self._magnetic_update(
            mag_sample, magnetic, gyro_sample, monotonic_now=now_s,
        )
        aligned_acc = (
            acceleration.value
            if acc_recent and gyro_sample is not None
            and acc_sample.clock_id == gyro_sample.clock_id
            and abs(acc_sample.measured_at_ns - gyro_sample.measured_at_ns) <= 500_000_000
            else None
        )
        interval, missing_gyro = self._read_gyro_interval(
            gyro_sample, gyro, aligned_acc,
            boottime_now=boottime_now, monotonic_now=now_s,
        )
        if (
            self.calibrating_gyro
            and motion_time is not None and (interval is None or aligned_acc is None)
        ):
            self._reset_motion_history()
        return MotionUpdate(
            new_acc, new_mag, interval, motion_time, refresh_acceleration=acceleration is not None,
            sync_magnetic=sync_magnetic, missing_gyro=missing_gyro,
        )

    def _magnetic_update(self, sample, magnetic, gyro_sample, *, monotonic_now):
        source = (sample.source_id, sample.stream_epoch) if magnetic is not None else None
        if self.do_mag_calibration and (source is None or source != self._mag_source):
            self.finish_mag_calibration("disconnected")
        if magnetic is None:
            self._break_heading_mag()
            self._magnetic = None
            for key in ("mag_raw", "mag"):
                self.values[key] = np.full(3, np.nan)
            return None, None
        if source != self._mag_source:
            if self._mag_source is not None:
                self.magnetic_heading_calibration_epoch += 1
                self._heading_yaw.reset_magnetic_source(
                    self.magnetic_heading_calibration_epoch
                )
            self._mag_source = source
            self.sensor_label["MAG"] = "Android_" + sample.source_id
            self._restore_mag_calibration()
            self._break_heading_mag()
            self._magnetic = None
            self._magnetic_observations.clear()
            self._seen.pop(sample.kind, None)
        if not self._new(sample):
            return None, None
        if self._magnetic is not None and magnetic.observed_at == self._magnetic.observed_at:
            self._break_heading_mag()
            return None, None
        if (
            self.supports_gyro_intervals and gyro_sample is not None
            and sample.clock_id == gyro_sample.clock_id
        ):
            return magnetic, partial(
                self._queue_android_heading_mag, sample=sample,
                gyro_epoch=gyro_sample.stream_epoch,
                monotonic_now=monotonic_now,
            )
        self._break_heading_mag()
        return magnetic, None

    def _publish_rotation_heading(self):
        rv = self.values["rotation_vectors"]["rotation_vector"]
        if rv.state == "available":
            self._update_mag_declination()
        # Keep the native Android +Y direction and convert magnetic to true north.
        self.values["heading_rotation_vector_true_deg"] = (
            rv.azimuth_deg + self.config.G_IMU_MAG_DECLINATION
        ) % 360

    def _ambient_temperature(self):
        sample = self.bridge.latest("ambient_temperature", G_SAMPLE_MAX_AGE)
        return self._temperature_sample(sample, minimum=self.MIN_TEMPERATURE_C)

    @staticmethod
    def _temperature_sample(sample, *, minimum=-math.inf):
        if sample is not None:
            value = sample.values.get("temperature_c")
            if type(value) in (int, float) and value >= minimum:
                return TemperatureSample.from_reading(value, monotonic())
        return None

    async def update_environment(self):
        self._check_epoch()
        self.values["timestamp"] = datetime.now()
        ambient = self._ambient_temperature()
        self.values["temperature"] = ambient.value if ambient is not None else math.nan
        self.available_sensors["TEMPERATURE"] = {"Android": ambient is not None}

        pressure_sample = self.bridge.latest("pressure", G_SAMPLE_MAX_AGE)
        self._publish_temperature("imu", "Android", self._temperature_sample(self._gyro_sample))
        baro = self._temperature_sample(pressure_sample, minimum=self.MIN_TEMPERATURE_C)
        if baro is None and ambient is not None:
            baro = TemperatureSample(ambient.value, monotonic())
        self._publish_temperature("baro", "Android", baro)
        pressure = (
            sample_number(pressure_sample.values, "pressure_pa")
            if pressure_sample is not None
            else math.nan
        )
        has_pressure = pressure > 0
        self.available_sensors["PRESSURE"] = {"Android": has_pressure}
        if has_pressure:
            previous = self._seen.get("pressure")
            if previous is None or previous[:2] != (
                pressure_sample.source_id,
                pressure_sample.stream_epoch,
            ):
                if previous is not None:
                    self.advance_baro_calibration_epoch()
                self.values["pre_altitude"] = np.nan
                self.average_val["altitude"][:] = np.nan
                self.timestamp_array = [None] * self.timestamp_size
                self.timestamp_mono_array = [None] * self.timestamp_size
                self.vspeed_array = [np.nan] * self.vspeed_window_size
            self.values["pressure_raw"] = self.values["pressure_mod"] = self.values[
                "pressure"
            ] = (pressure / 100)
            if self._new(pressure_sample):
                self.timestamp_array = self.timestamp_array[1:] + [
                    pressure_sample.timestamp
                ]
                boot_s, mono_s = clock_snapshot(monotonic)
                observed_at = pressure_sample.freshness_ref_monotonic(
                    now_boottime=boot_s, now_monotonic=mono_s
                )
                self.calc_altitude(observed_at_s=observed_at, record_sample=True)
        else:
            if self._seen.pop("pressure", None) is not None:
                self.advance_baro_calibration_epoch()
            for key in (
                "pressure_raw",
                "pressure_mod",
                "pressure",
                "altitude",
                "vertical_speed",
            ):
                self.values[key] = np.nan
            self.values["pre_altitude"] = np.nan
            self.average_val["altitude"][:] = np.nan
        light_sample = self.bridge.latest("light", G_SAMPLE_MAX_AGE)
        light = (
            sample_number(light_sample.values, "illuminance_lux")
            if light_sample is not None
            else math.nan
        )
        self.values["light"] = light if light >= 0 else np.nan
        self._read_battery(self.bridge.latest("battery", G_BATTERY_MAX_AGE))

    def _read_battery(self, sample):
        source = sample.values if sample is not None else {}
        battery = {key: sample_number(source, key) for key in self.BATTERY_NUMBERS}
        if not 0 <= battery["battery_percentage"] <= 100:
            battery["battery_percentage"] = math.nan
        for key in (
            "battery_voltage_v",
            "remaining_charge_ah",
            "charge_time_remaining_s",
        ):
            if battery[key] < 0:
                battery[key] = math.nan
        battery["charge_state"] = source.get("charge_state", "unknown")
        if battery["charge_state"] not in (
            "charging",
            "discharging",
            "not_charging",
            "full",
            "unknown",
        ):
            battery["charge_state"] = "unknown"
        battery["charge_rate_class"] = source.get("charge_rate_class", "unknown")
        if battery["charge_rate_class"] not in ("slow", "normal", "fast", "unknown"):
            battery["charge_rate_class"] = "unknown"
        power = source.get("external_power_connected")
        battery["external_power_connected"] = power if type(power) is bool else None
        sources = source.get("power_sources")
        battery["power_sources"] = (
            tuple(sources)
            if isinstance(sources, list)
            and all(isinstance(item, str) for item in sources)
            else None
        )
        battery["health"] = (
            source.get("health") if isinstance(source.get("health"), str) else None
        )
        count = source.get("cycle_count")
        battery["cycle_count"] = count if type(count) is int and count >= 0 else None
        battery["quality"] = sample.quality.copy() if sample is not None else {}
        battery["timestamp"] = sample.timestamp if sample is not None else None
        battery["status"] = self.bridge.sample_state("battery", G_BATTERY_MAX_AGE)
        self.values["battery"] = battery
        self.values["battery_percentage"] = battery["battery_percentage"]
        self.values["battery_charge_state"] = battery["charge_state"]
        self.values["voltage_battery"] = battery["battery_voltage_v"]
        self.values["current_battery"] = battery["battery_current_a"]
        self.values["voltage_out"] = self.values["current_out"] = np.nan
        self.available_sensors["BATTERY"] = {"Android": sample is not None}
