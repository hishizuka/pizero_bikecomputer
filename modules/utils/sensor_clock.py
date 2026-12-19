"""Short-window monotonic freshness estimation for sensor clocks.

Computes a per-sample host monotonic freshness reference from a sliding window
of ``received_at - source_s`` offsets within a single clock epoch. Keeps clock
rate drift bounded to ``drift * window_s`` without requiring per-device rate
constants or long-horizon clock models.
"""

from collections import deque
from collections.abc import Callable
import math

G_FRESHNESS_WINDOW_S = 10.0


class ShortWindowClockFreshness:
    """Track the recent minimum receipt-minus-source offset for one sensor clock."""

    def __init__(
        self,
        *,
        window_s: float = G_FRESHNESS_WINDOW_S,
        clock_id: str | None = None,
        on_reset: Callable[[str, object, float | None], None] | None = None,
    ):
        self._window_s = float(window_s)
        self._clock_id = clock_id
        self._on_reset = on_reset
        self._epoch = None
        self._last_received_at: float | None = None
        self._last_source_by_stream: dict[object, float] = {}
        # Monotonic queue of (received_at, offset) with strictly increasing offsets.
        self._min_queue: deque[tuple[float, float]] = deque()

    @property
    def clock_id(self) -> str | None:
        return self._clock_id

    @property
    def window_s(self) -> float:
        return self._window_s

    @property
    def min_offset_s(self) -> float | None:
        return self._min_queue[0][1] if self._min_queue else None

    def reset(
        self,
        *,
        reason: str | None = None,
        epoch=None,
        received_at: float | None = None,
    ):
        had_state = bool(self._min_queue)
        self._min_queue.clear()
        self._last_source_by_stream.clear()
        self._last_received_at = None
        self._epoch = None
        if had_state and reason is not None and self._on_reset is not None:
            self._on_reset(reason, epoch, received_at)

    def observe(
        self,
        *,
        epoch,
        source_s: float,
        received_at: float,
        stream: object = None,
    ) -> float | None:
        """Observe one real sensor sample once and return its freshness reference.

        Returns a host monotonic timestamp ``source_s + min_offset`` that is
        always ``<= received_at``, or ``None`` for non-finite timestamps.
        """
        if not (math.isfinite(source_s) and math.isfinite(received_at)):
            return None

        last_received_at = self._last_received_at
        last_source_s = self._last_source_by_stream.get(stream)
        reason = None
        if self._epoch is not None and epoch != self._epoch:
            reason = "epoch_change"
        elif last_received_at is not None and received_at < last_received_at:
            reason = "host_regression"
        elif (
            last_received_at is not None
            and received_at - last_received_at > self._window_s
        ):
            reason = "gap"
        elif last_source_s is not None and source_s < last_source_s:
            reason = "source_regression"

        if reason is not None:
            self.reset(reason=reason, epoch=epoch, received_at=received_at)

        self._epoch = epoch
        self._last_received_at = received_at
        self._last_source_by_stream[stream] = source_s

        offset = received_at - source_s
        queue = self._min_queue
        while queue and queue[-1][1] >= offset:
            queue.pop()
        queue.append((received_at, offset))
        cutoff = received_at - self._window_s
        while queue and queue[0][0] < cutoff:
            queue.popleft()
        # Clamp to received_at to guard against IEEE-754 rounding when min_offset == offset.
        return min(received_at, source_s + queue[0][1])
