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
_QUALITY_MIN_SAMPLES = 30
_QUALITY_MIN_RADIUS_UT = 15.0
_QUALITY_MAX_RADIUS_UT = 90.0
_QUALITY_MIN_HALF_WIDTH_UT = 15.0
_QUALITY_MIN_HALF_OVER_RADIUS = 0.70
_QUALITY_MAX_AXIS_RATIO = 1.50
_QUALITY_MIN_AXIS_SPAN_P5_P95 = 1.15
_QUALITY_MAX_POST_SIGMA_UT = 6.0
_QUALITY_MAX_EXCLUDED_FRACTION = 0.40
_QUALITY_MAX_CENTER_DIFF_3D_UT = 10.0
_QUALITY_WARN_CENTER_DIFF_XY_UT = 4.5
_QUALITY_WARN_POST_SIGMA_UT = 4.0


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


def mag_calibration_vector(vector):
    return None if vector is None else np.asarray(vector).tolist()


def _finite_float(value):
    return float(value) if value is not None and isfinite(value) else None


def _mag_calibration_verdict(metrics, fit_valid):
    reject = []
    radius = metrics["sphere_radius_ut"]
    sigma = metrics["post_sigma_ut"]
    fraction = metrics["excluded_fraction"]
    half = metrics["min_half_ut"]
    ratio = metrics["axis_ratio"]
    half_over_radius = metrics["min_half_over_radius"]
    span = metrics["min_axis_span_p5_p95"]
    diff_3d = metrics["center_diff_3d_ut"]
    if metrics["remaining_count"] < _QUALITY_MIN_SAMPLES:
        reject.append("too_few_samples")
    if not fit_valid:
        reject.append("sphere_fit_failed")
    if (
        radius is not None
        and not _QUALITY_MIN_RADIUS_UT <= radius <= _QUALITY_MAX_RADIUS_UT
    ):
        reject.append("invalid_field_strength")
    if (
        half is None
        or half < _QUALITY_MIN_HALF_WIDTH_UT
        or ratio is None
        or ratio > _QUALITY_MAX_AXIS_RATIO
        or (
            half_over_radius is not None
            and half_over_radius < _QUALITY_MIN_HALF_OVER_RADIUS
        )
        or (span is not None and span < _QUALITY_MIN_AXIS_SPAN_P5_P95)
    ):
        reject.append("poor_3d_coverage")
    if (
        (sigma is not None and sigma > _QUALITY_MAX_POST_SIGMA_UT)
        or fraction is None
        or fraction > _QUALITY_MAX_EXCLUDED_FRACTION
    ):
        reject.append("magnetic_interference")
    if diff_3d is not None and diff_3d > _QUALITY_MAX_CENTER_DIFF_3D_UT:
        reject.append("center_mismatch")
    if reject:
        return "reject", reject

    warn = []
    if metrics["center_diff_xy_ut"] > _QUALITY_WARN_CENTER_DIFF_XY_UT:
        warn.append("center_skew")
    if sigma > _QUALITY_WARN_POST_SIGMA_UT:
        warn.append("high_residual")
    return ("warn" if warn else "ok"), warn


def evaluate_mag_calibration_quality(
    remaining_points_tf,
    minimum,
    maximum,
    sphere_center_tf,
    sphere_radius_ut,
    excluded_fraction,
):
    """Check the candidate extrema against the original robust fit in bike axes."""
    count = len(remaining_points_tf)
    radius = _finite_float(sphere_radius_ut)
    fit_valid = (
        radius is not None
        and sphere_center_tf is not None
        and np.isfinite(sphere_center_tf).all()
    )
    min_half = max_half = ratio = half_over_radius = None
    span = sigma = diff_xy = diff_3d = None
    if minimum is not None and maximum is not None:
        minimum, maximum = np.asarray(minimum), np.asarray(maximum)
        half = (maximum - minimum) / 2
        min_half, max_half = half.min(), half.max()
        if min_half > 0:
            ratio = max_half / min_half
    if fit_valid and radius > 0 and count:
        if min_half is not None:
            half_over_radius = min_half / radius
            delta = (maximum + minimum) / 2 - sphere_center_tf
            diff_xy = np.hypot(delta[0], delta[1])
            diff_3d = np.linalg.norm(delta)
        rel = np.asarray(remaining_points_tf) - sphere_center_tf
        dists = np.linalg.norm(rel, axis=1)
        sigma = _MAD_TO_SIGMA * np.median(np.abs(dists - np.median(dists)))
        nonzero = dists > 0
        span = 0.0
        if nonzero.any():
            unit = rel[nonzero] / dists[nonzero, None]
            low, high = np.percentile(unit, (5, 95), axis=0)
            span = (high - low).min()

    metrics = {
        "remaining_count": count,
        "excluded_fraction": _finite_float(excluded_fraction),
        "sphere_radius_ut": radius,
        "post_sigma_ut": _finite_float(sigma),
        "min_half_ut": _finite_float(min_half),
        "max_half_ut": _finite_float(max_half),
        "axis_ratio": _finite_float(ratio),
        "min_half_over_radius": _finite_float(half_over_radius),
        "min_axis_span_p5_p95": _finite_float(span),
        "center_diff_xy_ut": _finite_float(diff_xy),
        "center_diff_3d_ut": _finite_float(diff_3d),
    }
    verdict, reasons = _mag_calibration_verdict(metrics, fit_valid)
    center_source = (
        "sphere_fallback"
        if verdict == "warn" and "center_skew" in reasons
        else "minmax"
    )
    return {
        "verdict": verdict,
        "reasons": reasons,
        "center_source": center_source,
        "metrics": metrics,
    }


