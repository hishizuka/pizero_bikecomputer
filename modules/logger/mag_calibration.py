"""Session-scoped capture of sensor observations during magnetic calibration."""

import csv
import json
import shutil
import socket
import subprocess
from collections import defaultdict
from datetime import datetime
from math import isfinite
from pathlib import Path
from threading import Lock
from time import monotonic, time_ns

import numpy as np

_LOG_DIR = Path("log/mag_calibration")
_COLUMNS = ("sensor_ns", "received_s", "sensor", "kind", "dt_us", "v1", "v2", "v3")
_OUTLIER_SIGMA_MULTIPLIER = 6
_OUTLIER_PADDING_S = 1.0
_OUTLIER_MIN_THRESHOLD_UT = 2.0
_MAD_TO_SIGMA = 1.4826


def _sphere(points):
    if len(points) < 4:
        return None
    origin = np.median(points, axis=0)
    centered = points - origin
    matrix = np.column_stack((2 * centered, np.ones(len(points))))
    fit, _, rank, _ = np.linalg.lstsq(matrix, np.sum(centered**2, axis=1), rcond=None)
    if rank < 4:
        return None
    return origin + fit[:3]


def _magnetic_quality(points):
    # Refit after rejecting radial residuals using the median and MAD.
    distances = np.linalg.norm(points - np.median(points, axis=0), axis=1)
    median = np.median(distances)
    mad = np.median(np.abs(distances - median))
    keep = distances <= median + max(2.0, 6 * _MAD_TO_SIGMA * mad)
    for _ in range(20):
        center = _sphere(points[keep])
        if center is None:
            return {}
        relative = points - center
        radius = np.linalg.norm(relative, axis=1)
        median = np.median(radius[keep])
        residual = np.abs(radius - median)
        mad = np.median(residual[keep])
        inliers = residual < max(2.0, 3 * _MAD_TO_SIGMA * mad)
        if np.array_equal(inliers, keep):
            break
        keep = inliers
    else:
        if (center := _sphere(points[keep])) is None:
            return {}
    relative = points[keep] - center
    radius = np.linalg.norm(relative, axis=1)
    nonzero = radius > 0
    return {
        "sphere_center_ut": center.tolist(),
        "sphere_radius_ut": float(np.median(radius)),
        "outlier_fraction": float(1 - np.mean(keep)),
        "coverage_z_p5_p95": (
            np.percentile(relative[nonzero, 2] / radius[nonzero], (5, 95)).tolist()
            if np.any(nonzero)
            else None
        ),
    }


def magnetic_outlier_rejection(points, received_s):
    """Return the exclusion mask and quality metrics for time-ordered sample arrays.

    Times are measured in seconds from the calibration start.
    """
    quality = {}
    if len(points) >= 4:
        try:
            quality = _magnetic_quality(points)
        except np.linalg.LinAlgError:
            pass

    excluded = np.zeros(len(points), dtype=bool)
    sigma = max_deviation_sigma = None
    if quality:
        radius = np.linalg.norm(points - quality["sphere_center_ut"], axis=1)
        deviation = np.abs(radius - np.median(radius))
        sigma = _MAD_TO_SIGMA * float(np.median(deviation))
        if sigma > 0:
            max_deviation_sigma = float(deviation.max() / sigma)
        threshold = max(_OUTLIER_MIN_THRESHOLD_UT, _OUTLIER_SIGMA_MULTIPLIER * sigma)
        flagged = received_s[deviation > threshold]
        if flagged.size:
            # Only the closest flagged sample on either side can define the window.
            right = np.searchsorted(flagged, received_s)
            previous = flagged[np.maximum(right - 1, 0)]
            following = flagged[np.minimum(right, len(flagged) - 1)]
            distance = np.minimum(
                np.abs(received_s - previous), np.abs(received_s - following)
            )
            excluded = distance <= _OUTLIER_PADDING_S
    excluded_times = received_s[excluded]
    quality["outlier_rejection"] = {
        "sigma_multiplier": _OUTLIER_SIGMA_MULTIPLIER,
        "padding_s": _OUTLIER_PADDING_S,
        "min_threshold_ut": _OUTLIER_MIN_THRESHOLD_UT,
        "sigma_ut": sigma,
        "max_deviation_sigma": max_deviation_sigma,
        "excluded_count": len(excluded_times),
        "excluded_fraction": float(excluded.mean()) if excluded.size else 0.0,
        "excluded_time_range_s": (
            [float(excluded_times[0]), float(excluded_times[-1])]
            if excluded_times.size
            else None
        ),
    }
    return excluded, quality


