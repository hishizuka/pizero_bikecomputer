"""Rotations for the forward, left, up (FLU) IMU frame."""

import math

import numpy as np

GRAVITY_MPS2 = 9.80665


def mounting_rotation(pitch, roll):
    """Return Ry(pitch) @ Rx(roll), with angles in radians."""
    cp, sp = math.cos(pitch), math.sin(pitch)
    cr, sr = math.cos(roll), math.sin(roll)
    return np.array(((cp, sp * sr, sp * cr), (0, cr, -sr), (-sp, cp * sr, cp * cr)))


def level(vector, pitch, roll):
    return mounting_rotation(pitch, roll) @ vector


def pitch_roll(acc):
    x, y, z = acc
    return math.atan2(-x, math.hypot(y, z)), math.atan2(y, z)


def axis_labels(matrix):
    axes = []
    for row in matrix:
        axis = int(np.argmax(np.abs(row)))
        sign = "+" if row[axis] > 0 else "-"
        axes.append(sign + "XYZ"[axis])
    return tuple(axes)
