"""CXD56xx I2C/UART GPS backends with shared position and DCR handling."""

import asyncio
import errno
import time
from collections import defaultdict
from datetime import datetime, timezone
from statistics import median

from modules.app_logger import app_logger

from ..i2c.detection import i2c_addr_present as _i2c_addr_present
from .base import AbstractSensorGPS
from .qzss.receiver import QzssDcrSupport

# GNSS I2C slave address (7-bit).
CXD56XX_I2C_ADDR = 0x24


def detect_cxd56xx():
    if not _i2c_addr_present(CXD56XX_I2C_ADDR):
        return None
    try:
        from cxd56xx_gnss import I2CAccuracy  # noqa: F401
        from cxd56xx_gnss import CXD56xx
    except (ImportError, OSError) as exc:
        app_logger.warning(f"[CXD56xx] rpi-cxd56xx-gnss import failed: {exc}")
        return None
    return CXD56xx


def _summarize_satellites(satellites, used_count):
    signals = defaultdict(list)
    for sat in satellites:
        if sat.constellation is None or sat.svid <= 0:
            return None
        signals[sat.constellation, sat.svid].append(sat)
    used_signals = [
        position_signals
        for group in signals.values()
        if (position_signals := [sat for sat in group if sat.used])
    ]
    if used_count is None and all(sat.used is not None for sat in satellites):
        used_count = len(used_signals)
    max_cno = max(
        (sat.cno_dbhz for sat in satellites if sat.cno_dbhz is not None), default=None
    )
    mean = median_cno = over25 = low_elevation = None
    if used_count == len(used_signals):
        used_cno = [
            max(
                (sat.cno_dbhz for sat in group if sat.cno_dbhz is not None),
                default=None,
            )
            for group in used_signals
        ]
        if None not in used_cno:
            over25 = sum(cno > 25 for cno in used_cno)
            if used_cno:
                mean = sum(used_cno) / len(used_cno)
                median_cno = median(used_cno)
        elevations = [
            next(
                (sat.elevation_deg for sat in group if sat.elevation_deg is not None),
                None,
            )
            for group in used_signals
        ]
        if None not in elevations:
            low_elevation = sum(-90 <= elevation < 15 for elevation in elevations)
    return (
        len(signals),
        used_count,
        mean,
        median_cno,
        over25,
        max_cno,
        None,
        low_elevation,
    )