def _quality(rows, model, result):
    grouped = defaultdict(list)
    for sensor_ns, _, sensor, kind, _, v1, v2, v3 in rows:
        grouped[sensor, kind].append((sensor_ns, v1, v2, v3))
    counts = {}
    for (sensor, kind), samples in grouped.items():
        times = [sample[0] for sample in samples]
        span = (max(times) - min(times)) / 1e9
        counts[f"{sensor}.{kind}"] = {
            "count": len(samples),
            "mean_hz": (len(samples) - 1) / span if span > 0 else None,
        }
    result = {**result, "samples": counts}
    if "sphere_radius_ut" in result and model is not None:
        result["sphere_minus_model_ut"] = (
            result["sphere_radius_ut"] - model["total_intensity_ut"]
        )
    pressures = [sample[1] for sample in grouped["baro", "sample"] if sample[1] > 0]
    if pressures:
        # Standard-atmosphere barometric height difference, with no ride filtering.
        result["barometric_height_span_m"] = 44330 * (
            (max(pressures) / 1013.25) ** (1 / 5.255)
            - (min(pressures) / 1013.25) ** (1 / 5.255)
        )
    return result


def _git_commit():
    git = shutil.which("git")
    if git is None:
        return "unknown"
    try:
        return subprocess.check_output(
            [str(Path(git).resolve()), "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


class MagCalibrationLog:
    def __init__(self, metadata):
        self.started_at = datetime.now().astimezone()
        self.started_s = monotonic()
        self.started_unix_ns = time_ns()
        self.metadata = {"format_version": 2, **metadata}
        self._lock = Lock()
        self._rows = []
        self._seen = set()
        self._closed = False

    def record(self, sensor, kind, sensor_ns, received_s, values, dt_us=None):
        if received_s < self.started_s:
            return
        values = tuple(values)
        if kind == "temperature":
            if not isfinite(values[0]):
                return
        elif sensor == "baro":
            pressure, temperature, _ = values
            if pressure is None or not isfinite(pressure):
                return
            if temperature is not None and not isfinite(temperature):
                temperature = None
            values = (pressure, temperature, None)
        elif not all(map(isfinite, values)):
            return
        key = (sensor, kind, sensor_ns)
        with self._lock:
            if self._closed or key in self._seen:
                return
            self._seen.add(key)
            self._rows.append((sensor_ns, received_s, sensor, kind, dt_us, *values))

    def close(self):
        with self._lock:
            self._closed = True

    def analyze_magnetic(self, live_min, live_max):
        """Analyze a closed session and return replacement extrema when available."""
        magnetic_input = self.metadata.get("magnetic_input", "mag")
        samples = sorted(
            (row for row in self._rows if row[2:4] == (magnetic_input, "sample")),
            key=lambda row: row[1],
        )
        points = np.asarray([row[5:] for row in samples], dtype=float)
        received_s = np.asarray([row[1] for row in samples]) - self.started_s
        excluded, result = magnetic_outlier_rejection(points, received_s)

        extrema = None
        minimum, maximum = live_min, live_max
        if np.any(excluded) and not np.all(excluded):
            matrix = np.asarray(self.metadata["mag_axes"]["matrix"])
            remaining = points[~excluded] @ matrix.T
            minimum = remaining.min(axis=0)
            maximum = remaining.max(axis=0)
            extrema = minimum, maximum

        result["outlier_rejection"].update(
            mag_min_live=None if live_min is None else np.asarray(live_min).tolist(),
            mag_max_live=None if live_max is None else np.asarray(live_max).tolist(),
            mag_min_filtered=None if minimum is None else np.asarray(minimum).tolist(),
            mag_max_filtered=None if maximum is None else np.asarray(maximum).tolist(),
            half_widths_ut=(
                ((np.asarray(maximum) - minimum) / 2).tolist()
                if minimum is not None and maximum is not None
                else None
            ),
        )
        return extrema, result

    def write(self, result):
        """Write a closed session from a worker thread."""
        metadata = {
            **self.metadata,
            "started_at": self.started_at.isoformat(),
            "started_s": self.started_s,
            "hostname": socket.gethostname(),
            "git_commit": _git_commit(),
        }
        if "outlier_rejection" not in result:
            _, magnetic_result = self.analyze_magnetic(
                result["mag_min"], result["mag_max"]
            )
            result = {**result, **magnetic_result}
        rows = sorted(self._rows, key=lambda row: row[1])
        result = _quality(rows, metadata.get("geomagnetic_model"), result)
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        stem = self.started_at.strftime("%Y-%m-%d_%H-%M-%S")
        suffix = 0
        while True:
            name = f"{stem}_{suffix}.csv" if suffix else f"{stem}.csv"
            path = _LOG_DIR / name
            try:
                stream = path.open("x", newline="", encoding="utf-8")
            except FileExistsError:
                suffix += 1
            else:
                break
        try:
            with stream:
                for key, value in metadata.items():
                    stream.write(f"# {key}: {json.dumps(value, ensure_ascii=False)}\n")
                writer = csv.writer(stream)
                writer.writerow(_COLUMNS)
                writer.writerows(rows)
                for key, value in result.items():
                    stream.write(f"# result.{key}: {json.dumps(value)}\n")
        except (OSError, TypeError, ValueError):
            path.unlink(missing_ok=True)
            raise
        return path
