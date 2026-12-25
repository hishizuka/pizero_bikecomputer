"""SQLite diagnostics owned by the ride logger and written off the event loop."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import BoundedSemaphore, RLock, Thread
from time import monotonic, time_ns

from modules.app_logger import app_logger

IMU_COORDINATE_VERSION = 1
IMU_DB_SCHEMA_VERSION = 25  # Shared ride record IDs.

_TABLES = {
    "session": "utc_ns INTEGER, monotonic_s REAL, coordinate_version INTEGER",
    "gyro": (
        "epoch INTEGER, seq INTEGER, ts_ms INTEGER, dt_us INTEGER, received_at REAL, "
        "continuous INTEGER, gx REAL, gy REAL, gz REAL, ax REAL, ay REAL, az REAL, "
        "ugx REAL, ugy REAL, ugz REAL, unpaired_samples INTEGER"
    ),
    "temperature": "monotonic_s REAL, source TEXT, sensor TEXT, value_c REAL",
    "pressure": (
        "monotonic_s REAL, received_at_s REAL, source TEXT, pressure_hpa REAL, "
        "sealevel_pressure_hpa REAL, sealevel_temperature_k REAL, "
        "measured_at_ns INTEGER, clock_id TEXT, stream_epoch INTEGER, seq INTEGER"
    ),
    "wheel_event": (
        "monotonic_s REAL, source TEXT, device_id TEXT, event_time_raw INTEGER, "
        "cum_revs_raw INTEGER, new_event INTEGER, speed_mps REAL, circumference_m REAL"
    ),
    "gnss_fix": (
        "monotonic_s REAL, gps_time_s REAL, itow_ms INTEGER, source TEXT, "
        "device TEXT, fix_type INTEGER, "
        "lat REAL, lon REAL, h_msl REAL, height REAL, t_acc INTEGER, valid INTEGER, "
        "flags INTEGER, flags2 INTEGER, flags3 INTEGER, gnss_fix_ok INTEGER, "
        "diff_soln INTEGER, psm_state INTEGER, carr_soln INTEGER, "
        "head_veh_valid INTEGER, invalid_llh INTEGER, num_sv INTEGER, "
        "h_acc REAL, v_acc REAL, epx REAL, epy REAL, "
        "vel_n REAL, vel_e REAL, vel_d REAL, g_speed REAL, head_mot REAL, s_acc REAL, "
        "head_acc REAL, p_dop REAL, head_veh REAL, mag_dec REAL, mag_acc REAL, "
        "h_dop REAL, v_dop REAL, gga_quality INTEGER, rmc_status TEXT, rmc_mode TEXT, "
        "gns_mode TEXT, cxd_i2c_status INTEGER, gst_alt_std_m REAL, "
        "gst_range_rms_m REAL, err_ellipse_major_m REAL, err_ellipse_minor_m REAL, "
        "err_ellipse_azimuth_deg REAL, "
        "h_vel_acc REAL, v_vel_acc REAL"
    ),
    "gnss_sat": (
        "monotonic_s REAL, itow_ms INTEGER, num_svs INTEGER, used_svs INTEGER, "
        "cno_mean_used REAL, cno_median_used REAL, cno_over25_used INTEGER, "
        "cno_max INTEGER, pr_res_rms_used REAL, used_low_elev INTEGER"
    ),
    "gnss_cov": (
        "monotonic_s REAL, itow_ms INTEGER, pos_cov_valid INTEGER, "
        "vel_cov_valid INTEGER, "
        "pos_nn REAL, pos_ne REAL, pos_nd REAL, pos_ee REAL, pos_ed REAL, pos_dd REAL, "
        "vel_nn REAL, vel_ne REAL, vel_nd REAL, vel_ee REAL, vel_ed REAL, vel_dd REAL"
    ),
    "gnss_receiver": (
        "monotonic_s REAL, model TEXT, firmware TEXT, dyn_model INTEGER, "
        "dyn_model_source TEXT, meas_rate_ms INTEGER, nav_rate INTEGER, "
        "signals TEXT, power_mode TEXT"
    ),
    "gyro_offset": (
        "monotonic_s REAL, source TEXT, x REAL, y REAL, z REAL, "
        "raw_x INTEGER, raw_y INTEGER, raw_z INTEGER, accuracy INTEGER, "
        "imu_temperature_c REAL, reason TEXT"
    ),
    "magnetic": (
        "observed_at REAL, received_at REAL, raw_x REAL, raw_y REAL, raw_z REAL, "
        "x REAL, y REAL, z REAL, calibrating INTEGER"
    ),
    "magnetic_sync": (
        "epoch INTEGER, seq INTEGER, ts_ms INTEGER, received_at REAL, observed_at REAL, "
        "x REAL, y REAL, z REAL"
    ),
    "android_magnetic": (
        "kind TEXT, measured_at_ns INTEGER, clock_id TEXT, source_id TEXT, "
        "source_session_id TEXT, stream_epoch INTEGER, seq INTEGER, "
        "x_ut REAL, y_ut REAL, z_ut REAL, bias_x_ut REAL, bias_y_ut REAL, bias_z_ut REAL"
    ),
    "bank": (
        "epoch INTEGER, seq INTEGER, ts_ms INTEGER, window_start_s REAL, "
        "window_end_s REAL, yaw_rate_rad_s REAL, speed_mps REAL, "
        "speed_observed_at REAL, bank_rad REAL"
    ),
    "motion": (
        "monotonic_s REAL, epoch INTEGER, any_motion_total INTEGER, no_motion_total INTEGER"
    ),
    "yaw_update": (
        "monotonic_s REAL, clock_offset_s REAL, sensor_epoch INTEGER, stationary INTEGER, "
        "bias_on_chip INTEGER, "
        "speed_at REAL, speed_mps REAL, first_gyro_id INTEGER, last_gyro_id INTEGER, "
        "segment INTEGER, yaw_deg REAL, pitch REAL, roll REAL, checkpoint TEXT, "
        "gps_speed_age_s REAL, gps_mode INTEGER, gps_speed_mps REAL, "
        "wheel_available INTEGER, wheel_speed_mps REAL, acceleration_motion TEXT, "
        "stop_end_evidence TEXT, imu_temperature_c REAL"
    ),
    "heading": (
        "utc_s REAL, monotonic_s REAL, gps_at REAL, gps_deg REAL, gps_quality REAL, "
        "magnetic_at REAL, magnetic_deg REAL, corrected_deg REAL, final_deg REAL, "
        "source TEXT, reason TEXT, magnetic_state TEXT, gyro_state TEXT, "
        "fusion_reason TEXT, reference_age_s REAL, error_deg REAL, "
        "estimate_deg REAL, estimate_at REAL, "
        "yaw_rate_correction_deg_s REAL, yaw_rate_uncertainty_deg_s REAL, "
        "gravity_residual_deg REAL, "
        "gps_speed REAL, gps_mode INTEGER, gps_hdop REAL, gps_pdop REAL, "
        "position_state INTEGER, wheel_speed REAL, wheel_available INTEGER, learning INTEGER, "
        "model TEXT, model_samples INTEGER, bin_samples INTEGER, generation INTEGER, "
        "declination REAL, gyro_intervals_supported INTEGER, magnetic_allowed INTEGER, "
        "fixed_pitch REAL, fixed_roll REAL, pitch REAL, roll REAL, motion INTEGER, "
        "any_motion INTEGER, no_motion INTEGER, gyro_epoch INTEGER, gyro_seq INTEGER, "
        "gyro_ts_ms INTEGER, gyro_delta_deg REAL, gyro_delta_time_s REAL, gyro_prediction_deg REAL, "
        "gyro_residual_deg REAL, gyro_pending INTEGER, field_ut REAL, bank_heading_deg REAL, "
        "gravity_deg REAL, bias_x REAL, bias_y REAL, bias_z REAL, "
        "gps_relative TEXT, magnetic_relative TEXT, relative_comparison TEXT"
    ),
    "ride_sample": (
        "record_id INTEGER, timestamp TEXT, total_timer_time INTEGER, "
        "magnetic_deg REAL, corrected_deg REAL, "
        "heading_reason TEXT, pitch REAL, roll REAL, motion INTEGER, "
        "any_motion_events INTEGER, no_motion_events INTEGER"
    ),
    "rotation": (
        "kind TEXT, qw REAL, qx REAL, qy REAL, qz REAL, azimuth_deg REAL, "
        "pitch_deg REAL, roll_deg REAL, heading_accuracy_deg REAL, state TEXT, "
        "reference_frame TEXT, measured_at_ns INTEGER, seq INTEGER, stream_epoch INTEGER, "
        "source_id TEXT, session_id TEXT, clock_id TEXT"
    ),
    "event": "monotonic_s REAL, kind TEXT, details TEXT",
}
_INSERT = {
    name: f"INSERT INTO {name} VALUES ({','.join('?' for _ in range(cols.count(',') + 4))})"
    for name, cols in _TABLES.items()
}
_GNSS_FIX_COLUMNS = tuple(col.split()[0] for col in _TABLES["gnss_fix"].split(","))


def utc_seconds(value):
    return value.timestamp() if isinstance(value, datetime) else None


def _json_value(value):
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if hasattr(value, "tolist"):
        return _json_value(value.tolist())
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def _sql_value(value):
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(_json_value(value), separators=(",", ":"), allow_nan=False)
    if hasattr(value, "item"):
        return value.item()
    return value


class ImuDB:
    """One writer, idle during normal runs; each debug session starts a new clock epoch."""

    _QUEUE_ROWS = 4096

    def __init__(self, path, commit_interval):
        self.path = Path(path)
        self.commit_interval = commit_interval
        self.active = False
        self.session = 0
        self._row_id = 0
        self._thread = None
        self._commands = SimpleQueue()
        self._slots = BoundedSemaphore(self._QUEUE_ROWS)
        self._dropped = 0
        # ANT can enqueue rows from its receive thread.
        self._enqueue_lock = RLock()

    def max_record_id(self):
        """Read the last durable sample ID before the writer starts."""
        if not self.path.exists():
            return 0
        with closing(self._open()) as con:
            return con.execute(
                "SELECT COALESCE(MAX(record_id), 0) FROM ride_sample"
            ).fetchone()[0]

    def start(self):
        with self._enqueue_lock:
            if self.active:
                return
            self._ensure_writer()
            self.active = True
            self.session += 1
            self._row_id = 0
            self._commands.put(
                ("start", (time_ns(), monotonic(), IMU_COORDINATE_VERSION))
            )

    def _ensure_writer(self):
        if self._thread is None:
            self._thread = Thread(target=self._write, name="imu-db", daemon=True)
            self._thread.start()

    def stop(self):
        with self._enqueue_lock:
            if self.active:
                self.event("stop")
                self.active = False
                self.flush()

    def put(self, table, *values):
        with self._enqueue_lock:
            if not self.active:
                return None
            if not self._slots.acquire(blocking=False):
                self._dropped += 1
                if self._dropped == 1:
                    app_logger.warning(
                        "IMU DB queue full; diagnostic records are being dropped"
                    )
                return None
            self._row_id += 1
            self._commands.put(
                ("row", (table, self._row_id, monotonic(), values, self._dropped))
            )
            self._dropped = 0
            return self._row_id

    def event(self, kind, *, details_future=None, **details):
        if details_future is None:
            self.put("event", monotonic(), kind, details)
            return
        # Queue the event now so a stop or archive cannot change its session.
        with self._enqueue_lock:
            if self.active:
                self._row_id += 1
                self._commands.put(
                    ("event", (self._row_id, monotonic(), kind, details_future))
                )

    def put_gnss_fix(self, **fields):
        values = (fields.get(column) for column in _GNSS_FIX_COLUMNS)
        return self.put("gnss_fix", *values)

    def put_rotation(self, kind, observation):
        self.put(
            "rotation", kind, *observation.quaternion_wxyz,
            observation.azimuth_deg, observation.pitch_deg, observation.roll_deg,
            observation.heading_accuracy_deg, observation.state, observation.reference_frame,
            observation.measured_at_ns, observation.seq, observation.stream_epoch,
            observation.source_id, observation.session_id, observation.clock_id,
        )

    def flush(self):
        with self._enqueue_lock:
            if self._thread is not None:
                self._commands.put(("flush", self._dropped))
                self._dropped = 0

    def archive(self, path):
        with self._enqueue_lock:
            self.stop()
            if self._thread is None:
                if self.path.exists():
                    self.path.rename(path)
                return
            self._commands.put(("archive", Path(path)))

    def close(self):
        if self._thread is not None:
            self.stop()
            self._commands.put(("close", None))
            self._thread.join()
            self._thread = None

    def _write(self):
        con = None
        session = None
        pending = defaultdict(list)
        deadline = None
        try:
            while True:
                timeout = None if deadline is None else max(0, deadline - monotonic())
                try:
                    if timeout == 0:
                        raise Empty
                    command, data = self._commands.get(timeout=timeout)
                except Empty:
                    command, data = "flush", 0
                try:
                    if command == "row":
                        table, row_id, enqueued_at, values, dropped = data
                        self._slots.release()
                        if con is None or session is None:
                            continue
                        if dropped:
                            pending["event"].append(
                                (
                                    session,
                                    row_id,
                                    enqueued_at,
                                    enqueued_at,
                                    "dropped",
                                    {"rows": dropped},
                                )
                            )
                        pending[table].append((session, row_id, enqueued_at, *values))
                        if deadline is None:
                            deadline = monotonic() + self.commit_interval
                        continue
                    if con is not None:
                        if command == "flush" and data:
                            stamp = monotonic()
                            pending["event"].append(
                                (session, None, stamp, stamp, "dropped", {"rows": data})
                            )
                        self._commit(con, pending)
                    deadline = None
                    if command == "start":
                        if con is None:
                            con = self._open()
                        session = con.execute(
                            "INSERT INTO session (utc_ns, monotonic_s, coordinate_version) "
                            "VALUES (?, ?, ?)",
                            data,
                        ).lastrowid
                        deadline = monotonic() + self.commit_interval
                    elif command == "event" and con is not None:
                        row_id, stamp, kind, details = data
                        pending["event"].append(
                            (session, row_id, stamp, stamp, kind, details.result())
                        )
                        deadline = monotonic() + self.commit_interval
                    elif command == "archive":
                        if con is not None:
                            con.close()
                            con = None
                        if self.path.exists():
                            self.path.rename(data)
                    elif command == "close":
                        return
                except (sqlite3.Error, OSError, TypeError, ValueError):
                    app_logger.exception("Could not write IMU DB")
                    if con is not None:
                        con.rollback()
                    pending.clear()
                    deadline = None
                    if command == "close":
                        return
        finally:
            if con is not None:
                con.close()

    def _open(self):
        con = sqlite3.connect(self.path)
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, IMU_DB_SCHEMA_VERSION):
                con.close()
                stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
                self.path.rename(self.path.with_name(f"{self.path.stem}-old_layout-{stamp}.db"))
                con = sqlite3.connect(self.path)
            with con:
                con.execute(f"PRAGMA user_version={IMU_DB_SCHEMA_VERSION}")
                con.execute(
                    f"CREATE TABLE IF NOT EXISTS session "
                    f"(id INTEGER PRIMARY KEY, {_TABLES['session']})"
                )
                for name, columns in _TABLES.items():
                    if name != "session":
                        con.execute(
                            f"CREATE TABLE IF NOT EXISTS {name} "
                            f"(session INTEGER, sample_id INTEGER, enqueued_at REAL, {columns})"
                        )
            return con
        except BaseException:
            con.close()
            raise

    @staticmethod
    def _commit(con, pending):
        with con:
            for table, rows in pending.items():
                con.executemany(
                    _INSERT[table],
                    (tuple(_sql_value(value) for value in row) for row in rows),
                )
        pending.clear()
