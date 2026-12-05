"""Detect straight, steady motion using GNSS course and speed observations."""

from collections import deque
from dataclasses import dataclass

from . import is_finite_number
from .geo import get_angle_difference


@dataclass(frozen=True, slots=True)
class _Observation:
    time_s: float
    wheel_speed: float
    gps_speed: float
    gps_heading: float


@dataclass(frozen=True, slots=True)
class StraightMotionWindow:
    start_s: float
    center_s: float
    end_s: float
    wheel_speed: float
    gps_speed: float


class StraightMotion:
    MIN_SPEED_MPS = 5.0
    MAX_SAMPLE_GAP_S = 1.5
    MAX_SPEED_CHANGE_MPS = 0.3
    MAX_ADJACENT_HEADING_CHANGE_DEG = 2.0
    MAX_HEADING_DEVIATION_DEG = 3.0
    WINDOW_SAMPLES = 7
    MAX_WINDOW_S = (WINDOW_SAMPLES - 1) * MAX_SAMPLE_GAP_S

    def __init__(self):
        self._window = deque(maxlen=self.WINDOW_SAMPLES)

    def reset(self):
        self._window.clear()

    def update(self, wheel_speed, gps_speed, gps_heading, now_s) -> StraightMotionWindow | None:
        # None selects GNSS-only operation. An unavailable configured wheel is invalid.
        speed = gps_speed if wheel_speed is None else wheel_speed
        if not all(
            is_finite_number(value) for value in (speed, gps_speed, gps_heading)
        ):
            self.reset()
            return None
        if min(speed, gps_speed) < self.MIN_SPEED_MPS:
            self.reset()
            return None

        window = self._window
        if window and not 0 < now_s - window[-1].time_s <= self.MAX_SAMPLE_GAP_S:
            self.reset()
        window.append(_Observation(now_s, speed, gps_speed, gps_heading))
        if len(window) < self.WINDOW_SAMPLES:
            return None

        # Evaluate the center once three later observations are available.
        center_index = self.WINDOW_SAMPLES // 2
        center = window[center_index]
        previous = window[center_index - 1]
        speed_limit = self.MAX_SPEED_CHANGE_MPS
        if (
            not previous.wheel_speed - speed_limit
            < center.wheel_speed
            < previous.wheel_speed + speed_limit
            or any(
                not center.wheel_speed - speed_limit
                <= point.wheel_speed
                <= center.wheel_speed + speed_limit
                or not center.gps_speed - speed_limit
                <= point.gps_speed
                <= center.gps_speed + speed_limit
                for point in window
            )
        ):
            return None
        if abs(
            get_angle_difference(center.gps_heading, previous.gps_heading)
        ) >= self.MAX_ADJACENT_HEADING_CHANGE_DEG or any(
            abs(get_angle_difference(point.gps_heading, center.gps_heading))
            > self.MAX_HEADING_DEVIATION_DEG
            for point in window
        ):
            return None

        return StraightMotionWindow(
            window[0].time_s, center.time_s, now_s, center.wheel_speed, center.gps_speed,
        )
