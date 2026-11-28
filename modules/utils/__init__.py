import math
from numbers import Real


def is_finite_number(value):
    return isinstance(value, Real) and math.isfinite(value)


def round_half_away_from_zero(value):
    return int(math.copysign(math.floor(abs(value) + 0.5), value))
