"""Magnetic Fourier correction learned from delayed, motion-qualified GPS."""

import math
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime

import numpy as np

from .gps_position_quality import GPSPositionQuality, GPSPositionQualityReason
from modules.utils import is_finite_number
from modules.utils.geo import get_angle_difference


def _features(heading):
    phi = math.radians(heading)
    return np.array([1.0, math.sin(phi), math.cos(phi)])


class _FourierModel:
    G_FORGETTING_FACTOR = 0.999
    G_RIDGE_CONSTANT = 5.0
    G_RIDGE_HARMONIC = 20.0

    def __init__(self, size):
        self.size = size
        self.S = np.zeros((size, size))
        self.b = np.zeros(size)
        self.ridge = np.diag(
            [self.G_RIDGE_CONSTANT] + [self.G_RIDGE_HARMONIC] * (size - 1)
        )
        self.theta = np.zeros(size)

    def predict(self, heading):
        return self.predict_features(_features(heading))

    def predict_features(self, features):
        return float(features[: self.size] @ self.theta)

    def update(self, heading, target):
        self.update_features(_features(heading), target)

    def update_features(self, features, target):
        x = features[: self.size]
        self.S = self.G_FORGETTING_FACTOR * self.S + np.outer(x, x)
        self.b = self.G_FORGETTING_FACTOR * self.b + x * target
        self.theta = np.linalg.solve(self.S + self.ridge, self.b)


@dataclass(frozen=True)
class MagneticHeadingTeacher:
    timestamp: float
    raw_error_deg: float
    f1_error_deg: float
    model_ready: bool


@dataclass(frozen=True)
class MagneticHeadingCorrectionResult:
    heading_magnetic_deg: float
    heading_magnetic_model_used: str
    heading_magnetic_model_samples: int
    heading_magnetic_current_bin_samples: int
    teachers: tuple[MagneticHeadingTeacher, ...] = ()
    reference_valid: bool = False


@dataclass(frozen=True)
class _Observation:
    timestamp: float
    gps: float
    magnetic: float
    declination: float
    gps_fix_ids: tuple = ()

    @property
    def heading(self):
        return (self.magnetic - self.declination) % 360.0


