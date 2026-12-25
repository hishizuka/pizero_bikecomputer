"""Align magnetic observations with continuous three-axis gyro interval rotations.

Inputs use a common clock for both sensors. Fractional intervals assume constant
body angular velocity within the transmitted average; unsent time is never
extrapolated. This cannot recover the original order of 50 Hz rotations.
"""

from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime
import math

import numpy as np

from modules.utils.sensor_clock import ShortWindowClockFreshness
from modules.utils.sensor_samples import SpeedSample, TemperatureSample

from .geo import get_angle_difference
from .imu_geometry import GRAVITY_MPS2, mounting_rotation, pitch_roll


def _rotation(vector):
    angle = float(np.linalg.norm(vector))
    if angle < 1e-12:
        return np.eye(3)
    x, y, z = vector / angle
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return np.eye(3) + math.sin(angle) * cross + (1 - math.cos(angle)) * cross @ cross


@dataclass(frozen=True)
class HeadingMotionResult:
    state: str
    checked_epoch: int | None = None
    checked_seq: int | None = None
    checked_ts_ms: int | None = None
    pending_observations: int = 0
    delta_heading_deg: float = math.nan
    checked_age_s: float = math.inf
    delta_time_s: float = math.nan
    gyro_yaw_deg: float = math.nan
    gyro_segment: int | None = None  # May persist while the live yaw is stale.
    magnetic_yaw_deg: float = math.nan
    magnetic_segment: int | None = None
    magnetic_phase_deg: float = math.nan
    magnetic_field_ut: float = math.nan
    tilt_correction_deg: float = math.nan
    gravity_correction_deg: float = math.nan
    gyro_bias_rad_s: tuple = ()
    magnetic_observed_at: datetime | None = None
    gravity_residual_deg: float = math.nan
    gyro_time_s: float | None = None
    gyro_age_s: float = 0.0
    magnetic_updates: tuple["HeadingMotionResult", ...] = ()
    pitch_rad: float = math.nan
    roll_rad: float = math.nan
    magnetic_riding: bool = False
    magnetic_gravity_phase_deg: float = math.nan
    magnetic_observed_at_s: float | None = None
    magnetic_freshness_ref_s: float | None = None


@dataclass(frozen=True, slots=True)
class TimedMagneticSample:
    epoch: int
    seq: int
    ts_ms: int  # Gyro clock.
    received_at: float  # Host monotonic time.
    value: tuple[float, float, float]
    observed_at: datetime  # Host wall time.
    observed_at_s: float | None = None  # Host monotonic observation time.
    freshness_ref_s: float | None = None  # Host monotonic freshness reference.


@dataclass(frozen=True)
class _Span:
    start_s: float
    end_s: float
    orientation: np.ndarray
    velocity: np.ndarray
    yaw_deg: float
    segment: int
    acceleration: tuple[float, float, float] | None
    host_start_s: float | None = None
    host_end_s: float | None = None


@dataclass
class _StillnessStop:
    start_s: float
    last_at: float
    window: deque = field(default_factory=deque)
    window_us: int = 0
    candidate: list = field(default_factory=list)
    candidate_us: int = 0
    candidate_end_s: float | None = None
    temperature_c: float | None = None
    complete_us: int = 0
    classification: str = "short"
    minima: tuple = (None, None, None)
    updated: bool = False
    skipped_reason: str | None = None