def format_mag_calibration_feedback(quality_check):
    """Return the popup title, message and sound for a non-silent verdict."""
    if not quality_check or quality_check["verdict"] == "ok":
        return None
    metrics = quality_check["metrics"]
    reasons = quality_check["reasons"]
    if quality_check["verdict"] == "warn":
        if "center_skew" in reasons:
            detail = f"offset {metrics['center_diff_xy_ut']:.1f} uT"
            if quality_check.get("center_source") == "sphere_fallback":
                return (
                    "[MAG] calibration adjusted",
                    f"Sphere center used ({detail}). Redo optional.",
                    "beep",
                )
        else:
            detail = f"residual {metrics['post_sigma_ut']:.1f} uT"
        return (
            "[MAG] calibration skew",
            f"Applied ({detail}). Redo recommended.",
            "beep",
        )
    radius = metrics["sphere_radius_ut"]
    descriptions = {
        "too_few_samples": "too few samples",
        "invalid_field_strength": (
            "move bike in 3D"
            if radius is not None and radius < _QUALITY_MIN_RADIUS_UT
            else "magnetic field error"
        ),
        "sphere_fit_failed": "move bike in 3D",
        "poor_3d_coverage": "low 3D coverage",
        "magnetic_interference": "magnetic interference",
        "center_mismatch": "unbalanced rotation",
    }
    reason = next(text for key, text in descriptions.items() if key in reasons)
    return "[MAG] calibration rejected", f"Previous kept. Redo: {reason}", "alert"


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
        points = np.asarray([row[5:] for row in samples], dtype=float).reshape(-1, 3)
        received_s = np.asarray([row[1] for row in samples]) - self.started_s
        excluded, result = magnetic_outlier_rejection(points, received_s)

        matrix = np.asarray(self.metadata["mag_axes"]["matrix"], dtype=float)
        remaining_tf = points[~excluded] @ matrix.T
        extrema = None
        minimum, maximum = live_min, live_max
        if np.any(excluded) and not np.all(excluded):
            minimum = remaining_tf.min(axis=0)
            maximum = remaining_tf.max(axis=0)
            extrema = minimum, maximum

        center = result.get("sphere_center_ut")
        sphere_center_tf = matrix @ center if center is not None else None
        quality = evaluate_mag_calibration_quality(
            remaining_tf,
            minimum,
            maximum,
            sphere_center_tf,
            result.get("sphere_radius_ut"),
            result["outlier_rejection"]["excluded_fraction"],
        )
        result["quality_check"] = quality
        half = None
        if minimum is not None and maximum is not None:
            half = (np.asarray(maximum) - minimum) / 2
        result["outlier_rejection"].update(
            mag_min_live=mag_calibration_vector(live_min),
            mag_max_live=mag_calibration_vector(live_max),
            mag_min_filtered=mag_calibration_vector(minimum),
            mag_max_filtered=mag_calibration_vector(maximum),
            half_widths_ut=mag_calibration_vector(half),
        )
        if quality["center_source"] == "sphere_fallback":
            # Preserve the filtered half-widths and shift only the applied center.
            extrema = sphere_center_tf - half, sphere_center_tf + half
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
