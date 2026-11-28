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
    keep = distances <= median + max(2.0, 6 * 1.4826 * mad)
    for _ in range(20):
        center = _sphere(points[keep])
        if center is None:
            return {}
        relative = points - center
        radius = np.linalg.norm(relative, axis=1)
        median = np.median(radius[keep])
        residual = np.abs(radius - median)
        mad = np.median(residual[keep])
        inliers = residual < max(2.0, 3 * 1.4826 * mad)
        if np.array_equal(inliers, keep):
            break
        keep = inliers
    center = _sphere(points[keep])
    if center is None:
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


def _quality(rows, model):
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
    result = {"samples": counts}
    magnetic = [sample[1:] for sample in grouped["mag", "sample"]]
    if magnetic:
        result.update(_magnetic_quality(np.asarray(magnetic)))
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
        self.metadata = {"format_version": 1, **metadata}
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

    def write(self, result):
        """Write a closed session from a worker thread."""
        metadata = {
            **self.metadata,
            "started_at": self.started_at.isoformat(),
            "hostname": socket.gethostname(),
            "git_commit": _git_commit(),
        }
        rows = sorted(self._rows, key=lambda row: row[1])
        result = {**result, **_quality(rows, metadata.get("geomagnetic_model"))}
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