class SynchronizedYaw:
    imu_db = None
    on_gyro_bias = None
    G_MAX_AGE_S = 2.0
    G_MAX_INTERVAL_S = 1.5
    G_HISTORY = 64
    G_BOUNDARY_ERROR_S = 0.001000001
    G_SEED_RATE_RAD_S = 0.05
    G_GRAVITY_TIME_CONSTANT_S = 3.0
    G_GRAVITY_MAX_CORRECTION_RAD_S = math.radians(7)
    G_GRAVITY_MAX_LATERAL_MPS2 = 0.85
    G_GRAVITY_MAX_TURN_RAD_S = 0.35
    G_GRAVITY_MAX_TURN_WITHOUT_SPEED_RAD_S = 0.12
    G_GRAVITY_STABILITY_DOT = math.cos(math.radians(9))
    G_SPEED_MAX_AGE_S = 1.5
    G_MAGNETIC_MIN_SPEED_MPS = 6 / 3.6
    G_BANK_WINDOW_S = 2.0
    G_MIN_HORIZONTAL = 0.2
    G_ROTATION_STEP_RAD = math.radians(10)
    G_MAX_INTERVAL_ROTATION_RAD = math.radians(2160)
    G_BIAS_RATE_RAD_S = 0.025
    G_BIAS_WINDOW_US = 5_000_000
    G_BIAS_MAX_AVERAGE_US = 30_000_000
    G_BIAS_MIN_INTERVALS = 5
    G_BIAS_RATE_SD_RAD_S = math.radians(0.04)
    G_BIAS_ACCELERATION_SD_G = 0.002
    G_BIAS_ACCELERATION_MIN_G = 0.9
    G_BIAS_ACCELERATION_MAX_G = 1.1
    G_BIAS_GRAVITY_CHANGE_DEG = 0.1
    G_BIAS_GRAVITY_EDGE_US = 1_000_000
    G_BIAS_TEMPERATURE_STEP_C = 1.0
    G_BIAS_MAX_AGE_S = 30 * 60
    G_BIAS_STOP_SPEED_MPS = 0.3

    def __init__(self, *, clock_drift_ppm=0):
        self._epoch = None
        self._calibration_epoch = None
        self._mounting = None
        self._offset = None
        self._clock_ts_ms = 0
        self._clock_drift = clock_drift_ppm / 1_000_000
        self._freshness_clock = ShortWindowClockFreshness(
            on_reset=self._on_freshness_clock_reset
        )
        self._result = HeadingMotionResult("UNVERIFIED")
        self._segment = 0
        self._bias = np.zeros(3)
        self._bias_at = None
        self._bias_temperature_c = None
        self._clear_geometry()

    def _clear_geometry(self):
        self._debug_checkpoint_session = None
        self._spans = deque()
        self._pending = deque()
        self._previous_imu = None
        self._orientation = None
        self._yaw = 0.0
        self._gravity_correction = math.nan
        self._gravity_residual = math.nan
        self._last_gravity = None
        self._previous_mag = None
        self._last_mag_seq = None
        self._checked = None
        self._stillness = None
        self._previously_stationary = False
        self._reset_pending = False
        self._speeds = deque(maxlen=self.G_HISTORY)

    def reset(self, *, physical=False, reason=None):
        if self._stillness is not None:
            self.finish_stop(
                self._stillness.last_at, "calibration" if physical else "stream_reset",
                apply_candidate=not physical,
            )
        if self.imu_db is not None and self.imu_db.active and self._orientation is not None:
            self.imu_db.event(
                "gyro_reset", segment=self._segment,
                reason=reason or ("calibration" if physical else "stream_reset"),
            )
        if physical:
            self._calibration_epoch = self._mounting = None
            self._bias = np.zeros(3)
            self._bias_at = self._bias_temperature_c = None
        self._clear_geometry()
        self._reset_pending = True
        self._result = HeadingMotionResult("UNVERIFIED")
        if not physical:
            self._offset = None
            self._clock_ts_ms = 0
            self._freshness_clock.reset()

    def set_bias_gate(self, now_s, temperature_c):
        self._bias_at = now_s
        self._bias_temperature_c = temperature_c

    def restore_stationary_bias(self, residual_flu):
        self._bias = np.asarray(residual_flu, dtype=float)
        self.set_bias_gate(None, None)
        self._debug_checkpoint_session = None

    def reset_magnetic_source(self, calibration_epoch):
        # A magnetometer stream change leaves the gyro and mounting intact.
        self._pending.clear()
        self._previous_mag = self._last_mag_seq = self._checked = None
        self._result = HeadingMotionResult("UNVERIFIED")
        if self._calibration_epoch is not None:
            self._calibration_epoch = calibration_epoch

    def _on_freshness_clock_reset(self, reason, epoch, received_at):
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.event(
                "clock_freshness_reset",
                source="synchronized_yaw",
                reason=reason,
                epoch=epoch,
                received_at=received_at,
            )

    def observe_clock(self, sample, *, host_time_s=None):
        reference_s = sample.received_at if host_time_s is None else host_time_s
        if not math.isfinite(reference_s):
            return
        if sample.epoch != self._epoch:
            self.reset(reason="sensor_epoch")
            self._epoch = sample.epoch
        offset = reference_s - sample.ts_ms / 1000
        if self._offset is None:
            self._offset = offset
        else:
            # Follow gradual drift without treating a receive delay as clock drift.
            elapsed_s = min(
                self.G_MAX_AGE_S, max(0, sample.ts_ms - self._clock_ts_ms) / 1000
            )
            self._offset = min(offset, self._offset + elapsed_s * self._clock_drift)
        self._clock_ts_ms = max(self._clock_ts_ms, sample.ts_ms)

    def source_age(self, sample, now_s):
        if self._offset is None or sample.epoch != self._epoch:
            return math.inf
        return max(0.0, now_s - sample.ts_ms / 1000 - self._offset)

    def sample_age(self, sample, now_s):
        if sample.epoch != self._epoch:
            return math.inf
        if sample.freshness_ref_s is not None:
            return max(0.0, now_s - sample.freshness_ref_s)
        return self.source_age(sample, now_s)

    def advance_freshness_clock(self, delta_s: float):
        """Shift stored freshness references back by a host suspend delta."""
        if not (math.isfinite(delta_s) and delta_s > 0.0):
            return
        if self._previous_imu is not None and self._previous_imu.freshness_ref_s is not None:
            self._previous_imu = replace(
                self._previous_imu,
                freshness_ref_s=self._previous_imu.freshness_ref_s - delta_s,
            )
        if self._checked is not None and self._checked.freshness_ref_s is not None:
            self._checked = replace(
                self._checked,
                freshness_ref_s=self._checked.freshness_ref_s - delta_s,
            )
        if self._pending:
            self._pending = deque(
                replace(item, freshness_ref_s=item.freshness_ref_s - delta_s)
                if item.freshness_ref_s is not None
                else item
                for item in self._pending
            )
        if self._result.magnetic_freshness_ref_s is not None:
            self._result = replace(
                self._result,
                magnetic_freshness_ref_s=self._result.magnetic_freshness_ref_s - delta_s,
            )

    def _stamp_freshness_batch(self, intervals, observations):
        # Only stamp samples whose freshness_ref_s was not already assigned by the adapter.
        # Host-derived synthetic timestamps (e.g. native magnetic) pass freshness_ref_s
        # explicitly and must not feed back into the short-window estimator.
        pending = []
        for idx, sample in enumerate(intervals):
            if sample.freshness_ref_s is None:
                pending.append((sample.received_at, 0, idx, "gyro", sample))
        for idx, sample in enumerate(observations):
            if sample.freshness_ref_s is None:
                pending.append((sample.received_at, 1, idx, "mag", sample))
        if not pending:
            return intervals, observations
        stamped_intervals = list(intervals)
        stamped_observations = list(observations)
        pending.sort(key=lambda item: (item[0], item[1], item[2]))
        for _, kind, idx, stream, sample in pending:
            ref_s = self._freshness_clock.observe(
                epoch=sample.epoch,
                source_s=sample.ts_ms / 1000,
                received_at=sample.received_at,
                stream=stream,
            )
            if ref_s is None:
                continue
            updated = replace(sample, freshness_ref_s=ref_s)
            if kind == 0:
                stamped_intervals[idx] = updated
            else:
                stamped_observations[idx] = updated
        return stamped_intervals, stamped_observations

    def source_time(self, monotonic_s):
        return None if self._offset is None else monotonic_s - self._offset

    def _heading(self, orientation):
        forward = orientation @ self._forward
        if np.linalg.norm(forward[:2]) < self.G_MIN_HORIZONTAL:
            return math.nan
        # Navigation coordinates are north/west/up: compass yaw is clockwise.
        return -math.degrees(math.atan2(forward[1], forward[0]))

    def _gravity_heading(self, vector, acceleration):
        # Project the mounted bike's forward axis onto the measured horizontal plane.
        if acceleration is None:
            return math.nan
        magnitude = np.linalg.norm(acceleration)
        if not 0.9 <= magnitude <= 1.1:
            return math.nan
        up = np.asarray(acceleration) / magnitude
        forward = self._forward - (self._forward @ up) * up
        if np.linalg.norm(forward) < self.G_MIN_HORIZONTAL:
            return math.nan
        left = np.cross(up, forward)
        return math.degrees(math.atan2(left @ vector, forward @ vector)) % 360

    def _advance(self, orientation, velocity, duration):
        steps = max(
            1,
            math.ceil(
                float(np.linalg.norm(velocity)) * duration / self.G_ROTATION_STEP_RAD
            ),
        )
        step = _rotation(velocity * (duration / steps))
        heading = self._heading(orientation)
        total = 0.0
        for _ in range(steps):
            orientation = orientation @ step
            current = self._heading(orientation)
            if not math.isfinite(current) or not math.isfinite(heading):
                return orientation, math.nan
            total += get_angle_difference(current, heading)
            heading = current
        return orientation, total

    def _seed(self, interval, velocity):
        if (
            interval.acceleration is None
            or not np.isfinite(velocity).all()
            or np.linalg.norm(velocity) > self.G_SEED_RATE_RAD_S
        ):
            return False
        acceleration = np.asarray(interval.acceleration)
        magnitude = float(np.linalg.norm(acceleration))
        if not 0.9 <= magnitude <= 1.1:
            return False
        up = acceleration / magnitude
        forward = self._forward - (self._forward @ up) * up
        if np.linalg.norm(forward) < self.G_MIN_HORIZONTAL:
            return False
        forward /= np.linalg.norm(forward)
        self._orientation = np.vstack([forward, np.cross(up, forward), up])
        self._yaw = 0.0
        end = interval.ts_ms / 1000
        self._last_gravity = up
        self._segment += 1
        host_end_s = None if self._offset is None else end + self._offset
        self._spans.append(
            _Span(
                end,
                end,
                self._orientation.copy(),
                np.zeros(3),
                0.0,
                self._segment,
                interval.acceleration,
                host_end_s,
                host_end_s,
            )
        )
        self._prune_spans(end)
        return True

    def _prune_spans(self, end):
        # Keep the bank window even if a transport reports at the 50 Hz sample rate.
        cutoff = end - self.G_BANK_WINDOW_S - self.G_MAX_AGE_S
        while len(self._spans) > self.G_HISTORY and self._spans[0].end_s < cutoff:
            self._spans.popleft()

    def _correct_gravity(self, acceleration, velocity, duration, observed_at):
        previous, self._last_gravity = self._last_gravity, None
        if acceleration is None:
            return
        gravity = np.array(acceleration, dtype=float)
        magnitude = float(np.linalg.norm(gravity))
        if not 0.90 <= magnitude <= 1.10:
            return
        gravity /= magnitude
        speed_observation = self._speed_at(observed_at)
        # Screen lateral acceleration using the measured direction, so a drifted
        # attitude cannot decide whether its own gravity observation is safe.
        turn_rate = abs(float(velocity @ gravity))
        if speed_observation is None:
            if turn_rate > self.G_GRAVITY_MAX_TURN_WITHOUT_SPEED_RAD_S:
                return
        elif (
            turn_rate > self.G_GRAVITY_MAX_TURN_RAD_S
            or speed_observation.value * turn_rate > self.G_GRAVITY_MAX_LATERAL_MPS2
        ):
            return

        self._last_gravity = gravity
        up = self._orientation[2]
        alignment = float(gravity @ up)
        axis = np.cross(gravity, up)
        sine = float(np.linalg.norm(axis))
        error = math.atan2(sine, alignment)
        self._gravity_residual = math.degrees(error)
        if previous is None or gravity @ previous < self.G_GRAVITY_STABILITY_DOT:
            return
        if sine < 1e-10:
            if alignment >= 0:
                return
            # At opposite up vectors, turn about the horizontal forward axis.
            axis = self._forward - (self._forward @ up) * up
            sine = float(np.linalg.norm(axis))
        correction = min(
            error * -math.expm1(-duration / self.G_GRAVITY_TIME_CONSTANT_S),
            self.G_GRAVITY_MAX_CORRECTION_RAD_S * duration,
        )
        before = self._heading(self._orientation)
        corrected = self._orientation @ _rotation(axis * (correction / sine))
        after = self._heading(corrected)
        if math.isfinite(after):
            # Rotate the horizontal reference back to the previous compass yaw.
            yaw = math.radians(get_angle_difference(after, before))
            self._orientation = _rotation(np.array([0.0, 0.0, yaw])) @ corrected
            self._gravity_correction = math.degrees(correction)

    @classmethod
    def speed_stop_end_evidence(
        cls, now_s, gps_mode, gps: SpeedSample[float] | None,
        wheel: SpeedSample[datetime] | None,
    ):
        if wheel is not None and wheel.value > 0:
            return "wheel"
        return "gps" if (
            gps is not None and gps.is_fresh(now_s, cls.G_SPEED_MAX_AGE_S)
            and gps_mode is not None and gps_mode >= 3
            and gps.value >= cls.G_BIAS_STOP_SPEED_MPS
        ) else None

    def _stillness_statistics(self, samples):
        durations, rates, accelerations, _, _ = zip(*samples, strict=True)
        accelerations = np.asarray(accelerations)
        ends = np.cumsum(durations)
        starts = ends - durations
        edge = self.G_BIAS_GRAVITY_EDGE_US
        first = np.clip(edge - starts, 0, durations) @ accelerations
        last = np.clip(ends - (ends[-1] - edge), 0, durations) @ accelerations
        angle = math.degrees(math.atan2(math.hypot(*np.cross(first, last)), first @ last))
        return np.std(rates, axis=0), np.std(accelerations, axis=0), angle

    def is_stationary(self, now_s, max_age_s):
        stop = self._stillness
        return (
            stop is not None
            and stop.candidate_end_s is not None
            and 0 <= now_s - stop.last_at <= max_age_s
        )

    def _finish_bias(self, stop, observed_at):
        samples, duration = stop.candidate, stop.candidate_us
        stop.candidate, stop.candidate_us = [], 0
        if duration < self.G_BIAS_WINDOW_US:
            return
        temperature = stop.temperature_c
        if self._bias_at is None:
            reason = "first"
        elif (
            temperature is not None
            and self._bias_temperature_c is not None
            and abs(temperature - self._bias_temperature_c) >= self.G_BIAS_TEMPERATURE_STEP_C
        ):
            reason = "temperature"
        elif observed_at - self._bias_at >= self.G_BIAS_MAX_AGE_S:
            reason = "time"
        else:
            stop.skipped_reason = "thresholds_not_met"
            return

        durations, rates, _, _, _ = zip(*samples, strict=True)
        self._bias = np.average(rates, axis=0, weights=durations)
        self.set_bias_gate(observed_at, temperature)
        stop.updated = True
        if self.on_gyro_bias is not None:
            rate_sd, acceleration_sd, gravity_change = self._stillness_statistics(samples)
            self.on_gyro_bias(
                observed_at, self._bias, duration / 1_000_000, rate_sd, acceleration_sd,
                gravity_change_deg=gravity_change, window_end_s=stop.candidate_end_s,
                temperature=temperature, reason=reason,
            )

    def finish_stop(self, observed_at, reason, *, apply_candidate=True):
        stop = self._stillness
        if stop is None:
            return
        self._stillness = None
        if apply_candidate:
            self._finish_bias(stop, observed_at)
        elif stop.candidate_us >= self.G_BIAS_WINDOW_US:
            stop.skipped_reason = reason
        if self.imu_db is not None and self.imu_db.active:
            rate_sd, acceleration_sd, gravity_change = stop.minima
            self.imu_db.event(
                "gyro_stillness", start_s=stop.start_s, end_s=stop.last_at,
                closed_at_s=observed_at, end_reason=reason,
                classification=stop.classification, min_angular_velocity_sd_rad_s=rate_sd,
                min_acceleration_sd_g=acceleration_sd, min_gravity_change_deg=gravity_change,
                complete_s=stop.complete_us / 1_000_000, updated=stop.updated,
                skip_reason=None if stop.updated else stop.skipped_reason or stop.classification,
            )

    def _break_stillness_run(self, stop, observed_at):
        self._finish_bias(stop, observed_at)
        stop.candidate_end_s = None
        stop.window.clear()
        stop.window_us = 0

    def _update_bias(
        self, acceleration, measured, velocity, duration_us, stationary,
        observed_at, now_s, temperature_c,
    ):
        if not stationary:
            return
        if self._stillness is None:
            self._stillness = _StillnessStop(observed_at - duration_us / 1_000_000, observed_at)
        stop = self._stillness
        stop.last_at = observed_at
        if acceleration is None:
            self._break_stillness_run(stop, now_s)
            return

        sample = (
            duration_us, measured, acceleration,
            math.hypot(*velocity) <= self.G_BIAS_RATE_RAD_S,
            self.G_BIAS_ACCELERATION_MIN_G
            <= math.hypot(*acceleration)
            <= self.G_BIAS_ACCELERATION_MAX_G,
        )
        window = stop.window
        window.append(sample)
        stop.window_us += duration_us
        while stop.window_us - window[0][0] >= self.G_BIAS_WINDOW_US:
            stop.window_us -= window.popleft()[0]
        if stop.window_us < self.G_BIAS_WINDOW_US or len(window) < self.G_BIAS_MIN_INTERVALS:
            if stop.candidate_end_s is not None:
                self._break_stillness_run(stop, now_s)
                window.append(sample)
                stop.window_us = duration_us
            return

        # Clip only the covered time. SD still describes the individual interval means.
        window_samples = list(window)
        first_us, *first_values = window_samples[0]
        window_samples[0] = (first_us - (stop.window_us - self.G_BIAS_WINDOW_US), *first_values)
        rate_sd, acceleration_sd, gravity_change = self._stillness_statistics(window_samples)
        metrics = (float(rate_sd.max()), float(acceleration_sd.max()), gravity_change)
        stop.minima = tuple(
            value if previous is None else min(value, previous)
            for previous, value in zip(stop.minima, metrics, strict=True)
        )
        if metrics[0] > self.G_BIAS_RATE_SD_RAD_S or not all(
            item[3] for item in window_samples
        ):
            classification = "sway"
        elif (
            metrics[1] > self.G_BIAS_ACCELERATION_SD_G
            or gravity_change > self.G_BIAS_GRAVITY_CHANGE_DEG
            or not all(item[4] for item in window_samples)
        ):
            classification = "vibration"
        else:
            classification = "complete"

        if classification != "complete":
            if stop.classification == "short" or (
                stop.classification == "sway" and classification == "vibration"
            ):
                stop.classification = classification
            if stop.candidate_end_s is not None:
                self._break_stillness_run(stop, now_s)
                window.append(sample)
                stop.window_us = duration_us
            return

        stop.classification = "complete"
        accepted_us = duration_us
        if stop.candidate_end_s is None:
            stop.candidate = window_samples
            stop.candidate_us = self.G_BIAS_WINDOW_US
            stop.complete_us += self.G_BIAS_WINDOW_US
        else:
            accepted_us = min(duration_us, self.G_BIAS_MAX_AVERAGE_US - stop.candidate_us)
            stop.candidate.append((accepted_us, *sample[1:]))
            stop.candidate_us += accepted_us
            stop.complete_us += duration_us

        stop.candidate_end_s = observed_at
        stop.temperature_c = temperature_c
        if stop.candidate_us == self.G_BIAS_MAX_AVERAGE_US:
            excess_us = duration_us - accepted_us
            stop.candidate_end_s -= excess_us / 1_000_000
            self._finish_bias(stop, now_s)
            if excess_us:
                stop.candidate = [(excess_us, *sample[1:])]
                stop.candidate_us = excess_us

    def _add_interval(self, interval, now_s, stationary, bias_on_chip, temperature_c):
        end = interval.ts_ms / 1000
        duration = interval.dt_us / 1_000_000
        measured = np.asarray(interval.angular_velocity)
        velocity = measured - self._bias
        previous = self._previous_imu
        if (
            previous is not None
            and interval.seq == previous.seq
            and interval.ts_ms == previous.ts_ms
        ):
            return
        self._gravity_correction = self._gravity_residual = math.nan
        continuous = (
            interval.continuous
            and previous is not None
            and interval.epoch == previous.epoch
            and (interval.seq - previous.seq) % 2**32 == 1
            and interval.ts_ms > previous.ts_ms
            and 0 < duration
            and abs(end - duration - previous.ts_ms / 1000) <= self.G_BOUNDARY_ERROR_S
            and duration <= self.G_MAX_INTERVAL_S
            and np.isfinite(velocity).all()
        )
        self._previous_imu = interval
        age = self.sample_age(interval, now_s)
        evidence = None
        if not continuous:
            if self.imu_db is not None and self.imu_db.active and self._orientation is not None:
                self.imu_db.event("gyro_gap", epoch=interval.epoch, seq=interval.seq)
            self._orientation = None
            self.finish_stop(now_s, "gap")
            evidence = "gap"
        if np.linalg.norm(velocity) * duration > self.G_MAX_INTERVAL_ROTATION_RAD:
            self._orientation = None
            self.finish_stop(now_s, "rate")
            return evidence or "rate"
        if self._orientation is None:
            # Start an attitude from a current sample, but integrate an existing
            # attitude through a verified backlog on the sensor clock.
            if age <= self.G_MAX_AGE_S:
                self._seed(interval, measured - self._bias)
            return evidence
        start_orientation = self._orientation.copy()
        self._orientation, delta = self._advance(start_orientation, velocity, duration)
        if not math.isfinite(delta):
            self._orientation = None
            self.finish_stop(now_s, "attitude")
            return
        host_end_s = None if self._offset is None else end + self._offset
        if host_end_s is None:
            host_start_s = None
        elif (
            self._spans
            and self._spans[-1].segment == self._segment
            and self._spans[-1].host_end_s is not None
        ):
            # Chain host boundaries to the previous span so a suspend jump cannot overlap it.
            host_start_s = min(self._spans[-1].host_end_s, host_end_s)
        else:
            host_start_s = host_end_s - duration
        self._spans.append(
            _Span(
                end - duration,
                end,
                start_orientation,
                velocity,
                self._yaw,
                self._segment,
                interval.acceleration,
                host_start_s,
                host_end_s,
            )
        )
        self._prune_spans(end)
        self._yaw += delta
        speed_at_s = (
            interval.observed_at_s
            if interval.observed_at_s is not None
            else (end + self._offset if self._offset is not None else now_s - age)
        )
        self._correct_gravity(interval.acceleration, velocity, duration, speed_at_s)
        if not bias_on_chip:
            return self._update_bias(
                interval.acceleration,
                measured,
                velocity,
                interval.dt_us,
                stationary and age <= self.G_MAX_AGE_S,
                now_s - age,
                now_s,
                temperature_c,
            )

    def _at(self, timestamp, *, include_acceleration=False):
        for span in reversed(self._spans):
            if span.start_s - self.G_BOUNDARY_ERROR_S <= timestamp <= span.end_s + 1e-9:
                duration = min(
                    max(timestamp - span.start_s, 0.0), span.end_s - span.start_s
                )
                _, delta = self._advance(
                    span.orientation, span.velocity, duration
                )
                if math.isfinite(delta):
                    current = (span.yaw_deg + delta, span.segment)
                    return (*current, span.acceleration) if include_acceleration else current
        return None

    def _at_host(self, host_s):
        for span in reversed(self._spans):
            if span.host_start_s is None or span.host_end_s is None:
                continue
            if span.host_start_s - self.G_BOUNDARY_ERROR_S <= host_s <= span.host_end_s + 1e-9:
                host_span = span.host_end_s - span.host_start_s
                source_span = span.end_s - span.start_s
                if host_span > 0 and source_span > 0:
                    frac = min(max((host_s - span.host_start_s) / host_span, 0.0), 1.0)
                    duration = frac * source_span
                else:
                    duration = 0.0
                _, delta = self._advance(
                    span.orientation, span.velocity, duration
                )
                if math.isfinite(delta):
                    return (span.yaw_deg + delta, span.segment)
        return None

    def yaw_at_age(self, age_s, *, now_s):
        return self._at_host(now_s - age_s) if self._offset is not None and 0 <= age_s else None

    def _speed_at(self, observed_at):
        for sample in reversed(self._speeds):
            age = observed_at - sample.observed_at
            if age < -1e-9:
                continue
            return sample if age <= self.G_SPEED_MAX_AGE_S else None
        return None

    def _bank_angle(self, current, sample):
        end = sample.ts_ms / 1000
        start = end - self.G_BANK_WINDOW_S
        previous = self._at(start)
        if previous is None or previous[1] != current[1]:
            return None
        speed_at_s = (
            sample.observed_at_s
            if sample.observed_at_s is not None
            else end + self._offset
        )
        speed_observation = self._speed_at(speed_at_s)
        if speed_observation is None:
            return 0.0
        speed_at, speed = speed_observation.observed_at, speed_observation.value
        rate = math.radians(current[0] - previous[0]) / self.G_BANK_WINDOW_S
        angle = math.atan(speed * rate / GRAVITY_MPS2)
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.put(
                "bank", sample.epoch, sample.seq, sample.ts_ms,
                start, end, rate, speed, speed_at, angle,
            )
        return angle

    def turn_rate(self, start_age_s, end_age_s, *, now_s):
        """Return yaw excursion per second over fully covered gyro history."""
        if (
            self._offset is None
            or not 0 <= end_age_s < start_age_s
            or self._previous_imu is None
            or self.sample_age(self._previous_imu, now_s) > self.G_MAX_AGE_S
        ):
            return math.nan
        start_host = now_s - start_age_s
        end_host = now_s - end_age_s
        first, last = self._at_host(start_host), self._at_host(end_host)
        if first is None or last is None or first[1] != last[1]:
            return math.nan
        headings = [first[0], last[0]]
        for span in self._spans:
            if (
                span.segment == first[1]
                and span.host_start_s is not None
                and start_host < span.host_start_s < end_host
            ):
                headings.append(span.yaw_deg)
        return (max(headings) - min(headings)) / (end_host - start_host)

    def _gyro_checkpoint(self):
        previous = self._previous_imu
        stop = self._stillness
        return {
            "segment": self._segment, "yaw": self._yaw,
            "orientation": self._orientation, "bias": self._bias,
            "previous": (
                (previous.epoch, previous.seq, previous.ts_ms, previous.received_at)
                if previous is not None else None
            ),
            "last_gravity": self._last_gravity,
            "stillness": (
                vars(stop) | {"window": list(stop.window), "candidate": stop.candidate.copy()}
                if stop is not None else None
            ),
            "bias_at": self._bias_at,
            "bias_temperature_c": self._bias_temperature_c,
            "previously_stationary": self._previously_stationary,
            "speeds": [(sample.observed_at, sample.value) for sample in self._speeds],
        }

    def integrate_intervals(
        self, intervals, now_s, stationary, speed_observation, mounting, *, bias_on_chip=False,
        stop_end_evidence=None, temperature_c=None,
    ):
        evidence = stop_end_evidence or ("reset" if self._reset_pending else None)
        self._reset_pending = False
        if stop_end_evidence is not None or not stationary or bias_on_chip:
            self.finish_stop(
                now_s, stop_end_evidence or ("bias_on_chip" if bias_on_chip else "motion"),
                apply_candidate=not bias_on_chip,
            )
        elif self._previous_imu is not None and self.sample_age(self._previous_imu, now_s) > self.G_MAX_AGE_S:
            self.finish_stop(now_s, "stale")
        if bias_on_chip:
            self._bias = np.zeros(3)
            self._bias_at = self._bias_temperature_c = None
            evidence = "bias_on_chip"
        if stop_end_evidence is not None or bias_on_chip:
            stationary = False
        self._forward = mounting_rotation(*mounting)[0]
        if speed_observation is not None and (
            not self._speeds
            or speed_observation.observed_at > self._speeds[-1].observed_at + 0.001
        ):
            self._speeds.append(speed_observation)
        for interval in intervals:
            interval_evidence = self._add_interval(
                interval, now_s, stationary and self._previously_stationary,
                bias_on_chip, temperature_c,
            )
            evidence = evidence or interval_evidence
        self._previously_stationary = stationary
        return evidence

    def update(
        self,
        *,
        intervals,
        observations: list[TimedMagneticSample],
        now_s,
        fixed_pitch,
        fixed_roll,
        calibration_epoch,
        magnetic_heading=None,
        stationary=False,
        speed_observation: SpeedSample[float] | None = None,
        bias_on_chip=False,
        stationary_inputs=None,
        stop_end_evidence=None,
        temperature: TemperatureSample | None = None,
    ):
        magnetic_updates = []
        for sample in intervals:
            self.observe_clock(sample, host_time_s=sample.observed_at_s)
        for sample in observations:
            self.observe_clock(sample)
        intervals, observations = self._stamp_freshness_batch(intervals, observations)
        mounting = (fixed_pitch, fixed_roll)
        if calibration_epoch != self._calibration_epoch or mounting != self._mounting:
            if self._calibration_epoch is not None or self._mounting is not None:
                self.reset(physical=True)
            self._calibration_epoch = calibration_epoch
            self._mounting = mounting
        pitch, roll = mounting
        if not all(map(math.isfinite, mounting)):
            return HeadingMotionResult("MOUNTING_UNVERIFIED")
        db = self.imu_db
        debug = db is not None and db.active
        checkpoint = None
        if debug and self._debug_checkpoint_session != db.session:
            checkpoint = self._gyro_checkpoint()
        temperature_c = temperature.value if temperature is not None else None
        evidence = self.integrate_intervals(
            intervals, now_s, stationary, speed_observation, mounting,
            bias_on_chip=bias_on_chip, stop_end_evidence=stop_end_evidence,
            temperature_c=temperature_c,
        )
        if debug:
            gyro_ids = [
                item.debug_id[1] for item in intervals
                if item.debug_id is not None and item.debug_id[0] == db.session
                and item.debug_id[1] is not None
            ]
            gyro_fresh = (
                self._orientation is not None
                and self._previous_imu is not None
                and self.sample_age(self._previous_imu, now_s) <= self.G_MAX_AGE_S
            )
            row_id = db.put(
                "yaw_update", now_s, self._offset, self._epoch, stationary, bias_on_chip,
                speed_observation.observed_at if speed_observation is not None else None,
                speed_observation.value if speed_observation is not None else None,
                gyro_ids[0] if gyro_ids else None,
                gyro_ids[-1] if gyro_ids else None,
                self._segment if self._orientation is not None else None,
                self._yaw if gyro_fresh else None, pitch, roll, checkpoint,
                *(stationary_inputs if stationary_inputs is not None else (None,) * 6),
                evidence, temperature_c,
            )
            self._debug_checkpoint_session = db.session if row_id is not None else None
        for sample in observations:
            if self._last_mag_seq == (sample.epoch, sample.seq):
                continue
            self._last_mag_seq = (sample.epoch, sample.seq)
            self._pending.append(sample)
            if len(self._pending) > self.G_HISTORY:
                self._pending.clear()
                self._previous_mag = None
                self._result = HeadingMotionResult("UNVERIFIED")
        # An invalid current speed must not reuse a previously valid speed.
        riding = (
            speed_observation is not None
            and speed_observation.is_fresh(now_s, self.G_SPEED_MAX_AGE_S)
            and speed_observation.value >= self.G_MAGNETIC_MIN_SPEED_MPS
        )
        while self._pending:
            sample = self._pending[0]
            timestamp = sample.ts_ms / 1000
            stale = self.sample_age(sample, now_s) > self.G_MAX_AGE_S
            latest = self._previous_imu
            if not stale and (latest is None or timestamp > latest.ts_ms / 1000):
                break
            self._pending.popleft()
            current = None if stale else self._at(timestamp, include_acceleration=True)
            field = tilt = math.nan
            heading = gravity_heading = math.nan
            magnetic_riding = False
            if magnetic_heading is not None and current is not None:
                speed_at_s = (
                    sample.observed_at_s
                    if sample.observed_at_s is not None
                    else timestamp + self._offset
                )
                speed = self._speed_at(speed_at_s) if riding else None
                magnetic_riding = (
                    speed is not None and speed.value >= self.G_MAGNETIC_MIN_SPEED_MPS
                )
                bank = self._bank_angle(current, sample)
                if bank is not None:
                    heading, field, tilt = magnetic_heading(sample.value, bank)
                    if not magnetic_riding:
                        gravity_heading = self._gravity_heading(
                            sample.value, current[2]
                        )
            previous = self._previous_mag
            continuous = (
                current is not None
                and previous is not None
                and sample.epoch == previous[0].epoch
                and (sample.seq - previous[0].seq) % 2**32 == 1
                and previous[1] is not None
                and current[1] == previous[1][1]
            )
            delta = current[0] - previous[1][0] if continuous else math.nan
            self._previous_mag = (sample, current)
            self._checked = sample
            self._result = HeadingMotionResult(
                "SYNCED" if current is not None else "UNVERIFIED",
                checked_epoch=sample.epoch,
                checked_seq=sample.seq,
                checked_ts_ms=sample.ts_ms,
                delta_heading_deg=delta,
                delta_time_s=(
                    timestamp - previous[0].ts_ms / 1000 if continuous else math.nan
                ),
                magnetic_yaw_deg=current[0] if current is not None else math.nan,
                magnetic_segment=current[1] if current is not None else None,
                magnetic_phase_deg=heading if current is not None else math.nan,
                magnetic_field_ut=field,
                tilt_correction_deg=tilt,
                magnetic_observed_at=(
                    sample.observed_at if magnetic_heading is not None else None
                ),
                magnetic_riding=magnetic_riding,
                magnetic_gravity_phase_deg=gravity_heading,
                # Keep aligned observed_at_s (Item 7) for cross-sensor interpolation (F1)
                # and pass short-window freshness_ref_s separately for expiry checks.
                magnetic_observed_at_s=(
                    (
                        sample.observed_at_s
                        if sample.observed_at_s is not None
                        else sample.received_at
                    )
                    if magnetic_heading is not None
                    else None
                ),
                magnetic_freshness_ref_s=(
                    (
                        sample.freshness_ref_s
                        if sample.freshness_ref_s is not None
                        else (
                            sample.observed_at_s
                            if sample.observed_at_s is not None
                            else sample.received_at
                        )
                    )
                    if magnetic_heading is not None
                    else None
                ),
            )
            magnetic_updates.append(self._result)
        gyro_age = (
            self.sample_age(self._previous_imu, now_s)
            if self._orientation is not None and self._previous_imu is not None
            else math.inf
        )
        gyro_fresh = gyro_age <= self.G_MAX_AGE_S
        pitch_rad, roll_rad = (
            pitch_roll(self._orientation[2]) if gyro_fresh else (math.nan, math.nan)
        )
        evidence = dict(
            pitch_rad=pitch_rad,
            roll_rad=roll_rad,
            gyro_yaw_deg=self._yaw if gyro_fresh else math.nan,
            gyro_segment=self._segment if self._orientation is not None else None,
            gyro_time_s=self._previous_imu.ts_ms / 1000 if gyro_fresh else None,
            gyro_age_s=gyro_age,
            magnetic_updates=tuple(magnetic_updates),
            gravity_correction_deg=self._gravity_correction if gyro_fresh else math.nan,
            gravity_residual_deg=self._gravity_residual if gyro_fresh else math.nan,
            gyro_bias_rad_s=tuple(self._bias),
            checked_age_s=(
                self.sample_age(self._checked, now_s)
                if self._checked is not None
                else math.inf
            ),
        )
        if self._pending:
            return replace(
                self._result,
                state="WAITING_FOR_GYRO",
                pending_observations=len(self._pending),
                **evidence,
            )
        if self._checked is not None and (
            self.sample_age(self._checked, now_s) > self.G_MAX_AGE_S
            or (
                self._previous_imu is not None
                and self.sample_age(self._previous_imu, now_s) > self.G_MAX_AGE_S
            )
        ):
            self._previous_mag = None
            self._result = HeadingMotionResult(
                "STALE",
                checked_epoch=self._checked.epoch,
                checked_seq=self._checked.seq,
                checked_ts_ms=self._checked.ts_ms,
            )
        return replace(self._result, **evidence)
