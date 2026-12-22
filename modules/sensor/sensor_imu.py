"""IMU observations, mounting calibration and magnetic heading processing."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
from statistics import quantiles
import time
from time import monotonic
from typing import Literal

import numpy as np

try:
    from pygeomag import GeoMag, decimal_year_from_date
    from pygeomag.wmm.wmm_2025 import WMM_2025
except ModuleNotFoundError:
    GeoMag = None

from modules.app_logger import app_logger
from modules.helper.state import RIDING_ROLL_AUTO_STATUS
from modules.logger.mag_calibration import (
    MagCalibrationLog,
    format_mag_calibration_feedback,
    mag_calibration_vector,
)
from modules.sensor.imu_axis_diagnostics import AxisTest
from modules.sensor.motion_state import MOTION_EVENT_WINDOW_MS, MotionState, MotionWindow
from modules.utils import is_finite_number
from modules.utils.sensor_samples import AccelerationSample, MagneticSample, TemperatureSample
from modules.utils.imu_geometry import GRAVITY_MPS2 as G, axis_labels, level, pitch_roll
from modules.utils.straight_motion import StraightMotion
from modules.utils.synchronized_yaw import (
    HeadingMotionResult,
    SynchronizedYaw,
    TimedMagneticSample,
)

X, Y, Z = 0, 1, 2
_USE_ACCELERATION_TIMESTAMP = "wall"
_WMM_EPOCH = 2025
# The calibration log buffers every sample; 5 minutes is about 12 MB at 50 Hz.
_MAG_CALIBRATION_TIMEOUT_S = 300.0
G_MOTION_QUEUE_SIZE = 64
G_MOTION_WINDOW_SECONDS = 2.0
_STATIONARY_CALIBRATION_SETTLE_S = 2.0
_GYRO_CALIBRATION_MAX_RATE = 0.05  # rad/s
G_STATIONARY_BIAS_MAX_DELTA_RAD_S = 0.005
_GYRO_BIAS_VERSION = 1
# LSM6DS3TR-C's typical zero-rate offset is specified per axis.
_GYRO_CALIBRATION_INITIAL_RATE_LIMITS = {"LSM6DS3TRC": math.radians(6)}
_GYRO_CALIBRATION_MAX_RATE_STD = math.radians(0.05)  # Per-axis SD of interval means.
_GYRO_CALIBRATION_MAX_ACC_STD = 0.02  # g per axis


def _finite_number(value):
    try:
        return not isinstance(value, bool) and is_finite_number(value)
    except OverflowError:
        return False


def _gyro_bias_record(bias, updated_at_utc, temperature_c, temperature_source, source):
    if not _finite_number(temperature_c):
        temperature_c = temperature_source = None
    return {
        "version": _GYRO_BIAS_VERSION,
        "bias": tuple(map(float, bias)),
        "updated_at_utc": float(updated_at_utc) if updated_at_utc is not None else None,
        "temperature_c": float(temperature_c) if temperature_c is not None else None,
        "temperature_source": temperature_source,
        "source": source,
    }


def _validated_gyro_bias(record, source):
    if not isinstance(record, dict):
        return None
    try:
        version = record["version"]
        bias = record["bias"]
        updated = record["updated_at_utc"]
        temp = record["temperature_c"]
        sensor = record["temperature_source"]
        if (
            type(version) is not int or version != _GYRO_BIAS_VERSION
            or not isinstance(record["source"], str) or record["source"] != source
            or not isinstance(bias, (tuple, list)) or len(bias) != 3
            or not all(map(_finite_number, bias))
            or (updated is not None and not _finite_number(updated))
            or (temp is not None and (sensor is None or not _finite_number(temp)))
            or (sensor is not None and (not isinstance(sensor, str) or not sensor.strip()))
        ):
            return None
    except KeyError:
        return None
    return _gyro_bias_record(bias, updated, temp, sensor, source)


def _trim_motion_window(samples, cutoff):
    # Retain the sample at or just before the window's left edge.
    while len(samples) > 1 and samples[1][0] <= cutoff:
        samples.popleft()


def motion_event_counts_since(totals, baseline):
    return tuple(
        current - previous if current >= previous else np.nan
        for current, previous in zip(totals, baseline, strict=True)
    )


@dataclass(frozen=True)
class GyroInterval:
    """Mean angular velocity in rad/s over the measured interval.

    Adapters supply sensor axes. The motion update converts to body axes for yaw and logging.
    """

    epoch: int
    seq: int
    ts_ms: int
    dt_us: int
    angular_velocity: tuple[float, float, float]
    continuous: bool
    acceleration: tuple[float, float, float] | None = None
    received_at: float = math.nan
    debug_id: tuple[int, int | None] | None = None
    uncalibrated_angular_velocity: tuple[float, float, float] | None = None
    freshness_ref_s: float | None = None
    observed_at_s: float | None = None


@dataclass(slots=True)
class MotionUpdate:
    acceleration: AccelerationSample | None = None
    magnetic: MagneticSample | None = None
    gyro: GyroInterval | None = None  # In sensor axes at this boundary.
    # Native polling uses wall time; bridge histories use their device clock.
    motion_time: float | None | Literal["wall"] = _USE_ACCELERATION_TIMESTAMP
    refresh_acceleration: bool = False
    gyro_read_at: datetime | None = None
    sync_magnetic: Callable[[MagneticSample], None] | None = None
    missing_gyro: Callable[[], None] | None = None


class SensorIMU:
    """Share IMU processing while each transport owns its observations."""

    G_MOTION_VERTICAL_VARIANCE_THRESHOLD_G2 = 0.015**2  # 15 mg standard deviation.
    G_SOURCE_CLOCK_DRIFT_PPM = 0
    MAG_CALIBRATION_MOTION_INTERVAL_S = 0.1
    RIDING_ROLL_MIN_STRAIGHT_S = 300.0
    RIDING_ROLL_MIN_ACCELERATION_SAMPLES = 3
    axis_test = None
    imu_db = None
    supports_gyro_intervals = False
    motion_elements = (
        "pitch",
        "roll",
        "grade_pitch",
        "motion",
        "m_stat",
        "any_motion",
        "no_motion",
    )
    elements_vec = (
        "acc_raw",
        "acc_mod",
        "acc",
        "acc_graph",
        "gyro_raw",
        "gyro_mod",
        "mag_raw",
        "mag_center",
        "mag_scale",
        "mag",
    )

    mag_calibration_log = None
    do_pitch_roll_calibration = False
    do_gyro_calibration = False
    mag_calib_ready = False

    # for graph
    graph_keys = ("g_acc",)

    def init_motion(self):
        self._imu_temperature = self._baro_temperature = None
        self.motion_for_display = MotionState.UNKNOWN
        self.host_gyro_bias = None  # In sensor axes, when the host owns calibration.
        self._manual_gyro_bias = None
        self._pending_stationary_bias = None
        self._gyro_bias_updated = False
        self._calibration_save_task = None
        self.magnetic_heading_calibration_epoch = 0
        self.on_motion_update = None
        self.values_mod = {"mag_min": None, "mag_max": None}
        self._configure_axes()
        self._gyro_intervals = deque(maxlen=G_MOTION_QUEUE_SIZE)
        self._magnetic_observations = deque(maxlen=G_MOTION_QUEUE_SIZE)
        self._heading_yaw = SynchronizedYaw(
            clock_drift_ppm=self.G_SOURCE_CLOCK_DRIFT_PPM
        )
        self._heading_yaw.on_gyro_bias = self._record_stationary_gyro_offset
        self._last_logged_gyro_offsets = {}
        self._heading_mag_seq = 0
        self._motion_event_samples = deque()
        self._motion_window = None
        self._motion_event_after_s = None
        self._motion_event_epoch = 0
        self._native_gyro_seq = 0
        self._stationary_calibration_measure_after_s = None
        self._pitch_roll_calibration_details = {}
        self._pitch_roll_variance_min_order = 0
        self._riding_roll_done = False
        self._motion_save_task = None
        self._motion_save_pending = False
        self._straight_motion = StraightMotion()
        self._riding_roll_acceleration = deque()
        self._riding_roll_samples = []
        self._riding_roll_straight_s = 0.0
        self._riding_roll_previous_center_s = None
        self._riding_roll_gps_fix_s = None
        self.motion_sensor = {
            "ACC": False,
            "GYRO": False,
            "MAG": False,
            "QUATERNION": False,
        }
        self.sensor_label = {"MAG": "", "GYRO": ""}
        self.values.update(fixed_pitch=0.0, fixed_roll=0.0)
        self.mag_calibration_log = None
        self.last_mag_calibration_result = None
        self._mag_calibration_writes = set()
        self._mag_declination_pending = True
        self._geomagnetic_model = None

    def restore_motion(self):
        self._restore_mag_calibration()
        for k in ("fixed_pitch", "fixed_roll"):
            self.values[k] = self.config.state.get_value(k, 0.0)
        self._riding_roll_done = (
            self.config.state.get_value(RIDING_ROLL_AUTO_STATUS, None) == "done"
        )
        if self.host_gyro_bias is not None:
            self._restore_gyro_bias()

    def _reset_mag_parameters(self):
        self.mag_calib_ready = False
        self.values["mag_center"] = np.zeros(3)
        self.values["mag_scale"] = np.ones(3)

    def _restore_mag_calibration(self):
        self._reset_mag_parameters()
        for k in ("mag_min", "mag_max"):
            self.values_mod[k] = self.config.state.get_value(
                f"{k}_{self.sensor_label['MAG']}", None
            )
        self.calc_mag_scales()

    def _trusted_utc(self, mono_s=None):
        logger = self.config.logger
        return logger.trusted_utc_now(mono_s) if logger is not None else None

    def _restore_gyro_bias(self):
        label = self.sensor_label["GYRO"]
        state = self.config.state
        manual = _validated_gyro_bias(state.get_value(f"gyro_bias_{label}", None), "manual")
        self._manual_gyro_bias = manual["bias"] if manual is not None else None
        self.host_gyro_bias = self._manual_gyro_bias or (0.0, 0.0, 0.0)
        self._gyro_bias_updated = False
        self._pending_stationary_bias = _validated_gyro_bias(
            state.get_value(f"gyro_stationary_bias_{label}", None), "stationary"
        )
        self._try_apply_pending_stationary_bias()

    def _initial_gyro_rate_limit(self):
        return _GYRO_CALIBRATION_INITIAL_RATE_LIMITS.get(
            self.sensor_label["GYRO"], _GYRO_CALIBRATION_MAX_RATE
        )

    def _stationary_bias_in_range(self, effective_bias, residual):
        max_delta = G_STATIONARY_BIAS_MAX_DELTA_RAD_S + 1e-12
        if self._manual_gyro_bias is not None:
            delta = np.subtract(effective_bias, self._manual_gyro_bias)
            return np.linalg.norm(delta) <= max_delta
        return (
            np.linalg.norm(residual) <= max_delta
            and np.linalg.norm(effective_bias) <= self._initial_gyro_rate_limit()
        )

    def _try_apply_pending_stationary_bias(self, trusted_now_utc=None):
        saved = self._pending_stationary_bias
        self._pending_stationary_bias = None
        if saved is None or self._gyro_bias_updated or self.host_gyro_bias is None:
            return
        # Keep the host baseline in sensor axes and restore only the FLU residual.
        residual = self._axis_transform @ np.subtract(saved["bias"], self.host_gyro_bias)
        if not self._stationary_bias_in_range(saved["bias"], residual):
            return
        updated = saved["updated_at_utc"]
        if updated is None:
            return
        if trusted_now_utc is None:
            trusted_now_utc = self._trusted_utc()
        if trusted_now_utc is None:
            self._pending_stationary_bias = saved
            return
        if not 0 <= trusted_now_utc - updated < SynchronizedYaw.G_BIAS_MAX_AGE_S:
            return
        if saved["temperature_c"] is not None:
            if self._stationary_gyro_temperature_source() != saved["temperature_source"]:
                return
            sample = self._stationary_gyro_temperature()
            if sample is None or not math.isfinite(sample.value):
                self._pending_stationary_bias = saved
                return
            delta = abs(sample.value - saved["temperature_c"])
            if delta >= SynchronizedYaw.G_BIAS_TEMPERATURE_STEP_C:
                return
        self._heading_yaw.restore_stationary_bias(residual)

    def _save_stationary_gyro_bias(self, bias, observed_at_s, temperature):
        self._gyro_bias_updated = True
        self._pending_stationary_bias = None
        if self.host_gyro_bias is None or not (label := self.sensor_label["GYRO"]):
            return
        effective = (
            np.asarray(self.host_gyro_bias, dtype=float)
            + self._axis_transform.T @ np.asarray(bias, dtype=float)
        )
        # G_STATIONARY_BIAS_MAX_DELTA_RAD_S protects the persisted cache on
        # save and restore. The live estimator uses its own acceptance gates.
        if not self._stationary_bias_in_range(effective, bias):
            return
        state = self.config.state
        state.values[f"gyro_stationary_bias_{label}"] = _gyro_bias_record(
            effective, self._trusted_utc(observed_at_s), temperature,
            self._stationary_gyro_temperature_source(), "stationary",
        )
        self._schedule_motion_state_write(state)

    @property
    def do_mag_calibration(self):
        return self.mag_calibration_log is not None

    @property
    def motion_interval(self):
        if self.do_mag_calibration:
            return self.MAG_CALIBRATION_MOTION_INTERVAL_S
        if self.supports_gyro_intervals:
            return self.config.G_IMU_INTERVAL
        # Instantaneous I2C and Android observations need separate validation.
        return self.config.G_I2C_INTERVAL

    @property
    def can_calibrate_pitch_roll(self):
        return not (self.do_mag_calibration or self.do_gyro_calibration) and (
            self.motion_sensor["ACC"] or self.motion_sensor["QUATERNION"]
        )

    @property
    def can_calibrate_gyro(self):
        return (
            self.calibrates_gyro
            and self.motion_sensor["ACC"]
            and not (self.do_mag_calibration or self.do_pitch_roll_calibration)
        )

    @property
    def calibrates_gyro(self):
        return self.host_gyro_bias is not None and self.supports_gyro_intervals

    @property
    def do_stationary_calibration(self):
        return self.do_pitch_roll_calibration or self.do_gyro_calibration

    @property
    def calibrating_gyro(self):
        return self.do_stationary_calibration and self.calibrates_gyro

    @property
    def motion_observation_interval(self):
        return self.motion_interval

    @property
    def motion_observation_max_gap(self):
        # Bound how long the last valid acceleration can support a motion decision.
        return 2 * self.motion_observation_interval

    def reset_motion(self):
        self.finish_mag_calibration("interrupted")
        if self.axis_test is not None:
            self.axis_test.interrupted = True
        self._clear_heading_observations()
        self._heading_yaw.finish_stop(monotonic(), "motion_reset", apply_candidate=False)
        self._heading_yaw.reset()
        self._reset_motion_event_window()
        self._motion_event_epoch += 1
        self.values["motion_event_epoch"] = self._motion_event_epoch
        self.values["motion_event_totals"] = (np.nan, np.nan)
        self._acceleration = None
        self.pause_riding_roll()
        self._native_gyro_seq = 0
        self.pre_value = {}
        for key in self.elements_vec:
            self.values[key] = np.zeros(3)
            self.pre_value[key] = np.full(3, np.nan)
        self.values["mag_scale"] = np.ones(3)
        self._quaternion_observation = None
        if self.do_stationary_calibration and self._calibration_save_task is None:
            self._finish_stationary_calibration("Calibration interrupted.")
        self.mag_calib_ready = False
        self._motion_dt = self.motion_interval
        self._reset_motion_history()
        self.graph_values = {
            key: np.full((3, self.config.G_GUI_ACC_TIME_RANGE), np.nan)
            for key in self.graph_keys
        }
        self.calc_mag_scales()

    def _reset_motion_history(self):
        self._motion_observations = deque()
        self._pitch_roll_observations = []
        self._quiet_since = None
        self._m_stat_observed_s = None
        self.values["m_stat"] = np.nan

    def _clear_heading_observations(self):
        self._magnetic = None
        self._gyro_intervals.clear()
        self._magnetic_observations.clear()

    @property
    def collects_riding_roll(self):
        return (
            not self._riding_roll_done
            and self.motion_sensor["ACC"]
            and not self.do_pitch_roll_calibration
            and not self.do_mag_calibration
        )

    def pause_riding_roll(self):
        self._straight_motion.reset()
        self._riding_roll_acceleration.clear()

    def _reset_riding_roll_estimate(self):
        self.pause_riding_roll()
        self._riding_roll_samples.clear()
        self._riding_roll_straight_s = 0.0
        self._riding_roll_previous_center_s = None
        self._riding_roll_gps_fix_s = None

    def _record_riding_roll_acceleration(self, received_at, acceleration):
        if (
            not self.collects_riding_roll
            or not math.isfinite(received_at)
            or not all(map(math.isfinite, acceleration))
        ):
            return
        samples = self._riding_roll_acceleration
        cutoff = received_at - StraightMotion.MAX_WINDOW_S
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        samples.append((received_at, acceleration))

    def update_riding_roll(
        self, now, now_s, wheel_speed, gps_speed, gps_heading, gps_fix_s,
    ):
        # The integration loop can see the same GNSS fix more than once.
        if not self.collects_riding_roll or self._riding_roll_gps_fix_s == gps_fix_s:
            return None
        self._riding_roll_gps_fix_s = gps_fix_s
        window = self._straight_motion.update(
            wheel_speed, gps_speed, gps_heading, now_s
        )
        if window is None:
            return None
        acceleration = [
            value
            for received_at, value in self._riding_roll_acceleration
            if window.start_s <= received_at < window.end_s
        ]
        if len(acceleration) < self.RIDING_ROLL_MIN_ACCELERATION_SAMPLES:
            return None
        _, roll = pitch_roll(np.mean(acceleration, axis=0))
        self._riding_roll_samples.append(roll)
        # Overlapping windows each contribute only the time represented by their center.
        previous = self._riding_roll_previous_center_s
        interval = self.config.G_SENSOR_INTERVAL
        self._riding_roll_straight_s += (
            interval if previous is None else min(interval, window.center_s - previous)
        )
        self._riding_roll_previous_center_s = window.center_s
        if self._riding_roll_straight_s < self.RIDING_ROLL_MIN_STRAIGHT_S:
            return None
        return self._apply_riding_roll(now)

    def _apply_riding_roll(self, now):
        samples = self._riding_roll_samples
        q1, roll, q3 = quantiles(samples, method="inclusive")
        previous = self.values["fixed_roll"]
        self.values["fixed_roll"] = roll
        self._riding_roll_done = True
        self.invalidate_motion_basis()
        state = self.config.state
        state.values.pop("magnetic_heading_correction", None)
        state.values.update({"fixed_roll": roll, RIDING_ROLL_AUTO_STATUS: "done"})
        self.config.logger.record_riding_roll(
            applied_at_utc_s=now.timestamp(),
            previous_roll_rad=previous,
            new_roll_rad=roll,
            window_count=len(samples),
            iqr_rad=q3 - q1,
            straight_s=self._riding_roll_straight_s,
        )
        self._reset_riding_roll_estimate()
        return self._schedule_motion_state_write(state)

    def _schedule_motion_state_write(self, state):
        self._motion_save_pending = True
        task = self._motion_save_task
        if task is not None and not task.done():
            return task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._motion_save_pending = False
            try:
                state.write()
            except OSError as error:
                app_logger.warning("[IMU] state save failed: %s", error)
            return None
        self._motion_save_task = loop.create_task(
            self._drain_motion_state_writes(state)
        )
        return self._motion_save_task

    async def _drain_motion_state_writes(self, state):
        try:
            while self._motion_save_pending:
                self._motion_save_pending = False
                try:
                    # Write the latest snapshot so a concurrent manual calibration still wins.
                    await asyncio.to_thread(state.write)
                except (OSError, RuntimeError) as error:
                    app_logger.warning("[IMU] state save failed: %s", error)
        finally:
            self._motion_save_task = None

    async def wait_riding_roll_save(self):
        while (task := self._motion_save_task) is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def _wait_calibration_save(self):
        if self._calibration_save_task is not None:
            await asyncio.shield(self._calibration_save_task)

    async def wait_gyro_bias_save(self):
        await self._wait_calibration_save()
        # Both automatic estimates share the latest AppState snapshot.
        await self.wait_riding_roll_save()

    def invalidate_motion_basis(self, *, reset=False, advance_epoch=True):
        self._heading_yaw.reset(physical=True)
        if reset:
            self.reset_motion()
        else:
            self._clear_heading_observations()
            self._native_gyro_seq = 0
        if advance_epoch:
            self.magnetic_heading_calibration_epoch += 1

    def _publish_temperature(self, source, sensor, sample: TemperatureSample | None):
        if source == "imu":
            self._imu_temperature = sample
            self.values["imu_temperature"] = sample.value if sample is not None else math.nan
            self.values["imu_temperature_source"] = sensor if sample is not None else None
        elif source == "baro":
            self._baro_temperature = sample
            self.values["baro_temperature"] = sample.value if sample is not None else math.nan
        if sample is None:
            return
        if self._pending_stationary_bias is not None:
            self._try_apply_pending_stationary_bias()
        value, observed_at_s = sample.value, sample.observed_at_s
        if self.imu_db is not None:
            self.imu_db.put("temperature", observed_at_s, source, sensor, value)
        capture = self.mag_calibration_log
        if capture is not None and source in ("imu", "baro"):
            capture.record(
                source, "temperature", round(observed_at_s * 1e9), observed_at_s,
                (value, None, None),
            )

    def _record_gyro_offset(
        self, source, observed_at_s, offsets, *, raw=None, accuracy=None,
        temperature=None, reason=None, only_changed=False,
    ):
        db = self.imu_db
        if db is None or not db.active:
            return
        key = (db.session, raw if raw is not None else offsets)
        if only_changed and key == self._last_logged_gyro_offsets.get(source):
            return
        if db.put(
            "gyro_offset", observed_at_s, source, *offsets,
            *(raw if raw is not None else (None, None, None)), accuracy, temperature, reason,
        ) is not None and only_changed:
            self._last_logged_gyro_offsets[source] = key

    def _record_stationary_gyro_offset(
        self, observed_at_s, bias, duration, rate_sd, acceleration_sd,
        *, gravity_change_deg, window_end_s, temperature, reason,
    ):
        self._save_stationary_gyro_bias(
            bias, observed_at_s if window_end_s is None else window_end_s, temperature
        )
        db = self.imu_db
        if db is None or not db.active:
            return
        # The estimator operates in FLU; the offset table uses sensor axes.
        offsets = tuple(self._axis_transform.T @ bias)
        self._record_gyro_offset(
            "host_stationary", observed_at_s, offsets, temperature=temperature, reason=reason,
        )
        db.event(
            "host_stationary_gyro_bias", observed_at_s=observed_at_s,
            window_end_s=window_end_s, duration_s=duration, angular_velocity_sd_rad_s=rate_sd,
            acceleration_sd_g=acceleration_sd, imu_temperature_c=temperature, reason=reason,
            gravity_change_deg=gravity_change_deg,
        )

    def record_imu_calibration(self):
        self.imu_db.event(
            "imu_calibration", pitch=self.values["fixed_pitch"], roll=self.values["fixed_roll"],
            mag_min=self.values_mod["mag_min"], mag_max=self.values_mod["mag_max"],
            mag_center=self.values["mag_center"], mag_scale=self.values["mag_scale"],
            gyro_bias=self.host_gyro_bias,
            **self._pitch_roll_calibration_details,
        )

    def flush_imu_log(self):
        self._heading_yaw.finish_stop(time.monotonic(), "recording_end")

    def take_gyro_intervals(self):
        intervals = list(self._gyro_intervals)
        self._gyro_intervals.clear()
        return intervals

    def _set_gyro_rate(self, rate, *, raw_only=False):
        raw = self.change_axis(rate)
        self.values["gyro_raw"] = raw
        if raw_only:
            return
        bias = self.host_gyro_bias
        self.values["gyro_mod"] = (
            raw.copy() if bias is None else raw - self.change_axis(np.asarray(bias))
        )

    def _record_gyro_interval(self, interval: GyroInterval):
        continuous = interval.continuous
        if len(self._gyro_intervals) == self._gyro_intervals.maxlen:
            self._gyro_intervals.clear()
            continuous = False
        rate = np.asarray(interval.angular_velocity, dtype=float)
        self._set_gyro_rate(rate)
        if self.axis_test is not None:
            self.axis_test.observe_gyro(rate, interval.dt_us / 1_000_000)
        uncalibrated = interval.uncalibrated_angular_velocity
        if uncalibrated is not None:
            uncalibrated = tuple(self.change_axis(np.asarray(uncalibrated)))
        elif self.host_gyro_bias is not None:
            uncalibrated = tuple(self.values["gyro_raw"])
        acceleration = interval.acceleration
        interval = replace(
            interval, angular_velocity=tuple(self.values["gyro_mod"]),
            continuous=continuous, uncalibrated_angular_velocity=uncalibrated,
            acceleration=(
                tuple(self.change_axis(np.asarray(acceleration)))
                if acceleration is not None else None
            ),
        )
        if self.imu_db is not None and self.imu_db.active:
            interval = self._save_gyro_interval(interval)
        self._gyro_intervals.append(interval)
        if interval.acceleration is not None:
            self._record_riding_roll_acceleration(
                interval.received_at, interval.acceleration
            )

    def _save_gyro_interval(self, interval):
        row_id = self.imu_db.put(
            "gyro", interval.epoch, interval.seq, interval.ts_ms, interval.dt_us,
            interval.received_at, interval.continuous, *interval.angular_velocity,
            *(interval.acceleration or (None, None, None)),
            *(interval.uncalibrated_angular_velocity or (None, None, None)),
            None,  # Reserved unpaired_samples column.
        )
        return replace(interval, debug_id=(self.imu_db.session, row_id))

    async def update_motion(self):
        self._motion_dt = self.motion_interval
        acceleration, magnetic = self._read_bhi3_samples()
        if acceleration is None:
            acceleration = self._read_acceleration_sample()
        if acceleration is not None:
            acceleration = self._process_acc(acceleration)
            self._record_riding_roll_acceleration(monotonic(), acceleration.value)
        if magnetic is not None:
            self._process_mag(magnetic)
        self.read_gyro()
        self.read_mag()
        self.read_quaternion()
        self.calc_motion(acceleration)
        await self._wait_calibration_save()

    def _update_interval_motion(self, updates: Iterable[MotionUpdate]):
        # Keep packet order, including changes to the mounting basis during a batch.
        for update in updates:
            acceleration = magnetic = None
            if update.acceleration is not None:
                acceleration = self._process_acc(update.acceleration)
            if update.magnetic is not None:
                magnetic = self._process_mag(update.magnetic)
                if update.sync_magnetic is not None:
                    update.sync_magnetic(magnetic)
            gyro = update.gyro
            gyro_sample = None
            if gyro is not None:
                self._record_gyro_interval(gyro)
                if update.gyro_read_at is not None:
                    self._heading_yaw.observe_clock(self._gyro_intervals[-1])
                    if magnetic is not None:
                        self._sync_native_magnetic(magnetic, gyro, update.gyro_read_at)
                if self.calibrating_gyro and gyro.acceleration is not None:
                    gyro_sample = gyro.angular_velocity, gyro.dt_us
            elif update.missing_gyro is not None:
                update.missing_gyro()
            if acceleration is not None and (gyro is None or gyro.acceleration is None):
                self._record_riding_roll_acceleration(monotonic(), acceleration.value)
            self.calc_motion(
                self._acceleration if update.refresh_acceleration else acceleration,
                gyro_sample, motion_time=update.motion_time,
            )

    def _sync_native_magnetic(self, magnetic, gyro, read_at):
        if magnetic.observed_at_s is not None and math.isfinite(gyro.received_at):
            offset = magnetic.observed_at_s - gyro.received_at
            captured_at = magnetic.observed_at_s
        else:
            offset = (magnetic.observed_at - read_at).total_seconds()
            captured_at = gyro.received_at + offset
        source_s = self._heading_yaw.source_time(captured_at)
        if source_s is not None and abs(offset) <= self.motion_observation_max_gap:
            # Pass host capture time as freshness_ref_s so the reverse-mapped source
            # timestamp never feeds back into the short-window freshness estimator.
            self._queue_heading_magnetic(
                magnetic, epoch=gyro.epoch, ts_ms=round(source_s * 1000),
                received_at=captured_at, freshness_ref_s=captured_at,
            )

    def _queue_heading_magnetic(
        self, magnetic: MagneticSample, *, epoch, ts_ms, received_at, seq=None,
        freshness_ref_s=None,
    ):
        if seq is None:
            self._heading_mag_seq = (self._heading_mag_seq + 1) % 2**32
            seq = self._heading_mag_seq
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.put(
                "magnetic_sync", epoch, seq, ts_ms, received_at,
                magnetic.observed_at.timestamp(), *magnetic.value,
            )
        ref_s = freshness_ref_s if freshness_ref_s is not None else magnetic.freshness_ref_s
        self._magnetic_observations.append(
            TimedMagneticSample(
                epoch,
                seq,
                ts_ms,
                received_at,
                magnetic.value,
                magnetic.observed_at,
                magnetic.observed_at_s,
                ref_s,
            )
        )

    def take_magnetic_observations(self):
        observations = list(self._magnetic_observations)
        self._magnetic_observations.clear()
        return observations

    def _heading_from_vector(self, vector, bank):
        pitch, roll = self.values["fixed_pitch"], self.values["fixed_roll"]
        leveled = level(vector, pitch, roll)
        fixed = math.atan2(leveled[Y], leveled[X])
        # Bank is about the bike's forward axis, after correcting the mounting.
        banked = level(leveled, 0.0, bank)
        phase = math.atan2(banked[Y], banked[X])
        correction = math.degrees((phase - fixed + math.pi) % math.tau - math.pi)
        return math.degrees(phase) % 360, math.hypot(*vector), correction

    def update_heading_motion(
        self,
        *,
        stationary=False,
        speed_observation=None,
        stationary_inputs=None,
        stop_end_evidence=None,
    ):
        intervals = self.take_gyro_intervals()
        observations = self.take_magnetic_observations()
        if self.imu_db is not None and self.imu_db.active:
            intervals = [
                self._save_gyro_interval(item)
                if item.debug_id is None or item.debug_id[0] != self.imu_db.session
                else item
                for item in intervals
            ]
        if not self.supports_gyro_intervals:
            self._heading_yaw.reset()
            if self.values["m_stat"] == MotionState.STATIONARY:
                self._set_confirmed_motion(MotionState.STOPPED)
            return None
        if self.do_mag_calibration or self.do_stationary_calibration:
            self._heading_yaw.reset(physical=True)
            return HeadingMotionResult("CALIBRATING")
        now_s = time.monotonic()
        motion = self.acceleration_motion(now_s)
        if stationary_inputs is not None:
            # Log acceleration evidence before gyro confirmation.
            stationary_inputs = (*stationary_inputs, max(motion, MotionState.STOPPED).name)
        result = self._heading_yaw.update(
            intervals=intervals,
            observations=observations,
            now_s=now_s,
            fixed_pitch=self.values["fixed_pitch"],
            fixed_roll=self.values["fixed_roll"],
            calibration_epoch=self.magnetic_heading_calibration_epoch,
            magnetic_heading=self._heading_from_vector,
            speed_observation=speed_observation,
            stationary=stationary,
            stop_end_evidence=stop_end_evidence,
            temperature=self._stationary_gyro_temperature(),
            stationary_inputs=stationary_inputs,
        )
        if motion <= MotionState.STOPPED:
            self._set_confirmed_motion(
                MotionState.STATIONARY
                if self._heading_yaw.is_stationary(now_s, self.motion_observation_max_gap)
                else MotionState.STOPPED
            )
        elif motion is MotionState.UNKNOWN:
            self.values["m_stat"] = np.nan
        return result

    def _stationary_gyro_temperature(self):
        return self._imu_temperature

    def _stationary_gyro_temperature_source(self):
        if self._imu_temperature is not None:
            return self.values["imu_temperature_source"]
        label = self.sensor_label["GYRO"]
        return label if label in ("BMI270", "LSM6DS3TRC") else None

    def heading_turn_rate(self, start_s, end_s, *, now_s=None):
        if now_s is None:
            now_s = time.monotonic()
        return self._heading_yaw.turn_rate(
            now_s - start_s, now_s - end_s, now_s=now_s
        )

    @staticmethod
    def _mag_declination_date(value):
        if not isinstance(value, datetime):
            if not isinstance(value, str):
                return None
            try:
                value = datetime.fromisoformat(value.strip().replace("/", "-"))
            except ValueError:
                return None
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()

    def _update_mag_declination(self):
        if not self._mag_declination_pending:
            return
        logger = self.config.logger
        sensor_core = logger.sensor if logger is not None else None
        if sensor_core is None:
            return
        gps = sensor_core.values["GPS"]
        mode = gps["mode"]
        if gps["position_basic_valid"] is not True or mode is None or not mode >= 3:
            return
        day = self._mag_declination_date(gps["time"])
        if day is None or not _WMM_EPOCH <= day.year < _WMM_EPOCH + 5:
            return

        self._mag_declination_pending = False
        if GeoMag is None:
            app_logger.warning("Install pygeomag for automatic magnetic declination")
            return

        model = GeoMag(coefficients_data=WMM_2025)
        field = model.calculate(gps["lat"], gps["lon"], 0.0, decimal_year_from_date(day))
        self.config.G_IMU_MAG_DECLINATION = field.d
        self._geomagnetic_model = {
            "source": model.model,
            "model_date": day.isoformat(),
            "declination_deg": field.d,
            "inclination_deg": field.i,
            "total_intensity_ut": field.f / 1000,
            "vertical_intensity_ut": field.z / 1000,
            "horizontal_intensity_ut": field.h / 1000,
        }
        app_logger.info("mag declination (%s): %.3f deg", model.model, field.d)

    async def close_bhi3(self):
        if self.available_sensors["MOTION"].get("BHI3_S"):
            await asyncio.to_thread(self.sensor["i2c_imu"].close)

    @property
    def can_calibrate_mag(self):
        return self.motion_sensor["MAG"]

    def mag_calibration_metadata(self):
        metadata = {
            "board": self.config.G_BOARD_TYPE,
            "mag_min_before": mag_calibration_vector(self.values_mod["mag_min"]),
            "mag_max_before": mag_calibration_vector(self.values_mod["mag_max"]),
            "fixed_pitch_rad": self.values["fixed_pitch"],
            "fixed_roll_rad": self.values["fixed_roll"],
        }
        for prefix, swap, signs, matrix in (
            (
                "motion",
                self.config.G_IMU_AXIS_SWAP_XY,
                self.config.G_IMU_AXIS_CONVERSION,
                self._axis_transform,
            ),
            (
                "mag",
                self.config.G_IMU_MAG_AXIS_SWAP_XY,
                self.config.G_IMU_MAG_AXIS_CONVERSION,
                self._mag_axis_transform,
            ),
        ):
            metadata[f"{prefix}_axes"] = {
                "swap_xy": bool(swap["STATUS"]),
                "signs_enabled": bool(signs["STATUS"]),
                "signs": np.asarray(signs["COEF"]).tolist(),
                "matrix": matrix.tolist(),
            }
        if self._geomagnetic_model is not None:
            metadata["geomagnetic_model"] = self._geomagnetic_model
        return metadata

    def _reset_mag_calibration_motion(self, capture, *, applied=False):
        # Flush pending samples, including the UART queues. SensorCore treats an
        # epoch change as a request to discard the learned heading correction.
        keep_epoch = not applied and (
            capture.metadata["mag_min_before"] is not None
            or "magnetic_heading_correction" in self.config.state.values
        )
        self.invalidate_motion_basis(advance_epoch=not keep_epoch)
        self._reset_motion_event_window(after_s=monotonic())
        self._reset_motion_history()

    def update_mag_calibration_state(self, show_popup=True):
        feedback = None
        if self.do_mag_calibration:
            result = self.finish_mag_calibration()
            if show_popup and result is not None:
                feedback = format_mag_calibration_feedback(result.get("quality_check"))
            msg = "[MAG] calibration stopped"
        elif self.do_stationary_calibration or not self.can_calibrate_mag:
            msg = "[MAG] calibration unavailable"
        else:
            self.mag_calibration_log = MagCalibrationLog(
                self.mag_calibration_metadata()
            )
            self._reset_mag_parameters()
            self._reset_mag_calibration_motion(self.mag_calibration_log)
            self.values_mod.update(mag_min=None, mag_max=None)
            self.mag_calibration_started()
            msg = "[MAG] calibration started"

        if show_popup and self.config.gui is not None:
            if feedback:
                title, message, sound = feedback
                self.config.gui.show_popup_multiline(
                    title, message, timeout=8, buzzer_sound=sound
                )
            else:
                self.config.gui.show_popup(msg, 5)
        app_logger.info(msg)

    def mag_calibration_started(self):
        pass

    def mag_calibration_stopped(self):
        pass

    def finish_mag_calibration(self, status="finished"):
        capture = self.mag_calibration_log
        if capture is None:
            return
        capture.close()
        self.mag_calibration_log = None
        self.mag_calibration_stopped()

        minimum = self.values_mod["mag_min"]
        maximum = self.values_mod["mag_max"]
        has_samples = minimum is not None and maximum is not None
        # A timeout ends a forgotten calibration like Finish.
        applied = False
        magnetic_result = {}
        center = self.values["mag_center"] if has_samples else None
        scale = self.values["mag_scale"] if has_samples else None
        if status in ("finished", "timeout"):
            extrema, magnetic_result = capture.analyze_magnetic(minimum, maximum)
            quality = magnetic_result["quality_check"]
            applied = has_samples and quality["verdict"] != "reject"
            if quality["reasons"]:
                app_logger.warning(
                    "[MAG] calibration %s (%s): %s",
                    quality["verdict"],
                    quality["center_source"],
                    ", ".join(quality["reasons"]),
                )
            if extrema is not None:
                minimum, maximum = extrema
                if applied:
                    self.values_mod.update(mag_min=minimum, mag_max=maximum)
                    self.calc_mag_scales()
                    center, scale = self.values["mag_center"], self.values["mag_scale"]
                else:
                    center, scale = self._mag_parameters(minimum, maximum)
        result = {
            "status": status,
            "applied": applied,
            "mag_min": mag_calibration_vector(minimum),
            "mag_max": mag_calibration_vector(maximum),
            "mag_center": mag_calibration_vector(center),
            "mag_scale": mag_calibration_vector(scale),
            **magnetic_result,
        }
        self.last_mag_calibration_result = result
        self._reset_mag_calibration_motion(capture, applied=applied)
        if applied:
            self._apply_mag_calibration(minimum, maximum)
        else:
            for key in ("mag_min", "mag_max"):
                old = capture.metadata[f"{key}_before"]
                self.values_mod[key] = None if old is None else np.asarray(old)
            self._reset_mag_parameters()
            self.calc_mag_scales()

        task = asyncio.create_task(self._write_mag_calibration(capture, result))
        self._mag_calibration_writes.add(task)
        task.add_done_callback(self._mag_calibration_writes.discard)
        if status == "timeout":
            app_logger.info(
                "[MAG] calibration finished by the %d s limit",
                _MAG_CALIBRATION_TIMEOUT_S,
            )
            completed = getattr(self.config.gui, "mag_calibration_timed_out", None)
            if completed is not None:
                completed()
        return result

    def _apply_mag_calibration(self, minimum, maximum):
        state = self.config.state
        state.values[f"mag_min_{self.sensor_label['MAG']}"] = minimum
        state.values[f"mag_max_{self.sensor_label['MAG']}"] = maximum
        state.values.pop("magnetic_heading_correction", None)
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.event(
                "mag_calibration",
                minimum=minimum,
                maximum=maximum,
                center=self.values["mag_center"],
                scale=self.values["mag_scale"],
            )

    async def _write_mag_calibration(self, capture, result):
        try:
            path = await asyncio.to_thread(capture.write, result)
        except (OSError, TypeError, ValueError, np.linalg.LinAlgError):
            app_logger.exception("[MAG] calibration log write failed")
        else:
            app_logger.info("[MAG] calibration log: %s", path)
        if result["applied"]:
            try:
                await asyncio.to_thread(self.config.state.write)
            except OSError:
                app_logger.exception("[MAG] calibration state write failed")

    async def wait_mag_calibration_log(self):
        await asyncio.gather(*self._mag_calibration_writes)

    def _reset_stationary_calibration(self, active, *, gyro_only):
        now = monotonic()
        self.do_pitch_roll_calibration = active and not gyro_only
        self.do_gyro_calibration = active and gyro_only
        self._stationary_calibration_measure_after_s = (
            now + _STATIONARY_CALIBRATION_SETTLE_S if active else None
        )
        if not gyro_only:
            self.pause_riding_roll()
        self._reset_motion_event_window(after_s=now)
        self._reset_motion_history()

    def update_pitch_roll_calibration_state(self, show_popup=True):
        return self._update_stationary_calibration_state(show_popup, gyro_only=False)

    def update_gyro_calibration_state(self, show_popup=True):
        return self._update_stationary_calibration_state(show_popup, gyro_only=True)

    def _update_stationary_calibration_state(self, show_popup, *, gyro_only):
        if self._calibration_save_task is not None:
            return False
        if gyro_only:
            active = self.do_gyro_calibration
            available, label = self.can_calibrate_gyro, "GYRO"
        else:
            active = self.do_pitch_roll_calibration
            available, label = self.can_calibrate_pitch_roll, "PITCH_ROLL"
        if active:
            self._reset_stationary_calibration(False, gyro_only=gyro_only)
            result = "canceled"
        elif available:
            self._reset_stationary_calibration(True, gyro_only=gyro_only)
            self._gyro_intervals.clear()
            result = "started"
        else:
            result = "unavailable"

        msg = f"[{label}] calibration {result}"
        if show_popup and self.config.gui is not None:
            self.config.gui.show_popup(msg, 5)
        app_logger.info(msg)
        return result == "started"

    def _finish_stationary_calibration(self, error=None, *, gyro_only=None):
        if gyro_only is None:
            gyro_only = self.do_gyro_calibration
        m_stat = self.values["m_stat"]
        self._reset_stationary_calibration(False, gyro_only=gyro_only)
        if error is None:
            self.values["m_stat"] = m_stat
        callback = (
            "gyro_calibration_completed" if gyro_only else "pitch_roll_calibration_completed"
        )
        completed = getattr(self.config.gui, callback, None)
        if completed is not None:
            if error is None:
                completed()
            else:
                completed(error)

    def _reset_motion_event_window(self, *, after_s=None):
        self._motion_event_samples.clear()
        self._motion_window = None
        if after_s is None or self._motion_event_after_s is None:
            self._motion_event_after_s = after_s
        else:
            self._motion_event_after_s = max(after_s, self._motion_event_after_s)
        self.values["any_motion"] = self.values["no_motion"] = np.nan

    def update_motion_events(self, totals, received_at, ts_ms):
        diagnostic_totals = (np.nan, np.nan) if totals is None else totals
        self.values["motion_event_totals"] = diagnostic_totals
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.put("motion", received_at, self._motion_event_epoch, *diagnostic_totals)

        boundary = self._motion_event_after_s
        if (
            self.do_mag_calibration or self.do_stationary_calibration
            or (boundary is not None and received_at <= boundary)
        ):
            return
        if totals is None:
            self._reset_motion_event_window()
            return
        samples = self._motion_event_samples
        if samples:
            previous_ms, previous_totals = samples[-1]
            if (
                not 0 < ts_ms - previous_ms <= self.motion_observation_max_gap * 1000
                or any(new < old for new, old in zip(totals, previous_totals, strict=True))
            ):
                samples.clear()

        # Use controller time for the rate and host receipt time for freshness.
        samples.append((ts_ms, totals))
        cutoff = ts_ms - MOTION_EVENT_WINDOW_MS
        _trim_motion_window(samples, cutoff)
        start_ms, baseline = samples[0]
        any_count, no_count = motion_event_counts_since(totals, baseline)
        self.values["any_motion"], self.values["no_motion"] = any_count, no_count
        self._motion_window = (
            MotionWindow(received_at, ts_ms - start_ms, any_count, no_count)
            if start_ms <= cutoff else None
        )

    def _motion_is_fresh(self, now):
        return (
            self._m_stat_observed_s is not None
            and 0 <= now - self._m_stat_observed_s <= self.motion_observation_max_gap
        )

    def _set_confirmed_motion(self, state: MotionState):
        self.values["m_stat"] = self.motion_for_display = state

    def acceleration_motion(self, now):
        if (
            self.do_mag_calibration
            or self.do_stationary_calibration
            or not self._motion_is_fresh(now)
        ):
            return MotionState.UNKNOWN
        state = self.values["m_stat"]
        return MotionState.UNKNOWN if math.isnan(state) else state

    def current_motion_window(self, now):
        window = self._motion_window
        if window is not None and 0 <= now - window.observed_s <= self.motion_observation_max_gap:
            return window
        return None

    def autopause_motion(self, now):
        window = self.current_motion_window(now)
        if window is not None:
            return window.evidence
        if self.config.G_AUTOSTOP_USE_M_STAT:
            return self.acceleration_motion(now)
        return MotionState.UNKNOWN

    def read_bhi3_s(self):
        acceleration, magnetic = self._read_bhi3_samples()
        if acceleration is not None:
            self._process_acc(acceleration)
        if magnetic is not None:
            self._process_mag(magnetic)
        return acceleration is not None

    def _read_bhi3_samples(self, *, now_s=None, now_wall=None):
        if not self.available_sensors["MOTION"].get("BHI3_S"):
            return None, None

        sensor = self.sensor["i2c_imu"]
        capture = self.mag_calibration_log
        if capture is None:
            (acceleration, acc_ns), (magnetic, mag_ns) = sensor.motion_samples
        else:
            samples = sensor.calibration_samples
            if samples is None:
                self.finish_mag_calibration("disconnected")
                return None, None
            received_s = monotonic()
            for kind, (values, sensor_ns) in zip(
                ("acc", "mag", "gyro", "baro"), samples, strict=True
            ):
                if sensor_ns >= capture.started_unix_ns:
                    capture.record(kind, "sample", sensor_ns, received_s, values)
            (acceleration, acc_ns), (magnetic, mag_ns) = samples[:2]
            if mag_ns < capture.started_unix_ns:
                mag_ns = 0
        mono_s = monotonic() if now_s is None else now_s
        wall_s = (
            time.time_ns() / 1e9 if now_wall is None else now_wall.timestamp()
        )
        wall_to_mono_s = mono_s - wall_s
        acc = (
            self._acceleration_sample(
                acceleration,
                datetime.fromtimestamp(acc_ns / 1e9),
                observed_at_s=acc_ns / 1e9 + wall_to_mono_s,
            )
            if acc_ns else None
        )
        mag = (
            self._magnetic_sample(
                magnetic,
                datetime.fromtimestamp(mag_ns / 1e9),
                observed_at_s=mag_ns / 1e9 + wall_to_mono_s,
            )
            if mag_ns else None
        )
        return acc, replace(mag, received_at_s=mono_s) if mag is not None else None

    @staticmethod
    def _make_axis_transform(swap, conversion, name):
        axes = (1, 0, 2) if swap["STATUS"] else (0, 1, 2)
        matrix = np.eye(3)[list(axes)]
        if conversion["STATUS"]:
            matrix *= np.asarray(conversion["COEF"])[:, None]
        if not math.isclose(np.linalg.det(matrix), 1.0):
            app_logger.warning(
                "IMU %s axis conversion must be a rotation (det +1)", name
            )
        return matrix

    def _configure_axes(self):
        self._axis_transform = self._make_axis_transform(
            self.config.G_IMU_AXIS_SWAP_XY,
            self.config.G_IMU_AXIS_CONVERSION,
            "accelerometer/gyroscope",
        )
        self._mag_axis_transform = self._make_axis_transform(
            self.config.G_IMU_MAG_AXIS_SWAP_XY,
            self.config.G_IMU_MAG_AXIS_CONVERSION,
            "magnetometer",
        )

    def change_axis(self, a, is_mag=False):
        # Device FLU: X forward, Y left, Z up. Swap X/Y before applying signs.
        # Flat: acceleration Z is +1 g; magnetic Z is negative in the northern
        # hemisphere. Positive gyro Z is a counterclockwise turn seen from above.
        matrix = self._mag_axis_transform if is_mag else self._axis_transform
        return matrix @ a

    def axis_diagnostics(self):
        """Return effective axis mappings and the latest transformed vectors."""

        def describe(matrix):
            return axis_labels(matrix), math.isclose(np.linalg.det(matrix), 1.0)

        values = self.values
        return {
            "acc_gyro_axes": describe(self._axis_transform),
            "mag_axes": describe(self._mag_axis_transform),
            "acc": values["acc_raw"] if self._acceleration is not None else None,
            "gyro": values["gyro_raw"] if self.motion_sensor["GYRO"] else None,
            "mag": values["mag_raw"] if self._magnetic is not None else None,
        }

    def start_axis_test(self):
        self.axis_test = AxisTest(
            self._axis_transform, self._mag_axis_transform,
            gyro_available=self.motion_sensor["GYRO"] or self.supports_gyro_intervals,
        )
        return self.axis_test

    def save_axis_test(self, session):
        if self._calibration_save_task is not None:
            raise ValueError("Finish calibration before saving.")
        if self.axis_test is not session or session.interrupted or not session.changes:
            raise ValueError("Run the axis test again before saving.")
        if self.config.G_MANUAL_STATUS == "START":
            raise ValueError("Stop the ride recording before saving.")
        if self.do_stationary_calibration or self.do_mag_calibration:
            raise ValueError("Finish calibration before saving.")

        changes = session.changes
        state = self.config.state
        remove = {"magnetic_heading_correction"}
        if "acc_gyro" in changes:
            remove.update(("fixed_pitch", "fixed_roll"))
        if "mag" in changes:
            # All magnetometers using this transform stored their extrema in its frame.
            remove.update(
                key for key in state.values if key.startswith(("mag_min_", "mag_max_"))
            )
        previous = {key: state.values[key] for key in remove if key in state.values}
        # Invalidate the old frame first so a restart cannot pair it with the new axes.
        if previous:
            state.write(remove=tuple(previous))
        try:
            self.config.setting.write_imu_axes(changes)
        except OSError:
            if previous:
                try:
                    state.write(updates=previous)
                except OSError as error:
                    state.values.update(previous)
                    app_logger.warning("Could not restore calibration on disk: %s", error)
            raise

        self.axis_test = None
        self._configure_axes()
        if "acc_gyro" in changes:
            self.values.update(fixed_pitch=0.0, fixed_roll=0.0)
        if "mag" in changes:
            self.values_mod.update(mag_min=None, mag_max=None)
        self.invalidate_motion_basis(reset=True)

    def read_acc(self, return_raw=False):
        sample = self._read_acceleration_sample()
        if sample is None:
            return False
        self._process_acc(sample, return_raw=return_raw)
        return True

    def _read_acc_sample(self, imu):
        if self.motion_sensor["QUATERNION"]:
            return np.array(imu.acceleration, dtype=float) / G
        return imu.acceleration

    def _read_acceleration_sample(self):
        if not self.motion_sensor["ACC"]:
            return None
        try:
            imu = self.sensor["i2c_imu"]
            if sampler := self.sensor.get("gyro_sampler"):
                acceleration = sampler.read_acceleration()
            elif self.available_sensors["MOTION"].get("BHI3_S"):
                (acceleration, unix_ns), _ = imu.motion_samples
                if not unix_ns:
                    return None
                wall_to_mono_ns = time.monotonic_ns() - time.time_ns()
                return self._acceleration_sample(
                    acceleration,
                    datetime.fromtimestamp(unix_ns / 1e9),
                    observed_at_s=(unix_ns + wall_to_mono_ns) / 1e9,
                )
            else:
                acceleration = self._read_acc_sample(imu)
        except (OSError, TypeError, ValueError):
            return None
        return self._acceleration_sample(
            acceleration, datetime.now(), observed_at_s=monotonic()
        )

    def _acceleration_sample(
        self, value, observed_at, observed_at_s=None, freshness_ref_s=None
    ):
        if self._acceleration is None or observed_at != self._acceleration.observed_at:
            return AccelerationSample.from_reading(
                value, observed_at, observed_at_s, freshness_ref_s
            )
        return None

    def _process_acc(self, sample: AccelerationSample, *, return_raw=False):
        vector = np.asarray(sample.value)
        raw = self.change_axis(vector)
        self.values["acc_raw"] = raw
        if not return_raw:
            self.values["acc_mod"] = raw.copy()
        self._acceleration = replace(sample, value=tuple(raw))
        if self.axis_test is not None:
            self.axis_test.observe_acc(vector)
        return self._acceleration

    def read_gyro(self, return_raw=False):
        if not self.motion_sensor["GYRO"]:
            return
        try:
            sampler = self.sensor.get("gyro_sampler")
            rate = (
                sampler.read_rate()
                if sampler is not None
                else self.sensor["i2c_imu"].gyro
            )
            vector = np.array(tuple(rate), dtype=float)
            self._set_gyro_rate(vector, raw_only=return_raw)
        except (OSError, TypeError, ValueError):
            return

        if return_raw:
            return

        if self.axis_test is not None:
            self.axis_test.observe_gyro(vector, self._motion_dt)
        # LP filter
        self.lp_filter("gyro_mod", 5)

    def _read_mag_sample(self, capture=None):
        if not self.motion_sensor["MAG"]:
            return
        try:
            mag = self.sensor["i2c_mag"]
            sampler = self.sensor.get("gyro_sampler")
            with (
                sampler.lock
                if sampler is not None and mag is self.sensor["i2c_imu"]
                else nullcontext()
            ):
                label = self.sensor_label["MAG"]
                if label == "BMX160":
                    vector = mag.mag
                elif label == "LSM9DS1_uT":
                    # Adafruit's LSM9DS1 driver returns gauss.
                    vector = tuple(value * 100 for value in mag.magnetic)
                else:
                    vector = mag.magnetic
                if capture is not None:
                    now_ns = time.monotonic_ns()
                    capture.record("mag", "sample", now_ns, now_ns / 1e9, vector)
                return self._magnetic_sample(
                    vector, datetime.now(), observed_at_s=monotonic()
                )
        except Exception as e:
            if capture is not None and isinstance(e, OSError):
                raise
            app_logger.debug("read_mag error: %s", e)

    def read_mag(self):
        sample = self._read_mag_sample()
        if sample is None:
            return False
        self._process_mag(sample)
        return True

    def _magnetic_sample(
        self, value, observed_at, observed_at_s=None, freshness_ref_s=None
    ):
        if self._magnetic is None or observed_at != self._magnetic.observed_at:
            return MagneticSample.from_reading(
                value, observed_at, observed_at_s, freshness_ref_s
            )
        return None

    def _process_mag(self, sample: MagneticSample):
        vector = np.asarray(sample.value)
        raw = self.change_axis(vector, is_mag=True)
        self.values["mag_raw"] = raw
        if self.axis_test is not None:
            self.axis_test.observe_mag(vector)
        if not self.do_mag_calibration:
            self._update_mag_declination()

        basis = self.magnetic_heading_calibration_epoch
        if (capture := self.mag_calibration_log) is not None:
            self.update_mag_calibration(raw)
            if monotonic() >= capture.started_s + _MAG_CALIBRATION_TIMEOUT_S:
                self.finish_mag_calibration("timeout")

        self.values["mag"] = (
            (raw - self.values["mag_center"]) * self.values["mag_scale"]
            if self.mag_calib_ready
            else raw.copy()
        )
        magnetic = replace(sample, value=tuple(self.values["mag"]))
        if basis == self.magnetic_heading_calibration_epoch:
            self._magnetic = magnetic
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.put(
                "magnetic", sample.observed_at.timestamp(),
                sample.received_at_s if sample.received_at_s is not None else monotonic(),
                *raw, *magnetic.value, self.do_mag_calibration,
            )
        return magnetic

    def calc_mag_scales(self):
        minimum = self.values_mod["mag_min"]
        maximum = self.values_mod["mag_max"]
        if minimum is None or maximum is None:
            return

        center, scale = self._mag_parameters(minimum, maximum)
        self.values["mag_center"] = center
        self.mag_calib_ready = scale is not None
        if self.mag_calib_ready:
            self.values["mag_scale"] = scale

    @staticmethod
    def _mag_parameters(minimum, maximum):
        center = (maximum + minimum) / 2
        axis = (maximum - minimum) / 2
        positive_axis = axis > 0
        if np.any(np.isnan(axis)) or not np.any(positive_axis):
            return center, None

        mag_scale = np.ones(3)
        mag_scale[positive_axis] = np.mean(axis[positive_axis]) / axis[positive_axis]
        return center, mag_scale

    def update_mag_calibration(self, mag_sample):
        pre_min = self.values_mod["mag_min"]
        pre_max = self.values_mod["mag_max"]
        if pre_min is None or pre_max is None:
            self.values_mod["mag_min"] = mag_sample.copy()
            self.values_mod["mag_max"] = mag_sample.copy()
        else:
            self.values_mod["mag_min"] = np.minimum(pre_min, mag_sample)
            self.values_mod["mag_max"] = np.maximum(pre_max, mag_sample)

        if (
            pre_min is None
            or pre_max is None
            or np.any(pre_min != self.values_mod["mag_min"])
            or np.any(pre_max != self.values_mod["mag_max"])
        ):
            self.calc_mag_scales()

    def read_quaternion(self):
        if not self.motion_sensor["QUATERNION"]:
            return
        try:
            quaternion = np.array(self.sensor["i2c_imu"].quaternion, dtype=float)
        except (OSError, TypeError, ValueError):
            return
        if (
            quaternion.shape == (4,)
            and np.all(np.isfinite(quaternion))
            and np.any(quaternion)
        ):
            self._update_mag_declination()
            self._quaternion_observation = quaternion, datetime.now(), monotonic()

    def magnetic_heading_without_gyro(self, now, max_age, *, now_s=None):
        if self.motion_sensor["QUATERNION"]:
            if self._quaternion_observation is None:
                return math.nan, None
            if len(self._quaternion_observation) == 3:
                (w, x, y, z), observed_at, observed_at_s = self._quaternion_observation
            else:
                (w, x, y, z), observed_at = self._quaternion_observation
                observed_at_s = None
            # Preserve the BNO055 compass convention for its native axes.
            yaw = math.atan2(1 - 2 * (y * y + z * z), 2 * (w * z + x * y))
        else:
            if self._magnetic is None:
                return math.nan, None
            observed_at = self._magnetic.observed_at
            observed_at_s = self._magnetic.freshness_time_s
            magnetic = self._magnetic.value
            if self.motion_sensor["ACC"]:
                acceleration = self._acceleration
                if acceleration is None:
                    return math.nan, None
                acc_ref_s = acceleration.freshness_time_s
                acc_age = (
                    now_s - acc_ref_s
                    if now_s is not None and acc_ref_s is not None
                    else (now - acceleration.observed_at).total_seconds()
                )
                if not 0 <= acc_age <= self.motion_observation_max_gap:
                    return math.nan, None
                magnetic = level(magnetic, *pitch_roll(acceleration.value))
            yaw = math.atan2(magnetic[Y], magnetic[X])
        if observed_at is None or not math.isfinite(yaw):
            return math.nan, None
        age = (
            now_s - observed_at_s
            if now_s is not None and observed_at_s is not None
            else (now - observed_at).total_seconds()
        )
        if not 0 <= age <= max_age:
            return math.nan, None
        return (math.degrees(yaw) + self.config.G_IMU_MAG_DECLINATION) % 360, observed_at

    def calc_motion(
        self, acceleration: AccelerationSample | None, gyro_sample=None,
        *, motion_time=_USE_ACCELERATION_TIMESTAMP,
    ):
        if motion_time == _USE_ACCELERATION_TIMESTAMP:
            motion_time = None
            if self._acceleration is not None:
                ref_s = self._acceleration.freshness_time_s
                if ref_s is not None:
                    observed_at = ref_s
                    age = monotonic() - ref_s
                else:
                    observed_at = self._acceleration.observed_at.timestamp()
                    age = datetime.now().timestamp() - observed_at
                if 0 <= age <= self.motion_observation_max_gap:
                    motion_time = observed_at
                elif self._motion_observations:
                    self._reset_motion_history()
        if acceleration is not None:
            self.modified_acc(acceleration, motion_time, gyro_sample)

    def detect_motion(self, acceleration: AccelerationSample, observed_at, gyro_sample=None):
        ref_s = acceleration.freshness_time_s
        if ref_s is not None:
            observed_s = ref_s
        else:
            sample_age = (datetime.now() - acceleration.observed_at).total_seconds()
            observed_s = time.monotonic() - max(0.0, sample_age)
        # The observation clock depends on the transport; compare in host monotonic time.
        if self.do_stationary_calibration:
            measure_after = self._stationary_calibration_measure_after_s
            if observed_s < measure_after:
                return
            # An interval ending after settling may still contain discarded motion.
            if (
                gyro_sample is not None
                and observed_s < measure_after + gyro_sample[1] / 1e6
            ):
                gyro_sample = None
        observations = self._motion_observations
        if observations and observed_at == observations[-1][0]:
            return
        if gyro_sample is not None:
            reference_bias = self.host_gyro_bias or (0.0, 0.0, 0.0)
            rate_limit = (
                _GYRO_CALIBRATION_MAX_RATE
                if any(reference_bias) else self._initial_gyro_rate_limit()
            )
            rate = np.linalg.norm(np.subtract(gyro_sample[0], reference_bias))
            if not rate <= rate_limit:
                self._reset_motion_history()
                self._set_confirmed_motion(MotionState.MOVING)
                self._m_stat_observed_s = observed_s
                return
        if observations:
            last_at = observations[-1][0]
            if not last_at < observed_at <= last_at + self.motion_observation_max_gap:
                self._reset_motion_history()
                observations = self._motion_observations
        observations.append((observed_at, acceleration.value))
        self._m_stat_observed_s = observed_s

        cutoff = observed_at - G_MOTION_WINDOW_SECONDS
        _trim_motion_window(observations, cutoff)
        variance = np.var([sample[1] for sample in observations], axis=0)
        vertical_variance = variance[Z]
        if observations[0][0] <= cutoff and np.all(variance != 0):
            # Learn the mounting calibration's noise floor from full windows.
            self._pitch_roll_variance_min_order = min(
                self._pitch_roll_variance_min_order, np.floor(np.log10(vertical_variance))
            )

        if vertical_variance < self.G_MOTION_VERTICAL_VARIANCE_THRESHOLD_G2:
            if self._quiet_since is None:
                self._quiet_since = observed_at
            if observed_at >= self._quiet_since + G_MOTION_WINDOW_SECONDS:
                self._set_confirmed_motion(MotionState.STOPPED)
            else:
                self.values["m_stat"] = np.nan
        else:
            self._quiet_since = None
            self._set_confirmed_motion(MotionState.MOVING)

        if self.do_stationary_calibration:
            self._calibrate_if_stopped(observed_at, gyro_sample, vertical_variance)

    def _calibrate_if_stopped(
        self, observed_at, gyro_sample, vertical_variance,
    ):
        observations = self._pitch_roll_observations
        order = self._pitch_roll_variance_min_order
        threshold = pow(10, 0.57 * order) if order < 0 else 0.0
        if not (vertical_variance == 0 or vertical_variance < threshold):
            observations.clear()
            return
        if (self.do_gyro_calibration or self.calibrates_gyro) and gyro_sample is None:
            observations.clear()
        observations.append((observed_at, self.values["acc_raw"], gyro_sample))
        start = observations[0][0]
        if observed_at < start + SynchronizedYaw.G_BIAS_WINDOW_US / 1_000_000:
            return

        acceleration = [sample[1] for sample in observations]
        acceleration_sd = np.std(acceleration, axis=0)
        bias = None
        rate_sd = None
        # The first acceleration is the start boundary; its gyro interval precedes it.
        gyro_samples = [sample[2] for sample in observations[1:]]
        if any(sample is not None for sample in gyro_samples):
            if None in gyro_samples:
                self._reset_motion_history()
                return
            rates, durations = zip(*gyro_samples, strict=True)
            rate_sd = np.std(rates, axis=0)
            if np.any(rate_sd > _GYRO_CALIBRATION_MAX_RATE_STD) or np.any(
                acceleration_sd > _GYRO_CALIBRATION_MAX_ACC_STD
            ):
                self._reset_motion_history()
                self._set_confirmed_motion(MotionState.MOVING)
                return
            if self.host_gyro_bias is not None:
                bias = tuple(map(float, np.average(rates, axis=0, weights=durations)))

        if self.do_gyro_calibration and bias is None:
            return
        mounting = None if self.do_gyro_calibration else pitch_roll(np.mean(acceleration, axis=0))
        self._commit_stationary_calibration(
            mounting, bias, duration_s=observed_at - start,
            angular_velocity_sd_rad_s=rate_sd, acceleration_sd_g=acceleration_sd,
        )

    def _commit_stationary_calibration(
        self, mounting, bias, *, duration_s, angular_velocity_sd_rad_s,
        acceleration_sd_g,
    ):
        if self._calibration_save_task is not None:
            return
        gyro_only = mounting is None
        label = "GYRO" if gyro_only else "PITCH_ROLL"
        updates, remove = {}, ()
        temperature = source = None
        if mounting is not None:
            updates.update(fixed_pitch=mounting[0], fixed_roll=mounting[1])
            remove = ("magnetic_heading_correction", RIDING_ROLL_AUTO_STATUS)
        if bias is not None:
            gyro = self.sensor_label["GYRO"]
            temperature, source = self._gyro_calibration_temperature()
            record = _gyro_bias_record(bias, self._trusted_utc(), temperature, source, "manual")
            updates[f"gyro_bias_{gyro}"] = record
            remove += (f"gyro_stationary_bias_{gyro}",)

        details = dict(
            duration_s=duration_s, angular_velocity_sd_rad_s=angular_velocity_sd_rad_s,
            acceleration_sd_g=acceleration_sd_g,
            discarded_initial_s=_STATIONARY_CALIBRATION_SETTLE_S,
        )

        async def save():
            try:
                await asyncio.to_thread(self.config.state.write, updates=updates, remove=remove)
            except OSError as error:
                app_logger.warning("[%s] calibration save failed: %s", label, error)
                self._finish_stationary_calibration(
                    "Calibration save failed", gyro_only=gyro_only
                )
            else:
                self._apply_stationary_calibration(
                    mounting, bias, label, temperature, source, details,
                )
                self._finish_stationary_calibration(gyro_only=gyro_only)
            finally:
                self._calibration_save_task = None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(save())
        else:
            self._calibration_save_task = loop.create_task(save())

    def _apply_stationary_calibration(
        self, mounting, bias, label, temperature, source, details,
    ):
        if bias is not None:
            self.host_gyro_bias = self._manual_gyro_bias = bias
            self._pending_stationary_bias = None
            self._gyro_bias_updated = True
        if mounting is None:
            self._heading_yaw.reset(physical=True)
            self._gyro_intervals.clear()
            self._magnetic_observations.clear()
        else:
            pitch, roll = mounting
            self.values.update(fixed_pitch=pitch, fixed_roll=roll)
            self._riding_roll_done = False
            self._reset_riding_roll_estimate()
            self.invalidate_motion_basis()
            details["imu_temperature_c"] = (
                self._imu_temperature.value if self._imu_temperature is not None else None
            )
            self._pitch_roll_calibration_details = details
            if self.imu_db is not None:
                self.imu_db.event("mounting_calibration", pitch=pitch, roll=roll, gyro_bias=bias)
                self.record_imu_calibration()
        if bias is not None:
            self._heading_yaw.set_bias_gate(
                now_s=monotonic(), temperature_c=temperature if _finite_number(temperature) else None
            )
            if mounting is None and self.imu_db is not None:
                self.imu_db.event(
                    "gyro_calibration", gyro_bias=bias, imu_temperature_c=temperature, **details,
                )
            app_logger.info(
                "[%s] %s gyro_bias_rad_s=%s temperature_c=%s temperature_source=%s",
                label, self.sensor_label["GYRO"], bias, temperature, source,
            )
        else:
            app_logger.info("[PITCH_ROLL] calibration stopped")

    def _gyro_calibration_temperature(self):
        sample = self._stationary_gyro_temperature()
        if sample is not None:
            return sample.value, self._stationary_gyro_temperature_source()
        return self.values["imu_temperature"], self.values["imu_temperature_source"]

    def modified_acc(self, sample: AccelerationSample, observed_at, gyro_sample=None):
        if not self.motion_sensor["ACC"]:
            return
        # A fixed frame keeps motion detection independent of attitude availability.
        acceleration = sample.value
        leveled = level(acceleration, self.values["fixed_pitch"], self.values["fixed_roll"])
        self.values["acc"] = leveled.copy()
        self.values["acc"][Z] -= 1.0
        if observed_at is not None:
            self.detect_motion(
                replace(sample, value=tuple(self.values["acc"])), observed_at, gyro_sample
            )

        self.values["acc_graph"] = leveled
        if self.available_sensors["MOTION"].get("BHI3_S"):
            self.values["acc_graph"][Z] += 1.0
        self.lp_filter("acc_graph", 3)
        self.values["motion"] = math.hypot(*acceleration)

    def update_motion_graph(self):
        # The display history keeps its slow cadence when IMU packets speed up.
        if not self.motion_sensor["ACC"]:
            return
        for g in self.graph_keys:
            self.graph_values[g][:, 0:-1] = self.graph_values[g][:, 1:]
            self.graph_values[g][:, -1] = self.values["acc_graph"]

    def lp_filter(self, key, filter_val):
        if not np.any(np.isnan(self.pre_value[key])):
            retention = ((filter_val - 1) / filter_val) ** self._motion_dt
            self.values[key] = (1 - retention) * self.values[
                key
            ] + retention * self.pre_value[key]
        self.pre_value[key] = self.values[key].copy()
