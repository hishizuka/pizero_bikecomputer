import os
import sqlite3
import signal
import shutil
import time
import asyncio
import traceback
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from threading import RLock

import numpy as np

from modules.app_logger import app_logger
from modules.helper.state import WHEEL_CIRCUMFERENCE_AUTO_STATUS
from modules.logger.imu_db import ImuDB
from modules.logger.log_db_writer import LogDBWriter
from modules.sensor.sensor_imu import motion_event_counts_since
from modules.utils.crdp import rdp
from modules.utils.cmd import exec_cmd
from modules.utils.date import datetime_myparser
from modules.utils.time import is_recording_active
from modules.utils.timer import Timer

_PARSE_ISO_DATETIME = datetime.fromisoformat
_UTC_FROM_TIMESTAMP = datetime.fromtimestamp


class LoggerCore:
    config = None
    sensor = None

    # for db
    con = None
    cur = None
    lock = None
    event = None

    # for timer
    values = {
        "count": 0,
        "count_lap": 0,
        "lap": 0,
        "elapsed_time": 0,  # [s]
        "start_time": None,
        "gross_ave_spd": 0,  # [km/h]
        "gross_diff_time": "00:00",  # "+-hh:mm" (string)
    }
    record_stats = {
        "pre_lap_avg": {},
        "lap_avg": {},
        "entire_avg": {},
        "pre_lap_max": {},
        "lap_max": {},
        "entire_max": {},
    }
    lap_keys = [
        "heart_rate",
        "cadence",
        "distance",
        "speed",
        "power",
        "accumulated_power",
        "total_ascent",
        "total_descent",
    ]
    # for power and cadence (including / not including zero)
    average = {
        "lap": {"cadence": {"count": 0, "sum": 0}, "power": {"count": 0, "sum": 0}},
        "entire": {"cadence": {"count": 0, "sum": 0}, "power": {"count": 0, "sum": 0}},
    }

    # for update_track
    pre_lat = None
    pre_lon = None

    # for store_short_log_for_update_track
    short_log_dist = []
    short_log_lat = []
    short_log_lon = []
    short_log_timestamp = []
    short_log_limit = 120
    short_log_available = True

    # for debug
    position_log = np.array([])

    resume_status = False
    last_timestamp = None
    _PERF_LOGGER_LOG_INTERVAL_SEC = 30.0
    _SQL_COMMIT_INTERVAL_SEC = 5.0
    _RESUME_UTC_TIMEOUT_SEC = 20.0
    _RESUME_UTC_POLL_SEC = 0.2
    _CONFIRMED_CLOCK_SHIFT_THRESHOLD_SEC = 0.5

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.short_log_lock = RLock()
        self.clear_short_log()
        self._db_writer = None
        self._closing = False
        self._initializing_sensors = False
        self._manual_generation = 0
        self._wheel_circumference_write = None
        self.imu_db = None
        self._riding_roll_imu_db = None
        self._motion_event_baseline = (None, (np.nan, np.nan))
        self._reset_ride_clock()
        self._next_record_id = 1
        self._clock_sync_group = 1
        # Emit debug metrics at a fixed cadence to reduce log volume.
        self._perf_logger_window = max(
            1,
            int(
                round(
                    self._PERF_LOGGER_LOG_INTERVAL_SEC
                    / max(self.config.G_LOGGING_INTERVAL, 0.001)
                )
            ),
        )
        self._init_perf_logger_metrics()

    @staticmethod
    def _to_float_or_nan(value):
        if value is None:
            return np.nan
        try:
            return float(value)
        except (TypeError, ValueError):
            app_logger.warning(
                "Skip invalid resume value for numeric field: %r (%s)",
                value,
                type(value).__name__,
            )
            return np.nan

    def _restore_np_state_from_log_db(self, window_size=None):
        """Rebuild Normalized Power state from recorded power samples."""
        sensor = self.sensor
        if sensor is None:
            return
        if window_size is None:
            window_size = sensor.np_window_size

        self.cur.execute(
            "SELECT power FROM BIKECOMPUTER_LOG "
            "WHERE power IS NOT NULL "
            "ORDER BY total_timer_time ASC, timestamp ASC"
        )
        rows = self.cur.fetchall()

        powers = np.fromiter((power for (power,) in rows), dtype=np.float64)
        powers = powers[~np.isnan(powers)]
        powers = np.maximum(powers, 0.0)

        restored_window = powers[-window_size:].tolist()
        np_window_sum = float(np.sum(restored_window))
        np_sum_ma4 = 0.0
        np_count_ma4 = 0

        if powers.size >= window_size:
            cumsum = np.concatenate(([0.0], np.cumsum(powers)))
            ma30 = (cumsum[window_size:] - cumsum[:-window_size]) / window_size
            np_sum_ma4 = float(np.sum(ma30**4))
            np_count_ma4 = int(ma30.size)

        sensor.np_window_30s = restored_window
        sensor.np_window_sum = float(np_window_sum)
        sensor.np_sum_ma4 = float(np_sum_ma4)
        sensor.np_count_ma4 = np_count_ma4

        integrated = sensor.values["integrated"]
        if np_count_ma4 > 0:
            integrated["normalized_power"] = (np_sum_ma4 / np_count_ma4) ** 0.25
        else:
            integrated["normalized_power"] = np.nan

    @staticmethod
    def _safe_stat(values, func, *args):
        if not values:
            return float("nan")
        return float(func(values, *args))

    def _init_perf_logger_metrics(self):
        self._perf_logger_calls = 0
        self._perf_logger_total_ms = []
        self._perf_logger_stats_ms_sum = 0.0
        self._perf_logger_sql_queue_ms_sum = 0.0
        self._perf_logger_short_log_ms_sum = 0.0
        self._perf_logger_send_online_ms_sum = 0.0
        self._perf_logger_send_online_calls = 0

    def _flush_imu_db(self):
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.flush()

    def _start_db_writer(self):
        if self._closing:
            return
        if self._db_writer is None:
            self._db_writer = LogDBWriter(
                self.config.G_LOG_DB,
                self._SQL_COMMIT_INTERVAL_SEC,
                on_commit=self._flush_imu_db,
                perf_window=self._perf_logger_window,
            )
        self._db_writer.start()

    @staticmethod
    def _log_background_flush_error(future):
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            app_logger.error("Background log DB flush failed: %s", exc)

    def _request_sql_flush(self, *, observe_error=False):
        if self._db_writer is None:
            return None
        future = self._db_writer.flush()
        if observe_error:
            future.add_done_callback(self._log_background_flush_error)
        return future

    async def _flush_sql_queue(self):
        future = self._request_sql_flush()
        if future is not None:
            await asyncio.wrap_future(future)

    def _flush_sql_queue_sync(self):
        future = self._request_sql_flush()
        if future is not None:
            future.result()

    async def _close_db_writer(self):
        writer = self._db_writer
        if writer is None:
            return
        try:
            await asyncio.wrap_future(writer.close())
        finally:
            await asyncio.to_thread(writer.join)
            if self._db_writer is writer:
                self._db_writer = None

    def _close_main_db(self):
        cur, con = self.cur, self.con
        self.cur = None
        self.con = None
        close_error = None
        if cur is not None:
            try:
                cur.close()
            except Exception as exc:
                close_error = exc
        if con is not None:
            try:
                con.close()
            except Exception as exc:
                if close_error is None:
                    close_error = exc
        if close_error is not None:
            raise close_error

    def _maybe_log_perf_logger_window(self):
        if self._perf_logger_calls < self._perf_logger_window:
            return

        total_avg_ms = self._safe_stat(self._perf_logger_total_ms, np.mean)
        total_p95_ms = self._safe_stat(self._perf_logger_total_ms, np.percentile, 95)
        total_max_ms = self._safe_stat(self._perf_logger_total_ms, np.max)
        stats_avg_ms = self._perf_logger_stats_ms_sum / self._perf_logger_calls
        sql_queue_avg_ms = self._perf_logger_sql_queue_ms_sum / self._perf_logger_calls
        short_log_avg_ms = self._perf_logger_short_log_ms_sum / self._perf_logger_calls
        send_online_avg_ms = (
            self._perf_logger_send_online_ms_sum / self._perf_logger_calls
        )
        queue_size = (
            self._db_writer.pending_size if self._db_writer is not None else -1
        )

        app_logger.debug(
            "[PERF_LOGGER] "
            f"win={self._perf_logger_window} "
            f"calls={self._perf_logger_calls} "
            f"total_avg_ms={total_avg_ms:.3f} "
            f"total_p95_ms={total_p95_ms:.3f} "
            f"total_max_ms={total_max_ms:.3f} "
            f"stats_avg_ms={stats_avg_ms:.3f} "
            f"sql_queue_avg_ms={sql_queue_avg_ms:.3f} "
            f"short_log_avg_ms={short_log_avg_ms:.3f} "
            f"send_online_avg_ms={send_online_avg_ms:.3f} "
            f"send_online_calls={self._perf_logger_send_online_calls} "
            f"queue_size={queue_size} "
            f"count={self.values['count']} "
            f"lap={self.values['lap']}"
        )

        self._init_perf_logger_metrics()

    def start_coroutine(self):
        try:
            self.count_up_lock = False
            self.config.loop.add_signal_handler(signal.SIGALRM, self.count_up)
            signal.setitimer(
                signal.ITIMER_REAL,
                self.config.G_LOGGING_INTERVAL,
                self.config.G_LOGGING_INTERVAL,
            )
        except:
            # for windows
            traceback.print_exc()

    def delay_init(self):
        from .course import Course
        from .logger import logger_csv, logger_fit
        from . import sensor_core

        if self.config.G_DEBUG:
            self.imu_db = ImuDB(
                os.path.splitext(self.config.G_LOG_DB)[0] + ".imu.db",
                self._SQL_COMMIT_INTERVAL_SEC,
            )
        # The IMU reads state before the GPS is visible through self.sensor.
        self._initializing_sensors = True
        try:
            self.sensor = sensor_core.SensorCore(self.config)
        finally:
            self._initializing_sensors = False
        self.sensor.imu_db = self.imu_db
        if self.imu_db is not None:
            self.sensor.sensor_ant.on_wheel_event = self._record_wheel_event
            self.sensor.sensor_ble.on_wheel_event = self._record_wheel_event
        self.sensor.sensor_gps.imu_db = self.imu_db
        self.sensor.heading_diagnostics.imu_db = self.imu_db
        self.sensor.sensor_i2c.imu_db = self.imu_db
        self.sensor.sensor_i2c._heading_yaw.imu_db = self.imu_db
        self.sensor.magnetic_heading_correction.imu_db = self.imu_db
        self.course = Course(self.config)
        self.logger_csv = logger_csv.LoggerCsv(self.config)
        self.logger_fit = logger_fit.LoggerFit(self.config)

        self.course.load()

        for k in self.lap_keys:
            self.record_stats["pre_lap_avg"][k] = 0
            self.record_stats["lap_avg"][k] = 0
            self.record_stats["entire_avg"][k] = 0
            self.record_stats["pre_lap_max"][k] = 0
            self.record_stats["lap_max"][k] = 0
            self.record_stats["entire_max"][k] = 0

        # sqlite3
        # usage of sqlite3 is "insert" only, so check_same_thread=False
        self.con = sqlite3.connect(self.config.G_LOG_DB, check_same_thread=False)
        self.cur = self.con.cursor()
        self.init_db()
        self.cur.execute("SELECT timestamp FROM BIKECOMPUTER_LOG LIMIT 1")
        first_row = self.cur.fetchone()
        if first_row is None:
            self.reset()
            self._init_record_sequence()
        else:
            self.resume()
            self.resume_status = True
            estimator = self.sensor.wheel_circumference_estimator
            estimator.status = self.config.state.get_value(
                WHEEL_CIRCUMFERENCE_AUTO_STATUS, estimator.status
            )
        self.sensor.initialize_magnetic_heading_correction(
            resume=first_row is not None,
            last_confirmed_ride_utc=self.last_confirmed_ride_utc,
            trusted_now_utc=self.trusted_utc_now(),
        )
        self.sensor.sensor_i2c._try_apply_pending_stationary_bias()
        # Complete startup reads before handing log.db ownership to the writer thread.
        self._close_main_db()
        self._start_db_writer()
        self.sensor.start_coroutine()

    def _record_wheel_event(
        self, received_at, source, device_id, event_time, revs, new_event, speed
    ):
        self.imu_db.put(
            "wheel_event",
            received_at,
            source,
            device_id,
            event_time,
            revs,
            new_event,
            speed,
            self.config.G_WHEEL_CIRCUMFERENCE,
        )

    async def resume_start_stop(self):
        if not self.resume_status:
            return

        # resume START/STOP status if temporary values exist
        self.config.G_MANUAL_STATUS = self.config.state.get_value(
            "G_MANUAL_STATUS", self.config.G_MANUAL_STATUS
        )
        if self.config.G_MANUAL_STATUS == "START":
            self.config.G_MANUAL_STATUS = "STOP"
            if await self.restore_utc_time():
                self.start_and_stop_manual()

    async def restore_utc_time(self) -> bool:
        """Wait for UTC and report whether automatic START is still requested."""
        gps = self.sensor.sensor_gps
        generation = self._manual_generation
        deadline = time.monotonic() + self._RESUME_UTC_TIMEOUT_SEC
        while generation == self._manual_generation and not is_recording_active(
            self.config
        ):
            # Only the GNSS callback knows the measured offset. It may still be queued.
            if not self._resume_pending_utc_sync or gps.is_utc_ready:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._anchor_ride_clock()
                return True
            await asyncio.sleep(min(self._RESUME_UTC_POLL_SEC, remaining))
        return False

    def _stop_imu_log(self):
        if (db := self.imu_db) is not None and db.active:
            if hasattr(self.sensor, "flush_gnss_fix_traces"):
                self.sensor.flush_gnss_fix_traces()
            self.sensor.sensor_i2c.flush_imu_log()
            db.stop()

    async def quit(self):
        self._closing = True
        primary_error = None
        try:
            if self.imu_db is not None and self.imu_db.active:
                self._stop_imu_log()
            else:
                self.sensor.sensor_i2c.flush_imu_log()
            await self.sensor.sensor_i2c.wait_gyro_bias_save()
            await self.sensor.quit()
            if self._wheel_circumference_write is not None:
                await self._wheel_circumference_write
            if (db := self.imu_db or self._riding_roll_imu_db) is not None:
                await asyncio.to_thread(db.close)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            writer_error = None
            try:
                await self._close_db_writer()
            except BaseException as exc:
                writer_error = exc
                if primary_error is None:
                    raise
                app_logger.exception("Failed to close log DB writer during quit")
            finally:
                try:
                    self._close_main_db()
                except BaseException:
                    if primary_error is None and writer_error is None:
                        raise
                    app_logger.exception("Failed to close main log DB during quit")

    def remove_handler(self):
        signal.setitimer(signal.ITIMER_REAL, 0)
        self.config.loop.remove_signal_handler(signal.SIGALRM)

    def init_db(self):
        self.create_table_sql = """CREATE TABLE BIKECOMPUTER_LOG(
      timestamp DATETIME,
      lap INTEGER,
      timer INTEGER,
      total_timer_time INTEGER,
      elapsed_time INTEGER,
      position_lat FLOAT,
      position_long FLOAT,
      raw_lat FLOAT,
      raw_long FLOAT,
      gps_altitude FLOAT,
      raw_gps_altitude FLOAT,
      gps_speed FLOAT,
      gps_distance FLOAT,
      gps_mode INTEGER,
      gps_used_sats INTEGER,
      gps_total_sats INTEGER,
      gps_position_quality_state INTEGER,
      gps_position_quality_reason INTEGER,
      gps_position_distance_ratio FLOAT,
      gps_position_distance_error FLOAT,
      distance_source INTEGER,
      heading_gps_deg INTEGER,
      gps_epx FLOAT,
      gps_epy FLOAT,
      gps_epv FLOAT,
      gps_pdop FLOAT,
      gps_hdop FLOAT,
      gps_vdop FLOAT,
      heart_rate INTEGER,
      cadence INTEGER,
      distance FLOAT,
      speed FLOAT,
      power INTEGER,
      accumulated_power INTEGER,
      temperature FLOAT,
      temperature_source TEXT,
      baro_temperature FLOAT,
      imu_temperature FLOAT,
      imu_temperature_source TEXT,
      pressure FLOAT,
      humidity INTEGER,
      altitude FLOAT,
      course_altitude FLOAT,
      dem_altitude FLOAT,
      wind_speed FLOAT,
      wind_direction INT,
      heading_deg FLOAT,
      heading_source TEXT,
      light INTEGER,
      battery_percentage FLOAT,
      voltage_battery FLOAT,
      current_battery FLOAT,
      cpu_percent INTEGER,
      system_cpu_percent INTEGER,
      total_ascent FLOAT,
      total_descent FLOAT,
      lap_heart_rate INTEGER,
      lap_cadence INTEGER,
      lap_distance FLOAT,
      lap_speed FLOAT,
      lap_power INTEGER,
      lap_accumulated_power INTEGER,
      lap_total_ascent FLOAT,
      lap_total_descent FLOAT,
      avg_heart_rate INTEGER,
      avg_cadence INTEGER,
      avg_speed FLOAT,
      avg_power INTEGER,
      lap_cad_count INTEGER,
      lap_cad_sum INTEGER,
      avg_cad_count INTEGER,
      avg_cad_sum INTEGER,
      lap_power_count INTEGER,
      lap_power_sum INTEGER,
      avg_power_count INTEGER,
      avg_power_sum INTEGER,
      record_id INTEGER UNIQUE,
      clock_pending INTEGER NOT NULL DEFAULT 0,
      clock_sync_group INTEGER NOT NULL DEFAULT 0
    )"""
        declarations = (
            self.create_table_sql.split("(", 1)[1].rsplit(")", 1)[0].split(",")
        )
        expected_columns = [
            (parts[0], parts[1].upper())
            for parts in (declaration.split() for declaration in declarations)
        ]
        column_names = ["rowid"] + [name for name, _ in expected_columns]
        placeholders = ",".join(["?"] * len(column_names))
        self._log_insert_sql = (
            f"INSERT INTO BIKECOMPUTER_LOG ({','.join(column_names)}) "
            f"VALUES({placeholders})"
        )
        current_columns = [
            (row[1], row[2].upper())
            for row in self.cur.execute("PRAGMA table_info(BIKECOMPUTER_LOG)")
        ]
        if current_columns == expected_columns:
            return
        if current_columns:
            log_db_moved = self.config.G_LOG_DB + datetime.now().strftime(
                "-old_layout-%Y%m%d%H%M%S%f"
            )
            self._close_main_db()

            shutil.move(self.config.G_LOG_DB, log_db_moved)
            self._archive_imu_db(log_db_moved + ".imu.db")
            app_logger.info(
                f"The layout of {self.config.G_LOG_DB} is changed to {log_db_moved}"
            )

            self.con = sqlite3.connect(self.config.G_LOG_DB, check_same_thread=False)
            self.cur = self.con.cursor()
        self.con.execute(self.create_table_sql)
        self.cur.execute("CREATE INDEX lap_index ON BIKECOMPUTER_LOG(lap)")
        self.cur.execute(
            "CREATE INDEX total_timer_time_index ON BIKECOMPUTER_LOG(total_timer_time)"
        )
        self.cur.execute("CREATE INDEX timestamp_index ON BIKECOMPUTER_LOG(timestamp)")
        self.con.commit()
        self._next_record_id = 1
        self._clock_sync_group = 1

    def _init_record_sequence(self):
        max_rowid, max_record, max_group = self.cur.execute(
            "SELECT MAX(rowid), MAX(record_id), MAX(clock_sync_group) "
            "FROM BIKECOMPUTER_LOG"
        ).fetchone()
        # The diagnostic writer can commit before log.db during a power loss.
        max_imu = self.imu_db.max_record_id() if self.imu_db is not None else 0
        self._next_record_id = max(max_rowid or 0, max_record or 0, max_imu) + 1
        self._clock_sync_group = (max_group or 0) + 1

    def count_up(self):
        self.calc_gross()
        if self.config.G_STOPWATCH_STATUS != "START" or self.count_up_lock:
            return
        self.count_up_lock = True
        try:
            self.values["count"] += 1
            self.values["count_lap"] += 1
            self._enqueue_record_log()
        finally:
            self.count_up_lock = False

    def get_recording_control_action(self, press):
        """Select one action using the existing manual state and ride start time."""
        if self.config.G_MANUAL_STATUS == "START":
            return {"short": "count_laps", "long": "start_and_stop_manual"}[press]
        return {
            "short": "start_and_stop_manual",
            "long": "reset_count" if self.values["start_time"] is not None else None,
        }[press]

    def start_and_stop_manual(self):
        popup_extra = ""
        pre_status = self.config.G_MANUAL_STATUS
        display_flash_short = True

        if self.config.G_MANUAL_STATUS != "START":
            app_logger.info(f"->M START")
            self.start_and_stop("STOP", play_buzzer=False)
            self.config.G_MANUAL_STATUS = "START"
            if self.config.gui is not None:
                self.config.gui.change_start_stop_button(self.config.G_MANUAL_STATUS)
            if self.imu_db is not None:
                self.imu_db.start()
                self._start_motion_event_interval()
                self.sensor.sensor_i2c.record_imu_calibration()
                self.sensor.magnetic_heading_correction.record_model_state()
            if self.values["start_time"] is None:
                start_mono_s = time.monotonic()
                start_dt = datetime.now(timezone.utc)
                self._anchor_ride_clock(start_dt.timestamp(), start_mono_s)
                self.values["start_time"] = int(start_dt.timestamp())
                self._start_time_untrusted_clock = self._has_unsynced_real_gps()
                self._resumed_min_elapsed_s = 0.0
                self._anchor_elapsed_time(base_elapsed_s=0.0)
            elif (
                self._resume_pending_utc_sync and self._pending_sync_rowid_range is None
            ):
                # All pending rows must share one pre-sync clock anchor.
                self._anchor_ride_clock()

            if pre_status == "INIT" and not np.isnan(
                self.sensor.values["integrated"]["dem_altitude"]
            ):
                asyncio.create_task(
                    self.sensor.sensor_i2c.update_sealevel_pa(
                        self.sensor.values["integrated"]["dem_altitude"]
                    )
                )
                popup_extra = (
                    "<br /><font size=small>altitude corrected: {}m</font>".format(
                        int(self.sensor.values["integrated"]["dem_altitude"])
                    )
                )

        else:
            display_flash_short = False
            app_logger.info(f"->M STOP")
            self.start_and_stop("START", play_buzzer=False)
            self.config.G_MANUAL_STATUS = "STOP"
            self._stop_imu_log()
            if self.config.gui is not None:
                self.config.gui.change_start_stop_button(self.config.G_MANUAL_STATUS)

        if self.sensor is not None:
            recording = self.config.G_MANUAL_STATUS == "START"
            if self.sensor.ride_sensor is not None:
                self.sensor.ride_sensor.set_recording(recording)

        # show message
        self.config.gui.show_popup(
            self.config.G_MANUAL_STATUS + popup_extra,
            3,
            buzzer_sound=None,
        )
        if display_flash_short:
            self.config.display.screen_flash_short()
        else:
            self.config.display.screen_flash_long()

        self.config.state.set_value(
            "G_MANUAL_STATUS", self.config.G_MANUAL_STATUS, force_apply=True
        )

        if self.config.G_AUTO_WIFI_OFF and self.config.G_MANUAL_STATUS == "STOP":
            asyncio.create_task(
                asyncio.to_thread(self.config.network.set_wifi_enabled, True)
            )

        # send online
        if self.config.api is not None and self.config.api.livetrack_enabled():
            self.config.api.send_livetrack_data(quick_send=True)

        if self.config.G_AUTO_WIFI_OFF and self.config.G_MANUAL_STATUS == "START":
            asyncio.create_task(
                asyncio.to_thread(self.config.network.set_wifi_enabled, False)
            )

    def start_and_stop(self, status=None, play_buzzer=True):
        if status is not None:
            # Manual commands supply a status, auto-pause only toggles it.
            self._manual_generation += 1
            self.config.G_STOPWATCH_STATUS = status
        if self.config.G_STOPWATCH_STATUS != "START":
            self.config.G_STOPWATCH_STATUS = "START"
            self._start_motion_event_interval()
            app_logger.info(f"->START")
        else:
            self.config.G_STOPWATCH_STATUS = "STOP"
            if self.sensor is not None:
                self.sensor.pause_recording()
            self._request_sql_flush(observe_error=True)
            app_logger.info(f"->STOP")
        if play_buzzer and self.config.buzzer is not None:
            self.config.buzzer.play(
                "sgx-ca600-start"
                if self.config.G_STOPWATCH_STATUS == "START"
                else "sgx-ca600-stop"
            )

    def sync_stopwatch_status_to_manual(self):
        stopwatch_status = self.config.G_STOPWATCH_STATUS
        manual_status = self.config.G_MANUAL_STATUS
        if stopwatch_status == manual_status:
            return
        app_logger.info(
            "G_STOPWATCH_STATUS differs from G_MANUAL_STATUS: "
            f"{stopwatch_status} -> {manual_status}"
        )
        self.config.G_STOPWATCH_STATUS = manual_status
        if manual_status == "START":
            self._start_motion_event_interval()

    def _start_motion_event_interval(self):
        if self.sensor is not None and (db := self.imu_db) is not None and db.active:
            i2c = self.sensor.values["I2C"]
            self._motion_event_baseline = i2c["motion_event_epoch"], i2c["motion_event_totals"]

    def _record_log_and_flush(self):
        self._enqueue_record_log()
        self._request_sql_flush(observe_error=True)

    def count_laps(self):
        if self.values["count"] == 0 or self.values["count_lap"] == 0:
            return
        lap_time = self.values["count_lap"]
        self.values["lap"] += 1
        self.values["count_lap"] = 0
        for k in self.lap_keys:
            self.record_stats["pre_lap_avg"][k] = self.record_stats["lap_avg"][k]
            self.record_stats["pre_lap_max"][k] = self.record_stats["lap_max"][k]
            self.record_stats["lap_max"][k] = 0
            self.record_stats["lap_avg"][k] = 0
        for k2 in ["cadence", "power"]:
            self.average["lap"][k2]["count"] = 0
            self.average["lap"][k2]["sum"] = 0
        self._record_log_and_flush()
        app_logger.info(f"->LAP:{self.values['lap']}")

        if self.config.buzzer is not None:
            self.config.buzzer.play("sgx-ca600-lap")

        # show message
        newline = "<br />" if not self.config.gui.horizontal else ""
        pre_lap_avg = self.record_stats["pre_lap_avg"]
        dist_str = round(pre_lap_avg["distance"] / 1000, 1)
        hour_sec = divmod(lap_time, 3600)
        min_sec = divmod(hour_sec[1], 60)
        lap_time_str = f"{hour_sec[0]}:{min_sec[0]:02}"
        lap_message = (
            f"LAP {self.values['lap']} {newline}({dist_str} km, {lap_time_str})"
        )

        u = self.config.gui.gui_config.G_UNIT
        value_message = (
            f"{(pre_lap_avg['speed'] * 3.6):{u['Speed'][0]}} {u['Speed'][1]}"
        )
        sensor_items = []
        if self.config.is_sensor_configured("HR"):
            sensor_items.append(
                f"{pre_lap_avg['heart_rate']:{u['HeartRate'][0]}} {u['HeartRate'][1]}"
            )
        if self.config.is_sensor_configured("PWR"):
            sensor_items.append(
                f"{pre_lap_avg['power']:{u['Power'][0]}} {u['Power'][1]}"
            )
        if sensor_items:
            line_sep = newline if newline else ", "
            value_message += f"{line_sep}{', '.join(sensor_items)}"

        self.config.gui.show_popup_multiline(
            lap_message,
            value_message,
            timeout=10,  # [s]
            buzzer_sound=None,
        )
        self.config.display.screen_flash_short()

    @staticmethod
    def _fit_time_range_valid(start_date, end_date):
        from .logger.logger_fit import LoggerFit

        # An unresolved RTC reset can predate the FIT epoch or overflow
        # the uint32 elapsed-time field (milliseconds). Keep the DB and CSV.
        if (
            start_date.replace(tzinfo=None) < LoggerFit.epoch_datetime
            or (end_date - start_date).total_seconds() * 1000 >= 2**32 - 1
        ):
            app_logger.warning(
                "Skipping FIT export for unrepresentable ride times: %s to %s",
                start_date,
                end_date,
            )
            return False
        return True

    def reset_count(self):
        self._manual_generation += 1
        if self.config.G_MANUAL_STATUS == "START":
            return False

        if self.config.api is not None:
            self.config.api.send_garmin_livetrack_stop()

        if self.values["count"] > 0:
            # reset
            if self.config.buzzer is not None:
                self.config.buzzer.play("sgx-ca600-save")
            self.config.display.screen_flash_long()

            self._flush_sql_queue_sync()

            # get start date and end_date of the current log
            start_date, end_date = self.logger_fit.get_db_start_end_dates()

            if start_date is None and end_date is None:
                app_logger.info("No log found, nothing to write")
                return False

            start_date_local = start_date.astimezone().strftime("%Y-%m-%d_%H-%M-%S")

            filename = os.path.join(self.config.G_LOG_DIR, start_date_local)
            fit_text = f"Write fit({self.logger_fit.mode}):"
            csv_text = f"Write csv{' ' * (len(self.logger_fit.mode) + 2)}:"

            timers = [
                Timer(auto_start=False, auto_log=True, text=f"{csv_text} {{:0.4f}} sec"),
                Timer(auto_start=False, auto_log=True, text=f"{fit_text} {{:0.4f}} sec"),
                Timer(auto_start=False, auto_log=True, text="DELETE : {:0.4f} sec"),
            ]

            if self.config.G_LOG_WRITE_CSV:
                with timers[0]:
                    csv_filename = f"{filename}.csv"
                    if not self.logger_csv.write_log(csv_filename):
                        app_logger.warning(f"Failed to write csv: {csv_filename}")
                        return False

            if self.config.G_LOG_WRITE_FIT and self._fit_time_range_valid(
                start_date, end_date
            ):
                with timers[1]:
                    fit_filename = f"{filename}.fit"
                    if not self.logger_fit.write_log(fit_filename, start_date, end_date):
                        app_logger.warning(f"Failed to write fit: {fit_filename}")
                        return False

            # Close only after exports succeed so a failed save remains usable.
            if self._db_writer is not None:
                self._db_writer.close_connection().result()
            else:
                self._close_main_db()

            # backup and reset database
            with timers[2]:
                shutil.move(
                    self.config.G_LOG_DB,
                    f"{self.config.G_LOG_DB}-{start_date_local}",
                )

                # Reinitialize schema on a fresh DB before handing back to the writer.
                self.con = sqlite3.connect(self.config.G_LOG_DB, check_same_thread=False)
                self.cur = self.con.cursor()
                self.init_db()
                if self._db_writer is not None:
                    self._close_main_db()
            self._archive_imu_db(filename + ".imu.db")
        else:
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            self._archive_imu_db(os.path.join(self.config.G_LOG_DIR, stamp + ".imu.db"))

        self.reset()

        # reset temporary values
        self.config.state.reset()

        # reset accumulated values
        self.sensor.reset()
        # reset course index
        self.course.index.reset()

        return True

    def apply_wheel_circumference_estimate(self, now, result):
        estimator = self.sensor.wheel_circumference_estimator
        self.config.state.values[WHEEL_CIRCUMFERENCE_AUTO_STATUS] = estimator.status
        result["elapsed_s"] = int(now.timestamp() - self.values["start_time"])
        result["written"] = False
        outcome = Future()
        if self.imu_db is not None:
            self.imu_db.event("wheel_circumference_auto", details_future=outcome)

        if result["reason"] == "updated":
            self.config.G_WHEEL_CIRCUMFERENCE = result["new_mm"] / 1000
            loop = asyncio.get_running_loop()
            self._wheel_circumference_write = loop.run_in_executor(
                None, self._save_wheel_circumference, result, outcome
            )
        else:
            self._log_wheel_circumference(result, outcome)

    def _save_wheel_circumference(self, result, outcome):
        try:
            self.config.setting.write_config()
            result["written"] = True
        except OSError as error:
            result["reason"] = "write_failed"
            result["error"] = str(error)
        finally:
            self._log_wheel_circumference(result, outcome)

    @staticmethod
    def _log_wheel_circumference(result, outcome):
        outcome.set_result(result)
        app_logger.info("[WHEEL_CIRCUMFERENCE_AUTO] %s", result)

    def _archive_imu_db(self, destination):
        if (db := self.imu_db or self._riding_roll_imu_db) is not None:
            db.archive(destination)
        else:
            path = os.path.splitext(self.config.G_LOG_DB)[0] + ".imu.db"
            if os.path.exists(path):
                os.rename(path, destination)

    def record_riding_roll(self, **details):
        db = self.imu_db or self._riding_roll_imu_db
        if db is None:
            path = os.path.splitext(self.config.G_LOG_DB)[0] + ".imu.db"
            db = self._riding_roll_imu_db = ImuDB(path, self._SQL_COMMIT_INTERVAL_SEC)
        # Normal rides open the IMU database only for the calibration event.
        event_only = not db.active
        if event_only:
            db.start()
        outcome = Future()
        outcome.set_result(details)
        db.event("riding_roll_auto", details_future=outcome)
        if event_only:
            db.stop()

    def _reset_ride_clock(self):
        self.last_confirmed_ride_utc = None
        self._clock_utc_confirmed = False
        self._clock_utc_base_s = None
        self._clock_mono_base_s = None
        self._elapsed_base_s = 0.0
        self._elapsed_anchor_mono_s = None
        self._elapsed_anchor_start_time = None
        self._resumed_min_elapsed_s = 0.0
        self._resume_pending_utc_sync = False
        self._start_time_untrusted_clock = False
        self._pending_sync_rowid_range = None

    def reset(self):
        self._reset_ride_clock()
        self.values.update(count=0, count_lap=0, lap=0, elapsed_time=0, start_time=None)
        self.values["gross_ave_spd"] = 0
        self.values["gross_diff_time"] = "00:00"

        for k in self.lap_keys:
            self.record_stats["pre_lap_avg"][k] = 0
            self.record_stats["lap_avg"][k] = 0
            self.record_stats["entire_avg"][k] = 0
            self.record_stats["pre_lap_max"][k] = 0
            self.record_stats["lap_max"][k] = 0
            self.record_stats["entire_max"][k] = 0
        for k1 in self.average.keys():
            for k2 in ["cadence", "power"]:
                self.average[k1][k2]["count"] = 0
                self.average[k1][k2]["sum"] = 0

    def reset_course(self, delete_course_file=False, replace=False):
        self.config.gui.reset_course()
        self.course.reset(delete_course_file=delete_course_file, replace=replace)
        self.course.index.reset()

    def set_new_course(self, course_file, prepared_course=None):
        if prepared_course is None:
            self.course.load(course_file)
            return

        self.course = prepared_course
        self.course.activate(course_file)

    async def record_log(self):
        self._enqueue_record_log()

    def _enqueue_record_log(self):
        # need to detect location delta for smart recording
        if self._closing:
            return

        record_start = time.perf_counter()
        # get present value
        value = self.sensor.values["integrated"]

        stats_start = time.perf_counter()
        # update lap stats if value is not Null
        for k, v in value.items():
            # skip when null value(np.nan)
            if k not in [
                "heart_rate",
                "cadence",
                "speed",
                "power",
                "distance",
                "accumulated_power",
            ]:
                continue
            if np.isnan(v):
                continue
            # get average
            if k in ["heart_rate", "cadence", "speed", "power"]:
                x1 = t1 = 0  # for lap_avg = x1 / t1
                x2 = t2 = 0  # for entire_ave = x2 / t2

                # heart_rate : hr_sum / t
                # speed : distance / t
                # power : power_sum / t (exclude/include zero)
                # cadence : cad_sum / t (exclude/include zero)
                if k in ["heart_rate"]:
                    x1 = (
                        self.record_stats["lap_avg"][k] * (self.values["count_lap"] - 1)
                        + v
                    )
                    t1 = self.values["count_lap"]
                    x2 = (
                        self.record_stats["entire_avg"][k] * (self.values["count"] - 1)
                        + v
                    )
                    t2 = self.values["count"]
                elif k in ["speed"]:
                    x1 = self.record_stats["lap_avg"]["distance"]  # [m]
                    t1 = self.values["count_lap"]  # [s]
                    x2 = value["distance"]  # [m]
                    t2 = self.values["count"]  # [s]
                # average including/excluding zero (cadence, power)
                elif k in ["cadence", "power"]:
                    if v == 0 and not self.config.G_AVERAGE_INCLUDING_ZERO[k]:
                        continue
                    for l_e in ["lap", "entire"]:
                        self.average[l_e][k]["sum"] += v
                        self.average[l_e][k]["count"] += 1
                    x1 = self.average["lap"][k]["sum"]
                    t1 = self.average["lap"][k]["count"]
                    x2 = self.average["entire"][k]["sum"]
                    t2 = self.average["entire"][k]["count"]
                # update lap average
                if t1 > 0:
                    self.record_stats["lap_avg"][k] = x1 / t1
                if t2 > 0:
                    self.record_stats["entire_avg"][k] = x2 / t2
            # get lap distance, accumulated_power
            elif k in ["distance", "accumulated_power"]:
                # v is valid value
                x1 = self.record_stats["pre_lap_max"][k]
                if np.isnan(x1):
                    x1 = 0
                self.record_stats["lap_avg"][k] = v - x1

            # update max
            if k in ["heart_rate", "cadence", "speed", "power"]:
                if self.record_stats["lap_max"][k] < v:
                    self.record_stats["lap_max"][k] = v
                if self.record_stats["entire_max"][k] < v:
                    self.record_stats["entire_max"][k] = v
            elif k in ["distance", "accumulated_power"]:
                self.record_stats["lap_max"][k] = v

        # get lap total_ascent, total_descent
        for k in ["total_ascent", "total_descent"]:
            x1 = self.record_stats["pre_lap_max"][k]
            x2 = self.sensor.values["I2C"][k]
            self.record_stats["lap_avg"][k] = x2 - x1
            self.record_stats["lap_max"][k] = x2

        stats_elapsed_ms = (time.perf_counter() - stats_start) * 1000.0

        ## SQLite
        sql_queue_start = time.perf_counter()
        record_mono_s = time.monotonic()
        now_time = self._ride_now_utc(record_mono_s)
        now_time_str = now_time.isoformat(sep=" ")
        # Refresh elapsed_time at row enqueue so LAP rows right after clock sync
        # never inherit a stale value from before the previous 1 Hz tick.
        if (
            self._elapsed_anchor_mono_s is not None
            and self._elapsed_anchor_start_time == self.values["start_time"]
        ):
            self.values["elapsed_time"] = max(0, int(self._current_elapsed_s()))
        record_id = self._next_record_id
        self._next_record_id += 1
        pending = self._start_time_untrusted_clock or self._resume_pending_utc_sync
        if pending:
            if self._pending_sync_rowid_range is None:
                self._pending_sync_rowid_range = [record_id, record_id]
            else:
                self._pending_sync_rowid_range[1] = record_id
        if hasattr(self.sensor, "record_gnss_fix_logged"):
            self.sensor.record_gnss_fix_logged(
                self.sensor.values["GPS"].get("gnss_fix_id"),
                record_mono_s,
            )
        if self.imu_db is not None and self.imu_db.active:
            i2c = self.sensor.values["I2C"]
            epoch, totals = i2c["motion_event_epoch"], i2c["motion_event_totals"]
            baseline_epoch, baseline_totals = self._motion_event_baseline
            self.imu_db.put(
                "ride_sample", record_id, now_time.isoformat(), self.values["count"],
                value["heading_magnetic_raw_deg"], value["heading_magnetic_deg"],
                value["heading_selection_reason"], i2c["pitch"], i2c["roll"], i2c["m_stat"],
                *(motion_event_counts_since(totals, baseline_totals)
                  if epoch == baseline_epoch else (None, None)),
            )
            self._motion_event_baseline = epoch, totals
        sql_values = (
            now_time_str,
            self.values["lap"],
            self.values["count_lap"],
            self.values["count"],
            self.values["elapsed_time"],
            ###
            self.sensor.values["GPS"]["lat"],
            self.sensor.values["GPS"]["lon"],
            self.sensor.values["GPS"]["raw_lat"],
            self.sensor.values["GPS"]["raw_lon"],
            self.sensor.values["GPS"]["alt"],
            self.sensor.values["GPS"]["raw_alt"],
            self.sensor.values["GPS"]["speed"],
            self.sensor.values["GPS"]["distance"],
            self.sensor.values["GPS"]["mode"],
            self.sensor.values["GPS"]["used_sats"],
            self.sensor.values["GPS"]["total_sats"],
            value["gps_position_quality_state"],
            value["gps_position_quality_reason"],
            value["gps_position_distance_ratio"],
            value["gps_position_distance_error"],
            value["distance_source"],
            value["heading_gps_deg"],
            self.sensor.values["GPS"]["epx"],
            self.sensor.values["GPS"]["epy"],
            self.sensor.values["GPS"]["epv"],
            self.sensor.values["GPS"]["pdop"],
            self.sensor.values["GPS"]["hdop"],
            self.sensor.values["GPS"]["vdop"],
            ###
            value["heart_rate"],
            value["cadence"],
            value["distance"],
            value["speed"],
            value["power"],
            value["accumulated_power"],
            ###
            value["temperature"],
            value["temperature_source"],
            value["baro_temperature"],
            value["imu_temperature"],
            value["imu_temperature_source"],
            self.sensor.values["I2C"]["pressure"],
            self.sensor.values["I2C"]["humidity"],
            self.sensor.values["I2C"]["altitude"],
            self.course.index.altitude,
            value["dem_altitude"],
            value["wind_speed"],
            value["wind_direction"],
            value["heading_deg"],
            value["heading_source"],
            self.sensor.values["I2C"]["light"],
            self.sensor.values["I2C"]["battery_percentage"],
            self.sensor.values["I2C"]["voltage_battery"],
            self.sensor.values["I2C"]["current_battery"],
            value["cpu_percent"],
            value["system_cpu_percent"],
            self.sensor.values["I2C"]["total_ascent"],
            self.sensor.values["I2C"]["total_descent"],
            ###
            self.record_stats["lap_avg"]["heart_rate"],
            self.record_stats["lap_avg"]["cadence"],
            self.record_stats["lap_avg"]["distance"],
            self.record_stats["lap_avg"]["speed"],
            self.record_stats["lap_avg"]["power"],
            self.record_stats["lap_avg"]["accumulated_power"],
            self.record_stats["lap_avg"]["total_ascent"],
            self.record_stats["lap_avg"]["total_descent"],
            ###
            self.record_stats["entire_avg"]["heart_rate"],
            self.record_stats["entire_avg"]["cadence"],
            self.record_stats["entire_avg"]["speed"],
            self.record_stats["entire_avg"]["power"],
            ###
            self.average["lap"]["cadence"]["count"],
            self.average["lap"]["cadence"]["sum"],
            self.average["entire"]["cadence"]["count"],
            self.average["entire"]["cadence"]["sum"],
            self.average["lap"]["power"]["count"],
            self.average["lap"]["power"]["sum"],
            self.average["entire"]["power"]["count"],
            self.average["entire"]["power"]["sum"],
            record_id,
            int(pending),
            self._clock_sync_group,
        )
        if self._db_writer is None:
            self._start_db_writer()
        self._db_writer.execute(self._log_insert_sql, (record_id, *sql_values))
        sql_queue_elapsed_ms = (time.perf_counter() - sql_queue_start) * 1000.0

        short_log_start = time.perf_counter()
        self.store_short_log_for_update_track(
            value["distance"],
            self.sensor.values["GPS"]["lat"],
            self.sensor.values["GPS"]["lon"],
            now_time,
        )
        short_log_elapsed_ms = (time.perf_counter() - short_log_start) * 1000.0

        # send online
        send_online_elapsed_ms = 0.0
        api_helper = getattr(self.config, "api", None)
        if api_helper is not None and api_helper.livetrack_enabled():
            send_online_start = time.perf_counter()
            self.config.api.send_livetrack_data(quick_send=False)
            send_online_elapsed_ms = (time.perf_counter() - send_online_start) * 1000.0

        record_elapsed_ms = (time.perf_counter() - record_start) * 1000.0
        self._perf_logger_calls += 1
        self._perf_logger_total_ms.append(record_elapsed_ms)
        self._perf_logger_stats_ms_sum += stats_elapsed_ms
        self._perf_logger_sql_queue_ms_sum += sql_queue_elapsed_ms
        self._perf_logger_short_log_ms_sum += short_log_elapsed_ms
        self._perf_logger_send_online_ms_sum += send_online_elapsed_ms
        if api_helper is not None and api_helper.livetrack_enabled():
            self._perf_logger_send_online_calls += 1
        self._maybe_log_perf_logger_window()

    def _has_unsynced_real_gps(self):
        gps = getattr(self.sensor, "sensor_gps", None)
        return gps is not None and gps.is_real and not gps.is_utc_ready

    def trusted_utc_now(self, mono_s=None) -> float | None:
        if (
            self._initializing_sensors or self._resume_pending_utc_sync
            or self._start_time_untrusted_clock
        ):
            return None
        if (
            self._clock_utc_confirmed
            and self._clock_utc_base_s is not None and self._clock_mono_base_s is not None
        ):
            # A completed stop window can predate the GNSS anchor.
            stamp = time.monotonic() if mono_s is None else mono_s
            return self._clock_utc_base_s + (stamp - self._clock_mono_base_s)
        if self._has_unsynced_real_gps():
            return None
        now = datetime.now(timezone.utc).timestamp()
        return now if mono_s is None else now - max(0.0, time.monotonic() - mono_s)

    def _anchor_ride_clock(self, utc_s=None, mono_s=None):
        if utc_s is None:
            utc_s = datetime.now(timezone.utc).timestamp()
            if self._resume_pending_utc_sync:
                # Protect both timeout and early manual START until GNSS supplies UTC.
                floor_s = _PARSE_ISO_DATETIME(self.last_timestamp).timestamp() + 1.0
                utc_s = max(utc_s, floor_s)
        self._clock_utc_confirmed = False
        self._clock_utc_base_s = float(utc_s)
        self._clock_mono_base_s = time.monotonic() if mono_s is None else float(mono_s)

    def _ride_now_utc(self, mono_s):
        if self._clock_utc_base_s is None or self._clock_mono_base_s is None:
            self._anchor_ride_clock(mono_s=mono_s)
        return _UTC_FROM_TIMESTAMP(
            self._clock_utc_base_s + max(0.0, mono_s - self._clock_mono_base_s),
            tz=timezone.utc,
        )

    def _anchor_elapsed_time(self, *, base_elapsed_s):
        self._elapsed_base_s = max(self._resumed_min_elapsed_s, float(base_elapsed_s))
        self._elapsed_anchor_mono_s = time.monotonic()
        self._elapsed_anchor_start_time = self.values["start_time"]
        self.values["elapsed_time"] = max(0, int(self._elapsed_base_s))

    def _current_elapsed_s(self):
        start_time = self.values["start_time"]
        if (
            self._elapsed_anchor_mono_s is not None
            and self._elapsed_anchor_start_time == start_time
        ):
            return self._elapsed_base_s + max(
                0.0, time.monotonic() - self._elapsed_anchor_mono_s
            )
        return self._resumed_min_elapsed_s

    def _repair_pending_rows(self, *, shift_s, finalize, elapsed_start_time):
        # Freeze the pending range before handing the operation to the writer.
        start_rid, end_rid = self._pending_sync_rowid_range
        group = self._clock_sync_group
        shift = timedelta(seconds=shift_s)
        elapsed_floor = int(self._resumed_min_elapsed_s)

        def _repair(cur):
            rows = cur.execute(
                "SELECT rowid, timestamp, elapsed_time FROM BIKECOMPUTER_LOG "
                "WHERE rowid BETWEEN ? AND ? AND clock_sync_group = ? "
                "AND clock_pending = 1",
                (start_rid, end_rid, group),
            ).fetchall()
            updates = []
            for rid, timestamp, elapsed in rows:
                corrected = _PARSE_ISO_DATETIME(timestamp) + shift
                if elapsed_start_time is not None:
                    # Use the same truncation as the next tick or immediate LAP.
                    elapsed = max(
                        elapsed_floor, int(corrected.timestamp() - elapsed_start_time)
                    )
                updates.append(
                    (corrected.isoformat(sep=" "), elapsed, int(not finalize), rid)
                )
            cur.executemany(
                "UPDATE BIKECOMPUTER_LOG SET timestamp = ?, elapsed_time = ?, "
                "clock_pending = ? WHERE rowid = ?",
                updates,
            )

        self._db_writer.execute_fn(_repair)

    def on_gnss_time_write_failed(self, delta_s):
        # A fresh fix can settle this resume even if the system clock needs retries.
        if self._resume_pending_utc_sync:
            self.on_wall_clock_confirmed(delta_s=delta_s)

    def on_wall_clock_confirmed(self, source="gnss", delta_s=0.0):
        """Apply GNSS minus wall time without stepping the OS clock."""
        if source == "gnss":
            self._sync_ride_clock(delta_s, source, confirmed=True)

    def on_wall_clock_synced(self, delta_s, source="gnss"):
        self._sync_ride_clock(delta_s, source, confirmed=False)

    def _sync_ride_clock(self, delta_s, source, *, confirmed):
        shifted = False
        applied_shift_s = 0.0
        now_mono_s = time.monotonic()
        now_utc_ts = datetime.now(timezone.utc).timestamp()
        if confirmed:
            now_utc_ts += delta_s
        confirmed_utc_ts = now_utc_ts
        prev_utc_ts = (
            self._clock_utc_base_s + max(0.0, now_mono_s - self._clock_mono_base_s)
            if self._clock_utc_base_s is not None
            and self._clock_mono_base_s is not None
            else now_utc_ts - float(delta_s)
        )
        row_shift_s = now_utc_ts - prev_utc_ts
        # Ignore small wall-clock jitter only if there is no measured offset.
        # Keep the original anchor too, or an immediate LAP could go backwards.
        apply_shift = (
            not confirmed
            or delta_s != 0.0
            or abs(row_shift_s) >= self._CONFIRMED_CLOCK_SHIFT_THRESHOLD_SEC
        )
        if apply_shift:
            self._anchor_ride_clock(now_utc_ts, now_mono_s)
        else:
            now_utc_ts = prev_utc_ts
            row_shift_s = 0.0

        if self._start_time_untrusted_clock and apply_shift:
            candidate = round(now_utc_ts - self._current_elapsed_s())
            shifted = candidate != self.values["start_time"]
            self.values["start_time"] = candidate
            self._elapsed_anchor_start_time = candidate

        resumed = self._resume_pending_utc_sync
        start_time = self.values["start_time"]
        if self._pending_sync_rowid_range is not None:
            self._repair_pending_rows(
                shift_s=row_shift_s,
                elapsed_start_time=start_time if resumed else None,
                finalize=source == "gnss",
            )
            applied_shift_s = row_shift_s
        if resumed:
            self._anchor_elapsed_time(base_elapsed_s=now_utc_ts - start_time)
        if source == "gnss":
            self._clock_utc_confirmed = True
            self._start_time_untrusted_clock = False
            self._resume_pending_utc_sync = False
            self._pending_sync_rowid_range = None
            self.sensor.on_trusted_utc_confirmed(confirmed_utc_ts, now_mono_s)
        if not apply_shift:
            return
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.event(
                "clock_sync",
                source="gnss_confirmed" if confirmed else source,
                delta_s=round(float(delta_s), 6),
                applied_shift_s=round(float(applied_shift_s), 6),
                shifted_start_time=shifted,
            )

    def calc_gross(self):
        # elapsed_time
        start_time = self.values["start_time"]
        if start_time is None:
            return
        if (
            self._elapsed_anchor_mono_s is None
            or self._elapsed_anchor_start_time != start_time
        ):
            self._anchor_elapsed_time(
                base_elapsed_s=datetime.now(timezone.utc).timestamp() - start_time
            )
        # [s]
        self.values["elapsed_time"] = max(0, int(self._current_elapsed_s()))

        # gross_ave_spd
        if self.values["elapsed_time"] == 0:
            return
        # [m]/[s]
        self.values["gross_ave_spd"] = (
            self.sensor.values["integrated"]["distance"] / self.values["elapsed_time"]
        )

        # gross_diff_time
        if self.config.G_GROSS_AVE_SPEED == 0:
            return
        # [km]/[km/h] = +-[h] -> +-[m]
        diff_time = (
            (
                self.sensor.values["integrated"]["distance"] / 1000
                - self.config.G_GROSS_AVE_SPEED * self.values["elapsed_time"] / 3600
            )
            / self.config.G_GROSS_AVE_SPEED
            * 60
        )
        diff_h, diff_m = divmod(abs(diff_time), 60)
        diff_m = int(diff_m)
        diff_time_sign = "+"
        if np.sign(diff_time) < 0:
            diff_time_sign = "-"
        if diff_h == 0 and diff_m == 0:
            diff_time_sign = ""
        self.values["gross_diff_time"] = "{:}{:02.0f}:{:02.0f}".format(
            diff_time_sign, diff_h, diff_m
        )

        # print(self.values['elapsed_time'], self.values['gross_ave_spd'], self.values['gross_diff_time'], round(diff_time,1))

    def resume(self):
        self._init_record_sequence()
        self.last_confirmed_ride_utc = None
        self.cur.execute(
            "SELECT timestamp FROM BIKECOMPUTER_LOG WHERE clock_pending = 0 "
            "ORDER BY rowid DESC LIMIT 1"
        )
        row = self.cur.fetchone()
        if row is not None:
            try:
                stamp = _PARSE_ISO_DATETIME(row[0])
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                self.last_confirmed_ride_utc = stamp.timestamp()
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        self.cur.execute("SELECT count(*) FROM BIKECOMPUTER_LOG")
        res = self.cur.fetchone()
        if res[0] == 0:
            return

        app_logger.info("resume existing rides...")
        row_all = "\
      timestamp,lap,timer,total_timer_time,\
      distance,accumulated_power,total_ascent,total_descent,altitude,\
      position_lat, position_long, \
      lap_heart_rate,lap_cadence,lap_distance,lap_speed,lap_power,\
      lap_accumulated_power,lap_total_ascent,lap_total_descent,\
      avg_heart_rate,avg_cadence,avg_speed,avg_power,\
      lap_cad_count,lap_cad_sum,lap_power_count,lap_power_sum,\
      avg_cad_count,avg_cad_sum,avg_power_count,avg_power_sum,gps_distance"
        self.cur.execute("\
      SELECT %s FROM BIKECOMPUTER_LOG\
      WHERE total_timer_time = (SELECT MAX(total_timer_time) FROM BIKECOMPUTER_LOG) \
      AND lap = (SELECT MAX(lap) FROM BIKECOMPUTER_LOG) \
      ORDER BY rowid DESC LIMIT 1" % (row_all))
        *value, recorded_gps_distance = self.cur.fetchone()
        (
            self.last_timestamp,
            self.values["lap"],
            self.values["count_lap"],
            self.values["count"],
        ) = value[0:4]

        sn = self.sensor.values["integrated"]
        i2c = self.sensor.values["I2C"]
        gps = self.sensor.values["GPS"]
        sn["distance"] += value[4]
        sn["accumulated_power"] += value[5]
        i2c["total_ascent"] += value[6]
        i2c["total_descent"] += value[7]
        i2c["pre_altitude"] = self._to_float_or_nan(value[8])
        gps["pre_lat"] = self._to_float_or_nan(value[9])
        gps["pre_lon"] = self._to_float_or_nan(value[10])
        gps_distance = self._to_float_or_nan(recorded_gps_distance)
        if np.isfinite(gps_distance):
            gps["distance"] += gps_distance

        index = 11
        for k in self.lap_keys:
            self.record_stats["lap_avg"][k] = value[index]
            index += 1
        for k in ["heart_rate", "cadence", "speed", "power"]:
            self.record_stats["entire_avg"][k] = value[index]
            index += 1
        for k1 in ["lap", "entire"]:
            for k2 in ["cadence", "power"]:
                for k3 in ["count", "sum"]:
                    self.average[k1][k2][k3] = value[index]
                    index += 1
        # print(self.average)

        # get lap
        self.cur.execute("SELECT MAX(LAP) FROM BIKECOMPUTER_LOG")
        max_lap = (self.cur.fetchone())[0]

        # get max
        max_row = "MAX(heart_rate), MAX(cadence), MAX(speed), MAX(power)"
        main_item = ["heart_rate", "cadence", "speed", "power"]
        self.cur.execute("SELECT %s FROM BIKECOMPUTER_LOG" % (max_row))
        max_value = list(self.cur.fetchone())
        for i, k in enumerate(main_item):
            self.record_stats["entire_max"][k] = 0
            if max_value[i] is not None:
                self.record_stats["entire_max"][k] = max_value[i]

        # get lap max
        self.cur.execute(
            "SELECT %s FROM BIKECOMPUTER_LOG WHERE LAP = %s" % (max_row, max_lap)
        )
        max_value = list(self.cur.fetchone())
        for i, k in enumerate(main_item):
            self.record_stats["lap_max"][k] = 0
            if max_value[i] is not None:
                self.record_stats["lap_max"][k] = max_value[i]

        # get pre lap
        if max_lap >= 1:
            self.cur.execute("\
        SELECT %s FROM BIKECOMPUTER_LOG\
        WHERE LAP = %s AND total_timer_time = (\
          SELECT MAX(total_timer_time) FROM BIKECOMPUTER_LOG\
          WHERE LAP = %s)" % (row_all, max_lap - 1, max_lap - 1))
            value = list(self.cur.fetchone())

            index = 4
            for k in ["distance", "accumulated_power", "total_ascent", "total_descent"]:
                self.record_stats["pre_lap_max"][k] = value[index]
                index += 1
            index += 3
            for k in self.lap_keys:
                self.record_stats["pre_lap_avg"][k] = value[index]
                index += 1
            # max
            self.cur.execute(
                "SELECT %s FROM BIKECOMPUTER_LOG WHERE LAP = %s"
                % (max_row, max_lap - 1)
            )
            max_value = list(self.cur.fetchone())
            for i, k in enumerate(main_item):
                self.record_stats["pre_lap_max"][k] = max_value[i]
        # print(self.record_stats)
        # print(self.average)

        if self.config.is_sensor_configured("PWR"):
            self._restore_np_state_from_log_db(window_size=self.sensor.np_window_size)

        # Restore manual START in recording order (total_timer_time, then rowid),
        # never ORDER BY timestamp which could pick a later 1970 row after RTC reset.
        self.cur.execute(
            "SELECT timestamp, elapsed_time FROM BIKECOMPUTER_LOG "
            "ORDER BY total_timer_time ASC, rowid ASC LIMIT 1"
        )
        first_row = self.cur.fetchone()
        self.cur.execute("SELECT MAX(elapsed_time) FROM BIKECOMPUTER_LOG")
        max_elapsed_row = self.cur.fetchone()
        self._resumed_min_elapsed_s = (
            max(0.0, float(max_elapsed_row[0]))
            if max_elapsed_row is not None and max_elapsed_row[0] is not None
            else 0.0
        )
        if first_row[0] is not None:
            parsed_first = datetime_myparser(first_row[0])
            if parsed_first is not None:
                self.values["start_time"] = int(parsed_first.timestamp() - first_row[1])
                self._resume_pending_utc_sync = self._has_unsynced_real_gps()
                self._anchor_ride_clock()
                self._start_time_untrusted_clock = False
                self._pending_sync_rowid_range = None
                if self._resume_pending_utc_sync:
                    # Wait for trusted UTC before adding wall-clock pause duration;
                    # an ahead RTC would otherwise permanently inflate elapsed_time.
                    self._anchor_elapsed_time(
                        base_elapsed_s=self._resumed_min_elapsed_s
                    )
                else:
                    self._anchor_elapsed_time(
                        base_elapsed_s=max(
                            self._resumed_min_elapsed_s,
                            datetime.now(timezone.utc).timestamp()
                            - self.values["start_time"],
                        )
                    )

        # if not self.config.G_IS_RASPI and self.config.G_DUMMY_OUTPUT:
        if self.config.G_DUMMY_OUTPUT:
            self.cur.execute(
                "SELECT position_lat,position_long,distance,heading_gps_deg "
                "FROM BIKECOMPUTER_LOG"
            )
            self.position_log = np.array(self.cur.fetchall())

    def store_short_log_for_update_track(self, dist, lat, lon, timestamp):
        if np.isnan(lat) or np.isnan(lon):
            return
        with self.short_log_lock:
            if not self.short_log_available:
                return
            if len(self.short_log_dist) and self.short_log_dist[-1] == dist:
                return
            if (len(self.short_log_lat) and self.short_log_lat[-1] == lat) and (
                len(self.short_log_lon) and self.short_log_lon[-1] == lon
            ):
                return
            if len(self.short_log_lat) > self.short_log_limit:
                self.clear_short_log()
                self.short_log_available = False
                return
            self.short_log_dist.append(dist)
            self.short_log_lat.append(lat)
            self.short_log_lon.append(lon)
            self.short_log_timestamp.append(timestamp)

    def clear_short_log(self):
        with self.short_log_lock:
            self.short_log_dist = []
            self.short_log_lat = []
            self.short_log_lon = []
            self.short_log_timestamp = []

    def update_track(self, timestamp):
        lon = np.array([])
        lat = np.array([])
        timestamp_new = timestamp
        # t = datetime.now(timezone.utc)

        timestamp_delta = None
        if timestamp is not None:
            timestamp_delta = (datetime.now(timezone.utc) - timestamp).total_seconds()

        # make_tmp_db = False
        lat_raw = np.array([])
        lon_raw = np.array([])
        dist_raw = np.array([])

        # get values from short_log to db in logging
        if timestamp_delta is not None and self.short_log_available:
            with self.short_log_lock:
                lat_raw = np.array(self.short_log_lat)
                lon_raw = np.array(self.short_log_lon)
                dist_raw = np.array(self.short_log_dist)
                if len(self.short_log_lon):
                    timestamp_new = self.short_log_timestamp[-1]
                self.clear_short_log()
                self.short_log_available = True
        # Read a consistent snapshot without copying the DB file.
        else:
            query = (
                "SELECT distance,position_lat,position_long FROM BIKECOMPUTER_LOG "
                + "WHERE position_lat is not null AND position_long is not null "
                + 'and typeof(position_lat) = "real" and typeof(position_long) = "real"'
            )
            if timestamp is not None:
                query = query + "AND timestamp > '%s'" % timestamp

            con = sqlite3.connect(self.config.G_LOG_DB)
            try:
                cur = con.cursor()
                cur.execute("BEGIN")
                cur.execute(query)
                res_array = np.array(cur.fetchall())
                if len(res_array.shape) and res_array.shape[0] > 0:
                    dist_raw = res_array[:, 0].astype("float32")  # [m]
                    lat_raw = res_array[:, 1].astype("float32")
                    lon_raw = res_array[:, 2].astype("float32")

                # timestamp
                cur.execute("SELECT MAX(timestamp) FROM BIKECOMPUTER_LOG")
                first_row = cur.fetchone()
                if first_row[0] is not None:
                    timestamp_new = datetime_myparser(first_row[0])

                cur.close()
            finally:
                con.close()
            self.short_log_available = True

        # print("lat_raw", len(lat_raw))
        if len(lat_raw) and (len(lat_raw) == len(lon_raw) == len(dist_raw)):
            # downsampling
            try:
                cond = np.array(
                    rdp(
                        np.column_stack([lon_raw, lat_raw]),
                        epsilon=0.0001,
                        return_mask=True,
                    )
                )
                lat = lat_raw[cond]
                lon = lon_raw[cond]
            except:
                lat = lat_raw
                lon = lon_raw

        if timestamp is None:
            timestamp_new = datetime.now(timezone.utc)

        # print("\tlogger_core : update_track(new) ", (datetime.now(timezone.utc)-t).total_seconds(), "sec")

        return timestamp_new, lon, lat
