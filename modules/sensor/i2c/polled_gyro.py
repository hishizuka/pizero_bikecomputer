"""Accumulate gyro intervals from I2C drivers that expose their latest sample."""

import math
from threading import Event, RLock
import time

from ..sensor_imu import G


class PolledGyro:
    SAMPLE_INTERVAL = 0.02
    MAX_STEP_US = 30_000

    def __init__(self, imu, *, acceleration_attr="acceleration", gyro_scale=1.0):
        self._imu = imu
        self.calibration_log = None
        self._acceleration_attr = acceleration_attr
        self._gyro_scale = gyro_scale
        self.lock = RLock()
        self._stop = Event()
        self._endpoint = None
        self._continuous = False
        self._interrupted = False
        self._clear_interval()

    def _clear_interval(self):
        self._area = [0.0, 0.0, 0.0]
        self._duration_us = 0

    def _break_continuity(self):
        self._clear_interval()
        self._endpoint = None
        self._continuous = False
        self._interrupted = True

    def read_rate(self):
        with self.lock:
            capture = self.calibration_log
            values = tuple(value * self._gyro_scale for value in self._imu.gyro)
            if capture is not None:
                now_ns = time.monotonic_ns()
                capture.record("gyro", "sample", now_ns, now_ns / 1e9, values)
            return values

    def read_acceleration(self):
        with self.lock:
            capture = self.calibration_log
            values = tuple(
                value / G for value in getattr(self._imu, self._acceleration_attr)
            )
            if capture is not None:
                now_ns = time.monotonic_ns()
                capture.record("acc", "sample", now_ns, now_ns / 1e9, values)
            return values

    def run(self):
        while not self._stop.is_set():
            self.capture()
            self._stop.wait(self.SAMPLE_INTERVAL)

    def stop(self):
        self._stop.set()

    def capture(self):
        with self.lock:
            try:
                rate = self.read_rate()
                if len(rate) != 3 or not all(map(math.isfinite, rate)):
                    raise ValueError("Invalid gyroscope reading")
            except (OSError, TypeError, ValueError):
                self._break_continuity()
                return
            # These drivers expose the latest reading without its sample timestamp.
            end_us = time.monotonic_ns() // 1000
            if self._endpoint is not None:
                previous_us, previous_rate = self._endpoint
                dt_us = end_us - previous_us
                if 0 < dt_us <= self.MAX_STEP_US:
                    for axis in range(3):
                        self._area[axis] += (
                            (previous_rate[axis] + rate[axis]) * 0.5 * dt_us
                        )
                    self._duration_us += dt_us
                else:
                    self._break_continuity()
            self._endpoint = (end_us, rate)

    def read_gyro_interval(self):
        with self.lock:
            if not self._duration_us:
                if self._interrupted:
                    self._interrupted = False
                    raise OSError("Interrupted I2C gyroscope sampling")
                return None
            try:
                acceleration = self.read_acceleration()
            except OSError:
                self._break_continuity()
                raise
            interval = (
                acceleration,
                tuple(value / self._duration_us for value in self._area),
                self._duration_us,
                self._endpoint[0],
                self._continuous,
            )
            self._clear_interval()
            self._continuous = True
            self._interrupted = False
            return interval
