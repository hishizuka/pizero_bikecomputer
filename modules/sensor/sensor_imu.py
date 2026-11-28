"""IMU observations, mounting calibration and magnetic heading processing."""

import asyncio
from datetime import datetime, timezone
import math

import numpy as np

from modules.app_logger import app_logger
from modules.helper.network.http_client import get_json
from modules.utils.geo import get_dist_on_earth

X, Y, Z = 0, 1, 2
G = 9.80665
_MAG_DECLINATION_FETCH_TIMEOUT_SEC = 5.0
_MAG_DECLINATION_CACHE_DISTANCE_CUTOFF_M = 50000.0
_MAG_DECLINATION_API_URL = "https://geomag.bgs.ac.uk/web_service/GMModels/wmm/2025/"


class SensorIMU:
    """Share IMU processing while each transport owns its observations."""

    supports_gyro_intervals = False
    moving_threshold = 0
    moving_threshold_min = 0
    motion_elements = (
        "pitch",
        "roll",
        "yaw",
        "yaw_for_magnetic_heading",
        "fixed_pitch",
        "fixed_roll",
        "grade_pitch",
        "heading_magnetic_raw_deg",
        "heading_magnetic_deg",
        "heading_magnetic_timestamp",
        "heading_magnetic_declination_deg",
        "motion",
        "m_stat",
    )
    motion_sensor = {
        "ACC": False,
        "GYRO": False,
        "MAG": False,
        "EULER": False,
        "QUATERNION": False,
    }
    elements_vec = (
        "acc_raw",
        "acc_mod",
        "acc",
        "acc_graph",
        "gyro_raw",
        "gyro_mod",
        "gyro",
        "mag_raw",
        "mag_center",
        "mag_scale",
        "mag_mod",
        "mag",
        "quaternion",
        "acc_variance",
    )

    sensor_label = {
        "MAG": "",
    }
    do_mag_calibration = False
    do_pitch_roll_calibration = False
    mag_calib_ready = False

    # for graph
    graph_keys = ("g_acc",)

    # for modify magnetic north
    is_mag_declination_modified = False

    def init_motion(self):
        self.magnetic_heading_calibration_epoch = 0
        self.on_motion_update = None
        self.values_mod = {"mag_min": None, "mag_max": None}
        imu_axis = self.config.board_preset.imu_axis
        self._acc_rest_z_sign = imu_axis.acc_rest_z_sign if imu_axis is not None else 1
        self.motion_sensor = {
            "ACC": False,
            "GYRO": False,
            "MAG": False,
            "EULER": False,
            "QUATERNION": False,
        }
        self.sensor_label = {"MAG": ""}
        self.bhi3_s_target = ""
        self.is_mag_declination_modified = False
        self._mag_declination_task = None
        self._mag_declination_fetch_started = False
        self._mag_declination_cache = self._load_mag_declination_cache()

    def restore_motion(self):
        for k in ("mag_min", "mag_max"):
            self.values_mod[k] = self.config.state.get_value(
                f"{k}_{self.sensor_label['MAG']}", None
            )
        if (
            self.values_mod["mag_min"] is not None
            and self.values_mod["mag_max"] is not None
        ):
            self.calc_mag_scales()

        for k in ("fixed_pitch", "fixed_roll"):
            self.values[k] = self.config.state.get_value(k, 0.0)

    @property
    def motion_interval(self):
        if self.do_mag_calibration:
            return 0.1
        if self.supports_gyro_intervals:
            return self.config.G_IMU_INTERVAL
        # Instantaneous I2C readings follow the environmental cadence.
        return self.config.G_I2C_INTERVAL

    def reset_motion(self):
        self.pre_value = {}
        for key in self.elements_vec:
            self.values[key] = np.zeros(3)
            self.pre_value[key] = np.full(3, np.nan)
        self.values["mag_scale"] = np.ones(3)
        self.values["quaternion"] = np.zeros(4)
        self.pre_value["quaternion"] = np.zeros(4)
        self.do_mag_calibration = False
        self.do_pitch_roll_calibration = False
        self.mag_calib_ready = False
        self.values_mod["gyro_ave"] = np.zeros(3)
        self._motion_dt = self.motion_interval
        self._reset_motion_windows(self._motion_dt)
        self.graph_values = {
            key: np.full((3, self.config.G_GUI_ACC_TIME_RANGE), np.nan)
            for key in self.graph_keys
        }
        if (
            self.values_mod["mag_min"] is not None
            and self.values_mod["mag_max"] is not None
        ):
            self.calc_mag_scales()
        self._bhi3_raw_data_record_status = "INIT"

    def _reset_motion_windows(self, interval):
        self.mov_window_size = round(2.0 / interval) + 1
        self.gyro_average_array = np.zeros((3, self.mov_window_size))
        self.acc_raw_hist = np.zeros((3, self.mov_window_size))
        self.acc_hist = np.zeros((3, self.mov_window_size))
        self.euler_array = np.zeros((2, self.mov_window_size))
        self.acc_variance = np.zeros(3)
        self.moving = np.ones(self.mov_window_size)

    def _set_motion_dt(self, interval):
        if round(2.0 / interval) + 1 != self.mov_window_size:
            self._reset_motion_windows(interval)
        self._motion_dt = interval

    def invalidate_motion_basis(self):
        self.magnetic_heading_calibration_epoch += 1
        self.values["heading_magnetic_timestamp"] = None
        self.values["gyro"] = np.zeros(3)

    async def update_motion(self):
        self._set_motion_dt(self.motion_interval)
        if self.do_mag_calibration:
            self.read_bhi3_s()
            self.read_mag()
            return
        self.read_bhi3_s()
        self.read_acc()
        self.read_gyro()
        self.read_mag()
        self.read_quaternion()
        self.calc_motion()

    def update_heading_motion(self, transform_heading, *, model_ready=False):
        # Instantaneous I2C gyro readings do not establish interval yaw evidence.
        return None

    def reanchor_heading_motion(self):
        return False

    @staticmethod
    def _parse_datetime_value(value):
        if value is None:
            return None

        if isinstance(value, datetime):
            dt = value
        else:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                return None

        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _is_valid_number(value):
        if value is None:
            return False
        try:
            return bool(np.isfinite(value))
        except TypeError:
            return False

    def _load_mag_declination_cache(self):
        state = self.config.state
        if state is None:
            return None

        declination = state.get_value("mag_declination_deg", None)
        updated_at = self._parse_datetime_value(
            state.get_value("mag_declination_updated_at", None)
        )
        lat = state.get_value("mag_declination_lat", None)
        lon = state.get_value("mag_declination_lon", None)

        if (
            not self._is_valid_number(declination)
            or updated_at is None
            or not self._is_valid_number(lat)
            or not self._is_valid_number(lon)
        ):
            return None

        return {
            "deg": float(declination),
            "updated_at": updated_at,
            "lat": float(lat),
            "lon": float(lon),
        }

    def _store_mag_declination_cache(self, declination, lat, lon, gps_time):
        state = self.config.state
        if state is None:
            return

        updated_at = gps_time.astimezone(timezone.utc).isoformat()
        state.set_value("mag_declination_deg", float(declination))
        state.set_value("mag_declination_updated_at", updated_at)
        state.set_value("mag_declination_lat", float(lat))
        state.set_value("mag_declination_lon", float(lon), force_apply=True)
        self._mag_declination_cache = {
            "deg": float(declination),
            "updated_at": self._parse_datetime_value(updated_at),
            "lat": float(lat),
            "lon": float(lon),
        }

    def _is_mag_declination_position_valid(
        self, gps_sensor, lat, lon, mode, status, dop, satellites
    ):
        if (
            not self._is_valid_number(lat)
            or not self._is_valid_number(lon)
            or abs(float(lat)) > 90
            or abs(float(lon)) > 180
        ):
            return False

        try:
            mode_value = int(mode)
        except (TypeError, ValueError):
            return False
        if mode_value < 3:
            return False

        if len(dop) != 3:
            return False
        for value, value_cutoff in zip(dop, gps_sensor.valid_cutoff_dof):
            if not self._is_valid_number(value) or float(value) >= value_cutoff:
                return False

        try:
            used_sats = int(satellites[0])
        except (TypeError, ValueError):
            return False

        if not gps_sensor.check_3DGPS_FIX_status(status) and used_sats <= 3:
            return False

        return True

    def _get_mag_declination_context(self):
        logger = self.config.logger
        sensor_core = logger.sensor if logger is not None else None
        if sensor_core is None:
            return None

        gps_sensor = sensor_core.sensor_gps
        gps_values = sensor_core.values["GPS"]

        lat = gps_values["lat"]
        lon = gps_values["lon"]
        dop = (
            gps_values["pdop"],
            gps_values["hdop"],
            gps_values["vdop"],
        )
        satellites = (
            gps_values["used_sats"],
            gps_values["total_sats"],
        )
        if not self._is_mag_declination_position_valid(
            gps_sensor,
            lat,
            lon,
            gps_values["mode"],
            gps_values["status"],
            dop,
            satellites,
        ):
            return None

        gps_time = self._parse_datetime_value(gps_values["time"])
        if gps_time is None or gps_time.year < 2000:
            return None

        return {
            "lat": float(lat),
            "lon": float(lon),
            "gps_time": gps_time,
        }

    def _is_mag_declination_cache_hit(self, cache, lat, lon, gps_time):
        if cache is None:
            return False

        if gps_time.strftime("%Y-%m") != cache["updated_at"].strftime("%Y-%m"):
            return False

        distance = get_dist_on_earth(cache["lon"], cache["lat"], lon, lat)
        return distance <= _MAG_DECLINATION_CACHE_DISTANCE_CUTOFF_M

    def _apply_mag_declination(self, declination):
        self.config.G_IMU_MAG_DECLINATION = float(declination)
        self.is_mag_declination_modified = True

    def _schedule_mag_declination_update(self):
        if self.is_mag_declination_modified:
            return

        context = self._get_mag_declination_context()
        if context is None:
            return

        cache = self._mag_declination_cache
        if self._is_mag_declination_cache_hit(
            cache, context["lat"], context["lon"], context["gps_time"]
        ):
            self._apply_mag_declination(cache["deg"])
            app_logger.info("mag declination cache hit: %.3f deg", cache["deg"])
            return

        if self._mag_declination_fetch_started:
            return

        self._mag_declination_fetch_started = True
        app_logger.info("mag declination cache miss")
        self._mag_declination_task = asyncio.create_task(
            self._update_mag_declination_async(
                context["lat"], context["lon"], context["gps_time"]
            )
        )

    async def _fetch_mag_declination_from_bgs(self, lat, lon, gps_time):
        response = await get_json(
            _MAG_DECLINATION_API_URL,
            params={
                "latitude": f"{lat:.8f}",
                "longitude": f"{lon:.8f}",
                "altitude": "0",
                "date": gps_time.date().isoformat(),
                "format": "json",
            },
            timeout=_MAG_DECLINATION_FETCH_TIMEOUT_SEC,
        )
        if response is None:
            raise RuntimeError("failed to fetch magnetic declination")

        try:
            return float(
                response["geomagnetic-field-model-result"]["field-value"][
                    "declination"
                ]["value"]
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("invalid magnetic declination response") from exc

    async def _update_mag_declination_async(self, lat, lon, gps_time):
        cache = self._mag_declination_cache
        app_logger.info("mag declination fetch started")

        try:
            async with self.config.network.bt_tethering_session(
                self._update_mag_declination_async.__name__
            ) as connected:
                if not connected:
                    raise RuntimeError("network unavailable")
                declination = await self._fetch_mag_declination_from_bgs(
                    lat,
                    lon,
                    gps_time,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if cache is not None:
                self._apply_mag_declination(cache["deg"])
                app_logger.warning(
                    "mag declination fetch timed out/failed; using stale cache: %s",
                    exc,
                )
            else:
                self.is_mag_declination_modified = True
                app_logger.warning(
                    "mag declination fetch timed out/failed: %s",
                    exc,
                )
            return

        self._apply_mag_declination(declination)
        self._store_mag_declination_cache(declination, lat, lon, gps_time)
        app_logger.info("mag declination fetch succeeded: %.3f deg", declination)

    def update_bhi3_raw_log_state(self):
        if not self.available_sensors["MOTION"].get("BHI3_S"):
            return

        imu = self.sensor.get("i2c_imu")
        if imu is None:
            return

        msg = None
        if self._bhi3_raw_data_record_status != "START":
            if not imu.raw_log_enabled:
                imu.start_and_stop()
                if imu.raw_log_enabled:
                    self._bhi3_raw_data_record_status = "START"
                    msg = "[BHI3] raw log started"
        elif self._bhi3_raw_data_record_status == "START":
            if imu.raw_log_enabled:
                imu.start_and_stop()
                self._bhi3_raw_data_record_status = "STOP"
                msg = "[BHI3] raw log stopped"

        if msg is not None:
            if self.config.gui is not None:
                self.config.gui.show_popup(msg, 5)
            app_logger.debug(msg)

    def update_mag_calibration_state(self, show_popup=True):
        if not self.motion_sensor["MAG"]:
            msg = "[MAG] calibration unavailable"
        elif self.do_mag_calibration:
            self.do_mag_calibration = False
            self.invalidate_motion_basis()

            if self.raw_mags:
                np.savetxt("log/raw_mags.csv", self.raw_mags, delimiter=",", fmt="%.6f")
            if (
                self.values_mod["mag_min"] is not None
                and self.values_mod["mag_max"] is not None
            ):
                self.config.state.write()
                app_logger.info(f'mag_min: {self.values_mod["mag_min"]}')
                app_logger.info(f'mag_max: {self.values_mod["mag_max"]}')
            msg = "[MAG] calibration stopped"
        else:
            self.mag_calib_ready = False
            self.invalidate_motion_basis()
            self.config.state.values.pop("magnetic_heading_correction", None)
            self.values_mod["mag_min"] = None
            self.values_mod["mag_max"] = None
            self.raw_mags = []
            self.do_mag_calibration = True
            msg = "[MAG] calibration started"

        if show_popup and self.config.gui is not None:
            self.config.gui.show_popup(msg, 5)
        app_logger.info(msg)

    def update_pitch_roll_calibration_state(self, show_popup=True):
        if not self.motion_sensor["ACC"] and not self.motion_sensor["QUATERNION"]:
            msg = "[PITCH_ROLL] calibration unavailable"
        elif self.do_pitch_roll_calibration:
            self.do_pitch_roll_calibration = False
            msg = "[PITCH_ROLL] calibration canceled"
        else:
            self.do_pitch_roll_calibration = True
            self._reset_motion_windows(self._motion_dt)
            self.acc_raw_hist[:] = np.nan
            self.invalidate_motion_basis()
            self.config.state.values.pop("magnetic_heading_correction", None)
            msg = "[PITCH_ROLL] calibration started"

        if show_popup and self.config.gui is not None:
            self.config.gui.show_popup(msg, 5)
        app_logger.info(msg)

    def read_bhi3_s(self):
        if not self.available_sensors["MOTION"].get("BHI3_S"):
            return

        imu = self.sensor["i2c_imu"]
        if not imu.ready:
            return

        declination = self.config.G_IMU_MAG_DECLINATION
        self.values["heading_magnetic_declination_deg"] = declination
        self.values["heading_magnetic_raw_deg"] = (
            int(imu.heading) - self.bhi3_s_heading_corr + declination
        ) % 360
        self.values["heading_magnetic_deg"] = self.values["heading_magnetic_raw_deg"]
        self.values["heading_magnetic_timestamp"] = datetime.now()

        # BHI3 Shuttle mounting can be corrected by the common heading offset.
        # Map BHI roll -> bike pitch (look down is plus),
        # and BHI pitch -> bike roll with the same sign trend.
        self.values["pitch"] = math.radians(((float(imu.roll) + 360) % 360 - 180))
        self.values["roll"] = math.radians(((float(imu.pitch) + 180) % 360 - 180))
        self.values["grade_pitch"] = 100 * math.tan(self.values["pitch"])

    def change_axis(self, a, is_mag=False):
        # acc
        # X: to North (up rotation is plus)
        # Y: to West (up rotation is plus)
        # Z: to down (plus)

        # gyro(usually same as acc)
        # X: to North (right rotation is plus)
        # Y: to West (down rotation is plus)
        # Z: to down (Counterclockwise is plus)

        # mag(sometimes different from acc or gyro)
        # X: to North (north is max, south is min)
        # Y: to West (east is max, west is min)
        # Z: to down (minus)
        # Check that the azimuth can be obtained with math.atan2(y, x) in the horizontal state.

        # X-Y swap
        if is_mag and self.config.G_IMU_MAG_AXIS_SWAP_XY["STATUS"]:
            a[0:2] = a[1::-1]
        elif not is_mag and self.config.G_IMU_AXIS_SWAP_XY["STATUS"]:
            a[0:2] = a[1::-1]

        # X, Y, Zinversion
        if is_mag and self.config.G_IMU_MAG_AXIS_CONVERSION["STATUS"]:
            a = a * self.config.G_IMU_MAG_AXIS_CONVERSION["COEF"]
        elif not is_mag and self.config.G_IMU_AXIS_CONVERSION["STATUS"]:
            a = a * self.config.G_IMU_AXIS_CONVERSION["COEF"]

        return a

    def read_acc(self, return_raw=False):
        if not self.motion_sensor["ACC"]:
            return
        try:
            # get raw acc (normalized by gravitational acceleration, g = 9.80665)
            if self.available_sensors["MOTION"].get("BHI3_S"):
                self.values["acc_raw"] = np.array(self.sensor["i2c_imu"].acc)
            elif self.available_sensors["MOTION"].get("LSM303_ORIG"):
                self.sensor["i2c_imu"].read_acc()
                self.values["acc_raw"] = np.array(self.sensor["i2c_imu"].values["acc"])
            elif self.available_sensors["MOTION"].get(
                "BMI270"
            ) or self.available_sensors["MOTION"].get("LSM6DS3TRC"):
                self.values["acc_raw"] = np.array(self.sensor["i2c_imu"].acceleration)
            elif (
                self.available_sensors["MOTION"].get("LSM6DS")
                or self.available_sensors["MOTION"].get("ISM330DHCX")
                or self.available_sensors["MOTION"].get("BNO055")
                or self.available_sensors["MOTION"].get("ICM20948")
            ):
                # sometimes BNO055 returns [None, None, None] array occurs
                self.values["acc_raw"] = (
                    np.array(self.sensor["i2c_imu"].acceleration) / G
                )
            elif self.available_sensors["MOTION"].get("LSM9DS1"):
                self.values["acc_raw"] = (
                    np.array(list(self.sensor["i2c_imu"].acceleration)) / G
                )
            elif self.available_sensors["MOTION"].get("BMX160"):
                self.values["acc_raw"] = np.array(self.sensor["i2c_imu"].accel) / G
        except:
            return
        self._process_acc(return_raw)

    def _process_acc(self, return_raw=False):
        self.values["acc_raw"] = self.change_axis(self.values["acc_raw"])

        if return_raw:
            return

        self.values["acc_mod"] = self.values["acc_raw"].copy()

    def read_gyro(self, return_raw=False):
        if not self.motion_sensor["GYRO"]:
            return
        try:
            if self.available_sensors["MOTION"].get("BHI3_S"):  # rad/sec
                self.values["gyro_raw"] = np.array(self.sensor["i2c_imu"].gyro)
            elif self.available_sensors["MOTION"].get("BMI270"):  # rad/sec
                self.values["gyro_raw"] = np.array(self.sensor["i2c_imu"].gyro)
            elif (
                self.available_sensors["MOTION"].get("LSM6DS")  # rad/sec
                or self.available_sensors["MOTION"].get("LSM6DS3TRC")
                or self.available_sensors["MOTION"].get("ISM330DHCX")  # rad/sec
                or self.available_sensors["MOTION"].get("BMX160")  # deg/sec
                or self.available_sensors["MOTION"].get("ICM20948")  # deg/sec
            ):
                self.values["gyro_raw"] = np.array(self.sensor["i2c_imu"].gyro)
            elif self.available_sensors["MOTION"].get("LSM9DS1"):  # rad/sec
                self.values["gyro_raw"] = np.array(list(self.sensor["i2c_imu"].gyro))
            elif self.available_sensors["MOTION"].get("BNO055"):  # rad/sec
                # sometimes BNO055 returns [None, None, None] array occurs
                self.values["gyro_raw"] = np.array(self.sensor["i2c_imu"].gyro) / 1.0
        except:
            return
        self.values["gyro_raw"] = self.change_axis(self.values["gyro_raw"])

        # convert units (degree -> radians)
        if self.available_sensors["MOTION"].get("BMX160") or self.available_sensors[
            "MOTION"
        ].get("ICM20948"):
            self.values["gyro_raw"] = np.radians(self.values["gyro_raw"])

        if return_raw:
            return

        # BHI3_S gyro is already preprocessed in the C layer.
        # Skip python-side calibration / LP / fusion path.
        if self.available_sensors["MOTION"].get("BHI3_S"):
            self.values["gyro_mod"] = self.values["gyro_raw"].copy()
            return

        # calibration
        self.gyro_average_array[:, 0:-1] = self.gyro_average_array[:, 1:]
        self.gyro_average_array[:, -1] = self.values["gyro_raw"]
        # if self.do_position_calibration:
        #    self.values_mod["gyro_ave"] = np.nanmean(self.gyro_average_array, axis=1)
        self.values["gyro_mod"] = self.values[
            "gyro_raw"
        ].copy()  # - self.values_mod["gyro_ave"]

        # LP filter
        self.lp_filter("gyro_mod", 5)

        self.integrate_gyro(self._motion_dt)

    def integrate_gyro(self, interval):
        # Preserve one-second complementary-filter retention across sample rates.
        ratio = 0.9**interval
        self.values["gyro"] = (
            ratio * (self.values["gyro"] + self.values["gyro_mod"] * interval)
            + (1 - ratio) * self._get_tilt_difference()
        )

    def read_mag(self):
        if not self.motion_sensor["MAG"]:
            return
        try:
            if (
                self.available_sensors["MOTION"].get("MMC5983MA")
                or self.available_sensors["MOTION"].get("BMM150")
                or self.available_sensors["MOTION"].get("BMM350")
                or self.available_sensors["MOTION"].get("LIS3MDL")
            ):
                self.values["mag_raw"] = np.array(self.sensor["i2c_mag"].magnetic)
            elif self.available_sensors["MOTION"].get(
                "LSM303_ORIG"
            ) or self.available_sensors["MOTION"].get("ICM20948"):
                self.values["mag_raw"] = np.array(self.sensor["i2c_imu"].magnetic)
            elif self.available_sensors["MOTION"].get("LSM9DS1"):
                self.values["mag_raw"] = np.array(list(self.sensor["i2c_imu"].magnetic))
            elif self.available_sensors["MOTION"].get("BMX160"):
                self.values["mag_raw"] = np.array(self.sensor["i2c_imu"].mag)
            elif self.available_sensors["MOTION"].get("BNO055"):
                # sometimes BNO055 returns [None, None, None] array occurs
                self.values["mag_raw"] = np.array(self.sensor["i2c_imu"].magnetic) / 1.0
        except Exception as e:
            app_logger.debug("read_mag error: %s", e)
            return
        self._process_mag()

    def _process_mag(self):
        self.values["mag_raw"] = self.change_axis(self.values["mag_raw"], is_mag=True)

        self.values["mag_mod"] = self.values["mag_raw"].copy()

        # calibration(hard/soft iron distortion)
        if self.do_mag_calibration:
            self.update_mag_calibration(self.values["mag_mod"])
            self.raw_mags.append(list(self.values["mag_raw"]))

        if self.mag_calib_ready:
            # hard iron distortion: - self.values['mag_center']
            # soft iron distortion: * self.values['mag_scale']
            self.values["mag_mod"] = (
                self.values["mag_mod"] - self.values["mag_center"]
            ) * self.values["mag_scale"]

        # LP filter
        # self.lp_filter('mag_mod', 4)

        # finalize mag
        self.values["mag"] = self.values["mag_mod"]

    def calc_mag_scales(self):
        self.values["mag_center"] = (
            self.values_mod["mag_max"] + self.values_mod["mag_min"]
        ) / 2
        axis = (self.values_mod["mag_max"] - self.values_mod["mag_min"]) / 2
        if np.any(np.isnan(axis)):
            self.mag_calib_ready = False
            return

        positive_axis = axis > 0
        if not np.any(positive_axis):
            self.mag_calib_ready = False
            return

        mag_scale = np.ones(3)
        mag_scale[positive_axis] = np.mean(axis[positive_axis]) / axis[positive_axis]
        self.values["mag_scale"] = mag_scale
        self.mag_calib_ready = True

    def update_mag_calibration(self, mag_sample):
        if np.any(np.isnan(mag_sample)) or not np.all(np.isfinite(mag_sample)):
            return

        pre_min = self.values_mod["mag_min"]
        pre_max = self.values_mod["mag_max"]
        if pre_min is None or pre_max is None:
            self.values_mod["mag_min"] = mag_sample.copy()
            self.values_mod["mag_max"] = mag_sample.copy()
        else:
            self.values_mod["mag_min"] = np.minimum(pre_min, mag_sample)
            self.values_mod["mag_max"] = np.maximum(pre_max, mag_sample)

        # store
        update_mag_min_max = False
        for pre, k in zip((pre_min, pre_max), ("mag_min", "mag_max")):
            if pre is None or np.any(pre != self.values_mod[k]):
                update_mag_min_max = True
                self.config.state.set_value(
                    k + "_" + self.sensor_label["MAG"], self.values_mod[k]
                )
        if update_mag_min_max:
            self.calc_mag_scales()

    def read_quaternion(self):
        if not self.motion_sensor["QUATERNION"]:
            return
        try:
            if self.available_sensors["MOTION"].get("BNO055"):
                # sometimes [None, None, None] array occurs
                self.values["quaternion"] = (
                    np.array(self.sensor["i2c_imu"].quaternion) / 1.0
                )
        except:
            return

    def calc_motion(self):
        # get pitch, roll and yaw into self.values
        self.get_pitch_roll_yaw()

        # detect start/stop status and position(fixed_pitch, fixed_roll)
        self.detect_motion()

        # calc acc based on fixed_pitch and fixed_roll
        self.modified_acc()

        # Calculate magnetic heading using yaw and the fixed mounting angles.
        self.calc_magnetic_heading(self.values["yaw_for_magnetic_heading"])

    def get_pitch_roll_yaw(self):
        # pitch : the direction to look down is plus
        # roll  : the direction to left up is plus
        # yaw   : clockwise rotation is plus, and the north is 0 (-180~+180)
        if self.motion_sensor["QUATERNION"]:
            self.calc_pitch_roll_yaw_from_quaternion()
        elif self.motion_sensor["ACC"] and self.motion_sensor["MAG"]:
            self.calc_pitch_roll_yaw_from_acc_mag()

    def calc_pitch_roll_yaw_from_quaternion(self):
        if not all(self.values["quaternion"]):
            return

        w, x, y, z = self.values["quaternion"]
        y2 = y * y
        self.values["roll"] = math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y2))

        sinp = 2 * (w * y - z * x)
        if abs(sinp) >= 1:
            self.values["pitch"] = math.copysign(math.pi / 2, sinp)
        else:
            self.values["pitch"] = math.asin(sinp)

        self.values["yaw"] = math.atan2(1 - 2 * (y2 + z * z), 2 * (w * z + x * y))
        self.values["yaw_for_magnetic_heading"] = self.values["yaw"]

    def calc_pitch_roll_yaw_from_acc_mag(self):
        if not self.motion_sensor["ACC"] or not self.motion_sensor["MAG"]:
            return

        self.values["pitch"], self.values["roll"] = self.get_pitch_roll(
            self.values["acc_mod"], acc_rest_z_sign=self._acc_rest_z_sign
        )
        self.values["yaw"] = self.get_yaw(
            self.values["mag"], self.values["pitch"], self.values["roll"]
        )

        self.values["yaw_for_magnetic_heading"] = self.get_yaw(
            self.values["mag"], self.values["fixed_pitch"], self.values["fixed_roll"]
        )

    def calc_magnetic_heading(self, yaw):
        self._schedule_mag_declination_update()
        declination = self.config.G_IMU_MAG_DECLINATION

        if np.isnan(yaw):
            if self.motion_sensor["MAG"]:
                self.values["heading_magnetic_declination_deg"] = declination
                self.values["heading_magnetic_raw_deg"] = (
                    int(
                        math.degrees(
                            math.atan2(self.values["mag"][1], self.values["mag"][0])
                        )
                        + declination
                    )
                    % 360
                )
                self.values["heading_magnetic_deg"] = self.values[
                    "heading_magnetic_raw_deg"
                ]
                self.values["heading_magnetic_timestamp"] = datetime.now()
            return

        # set heading with yaw
        self.values["heading_magnetic_declination_deg"] = declination
        tilt_heading = yaw + math.radians(declination)
        if tilt_heading < 0:
            tilt_heading += 2 * math.pi
        elif tilt_heading > 2 * math.pi:
            tilt_heading -= 2 * math.pi

        self.values["heading_magnetic_deg"] = int(math.degrees(tilt_heading))
        self.values["heading_magnetic_timestamp"] = datetime.now()

    @staticmethod
    def get_pitch_roll(acc, *, acc_rest_z_sign=1):
        pitch = math.atan2(-acc[X], (math.sqrt(acc[Y] ** 2 + acc[Z] ** 2)))
        roll = math.atan2(acc[Y], acc[Z] * acc_rest_z_sign)
        return pitch, roll

    def _get_tilt_difference(self):
        angles = np.zeros(3)
        if not np.isnan(self.values["pitch"]) and not np.isnan(self.values["roll"]):
            angles[:2] = (
                self.values["roll"] - self.values["fixed_roll"],
                self.values["pitch"] - self.values["fixed_pitch"],
            )
            angles[:2] = (angles[:2] + math.pi) % (2 * math.pi) - math.pi
        return angles

    @staticmethod
    def get_yaw(mag, pitch, roll):
        cos_p = math.cos(pitch)
        sin_p = math.sin(pitch)
        cos_r = math.cos(roll)
        sin_r = math.sin(roll)
        tiltcomp_x = mag[X] * cos_p + mag[Z] * sin_p
        tiltcomp_y = mag[X] * sin_r * sin_p + mag[Y] * cos_r - mag[Z] * sin_r * cos_p
        yaw = math.atan2(tiltcomp_y, tiltcomp_x)
        return yaw

    def detect_motion(self):
        # require acc
        if not self.motion_sensor["ACC"]:
            return

        self.update_moving_threshold()

        moving = 1
        if self.acc_variance[Z] < self.moving_threshold or (
            self.do_pitch_roll_calibration and self.acc_variance[Z] == 0
        ):
            moving = 0
        self.moving[0:-1] = self.moving[1:]
        self.moving[-1] = moving
        # moving status (0:off=stop, 1:on=running)
        self.values["m_stat"] = self.moving[-1]

        self.calibrate_pitch_roll_if_stopped()

    def calibrate_pitch_roll_if_stopped(self):
        # calibrate position
        if not self.do_pitch_roll_calibration or sum(self.moving) != 0:
            return

        pitch = roll = np.nan
        if self.motion_sensor["ACC"]:
            pitch, roll = self.get_pitch_roll(
                [
                    np.average(self.acc_raw_hist[0]),
                    np.average(self.acc_raw_hist[1]),
                    np.average(self.acc_raw_hist[2]),
                ],
                acc_rest_z_sign=self._acc_rest_z_sign,
            )
        elif self.motion_sensor["QUATERNION"]:
            pitch = np.average(self.euler_array[0])
            roll = np.average(self.euler_array[1])

        if not np.any(np.isnan((pitch, roll))):
            self.values["fixed_pitch"] = pitch
            self.values["fixed_roll"] = roll
            self.config.state.set_value("fixed_pitch", pitch)
            self.config.state.set_value("fixed_roll", roll, force_apply=True)
            self.values["gyro"] = np.zeros(3)
            self.do_pitch_roll_calibration = False
            self.invalidate_motion_basis()
            app_logger.info("fixed_pitch: %.1f deg", math.degrees(pitch))
            app_logger.info("fixed_roll: %.1f deg", math.degrees(roll))
            app_logger.info("[PITCH_ROLL] calibration stopped")
            gui = self.config.gui
            calibration_completed = getattr(
                gui, "pitch_roll_calibration_completed", None
            )
            if callable(calibration_completed):
                calibration_completed()

    def update_moving_threshold(self):
        if self.motion_sensor["ACC"]:
            self.acc_raw_hist[:, 0:-1] = self.acc_raw_hist[:, 1:]
            self.acc_raw_hist[:, -1] = self.values["acc_raw"]
        elif self.motion_sensor["QUATERNION"]:
            self.euler_array[:, 0:-1] = self.euler_array[:, 1:]
            self.euler_array[:, -1] = [self.values["pitch"], self.values["roll"]]

        self.acc_hist[:, 0:-1] = self.acc_hist[:, 1:]
        self.acc_hist[:, -1] = self.values["acc"]
        self.acc_variance = np.var(self.acc_hist, axis=1)

        if np.any(self.acc_variance == 0):
            return

        variance_order = np.floor(np.log10(self.acc_variance))
        self.values["acc_variance"] = variance_order
        o = variance_order[Z]
        # if np.sum(variance_order == o) >= 2 and o < self.moving_threshold_min:
        if o < self.moving_threshold_min:
            self.moving_threshold_min = o
            self.moving_threshold = pow(10, 0.57 * o)

    def _rotate_acc(self, pitch, roll):
        cos_p = math.cos(pitch)
        sin_p = math.sin(pitch)
        cos_r = math.cos(roll)
        sin_r = math.sin(roll)
        m_pitch = np.array([[cos_p, 0, sin_p], [0, 1, 0], [-sin_p, 0, cos_p]])
        m_roll = np.array([[1, 0, 0], [0, cos_r, -sin_r], [0, sin_r, cos_r]])
        acc = self.values["acc_mod"].copy()
        if self._acc_rest_z_sign == -1:
            # Level S800's downward-Z input using zero-based roll, then pitch.
            acc[Z] *= -1
            return m_pitch @ m_roll @ acc
        return m_roll @ m_pitch @ acc

    def modified_acc(self):
        if not self.motion_sensor["ACC"]:
            return
        self.values["acc"] = self._rotate_acc(self.values["pitch"], self.values["roll"])
        # remove gravity (converted acceleration - gravity)
        self.values["acc"][Z] -= 1.0

        self.values["acc_graph"] = self._rotate_acc(
            self.values["fixed_pitch"], self.values["fixed_roll"]
        )
        if self.available_sensors["MOTION"].get("BHI3_S"):
            self.values["acc_graph"][Z] += 1.0
        self.lp_filter("acc_graph", 3)

        # position quaternion
        # cosRoll = math.cos(roll*0.5)
        # sinRoll = math.sin(roll*0.5)
        # cosPitch = math.cos(pitch*0.5)
        # sinPitch = math.sin(pitch*0.5)
        # cosYaw = math.cos(yaw*0.5)
        # sinYaw = math.sin(yaw*0.5)
        # q0 = cosRoll * cosPitch * cosYaw + sinRoll * sinPitch * sinYaw
        # q1 = sinRoll * cosPitch * cosYaw - cosRoll * sinPitch * sinYaw
        # q2 = cosRoll * sinPitch * cosYaw + sinRoll * cosPitch * sinYaw
        # q3 = cosRoll * cosPitch * sinYaw - sinRoll * sinPitch * cosYaw

        # convert acceleration to earth coordinates
        # self.values['acc'][X] = (q0**2+q1**2-q2**2-q3**2)*ax + 2*(q1*q2-q0*q3)*ay + 2*(q0*q2+q1*q3)*az
        # self.values['acc'][Y] = 2*(q0*q3+q1*q2)*ax + (q0**2-q1**2+q2**2-q3**2)*ay + 2*(q2*q3-q0*q1)*az
        # self.values['acc'][Z] = 2*(q1*q3-q0*q2)*ax + 2*(q0*q1+q2*q3)*ay + (q0**2-q1**2-q2**2+q3**2)*az

        # motion
        self.values["motion"] = math.sqrt(
            sum(list(map(lambda x: x**2, self.values["acc_mod"])))
        )

    def update_motion_graph(self):
        # The display history keeps its slow cadence when IMU packets speed up.
        if not self.motion_sensor["ACC"]:
            return
        for g in self.graph_keys:
            self.graph_values[g][:, 0:-1] = self.graph_values[g][:, 1:]
            self.graph_values[g][:, -1] = self.values["acc_graph"]

    def lp_filter(self, key, filter_val):
        if not np.any(np.isnan(self.pre_value[key])):
            retention = ((filter_val - 1) / filter_val) ** self._motion_dt
            self.values[key] = (1 - retention) * self.values[
                key
            ] + retention * self.pre_value[key]
        self.pre_value[key] = self.values[key].copy()
