from collections import deque
from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class GradeUpdate:
    grade: float
    glide: float
    alt_step: float
    dist_step: float
    updated: bool


_EMPTY_UPDATE = GradeUpdate(math.nan, math.nan, 0.0, 0.0, False)


@dataclass(frozen=True, slots=True)
class _Endpoint:
    time_s: float
    alt_m: float
    baro_epoch: int | None
    revs: int = 0
    wheel_segment: int | None = None


class AlignedGradeEstimator:
    """Estimate grade and glide from successive distance and altitude endpoints."""

    def __init__(
        self,
        *,
        min_steps: int = 5,
        min_distance_m: float = 0.0,
        min_duration_s: float = 0.0,
        max_gap_s: float = 5.0,
        maxlen: int = 64,
    ):
        self.min_steps = min_steps
        self.min_distance_m = min_distance_m
        self.min_duration_s = min_duration_s
        self.max_gap_s = max_gap_s
        self._window = deque(maxlen=maxlen)
        self.reset()

    def reset(self):
        self._source = None
        self._start_interval(None)

    def _prepare(self, now_s, running, stopped, source):
        if not running or stopped:
            self.reset()
            return False
        if self._source != source:
            self.reset()
            self._source = source
        if self._endpoint is not None and now_s - self._endpoint.time_s > self.max_gap_s:
            self.reset()
            return False
        return True

    def _start_interval(self, endpoint):
        self._window.clear()
        self._held = _EMPTY_UPDATE
        self._endpoint = endpoint
        return self._held

    def _append_interval(self, end, distance, conv_grade, *, is_wheel_source):
        start = self._endpoint
        altitude = end.alt_m - start.alt_m
        self._window.append((end.time_s - start.time_s, distance, altitude))
        self._endpoint = end

        sum_dt = sum_dist = sum_alt = 0.0
        for n, (dt, dist, alt) in enumerate(reversed(self._window), 1):
            sum_dt += dt
            sum_dist += dist
            sum_alt += alt
            if (
                n >= self.min_steps
                and sum_dist >= self.min_distance_m
                and sum_dt >= self.min_duration_s
            ):
                break
        x = math.sqrt(abs(sum_dist**2 - sum_alt**2)) if is_wheel_source else sum_dist
        grade = conv_grade(100 * sum_alt / x) if x > 0 else math.nan
        glide = int(round(-x / sum_alt)) if sum_alt != 0 else math.nan
        self._held = GradeUpdate(grade, glide, 0.0, 0.0, False)
        return GradeUpdate(grade, glide, altitude, distance, True)

    def update_wheel(
        self,
        *,
        now_s,
        running,
        stopped,
        distance_source,
        wheel_revs_at,
        latest_wheel_rev_at,
        wheel_circumference,
        baro_latest,
        baro_alt_at,
        conv_grade,
    ) -> GradeUpdate:
        if baro_latest is None or latest_wheel_rev_at is None:
            self.reset()
            return self._held
        if not self._prepare(now_s, running, stopped, (distance_source, True)):
            return self._held

        t_end = min(latest_wheel_rev_at, baro_latest[0])
        wheel = wheel_revs_at(t_end)
        baro = baro_alt_at(t_end, epoch=baro_latest[2])
        if wheel is None or baro is None:
            return self._held
        revs, segment = wheel
        altitude, epoch = baro
        end = _Endpoint(t_end, altitude, epoch, revs, segment)
        start = self._endpoint
        if (
            start is None
            or (segment, epoch) != (start.wheel_segment, start.baro_epoch)
            or revs < start.revs
            or t_end < start.time_s
        ):
            return self._start_interval(end)
        # Keep both coordinates anchored until a new revolution closes the interval.
        if revs == start.revs or t_end == start.time_s:
            return self._held
        distance = (revs - start.revs) * wheel_circumference
        return self._append_interval(end, distance, conv_grade, is_wheel_source=True)

    def update_step_distance(
        self,
        *,
        now_s,
        running,
        stopped,
        distance_source,
        distance_step,
        dist_time_s,
        baro_latest,
        baro_alt_at,
        fallback_alt,
        conv_grade,
        is_wheel_source=False,
    ) -> GradeUpdate:
        if not self._prepare(now_s, running, stopped, (distance_source, False)):
            return self._held

        epoch = baro_latest[2] if baro_latest is not None else None
        start = self._endpoint
        if start is not None and (
            epoch != start.baro_epoch or dist_time_s < start.time_s
        ):
            self._start_interval(None)
            start = None
        if start is not None and (not distance_step > 0 or dist_time_s == start.time_s):
            return self._held

        if baro_latest is None:
            if not math.isfinite(fallback_alt):
                return self._held
            altitude = fallback_alt
        else:
            baro = baro_alt_at(dist_time_s, epoch=epoch)
            if baro is None:
                return self._held
            altitude, epoch = baro
        end = _Endpoint(dist_time_s, altitude, epoch)
        if start is None:
            return self._start_interval(end)
        return self._append_interval(
            end, distance_step, conv_grade, is_wheel_source=is_wheel_source
        )
