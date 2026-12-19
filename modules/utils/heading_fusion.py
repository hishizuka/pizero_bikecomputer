"""Fuse synchronized gyro and magnetic observations with GNSS resynchronization."""

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from statistics import median

from .geo import get_angle_difference


@dataclass(frozen=True)
class HeadingFusionResult:
    heading_deg: float
    heading_source: str
    heading_selection_reason: str
    heading_magnetic_state: str


@dataclass
class _YawReference:
    offset: float
    observed_at: float
    provisional: bool = False


class HeadingFusion:
    G_MAX_MAG_AGE_S = 1.5
    G_MAGNETIC_WINDOW_S = 2.0
    G_MAGNETIC_HISTORY_S = 3.0
    G_FIELD_HISTORY_S = 30.0
    G_MAGNETIC_TIME_CONSTANT_S = 20.0
    G_MAGNETIC_STEP_DEG_S = 0.15
    G_MAX_TURN_DEG_S = 15.0
    G_MAX_TILT_DEG = 8.0
    G_FIELD_CHANGE_UT = 6.0
    G_REJECT_DEG = 20.0
    G_MAGNETIC_JUMP_DEG = 30.0
    G_RECOVER_DEG = 8.0

    def __init__(self):
        self.reset()

    def reset(self):
        self._segment = None
        self._reference = None
        self._last_magnetic_at = None
        self._checked = None
        self._window = deque()
        self._fields = deque()
        self._turn = deque()
        self._last_sample = None
        self._fault_phase = None
        self._heading_before_gap = math.nan
        self.magnetic_rejected = False
        self.magnetic_state = "UNVERIFIED"
        self.magnetic_residual = math.nan
        self.yaw_diagnostics = ("NO_REFERENCE", None)

    @property
    def has_confirmed_reference(self):
        return self._reference is not None and not self._reference.provisional

    def apply_gnss_resync(self, now, heading, shift_deg, *, now_s=None):
        observed_at = now.timestamp() if now_s is None else now_s
        self._reference = _YawReference(
            (self._reference.offset + shift_deg) % 360, observed_at,
        )
        self._window.clear()
        self._heading_before_gap = (heading.heading_deg + shift_deg) % 360
        self.yaw_diagnostics = ("FUSED", 0.0)
        return HeadingFusionResult(
            self._heading_before_gap, "FUSED", "SYNC_GNSS", self.magnetic_state,
        )

    def _field_normal(self, field):
        return (
            math.isfinite(field)
            and field > 0
            and (
                not self._fields
                or abs(field - median(value for _, value in self._fields))
                <= self.G_FIELD_CHANGE_UT
            )
        )

    def _observe(self, sample, now_s, correct_phase, *, use_monotonic=False):
        key = (sample.checked_epoch, sample.checked_seq)
        if key == self._checked:
            return False
        if use_monotonic:
            freshness_at = (
                sample.magnetic_freshness_ref_s
                if sample.magnetic_freshness_ref_s is not None
                else sample.magnetic_observed_at_s
            )
            at = (
                sample.magnetic_observed_at_s
                if sample.magnetic_observed_at_s is not None
                else freshness_at
            )
            if (
                at is None
                or freshness_at is None
                or not (math.isfinite(at) and math.isfinite(freshness_at))
            ):
                return False
        else:
            if sample.magnetic_observed_at is None:
                return False
            at = freshness_at = sample.magnetic_observed_at.timestamp()
        if (
            not 0 <= now_s - freshness_at <= self.G_MAX_MAG_AGE_S
            or sample.magnetic_segment != self._segment
        ):
            return False
        self._checked = key
        riding = sample.magnetic_riding
        reference = self._reference
        if not riding and reference is not None:
            self._window.clear()
            self._turn.clear()
            self._last_sample = None
            return False
        phase = sample.magnetic_phase_deg if riding else sample.magnetic_gravity_phase_deg
        if not (
            math.isfinite(phase)
            and math.isfinite(sample.magnetic_yaw_deg)
            and (not riding or math.isfinite(sample.tilt_correction_deg))
        ):
            return False
        previous = self._last_sample
        if previous is not None and at <= previous[0]:
            return False
        self._last_sample = (at, phase, sample.magnetic_yaw_deg, riding)
        if previous is not None and (
            at - previous[0] > self.G_MAX_MAG_AGE_S or riding != previous[3]
        ):
            self._window.clear()
            self._turn.clear()
            previous = None
        heading = correct_phase(phase)
        # Keep publishing the provisional offset while checking a fresh riding window.
        if reference is not None and reference.provisional:
            reference = None
        offset = (heading - sample.magnetic_yaw_deg) % 360
        residual = (
            get_angle_difference(offset, reference.offset)
            if reference is not None
            else get_angle_difference(heading, self._heading_before_gap)
        )
        self.magnetic_residual = residual
        if previous is not None and reference is not None:
            previous_offset = correct_phase(previous[1]) - previous[2]
            jump = abs(get_angle_difference(offset, previous_offset))
            if jump > self.G_MAGNETIC_JUMP_DEG and abs(residual) > self.G_REJECT_DEG:
                self._fault_phase = phase
                self.magnetic_rejected = True
                self._window.clear()
                self.magnetic_state = "REJECTED"
                return False
        while self._fields and at - self._fields[0][0] > self.G_FIELD_HISTORY_S:
            self._fields.popleft()
        normal_field = self._field_normal(sample.magnetic_field_ut)
        if math.isfinite(sample.magnetic_field_ut) and sample.magnetic_field_ut > 0:
            self._fields.append((at, sample.magnetic_field_ut))

        while len(self._turn) > 1 and at - self._turn[1][0] >= 1.0:
            self._turn.popleft()
        self._turn.append((at, sample.magnetic_yaw_deg))
        span = at - self._turn[0][0]
        if span >= 0.8:
            yaws = [yaw for _, yaw in self._turn]
            turning = max(yaws) - min(yaws) > self.G_MAX_TURN_DEG_S * span
        else:
            turning = (
                sample.delta_time_s > 0
                and abs(sample.delta_heading_deg)
                > self.G_MAX_TURN_DEG_S * sample.delta_time_s
            )
        if turning or (riding and abs(sample.tilt_correction_deg) > self.G_MAX_TILT_DEG):
            self._window.clear()
            self.magnetic_state = "TURN_HOLD"
            return False

        limit = self.G_REJECT_DEG
        if self.magnetic_rejected:
            # GNSS shifts the offset without restarting magnetic recovery.
            elapsed = (
                at - self._last_magnetic_at if self._last_magnetic_at is not None else 0.0
            )
            limit = min(limit, self.G_RECOVER_DEG + 0.06 * elapsed)
        still_faulty = (
            reference is None
            and self._fault_phase is not None
            and abs(get_angle_difference(phase, self._fault_phase))
            < self.G_MAGNETIC_JUMP_DEG
        )
        if (reference is not None or still_faulty) and abs(residual) > limit:
            self._window.clear()
            self.magnetic_rejected = True
            self.magnetic_state = "REJECTED"
            return False
        if not normal_field:
            self.magnetic_state = "FIELD_OUTLIER"
            return False

        self._window.append((at, phase, sample.magnetic_yaw_deg))
        while self._window and at - self._window[0][0] > self.G_MAGNETIC_HISTORY_S:
            self._window.popleft()
        while (
            len(self._window) > 1
            and at - self._window[1][0] >= self.G_MAGNETIC_WINDOW_S
        ):
            self._window.popleft()
        if len(self._window) < 3 or at - self._window[0][0] < self.G_MAGNETIC_WINDOW_S:
            self.magnetic_state = "CHECKING"
            return False
        offsets = [
            get_angle_difference(correct_phase(phase) - yaw, offset)
            for _, phase, yaw in self._window
        ]
        centre = median(offsets)
        if median(abs(value - centre) for value in offsets) > self.G_RECOVER_DEG / 2:
            self.magnetic_state = "INCONSISTENT"
            return False
        candidate = (offset + centre) % 360
        if reference is not None:
            # A stable observation can still drift. Bound the magnetic adjustment.
            dt = min(at - reference.observed_at, 1.0)
            correction = get_angle_difference(candidate, reference.offset)
            gain = -math.expm1(-dt / self.G_MAGNETIC_TIME_CONSTANT_S)
            slew = self.G_MAGNETIC_STEP_DEG_S * dt
            candidate = (
                reference.offset + max(-slew, min(slew, gain * correction))
            ) % 360
        self._reference = _YawReference(candidate, at, provisional=not riding)
        self._last_magnetic_at = at
        self.magnetic_state = "RECOVERED" if self.magnetic_rejected else "ACCEPTED"
        self.magnetic_rejected = False
        self._fault_phase = None
        return True

    def update(
        self,
        *,
        now,
        motion,
        correct_phase,
        magnetic_heading,
        magnetic_at,
        magnetic_field,
        model_ready,
        physical_ready,
        now_s=None,
        magnetic_at_s=None,
    ):
        if not physical_ready:
            self.reset()
            self.yaw_diagnostics = ("CALIBRATING", None)
            return HeadingFusionResult(
                math.nan, "INVALID", "CALIBRATING", "CALIBRATING"
            )

        use_monotonic = now_s is not None
        clock_s = now_s if use_monotonic else now.timestamp()
        while self._fields and clock_s - self._fields[0][0] > self.G_FIELD_HISTORY_S:
            self._fields.popleft()
        reason = "NO_GYRO"
        if motion is not None and motion.gyro_segment != self._segment:
            self._segment = motion.gyro_segment
            self._reference = None
            self._last_magnetic_at = None
            self._window.clear()
            self._turn.clear()
            self._last_sample = None
            self._checked = None
            # An accumulated offset discrepancy loses its reference in a new
            # segment. Keep a confirmed magnetic jump quarantined across it.
            self.magnetic_rejected = self._fault_phase is not None
            self.magnetic_state = "REJECTED" if self.magnetic_rejected else "UNVERIFIED"
        if motion is not None and math.isfinite(motion.gyro_yaw_deg):
            used = False
            for sample in motion.magnetic_updates or (motion,):
                used |= self._observe(
                    sample, clock_s, correct_phase, use_monotonic=use_monotonic
                )
            reference = self._reference
            if reference is not None:
                heading = (motion.gyro_yaw_deg + reference.offset) % 360
                self._heading_before_gap = heading
                self.yaw_diagnostics = ("FUSED", max(0.0, clock_s - reference.observed_at))
                return HeadingFusionResult(
                    heading,
                    "FUSED",
                    "SYNC_MAGNETIC" if used else "SYNC_GYRO",
                    self.magnetic_state,
                )
            reason = "NO_REFERENCE"
            if not motion.magnetic_riding:
                magnetic_heading = correct_phase(motion.magnetic_gravity_phase_deg)
        elif motion is not None and motion.gyro_segment is not None:
            reason = "GYRO_STALE"
        self.yaw_diagnostics = (reason, None)

        if use_monotonic:
            magnetic_fresh = (
                magnetic_at_s is not None
                and math.isfinite(magnetic_at_s)
                and 0 <= clock_s - magnetic_at_s <= self.G_MAX_MAG_AGE_S
            )
        else:
            magnetic_fresh = (
                isinstance(magnetic_at, datetime)
                and 0 <= clock_s - magnetic_at.timestamp() <= self.G_MAX_MAG_AGE_S
            )
        if (
            not self.magnetic_rejected
            and magnetic_fresh
            and math.isfinite(magnetic_heading)
            and self._field_normal(magnetic_field)
        ):
            source = "MAGNETIC_F1_FALLBACK" if model_ready else "MAGNETIC_RAW_FALLBACK"
            return HeadingFusionResult(
                magnetic_heading,
                "MAGNETIC",
                source,
                self.magnetic_state,
            )
        return HeadingFusionResult(math.nan, "INVALID", reason, self.magnetic_state)
