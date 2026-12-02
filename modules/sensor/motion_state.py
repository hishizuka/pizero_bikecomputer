"""Motion states and evidence from the S800 BMI270 counters."""

from dataclasses import dataclass
from enum import IntEnum


MOTION_EVENT_WINDOW_MS = 1000
_BMI270_MOTION_REFERENCE = 50  # Status reads per second at the normal IMU rate.


class MotionState(IntEnum):
    STATIONARY = 0
    STOPPED = 1
    MOVING = 2
    UNKNOWN = 3


@dataclass(frozen=True)
class MotionWindow:
    observed_s: float
    elapsed_ms: int
    any_count: int
    no_count: int

    @property
    def evidence(self):
        # Use integer comparisons at the 20% and 80% boundaries.
        reference = self.elapsed_ms * _BMI270_MOTION_REFERENCE
        any_scaled = self.any_count * 5 * 1000
        no_scaled = self.no_count * 5 * 1000
        if any_scaled <= reference and no_scaled >= 4 * reference:
            return MotionState.STOPPED
        if any_scaled >= reference and no_scaled <= reference:
            return MotionState.MOVING
        return MotionState.UNKNOWN