class CXD56xxGPSBase(QzssDcrSupport, AbstractSensorGPS):
    WAIT_READY = True
    POLL_INTERVAL_S = None
    PEEK_REPEATS_SNAPSHOTS = True
    ALT_IS_MSL = False
    USED_SATS_IS_FIX_COUNT = False
    NULL_VALUE = None

    def sensor_init(self):
        super().sensor_init()
        self.init_qzss_dcr()
        self.dev = None
        self._update_task = None
        self._dcreports_dropped = 0

    def _create_device(self, enabled):
        raise NotImplementedError

    def _quality_fields(self):
        raise NotImplementedError

    def _record_position(self, received_at, timestamp):
        dev = self.dev
        fix_id = (timestamp,) if self.PEEK_REPEATS_SNAPSHOTS else None
        used_count = dev.used_sats if self.USED_SATS_IS_FIX_COUNT else None
        quality = {}
        summary = None
        if self.imu_db is not None and self.imu_db.active:
            quality = self._quality_fields()
            satellites = dev.satellites
            if satellites is not None:
                summary = _summarize_satellites(satellites, used_count)
        row_id = self._record_gnss_fix(
            "cxd56xx",
            received_at,
            timestamp,
            fix_id=fix_id,
            receiver_fix_id=timestamp,
            fix_type=dev.mode,
            lat=dev.lat,
            lon=dev.lon,
            h_msl=dev.alt if self.ALT_IS_MSL else None,
            num_sv=used_count if summary is None else summary[1],
            g_speed=dev.speed,
            head_mot=dev.track,
            p_dop=dev.pdop,
            h_dop=dev.hdop,
            v_dop=dev.vdop,
            diagnostics=quality,
        )
        if row_id is not None and summary is not None:
            self.imu_db.put("gnss_sat", received_at, None, *summary)

    async def _open_device(self):
        enabled = self.config.G_GPS_QZSS_DCR["STATUS"]
        creation = asyncio.create_task(asyncio.to_thread(self._create_device, enabled))
        try:
            self.dev = await asyncio.shield(creation)
        except asyncio.CancelledError as cancelled:
            try:
                self.dev = await creation
            finally:
                await self._close_device()
                raise cancelled
        self.qzss_dcr_status.update(status="pending", error=None)
        if self.WAIT_READY:
            await self.device_call(self.dev.wait_ready, 15.0)
        self._dcreports_dropped = 0
        self.finish_qzss_dcr_change(enabled)
        self._start_gnss_connection_epoch()

    async def _close_device(self):
        dev, self.dev = self.dev, None
        self._qzss_dcr_active = False
        self.init_values()
        if dev is not None:
            try:
                await self.device_call(dev.close)
            except OSError as exc:
                # The native API releases resources even when STOP acknowledgement fails.
                app_logger.warning(f"[CXD56xx] Close failed: {exc}")

    async def update(self):
        if self.quit_status:
            return
        self._update_task = asyncio.current_task()
        try:
            if self.config.G_GPS_QZSS_DCR["STATUS"]:
                await self.start_qzss_dcr()
            next_deadline = time.monotonic()
            while not self.quit_status:
                try:
                    if self.dev is None:
                        async with self._qzss_dcr_lock:
                            if self.quit_status:
                                break
                            await self._open_device()
                            next_deadline = time.monotonic()
                    # Drain independent reports even when no position snapshot is available.
                    messages = self.dev.read_dcreports()
                    ready = self.qzss_dcr_ready()
                    for message in messages:
                        if ready:
                            self.ingest_qzss_dcr(
                                message.to_azarashi_packet(reconstruct_crc=True),
                                datetime.fromtimestamp(
                                    message.received_at, timezone.utc
                                ),
                            )
                        elif self._qzss_dcr_active and not self.qzss_dcr_changing:
                            self.qzss_dcr_counters["time_untrusted"] += 1
                    dropped = self.dev.dcreports_dropped
                    if dropped > self._dcreports_dropped:
                        app_logger.warning(
                            f"[CXD56xx] DCR queue overflow: +{dropped - self._dcreports_dropped}"
                        )
                    self._dcreports_dropped = dropped
                    while not self.quit_status and (dev := self.dev) is not None:
                        ret = dev.peek()
                        if ret == -errno.EAGAIN:
                            break
                        if ret != 0:
                            raise OSError(-ret, "CXD56xx snapshot failed")
                        received_at = time.monotonic()
                        ts = dev.timestamp
                        self._record_position(received_at, ts)
                        self._qzss_dcr_clock.observe_gnss(ts)
                        gps_time = (
                            datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                            if ts is not None
                            else None
                        )
                        await self.get_basic_values(
                            dev.lat,
                            dev.lon,
                            dev.alt,
                            dev.speed,
                            dev.track,
                            dev.mode,
                            dev.status,
                            None,
                            (dev.pdop, dev.hdop, dev.vdop),
                            (dev.used_sats, dev.total_sats),
                            gps_time,
                            speed_fix_id=ts if self.PEEK_REPEATS_SNAPSHOTS else None,
                            received_at=received_at,
                            receiver_fix_id=ts,
                            gps_source="cxd56xx",
                            gps_time_s=ts,
                        )
                        if self.PEEK_REPEATS_SNAPSHOTS:
                            break
                except OSError as exc:
                    # Session errors are OSErrors; all read/startup failures require reopening.
                    self.qzss_dcr_status.update(status="error", error=str(exc))
                    app_logger.warning(f"[CXD56xx] Session unavailable: {exc}")
                    async with self._qzss_dcr_lock:
                        await self._close_device()
                    await asyncio.sleep(1.0)
                    continue
                if self.quit_status:
                    break
                # Skip missed slots without shifting the polling phase.
                interval = self.POLL_INTERVAL_S or self.config.G_GPS_INTERVAL
                now = time.monotonic()
                next_deadline += max(1, int((now - next_deadline) / interval)) * interval
                if next_deadline <= now:
                    next_deadline += interval
                await asyncio.sleep(next_deadline - now)
        finally:
            async with self._qzss_dcr_lock:
                await self._close_device()
            await self.stop_qzss_dcr()

    async def set_qzss_dcr_enabled(self, enabled):
        async with self._qzss_dcr_lock:
            if self.dev is None or self.quit_status:
                return False
            from cxd56xx_gnss import CXD56xxSessionError

            self.qzss_dcr_changing = True
            try:
                if enabled and not self._qzss_dcr_decoder_available:
                    await self.start_qzss_dcr()
                await self.device_call(self.dev.set_qzss_dcr_enabled, enabled)
            except OSError as exc:
                self.qzss_dcr_status.update(status="error", error=str(exc))
                if isinstance(exc, CXD56xxSessionError):
                    await self._close_device()
                return False
            except asyncio.CancelledError:
                # Restore the last committed setting through a fresh session.
                await self._close_device()
                raise
            else:
                self.finish_qzss_dcr_change(enabled)
                return True
            finally:
                self.qzss_dcr_changing = False

    async def quit(self):
        self.quit_status = True
        if (
            self._update_task is not None
            and self._update_task is not asyncio.current_task()
        ):
            self._update_task.cancel()
            await asyncio.gather(self._update_task, return_exceptions=True)
        else:
            async with self._qzss_dcr_lock:
                await self._close_device()
            await self.stop_qzss_dcr()
        await super().quit()


