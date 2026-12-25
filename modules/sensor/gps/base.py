import abc
import asyncio
import time as time_module
from collections import deque
from dataclasses import replace
from datetime import datetime, time

import numpy as np

from modules.app_logger import app_logger
from modules.sensor.sensor import Sensor
from modules.utils.sensor_samples import SpeedSample
from modules.utils.geo import calc_azimuth, get_dist_on_earth
from modules.utils.gps_position_quality import CoordinateSpikeFilter
from modules.utils.heading_resync import HeadingResyncFix
from modules.utils.time import is_recording_active, set_time, set_timezone

USED_SAT_CUTOFF = 3
HDOP_CUTOFF_MODERATE = 10.0
HDOP_CUTOFF_FAIR = 20.0

NMEA_MODE_UNKNOWN = 0
NMEA_MODE_NO_FIX = 1
NMEA_MODE_2D = 2
NMEA_MODE_3D = 3


class AbstractSensorGPS(Sensor, metaclass=abc.ABCMeta):
    G_HEADING_FIX_QUEUE_SIZE = 64
    elements = [
        "lat",
        "lon",
        "alt",
        "raw_lat",
        "raw_lon",
        "raw_alt",
        "position_basic_valid",
        "pre_lat",
        "pre_lon",
        "pre_alt",
        "pre_heading_gps_deg",
        "speed",
        "heading_gps_deg",
        "heading_gps_timestamp",
        "used_sats",
        "total_sats",
        "used_sats_str",
        "epx",
        "epy",
        "epv",
        "head_acc",
        "speed_acc",
        "pdop",
        "hdop",
        "vdop",
        "time",
        "utctime",
        "mode",
        "status",
    ]
    # status:
    #    0=Unknown,
    #    1=Normal,
    #    2=DGPS,
    #    3=RTK Fixed,
    #    4=RTK Floating,
    #    5=DR,
    #    6=GNSSDR,
    #    7=Time (surveyed),
    #    8=Simulated,
    #    9=P(Y)

    is_time_modified = False
    is_fixed = False
    is_altitude_modified = False
    course_index_check = []
    azimuth_cutoff = [0, 360]
    datetime_format = "%Y/%m/%d %H:%M:%S +0000"

    NULL_VALUE = None

    valid_cutoff_dof = (99.0, 99.0, 99.0)

    quit_status = False
    imu_db = None
    _TIME_SYNC_RETRY_SEC = 10.0
    _RECORDING_INITIAL_SYNC_THRESHOLD_S = 2.0

    @property
    def is_real(self):
        return True  # only dummy is not a real GPS

    @property
    def is_utc_ready(self) -> bool:
        """Whether the logger can use the system clock to restore elapsed time."""
        return self.is_time_modified or self._utc_time_confirmed

    def sensor_init(self):
        self._heading_resync_fixes = deque(maxlen=self.G_HEADING_FIX_QUEUE_SIZE)
        self._heading_queue_overflowed = False
        self._heading_fix_sequence = 0
        self._heading_fix_keys = {}
        self._f1_fix_keys = {}
        self._gnss_fix_ids = {}
        self._gnss_connection_epoch = -1  # The initial reset starts epoch zero.
        self._gnss_fix_counter = 0
        self._utc_time_received_at = None
        self._utc_time_source = None
        self.on_gnss_fix_received = None
        self.on_gnss_fix_quality_eval = None
        self._coordinate_spikes = CoordinateSpikeFilter()
        self.reset()
        self._utc_time_task = None
        self._utc_time_pending = None
        self._utc_time_event = None
        self._utc_time_loop = None
        self._utc_time_confirmed = False
        self._time_sync_next_allowed = 0.0

        for element in self.elements:
            self.values[element] = np.nan
        self.values["heading_gps_timestamp_s"] = None
        self.values["heading_gps_fix_id"] = None
        self.values["timestamp_s"] = None
        self.values["gnss_fix_id"] = None
        self.values["gnss_fix_received_at_s"] = None
        self.values["gnss_fix_time_s"] = None
        self.values["gnss_fix_source"] = None
        self.values["gnss_receiver_fix_id"] = None

        self.azimuth_cutoff = [
            self.config.G_GPS_AZIMUTH_CUTOFF,
            360 - self.config.G_GPS_AZIMUTH_CUTOFF,
        ]
        self.config.G_DUMMY_POS_X = self.config.state.get_value(
            "pos_lon", self.config.G_DUMMY_POS_X
        )
        self.config.G_DUMMY_POS_Y = self.config.state.get_value(
            "pos_lat", self.config.G_DUMMY_POS_Y
        )

    def reset(self):
        self.values["distance"] = 0
        self.speed_observation = None
        self.values["heading_speed_observation"] = None
        self.values["heading_gps_timestamp_s"] = None
        self.values["heading_gps_fix_id"] = None
        self.values["timestamp_s"] = None
        self.values["gnss_fix_id"] = None
        self.values["gnss_fix_received_at_s"] = None
        self.values["gnss_fix_time_s"] = None
        self.values["gnss_fix_source"] = None
        self.values["gnss_receiver_fix_id"] = None
        self.speed_fix_at = None
        self._heading_resync_fixes.clear()
        self._heading_queue_overflowed = False
        self._start_gnss_connection_epoch()

    def _start_gnss_connection_epoch(self):
        self._gnss_connection_epoch += 1
        self._coordinate_spikes.reset()
        self._recovering_spike = False
        self._speed_fix_id = None
        self._published_speed_fix_id = None
        self._gnss_fix_ids.clear()
        self._heading_fix_keys.clear()
        self._f1_fix_keys.clear()

    async def quit(self):
        self.quit_status = True
        if self._utc_time_task is not None and not self._utc_time_task.done():
            self._utc_time_task.cancel()
        await self.sleep()

    def start_coroutine(self):
        asyncio.create_task(self.start())

    async def start(self):
        await self.update()

    @abc.abstractmethod
    async def update(self):
        pass

    def is_null_value(self, value):
        return value == self.NULL_VALUE

    def init_values(self):
        # backup values
        if not np.isnan(self.values["lat"]) and not np.isnan(self.values["lon"]):
            self.values["pre_lat"] = self.values["lat"]
            self.values["pre_lon"] = self.values["lon"]
            self.values["pre_alt"] = self.values["alt"]
            self.values["pre_heading_gps_deg"] = self.values["heading_gps_deg"]
        # initialize
        for element in self.elements:
            if element in [
                "pre_lat",
                "pre_lon",
                "pre_alt",
                "pre_heading_gps_deg",
                "heading_gps_timestamp",
            ]:
                continue
            self.values[element] = np.nan

    @staticmethod
    def is_coordinates_valid(lat, lon):
        return (
            type(lat) is float
            and type(lon) is float
            and -90 <= lat <= 90
            and -180 <= lon <= 180
        )

    @staticmethod
    def receiver_flags_valid(gnss_fix_ok, invalid_llh):
        return (gnss_fix_ok is None or bool(gnss_fix_ok)) and not invalid_llh

    def is_position_valid(
        self, lat, lon, mode, status, dop, satellites, error=None, *,
        gnss_fix_ok=None, invalid_llh=None,
    ):
        if not self.receiver_flags_valid(gnss_fix_ok, invalid_llh):
            return False
        if not self.is_coordinates_valid(lat, lon):
            return False
        if mode is None or mode < NMEA_MODE_3D:
            return False
        if any(
            x is None or self.is_null_value(x) or x >= self.valid_cutoff_dof[i]
            for i, x in enumerate(dop)
        ):
            return False
        # A differential fix does not require the usual satellite count.
        differential_fix = not self.is_null_value(status) and status == 2
        if not differential_fix and satellites[0] <= USED_SAT_CUTOFF:
            return False
        return True

    def _record_gnss_fix(
        self,
        source,
        received_at,
        gps_time_s,
        *,
        fix_id=None,
        heading_fix_id=None,
        receiver_fix_id=None,
        diagnostics=None,
        **fields,
    ):
        """Queue a heading fix and return the diagnostics row ID when enqueued."""
        if fix_id is not None:
            if fix_id == self._gnss_fix_ids.get(source):
                return
            self._gnss_fix_ids[source] = fix_id
        self._queue_heading_fix(
            source,
            received_at,
            heading_fix_id if heading_fix_id is not None else fix_id,
            gps_time_s=gps_time_s,
            receiver_fix_id=receiver_fix_id if receiver_fix_id is not None else heading_fix_id,
            fix_mode=fields.get("fix_type"),
            gnss_fix_ok=fields.get("gnss_fix_ok"),
            speed_mps=fields.get("g_speed"),
            course_deg=fields.get("head_mot"),
            head_acc_deg=fields.get("head_acc"),
        )
        if self.imu_db is not None and self.imu_db.active:
            if diagnostics is not None:
                fields.update(diagnostics)
            return self.imu_db.put_gnss_fix(
                source=source, monotonic_s=received_at, gps_time_s=gps_time_s, **fields
            )
        return None

    def _queue_heading_fix(
        self, source, received_at, fix_id, *, fix_mode, gnss_fix_ok,
        speed_mps, course_deg, head_acc_deg, gps_time_s=None, receiver_fix_id=None,
    ):
        # A new status or a partial report can share the receiver's fix time.
        if fix_id is not None:
            key = (fix_id, fix_mode, gnss_fix_ok, speed_mps, course_deg, head_acc_deg)
            if key == self._heading_fix_keys.get(source):
                return
            self._heading_fix_keys[source] = key
        else:
            self._heading_fix_keys.pop(source, None)
        self._append_heading_fix(
            received_at, fix_mode, gnss_fix_ok, speed_mps, course_deg, head_acc_deg,
            source=source, connection_epoch=self._gnss_connection_epoch,
            gps_time_s=gps_time_s, receiver_fix_id=receiver_fix_id,
        )

    def _append_heading_fix(self, *args, **fields):
        queue = self._heading_resync_fixes
        self._heading_queue_overflowed |= len(queue) == queue.maxlen
        self._heading_fix_sequence += 1
        queue.append(HeadingResyncFix(self._heading_fix_sequence, *args, **fields))

    def _f1_fix_quality_fields(
        self, *, fix_id, source, received_at, receiver_fix_id, gps_time_s,
        position_basic_valid, lat=None, lon=None,
    ):
        if self.on_gnss_fix_quality_eval is None:
            return {}
        state, reason, ratio, error = self.on_gnss_fix_quality_eval(
            fix_id=fix_id, source=source, connection_epoch=self._gnss_connection_epoch,
            received_at=received_at, receiver_fix_id=receiver_fix_id, gps_time_s=gps_time_s,
            position_basic_valid=position_basic_valid, lat=lat, lon=lon,
        )
        return dict(
            position_quality_state=state, position_quality_reason=reason,
            position_distance_ratio=ratio, position_distance_error=error,
        )

    def _queue_f1_fix(self, *, fix_id, source, received_at, receiver_fix_id, **fields):
        connection_epoch = self._gnss_connection_epoch
        identity = source, fix_id
        state = (
            fields["position_basic_valid"], fields["app_mode"],
            fields["app_speed_mps"], fields["heading_updated"], fields["app_heading_deg"],
            fields.get("position_quality_state"), fields.get("position_quality_reason"),
        )
        if state == self._f1_fix_keys.get(identity):
            return
        self._f1_fix_keys[identity] = state
        if len(self._f1_fix_keys) > self.G_HEADING_FIX_QUEUE_SIZE:
            self._f1_fix_keys.pop(next(iter(self._f1_fix_keys)))
        fields.update(fix_id=fix_id, receiver_fix_id=receiver_fix_id, for_f1=True)
        queue = self._heading_resync_fixes
        match = None
        for index in range(len(queue) - 1, -1, -1):
            pending = queue[index]
            if (
                pending.for_f1 or pending.source != source
                or pending.connection_epoch != connection_epoch
            ):
                continue
            if pending.received_at == received_at:
                match = index
                break
            if (
                match is None and receiver_fix_id is not None
                and pending.receiver_fix_id == receiver_fix_id
            ):
                match = index
        if match is not None:
            pending = queue[match]
            if receiver_fix_id is None:
                fields["receiver_fix_id"] = pending.receiver_fix_id
            if fields["gps_time_s"] is None:
                fields["gps_time_s"] = pending.gps_time_s
            queue[match] = replace(pending, **fields)
        else:
            self._append_heading_fix(
                received_at, None, None, None, None, None, for_resync=False,
                source=source, connection_epoch=connection_epoch, **fields,
            )

    def take_heading_resync_fixes(self):
        if not self._heading_resync_fixes:
            return ()
        fixes = self._heading_resync_fixes
        self._heading_resync_fixes = deque(maxlen=fixes.maxlen)
        if self._heading_queue_overflowed:
            # Break continuity at the first F1 fix that survived eviction.
            for index, fix in enumerate(fixes):
                if fix.for_f1:
                    fixes[index] = replace(fix, queue_overflowed=True)
                    self._heading_queue_overflowed = False
                    break
        return fixes

    def _set_fix_accuracy(self, head_acc, speed_acc):
        self.values["head_acc"] = head_acc if head_acc is not None else np.nan
        self.values["speed_acc"] = speed_acc if speed_acc is not None else np.nan

    @staticmethod
    def _parse_gps_time_seconds(gps_time):
        if isinstance(gps_time, datetime):
            return gps_time.timestamp()
        if isinstance(gps_time, str):
            try:
                stamp = datetime.fromisoformat(gps_time)
                if stamp.tzinfo is not None:
                    return stamp.timestamp()
            except ValueError:
                return None
        return None

    async def get_basic_values(self, *args, **kwargs):
        self._publish_basic_values(*args, **kwargs)
        await self._update_course_altitude()

    def _publish_basic_values(
        self,
        lat,
        lon,
        alt,
        speed,
        heading_gps_deg,
        mode,
        status,
        error,
        dop,
        satellites,
        gps_time,
        *,
        position_valid=None,
        gnss_fix_ok=None,
        invalid_llh=None,
        speed_fix_id=None,
        head_acc=None,
        speed_acc=None,
        received_at=None,
        receiver_fix_id=None,
        gps_source=None,
        gps_time_s=None,
        fix_timestamp=None,
        extra_values=None,
        normalize_none_elements=False,
        preassigned_fix_id=None,
    ):
        """Publish a fix on the event loop, including from receive callbacks."""
        if received_at is None:
            received_at = time_module.monotonic()
        fix_received_at = received_at
        if self.is_null_value(speed_fix_id):
            speed_fix_id = None
        same_source = gps_source == self.values["gnss_fix_source"]
        # A rejected replay reuses its fix ID but has no accepted speed timestamp.
        repeated_fix = (
            same_source and speed_fix_id is not None
            and speed_fix_id == self._published_speed_fix_id
        )
        if repeated_fix and speed_fix_id == self._speed_fix_id:
            received_at = self.speed_fix_at
        same_receiver_fix = (
            same_source and receiver_fix_id is not None
            and receiver_fix_id == self.values["gnss_receiver_fix_id"]
            and (gps_source, self.values["gnss_fix_id"]) in self._f1_fix_keys
        )
        if preassigned_fix_id is not None:
            fix_id = preassigned_fix_id
            newly_minted_fix = False
        elif (repeated_fix or same_receiver_fix) and self.values["gnss_fix_id"] is not None:
            fix_id = self.values["gnss_fix_id"]
            newly_minted_fix = False
        else:
            self._gnss_fix_counter += 1
            fix_id = self._gnss_fix_counter
            newly_minted_fix = True
        self.init_values()

        # our first task is to align the format for each null value, we do it only for GPS
        # that do not use None as NULL_VALUE already, else the values are already correct.
        # (Maybe it could be done on the sensor implementation itself)
        if self.NULL_VALUE is not None:

            def id_or_none(value):
                if isinstance(value, tuple):
                    return [id_or_none(x) for x in value]
                else:
                    return value if not self.is_null_value(value) else None

            lat = id_or_none(lat)
            lon = id_or_none(lon)
            alt = id_or_none(alt)
            speed = id_or_none(speed)
            heading_gps_deg = id_or_none(heading_gps_deg)
            mode = id_or_none(mode)
            status = id_or_none(status)
            error = id_or_none(error)
            dop = id_or_none(dop)
            # no need to check for satellites, manually computed

        if position_valid is None:
            valid_pos = self.is_position_valid(
                lat, lon, mode, status, dop, satellites, error,
                gnss_fix_ok=gnss_fix_ok, invalid_llh=invalid_llh,
            )
        else:
            valid_pos = bool(position_valid) and self.receiver_flags_valid(
                gnss_fix_ok, invalid_llh
            )
        if gps_time_s is None:
            gps_time_s = self._parse_gps_time_seconds(gps_time)
        spike = self._coordinate_spikes.update(
            source=gps_source, connection_epoch=self._gnss_connection_epoch,
            fix_id=fix_id, valid_pos=valid_pos, lat=lat, lon=lon, gps_time_s=gps_time_s,
        )
        if spike.rejected:
            valid_pos = False
            self._recovering_spike = True
            if (gps_source, fix_id) not in self._f1_fix_keys:
                app_logger.warning(
                    "GNSS coordinate spike %s fix %s: %.1f m/s over %.3f s",
                    gps_source, fix_id, spike.speed_mps, spike.dt_s,
                )
                if self.imu_db is not None and self.imu_db.active:
                    self.imu_db.event(
                        "gnss_coordinate_spike", source=gps_source, fix_id=fix_id,
                        speed_mps=spike.speed_mps, dt_s=spike.dt_s, dist_m=spike.dist_m,
                    )
        self.values["position_basic_valid"] = valid_pos

        # coordinate
        if valid_pos:
            self.values["lat"] = lat
            self.values["lon"] = lon
        else:  # copy from pre value
            self.values["lat"] = self.values["pre_lat"]
            self.values["lon"] = self.values["pre_lon"]
        for l in ["lat", "lon"]:
            if np.isnan(self.values[l]) and type(self.values[l]) != float:
                self.values[l] = np.nan
        # raw coordinates
        self.values["raw_lat"] = lat
        self.values["raw_lon"] = lon
        # record coordinates in state
        has_position = not (
            np.isnan(self.values["lat"]) or np.isnan(self.values["lon"])
        )
        if has_position:
            self.config.state.set_value("pos_lat", self.values["lat"])
            self.config.state.set_value("pos_lon", self.values["lon"])

        # GPS distance
        if (
            valid_pos and has_position and self.config.G_STOPWATCH_STATUS == "START"
            and not np.isnan(self.values["pre_lon"])
            and not np.isnan(self.values["pre_lat"])
        ):
            distance = get_dist_on_earth(
                self.values["pre_lon"], self.values["pre_lat"], lon, lat
            )
            if self._recovering_spike:
                # Exclude the jump whether the fix returned or stayed displaced.
                distance = (
                    min(distance, spike.dist_m) if spike.dist_m is not None else 0.0
                )
            self.values["distance"] += distance
        if valid_pos:
            self._recovering_spike = False

        # altitude
        if valid_pos and alt is not None:
            # floor
            if alt < -500:
                self.values["alt"] = -500
            else:
                self.values["alt"] = alt
        else:  # copy from pre value
            self.values["alt"] = self.values["pre_alt"]
        self.values["raw_alt"] = alt

        # speed
        if valid_pos and speed is not None:
            # unit m/s
            if speed <= self.config.G_GPS_SPEED_CUTOFF:
                self.values["speed"] = 0.0
            else:
                self.values["speed"] = speed

        stamp_now = datetime.now() if fix_timestamp is None else fix_timestamp

        # GPS heading
        heading_updated = bool(
            valid_pos
            and speed is not None
            and speed > self.config.G_GPS_SPEED_CUTOFF
        )
        if heading_updated and heading_gps_deg is not None:
            self.values["heading_gps_deg"] = int(heading_gps_deg)
        # Calculate heading when the GPS receiver does not provide it.
        elif heading_updated and not np.any(
            np.isnan([self.values["pre_lat"], self.values["pre_lon"]])
        ):
            self.values["heading_gps_deg"] = int(
                calc_azimuth(
                    [self.values["pre_lat"], self.values["lat"]],
                    [self.values["pre_lon"], self.values["lon"]],
                )[0]
            )
        else:
            self.values["heading_gps_deg"] = self.values["pre_heading_gps_deg"]
            heading_updated = False
        if heading_updated:
            self.values["heading_gps_timestamp"] = stamp_now
            self.values["heading_gps_timestamp_s"] = received_at
            self.values["heading_gps_fix_id"] = fix_id

        # mode
        self.values["mode"] = mode

        # satellites
        self.values["used_sats"] = satellites[0]
        self.values["total_sats"] = satellites[1]
        if satellites[1] is not None:
            self.values["used_sats_str"] = f"{satellites[0]} / {satellites[1]}"
        else:
            self.values["used_sats_str"] = f"{satellites[0]}"

        # DOP
        for i, key in enumerate(["pdop", "hdop", "vdop"]):
            self.values[key] = dop[i]

        # TODO, save error for gpsd, could be improved, not very resilient
        if error:
            for i, key in enumerate(["epx", "epy", "epv"]):
                self.values[key] = error[i]
        self._set_fix_accuracy(head_acc, speed_acc)

        # Publish fix metadata and observations atomically before any await.
        if not spike.rejected:
            self.values["timestamp"] = stamp_now
            self.values["timestamp_s"] = received_at
        self.values["gnss_fix_id"] = fix_id
        self.values["gnss_fix_received_at_s"] = received_at
        self.values["gnss_fix_time_s"] = gps_time_s
        self.values["gnss_fix_source"] = gps_source
        self.values["gnss_receiver_fix_id"] = receiver_fix_id
        if extra_values is not None:
            self.values.update(extra_values)
        if normalize_none_elements:
            for key in self.elements:
                if self.values[key] is None:
                    self.values[key] = np.nan
        self._published_speed_fix_id = speed_fix_id
        if not spike.rejected:
            self._speed_fix_id = speed_fix_id
            self.speed_fix_at = received_at
            self.speed_observation = (
                SpeedSample.from_reading(speed, received_at) if valid_pos else None
            )
            self.values["heading_speed_observation"] = (
                SpeedSample(self.values["speed"], received_at)
                if self.speed_observation is not None and mode is not None and mode >= 3
                else None
            )
        if newly_minted_fix and self.on_gnss_fix_received is not None:
            self.on_gnss_fix_received(fix_id, received_at, gps_source, receiver_fix_id)
        quality = self._f1_fix_quality_fields(
            fix_id=fix_id, source=gps_source, received_at=fix_received_at,
            gps_time_s=self.values["gnss_fix_time_s"], receiver_fix_id=receiver_fix_id,
            position_basic_valid=valid_pos, lat=lat, lon=lon,
        )
        self._queue_f1_fix(
            fix_id=fix_id, source=gps_source, received_at=fix_received_at,
            gps_time_s=self.values["gnss_fix_time_s"], receiver_fix_id=receiver_fix_id,
            app_heading_deg=float(self.values["heading_gps_deg"]) if heading_updated else None,
            app_heading_timestamp=stamp_now if heading_updated else None,
            app_heading_timestamp_s=fix_received_at if heading_updated else None,
            app_speed_mps=float(self.values["speed"]) if valid_pos and speed is not None else None,
            app_mode=mode, position_basic_valid=valid_pos, heading_updated=heading_updated,
            **quality,
        )

        # distance in the course
        self.course.get_index(
            self.values["lat"],
            self.values["lon"],
            self.values["heading_gps_deg"],
            self.config.G_GPS_SEARCH_RANGE,
            self.config.G_GPS_ON_ROUTE_CUTOFF,
            self.azimuth_cutoff,
        )

        # timezone
        if valid_pos and not self.is_fixed:
            asyncio.create_task(set_timezone(lat, lon))
            self.is_fixed = True

        # gps time
        self._utc_time_received_at = received_at
        self._utc_time_source = gps_source
        self.get_utc_time(gps_time, mode)

    async def _update_course_altitude(self):
        if (
            not self.is_altitude_modified
            and self.course.index.on_course_status
            and len(self.course.altitude)
        ):
            await self.config.logger.sensor.sensor_i2c.update_sealevel_pa(
                self.config.logger.course.altitude[self.course.index.value]
            )
            self.is_altitude_modified = True

    def reserve_gnss_fix_id(
        self, received_at, *, gps_source=None, receiver_fix_id=None
    ):
        """Mint a gnss_fix_id at raw receive time so pre-poll overwrites are traceable."""
        self._gnss_fix_counter += 1
        fix_id = self._gnss_fix_counter
        if self.on_gnss_fix_received is not None:
            self.on_gnss_fix_received(fix_id, received_at, gps_source, receiver_fix_id)
        return fix_id

    def _can_sync_system_time(self):
        return not self.is_utc_ready

    def _allow_gnss_time_sync_delta(self, delta_s):
        if self.is_utc_ready:
            return False
        logger = getattr(self.config, "logger", None)
        has_open_ride = logger is not None and logger.values["start_time"] is not None
        if is_recording_active(self.config) or has_open_ride:
            # Allow one initial GNSS clock fix during an open ride only when
            # wall clock error is large (e.g. RTC-less Pi or resumed after power-off).
            return abs(delta_s) > self._RECORDING_INITIAL_SYNC_THRESHOLD_S
        return True

    def _notify_logger_clock(self, method, *args):
        logger = getattr(self.config, "logger", None)
        callback = getattr(logger, method, None)
        if callback is None:
            return
        loop = self._utc_time_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(callback, *args)
        else:
            callback(*args)

    def _notify_logger_wall_clock_synced(self, delta_s):
        self._notify_logger_clock("on_wall_clock_synced", delta_s, "gnss")

    def _notify_logger_wall_clock_confirmed(self, delta_s=0.0):
        self._notify_logger_clock("on_wall_clock_confirmed", "gnss", delta_s)

    def _on_gnss_time_synced(self, delta_s):
        # Executed inside TIME_SYNC_LOCK so waiting Gadgetbridge syncs observe
        # is_time_modified=True before lock release.
        self.is_time_modified = True
        self._utc_time_confirmed = True
        self._notify_logger_wall_clock_synced(delta_s)

    def _on_gnss_time_confirmed(self, delta_s):
        # Wall clock is already accurate within threshold during recording:
        # confirm UTC without stepping OS clock or claiming is_time_modified.
        self._utc_time_confirmed = True
        self._notify_logger_wall_clock_confirmed(delta_s)

    def _on_time_write_failed(self, delta_s):
        self._time_sync_next_allowed = (
            time_module.monotonic() + self._TIME_SYNC_RETRY_SEC
        )
        self._notify_logger_clock("on_gnss_time_write_failed", delta_s)

    async def _utc_time_worker(self):
        # Run UTC time parsing and system time sync in a thread to keep the main asyncio loop responsive.
        self._utc_time_loop = asyncio.get_running_loop()
        while not self.quit_status:
            await self._utc_time_event.wait()
            self._utc_time_event.clear()

            while True:
                pending = self._utc_time_pending
                if pending is None:
                    break
                self._utc_time_pending = None
                gps_time, mode, received_at, gps_source = pending
                try:
                    await asyncio.to_thread(
                        self._update_utc_time_sync,
                        gps_time,
                        mode,
                        received_at,
                        gps_source,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    app_logger.exception("Failed to update UTC time")

    @property
    def _time_sync_max_age(self):
        return max(2.0 * getattr(self.config, "G_GPS_INTERVAL", 1.0), 2.0)

    def _update_utc_time_sync(
        self, gps_time, mode=None, received_at=None, gps_source=None
    ):
        # NOTE: This function is executed in a worker thread.
        if self.is_null_value(gps_time):
            return

        if isinstance(gps_time, datetime):
            gps_time = gps_time.isoformat()
        # instance time is to handle pa1010d lib (v0.0.4?),
        # by default it was retuning 1970-01-01 as a date:
        # we keep this logic so it will return later and not try to set the time
        elif isinstance(gps_time, time):
            gps_time = f"1970-01-01T{gps_time.isoformat()}+00:00"
        elif not isinstance(gps_time, str):
            gps_time = str(gps_time)

        self.values["time"] = gps_time
        self.values["utctime"] = gps_time[11:16]  # [11:19] for HH:MM:SS

        # Phone-supplied Gadgetbridge fixes must not masquerade as hardware GNSS
        # clock sync; Gadgetbridge uses SetTimeEvent exclusively.
        if gps_source == "gadgetbridge":
            return

        # for ublox error
        # ValueError: ('Unknown string format:', '1970-01-01T00:00:00(null')
        # if self.values['time'].find('1970-01-01') >= 0:
        if gps_time[0:4].isdecimal() and int(gps_time[0:4]) < 2000:
            return

        if not self._can_sync_system_time():
            return

        # Avoid expensive system time sync attempts until we have a 3D fix.
        # Some receivers output a plausible UTC timestamp before a full fix.
        try:
            mode_int = int(mode) if mode is not None else None
        except (TypeError, ValueError):
            mode_int = None
        if mode_int is None or mode_int < NMEA_MODE_3D:
            return

        # Throttle time sync attempts to keep the system responsive.
        now = time_module.monotonic()
        if now < self._time_sync_next_allowed:
            return

        try:
            set_time(
                gps_time,
                received_monotonic=received_at,
                max_age_s=self._time_sync_max_age,
                allow_check=self._can_sync_system_time,
                delta_check=self._allow_gnss_time_sync_delta,
                on_synced=self._on_gnss_time_synced,
                on_confirmed=self._on_gnss_time_confirmed,
                on_write_failed=self._on_time_write_failed,
            )
        except Exception:
            app_logger.exception("Failed to set time")

    def get_utc_time(self, gps_time, mode=None):
        # Schedule UTC time handling in a background thread.
        received_at = self._utc_time_received_at
        gps_source = self._utc_time_source
        self._utc_time_received_at = None
        self._utc_time_source = None
        if self.is_null_value(gps_time):
            return
        if received_at is None:
            received_at = time_module.monotonic()
        self._utc_time_pending = (gps_time, mode, received_at, gps_source)
        if self._utc_time_event is None:
            self._utc_time_event = asyncio.Event()
        if self._utc_time_task is None or self._utc_time_task.done():
            self._utc_time_task = asyncio.create_task(self._utc_time_worker())
        self._utc_time_event.set()

    async def output_dummy(self):
        from .dummy import Dummy_GPS

        await Dummy_GPS(self.config, self.values).update()
