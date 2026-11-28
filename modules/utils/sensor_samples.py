"""Validated observations at the sensor adapters' output."""

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Self


@dataclass(frozen=True, slots=True)
class _VectorSample:
    value: tuple[float, float, float]
    observed_at: datetime  # Host wall time, after mapping any device clock.

    @classmethod
    def from_reading(cls, value, observed_at: datetime) -> Self | None:
        try:
            x, y, z = value
            vector = (float(x), float(y), float(z))
            if all(map(math.isfinite, vector)):
                return cls(vector, observed_at)
        except (TypeError, ValueError, OverflowError):
            pass
        return None


@dataclass(frozen=True, slots=True)
class AccelerationSample(_VectorSample):
    """Acceleration including gravity, in g."""


@dataclass(frozen=True, slots=True)
class MagneticSample(_VectorSample):
    """Magnetic field in microtesla."""

    received_at_s: float | None = None  # Host monotonic receipt time, if batched.


@dataclass(frozen=True, slots=True)
class TemperatureSample:
    value: float  # Celsius.
    observed_at_s: float  # Host monotonic time.

    @classmethod
    def from_reading(cls, value: float | None, observed_at_s: float) -> Self | None:
        try:
            if math.isfinite(value):
                return cls(value, observed_at_s)
        except (TypeError, OverflowError):
            pass
        return None


@dataclass(frozen=True, slots=True)
class SpeedSample[Clock: (datetime, float)]:
    """Speed in m/s, timestamped in host wall or monotonic time."""

    value: float
    observed_at: Clock

    def is_fresh(self: "SpeedSample[float]", now: float, max_age: float) -> bool:
        return 0 <= now - self.observed_at <= max_age

    @classmethod
    def from_reading(cls, value: float | None, observed_at: Clock | None) -> Self | None:
        if (
            value is not None and 0 <= value < math.inf
            and observed_at is not None
            and (isinstance(observed_at, datetime) or math.isfinite(observed_at))
        ):
            return cls(value, observed_at)
        return None
