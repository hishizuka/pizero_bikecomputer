"""Record heading observations and decisions for offline diagnosis."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import math
import time

from modules.logger.imu_db import utc_seconds
from .gps_position_quality import GPSPositionQuality
from .geo import get_angle_difference


@dataclass(frozen=True)
class _HeadingChange:
    state: str
    start_s: float = math.nan
    end_s: float = math.nan
    delta_deg: float = math.nan
    window_s: float = math.nan
    window_delta_deg: float = math.nan

    @property
    def dt_s(self):
        return self.end_s - self.start_s

    @property
    def rate_deg_s(self):
        return self.delta_deg / self.dt_s

    def values(self, speed):
        return (
            self.state,
            self.dt_s,
            self.delta_deg,
            self.rate_deg_s,
            self.window_s,
            self.window_delta_deg,
            speed * abs(math.radians(self.rate_deg_s)),
        )


class HeadingChangeMonitor:
    """Measure relative changes for diagnostics, without declaring a sensor faulty."""

    G_MAX_GAP_S = 1.5
    G_MAX_AGE_S = 2.0
    G_HISTORY_S = 6.0
    G_MAX_SAMPLES = 64
    G_MIN_GPS_SPEED_MPS = 5.0
    G_ALIGNMENT_S = 0.05
    G_COLUMNS = (
        "state",
        "dt_s",
        "delta_deg",
        "rate_deg_s",
        "window_s",
        "window_delta_deg",
        "implied_lateral_accel_mps2",
    )
    G_COMPARISON_COLUMNS = (
        "state",
        "endpoint_offset_s",
        "delta_error_deg",
        "rate_error_deg_s",
        "window_endpoint_offset_s",
        "window_delta_error_deg",
    )

    def __init__(self):
        self._history = {
            name: deque(maxlen=self.G_MAX_SAMPLES) for name in ("gps", "mag")
        }
        self._generation = None
        self._last_clock = -math.inf

    def _observe(
        self, name, timestamp, phase, usable, clock, transform, *, use_monotonic=False
    ):
        history = self._history[name]
        if not usable or not math.isfinite(phase):
            history.clear()
            return _HeadingChange("FILTERED")
        if use_monotonic:
            if timestamp is None or not math.isfinite(timestamp):
                history.clear()
                return _HeadingChange("UNAVAILABLE")
            end = float(timestamp)
        else:
            if not isinstance(timestamp, datetime):
                history.clear()
                return _HeadingChange("UNAVAILABLE")
            end = timestamp.timestamp()
        if not 0 <= clock - end <= self.G_MAX_AGE_S:
            history.clear()
            return _HeadingChange("STALE")
        if history and end == history[-1][0]:
            return _HeadingChange("HELD")
        if history and end < history[-1][0]:
            history.clear()
            return _HeadingChange("CLOCK_REVERSED")
        previous = history[-1] if history else None
        state = "UPDATED"
        if previous is None:
            state = "WARMUP"
        elif end - previous[0] > self.G_MAX_GAP_S:
            history.clear()
            state = "GAP"
        while history and end - history[0][0] > self.G_HISTORY_S:
            history.popleft()
        history.append((end, phase))
        if state != "UPDATED":
            return _HeadingChange(state)
        # Evaluate all physical phases with one current model, so coefficient or
        # readiness changes cannot masquerade as a physical rotation.
        angles = [transform(item[1]) if transform else item[1] for item in history]
        window_delta = sum(
            get_angle_difference(right, left) for left, right in zip(angles, angles[1:])
        )
        return _HeadingChange(
            state,
            previous[0],
            end,
            get_angle_difference(angles[-1], angles[-2]),
            end - history[0][0],
            window_delta,
        )

    def update(
        self,
        *,
        now,
        inputs,
        position_state,
        wheel_speed,
        wheel_available,
        generation,
        physical_ready,
        transform_heading=None,
        now_s=None,
    ):
        use_monotonic = now_s is not None
        clock = float(now_s) if use_monotonic else now.timestamp()
        if generation != self._generation or clock < self._last_clock:
            for history in self._history.values():
                history.clear()
        self._generation, self._last_clock = generation, clock
        gps_usable = (
            all(math.isfinite(inputs[key]) for key in ("gps_mode", "gps_speed"))
            and inputs["gps_mode"] >= 3
            and inputs["gps_speed"] >= self.G_MIN_GPS_SPEED_MPS
            and GPSPositionQuality.allows_heading_reference(
                position_state, wheel_available
            )
        )
        gps = self._observe(
            "gps",
            inputs.get("heading_gps_timestamp_s") if use_monotonic else inputs["heading_gps_timestamp"],
            inputs["heading_gps_deg"],
            gps_usable,
            clock,
            None,
            use_monotonic=use_monotonic,
        )
        phase = (
            inputs["heading_magnetic_deg"] - inputs["heading_magnetic_declination_deg"]
        ) % 360
        magnetic = self._observe(
            "mag",
            inputs.get("heading_magnetic_timestamp_s") if use_monotonic else inputs["heading_magnetic_timestamp"],
            phase,
            physical_ready,
            clock,
            transform_heading,
            use_monotonic=use_monotonic,
        )
        speed = (
            wheel_speed
            if wheel_available and math.isfinite(wheel_speed) and wheel_speed >= 0
            else (
                inputs["gps_speed"]
                if gps_usable and gps.state in {"UPDATED", "WARMUP", "HELD", "GAP"}
                else math.nan
            )
        )
        comparison = ("UNAVAILABLE",) + (math.nan,) * 5
        if gps.state == magnetic.state == "UPDATED":
            offset = max(
                abs(gps.start_s - magnetic.start_s), abs(gps.end_s - magnetic.end_s)
            )
            window_offset = max(
                abs(gps.end_s - gps.window_s - magnetic.end_s + magnetic.window_s),
                abs(gps.end_s - magnetic.end_s),
            )
            aligned = offset <= self.G_ALIGNMENT_S
            comparison = (
                "ALIGNED" if aligned else "UNALIGNED",
                offset,
                (
                    get_angle_difference(magnetic.delta_deg, gps.delta_deg)
                    if aligned
                    else math.nan
                ),
                magnetic.rate_deg_s - gps.rate_deg_s if aligned else math.nan,
                window_offset,
                (
                    magnetic.window_delta_deg - gps.window_delta_deg
                    if window_offset <= self.G_ALIGNMENT_S
                    else math.nan
                ),
            )
        return (gps.values(speed), magnetic.values(speed), comparison)


class HeadingEventLogger:
    def __init__(self, imu_db=None):
        self.imu_db = imu_db
        self._changes = HeadingChangeMonitor()
        self._session = None
        self._previous = None
        self._before_start = deque(maxlen=32)

    def _record_before_start(
        self, now, inputs, integrated, wheel_speed, wheel_available, yaw_diagnostics
    ):
        source = integrated["heading_source"]
        if self._before_start and self._before_start[-1][1]["source"] == source:
            return
        self._before_start.append((
            time.monotonic(),
            dict(
                utc_s=now.timestamp(),
                source=source,
                heading_deg=integrated["heading_deg"],
                reason=integrated["heading_selection_reason"],
                gyro_state=integrated["heading_gyro_state"],
                fusion_reason=yaw_diagnostics[0],
                wheel_speed=wheel_speed,
                wheel_available=bool(wheel_available),
                gps_speed=inputs["gps_speed"],
            ),
        ))

    def record(
        self,
        *,
        now,
        inputs,
        integrated,
        motion,
        wheel_speed,
        wheel_available,
        learning,
        recording,
        generation,
        attitude=None,
        supports_gyro_intervals=False,
        physical_ready=True,
        transform_heading=None,
        yaw_diagnostics=(None, None),
        magnetic_rejected=False,
        magnetic_residual=None,
        magnetic_at=None,
        magnetic_at_s=None,
        now_s=None,
    ):
        db = self.imu_db
        if db is None:
            return
        if not db.active:
            self._record_before_start(
                now, inputs, integrated, wheel_speed, wheel_available, yaw_diagnostics
            )
            return
        if not recording:
            return
        if db.session != self._session:
            for stamp, details in self._before_start:
                db.put("event", stamp, "heading_before_start", details)
            self._before_start.clear()
            self._changes = HeadingChangeMonitor()
            self._previous = None
            self._session = db.session
        clock = time.monotonic() if now_s is None else now_s
        relative = self._changes.update(
            now=now,
            inputs=inputs | {
                "heading_magnetic_deg": integrated["heading_magnetic_raw_deg"],
                "heading_magnetic_timestamp": magnetic_at,
                "heading_magnetic_timestamp_s": magnetic_at_s,
                "heading_magnetic_declination_deg": integrated["heading_magnetic_declination_deg"],
            },
            position_state=integrated["gps_position_quality_state"],
            wheel_speed=wheel_speed,
            wheel_available=wheel_available,
            generation=generation,
            physical_ready=physical_ready,
            transform_heading=transform_heading,
            now_s=now_s,
        )
        source = integrated["heading_source"]
        mag_state = integrated["heading_magnetic_state"]
        gyro_state = integrated["heading_gyro_state"]
        allowed = False if magnetic_rejected else (
            True if mag_state in ("ACCEPTED", "RECOVERED") else None
        )
        prev_mag = None
        if self._previous is not None:
            prev_source, prev_mag, prev_allowed, prev_generation = self._previous
            if source != prev_source:
                db.event("source_change", previous=prev_source, current=source)
            if allowed is False and prev_allowed is not False:
                db.event("magnetic_rejection")
            if generation != prev_generation:
                db.event("calibration_reset", generation=generation)
        self._previous = (source, mag_state, allowed, generation)
        if mag_state == "RECOVERED" and prev_mag != mag_state:
            db.event("magnetic_recovery")
        estimate_at = (
            now.timestamp() - motion.gyro_age_s
            if source == "FUSED" and motion is not None else None
        )
        db.put(
            "heading",
            now.timestamp(),
            clock,
            utc_seconds(inputs["heading_gps_timestamp"]),
            inputs["heading_gps_deg"],
            None,
            utc_seconds(magnetic_at),
            integrated["heading_magnetic_raw_deg"],
            integrated["heading_magnetic_deg"],
            integrated["heading_deg"],
            source,
            integrated["heading_selection_reason"],
            mag_state,
            gyro_state,
            *yaw_diagnostics,
            None,  # Legacy error estimate.
            None,  # The selected heading is already logged in final_deg.
            estimate_at,
            None,
            None,
            motion.gravity_residual_deg if motion is not None else None,
            inputs["gps_speed"],
            inputs["gps_mode"],
            inputs["gps_hdop"],
            inputs["gps_pdop"],
            integrated["gps_position_quality_state"],
            wheel_speed,
            bool(wheel_available),
            bool(learning),
            integrated["heading_magnetic_model_used"],
            integrated["heading_magnetic_model_samples"],
            integrated.get("heading_magnetic_current_bin_samples"),
            generation,
            integrated["heading_magnetic_declination_deg"],
            bool(supports_gyro_intervals),
            allowed,
            *(attitude or (None,) * 7),
            *(
                (
                    motion.checked_epoch,
                    motion.checked_seq,
                    motion.checked_ts_ms,
                    motion.delta_heading_deg,
                    motion.delta_time_s,
                    None,  # Legacy magnetic gate prediction column.
                    magnetic_residual,
                    motion.pending_observations,
                    motion.magnetic_field_ut,
                    motion.tilt_correction_deg,
                    motion.gravity_correction_deg,
                    *(motion.gyro_bias_rad_s or (None, None, None)),
                )
                if motion is not None
                else (None,) * 14
            ),
            *relative,
        )
