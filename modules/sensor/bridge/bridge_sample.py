"""Timestamped observations shared by Android and external sensor bridges."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import time

from modules.app_logger import app_logger
from .ndjson import BridgeProtocolError, NDJSONBridge


@dataclass(frozen=True)
class BridgeSample:
    kind: str
    source_id: str
    stream_epoch: int
    seq: int
    clock_id: str
    backend: str
    measured_at_ns: int
    source_sent_at_ns: int
    values: dict
    quality: dict
    received_at: float
    received_datetime: datetime
    received_monotonic: float | None = None

    def age(self, *, now_boottime: float | None = None):
        now = _now() if now_boottime is None else now_boottime
        return (
            (self.source_sent_at_ns - self.measured_at_ns) / 1e9
            + now
            - self.received_at
        )

    def freshness_ref_monotonic(self, *, now_boottime: float, now_monotonic: float) -> float:
        """Map BOOTTIME-based sample age onto the host monotonic clock explicitly."""
        return now_monotonic - max(0.0, self.age(now_boottime=now_boottime))

    @property
    def timestamp(self):
        return self.received_datetime - timedelta(
            seconds=(self.source_sent_at_ns - self.measured_at_ns) / 1e9
        )


def _now():
    # BOOTTIME includes suspend, matching Android elapsed realtime semantics.
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def clock_snapshot(monotonic_fn=None) -> tuple[float, float]:
    """Capture paired (boottime_s, monotonic_s) so suspend deltas stay explicit."""
    return _now(), (time.monotonic() if monotonic_fn is None else monotonic_fn())


class SampleBridge(NDJSONBridge):
    SAMPLE_KINDS = ()

    def __init__(self, *, subscriptions=(), period_ms=1000, **endpoint):
        super().__init__(**endpoint)
        self.subscriptions = subscriptions
        self.period_ms = period_ms
        self.period_override_ms = None
        self.samples = {}
        self.invalid_samples = 0
        self.subscription_error = None
        self._subscription_task = None

    def latest(self, kind, max_age):
        if self.sample_state(kind, max_age) != "available":
            return None
        return self.samples[kind]

    def sample_state(self, kind, max_age):
        if not self.connected.is_set():
            return "disconnected"
        capability = self.capabilities.get(kind)
        if not isinstance(capability, dict):
            return "unknown"
        if capability.get("present") is False:
            return "not_present"
        if capability.get("implemented") is False:
            return "not_implemented"
        if capability.get("permission") in ("denied", "unknown"):
            return "permission_" + capability["permission"]
        if capability.get("state") in (
            "disconnected",
            "error",
            "unavailable",
            "stopped",
        ):
            return capability["state"]
        sample = self.samples.get(kind)
        if sample is None:
            return "waiting"
        if capability.get("source_id", sample.source_id) != sample.source_id:
            return "source_changed"
        if sample.quality.get("valid") is False:
            return "invalid"
        if sample.age() > max_age:
            return "stale"
        return "available"

    def _on_connected(self):
        if self.subscriptions:
            self._subscription_task = asyncio.create_task(self._subscribe())

    def _receive_event(self, message):
        if message["feature"] == "sample":
            self._receive_sample(message["data"])
        elif message["feature"] == "capabilities":
            for kind in tuple(self.samples):
                if self.latest(kind, math.inf) is None:
                    del self.samples[kind]

    def set_period_override(self, period_ms: int | None) -> asyncio.Task[None] | None:
        self.period_override_ms = period_ms
        if not self.connected.is_set():
            return None
        if self._subscription_task is None or self._subscription_task.done():
            self._subscription_task = asyncio.create_task(self._subscribe())
        return self._subscription_task

    async def _subscribe(self):
        while True:
            period_ms = self.period_override_ms or self.period_ms
            await self._subscribe_period(period_ms)
            # Apply changes made while the request was in flight in the same task.
            if period_ms == (self.period_override_ms or self.period_ms):
                return

    async def _subscribe_period(self, period_ms):
        params = {
            "kinds": [kind for kind in self.subscriptions if kind in self.capabilities],
            "period_ms": period_ms,
        }
        try:
            try:
                await self.request("subscribe", params)
            except TimeoutError:
                # Subscribing again replaces the same selection on the peer.
                await self.request("subscribe", params)
            self.subscription_error = None
        except (ConnectionError, BridgeProtocolError, TimeoutError) as error:
            self.subscription_error = type(error).__name__
            app_logger.warning(
                "Bridge subscription failed (%s)", self.subscription_error
            )

    def _receive_sample(self, data):
        try:
            if (
                not isinstance(data, dict)
                or data["session_id"] != self.session_id
                or data["kind"] not in self.SAMPLE_KINDS
            ):
                raise ValueError
            for key in ("source_id", "clock_id", "backend"):
                if not isinstance(data[key], str) or not data[key]:
                    raise ValueError
            for key in ("stream_epoch", "seq", "measured_at_ns", "source_sent_at_ns"):
                if type(data[key]) is not int or not 0 <= data[key] <= 2**63 - 1:
                    raise ValueError
            if (
                data["source_sent_at_ns"] < data["measured_at_ns"]
                or not isinstance(data["values"], dict)
                or not isinstance(data["quality"], dict)
            ):
                raise ValueError
            received_at, received_monotonic = clock_snapshot()
            sample = BridgeSample(
                data["kind"],
                data["source_id"],
                data["stream_epoch"],
                data["seq"],
                data["clock_id"],
                data["backend"],
                data["measured_at_ns"],
                data["source_sent_at_ns"],
                data["values"],
                data["quality"],
                received_at,
                datetime.now(),
                received_monotonic,
            )
            capability = self.capabilities.get(sample.kind, {})
            if not isinstance(capability, dict):
                raise ValueError
            if capability.get("source_id", sample.source_id) != sample.source_id:
                raise ValueError
            previous = self.samples.get(sample.kind)
            if previous is not None:
                if (
                    sample.source_id != previous.source_id
                    or sample.clock_id != previous.clock_id
                    or sample.stream_epoch < previous.stream_epoch
                ):
                    raise ValueError
                if sample.stream_epoch == previous.stream_epoch and (
                    sample.seq <= previous.seq
                    or sample.measured_at_ns < previous.measured_at_ns
                ):
                    return
            self.samples[sample.kind] = sample
            return sample
        except (KeyError, TypeError, ValueError):
            self.invalid_samples += 1

    async def _clear_state(self):
        await super()._clear_state()
        self.samples.clear()
        self.subscription_error = None
        if self._subscription_task is not None:
            self._subscription_task.cancel()
            await asyncio.gather(self._subscription_task, return_exceptions=True)
            self._subscription_task = None


class ChannelEventBridge(SampleBridge):
    """Dispatch validated samples and ordered channel events on one IPC connection."""

    EVENT_PREFIXES = ("ble.", "gb.")
    EVENT_FEATURES = ("ble.notification", "ble.state", "gb.rx", "gb.state")
    MAX_EVENT_AGE_NS = 3_000_000_000

    def __init__(self, **endpoint):
        super().__init__(**endpoint)
        self.listeners = set()
        self._last_seq = 0

    def _on_connected(self):
        super()._on_connected()
        self._last_seq = 0
        self._notify("connected", {})

    def _notify(self, feature, data):
        for listener in tuple(self.listeners):
            listener(feature, data)

    def _receive_sample(self, data):
        sample = super()._receive_sample(data)
        if sample is not None:
            self._notify("sample", sample)
        return sample

    def _validate_channel_event(self, feature, data):
        if feature in ("ble.notification", "gb.rx"):
            if len(bytes.fromhex(data["payload"])) > 512:
                raise ValueError
            if feature == "ble.notification" and not isinstance(
                data["characteristic"], str
            ):
                raise ValueError
        return data["connection_id"]

    def _receive_event(self, message):
        feature, data = message["feature"], message["data"]
        if not feature.startswith(self.EVENT_PREFIXES):
            return super()._receive_event(message)
        try:
            if (
                feature not in self.EVENT_FEATURES
                or not isinstance(data, dict)
                or data["session_id"] != self.session_id
            ):
                raise ValueError
            for key in ("seq", "measured_at_ns", "source_sent_at_ns"):
                if type(data[key]) is not int or not 0 <= data[key] < 2**63:
                    raise ValueError
            if data["seq"] <= self._last_seq:
                return
            if (
                data["seq"] != self._last_seq + 1
                or not isinstance(data["clock_id"], str)
                or not data["clock_id"]
            ):
                raise ValueError
            age = data["source_sent_at_ns"] - data["measured_at_ns"]
            if not 0 <= age <= self.MAX_EVENT_AGE_NS:
                raise ValueError
            identity = self._validate_channel_event(feature, data)
            if not isinstance(identity, str) or not identity:
                raise ValueError
            self._last_seq = data["seq"]
        except (KeyError, TypeError, ValueError) as error:
            raise BridgeProtocolError("Invalid channel event") from error
        self._notify(feature, data)

    async def _clear_state(self):
        await super()._clear_state()
        self._last_seq = 0
        self._notify("disconnected", {})
