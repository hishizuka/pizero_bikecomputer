import math
from collections import defaultdict, deque
from dataclasses import dataclass
from statistics import median, quantiles

from . import is_finite_number, round_half_away_from_zero
from .geo import get_angle_difference
from .gps_position_quality import GPSPositionQualityState

MIN_SPEED_MPS = 5.0
MAX_WHEEL_AGE_S = 1.5
MAX_GPS_AGE_S = 1.85
MAX_SAMPLE_GAP_S = 1.5
MAX_SPEED_CHANGE_MPS = 0.3
MAX_ADJACENT_HEADING_CHANGE_DEG = 2.0
MAX_HEADING_DEVIATION_DEG = 3.0
MAX_GPS_SPEED_ACCURACY_MPS = 0.3
WINDOW_SAMPLES = 7
MIN_SAMPLES = 600
MAX_IQR = 0.02
MIN_RATIO = 0.95
MAX_RATIO = 1.05
MIN_CHANGE_MM = 2


@dataclass(frozen=True, slots=True)
class _Observation:
    route: str
    time_s: float
    wheel_speed: float
    gps_speed: float
    gps_heading: float


class WheelCircumferenceEstimator:
    def __init__(self):
        self._ratios = defaultdict(list)
        self._window = deque(maxlen=WINDOW_SAMPLES)
        self.reset()

    def pause(self):
        self._window.clear()

    def reset(self):
        self.pause()
        self._ratios.clear()
        self._current_mm = None
        self.status = "collecting"

    def collect(
        self,
        route,
        wheel_speed,
        wheel_age,
        gps_speed,
        gps_mode,
        gps_quality,
        gps_heading,
        gps_speed_acc,
        *,
        current_mm,
        now_s,
        gps_age,
    ):
        if self.status == "done":
            return
        if self._current_mm != current_mm:
            # Ratios collected with different wheel sizes cannot be combined.
            self._ratios.clear()
            self.pause()
            self._current_mm = current_mm
        if (
            wheel_age is None
            or not 0 <= wheel_age <= MAX_WHEEL_AGE_S
            or gps_age is None
            or not 0 <= gps_age <= MAX_GPS_AGE_S
            or gps_mode != 3
            or gps_quality != GPSPositionQualityState.ACCEPTED
            or not is_finite_number(wheel_speed)
            or not is_finite_number(gps_speed)
            or not is_finite_number(gps_heading)
            or min(wheel_speed, gps_speed) < MIN_SPEED_MPS
            or (
                gps_speed_acc is not None
                and not math.isnan(gps_speed_acc)
                and not 0 <= gps_speed_acc <= MAX_GPS_SPEED_ACCURACY_MPS
            )
        ):
            self.pause()
            return

        window = self._window
        if window and (
            window[-1].route != route
            or not 0 < now_s - window[-1].time_s <= MAX_SAMPLE_GAP_S
        ):
            self.pause()
        window.append(_Observation(route, now_s, wheel_speed, gps_speed, gps_heading))
        if len(window) < WINDOW_SAMPLES:
            return

        # Wait for three observations after the candidate before accepting it.
        center_index = WINDOW_SAMPLES // 2
        center = window[center_index]
        previous = window[center_index - 1]
        if (
            not previous.wheel_speed - MAX_SPEED_CHANGE_MPS
            < center.wheel_speed
            < previous.wheel_speed + MAX_SPEED_CHANGE_MPS
            or abs(get_angle_difference(center.gps_heading, previous.gps_heading))
            >= MAX_ADJACENT_HEADING_CHANGE_DEG
            or any(
                not center.wheel_speed - MAX_SPEED_CHANGE_MPS
                <= point.wheel_speed <= center.wheel_speed + MAX_SPEED_CHANGE_MPS
                or not center.gps_speed - MAX_SPEED_CHANGE_MPS
                <= point.gps_speed <= center.gps_speed + MAX_SPEED_CHANGE_MPS
                or abs(get_angle_difference(point.gps_heading, center.gps_heading))
                > MAX_HEADING_DEVIATION_DEG
                for point in window
            )
        ):
            return
        ratios = self._ratios[route]
        ratios.append(float(center.gps_speed / center.wheel_speed))
        if len(ratios) < MIN_SAMPLES:
            return

        # The first route to reach the threshold has the most samples.
        result = self._estimate(route, ratios, current_mm)
        self.status = "retry" if result["retry"] else "done"
        self._ratios.clear()
        self.pause()
        return result

    def _estimate(self, route, ratios, current_mm):
        ratio = median(ratios)
        q1, _, q3 = quantiles(ratios, method="inclusive")
        iqr = q3 - q1

        new_mm = None
        if iqr > MAX_IQR and not math.isclose(iqr, MAX_IQR, rel_tol=1e-14):
            reason = "iqr_too_wide"
        elif not MIN_RATIO <= ratio <= MAX_RATIO:
            reason = "median_out_of_range"
        else:
            new_mm = round_half_away_from_zero(current_mm * ratio)
            reason = (
                "updated"
                if abs(new_mm - current_mm) >= MIN_CHANGE_MM
                else "change_too_small"
            )
        return dict(
            route=route,
            count=len(ratios),
            median=ratio,
            iqr=iqr,
            current_mm=current_mm,
            new_mm=new_mm,
            reason=reason,
            retry=new_mm is None and self.status == "collecting",
        )
