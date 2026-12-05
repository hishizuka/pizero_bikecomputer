import math
from collections import defaultdict
from statistics import quantiles

from . import is_finite_number, round_half_away_from_zero
from .gps_position_quality import GPSPositionQualityState
from .straight_motion import StraightMotion

MAX_WHEEL_AGE_S = 1.5
MAX_GPS_AGE_S = 1.85
MAX_GPS_SPEED_ACCURACY_MPS = 0.3
MIN_SAMPLES = 600
MAX_IQR = 0.02
MIN_RATIO = 0.95
MAX_RATIO = 1.05
MIN_CHANGE_MM = 2


class WheelCircumferenceEstimator:
    def __init__(self):
        self._ratios = defaultdict(list)
        self._straight_motion = StraightMotion()
        self.reset()

    def pause(self):
        self._straight_motion.reset()
        self._route = None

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
            or (
                gps_speed_acc is not None
                and not math.isnan(gps_speed_acc)
                and not 0 <= gps_speed_acc <= MAX_GPS_SPEED_ACCURACY_MPS
            )
        ):
            self.pause()
            return

        if self._route != route:
            self.pause()
            self._route = route
        window = self._straight_motion.update(
            wheel_speed, gps_speed, gps_heading, now_s
        )
        if window is None:
            return
        ratios = self._ratios[route]
        ratios.append(float(window.gps_speed / window.wheel_speed))
        if len(ratios) < MIN_SAMPLES:
            return

        # The first route to reach the threshold has the most samples.
        result = self._estimate(route, ratios, current_mm)
        self.status = "retry" if result["retry"] else "done"
        self._ratios.clear()
        self.pause()
        return result

    def _estimate(self, route, ratios, current_mm):
        q1, ratio, q3 = quantiles(ratios, method="inclusive")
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
