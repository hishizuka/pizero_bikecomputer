"""Infer sensor-to-body axes from guided movements, without applying settings."""

from collections import deque
from itertools import permutations, product
import math
from time import monotonic

import numpy as np

from modules.utils.imu_geometry import axis_labels, mounting_rotation, pitch_roll


def _candidate_rotations():
    for permutation in permutations(range(3)):
        for signs in product((-1, 1), repeat=3):
            matrix = np.eye(3)[list(permutation)] * np.array(signs)[:, None]
            if round(np.linalg.det(matrix)) == 1:
                yield matrix


_ROTATIONS = tuple(_candidate_rotations())
_FLAT_DOT = math.cos(math.radians(12))
_TILT_DOTS = (math.cos(math.radians(65)), math.cos(math.radians(25)))
_ALIGNMENT = math.cos(math.radians(20))


def _unit(vector):
    return vector / np.linalg.norm(vector)


def _plane_direction(vector, normal):
    return _unit(vector - (vector @ normal) * normal)


def _fit_axes(native_directions):
    return next(
        (matrix for matrix in _ROTATIONS
         if np.all(np.diag(matrix @ native_directions.T) >= _ALIGNMENT)),
        None,
    )


def _fit_magnetic(acc_matrix, poses):
    acc, mag = zip(*poses, strict=True)
    if any(vector is None for vector in mag):
        return None
    mag = np.array(mag)
    changes = mag[[1, 3, 5]] - mag[0]
    scale = np.linalg.norm(changes)
    # Compare the field after returning to the original flat orientation.
    if (
        scale < 6 or np.linalg.norm(changes[2]) < 4
        or np.max(np.linalg.norm(mag[[2, 4]] - mag[0], axis=1)) > 0.15 * scale
    ):
        return None
    mounting = [mounting_rotation(*pitch_roll(acc_matrix @ vector)) for vector in acc]
    flat = mounting[0].T
    vectors = np.array([(changes @ matrix.T).ravel() for matrix in _ROTATIONS]).T

    def scores(direction):
        best = np.full(len(_ROTATIONS), np.inf)
        for degrees in range(65, 116, 2):
            angle = direction * math.radians(degrees)
            c, s = math.cos(angle), math.sin(angle)
            turn = np.array(((c, s, 0), (-s, c, 0), (0, 0, 1)))
            design = np.vstack((
                mounting[1].T - flat,
                mounting[3].T - flat,
                (turn @ mounting[5]).T - flat,
            ))
            # A constant hard-iron offset cancels in the differences.
            fields = np.linalg.lstsq(design, vectors, rcond=None)[0]
            residuals = np.linalg.norm(design @ fields - vectors, axis=0) / scale
            best = np.minimum(best, residuals)
        return best

    clockwise = scores(1)
    best, next_best = np.argsort(clockwise)[:2]
    alternative = min(clockwise[next_best], scores(-1).min())
    if clockwise[best] <= 0.12 and alternative - clockwise[best] >= 0.04:
        return _ROTATIONS[best]
    return None


