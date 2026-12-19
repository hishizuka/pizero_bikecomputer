import os
import shutil
import json
import asyncio
import math
import socket
from datetime import datetime
from time import monotonic

from modules.app_logger import app_logger
from .base import AbstractSensorGPS
from modules.utils.cmd import exec_cmd_return_value

_SENSOR_GPS_AIOGPS = False
_SENSOR_GPS_GPS3 = False  # To be deprecated in the next Debian (trixie)
_SENSOR_GPS_GPSD = False  # To be deprecated in the next Debian (trixie)
_SENSER_GPS_STR = ""

_GPSD_DEFAULT_HOST = "127.0.0.1"
_GPSD_DEFAULT_PORT = 2947


def _get_gpsd_host_port():
    host = os.environ.get("GPSD_HOST", _GPSD_DEFAULT_HOST)
    port_env = os.environ.get("GPSD_PORT", _GPSD_DEFAULT_PORT)
    try:
        port = int(port_env)
    except (TypeError, ValueError):
        port = _GPSD_DEFAULT_PORT
    return host, port


def _is_gpsd_reachable(timeout=0.5):
    host, port = _get_gpsd_host_port()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tpv_number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _tpv_utc_seconds(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.timestamp()
        except ValueError:
            pass
    return None


try:
    from gps import aiogps
    from gps.gps import MODE_SET
    if _is_gpsd_reachable():
        _SENSOR_GPS_AIOGPS = True
        _SENSOR_GPS_GPSD = True
        _SENSER_GPS_STR = "AIOGPS"
except Exception:
    try:
        from gps3 import agps3threaded
        from gps3.misc import satellites_used

        # device test
        _gps3_thread = agps3threaded.AGPS3mechanism()
        if _is_gpsd_reachable():
            _SENSOR_GPS_GPS3 = True
            _SENSOR_GPS_GPSD = True
            _SENSER_GPS_STR = "GPS3"
    except ImportError:
        pass
    except Exception:  # noqa
        app_logger.exception("Failed to init GPS_GPSD")
        try:
            _gps3_thread.stop()
        except:
            pass

if _SENSOR_GPS_GPSD and shutil.which("gpspipe"):
    res, error = exec_cmd_return_value(
        ["gpspipe", "-r", "-n", "2"],
        cmd_print=False,
        timeout=2,
    )
    if res:
        try:
            lines = [line for line in res.splitlines() if line.strip()]
            if len(lines) < 2:
                raise ValueError("gpspipe output is shorter than expected")
            message = json.loads(lines[1])
            devices = message.get("devices")
            if devices and type(devices) == list:
                driver = devices[0].get("driver")
                subtype1 = devices[0].get("subtype1")
                if driver:
                    _SENSER_GPS_STR += f", {driver}"
                if subtype1:
                    _SENSER_GPS_STR += f", {subtype1}"
        except Exception as exc:
            app_logger.debug(f"[GPSD] gpspipe parse failed: {exc}")
    elif error:
        app_logger.debug(f"[GPSD] gpspipe failed: {error}")


class GPSD(AbstractSensorGPS):
    NULL_VALUE = float("nan") # for official gpsd client

    gps_thread = None
    aiogps_client = None
    
    def sensor_init(self):
        if _SENSOR_GPS_GPS3:
            self.NULL_VALUE = "n/a" # only for gps3
            self.gps_thread = _gps3_thread
            self.gps_thread.stream_data(
                host=os.environ.get("GPSD_HOST", agps3threaded.HOST),
                port=os.environ.get("GPSD_PORT", agps3threaded.GPSD_PORT),
            )
            self.gps_thread.run_thread()

        super().sensor_init()
        self._tpv_fix_key = None
        self._tpv_fix_id = None

    async def quit(self):
        await super().quit()
        if _SENSOR_GPS_AIOGPS and self.aiogps_client is not None:
            try:
                self.aiogps_client.close()  # explicitly close aiogps stream on shutdown
            finally:
                self.aiogps_client = None
        if _SENSOR_GPS_GPS3:
            self.gps_thread.stop()

    def is_null_value(self, value):
        if _SENSOR_GPS_GPS3:
            return super().is_null_value(value)
        else:
            if type(value) == float:
                return math.isnan(value)
            else:
                # for gps_time
                return value is None

    async def update(self):
        # https://gpsd.gitlab.io/gpsd/gpsd-client-example-code.html
        # https://gitlab.com/gpsd/gpsd/-/blob/master/gps/gps.py.in
        if _SENSOR_GPS_AIOGPS:
            await self.update_with_aiogps()

        elif _SENSOR_GPS_GPS3:
            await self.update_with_gps3()

    async def update_with_aiogps(self):
        rx_timeout = 5.0  # seconds; prevent aiogps from blocking forever without data
        host, port = _get_gpsd_host_port()

        while not self.quit_status:
            try:
                async with aiogps.aiogps(
                    connection_args={"host": host, "port": port}
                ) as gpsd:
                    self._start_gnss_connection_epoch()
                    self.aiogps_client = gpsd
                    gpsd.alive_opts["rx_timeout"] = rx_timeout
                    while not self.quit_status:
                        report = await gpsd.read()
                        received_at = monotonic()
                        is_tpv = (
                            not isinstance(report, str) and report.get("class") == "TPV"
                        )
                        has_mode = MODE_SET & gpsd.valid
                        if not is_tpv and not has_mode:
                            continue
                        reserved_fix_id = None
                        if is_tpv:
                            head_acc = _tpv_number(report.get("epd"))
                            speed_acc = _tpv_number(report.get("eps"))
                            num_sv = gpsd.satellites_used if gpsd.satellites else None
                            reserved_fix_id = self._record_tpv_fix(
                                report, received_at, num_sv, gpsd.pdop
                            )
                            if not has_mode:
                                self._set_fix_accuracy(head_acc, speed_acc)
                                fix_time = report.get("time")
                                fix_id = reserved_fix_id or self.reserve_gnss_fix_id(
                                    received_at, gps_source="gpsd", receiver_fix_id=fix_time
                                )
                                gps_time_s = _tpv_utc_seconds(fix_time)
                                quality = self._f1_fix_quality_fields(
                                    fix_id=fix_id, source="gpsd", received_at=received_at,
                                    receiver_fix_id=fix_time, gps_time_s=gps_time_s,
                                    position_basic_valid=False,
                                )
                                self._queue_f1_fix(
                                    fix_id=fix_id,
                                    source="gpsd", received_at=received_at,
                                    receiver_fix_id=fix_time, gps_time_s=gps_time_s,
                                    app_mode=_tpv_number(report.get("mode")), app_speed_mps=None,
                                    position_basic_valid=False, heading_updated=False, app_heading_deg=None,
                                    **quality,
                                )
                                continue
                        else:
                            head_acc = self.values["head_acc"]
                            speed_acc = self.values["speed_acc"]
                        fix_time = gpsd.utc
                        await self.get_basic_values(
                            gpsd.fix.latitude,
                            gpsd.fix.longitude,
                            gpsd.fix.altitude,
                            gpsd.fix.speed,
                            gpsd.fix.track,
                            gpsd.fix.mode,
                            gpsd.fix.status,
                            (gpsd.fix.epx, gpsd.fix.epy, gpsd.fix.epv),
                            (gpsd.pdop, gpsd.hdop, gpsd.vdop),
                            (gpsd.satellites_used, len(gpsd.satellites)),
                            fix_time,
                            speed_fix_id=fix_time,
                            head_acc=head_acc,
                            speed_acc=speed_acc,
                            received_at=received_at,
                            receiver_fix_id=fix_time,
                            gps_source="gpsd",
                            gps_time_s=_tpv_utc_seconds(fix_time),
                            preassigned_fix_id=reserved_fix_id,
                        )
            except asyncio.CancelledError:
                app_logger.error('[GPSd]connection cancelled')
                self.config.gui.show_dialog_ok_only(None, '[GPSd]connection cancelled')
                break
            except asyncio.IncompleteReadError:
                app_logger.error('[GPSd]Connection closed by gpsd server')
                self.config.gui.show_dialog_ok_only(None, '[GPSd]Connection closed by gpsd server')
                await asyncio.sleep(1.0)
            except asyncio.TimeoutError:
                app_logger.error('[GPSd]Timeout')
                self.config.gui.show_dialog_ok_only(None, '[GPSd]Timeout')
                await asyncio.sleep(1.0)
            except Exception as exc:
                app_logger.error(f'[GPSd]aiogps error: {exc}')
                self.config.gui.show_dialog_ok_only(None, '[GPSd]aiogps error')
                await asyncio.sleep(1.0)
            finally:
                self.aiogps_client = None

    async def update_with_gps3(self):
        stream = self.gps_thread.data_stream
        unpack = stream.unpack
        loop = asyncio.get_running_loop()

        def on_tpv_on_loop(snapshot, report, received_at, num_sv, p_dop):
            reserved_fix_id = self._record_tpv_fix(report, received_at, num_sv, p_dop)
            (
                lat, lon, alt, speed, track, mode, error, dop, satellites,
                fix_time, head_acc, speed_acc,
            ) = snapshot
            self._publish_basic_values(
                lat, lon, alt, speed, track, mode, None,  # status
                error, dop, satellites, fix_time,
                speed_fix_id=fix_time,
                head_acc=head_acc,
                speed_acc=speed_acc,
                received_at=received_at,
                receiver_fix_id=fix_time,
                gps_source="gpsd",
                gps_time_s=_tpv_utc_seconds(fix_time),
                preassigned_fix_id=reserved_fix_id,
            )

        def unpack_and_record(message):
            received_at = monotonic()
            unpack(message)
            try:
                report = json.loads(message)
            except (TypeError, ValueError):
                return
            # Capture one consistent fix on the reader thread for the event loop.
            if isinstance(report, dict) and report.get("class") == "TPV":
                head_acc = _tpv_number(report.get("epd"))
                speed_acc = _tpv_number(report.get("eps"))
                total, used = satellites_used(stream.satellites)
                fix_time = stream.time
                snapshot = (
                    stream.lat,
                    stream.lon,
                    stream.alt,
                    stream.speed,
                    stream.track,
                    stream.mode,
                    (stream.epx, stream.epy, stream.epv),
                    (stream.pdop, stream.hdop, stream.vdop),
                    (used, total),
                    fix_time,
                    head_acc,
                    speed_acc,
                )
                if not self.quit_status:
                    loop.call_soon_threadsafe(
                        on_tpv_on_loop,
                        snapshot,
                        report,
                        received_at,
                        used if total else None,
                        stream.pdop,
                    )

        stream.unpack = unpack_and_record
        try:
            while not self.quit_status:
                await self.sleep()
                await self._update_course_altitude()
                self.get_sleep_time()
        finally:
            stream.unpack = unpack

    def _record_tpv_fix(self, report, received_at, num_sv, p_dop):
        device = report.get("device")
        fix_time = report.get("time")
        reserved_fix_id = None
        if not self.is_null_value(fix_time):
            key = (self._gnss_connection_epoch, fix_time)
            if key != self._tpv_fix_key:
                self._tpv_fix_key = key
                self._tpv_fix_id = self.reserve_gnss_fix_id(
                    received_at,
                    gps_source="gpsd",
                    receiver_fix_id=fix_time,
                )
            reserved_fix_id = self._tpv_fix_id
        fix_id = None if self.is_null_value(fix_time) else (device, fix_time)
        time_error = _tpv_number(report.get("ept"))
        self._record_gnss_fix(
            "gpsd",
            received_at,
            _tpv_utc_seconds(fix_time),
            heading_fix_id=fix_id,
            receiver_fix_id=fix_time,
            device=None if self.is_null_value(device) else device,
            fix_type=_tpv_number(report.get("mode")),
            lat=_tpv_number(report.get("lat")),
            lon=_tpv_number(report.get("lon")),
            h_msl=_tpv_number(report.get("altMSL")),
            height=_tpv_number(report.get("altHAE")),
            t_acc=round(time_error * 1e9) if time_error is not None else None,
            num_sv=num_sv,
            h_acc=_tpv_number(report.get("eph")),
            v_acc=_tpv_number(report.get("epv")),
            epx=_tpv_number(report.get("epx")),
            epy=_tpv_number(report.get("epy")),
            vel_n=_tpv_number(report.get("velN")),
            vel_e=_tpv_number(report.get("velE")),
            vel_d=_tpv_number(report.get("velD")),
            g_speed=_tpv_number(report.get("speed")),
            head_mot=_tpv_number(report.get("track")),
            s_acc=_tpv_number(report.get("eps")),
            head_acc=_tpv_number(report.get("epd")),
            p_dop=_tpv_number(p_dop),
        )
        return reserved_fix_id
