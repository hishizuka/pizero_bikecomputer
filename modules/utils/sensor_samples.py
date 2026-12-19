"""Validated observations at the sensor adapters' output."""

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Self


@dataclass(frozen=True, slots=True)
class _VectorSample:
    value: tuple[float, float, float]
    observed_at: datetime  # Host wall time, after mapping any device clock.
    observed_at_s: float | None = None  # Host monotonic time, when available.
    freshness_ref_s: float | None = None  # Host monotonic freshness reference.

    @property
    def freshness_time_s(self) -> float | None:
        return (
            self.freshness_ref_s
            if self.freshness_ref_s is not None
            else self.observed_at_s
        )

    @classmethod
    def from_reading(
        cls,
        value,
        observed_at: datetime,
        observed_at_s: float | None = None,
        freshness_ref_s: float | None = None,
    ) -> Self | None:
        try:
            x, y, z = value
            vector = (float(x), float(y), float(z))
            if all(map(math.isfinite, vector)):
                if observed_at_s is not None and not math.isfinite(observed_at_s):
                    observed_at_s = None
                if freshness_ref_s is not None and not math.isfinite(freshness_ref_s):
                    freshness_ref_s = None
                return cls(vector, observed_at, observed_at_s, freshness_ref_s)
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
