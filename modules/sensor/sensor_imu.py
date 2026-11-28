"""IMU observations, mounting calibration and magnetic heading processing."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import time
from time import monotonic
from typing import Literal

import numpy as np

from modules.app_logger import app_logger
from modules.helper.network.http_client import get_json
from modules.utils.geo import get_dist_on_earth
from modules.logger.mag_calibration import MagCalibrationLog
from modules.sensor.motion_state import MOTION_EVENT_WINDOW_MS, MotionState, MotionWindow
from modules.utils.sensor_samples import AccelerationSample, MagneticSample, TemperatureSample
from modules.utils.imu_geometry import GRAVITY_MPS2 as G, level, pitch_roll
from modules.utils.synchronized_yaw import (
    HeadingMotionResult,
    SynchronizedYaw,
    TimedMagneticSample,
)

X, Y, Z = 0, 1, 2
_USE_ACCELERATION_TIMESTAMP = "wall"
_MAG_DECLINATION_FETCH_TIMEOUT_SEC = 5.0
_MAG_DECLINATION_CACHE_DISTANCE_CUTOFF_M = 50000.0
_MAG_DECLINATION_API_URL = "https://geomag.bgs.ac.uk/web_service/GMModels/wmm/2025/"
# The calibration log buffers every sample; 5 minutes is about 12 MB at 50 Hz.
_MAG_CALIBRATION_TIMEOUT_S = 300.0
G_MOTION_QUEUE_SIZE = 64
G_MOTION_WINDOW_SECONDS = 2.0
_PITCH_ROLL_SETTLE_S = 2.0
_GYRO_CALIBRATION_MAX_RATE = 0.05  # rad/s
# LSM6DS3TR-C's typical zero-rate offset is specified per axis.
_GYRO_CALIBRATION_INITIAL_RATE_LIMITS = {"LSM6DS3TRC": math.radians(6)}
_GYRO_CALIBRATION_MAX_RATE_STD = math.radians(0.05)  # Per-axis SD of interval means.
_GYRO_CALIBRATION_MAX_ACC_STD = 0.02  # g per axis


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

    MAG_CALIBRATION_MOTION_INTERVAL_S = 0.1
    is_mag_declination_modified = False
    imu_db = None
    motion_source = None
    supports_gyro_intervals = False
    moving_threshold = 0
    moving_threshold_min = 0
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
        "acc_variance",
    )

    mag_calibration_log = None
    do_pitch_roll_calibration = False
    mag_calib_ready = False

    # for graph
    graph_keys = ("g_acc",)

    def init_motion(self):
        self._imu_temperature = self._baro_temperature = None
        self.host_gyro_bias = None  # In sensor axes, when the host owns calibration.
        self.magnetic_heading_calibration_epoch = 0
        self.on_motion_update = None
        self.values_mod = {"mag_min": None, "mag_max": None}
        self._configure_axes()
        self._gyro_intervals = deque(maxlen=G_MOTION_QUEUE_SIZE)
        self._magnetic_observations = deque(maxlen=G_MOTION_QUEUE_SIZE)
        self._heading_yaw = SynchronizedYaw()
        self._heading_yaw.on_gyro_bias = self._record_stationary_gyro_offset
        self._last_logged_gyro_offsets = {}
        self._heading_mag_seq = 0
        self._motion_event_samples = deque()
        self._motion_window = None
        self._motion_event_after_s = None
        self._motion_event_epoch = 0
        self._native_gyro_seq = 0
        self._pitch_roll_measure_after_s = None
        self._pitch_roll_calibration_details = {}
        self.motion_sensor = {
            "ACC": False,
            "GYRO": False,
            "MAG": False,
            "QUATERNION": False,
        }
        self.sensor_label = {"MAG": "", "GYRO": ""}
        self.values.update(fixed_pitch=0.0, fixed_roll=0.0)
        self.mag_calibration_log = None
        self._mag_calibration_writes = set()
        self.is_mag_declination_modified = False
        self._mag_declination_task = None
        self._mag_declination_fetch_started = False
        self._mag_declination_cache = self._load_mag_declination_cache()

    def restore_motion(self):
        self._restore_mag_calibration()
        for k in ("fixed_pitch", "fixed_roll"):
            self.values[k] = self.config.state.get_value(k, 0.0)
        if self.host_gyro_bias is not None:
            self._restore_gyro_bias()

    def _restore_mag_calibration(self):
        self.mag_calib_ready = False
        for k in ("mag_min", "mag_max"):
            self.values_mod[k] = self.config.state.get_value(
                f"{k}_{self.sensor_label['MAG']}", None
            )
        self.calc_mag_scales()

    def _restore_gyro_bias(self):
        self.host_gyro_bias = self.config.state.get_value(
            f"gyro_bias_{self.sensor_label['GYRO']}", (0.0, 0.0, 0.0)
        )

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
        return not self.do_mag_calibration and (
            self.motion_sensor["ACC"] or self.motion_sensor["QUATERNION"]
        )

    @property
    def calibrates_gyro(self):
        return self.host_gyro_bias is not None and self.supports_gyro_intervals

    @property
    def motion_observation_interval(self):
        return self.motion_interval

    @property
    def motion_observation_max_gap(self):
        # Bound how long the last valid acceleration can support a motion decision.
        return 2 * self.motion_observation_interval

    def reset_motion(self):
        self.finish_mag_calibration("interrupted")
        self._clear_heading_observations()
        self._heading_yaw.reset()
        self._reset_motion_event_window()
        self._motion_event_epoch += 1
        self.values["motion_event_epoch"] = self._motion_event_epoch
        self.values["motion_event_totals"] = (np.nan, np.nan)
        self._acceleration = None
        self._native_gyro_seq = 0
        self.pre_value = {}
        for key in self.elements_vec:
            self.values[key] = np.zeros(3)
            self.pre_value[key] = np.full(3, np.nan)
        self.values["mag_scale"] = np.ones(3)
        self._quaternion_observation = None
        if self.do_pitch_roll_calibration:
            self._finish_pitch_roll_calibration("Calibration interrupted.")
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
        self.values["acc_variance"] = np.full(3, np.nan)

    def _clear_heading_observations(self):
        self._magnetic = None
        self._gyro_intervals.clear()
        self._magnetic_observations.clear()

    def invalidate_motion_basis(self, *, reset=False):
        if reset:
            self.reset_motion()
        else:
            self._clear_heading_observations()
            self._native_gyro_seq = 0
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
        if magnetic is not None:
            self._process_mag(magnetic)
        self.read_gyro()
        self.read_mag()
        self.read_quaternion()
        self.calc_motion(acceleration)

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
                if (
                    self.do_pitch_roll_calibration and self.calibrates_gyro
                    and gyro.acceleration is not None
                ):
                    gyro_sample = gyro.angular_velocity, gyro.dt_us
            elif update.missing_gyro is not None:
                update.missing_gyro()
            self.calc_motion(
                self._acceleration if update.refresh_acceleration else acceleration,
                gyro_sample, motion_time=update.motion_time,
            )

    def _sync_native_magnetic(self, magnetic, gyro, read_at):
        offset = (magnetic.observed_at - read_at).total_seconds()
        captured_at = gyro.received_at + offset
        source_s = self._heading_yaw.source_time(captured_at)
        if source_s is not None and abs(offset) <= self.motion_observation_max_gap:
            self._queue_heading_magnetic(
                magnetic, epoch=gyro.epoch, ts_ms=round(source_s * 1000),
                received_at=captured_at,
            )

    def _queue_heading_magnetic(
        self, magnetic: MagneticSample, *, epoch, ts_ms, received_at, seq=None
    ):
        if seq is None:
            self._heading_mag_seq = (self._heading_mag_seq + 1) % 2**32
            seq = self._heading_mag_seq
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.put(
                "magnetic_sync", epoch, seq, ts_ms, received_at,
                magnetic.observed_at.timestamp(), *magnetic.value,
            )
        self._magnetic_observations.append(
            TimedMagneticSample(
                epoch, seq, ts_ms, received_at, magnetic.value, magnetic.observed_at,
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
            return None
        if self.do_mag_calibration or self.do_pitch_roll_calibration:
            self._heading_yaw.reset(physical=True)
            return HeadingMotionResult("CALIBRATING")
        now_s = time.monotonic()
        acceleration_motion = self.acceleration_motion(now_s)
        return self._heading_yaw.update(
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
            stationary_inputs=(
                (*stationary_inputs, acceleration_motion.name)
                if stationary_inputs is not None
                else None
            ),
        )

    def _stationary_gyro_temperature(self):
        return self._imu_temperature

    def heading_turn_rate(self, start_s, end_s):
        now = datetime.now().timestamp()
        return self._heading_yaw.turn_rate(
            now - start_s, now - end_s, now_s=time.monotonic()
        )

    @staticmethod
    def _parse_datetime_value(value):
        if value is None:
            return None

        if isinstance(value, datetime):
            dt = value
        else:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                return None

        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _is_valid_number(value):
        if value is None:
            return False
        try:
            return bool(np.isfinite(value))
        except TypeError:
            return False

    def _load_mag_declination_cache(self):
        state = self.config.state
        if state is None:
            return None

        declination = state.get_value("mag_declination_deg", None)
        updated_at = self._parse_datetime_value(
            state.get_value("mag_declination_updated_at", None)
        )
        lat = state.get_value("mag_declination_lat", None)
        lon = state.get_value("mag_declination_lon", None)

        if (
            not self._is_valid_number(declination)
            or updated_at is None
            or not self._is_valid_number(lat)
            or not self._is_valid_number(lon)
        ):
            return None

        return {
            "deg": float(declination),
            "updated_at": updated_at,
            "lat": float(lat),
            "lon": float(lon),
        }

    def _store_mag_declination_cache(self, declination, lat, lon, gps_time):
        state = self.config.state
        if state is None:
            return

        updated_at = gps_time.astimezone(timezone.utc).isoformat()
        state.set_value("mag_declination_deg", float(declination))
        state.set_value("mag_declination_updated_at", updated_at)
        state.set_value("mag_declination_lat", float(lat))
        state.set_value("mag_declination_lon", float(lon), force_apply=True)
        self._mag_declination_cache = {
            "deg": float(declination),
            "updated_at": self._parse_datetime_value(updated_at),
            "lat": float(lat),
            "lon": float(lon),
        }

    def _is_mag_declination_position_valid(
        self, gps_sensor, lat, lon, mode, status, dop, satellites
    ):
        if (
            not self._is_valid_number(lat)
            or not self._is_valid_number(lon)
            or abs(float(lat)) > 90
            or abs(float(lon)) > 180
        ):
            return False

        try:
            mode_value = int(mode)
        except (TypeError, ValueError):
            return False
        if mode_value < 3:
            return False

        if len(dop) != 3:
            return False
        for value, value_cutoff in zip(dop, gps_sensor.valid_cutoff_dof):
            if not self._is_valid_number(value) or float(value) >= value_cutoff:
                return False

        try:
            used_sats = int(satellites[0])
        except (TypeError, ValueError):
            return False

        if not gps_sensor.check_3DGPS_FIX_status(status) and used_sats <= 3:
            return False

        return True

    def _get_mag_declination_context(self):
        logger = self.config.logger
        sensor_core = logger.sensor if logger is not None else None
        if sensor_core is None:
            return None

        gps_sensor = sensor_core.sensor_gps
        gps_values = sensor_core.values["GPS"]

        lat = gps_values["lat"]
        lon = gps_values["lon"]
        dop = (
            gps_values["pdop"],
            gps_values["hdop"],
            gps_values["vdop"],
        )
        satellites = (
            gps_values["used_sats"],
            gps_values["total_sats"],
        )
        if not self._is_mag_declination_position_valid(
            gps_sensor,
            lat,
            lon,
            gps_values["mode"],
            gps_values["status"],
            dop,
            satellites,
        ):
            return None

        gps_time = self._parse_datetime_value(gps_values["time"])
        if gps_time is None or gps_time.year < 2000:
            return None

        return {
            "lat": float(lat),
            "lon": float(lon),
            "gps_time": gps_time,
        }

    def _is_mag_declination_cache_hit(self, cache, lat, lon, gps_time):
        if cache is None:
            return False

        if gps_time.strftime("%Y-%m") != cache["updated_at"].strftime("%Y-%m"):
            return False

        distance = get_dist_on_earth(cache["lon"], cache["lat"], lon, lat)
        return distance <= _MAG_DECLINATION_CACHE_DISTANCE_CUTOFF_M

    def _apply_mag_declination(self, declination):
        self.config.G_IMU_MAG_DECLINATION = float(declination)
        self.is_mag_declination_modified = True

    def _schedule_mag_declination_update(self):
        if self.is_mag_declination_modified:
            return

        context = self._get_mag_declination_context()
        if context is None:
            return

        cache = self._mag_declination_cache
        if self._is_mag_declination_cache_hit(
            cache, context["lat"], context["lon"], context["gps_time"]
        ):
            self._apply_mag_declination(cache["deg"])
            app_logger.info("mag declination cache hit: %.3f deg", cache["deg"])
            return

        if self._mag_declination_fetch_started:
            return

        self._mag_declination_fetch_started = True
        app_logger.info("mag declination cache miss")
        self._mag_declination_task = asyncio.create_task(
            self._update_mag_declination_async(
                context["lat"], context["lon"], context["gps_time"]
            )
        )

    async def _fetch_mag_declination_from_bgs(self, lat, lon, gps_time):
        response = await get_json(
            _MAG_DECLINATION_API_URL,
            params={
                "latitude": f"{lat:.8f}",
                "longitude": f"{lon:.8f}",
                "altitude": "0",
                "date": gps_time.date().isoformat(),
                "format": "json",
            },
            timeout=_MAG_DECLINATION_FETCH_TIMEOUT_SEC,
        )
        if response is None:
            raise RuntimeError("failed to fetch magnetic declination")

        try:
            return float(
                response["geomagnetic-field-model-result"]["field-value"][
                    "declination"
                ]["value"]
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("invalid magnetic declination response") from exc

    async def _update_mag_declination_async(self, lat, lon, gps_time):
        cache = self._mag_declination_cache
        app_logger.info("mag declination fetch started")

        try:
            async with self.config.network.bt_tethering_session(
                self._update_mag_declination_async.__name__
            ) as connected:
                if not connected:
                    raise RuntimeError("network unavailable")
                declination = await self._fetch_mag_declination_from_bgs(
                    lat,
                    lon,
                    gps_time,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if cache is not None:
                self._apply_mag_declination(cache["deg"])
                app_logger.warning(
                    "mag declination fetch timed out/failed; using stale cache: %s",
                    exc,
                )
            else:
                self.is_mag_declination_modified = True
                app_logger.warning(
                    "mag declination fetch timed out/failed: %s",
                    exc,
                )
            return

        self._apply_mag_declination(declination)
        self._store_mag_declination_cache(declination, lat, lon, gps_time)
        app_logger.info("mag declination fetch succeeded: %.3f deg", declination)

    async def close_bhi3(self):
        if self.available_sensors["MOTION"].get("BHI3_S"):
            await asyncio.to_thread(self.sensor["i2c_imu"].close)

    @property
    def can_calibrate_mag(self):
        return self.motion_sensor["MAG"]

    def mag_calibration_metadata(self):
        metadata = {
            "board": self.config.G_BOARD_TYPE,
            "mag_min_before": self._mag_calibration_vector(self.values_mod["mag_min"]),
            "mag_max_before": self._mag_calibration_vector(self.values_mod["mag_max"]),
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
        return metadata

    @staticmethod
    def _mag_calibration_vector(vector):
        return None if vector is None else np.asarray(vector).tolist()

    def update_mag_calibration_state(self, show_popup=True):
        if self.do_mag_calibration:
            self.finish_mag_calibration()
            msg = "[MAG] calibration stopped"
        elif not self.can_calibrate_mag:
            msg = "[MAG] calibration unavailable"
        else:
            self.mag_calibration_log = MagCalibrationLog(
                self.mag_calibration_metadata()
            )
            self.mag_calib_ready = False
            self.invalidate_motion_basis()
            self.values_mod.update(mag_min=None, mag_max=None)
            self.values["mag_center"] = np.zeros(3)
            self.values["mag_scale"] = np.ones(3)
            self._reset_motion_event_window(after_s=monotonic())
            self._reset_motion_history()
            self.mag_calibration_started()
            msg = "[MAG] calibration started"

        if show_popup and self.config.gui is not None:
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
        self._reset_motion_event_window(after_s=monotonic())
        self._reset_motion_history()
        self.invalidate_motion_basis()

        minimum = self.values_mod["mag_min"]
        maximum = self.values_mod["mag_max"]
        has_samples = minimum is not None and maximum is not None
        # A timeout ends a forgotten calibration like Finish.
        applied = status in ("finished", "timeout") and has_samples
        result = {
            "status": status,
            "applied": applied,
            "mag_min": self._mag_calibration_vector(minimum),
            "mag_max": self._mag_calibration_vector(maximum),
            "mag_center": self.values["mag_center"].tolist() if has_samples else None,
            "mag_scale": self.values["mag_scale"].tolist() if has_samples else None,
        }
        state = self.config.state
        if applied:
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
        else:
            for key in ("mag_min", "mag_max"):
                old = capture.metadata[f"{key}_before"]
                self.values_mod[key] = None if old is None else np.asarray(old)
            self.mag_calib_ready = False
            self.values["mag_center"] = np.zeros(3)
            self.values["mag_scale"] = np.ones(3)
            self.calc_mag_scales()

        task = asyncio.create_task(
            self._write_mag_calibration(capture, result, applied)
        )
        self._mag_calibration_writes.add(task)
        task.add_done_callback(self._mag_calibration_writes.discard)
        if status == "timeout":
            app_logger.info("[MAG] calibration finished by the %d s limit", _MAG_CALIBRATION_TIMEOUT_S)
            completed = getattr(self.config.gui, "mag_calibration_timed_out", None)
            if completed is not None:
                completed()

    async def _write_mag_calibration(self, capture, result, applied):
        try:
            path = await asyncio.to_thread(capture.write, result)
        except (OSError, TypeError, ValueError, np.linalg.LinAlgError):
            app_logger.exception("[MAG] calibration log write failed")
        else:
            app_logger.info("[MAG] calibration log: %s", path)
        if applied:
            try:
                await asyncio.to_thread(self.config.state.write)
            except OSError:
                app_logger.exception("[MAG] calibration state write failed")

    async def wait_mag_calibration_log(self):
        await asyncio.gather(*self._mag_calibration_writes)

    def _reset_pitch_roll_calibration(self, active):
        now = monotonic()
        self.do_pitch_roll_calibration = active
        self._pitch_roll_measure_after_s = now + _PITCH_ROLL_SETTLE_S if active else None
        self._reset_motion_event_window(after_s=now)
        self._reset_motion_history()

    def update_pitch_roll_calibration_state(self, show_popup=True):
        if self.do_pitch_roll_calibration:
            self._reset_pitch_roll_calibration(False)
            msg = "[PITCH_ROLL] calibration canceled"
        elif self.can_calibrate_pitch_roll:
            self._reset_pitch_roll_calibration(True)
            self._gyro_intervals.clear()
            msg = "[PITCH_ROLL] calibration started"
        else:
            msg = "[PITCH_ROLL] calibration unavailable"

        if show_popup and self.config.gui is not None:
            self.config.gui.show_popup(msg, 5)
        app_logger.info(msg)
        return self.do_pitch_roll_calibration

    def _finish_pitch_roll_calibration(self, error=None):
        m_stat = self.values["m_stat"]
        self._reset_pitch_roll_calibration(False)
        if error is None:
            self.values["m_stat"] = m_stat
        completed = getattr(self.config.gui, "pitch_roll_calibration_completed", None)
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
            self.do_mag_calibration or self.do_pitch_roll_calibration
            or (boundary is not None and received_at <= boundary)
        ):
            return
        self._motion_window = None
        samples = self._motion_event_samples
        if totals is None:
            self._reset_motion_event_window()
            return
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
        while len(samples) > 1 and samples[1][0] <= cutoff:
            samples.popleft()
        start_ms, baseline = samples[0]
        any_count, no_count = motion_event_counts_since(totals, baseline)
        self.values["any_motion"], self.values["no_motion"] = any_count, no_count
        if start_ms <= cutoff:
            self._motion_window = MotionWindow(
                received_at, ts_ms - start_ms, any_count, no_count
            )

    def acceleration_motion(self, now):
        if (
            self.do_mag_calibration or self.do_pitch_roll_calibration
            or self._m_stat_observed_s is None
            or not 0 <= now - self._m_stat_observed_s <= self.motion_observation_max_gap
        ):
            return MotionState.UNKNOWN
        if self.values["m_stat"] == 0:
            return MotionState.STILL
        if self.values["m_stat"] == 1 and self._quiet_since is None:
            return MotionState.MOVING
        # While confirming stillness, m_stat is 1 without movement evidence.
        return MotionState.UNKNOWN

    def current_motion_window(self, now):
        if self.motion_source is None:
            return None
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

    def _read_bhi3_samples(self):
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
        acc = (
            self._acceleration_sample(acceleration, datetime.fromtimestamp(acc_ns / 1e9))
            if acc_ns else None
        )
        mag = (
            self._magnetic_sample(magnetic, datetime.fromtimestamp(mag_ns / 1e9))
            if mag_ns else None
        )
        return acc, replace(mag, received_at_s=monotonic()) if mag is not None else None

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
                return (
                    self._acceleration_sample(acceleration, datetime.fromtimestamp(unix_ns / 1e9))
                    if unix_ns else None
                )
            else:
                acceleration = self._read_acc_sample(imu)
        except (OSError, TypeError, ValueError):
            return None
        return self._acceleration_sample(acceleration, datetime.now())

    def _acceleration_sample(self, value, observed_at):
        if self._acceleration is None or observed_at != self._acceleration.observed_at:
            return AccelerationSample.from_reading(value, observed_at)
        return None

    def _process_acc(self, sample: AccelerationSample, *, return_raw=False):
        vector = np.asarray(sample.value)
        raw = self.change_axis(vector)
        self.values["acc_raw"] = raw
        if not return_raw:
            self.values["acc_mod"] = raw.copy()
        self._acceleration = replace(sample, value=tuple(raw))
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
                return self._magnetic_sample(vector, datetime.now())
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

    def _magnetic_sample(self, value, observed_at):
        if self._magnetic is None or observed_at != self._magnetic.observed_at:
            return MagneticSample.from_reading(value, observed_at)
        return None

    def _process_mag(self, sample: MagneticSample):
        vector = np.asarray(sample.value)
        raw = self.change_axis(vector, is_mag=True)
        self.values["mag_raw"] = raw
        if not self.do_mag_calibration:
            self._schedule_mag_declination_update()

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

        self.values["mag_center"] = (maximum + minimum) / 2
        axis = (maximum - minimum) / 2
        if np.any(np.isnan(axis)):
            self.mag_calib_ready = False
            return

        positive_axis = axis > 0
        if not np.any(positive_axis):
            self.mag_calib_ready = False
            return

        mag_scale = np.ones(3)
        mag_scale[positive_axis] = np.mean(axis[positive_axis]) / axis[positive_axis]
        self.values["mag_scale"] = mag_scale
        self.mag_calib_ready = True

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
            self._schedule_mag_declination_update()
            self._quaternion_observation = quaternion, datetime.now()

    def magnetic_heading_without_gyro(self, now, max_age):
        if self.motion_sensor["QUATERNION"]:
            if self._quaternion_observation is None:
                return math.nan, None
            (w, x, y, z), observed_at = self._quaternion_observation
            # Preserve the BNO055 compass convention for its native axes.
            yaw = math.atan2(1 - 2 * (y * y + z * z), 2 * (w * z + x * y))
        else:
            if self._magnetic is None:
                return math.nan, None
            observed_at = self._magnetic.observed_at
            magnetic = self._magnetic.value
            if self.motion_sensor["ACC"]:
                acceleration = self._acceleration
                if acceleration is None or not (
                    0 <= (now - acceleration.observed_at).total_seconds()
                    <= self.motion_observation_max_gap
                ):
                    return math.nan, None
                magnetic = level(magnetic, *pitch_roll(acceleration.value))
            yaw = math.atan2(magnetic[Y], magnetic[X])
        if (
            observed_at is None or not math.isfinite(yaw)
            or not 0 <= (now - observed_at).total_seconds() <= max_age
        ):
            return math.nan, None
        return (math.degrees(yaw) + self.config.G_IMU_MAG_DECLINATION) % 360, observed_at

    def calc_motion(
        self, acceleration: AccelerationSample | None, gyro_sample=None,
        *, motion_time=_USE_ACCELERATION_TIMESTAMP,
    ):
        if motion_time == _USE_ACCELERATION_TIMESTAMP:
            motion_time = None
            if self._acceleration is not None:
                observed_at = self._acceleration.observed_at.timestamp()
                age = datetime.now().timestamp() - observed_at
                if 0 <= age <= self.motion_observation_max_gap:
                    motion_time = observed_at
                elif self._motion_observations:
                    self._reset_motion_history()
        if acceleration is not None:
            self.modified_acc(acceleration, motion_time, gyro_sample)

    def detect_motion(self, acceleration: AccelerationSample, observed_at, gyro_sample=None):
        sample_age = (datetime.now() - acceleration.observed_at).total_seconds()
        observed_s = time.monotonic() - max(0.0, sample_age)
        # The observation clock depends on the transport; compare in host monotonic time.
        if self.do_pitch_roll_calibration:
            measure_after = self._pitch_roll_measure_after_s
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
            rate_limit = _GYRO_CALIBRATION_MAX_RATE
            reference_bias = self.host_gyro_bias or (0.0, 0.0, 0.0)
            if not any(reference_bias):
                rate_limit = _GYRO_CALIBRATION_INITIAL_RATE_LIMITS.get(
                    self.sensor_label["GYRO"], rate_limit
                )
            rate = np.linalg.norm(np.subtract(gyro_sample[0], reference_bias))
            if not rate <= rate_limit:
                self._reset_motion_history()
                self.values["m_stat"] = 1
                self._m_stat_observed_s = observed_s
                return
        if observations:
            last_at = observations[-1][0]
            if not last_at < observed_at <= last_at + self.motion_observation_max_gap:
                self._reset_motion_history()
                observations = self._motion_observations
        observations.append((observed_at, acceleration.value))
        self._m_stat_observed_s = observed_s

        # Retain the observation at or just before the window's left edge.
        cutoff = observed_at - G_MOTION_WINDOW_SECONDS
        while len(observations) > 1 and observations[1][0] <= cutoff:
            observations.popleft()
        variance = np.var([sample[1] for sample in observations], axis=0)
        if observations[0][0] <= cutoff:
            self.update_moving_threshold(variance)

        if variance[Z] < self.moving_threshold or (
            self.do_pitch_roll_calibration and variance[Z] == 0
        ):
            if self._quiet_since is None:
                self._quiet_since = observed_at
            self.values["m_stat"] = int(
                observed_at < self._quiet_since + G_MOTION_WINDOW_SECONDS
            )
        else:
            self._quiet_since = None
            self.values["m_stat"] = 1

        if self.do_pitch_roll_calibration:
            self.calibrate_pitch_roll_if_stopped(observed_at, gyro_sample)

    def calibrate_pitch_roll_if_stopped(self, observed_at, gyro_sample):
        observations = self._pitch_roll_observations
        if self._quiet_since is None:
            observations.clear()
            return
        if self.calibrates_gyro and gyro_sample is None:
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
                self.values["m_stat"] = 1
                return
            rates, durations = zip(*gyro_samples, strict=True)
            rate_sd = np.std(rates, axis=0)
            if np.any(rate_sd > _GYRO_CALIBRATION_MAX_RATE_STD) or np.any(
                acceleration_sd > _GYRO_CALIBRATION_MAX_ACC_STD
            ):
                self._reset_motion_history()
                self.values["m_stat"] = 1
                return
            if self.host_gyro_bias is not None:
                bias = tuple(map(float, np.average(rates, axis=0, weights=durations)))

        pitch, roll = pitch_roll(np.mean(acceleration, axis=0))

        self._commit_pitch_roll_calibration(
            pitch, roll, bias, duration_s=observed_at - start,
            angular_velocity_sd_rad_s=rate_sd, acceleration_sd_g=acceleration_sd,
        )

    def _commit_pitch_roll_calibration(
        self, pitch, roll, bias, *, duration_s, angular_velocity_sd_rad_s,
        acceleration_sd_g,
    ):
        updates = {"fixed_pitch": pitch, "fixed_roll": roll}
        if bias is not None:
            updates[f"gyro_bias_{self.sensor_label['GYRO']}"] = bias
        try:
            self.config.state.write(
                updates=updates, remove=("magnetic_heading_correction",)
            )
        except OSError as error:
            app_logger.warning("[PITCH_ROLL] calibration save failed: %s", error)
            self._finish_pitch_roll_calibration("Calibration save failed")
            return

        if bias is not None:
            self.host_gyro_bias = bias
        self.values.update(fixed_pitch=pitch, fixed_roll=roll)
        self.invalidate_motion_basis()
        self._pitch_roll_calibration_details = {
            "duration_s": duration_s,
            "angular_velocity_sd_rad_s": angular_velocity_sd_rad_s,
            "acceleration_sd_g": acceleration_sd_g,
            "imu_temperature_c": (
                self._imu_temperature.value if self._imu_temperature is not None else None
            ),
            "discarded_initial_s": _PITCH_ROLL_SETTLE_S,
        }
        if self.imu_db is not None:
            self.imu_db.event("mounting_calibration", pitch=pitch, roll=roll, gyro_bias=bias)
            self.record_imu_calibration()
        if bias is not None:
            temperature, source = self._gyro_calibration_temperature()
            app_logger.info(
                "[PITCH_ROLL] %s gyro_bias_rad_s=%s temperature_c=%s temperature_source=%s",
                self.sensor_label["GYRO"], bias, temperature, source,
            )
        else:
            app_logger.info("[PITCH_ROLL] calibration stopped")
        self._finish_pitch_roll_calibration()

    def _gyro_calibration_temperature(self):
        return self.values["imu_temperature"], self.values["imu_temperature_source"]

    def update_moving_threshold(self, variance):
        if np.any(variance == 0):
            return

        variance_order = np.floor(np.log10(variance))
        self.values["acc_variance"] = variance_order
        o = variance_order[Z]
        # if np.sum(variance_order == o) >= 2 and o < self.moving_threshold_min:
        if o < self.moving_threshold_min:
            self.moving_threshold_min = o
            self.moving_threshold = pow(10, 0.57 * o)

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
