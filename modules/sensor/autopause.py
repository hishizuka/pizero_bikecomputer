"""GPS and IMU evidence for automatic recording pauses."""

from .motion_state import MotionState
from modules.utils.sensor_samples import SpeedSample


class GPSAutoPause:
    """Confirm speed with distinct observations and preserve state on missing GPS."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._cutoff = None
        self._last_speed_at = None
        self._below = 0
        self._above = 0

    def update(
        self, *, running, observation: SpeedSample[float] | None,
        now, cutoff, max_age, evidence: MotionState,
    ):
        """Use current IMU evidence with the GPS speed confirmation."""
        if cutoff != self._cutoff:
            self.reset()
            self._cutoff = cutoff

        if observation is None or not observation.is_fresh(now, max_age):
            self._below = self._above = 0
            return running
        speed_at, speed = observation.observed_at, observation.value
        if self._last_speed_at is not None and speed_at < self._last_speed_at:
            return running

        if self._last_speed_at is None or speed_at > self._last_speed_at:
            if self._last_speed_at is not None and speed_at - self._last_speed_at > max_age:
                self._below = self._above = 0
            self._last_speed_at = speed_at
            # At a zero cutoff, zero speed still counts toward an IMU-confirmed stop.
            if speed < cutoff or speed == cutoff == 0:
                self._below, self._above = self._below + 1, 0
            else:
                self._below, self._above = 0, self._above + 1

        can_pause = evidence != MotionState.MOVING and (
            speed < cutoff or evidence == MotionState.STILL
        )
        # A third positive GPS fix can override stillness on a smooth road.
        resume_samples = 3 if evidence == MotionState.STILL else 2
        if (running and self._below >= 2 and can_pause) or (
            not running and self._above >= resume_samples
        ):
            self._below = self._above = 0
            return not running
        return running
