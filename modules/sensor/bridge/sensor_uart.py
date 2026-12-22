import asyncio
from datetime import datetime, timedelta
from functools import partial
import math
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np

from modules.app_logger import app_logger
from modules.utils.sensor_clock import ShortWindowClockFreshness
from modules.utils.sensor_samples import AccelerationSample, MagneticSample, TemperatureSample

from ..sensor_i2c import SensorI2C
from ..sensor_imu import GyroInterval, MotionUpdate

if TYPE_CHECKING:
    from .bridge_uart import UARTBridge

_G_MAG_CALIBRATION_PERIOD_MS = 100
_UART_SENSOR_SETTINGS = {
    "acc": {"name": "BMI270", "frame": "bmi270_chip", "odr_hz": 50},
    "gyro": {"name": "BMI270", "frame": "bmi270_chip", "odr_hz": 50},
    "mag": {"name": "BMM150", "frame": "bmm150_chip", "odr_hz": 10},
    "baro": {
        "name": "BMP580",
        "odr_hz": 45,
        "pressure_oversampling": 32,
        "temperature_oversampling": 2,
        "pressure_iir": 63,
        "temperature_iir": 1,
    },
}


class SensorUARTBridge(SensorI2C):
    G_SOURCE_CLOCK_DRIFT_PPM = 100  # Allow for the relative nRF and host clock rates.

    @property
    def motion_observation_interval(self):
        return self.bridge.active_period_ms / 1000

    @property
    def supports_gyro_intervals(self):
        if not self.bridge.connected:
            return False
        sample = self.bridge.samples.get("bmi270")
        return self.bridge.sensor_protocol == "sensors/2" or (
            sample is not None and sample.dt_us is not None
        )

    def __init__(self, config, values, bridge: "UARTBridge"):
        self.bridge = bridge
        self._epoch = bridge.epoch
        self._motion_control_boundary = None
        self._last_seq = {}
        self._previous_imu = None
        self._mag_period_task = None
        self._freshness_clock = ShortWindowClockFreshness(
            clock_id="nrf_uptime",
            on_reset=self._on_freshness_clock_reset,
        )
        self._last_imu_freshness = None
        super().__init__(config, values)

    def _on_freshness_clock_reset(self, reason, epoch, received_at):
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.event(
                "clock_freshness_reset",
                source="uart",
                clock_id="nrf_uptime",
                reason=reason,
                epoch=epoch,
                received_at=received_at,
            )

    def reset(self, *, discard_pending=True):
        super().reset()
        self._last_seq.clear()
        self._freshness_clock.reset()
        self._last_imu_freshness = None
        self._discard_bridge_motion(discard_pending=discard_pending)

    def start_coroutine(self):
        self.bridge.sample_observers.add(self._record_baro_sample)
        super().start_coroutine()

    def sensor_init(self):
        super().sensor_init()
        self.sensor_label["GYRO"] = "BMI270"
        self._restore_gyro_bias()
        self.sensor["i2c_imu"] = SimpleNamespace(acceleration=None, gyro=None)
        self.sensor["i2c_mag"] = SimpleNamespace(magnetic=None)
        self.sensor["i2c_baro_temp"] = SimpleNamespace(pressure=None, temperature=None)
        self.sensor["lux"] = SimpleNamespace(lux=None)
        self.available_sensors["MOTION"].update(BMI270=True, BMM150=True)
        self.available_sensors["PRESSURE"]["BMP581"] = True
        self.available_sensors["LIGHT"]["LTR308ALS"] = True
        self.motion_sensor.update(ACC=True, GYRO=True, MAG=True)

    @property
    def can_calibrate_mag(self):
        return (
            self._epoch == self.bridge.epoch
            and self.bridge.latest("bmm150") is not None
        )

    def mag_calibration_metadata(self):
        # UART has no host I2C devices.
        metadata = super().mag_calibration_metadata()
        metadata.update(
            connection="uart",
            sensors=_UART_SENSOR_SETTINGS,
            sensor_clocks={sensor: "nrf_uptime" for sensor in _UART_SENSOR_SETTINGS},
            requested_output_period_ms=_G_MAG_CALIBRATION_PERIOD_MS,
            normal_output_period_ms=self.bridge.period_ms,
        )
        if "fw" in self.bridge.system_status:
            metadata["controller_firmware"] = self.bridge.system_status["fw"]
        return metadata

    def mag_calibration_started(self):
        self.bridge.period_override_ms = _G_MAG_CALIBRATION_PERIOD_MS
        self.bridge.sample_observers.add(self._record_calibration_sample)
        self.bridge.disconnect_observer = self._mag_calibration_disconnected
        self._schedule_mag_period(
            _G_MAG_CALIBRATION_PERIOD_MS, self.mag_calibration_log
        )

    def _mag_calibration_disconnected(self):
        self.finish_mag_calibration("disconnected")

    def finish_mag_calibration(self, status="finished"):
        capture = self.mag_calibration_log
        if status == "finished" and capture is not None:
            self._update_motion()
            # Draining a fresh sample can already have finished the session.
            if self.mag_calibration_log is not capture:
                return
        super().finish_mag_calibration(status)

    def mag_calibration_stopped(self):
        self.bridge.period_override_ms = None
        self.bridge.sample_observers.discard(self._record_calibration_sample)
        self.bridge.disconnect_observer = None
        if self.bridge.connected and self._epoch == self.bridge.epoch:
            self._schedule_mag_period(self.bridge.period_ms, None)
        # After a transport disconnect or controller restart, _configure restores it.

    def _schedule_mag_period(self, period, capture):
        self._mag_period_task = asyncio.create_task(
            self._set_mag_period(
                self._mag_period_task, self.bridge.epoch, period, capture
            )
        )

    async def _set_mag_period(self, previous, epoch, period, capture):
        if previous is not None:
            await previous
        if (
            self.bridge.epoch != epoch
            or not self.bridge.connected
            or (capture is not None and self.mag_calibration_log is not capture)
        ):
            return
        try:
            await self.bridge.set_sensor_period(period)
        except (OSError, RuntimeError, TimeoutError) as error:
            app_logger.warning("[MAG] UART period %s ms failed: %s", period, error)
            if capture is None:
                if self.bridge.epoch == epoch:
                    self.bridge.request_reconfigure()
            elif self.mag_calibration_log is capture:
                self.finish_mag_calibration("period_error")
        else:
            if capture is not None and self.mag_calibration_log is capture:
                capture.metadata["period_confirmed_s"] = time.monotonic()

    async def wait_mag_calibration_log(self):
        await super().wait_mag_calibration_log()
        if self._mag_period_task is not None:
            await self._mag_period_task

    def _record_calibration_sample(self, sample):
        capture = self.mag_calibration_log
        stamp = sample.ts_ms * 1_000_000
        fields = sample.values
        if sample.sensor == "bmi270":
            kind = "interval" if sample.dt_us is not None else "sample"
            capture.record(
                "acc",
                kind,
                stamp,
                sample.received_at,
                tuple(fields[f"a{axis}_g"] for axis in "xyz"),
                sample.dt_us,
            )
            capture.record(
                "gyro",
                kind,
                stamp,
                sample.received_at,
                tuple(fields[f"g{axis}_rads"] for axis in "xyz"),
                sample.dt_us,
            )
        elif sample.sensor == "bmm150":
            capture.record(
                "mag",
                "sample",
                stamp,
                sample.received_at,
                tuple(fields[f"m{axis}_ut"] for axis in "xyz"),
            )
        elif sample.sensor == "bmp580":
            capture.record(
                "baro",
                "sample",
                stamp,
                sample.received_at,
                (fields["pressure_hpa"], fields["temperature_c"], None),
            )

    def _invalidate_readings(self):
        preserved = {
            key: self.values[key]
            for key in (
                "total_ascent",
                "total_descent",
                "accumulated_altitude",
            )
        }
        # The bridge already removed the old epoch; retain its newly arrived data.
        self.reset(discard_pending=False)
        self.values.update(preserved)

    def _new_sample(self, sample):
        if sample is None or self._last_seq.get(sample.sensor) == sample.seq:
            return None
        self._last_seq[sample.sensor] = sample.seq
        return sample

    def _check_epoch(self):
        if self._epoch != self.bridge.epoch:
            self._epoch = self.bridge.epoch
            self._motion_control_boundary = None
            self._freshness_clock.reset(
                reason="epoch_change",
                epoch=self._epoch,
                received_at=time.monotonic(),
            )
            self._invalidate_readings()

    def flush_imu_log(self):
        # Finish packets already accepted by the UART before ending this session.
        self._check_epoch()
        self._update_motion()
        self._update_imu_diagnostics()
        super().flush_imu_log()

    async def update_motion(self):
        self._check_epoch()
        self._update_motion()
        await self._wait_calibration_save()
        if self.do_mag_calibration and not self.motion_sensor["MAG"]:
            self.finish_mag_calibration("disconnected")

    async def update_environment(self):
        self._check_epoch()
        self.values["timestamp"] = datetime.now()
        self._update_baro()
        self._update_light()
        self._record_barometer_temperature("BMP580")
        self._update_imu_diagnostics()

    def _update_imu_diagnostics(self):
        for sample in self.bridge.drain("bmi270_aux"):
            values = sample.values
            # Reuse the gyro clock mapping without making aux packets part of it.
            age = self._heading_yaw.source_age(sample, sample.received_at)
            observed_at = sample.received_at - age if math.isfinite(age) else sample.received_at
            temperature = TemperatureSample.from_reading(values["temperature_c"], observed_at)
            self._publish_temperature("imu", "BMI270", temperature)
            if "nrf_temperature_c" in values:
                self._publish_temperature(
                    "nrf", "nRF52840",
                    TemperatureSample(values["nrf_temperature_c"], observed_at),
                )
            self._record_gyro_offset(
                "bmi270_chip",
                observed_at,
                tuple(values[f"off_{axis}_rads"] for axis in "xyz"),
                raw=tuple(values[f"off_{axis}_raw"] for axis in "xyz"),
                temperature=temperature.value if temperature is not None else None,
                only_changed=True,
            )
        if self.bridge.latest("bmi270_aux") is None:
            self._publish_temperature("imu", "BMI270", None)

    def _gyro_calibration_temperature(self):
        sample = self.bridge.latest("bmi270_aux")
        if sample is None or not math.isfinite(sample.values["temperature_c"]):
            return math.nan, None
        return sample.values["temperature_c"], "BMI270"

    def _check_motion_control_boundary(self):
        boundary = self.bridge.motion_control_boundary
        if boundary is not None and boundary != self._motion_control_boundary:
            self._motion_control_boundary = boundary
            self._reset_motion_event_window(after_s=boundary)
            self._reset_motion_history()

    def current_motion_window(self, now):
        self._check_epoch()
        self._check_motion_control_boundary()
        return super().current_motion_window(now)

    def _stamp_freshness(self, imu_samples, mag_samples, imu_recent):
        # Observe each real sample once in receipt order on the shared nRF clock.
        refs = {}
        ordered = []
        for idx, sample in enumerate(imu_samples):
            ordered.append((sample.received_at, 0, idx, sample))
        for idx, sample in enumerate(mag_samples):
            ordered.append((sample.received_at, 1, idx, sample))
        ordered.sort(key=lambda item: (item[0], item[1], item[2]))
        for _, _, _, sample in ordered:
            refs[id(sample)] = self._freshness_clock.observe(
                epoch=sample.epoch,
                source_s=sample.ts_ms / 1000,
                received_at=sample.received_at,
                stream=sample.sensor,
            )
        if imu_samples:
            last_imu = imu_samples[-1]
            self._last_imu_freshness = (
                last_imu.epoch,
                last_imu.seq,
                refs[id(last_imu)],
            )
        if imu_recent is None:
            self._last_imu_freshness = None
        elif (
            self._last_imu_freshness is None
            or self._last_imu_freshness[:2] != (imu_recent.epoch, imu_recent.seq)
        ):
            ref_s = self._freshness_clock.observe(
                epoch=imu_recent.epoch,
                source_s=imu_recent.ts_ms / 1000,
                received_at=imu_recent.received_at,
                stream=imu_recent.sensor,
            )
            self._last_imu_freshness = (imu_recent.epoch, imu_recent.seq, ref_s)
        return refs

    def _update_motion(self):
        self._check_motion_control_boundary()
        imu_recent = self.bridge.latest(
            "bmi270", max_age=max(2.0, self.motion_observation_max_gap)
        )
        mag_recent = self.bridge.latest("bmm150")
        imu_samples = self.bridge.drain("bmi270")
        mag_samples = self.bridge.drain("bmm150")
        if imu_recent is None:
            # Delayed interval packets can still connect to the last endpoint.
            imu_samples = [imu for imu in imu_samples if imu.dt_us is not None]
        if mag_recent is None:
            mag_samples.clear()
        freshness_refs = self._stamp_freshness(imu_samples, mag_samples, imu_recent)
        motion_fresh = False
        if imu_recent is not None:
            # Keep the 100 ppm mapping strictly for cross-sensor alignment (Item 7).
            self._heading_yaw.observe_clock(imu_recent)
            last_fresh = self._last_imu_freshness
            if (
                last_fresh is not None
                and last_fresh[:2] == (imu_recent.epoch, imu_recent.seq)
                and last_fresh[2] is not None
            ):
                motion_fresh = (
                    time.monotonic() - last_fresh[2] <= self.motion_observation_max_gap
                )
        if not motion_fresh and self._motion_observations:
            self._reset_motion_history()
        self.motion_sensor["ACC"] = imu_recent is not None or bool(imu_samples)
        self.motion_sensor["GYRO"] = self.motion_sensor["ACC"]
        self.motion_sensor["MAG"] = mag_recent is not None
        capture = self.mag_calibration_log
        self._update_interval_motion(self._motion_updates(
            imu_samples, mag_samples, imu_recent, motion_fresh, capture, freshness_refs,
        ))

        if mag_recent is None:
            for key in ("mag_raw", "mag"):
                self.values[key] = np.full(3, np.nan)
            self._magnetic = None

        if imu_recent is None:
            self.motion_sensor["ACC"] = self.motion_sensor["GYRO"] = False
            if self._motion_event_samples:
                self._reset_motion_event_window(after_s=self._motion_event_after_s)
            self.values["motion_event_totals"] = (np.nan, np.nan)
            self.values["m_stat"] = np.nan
            self._acceleration = None
            for key in ("acc_raw", "acc_mod", "acc", "gyro_raw", "gyro_mod"):
                self.values[key] = np.full(3, np.nan)
            self.values["motion"] = np.nan

        if not self.supports_gyro_intervals:
            self._gyro_intervals.clear()
            self._magnetic_observations.clear()
            self._heading_yaw.reset()

    def _motion_updates(
        self, imu_samples, mag_samples, imu_recent, motion_fresh, capture, freshness_refs,
    ):
        # UARTBridge has already rejected duplicate and out-of-order samples.
        for imu in imu_samples:
            if imu_recent is not None:
                self.update_motion_events(imu.motion_events, imu.received_at, imu.ts_ms)
            values = imu.values
            observed_at, observed_at_s = self._observation_time(imu)
            freshness_ref_s = freshness_refs.get(id(imu))
            acc = None
            if (
                self._acceleration is None
                or observed_at_s != self._acceleration.observed_at_s
            ):
                acc = AccelerationSample(
                    (values["ax_g"], values["ay_g"], values["az_g"]),
                    observed_at,
                    observed_at_s,
                    freshness_ref_s,
                )
            rate = tuple(values[key] for key in ("gx_rads", "gy_rads", "gz_rads"))
            self._motion_dt = (
                imu.dt_us / 1_000_000 if imu.dt_us is not None else self.motion_interval
            )
            previous = self._previous_imu
            consecutive = (
                previous is not None
                and previous.epoch == imu.epoch
                and (imu.seq - previous.seq) % 2**32 == 1
            )
            continuous = (
                consecutive and imu.dt_us is not None and previous.dt_us is not None
                and abs((imu.ts_ms - previous.ts_ms) * 1000 - imu.dt_us) <= 1000
            )
            if not consecutive or (imu.dt_us is not None and not continuous):
                self._reset_motion_history()
            self._previous_imu = imu
            update = MotionUpdate(
                acceleration=acc,
                motion_time=(
                    imu.ts_ms / 1000 if motion_fresh and (
                        self._motion_control_boundary is None
                        or imu.received_at > self._motion_control_boundary
                    ) else None
                ),
            )
            if imu.dt_us is None:
                self.sensor["i2c_imu"].gyro = rate
                update.missing_gyro = self.read_gyro
            else:
                update.gyro = GyroInterval(
                    imu.epoch, imu.seq, imu.ts_ms, imu.dt_us, rate, continuous,
                    acc.value if acc is not None else None, imu.received_at,
                    freshness_ref_s=freshness_ref_s,
                )
            basis = self.magnetic_heading_calibration_epoch
            yield update
            if (
                basis != self.magnetic_heading_calibration_epoch
                or self._calibration_save_task is not None
            ):
                # The remaining batch was measured before the calibration change.
                return

        for mag in mag_samples:
            if capture is not None and mag.received_at < capture.started_s:
                continue
            observed_at, observed_at_s = self._observation_time(mag)
            freshness_ref_s = freshness_refs.get(id(mag))
            if (
                self._magnetic is None
                or observed_at_s != self._magnetic.observed_at_s
            ):
                values = mag.values
                yield MotionUpdate(
                    magnetic=MagneticSample(
                        (values["mx_ut"], values["my_ut"], values["mz_ut"]),
                        observed_at,
                        observed_at_s,
                        freshness_ref_s,
                        received_at_s=mag.received_at,
                    ),
                    motion_time=None,
                    sync_magnetic=partial(
                        self._queue_heading_magnetic, epoch=mag.epoch, seq=mag.seq,
                        ts_ms=mag.ts_ms, received_at=mag.received_at,
                        freshness_ref_s=freshness_ref_s,
                    ),
                )

    def _observation_time(self, sample):
        self._heading_yaw.observe_clock(sample)
        now_s = time.monotonic()
        age = self._heading_yaw.source_age(sample, now_s)
        return datetime.now() - timedelta(seconds=age), now_s - age

    def _discard_bridge_motion(self, *, discard_pending=True):
        if discard_pending:
            self.bridge.drain("bmi270")
            self.bridge.drain("bmm150")
        self._previous_imu = None

    def invalidate_motion_basis(self, *, reset=False, advance_epoch=True):
        super().invalidate_motion_basis(reset=reset, advance_epoch=advance_epoch)
        self._discard_bridge_motion()

    def update_pitch_roll_calibration_state(self, show_popup=True):
        started = super().update_pitch_roll_calibration_state(show_popup=show_popup)
        if started:
            self._discard_bridge_motion()
            self._clear_heading_observations()
            self._heading_yaw.reset()
        return started

    def quit(self):
        self.bridge.sample_observers.discard(self._record_baro_sample)
        super().quit()

    def _record_baro_sample(self, sample):
        if sample.sensor != "bmp580":
            return
        self._check_epoch()
        observed_at = self._baro_observed_at(sample)
        pressure = sample.values["pressure_hpa"]
        if pressure > 0:
            self._record_baro_altitude_sample(
                observed_at, self._pressure_to_altitude(pressure)
            )
        self._record_pressure_sample(
            "BMP580",
            pressure,
            sample.received_at,
            observed_at=observed_at,
            measured_at_ns=sample.ts_ms * 1_000_000,
            clock_id="nrf_uptime",
            stream_epoch=sample.epoch,
            seq=sample.seq,
        )

    def _baro_observed_at(self, sample):
        age = self._heading_yaw.source_age(sample, sample.received_at)
        return sample.received_at - age if math.isfinite(age) else sample.received_at

    def _update_baro(self):
        baro = self.bridge.latest("bmp580")
        if self._new_sample(baro) is not None:
            self.sensor["i2c_baro_temp"].pressure = baro.values["pressure_hpa"]
            self.sensor["i2c_baro_temp"].temperature = baro.values["temperature_c"]
            if self.read_baro_temp():
                self.timestamp_array[:-1] = self.timestamp_array[1:]
                self.timestamp_array[-1] = self.values["timestamp"]
                latest = self.latest_baro_sample()
                observed_at = (
                    latest[0] if latest is not None else self._baro_observed_at(baro)
                )
                self.calc_altitude(observed_at_s=observed_at, record_sample=False)
        elif baro is None:
            if self._last_seq.pop("bmp580", None) is not None or self._baro_samples:
                self.advance_baro_calibration_epoch()
                self.timestamp_array[:] = [None] * self.timestamp_size
                self.timestamp_mono_array[:] = [None] * self.timestamp_size
                self.vspeed_array[:] = [np.nan] * self.vspeed_window_size
            for key in (
                "pressure_raw",
                "pressure_mod",
                "pressure",
                "temperature",
                "baro_temperature",
                "altitude",
                "pre_altitude",
                "vertical_speed",
            ):
                self.values[key] = np.nan

    def _update_light(self):
        light = self.bridge.latest("ltr308als")
        if self._new_sample(light) is not None:
            self.sensor["lux"].lux = light.values["lux"]
            self.read_light()
        elif light is None:
            self.values["light"] = np.nan
