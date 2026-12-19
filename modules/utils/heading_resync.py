"""Evaluate straight GNSS fixes for heading resynchronization."""

import math
from collections import deque
from dataclasses import KW_ONLY, dataclass
from datetime import datetime
from statistics import median

from .geo import get_angle_difference


@dataclass(frozen=True, slots=True)
class HeadingResyncFix:
    sequence: int
    received_at: float
    fix_mode: int | None
    gnss_fix_ok: int | None
    speed_mps: float | None
    course_deg: float | None
    head_acc_deg: float | None
    _: KW_ONLY
    fix_id: int | None = None
    source: str | None = None
    connection_epoch: int = 0
    gps_time_s: float | None = None
    receiver_fix_id: object = None
    app_heading_deg: float | None = None
    app_heading_timestamp: datetime | None = None
    app_heading_timestamp_s: float | None = None
    app_speed_mps: float | None = None
    app_mode: int | None = None
    position_basic_valid: bool | None = None
    position_quality_state: int | None = None
    position_quality_reason: int | None = None
    position_distance_ratio: float | None = None
    position_distance_error: float | None = None
    heading_updated: bool = False
    for_resync: bool = True
    for_f1: bool = False
    queue_overflowed: bool = False


class HeadingResyncShadow:
    G_MIN_POSITION_MODE = 2
    G_MIN_FIX_MODE = 3
    G_MAX_FIX_AGE_S = 1.0
    G_MIN_SPEED_MPS = 4.0
    G_MAX_HEAD_ACC_DEG = 10.0
    G_COURSE_FIXES = 5
    G_COURSE_WINDOW_S = 6.0
    G_MAX_COURSE_SPREAD_DEG = 6.0
    G_GYRO_WINDOW_S = 3.0
    G_MAX_GYRO_SPREAD_DEG = 6.0
    G_RESIDUAL_WINDOW_S = 30.0
    G_MIN_RESIDUALS = 8
    G_MIN_SHIFT_DEG = 8.0
    G_MAX_SPREAD_DEG = 3.0
    G_EVENT_INTERVAL_S = 30.0
    G_SUMMARY_INTERVAL_S = 300.0

    def __init__(self):
        self._gyro = deque()
        self._residuals = deque()
        self.reset()

    def reset(self):
        self._recent_fixes = deque(maxlen=self.G_COURSE_FIXES)
        self._last_sequence = -1
        self._last_resync_at = -math.inf
        self._last_blocked_at = -math.inf
        self.reset_heading()
        self._reset_summary(None)

    def reset_heading(self):
        self._gyro_segment = None
        self._gyro.clear()
        self._residuals.clear()

    def _reset_summary(self, now_s):
        self._summary_at = now_s
        self._summary = dict(
            received_fixes=0,
            gnss_fix_not_ok=0,
            no_fix=0,
            non_3d_fixes=0,
            gnss_gate_fixes=0,
            eligible_fixes=0,
            max_abs_median_d_deg=None,
            would_resync=0,
            blocked_spread=0,
        )

    def _fix_usable(self, fix):
        return (
            fix.fix_mode is not None
            and fix.fix_mode >= self.G_MIN_FIX_MODE
            and fix.gnss_fix_ok in (None, 1)
            and fix.speed_mps is not None
            and fix.speed_mps >= self.G_MIN_SPEED_MPS
            and math.isfinite(fix.speed_mps)
            and fix.course_deg is not None
            and math.isfinite(fix.course_deg)
            and (
                fix.head_acc_deg is None
                or not math.isfinite(fix.head_acc_deg)
                or fix.head_acc_deg <= self.G_MAX_HEAD_ACC_DEG
            )
        )

    @staticmethod
    def _angular_span(angles, reference):
        offsets = [get_angle_difference(angle, reference) for angle in angles]
        return max(offsets) - min(offsets)

    def _course_straight(self, fix):
        return (
            len(self._recent_fixes) == self.G_COURSE_FIXES
            and fix.received_at - self._recent_fixes[0][0].received_at
            < self.G_COURSE_WINDOW_S
            and all(usable for _, usable in self._recent_fixes)
            and self._angular_span(
                (point.course_deg for point, _ in self._recent_fixes), fix.course_deg
            )
            < self.G_MAX_COURSE_SPREAD_DEG
        )

    def update(self, now_s, fixes, *, gyro_yaw_deg, gyro_segment, heading_deg):
        """Consume fixes in receipt order and return an optional decision and summary."""
        if self._summary_at is None:
            self._summary_at = now_s
        if gyro_segment != self._gyro_segment:
            self.reset_heading()
            self._gyro_segment = gyro_segment

        while self._gyro and now_s - self._gyro[0][0] > self.G_GYRO_WINDOW_S:
            self._gyro.popleft()
        gyro_finite = math.isfinite(gyro_yaw_deg)
        if gyro_finite:
            self._gyro.append((now_s, gyro_yaw_deg))
        heading_ready = gyro_finite and math.isfinite(heading_deg)
        gyro_straight = None

        for fix in fixes:
            if not fix.for_resync or fix.sequence <= self._last_sequence:
                continue
            self._last_sequence = fix.sequence
            self._summary["received_fixes"] += 1
            self._summary["gnss_fix_not_ok"] += fix.gnss_fix_ok == 0
            self._summary["no_fix"] += (
                fix.fix_mode is None or fix.fix_mode < self.G_MIN_POSITION_MODE
            )
            self._summary["non_3d_fixes"] += (
                fix.fix_mode is None or fix.fix_mode < self.G_MIN_FIX_MODE
            )
            self._recent_fixes.append((fix, self._fix_usable(fix)))
            if not self._course_straight(fix):
                continue
            self._summary["gnss_gate_fixes"] += 1
            if (
                not heading_ready
                or not 0 <= now_s - fix.received_at <= self.G_MAX_FIX_AGE_S
            ):
                continue
            if gyro_straight is None:
                gyro_straight = (
                    self._angular_span((yaw for _, yaw in self._gyro), gyro_yaw_deg)
                    < self.G_MAX_GYRO_SPREAD_DEG
                )
            if gyro_straight:
                self._residuals.append(
                    (fix, get_angle_difference(heading_deg, fix.course_deg))
                )
                self._summary["eligible_fixes"] += 1

        while self._residuals and (
            now_s - self._residuals[0][0].received_at > self.G_RESIDUAL_WINDOW_S
        ):
            self._residuals.popleft()
        # As in replay, a retained window can qualify when the cooldown expires.
        decision = self._evaluate(now_s) if heading_ready else None
        summary = None
        if now_s - self._summary_at >= self.G_SUMMARY_INTERVAL_S:
            summary = self._summary | {"duration_s": now_s - self._summary_at}
            self._reset_summary(now_s)
        return decision, summary

    def _evaluate(self, now_s):
        if len(self._residuals) < self.G_MIN_RESIDUALS:
            return None
        residuals = [residual for _, residual in self._residuals]
        center = median(residuals)
        abs_center = abs(center)
        maximum = self._summary["max_abs_median_d_deg"]
        if maximum is None or abs_center > maximum:
            self._summary["max_abs_median_d_deg"] = abs_center
        if abs_center <= self.G_MIN_SHIFT_DEG:
            return None

        spread = median(abs(residual - center) for residual in residuals)
        fix = self._residuals[-1][0]
        count = len(residuals)
        if spread < self.G_MAX_SPREAD_DEG:
            if now_s - self._last_resync_at < self.G_EVENT_INTERVAL_S:
                return None
            decision = "would_resync"
            self._last_resync_at = now_s
            self._residuals.clear()
        else:
            if now_s - self._last_blocked_at < self.G_EVENT_INTERVAL_S:
                return None
            decision = "blocked_spread"
            self._last_blocked_at = now_s

        self._summary[decision] += 1
        return dict(
            decision=decision,
            shift_deg=-center,
            median_d_deg=center,
            spread_deg=spread,
            fixes=count,
            fix_received_at_s=fix.received_at,
            course_deg=fix.course_deg,
            speed_mps=fix.speed_mps,
            head_acc_deg=fix.head_acc_deg,
            gnss_fix_ok=fix.gnss_fix_ok,
            fix_mode=fix.fix_mode,
        )