class AxisTest:
    INSTRUCTIONS = (
        "Place the unit flat, screen up.\nUse the same spot throughout the test.",
        "Raise the bike-facing front edge 30–60°.\nMove in 2–3 s, then hold still.",
        "Return it flat, facing the original way.\nKeep it still, then capture.",
        "Lower the left edge 30–60°.\nMove in 2–3 s, then hold still.",
        "Return it flat, facing the original way.\nKeep it still, then capture.",
        "Turn it 90° clockwise viewed from above.\nKeep it flat. Move in 2–3 s, then stop.",
    )
    _TILT_STEPS = (1, 3)
    _ROTATION_STEPS = (1, 3, 5)

    def __init__(self, acc_gyro, magnetic, *, gyro_available=True):
        self._current = (acc_gyro, acc_gyro, magnetic)
        self._gyro_available = gyro_available
        self._poses = []
        self._gyro_turns = []
        self._acc = deque(maxlen=3)
        self._mag = deque(maxlen=3)
        self._gyro = np.zeros(3)
        self._gyro_samples = 0
        self._mag_samples = 0
        self.interrupted = False
        self.result = None
        self.changes = {}

    @property
    def step(self):
        return len(self._poses)

    def observe_acc(self, vector):
        self._acc.append((monotonic(), vector))

    def observe_mag(self, vector):
        self._mag.append((monotonic(), vector))
        self._mag_samples += 1

    def observe_gyro(self, rate, duration):
        if not 0 < duration <= 2.5 or not np.all(np.isfinite(rate)):
            return
        self._gyro_samples += 1
        if self.step in self._ROTATION_STEPS and np.linalg.norm(rate) >= 0.06:
            self._gyro += rate * duration

    @staticmethod
    def _stable(samples, now, tolerance):
        if (
            len(samples) < 3 or now - samples[-1][0] > 2
            or not 0.2 <= samples[-1][0] - samples[0][0] <= 4
        ):
            return None
        values = np.array([vector for _, vector in samples])
        average = values.mean(axis=0)
        if np.max(np.linalg.norm(values - average, axis=1)) > tolerance:
            return None
        return average

    def capture(self):
        now = monotonic()
        acc = self._stable(self._acc, now, 0.05)
        if acc is None or not 0.85 <= np.linalg.norm(acc) <= 1.15:
            return "Hold still for three fresh readings."
        acc = _unit(acc)
        if self.step:
            flat = self._poses[0][0]
            alignment = acc @ flat
            if self.step in self._TILT_STEPS:
                if not _TILT_DOTS[0] <= alignment <= _TILT_DOTS[1]:
                    return "Hold the requested tilt at 30–60°."
                if self.step == 3:
                    front = _plane_direction(self._poses[1][0], flat)
                    if abs(_plane_direction(acc, flat) @ front) > 0.4:
                        return "Tilt sideways, lowering the left edge."
            elif alignment < _FLAT_DOT:
                return "Place it flat, screen up."
        self._poses.append((acc, self._stable(self._mag, now, 2.5)))
        if self.step - 1 in self._ROTATION_STEPS:
            self._gyro_turns.append(self._gyro.copy())
        self._acc.clear()
        self._mag.clear()
        self._gyro.fill(0)
        if self.step == len(self.INSTRUCTIONS):
            self.result = self._diagnose()
        return ""

    def _diagnose(self):
        flat, front, _, left, _, _ = (pose[0] for pose in self._poses)
        acc = _fit_axes(np.array((
            _plane_direction(front, flat), -_plane_direction(left, flat), flat,
        )))
        gyro = None
        if all(np.linalg.norm(turn) >= 0.15 for turn in self._gyro_turns):
            pitch, roll, yaw = map(_unit, self._gyro_turns)
            gyro = _fit_axes(np.array((-roll, -pitch, -yaw)))
        mag = _fit_magnetic(acc, self._poses) if acc is not None else None

        acc_gyro_agree = np.array_equal(acc, gyro) if gyro is not None else (
            not self._gyro_available and self._gyro_samples == 0
        )
        for group, current, inferred in (
            ("acc_gyro", self._current[0], acc if acc_gyro_agree else None),
            ("mag", self._current[2], mag),
        ):
            if (
                inferred is not None and inferred[2, 2] != 0
                and not np.array_equal(current, inferred)
            ):
                self.changes[group] = inferred

        lines = []
        for name, current, inferred, observed in zip(
            ("Acc", "Gyro", "Mag"), self._current, (acc, gyro, mag),
            (True, self._gyro_samples > 0, self._mag_samples > 0), strict=True,
        ):
            if inferred is None:
                status = "Inconclusive; retry" if observed else "No samples"
                lines.append(f"{name}: {status}")
            elif np.array_equal(current, inferred):
                lines.append(f"{name}: OK")
            else:
                changes = [
                    f"{axis}←{after}" for axis, before, after in
                    zip("XYZ", axis_labels(current), axis_labels(inferred), strict=True)
                    if before != after
                ]
                lines.append(f"{name}: " + "  ".join(changes))
                if inferred[2, 2] == 0:
                    lines.append(f"{name}: Z remap requires driver support")
        if acc is not None and gyro is not None and not np.array_equal(acc, gyro):
            lines.append("Acc and gyro need different mappings")
        return tuple(lines)