class MagneticHeadingCorrection:
    G_STATE_KEY = "magnetic_heading_correction"
    G_STATE_VERSION = 6
    G_MIN_SPEED = 5.0
    G_WHEEL_SPEED_ERROR_MPS = 1.0
    G_WHEEL_SPEED_ERROR_FRACTION = 0.15
    G_WINDOW_HALF_S = 2.0
    G_GPS_ONLY_WINDOW_HALF_S = 3.0
    G_ENDPOINT_TOLERANCE_S = 0.25
    G_MAX_GAP_S = 1.5
    G_MIN_TEACHER_INTERVAL_S = 0.9
    G_MAX_MAG_AGE_S = 3.0
    G_MAX_TURN_DEG_S = 1.5
    G_TARGET_GATE_DEG = 60.0
    G_RESIDUAL_GATE_DEG = 30.0
    G_F1_MIN_BIN_SAMPLES = 5
    G_RESIDUAL_MIN_BIN_SAMPLES = 30
    G_READY_SAMPLES = 60
    G_CONFIRM_SAMPLES = 30
    G_READY_GAIN_DEG = 0.5
    G_REJECTION_WINDOW = 60
    G_REJECTION_FRACTION = 0.5
    G_RECONFIRM_MEDIAN_DEG = 10.0
    G_RECONFIRM_P95_DEG = 20.0
    # Retain a full GPS-only window even when its right bracket arrives late.
    G_HISTORY_LENGTH_S = (
        2 * G_GPS_ONLY_WINDOW_HALF_S + G_MAX_GAP_S + G_ENDPOINT_TOLERANCE_S
    )
    G_DEBUG_INTERVAL_S = 30.0

    def __init__(self):
        self.calibration_epoch = 0
        self.generation = 0
        self.revision = 0
        self.reset("initialize")

    imu_db = None

    def _log_model(self, event, **details):
        if self.imu_db is not None:
            self.imu_db.event(
                event, generation=self.generation, epoch=self.calibration_epoch,
                samples=self.samples, **details,
            )

    def record_model_state(self):
        self._log_model(
            "mag_model_state", bins=self.bin_samples.tolist(),
            f1=self.f1.theta.tolist(), ready=self.ready,
        )

    def reset(self, reason, *, calibration=False):
        self.generation += 1
        self._teacher_evidence = []
        if calibration:
            self.calibration_epoch += 1
        self.f1 = _FourierModel(3)
        self.samples = 0
        self.bin_samples = np.zeros(8, dtype=np.int64)
        self.ready = False
        self._restoring = self._quarantined = False
        self._history = deque()
        self._pending = deque()
        self._references = deque(maxlen=32)
        self._used_gps_fixes = deque(maxlen=64)
        self._gps_connection = None
        self._unpaired = deque(maxlen=16)
        self._errors = deque(maxlen=self.G_CONFIRM_SAMPLES)
        self._confirmation = deque(maxlen=self.G_CONFIRM_SAMPLES)
        self._rejections = deque(maxlen=self.G_REJECTION_WINDOW)
        self._last_magnetic_timestamp = None
        self._window_half_s = self.G_WINDOW_HALF_S
        self._last_clock = -math.inf
        self._last_debug_timestamp = -math.inf
        self._debug_counts = Counter()
        self._update_ms = deque(maxlen=30)
        self.revision += 1
        self._log_model("mag_model_reset", reason=reason)

    def snapshot(self):
        return {
            "version": self.G_STATE_VERSION,
            "calibration_epoch": self.calibration_epoch,
            "f1": {"S": self.f1.S.tolist(), "b": self.f1.b.tolist()},
            "samples": self.samples,
            "bin_samples": self.bin_samples.tolist(),
        }

    @classmethod
    def _parse_snapshot(cls, state):
        # Validate current-format statistics before restoring the model.
        version = state.get("version") if isinstance(state, dict) else None
        if type(version) is not int or version != cls.G_STATE_VERSION:
            return None
        try:
            samples, epoch = state["samples"], state["calibration_epoch"]
            # Keep integer precision at the int64 boundary and sum in Python.
            counts = np.asarray(state["bin_samples"], dtype=object)
            max_count = np.iinfo(np.int64).max
            if (
                type(samples) is not int or samples < 0
                or type(epoch) is not int or epoch < 0
                or counts.shape != (8,)
                or any(type(n) is not int or not 0 <= n <= max_count for n in counts)
                or sum(counts) != samples
            ):
                return None
            model = _FourierModel(3)
            S = np.asarray(state["f1"]["S"], dtype=float)
            b = np.asarray(state["f1"]["b"], dtype=float)
            if (
                S.shape != (model.size, model.size) or b.shape != (model.size,)
                or not np.isfinite(S).all() or not np.isfinite(b).all()
                or not np.allclose(S, S.T) or np.any(np.diag(S) < 0)
            ):
                return None
            regularized = S + model.ridge
            np.linalg.cholesky(regularized)
            model.S, model.b = S.copy(), b.copy()
            model.theta = np.linalg.solve(regularized, b)
        except (KeyError, TypeError, ValueError, OverflowError, np.linalg.LinAlgError):
            return None
        return model, samples, epoch, counts

    @classmethod
    def validate_snapshot(cls, state):
        return cls._parse_snapshot(state) is not None

    def restore(self, state):
        parsed = self._parse_snapshot(state)
        if parsed is None:
            return False
        model, samples, epoch, counts = parsed
        self.reset("restore")
        self.f1 = model
        self.samples, self.calibration_epoch = samples, epoch
        self.bin_samples = counts.astype(np.int64)
        # Partial warmup can continue learning, but never applies immediately.
        self._restoring = samples >= self.G_READY_SAMPLES
        self._log_model("mag_model_restore")
        return True

    def _clear_pending(self):
        # Confirmation spans straight windows; only reset() or a new alarm invalidates it.
        self._history.clear()
        self._pending.clear()
        self._unpaired.clear()

    def _ingest_gps_fixes(
        self, fixes, *, reference_enabled, mode, clock, eligible_since_s, speed_allowed,
        quality_allowed, wheel_available,
    ):
        if not reference_enabled or (
            not fixes and (not quality_allowed or not (is_finite_number(mode) and mode >= 3))
        ):
            self._references.clear()
            self._clear_pending()
        if reference_enabled:
            for fix in fixes:
                fix_quality_allowed = quality_allowed
                if fix.position_quality_state is not None:
                    # The selected wheel may have gone silent since this fix.
                    fix_quality_allowed = GPSPositionQuality.allows_heading_reference(
                        fix.position_quality_state,
                        wheel_available or fix.position_quality_reason in (
                            GPSPositionQualityReason.TIMING_UNCERTAIN,
                            GPSPositionQualityReason.WINDOW_WARMUP,
                            GPSPositionQualityReason.LOW_SPEED,
                        ),
                    )
                connection = fix.source, fix.connection_epoch
                fix_time = (
                    fix.app_heading_timestamp_s
                    if fix.app_heading_timestamp_s is not None else fix.received_at
                )
                dt = fix_time - self._references[-1][0] if self._references else 0.0
                if (
                    fix.queue_overflowed or connection != self._gps_connection
                    or not 0 <= dt <= self.G_MAX_GAP_S
                ):
                    self._references.clear()
                    self._clear_pending()
                self._gps_connection = connection
                if (
                    not fix_quality_allowed
                    or (speed_allowed is not None and not speed_allowed(fix))
                    or (eligible_since_s is not None and fix.received_at < eligible_since_s)
                    or fix.position_basic_valid is False
                    or not is_finite_number(fix.app_mode) or fix.app_mode < 3
                    or not is_finite_number(fix.app_speed_mps) or fix.app_speed_mps < self.G_MIN_SPEED
                ):
                    self._references.clear()
                    self._clear_pending()
                elif fix.heading_updated and is_finite_number(fix.app_heading_deg):
                    if fix.position_quality_state is not None and fix.fix_id is not None:
                        identity = (*connection, fix.fix_id)
                        if identity in self._used_gps_fixes:
                            continue
                        self._used_gps_fixes.append(identity)
                    elif dt == 0 and any(
                        (ref_time, ref_id) == (fix_time, fix.fix_id)
                        for ref_time, _, ref_id in self._references
                    ):
                        continue
                    self._references.append((fix_time, float(fix.app_heading_deg), fix.fix_id))
        if self._references and not 0 <= clock - self._references[-1][0] <= self.G_MAX_GAP_S:
            self._references.clear()
            self._clear_pending()

    def _gps_at_with_fix_ids(self, timestamp):
        """Interpolate qualified GPS brackets and return bracketing fix IDs."""
        previous = None
        for clock, heading, fix_id in self._references:
            if abs(clock - timestamp) <= 1e-6:
                return heading, (() if fix_id is None else (fix_id,))
            if previous is not None and previous[0] < timestamp < clock:
                if clock - previous[0] > self.G_MAX_GAP_S:
                    return math.nan, ()
                fraction = (timestamp - previous[0]) / (clock - previous[0])
                interp = (
                    previous[1] + fraction * get_angle_difference(heading, previous[1])
                ) % 360
                ids = tuple(
                    fid for fid in (previous[2], fix_id) if fid is not None
                )
                return interp, ids
            previous = clock, heading, fix_id
        return math.nan, ()

    def gps_at(self, timestamp):
        """Interpolate qualified GPS brackets; never extrapolate across a gap."""
        return self._gps_at_with_fix_ids(timestamp)[0]

    def _log_candidate_decision(self, sample, decision_at_s, reason):
        if (
            sample.gps_fix_ids
            and self.imu_db is not None
            and self.imu_db.active
        ):
            self.imu_db.event(
                "mag_model_candidate",
                observed_s=sample.timestamp,
                gps_fix_ids=list(sample.gps_fix_ids),
                decision_at_s=decision_at_s,
                reason=reason,
            )

    def _pair_observations(self, clock, gyro_turn_rate):
        while self._unpaired:
            sample = self._unpaired[0]
            if clock - sample.timestamp > self.G_MAX_MAG_AGE_S:
                self._unpaired.popleft()
                self._debug_counts["pair_stale"] += 1
                continue
            if not self._references or sample.timestamp > self._references[-1][0]:
                break
            self._unpaired.popleft()
            gps, fix_ids = self._gps_at_with_fix_ids(sample.timestamp)
            self._debug_counts["pairs"] += 1
            if not math.isfinite(gps):
                self._debug_counts["pair_mismatch"] += 1
                continue
            if self._history:
                dt = sample.timestamp - self._history[-1].timestamp
                # Faster UART delivery must not multiply statistical weight.
                if dt < self.G_MIN_TEACHER_INTERVAL_S:
                    continue
                if dt > self.G_MAX_GAP_S:
                    self._history.clear()
                    self._pending.clear()
            sample = replace(sample, gps=gps, gps_fix_ids=fix_ids)
            self._history.append(sample)
            self._pending.append(sample)
            self._debug_counts["learnable"] += 1
            self._process_pending(sample.timestamp, gyro_turn_rate, clock)
            while (
                self._history
                and self._history[0].timestamp
                < sample.timestamp - self.G_HISTORY_LENGTH_S
            ):
                self._history.popleft()

    def uses_f1(self, phase_deg):
        return (
            self.ready
            and math.isfinite(phase_deg)
            and self.bin_samples[int((phase_deg % 360) // 45)]
            >= self.G_F1_MIN_BIN_SAMPLES
        )

    def correct_heading_for_motion(self, phase_deg, declination_deg=0.0):
        """Correct the physical phase with F1 or apply the magnetic declination."""
        return (
            (phase_deg - self.f1.predict(phase_deg)) % 360
            if self.uses_f1(phase_deg) else (phase_deg + declination_deg) % 360
        )

    def learning_allowed(self, *, wheel_speed, wheel_available, gps_speed):
        return is_finite_number(gps_speed) and gps_speed >= self.G_MIN_SPEED and (
            not wheel_available
            or (
                is_finite_number(wheel_speed) and wheel_speed >= self.G_MIN_SPEED
                and abs(wheel_speed - gps_speed) <= max(
                    self.G_WHEEL_SPEED_ERROR_MPS,
                    self.G_WHEEL_SPEED_ERROR_FRACTION * wheel_speed,
                )
            )
        )

    def _beats_raw(self, errors):
        if len(errors) < self.G_CONFIRM_SAMPLES:
            return False
        values = np.abs(np.asarray(errors)[:, :2])
        return (
            np.median(values[:, 1]) <= np.median(values[:, 0]) - self.G_READY_GAIN_DEG
            and np.percentile(values[:, 1], 95) <= np.percentile(values[:, 0], 95)
        )

    def _learn(self, sample, decision_at_s):
        heading = sample.heading
        heading_bin = int(heading // 45)
        features = _features(heading)
        target = get_angle_difference(heading, sample.gps)
        raw_error = get_angle_difference(sample.magnetic, sample.gps)
        e1 = get_angle_difference(target, self.f1.predict_features(features))
        self._teacher_evidence.append(
            MagneticHeadingTeacher(sample.timestamp, raw_error, e1, self.ready)
        )
        raw_bad = abs(target) >= self.G_TARGET_GATE_DEG
        residual_bad = (
            self.samples >= self.G_READY_SAMPLES
            and self.bin_samples[heading_bin] >= self.G_RESIDUAL_MIN_BIN_SAMPLES
            and abs(e1) > self.G_RESIDUAL_GATE_DEG
        )
        rejected = raw_bad or residual_bad
        self._rejections.append(rejected)
        self._errors.append((raw_error, e1))
        alarm = (
            len(self._rejections) == self.G_REJECTION_WINDOW
            and sum(self._rejections) / self.G_REJECTION_WINDOW > self.G_REJECTION_FRACTION
        )
        if raw_bad:
            reason = "target_gate"
        elif residual_bad:
            reason = "residual_gate"
        elif self._quarantined:
            reason = "quarantined"
        elif self._restoring:
            reason = "restore_confirmation"
        elif alarm:
            reason = "persistent_rejection"
        else:
            reason = "accepted"
        self._debug_counts[f"teacher_{reason}"] += 1
        self._log_candidate_decision(sample, decision_at_s, f"teacher_{reason}")
        if alarm and not self._quarantined:
            self.ready = self._restoring = False
            self._quarantined = True
            self._confirmation.clear()
            self._log_model("mag_model_invalidated")
            return
        if self._quarantined or self._restoring:
            self._confirmation.append((raw_error, e1, target))
            if len(self._confirmation) == self.G_CONFIRM_SAMPLES:
                values = np.abs(np.asarray(self._confirmation))
                consistent = (
                    np.median(values[:, 1]) <= self.G_RECONFIRM_MEDIAN_DEG
                    and np.percentile(values[:, 1], 95) <= self.G_RECONFIRM_P95_DEG
                    and np.all(values[:, 2] < self.G_TARGET_GATE_DEG)
                )
                beats_raw = consistent and self._beats_raw(self._confirmation)
                if consistent and (self._restoring or beats_raw):
                    self.ready = self.samples >= self.G_READY_SAMPLES and beats_raw
                    self._quarantined = self._restoring = False
                    self._rejections.clear()
                    self._log_model("mag_model_reconfirmed", ready=self.ready)
            return
        if rejected:
            return
        self.f1.update_features(features, target)
        self.samples += 1
        self.bin_samples[heading_bin] += 1
        self.revision += 1
        if (
            not self.ready and self.samples >= self.G_READY_SAMPLES
            and self._beats_raw(self._errors)
        ):
            self.ready = True
            self._log_model("mag_model_ready", model="F1")

    def _process_pending(self, latest_time, gyro_turn_rate, decision_at_s):
        while (
            self._pending
            and self._pending[0].timestamp + self._window_half_s <= latest_time
        ):
            sample = self._pending.popleft()
            left_target = sample.timestamp - self._window_half_s
            right_target = sample.timestamp + self._window_half_s
            history = list(self._history)
            left = min(range(len(history)), key=lambda i: abs(history[i].timestamp - left_target))
            right = min(range(len(history)), key=lambda i: abs(history[i].timestamp - right_target))
            if (
                abs(history[left].timestamp - left_target) > self.G_ENDPOINT_TOLERANCE_S
                or abs(history[right].timestamp - right_target) > self.G_ENDPOINT_TOLERANCE_S
                or history[left].timestamp >= sample.timestamp
                or history[right].timestamp <= sample.timestamp
            ):
                self._debug_counts["window_endpoint"] += 1
                self._log_candidate_decision(sample, decision_at_s, "window_endpoint")
                continue
            unwrapped = np.degrees(
                np.unwrap(np.radians([s.gps for s in history[left : right + 1]]))
            )
            # Opposite turns must not cancel into a "straight" teacher window.
            turn = float(np.ptp(unwrapped)) / (
                history[right].timestamp - history[left].timestamp
            )
            # A longer GPS-only wait must not admit a larger heading excursion.
            max_turn = (
                self.G_MAX_TURN_DEG_S * self.G_WINDOW_HALF_S / self._window_half_s
            )
            if turn > max_turn:
                self._debug_counts["window_turn"] += 1
                self._log_candidate_decision(sample, decision_at_s, "window_turn")
                continue
            gyro_turn = (
                gyro_turn_rate(history[left].timestamp, history[right].timestamp)
                if gyro_turn_rate is not None
                else math.nan
            )
            if gyro_turn_rate is not None:
                self._debug_counts[
                    "window_gyro_checked" if is_finite_number(gyro_turn)
                    else "window_gyro_unavailable"
                ] += 1
            if is_finite_number(gyro_turn) and gyro_turn > max_turn:
                self._debug_counts["window_gyro_turn"] += 1
                self._log_candidate_decision(sample, decision_at_s, "window_gyro_turn")
                continue
            self._learn(sample, decision_at_s)

    def _magnetic_observation_time(
        self, heading, timestamp, declination, now_s, *, timestamp_s=None, use_monotonic=False
    ):
        if not (is_finite_number(heading) and is_finite_number(declination)):
            return None
        if use_monotonic:
            if not is_finite_number(timestamp_s):
                return None
            observed_s = float(timestamp_s)
        else:
            if not isinstance(timestamp, datetime):
                return None
            observed_s = timestamp.timestamp()
        if 0 <= now_s - observed_s <= self.G_MAX_MAG_AGE_S:
            return observed_s
        return None

    def update(
        self,
        *,
        heading_gps_deg,
        heading_gps_timestamp,
        gps_speed,
        gps_mode,
        gps_position_quality_state,
        heading_magnetic_deg,
        heading_magnetic_timestamp,
        heading_magnetic_declination_deg,
        now,
        learning_enabled=True,
        reference_enabled=True,
        wheel_available=True,
        gyro_turn_rate=None,
        now_s=None,
        heading_gps_timestamp_s=None,
        heading_magnetic_timestamp_s=None,
        heading_gps_fix_id=None,
        gps_fixes=(),
        use_gps_fixes=False,
        reference_eligible_since_s=None,
        gps_fix_speed_allowed=None,
    ):
        update_start = time.perf_counter()
        self._teacher_evidence = []
        window_half_s = (
            self.G_WINDOW_HALF_S if wheel_available else self.G_GPS_ONLY_WINDOW_HALF_S
        )
        if window_half_s != self._window_half_s:
            # A change of independent motion evidence starts a complete new window.
            self._clear_pending()
            self._window_half_s = window_half_s
        use_gps_fixes = use_gps_fixes or bool(gps_fixes)
        use_monotonic = now_s is not None or use_gps_fixes
        if use_monotonic:
            gps_time = (
                float(heading_gps_timestamp_s)
                if is_finite_number(heading_gps_timestamp_s)
                else None
            )
            clock = float(now_s) if now_s is not None else time.monotonic()
        else:
            gps_time = (
                heading_gps_timestamp.timestamp()
                if isinstance(heading_gps_timestamp, datetime) else None
            )
            clock = now.timestamp()
        if clock < self._last_clock:
            self._references.clear()
            self._last_magnetic_timestamp = None
            self._clear_pending()
        self._last_clock = clock
        mag_time = self._magnetic_observation_time(
            heading_magnetic_deg,
            heading_magnetic_timestamp,
            heading_magnetic_declination_deg,
            clock,
            timestamp_s=heading_magnetic_timestamp_s,
            use_monotonic=use_monotonic,
        )
        mag_valid = mag_time is not None
        quality_allowed = GPSPositionQuality.allows_heading_reference(
            gps_position_quality_state, wheel_available
        )
        if use_gps_fixes:
            self._ingest_gps_fixes(
                gps_fixes, reference_enabled=reference_enabled,
                mode=gps_mode, clock=clock, eligible_since_s=reference_eligible_since_s,
                speed_allowed=gps_fix_speed_allowed, quality_allowed=quality_allowed,
                wheel_available=wheel_available,
            )
        else:
            reference_valid = (
                reference_enabled and quality_allowed
                and gps_time is not None
                and is_finite_number(heading_gps_deg)
                and is_finite_number(gps_mode) and gps_mode >= 3
                and 0 <= clock - gps_time <= self.G_MAX_GAP_S
                and is_finite_number(gps_speed) and gps_speed >= self.G_MIN_SPEED
            )
            if not reference_valid:
                self._references.clear()
            elif not self._references or gps_time != self._references[-1][0]:
                if self._references and gps_time < self._references[-1][0]:
                    self._references.clear()
                    self._clear_pending()
                self._references.append(
                    (gps_time, float(heading_gps_deg), heading_gps_fix_id)
                )
        while (
            self._references
            and self._references[0][0] < clock - self.G_HISTORY_LENGTH_S
        ):
            self._references.popleft()
        reference_valid = bool(self._references) if use_gps_fixes else reference_valid
        can_learn = learning_enabled and reference_valid
        if not can_learn or not mag_valid:
            self._clear_pending()
        if mag_valid and mag_time != self._last_magnetic_timestamp:
            if (
                self._last_magnetic_timestamp is not None
                and mag_time < self._last_magnetic_timestamp
            ):
                self._clear_pending()
            self._last_magnetic_timestamp = mag_time
            if can_learn:
                self._unpaired.append(
                    _Observation(
                        mag_time,
                        math.nan,
                        float(heading_magnetic_deg),
                        float(heading_magnetic_declination_deg),
                    )
                )
        if can_learn:
            self._pair_observations(clock, gyro_turn_rate)
        if not mag_valid:
            return MagneticHeadingCorrectionResult(
                math.nan, "NONE", self.samples, 0,
                tuple(self._teacher_evidence),
                reference_valid,
            )
        heading = (heading_magnetic_deg - heading_magnetic_declination_deg) % 360.0
        uses_f1 = self.uses_f1(heading)
        corrected = (
            self.correct_heading_for_motion(heading)
            if uses_f1 else heading_magnetic_deg
        )
        self._update_ms.append((time.perf_counter() - update_start) * 1000.0)
        if clock >= self._last_debug_timestamp + self.G_DEBUG_INTERVAL_S:
            if self.imu_db is not None and self.imu_db.active:
                self._log_model(
                    "mag_model_stats", bins=self.bin_samples.tolist(),
                    f1=self.f1.theta.tolist(),
                    update_avg_ms=float(np.mean(self._update_ms)),
                    update_p95_ms=float(np.percentile(self._update_ms, 95)),
                    counts=dict(self._debug_counts),
                )
            self._debug_counts.clear()
            self._last_debug_timestamp = clock
        return MagneticHeadingCorrectionResult(
            float(corrected), "F1" if uses_f1 else "NONE", self.samples,
            int(self.bin_samples[int(heading // 45)]),
            tuple(self._teacher_evidence),
            reference_valid,
        )