class CXD56xx_GPS(CXD56xxGPSBase):
    def _create_device(self, enabled):
        from cxd56xx_gnss import CXD56xx

        return CXD56xx(qzss_dcr_enabled=enabled)

    def _quality_fields(self):
        dev = self.dev
        fields = {
            "cxd_i2c_status": dev.status,
            "vel_d": -dev.climb if dev.climb is not None else None,
        }
        if (accuracy := dev.accuracy) is not None:
            fields.update(
                h_acc=accuracy.horizontal_m,
                v_acc=accuracy.vertical_m,
                h_vel_acc=accuracy.horizontal_velocity_mps,
                v_vel_acc=accuracy.vertical_velocity_mps,
                err_ellipse_major_m=accuracy.major_m,
                err_ellipse_minor_m=accuracy.minor_m,
                err_ellipse_azimuth_deg=accuracy.orientation_deg,
            )
        return fields


class UARTCXD56xxGPS(CXD56xxGPSBase):
    WAIT_READY = False
    POLL_INTERVAL_S = 0.05
    PEEK_REPEATS_SNAPSHOTS = False
    ALT_IS_MSL = True
    USED_SATS_IS_FIX_COUNT = True
    SONY_QUALITY_ENABLED = False

    def __init__(self, config, values, *, device, baudrate, rtscts):
        self.device = device
        self.baudrate = baudrate
        self.rtscts = rtscts
        super().__init__(config, values)
        # The Android host owns system time and timezone.
        self.is_fixed = True

    def _create_device(self, enabled):
        from cxd56xx_gnss import GST  # noqa: F401
        from cxd56xx_gnss import CXD56xxUART

        return CXD56xxUART(
            self.device,
            baudrate=self.baudrate,
            rtscts=self.rtscts,
            qzss_dcr_enabled=enabled,
            quality_enabled=self.config.G_DEBUG,
            sony_quality_enabled=self.config.G_DEBUG and self.SONY_QUALITY_ENABLED,
        )

    def _quality_fields(self):
        dev = self.dev
        fields = {
            "gga_quality": dev.status,
            "rmc_status": dev.rmc_status,
            "rmc_mode": dev.rmc_mode,
            "gns_mode": dev.gns_mode,
        }
        if (gst := dev.gst) is not None:
            fields.update(
                epx=gst.lon_std_m,
                epy=gst.lat_std_m,
                gst_alt_std_m=gst.alt_std_m,
                gst_range_rms_m=gst.range_rms_m,
                err_ellipse_major_m=gst.major_m,
                err_ellipse_minor_m=gst.minor_m,
                err_ellipse_azimuth_deg=gst.orientation_deg,
            )
        if (epu := dev.epu) is not None:
            fields.update(
                h_acc=epu.horizontal_m,
                v_acc=epu.vertical_m,
                s_acc=epu.speed_mps,
                head_acc=epu.course_deg,
            )
        return fields

    def get_utc_time(self, gps_time, mode=None):
        if gps_time is not None:
            stamp = (
                gps_time
                if isinstance(gps_time, datetime)
                else datetime.fromisoformat(gps_time)
            )
            self.values["time"] = stamp.strftime(self.datetime_format)
            self.values["utctime"] = stamp
