from dataclasses import dataclass
from enum import IntEnum, StrEnum
from threading import Lock
from time import monotonic

from .ant_device import ANT_Device


class RadarThreat(IntEnum):
    APPROACH = 1
    FAST_APPROACH = 2


class RadarStatus(StrEnum):
    UNAVAILABLE = "unavailable"
    CLEAR = "clear"
    TARGETS = "targets"
    UNKNOWN = "unknown"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class RadarTarget:
    distance: float
    closing_speed: float
    threat: RadarThreat
    side: int


@dataclass(frozen=True, slots=True)
class RadarSnapshot:
    status: RadarStatus
    targets: tuple[RadarTarget, ...] = ()
    has_unknown_targets: bool = False
    error_code: int | None = None


RADAR_UNAVAILABLE = RadarSnapshot(RadarStatus.UNAVAILABLE)


@dataclass(frozen=True, slots=True)
class _TargetPage:
    received_at: float
    targets: tuple[RadarTarget, ...]
    has_unknown_targets: bool


class ANT_Device_Radar(ANT_Device):
    ant_config = {
        "interval": (4084,) * 3,
        "type": 0x28,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Bidirectional receive
    }
    TARGETS_A = 0x30
    TARGETS_B = 0x31
    TARGET_TIMEOUT = 2.0

    def init_runtime_state(self):
        super().init_runtime_state()
        self._target_lock = Lock()
        self._target_pages: dict[int, _TargetPage] = {}
        self._reset_session()

    def _reset_session(self):
        self._target_pages.clear()
        self._last_receive = None
        self._shutdown = False
        self._error_code = None

    def invalidate_values(self):
        with self._target_lock:
            super().invalidate_values()
            self._reset_session()
            self.last_data_timestamp = None

    def disconnect(self, isCheck=True, isChange=False):
        super().disconnect(isCheck, isChange)
        if self._closing:
            self.invalidate_values()

    def on_data(self, data):
        with self._target_lock:
            if self._closing:
                return
            now = monotonic()
            if (
                self._last_receive is not None
                and now >= self._last_receive + self.TARGET_TIMEOUT
            ):
                self._reset_session()
            self._last_receive = now
            self._handle_page(data, now)

    def _handle_page(self, data, now):
        match data[0]:
            case self.TARGETS_A | self.TARGETS_B:
                if not self._shutdown:
                    self._target_pages[data[0]] = self._decode_targets(data, now)
                    self._error_code = None
            case 0x01:
                self._shutdown = (data[1] & 0x03) in (1, 3)
                if self._shutdown or not (data[7] & 1):
                    self._target_pages.clear()
            case 0x57:
                self._target_pages.clear()
                self._error_code = data[3]
            case 0x50 | 0x51:
                self.set_common_info_page(data)
            case 0x52:
                self.set_battery_page(data, self.values)

    @staticmethod
    def _decode_targets(data, now):
        ranges = int.from_bytes(data[3:6], "little")
        speeds = int.from_bytes(data[6:8], "little")
        targets = []
        unknown = False
        for index in range(4):
            threat = (data[1] >> (2 * index)) & 0x03
            if threat == 0:
                continue
            if threat == 3:
                unknown = True
                continue
            targets.append(
                RadarTarget(
                    distance=((ranges >> (6 * index)) & 0x3F) * 3.125,
                    closing_speed=((speeds >> (4 * index)) & 0x0F) * 3.04,
                    threat=RadarThreat(threat),
                    side=(data[2] >> (2 * index)) & 0x03,
                )
            )
        return _TargetPage(now, tuple(targets), unknown)

    def get_snapshot(self):
        with self._target_lock:
            now = monotonic()
            if (
                self._closing
                or self._shutdown
                or self._last_receive is None
                or now >= self._last_receive + self.TARGET_TIMEOUT
            ):
                return RADAR_UNAVAILABLE
            if self._error_code is not None:
                return RadarSnapshot(RadarStatus.ERROR, error_code=self._error_code)
            fresh = {
                number: page
                for number, page in self._target_pages.items()
                if now < page.received_at + self.TARGET_TIMEOUT
            }
            targets = tuple(
                target for page in fresh.values() for target in page.targets
            )
            unknown = any(page.has_unknown_targets for page in fresh.values())
            if targets:
                return RadarSnapshot(RadarStatus.TARGETS, targets, unknown)
            if unknown:
                return RadarSnapshot(RadarStatus.UNKNOWN)
            if self.TARGETS_A in fresh:
                return RadarSnapshot(RadarStatus.CLEAR)
            return RADAR_UNAVAILABLE
