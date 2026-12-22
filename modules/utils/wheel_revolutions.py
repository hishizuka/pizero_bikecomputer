from collections import deque
from dataclasses import dataclass

from modules.utils.sensor_clock import ShortWindowClockFreshness

_WHEEL_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class InterpolatedWheelRevs:
    revs: float
    segment_id: int
    mode: str


class WheelRevolutionTracker:
    """Track accepted wheel revolutions for the selected speed sensor."""

    MAX_CLOCK_ERROR_S = 2.0
    MIN_STOP_S = 2.5

    def __init__(self, selected_source_fn):
        """Accept a selector returning (protocol_source, device_key) or None."""
        self._selected_source = selected_source_fn
        self._history = deque(maxlen=512)
        self._edges = deque(maxlen=512)
        self._clock = ShortWindowClockFreshness()
        self._clear_edges()
        self._connection = None
        self._segment_id = 0
        self.last_packet_at_s = None
        self.last_rev_change_at_s = None

    def record(
        self, protocol_source, device_key, connection_epoch, received_at_s, rev_delta,
        *, reset_baseline=False,
        event_time_raw=None, event_time_hz=1024.0, event_time_modulus=65536,
    ):
        source = protocol_source, device_key
        if source != self._selected_source():
            return
        connection = (*source, connection_epoch)
        last = self.last_packet_at_s
        elapsed = received_at_s - last if last is not None else _WHEEL_TIMEOUT_S
        if self._connection != connection or elapsed < 0:
            self._history.clear()
        restart = reset_baseline or not (self._history and elapsed < _WHEEL_TIMEOUT_S)
        if restart or event_time_raw is None:
            self._clear_edges()
        if restart:
            self._segment_id += 1
            cumulative_revs = 0
        else:
            cumulative_revs = self._history[-1][1] + rev_delta
        if restart or rev_delta > 0:
            self.last_rev_change_at_s = received_at_s
        self._connection = connection
        self.last_packet_at_s = received_at_s
        self._history.append((received_at_s, cumulative_revs, self._segment_id))

        if event_time_raw is None:
            return
        if self._edges and rev_delta <= 0:
            self._zero_at = received_at_s
            return
        self._record_edge(
            received_at_s, cumulative_revs, event_time_raw,
            event_time_hz, event_time_modulus,
        )

    def _clear_edges(self):
        self._edges.clear()
        self._zero_at = None
        self._rev_period = 0.0
        self._clock.reset()

    def _stopped(self, elapsed):
        return self._zero_at is not None and elapsed > max(
            self.MIN_STOP_S, 3 * self._rev_period
        )

    def _record_edge(self, received, revs, raw, hz, modulus):
        if not self._edges:
            self._sensor_s = raw / hz
        else:
            elapsed = received - self._edge_received
            period = modulus / hz
            delta = (raw - self._raw) / hz
            delta += round((elapsed - delta) / period) * period
            if delta <= 0 or abs(delta - elapsed) > self.MAX_CLOCK_ERROR_S:
                self._clock.reset()
                self._sensor_s = raw / hz
            else:
                self._sensor_s += delta
        edge = self._clock.observe(
            epoch=self._segment_id, source_s=self._sensor_s, received_at=received
        )
        if self._edges and edge <= self._edges[-1][0]:
            # Restart interpolation without losing the cumulative packet count.
            self._clear_edges()
            self._sensor_s = raw / hz
            edge = self._clock.observe(
                epoch=self._segment_id, source_s=self._sensor_s, received_at=received
            )
        if self._edges:
            prev, prev_revs, _ = self._edges[-1]
            if self._stopped(edge - prev):
                if self._zero_at >= edge:
                    # A restart cannot precede the last confirmed stationary packet.
                    self._clock.reset()
                    edge = self._clock.observe(
                        epoch=self._segment_id, source_s=self._sensor_s,
                        received_at=received,
                    )
                if prev < self._zero_at < edge:
                    self._edges.append((self._zero_at, prev_revs, self._segment_id))
                self._rev_period = 0.0
            else:
                self._rev_period = (edge - prev) / (revs - prev_revs)
        self._raw = raw
        self._edge_received = received
        self._zero_at = None
        self._edges.append((edge, revs, self._segment_id))

    def _source_selected(self):
        connection = self._connection
        return connection is not None and connection[:2] == self._selected_source()

    def interpolated_revs_at(self, t_s) -> InterpolatedWheelRevs | None:
        if self._edges and self._source_selected():
            right = None
            for edge, revs, segment in reversed(self._edges):
                if edge < t_s or (edge == t_s and edge == self._edges[0][0]):
                    if right is None:
                        stopped = (
                            self._zero_at is not None and t_s <= self._zero_at
                            and self._stopped(self._zero_at - edge)
                        )
                        mode = "stopped" if stopped else "step"
                        return InterpolatedWheelRevs(float(revs), segment, mode)
                    end, total = right
                    if end <= edge:
                        break
                    if total == revs:
                        return InterpolatedWheelRevs(float(revs), segment, "stopped")
                    fraction = (t_s - edge) / (end - edge)
                    return InterpolatedWheelRevs(
                        revs + (total - revs) * fraction, segment, "interpolated"
                    )
                right = edge, revs
        step = self.revs_at(t_s)
        if step is not None:
            return InterpolatedWheelRevs(float(step[0]), step[1], "step")
        return None

    def on_source_disconnected(self, protocol_source=None, device_key=None):
        if self._connection is None:
            return
        source, key, _ = self._connection
        if (protocol_source is None or protocol_source == source) and (
            device_key is None or device_key == key
        ):
            self._connection = None
            self.last_packet_at_s = None
            self.last_rev_change_at_s = None
            self._history.clear()
            self._clear_edges()

    def is_packet_recent(self, now_s, timeout_s=_WHEEL_TIMEOUT_S) -> bool:
        return (
            self.last_packet_at_s is not None
            and self._source_selected()
            and 0 <= now_s - self.last_packet_at_s < timeout_s
        )

    def revs_at(self, t_s) -> tuple[int, int] | None:
        """Return the latest recorded step at or before the requested time."""
        if self._source_selected():
            for received_at_s, revs, segment_id in reversed(self._history):
                if received_at_s <= t_s:
                    return revs, segment_id
        return None

    def latest_revolution_at(self) -> float | None:
        return self.last_rev_change_at_s if self._source_selected() else None

    def reset(self):
        self.on_source_disconnected()
        self._segment_id += 1
