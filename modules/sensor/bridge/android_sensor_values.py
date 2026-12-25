"""Decode observations emitted by the standard Android sensor bridge."""

import math

import numpy as np

G_SAMPLE_MAX_AGE = 3.0


def sample_number(values, key, *, missing=math.nan):
    value = values.get(key)
    if type(value) not in (int, float):
        return missing
    try:
        value = float(value)
    except OverflowError:
        return missing
    return value if math.isfinite(value) else missing


def sample_vector(sample, *, bias=False):
    if sample is None or sample.quality.get("coordinate_frame") != "android_device":
        return None
    keys = ("bias_x", "bias_y", "bias_z") if bias else "xyz"
    vector = tuple(sample_number(sample.values, key) for key in keys)
    return vector if all(map(math.isfinite, vector)) else None


def gyro_integral_endpoint(sample, gyro):
    if gyro is None:
        return None
    integral = sample.values.get("integral")
    if not isinstance(integral, dict):
        return None
    segment = integral.get("segment")
    rotation = np.array([sample_number(integral, key) for key in "xyz"])
    if type(segment) is not int or segment < 0 or not np.all(np.isfinite(rotation)):
        return None
    return (
        (sample.kind, sample.source_id, sample.stream_epoch, sample.clock_id, segment),
        sample.measured_at_ns,
        rotation,
    )


def gyro_integral_interval(previous, current):
    if previous is None or current is None or previous[0] != current[0]:
        return 0, None
    dt_us = current[1] // 1000 - previous[1] // 1000
    if dt_us <= 0:
        return 0, None
    return dt_us, (current[2] - previous[2]) / (dt_us / 1_000_000)
