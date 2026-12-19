from collections import deque

_WHEEL_TIMEOUT_S = 5.0


class WheelRevolutionTracker:
    """Track accepted wheel revolutions for the selected speed sensor."""

    def __init__(self, selected_source_fn):
        """Accept a selector returning (protocol_source, device_key) or None."""
        self._selected_source = selected_source_fn
        self._history = deque(maxlen=512)
        self._connection = None
        self._segment_id = 0
        self.last_packet_at_s = None
        self.last_rev_change_at_s = None

    def record(
        self, protocol_source, device_key, connection_epoch, received_at_s, rev_delta,
        *, reset_baseline=False,
    ):
        source = protocol_source, device_key
        if source != self._selected_source():
            return
        connection = (*source, connection_epoch)
        previous_at = self.last_packet_at_s
        elapsed = (
            received_at_s - previous_at if previous_at is not None else _WHEEL_TIMEOUT_S
        )
        new_connection = self._connection != connection
        if new_connection or elapsed < 0:
            self._history.clear()
        if reset_baseline or new_connection or not 0 <= elapsed < _WHEEL_TIMEOUT_S:
            self._segment_id += 1
            cumulative_revs = 0
            self.last_rev_change_at_s = received_at_s
        else:
            cumulative_revs = self._history[-1][1] + rev_delta
            if rev_delta > 0:
                self.last_rev_change_at_s = received_at_s
        self._connection = connection
        self.last_packet_at_s = received_at_s
        self._history.append((received_at_s, cumulative_revs, self._segment_id))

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

    def is_packet_recent(self, now_s, timeout_s=_WHEEL_TIMEOUT_S) -> bool:
        return (
            self.last_packet_at_s is not None
            and self._connection[:2] == self._selected_source()
            and 0 <= now_s - self.last_packet_at_s < timeout_s
        )

    def revs_at(self, t_s) -> tuple[int, int] | None:
        """Return the latest recorded step at or before the requested time."""
        if self._connection is not None and self._connection[:2] == self._selected_source():
            for received_at_s, revs, segment_id in reversed(self._history):
                if received_at_s <= t_s:
                    return revs, segment_id
        return None

    def latest_revolution_at(self) -> float | None:
        if self._connection is not None and self._connection[:2] == self._selected_source():
            return self.last_rev_change_at_s
        return None

    def reset(self):
        self.on_source_disconnected()
        self._segment_id += 1
