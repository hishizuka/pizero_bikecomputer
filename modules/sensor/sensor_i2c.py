from datetime import datetime
from importlib import import_module
import asyncio
import math
import os
from pathlib import Path
import time

import numpy as np

from modules.app_logger import app_logger
from modules.board_config import BridgeType, I2CDevice, get_bhi3_s_heading_corr
from modules.utils.altitude import TOTAL_ASCENT_THRESHOLD, update_altitude_reference
from .sensor import Sensor
from .sensor_imu import G, SensorIMU
from modules.utils.sensor_samples import AccelerationSample
from .i2c.detection import i2c_addr_present as _i2c_addr_present

# I2C
_SENSOR_I2C = False
try:
    import smbus2
    _SENSOR_I2C = True
except ImportError:
    pass
if _SENSOR_I2C:
    app_logger.info("  I2C")

# I2C addresses for Cython-based helpers (keep in sync with corresponding C headers).
BHI3_I2C_ADDR = 0x28
BHI3_CHIP_ID_REG = 0x2B
BHI360_CHIP_ID = 0x7A
BHI385_CHIP_ID = 0x7C
BHI3_HELPER_DIR = Path(__file__).resolve().parent / "i2c/cython/bhi3_shuttle_board_3"
BHI3_HELPER_GLOB = "bhi3_s_helper*.so"
BHI3_TARGET_MARKER = BHI3_HELPER_DIR / "__pycache__" / "bhi3_s_helper.target"
BMP5_I2C_ADDRS = (0x46, 0x47)
BMP5_I2C_ADDR = BMP5_I2C_ADDRS[0]
BMI270_I2C_ADDRS = (0x68, 0x69)
BMI270_I2C_ADDR = BMI270_I2C_ADDRS[0]
BMM150_I2C_ADDRS = (0x10, 0x11, 0x12, 0x13)
BMM150_I2C_ADDR = BMM150_I2C_ADDRS[0]
BMM350_I2C_ADDR = 0x14


def _normalize_bhi3_target(target):
    target = (target or "").strip().lower()
    if target in ("360", "bhi360", "385", "bhi385"):
        return f"bhi{target[-3:]}"
    return ""


def _bhi3_target_sensor_name(target):
    target = _normalize_bhi3_target(target)
    if target == "bhi360":
        return "BHI360"
    if target == "bhi385":
        return "BHI385"
    return "BHI3_S"


def _remove_bhi3_helper_extensions():
    for path in BHI3_HELPER_DIR.glob(BHI3_HELPER_GLOB):
        path.unlink(missing_ok=True)


def _write_bhi3_target_marker(target):
    try:
        BHI3_TARGET_MARKER.parent.mkdir(exist_ok=True)
        BHI3_TARGET_MARKER.write_text(f"{target}\n")
    except OSError:
        pass


def _prepare_bhi3_build_target():
    chip_id = None
    if _SENSOR_I2C:
        bus = None
        try:
            bus = smbus2.SMBus(1)
            chip_id = bus.read_byte_data(BHI3_I2C_ADDR, BHI3_CHIP_ID_REG)
        except Exception:
            chip_id = None
        finally:
            if bus is not None:
                try:
                    bus.close()
                except Exception:
                    pass

    detected_target = ""
    if chip_id == BHI360_CHIP_ID:
        detected_target = "bhi360"
    elif chip_id == BHI385_CHIP_ID:
        detected_target = "bhi385"

    env_target = _normalize_bhi3_target(os.environ.get("BHI3_TARGET", ""))
    target = detected_target or env_target
    if not target:
        return ""

    if env_target and detected_target and env_target != detected_target:
        app_logger.warning(
            f"BHI3_TARGET={env_target} does not match chip id 0x{chip_id:02X}; using {detected_target}"
        )

    os.environ["BHI3_TARGET"] = target
    try:
        marker_target = _normalize_bhi3_target(BHI3_TARGET_MARKER.read_text().strip())
    except OSError:
        marker_target = ""

    if marker_target != target and any(BHI3_HELPER_DIR.glob(BHI3_HELPER_GLOB)):
        _remove_bhi3_helper_extensions()

    if chip_id is not None:
        app_logger.info(f"BHI3 chip id 0x{chip_id:02X}; target {target}")
    return target


class SensorI2C(SensorIMU, Sensor):
    sensor = {}
    available_sensors = {
        "PRESSURE": {},
        "MOTION": {},  # includes acc, gyro and mag
        "LIGHT": {},
        "UV": {},
        "GAS": {},
        "BUTTON": {},
        "BATTERY": {},
    }
    elements = (
        "temperature",
        "pressure_raw",
        "pressure_mod",
        "pressure",
        "humidity",
        "discomfort_index",
        "altitude",
        "pre_altitude",
        "vertical_speed",
        "light",
        "infrared",
        "uvi",
        "voc_index",
        "raw_gas",
        "voltage_battery",
        "current_battery",
        "voltage_out",
        "current_out",
        "battery_percentage",
    ) + SensorIMU.motion_elements
    # for median filter and hampel filter(outlier=spike detection)
    median_keys = ["pressure_mod"]
    pre_value_window_size = 10
    # for average
    average_keys = ["altitude"]
    ave_window_size = 7

    # constants
    # for altitude
    sealevel_pa = 1013.25
    sealevel_temp = 273.15 + 20  # The temperature is fixed at 20 degrees Celsius.
    sealevel_altitude_calibrated = False
    total_ascent_threshold = TOTAL_ASCENT_THRESHOLD

    # for vertical speed
    vspeed_array = []
    vspeed_window_duration = 2  # [s]
    vspeed_window_size = vspeed_window_duration
    timestamp_array = []
    timestamp_duration = vspeed_window_duration  # [s]
    timestamp_size = timestamp_duration

    quit_status = False

    def sensor_init(self):
        self.init_motion()
        self.pre_values_array = {}
        self.median_val = {}
        self.average_val = {}
        self.sensor = {}
        self.available_sensors = {
            "PRESSURE": {},
            "MOTION": {},
            "LIGHT": {},
            "UV": {},
            "GAS": {},
            "BUTTON": {},
            "BATTERY": {},
        }
        self.reset()

        if self.config.board_preset.bridge == BridgeType.UART:
            self.sensor_label["MAG"] = "BMM150"
        elif not _SENSOR_I2C:
            return
        elif self.config.board_preset.i2c_sensors is None:
            self.detect_sensors()
            self.set_sensors()
        else:
            self._init_configured_sensors()

        # self.reset()

        restored_sealevel_pa = self.config.state.get_value("sealevel_pa", None)
        if restored_sealevel_pa is not None:
            self.sealevel_pa = restored_sealevel_pa

        restored_sealevel_temp = self.config.state.get_value("sealevel_temp", None)
        if restored_sealevel_temp is not None:
            self.sealevel_temp = restored_sealevel_temp

        if restored_sealevel_pa is not None or restored_sealevel_temp is not None:
            self.sealevel_altitude_calibrated = True

        self.restore_motion()

    def _init_configured_sensors(self):
        initializers = {
            I2CDevice.BHI3: self._enable_bhi3,
            I2CDevice.VCNL4040: self._enable_vcnl4040,
            I2CDevice.LTR308ALS: self._enable_ltr308als,
            I2CDevice.BMP581: self._enable_bmp581,
            I2CDevice.BMI270: self._enable_bmi270,
            I2CDevice.BMM150: self._enable_bmm150,
            I2CDevice.LSM6DS3TRC: self._enable_lsm6ds3trc,
        }

        for choice in self.config.board_preset.i2c_sensors:
            detected = False
            for device in choice.candidates:
                if initializers[device]():
                    detected = True
                    break
            if choice.required and not detected:
                names = ", ".join(device.value for device in choice.candidates)
                app_logger.warning(f"Required I2C sensor not detected: {names}")

        self.set_sensors()
        self.print_sensors()

    def _enable_bhi3(self):
        self.set_bhi3_s()
        return self.available_sensors["MOTION"].get("BHI3_S", False)

    def _enable_vcnl4040(self):
        detected = self.detect_light_vncl4040()
        self.available_sensors["LIGHT"]["VCNL4040"] = detected
        return detected

    def _enable_ltr308als(self):
        detected = self.detect_light_ltr308als()
        self.available_sensors["LIGHT"]["LTR308ALS"] = detected
        return detected

    def _enable_bmp581(self):
        detected = self.detect_pressure_bmp581()
        self.available_sensors["PRESSURE"]["BMP581"] = detected
        return detected

    def _enable_bmi270(self):
        detected = self.detect_motion_bmi270()
        self.available_sensors["MOTION"]["BMI270"] = detected
        if detected:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
        return detected

    def _enable_bmm150(self):
        detected = self.detect_motion_bmm150()
        self.available_sensors["MOTION"]["BMM150"] = detected
        if detected:
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "BMM150"
        return detected

    def _enable_lsm6ds3trc(self):
        detected = self.detect_motion_lsm6ds3trc()
        self.available_sensors["MOTION"]["LSM6DS3TRC"] = detected
        if detected:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
        return detected

    def detect_sensors(self):
        # pressure sensors
        self.available_sensors["PRESSURE"]["LPS3XHW"] = self.detect_pressure_lps3xhw()
        if not self.available_sensors["PRESSURE"]["LPS3XHW"]:
            self.available_sensors["PRESSURE"][
                "LPS3XHW_ORIG"
            ] = self.detect_pressure_lps3xhw_orig()
        self.available_sensors["PRESSURE"]["BMP280"] = self.detect_pressure_bmp280()
        if not self.available_sensors["PRESSURE"]["BMP280"]:
            self.available_sensors["PRESSURE"][
                "BMP280_ORIG"
            ] = self.detect_pressure_bmp280_orig()
        self.available_sensors["PRESSURE"]["BMP3XX"] = self.detect_pressure_bmp3xx()
        self.available_sensors["PRESSURE"]["MS5637"] = self.detect_pressure_ms5637()
        self.available_sensors["PRESSURE"]["BME280"] = self.detect_pressure_bme280()
        self.available_sensors["PRESSURE"]["BMP581"] = self.detect_pressure_bmp581()

        # motion sensors
        # assume accelerometer range is 2g. moving_threshold is affected.
        self.available_sensors["MOTION"][
            "LSM303_ORIG"
        ] = self.detect_motion_lsm303_orig()
        self.available_sensors["MOTION"]["LIS3MDL"] = self.detect_motion_lis3mdl()
        self.available_sensors["MOTION"]["LSM6DS"] = self.detect_motion_lsm6ds()
        self.available_sensors["MOTION"]["ISM330DHCX"] = self.detect_motion_ism330dhcx()
        self.available_sensors["MOTION"]["MMC5983MA"] = self.detect_motion_mmc5983ma()
        self.available_sensors["MOTION"]["LSM9DS1"] = self.detect_motion_lsm9ds1()
        self.available_sensors["MOTION"]["BMX160"] = self.detect_motion_bmx160()
        self.available_sensors["MOTION"]["BNO055"] = self.detect_motion_bno055()
        self.available_sensors["MOTION"]["ICM20948"] = self.detect_motion_icm20948()
        self.available_sensors["MOTION"]["BMI270"] = self.detect_motion_bmi270()
        self.available_sensors["MOTION"]["BMM150"] = self.detect_motion_bmm150()
        self.available_sensors["MOTION"]["BMM350"] = self.detect_motion_bmm350()

        if self.available_sensors["MOTION"]["LSM303_ORIG"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "LSM303"
        if self.available_sensors["MOTION"]["LIS3MDL"]:
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "LIS3MDL"
        if self.available_sensors["MOTION"]["LSM6DS"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
        if self.available_sensors["MOTION"]["ISM330DHCX"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
        if self.available_sensors["MOTION"]["MMC5983MA"]:
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "MMC5983MA"
        if self.available_sensors["MOTION"]["LSM9DS1"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "LSM9DS1"
        if self.available_sensors["MOTION"]["BMX160"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "BMX160"
        if self.available_sensors["MOTION"]["BNO055"]:
            self.motion_sensor["ACC"] = True
            # self.motion_sensor['GYRO'] = True
            self.motion_sensor["MAG"] = True
            # self.motion_sensor['EULER'] = True
            self.motion_sensor["QUATERNION"] = True
            self.sensor_label["MAG"] = "BNO055"
        if self.available_sensors["MOTION"]["ICM20948"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "ICM20948"
        if self.available_sensors["MOTION"]["BMI270"]:
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
        if self.available_sensors["MOTION"]["BMM150"]:
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "BMM150"
        if self.available_sensors["MOTION"]["BMM350"]:
            self.motion_sensor["MAG"] = True
            self.sensor_label["MAG"] = "BMM350"

        # light sensors
        self.available_sensors["LIGHT"]["TCS3472"] = self.detect_light_tcs3472()
        self.available_sensors["LIGHT"]["VCNL4040"] = self.detect_light_vncl4040()
        self.available_sensors["LIGHT"]["LTR308ALS"] = self.detect_light_ltr308als()
        self.available_sensors["LIGHT"]["TSL2591"] = self.detect_light_tsl2591()

        # uv sensor
        self.available_sensors["UV"]["LTR390"] = self.detect_light_ltr390()

        # gas
        self.available_sensors["GAS"]["SGP40"] = self.detect_gas_sgp40()

        # button
        self.available_sensors["BUTTON"][
            "BUTTON_SHIM"
        ] = self.detect_button_button_shim()
        self.available_sensors["BUTTON"]["MCP23008"] = self.detect_button_mcp230xx()

        # battery
        self.available_sensors["BATTERY"]["PIJUICE"] = self.detect_battery_pijuice()
        self.available_sensors["BATTERY"]["PISUGAR3"] = self.detect_battery_pisugar3()

        # BHI3 Shuttle Board 3.0
        self.set_bhi3_s()

        # print
        self.print_sensors()

    def print_sensors(self):
        app_logger.info("detected I2C sensors:")
        for k in self.available_sensors.keys():
            for kk in self.available_sensors[k]:
                if self.available_sensors[k][kk]:
                    app_logger.info(f"  {k}: {self._sensor_log_name(kk)}")

    def _sensor_log_name(self, sensor_name):
        if sensor_name == "BHI3_S":
            return self._bhi3_s_log_name()
        return sensor_name

    def _bhi3_s_log_name(self):
        return _bhi3_target_sensor_name(self.bhi3_s_target)

    def set_bhi3_s(self):
        self.bhi3_s_target = ""
        if self.detect_bhi3_s_c():
            self.available_sensors["MOTION"]["BHI3_S"] = True
            self.sensor["i2c_imu"] = self.sensor_bhi3_s
            self.motion_sensor["ACC"] = True
            self.motion_sensor["GYRO"] = True
            # BHI3 handles magnetometer fusion internally for its orientation sensor.
            # Keep MAG disabled to bypass the generic Python heading/tilt path.
            self.motion_sensor["MAG"] = False
            self.sensor_label["MAG"] = ""
            self.available_sensors["PRESSURE"]["BHI3_S"] = True  # includes BMP581 and BME688
            self.sensor["i2c_baro_temp"] = self.sensor_bhi3_s
            self.bhi3_s_heading_corr = get_bhi3_s_heading_corr(
                self.config.G_IMU_MAG_AXIS_SWAP_XY["STATUS"],
                self.config.G_IMU_MAG_AXIS_CONVERSION["STATUS"],
                self.config.G_IMU_MAG_AXIS_CONVERSION["COEF"],
            )

    def set_sensors(self):
        # barometic pressure & temperature sensor
        if self.available_sensors["PRESSURE"].get("BMP280"):
            self.sensor["i2c_baro_temp"] = self.sensor_bmp280
        elif self.available_sensors["PRESSURE"].get("BMP280_ORIG"):
            self.sensor["i2c_baro_temp"] = self.sensor_bmp280
        elif self.available_sensors["PRESSURE"].get("BME280"):
            self.sensor["i2c_baro_temp"] = self.sensor_bme280
        elif self.available_sensors["PRESSURE"].get("LPS3XHW"):
            self.sensor["i2c_baro_temp"] = self.sensor_lps35hw
        elif self.available_sensors["PRESSURE"].get("LPS3XHW_ORIG"):
            self.sensor["i2c_baro_temp"] = self.sensor_lps33hw
        elif self.available_sensors["PRESSURE"].get("BMP3XX"):
            self.sensor["i2c_baro_temp"] = self.sensor_bmp3xx
        elif self.available_sensors["PRESSURE"].get("MS5637"):
            self.sensor["i2c_baro_temp"] = self.sensor_ms5637
        elif self.available_sensors["PRESSURE"].get("BMP581"):
            self.sensor["i2c_baro_temp"] = self.sensor_bmp581

        # accelerometer & magnetometer sensor
        # acc + gyro
        if self.available_sensors["MOTION"].get("BMI270"):
            self.sensor["i2c_imu"] = self.sensor_bmi270
        elif self.available_sensors["MOTION"].get("LSM6DS3TRC"):
            self.sensor["i2c_imu"] = self.sensor_lsm6ds3trc
        elif self.available_sensors["MOTION"].get("LSM6DS"):
            self.sensor["i2c_imu"] = self.sensor_lsm6ds
        # acc + mag
        if self.available_sensors["MOTION"].get("ISM330DHCX"):
            self.sensor["i2c_imu"] = self.sensor_ism330dhcx
        elif self.available_sensors["MOTION"].get("LSM303_ORIG"):
            self.sensor["i2c_imu"] = self.sensor_lsm303
        # mag
        if self.available_sensors["MOTION"].get("BMM150"):
            self.sensor["i2c_mag"] = self.sensor_bmm150
        elif self.available_sensors["MOTION"].get("BMM350"):
            self.sensor["i2c_mag"] = self.sensor_bmm350
        elif self.available_sensors["MOTION"].get("MMC5983MA"):
            self.sensor["i2c_mag"] = self.sensor_mmc5983ma
        elif self.available_sensors["MOTION"].get("LIS3MDL"):
            self.sensor["i2c_mag"] = self.sensor_lis3mdl
        # acc + gyro + mag
        if self.available_sensors["MOTION"].get("BMX160"):
            self.sensor["i2c_imu"] = self.sensor_bmx160
        elif self.available_sensors["MOTION"].get("LSM9DS1"):
            self.sensor["i2c_imu"] = self.sensor_lsm9ds1
        elif self.available_sensors["MOTION"].get("ICM20948"):
            self.sensor["i2c_imu"] = self.sensor_icm20948
        # euler and quaternion
        if self.available_sensors["MOTION"].get("BNO055"):
            self.sensor["i2c_imu"] = self.sensor_bno055

        # light sensor
        if self.available_sensors["LIGHT"].get("VCNL4040"):
            self.sensor["lux"] = self.sensor_vcnl4040
        elif self.available_sensors["LIGHT"].get("LTR308ALS"):
            self.sensor["lux"] = self.sensor_ltr308als
        elif self.available_sensors["LIGHT"].get("TCS3472"):
            self.sensor["lux"] = self.sensor_tcs3472
        elif self.available_sensors["LIGHT"].get("TSL2591"):
            self.sensor["lux"] = self.sensor_tsl2591

        # uv sensor
        if self.available_sensors["UV"].get("LTR390"):
            self.sensor["uv"] = self.sensor_ltr390

        # gas sensor
        if self.available_sensors["GAS"].get("SGP40"):
            self.sensor["gas"] = self.sensor_sgp40

        if self.available_sensors["MOTION"].get("BHI3_S"):
            self.sensor["i2c_imu"] = self.sensor_bhi3_s
        if self.available_sensors["PRESSURE"].get("BHI3_S"):
            self.sensor["i2c_baro_temp"] = self.sensor_bhi3_s

    def reset(self):
        for key in self.elements:
            self.values[key] = np.nan
        self.reset_motion()
        for key in self.median_keys:
            self.pre_values_array[key] = np.full(self.pre_value_window_size, np.nan)
        for key in self.average_keys:
            self.average_val[key] = np.full(self.ave_window_size, np.nan)
        for key in ("total_ascent", "total_descent", "accumulated_altitude"):
            self.values[key] = 0
        samples_per_second = max(1, int(1 / self.config.G_I2C_INTERVAL))
        self.vspeed_window_size = self.vspeed_window_duration * samples_per_second
        self.timestamp_size = self.timestamp_duration * samples_per_second
        self.timestamp_array = [None] * self.timestamp_size
        self.vspeed_array = [np.nan] * self.vspeed_window_size

    def start_coroutine(self):
        asyncio.create_task(self.start())

    @property
    def _gyro_interval_reader(self):
        if not self.motion_sensor["GYRO"]:
            return None
        return getattr(self.sensor["i2c_imu"], "read_gyro_interval", None)

    @property
    def motion_interval(self):
        if not self.do_mag_calibration and self._gyro_interval_reader is not None:
            return self.config.G_IMU_INTERVAL
        return super().motion_interval

    async def update_motion(self):
        reader = self._gyro_interval_reader
        if reader is None or self.do_mag_calibration:
            await super().update_motion()
            return
        self._set_motion_dt(self.motion_interval)
        try:
            interval = await asyncio.to_thread(reader)
        except OSError as error:
            app_logger.debug("Native gyro: %s", error)
            interval = None
        if self.quit_status or self.do_mag_calibration:
            return
        if interval is not None:
            raw_acc, rate, dt_us, _, _ = interval
            sample = AccelerationSample.from_reading(raw_acc, datetime.now())
            if sample is not None:
                self.values["acc_raw"] = np.asarray(sample.value)
                self._process_acc()
            self.values["gyro_raw"] = self.change_axis(np.asarray(rate))
            self.values["gyro_mod"] = self.values["gyro_raw"].copy()
            self.integrate_gyro(dt_us / 1_000_000)
        self.read_mag()
        self.calc_motion()

    async def start(self):
        # One owner schedules both paths; only motion consumes IMU queues.
        now = time.monotonic()
        motion_due = now + self.motion_interval
        environment_due = now + self.config.G_I2C_INTERVAL
        while not self.quit_status:
            await asyncio.sleep(
                max(0.0, min(motion_due, environment_due) - time.monotonic())
            )
            if self.quit_status:
                break
            now = time.monotonic()
            if now >= motion_due:
                await self.update_motion()
                if self.on_motion_update is not None:
                    self.on_motion_update()
                interval = self.motion_interval
                motion_due += (
                    math.floor((time.monotonic() - motion_due) / interval) + 1
                ) * interval
            if now >= environment_due:
                await self.update_environment()
                self.update_motion_graph()
                interval = self.config.G_I2C_INTERVAL
                environment_due += (
                    math.floor((time.monotonic() - environment_due) / interval) + 1
                ) * interval

    def quit(self):
        self.quit_status = True
        if self._mag_declination_task is not None:
            self._mag_declination_task.cancel()
        if self.available_sensors["BUTTON"].get("MCP23008", False):
            self.sensor_mcp23008.quit()
        if self.available_sensors["MOTION"].get("LSM6DS3TRC"):
            try:
                self.sensor_lsm6ds3trc.close()
            except OSError as error:
                app_logger.warning("Failed to stop LSM6DS3TR-C: %s", error)

    async def update(self):
        await self.update_motion()
        await self.update_environment()
        self.update_motion_graph()

    async def update_environment(self):
        self.values["timestamp"] = datetime.now()
        self.timestamp_array[:-1] = self.timestamp_array[1:]
        self.timestamp_array[-1] = self.values["timestamp"]
        self.read_baro_temp()
        self.calc_altitude()

        self.read_light()
        self.read_gas()

        self.read_battery()


    def read_light(self):
        if not self.available_sensors["LIGHT"] and not self.available_sensors["UV"]:
            return
        try:
            if (
                self.available_sensors["LIGHT"].get("VCNL4040")
                or self.available_sensors["LIGHT"].get("LTR308ALS")
                or self.available_sensors["LIGHT"].get("TSL2591")
            ):
                self.values["light"] = int(self.sensor["lux"].lux)
            elif self.available_sensors["LIGHT"].get("TCS3472"):
                self.values["light"] = int(self.sensor["lux"].light())
            if self.available_sensors["LIGHT"].get("TSL2591"):
                self.values["infrared"] = int(self.sensor["lux"].infrared)
            if self.available_sensors["UV"].get("LTR390"):
                self.values["uvi"] = int(self.sensor["uv"].uvi)
        except:
            return

    def read_gas(self):
        if not self.available_sensors["GAS"]:
            return
        try:
            if (
                self.available_sensors["GAS"].get("SGP40")
                and self.available_sensors["PRESSURE"].get("BME280")
            ):
                self.values["voc_index"] = int(
                    self.sensor["gas"].measure_index(
                        temperature=self.values["temperature"],
                        relative_humidity=self.values["humidity"],
                    )
                )
                self.values["raw_gas"] = int(self.sensor["gas"].raw)
        except:
            return

    def read_battery(self):
        if not self.available_sensors["BATTERY"]:
            return
        try:
            if self.available_sensors["BATTERY"].get("PIJUICE"):
                bv = self.sensor_pijuice.status.GetBatteryVoltage()
                bc = self.sensor_pijuice.status.GetBatteryCurrent()
                iv = self.sensor_pijuice.status.GetIoVoltage()
                ic = self.sensor_pijuice.status.GetIoCurrent()
                bl = self.sensor_pijuice.status.GetChargeLevel()
                if bv["error"] == "NO_ERROR":
                    self.values["voltage_battery"] = bv["data"] / 1000
                if bc["error"] == "NO_ERROR":
                    self.values["current_battery"] = bc["data"] / 1000
                if iv["error"] == "NO_ERROR":
                    self.values["voltage_out"] = iv["data"] / 1000
                if ic["error"] == "NO_ERROR":
                    self.values["current_out"] = ic["data"] / 1000
                if bl["error"] == "NO_ERROR":
                    self.values["battery_percentage"] = bl["data"]
            elif self.available_sensors["BATTERY"].get("PISUGAR3"):
                self.sensor_pisugar3.read()
                self.values["battery_percentage"] = self.sensor_pisugar3.battery_level
        except:
            pass

    def read_baro_temp(self):
        if not any(self.available_sensors["PRESSURE"].values()):
            return

        sp = self.available_sensors["PRESSURE"]
        baro = self.sensor["i2c_baro_temp"]

        def get_discomfort_index():
            if not any(np.isnan([self.values["humidity"], self.values["temperature"]])):
                temperature = self.values["temperature"]
                self.values["discomfort_index"] = (
                    0.81 * temperature
                    + 0.01 * self.values["humidity"] * (0.99 * temperature - 14.3)
                    + 46.3
                )

        if sp.get("BHI3_S"):
            self.values["temperature"] = round(baro.temperature, 1)
            self.values["pressure"] = baro.pressure
            self.values["pressure_raw"] = self.values["pressure"]
            # Keep compatibility for downstream users that read pressure_mod.
            self.values["pressure_mod"] = self.values["pressure"]
            self.values["humidity"] = baro.humidity
            get_discomfort_index()
            return

        try:
            if not (sp.get("BMP581") and not hasattr(baro, "read")) and any(
                sp.get(name)
                for name in (
                    "LPS3XHW_ORIG",
                    "BMP280_ORIG",
                    "BME280",
                    "BMP3XX",
                    "MS5637",
                    "BMP581",
                )
            ):
                baro.read()
            # BMP5_C refreshes both values when pressure is accessed.
            pressure = baro.pressure
            temperature = baro.temperature
            self.values["temperature"] = round(temperature, 1)
            self.values["pressure_raw"] = pressure
            if sp.get("BME280"):
                self.values["humidity"] = baro.relative_humidity
                get_discomfort_index()
        except:
            return

        self.values["pressure_mod"] = self.values["pressure_raw"]

        if not (sp.get("BMP3XX") or sp.get("BMP581")):
            # spike detection
            self.median_filter("pressure_mod")
            # outlier(spike) detection
            # sigma is not 3 but 10 for detecting pressure diff 0.3hPa around 1000hPa
            self.hampel_filter("pressure_mod", sigma=10, diff_min=0.02)

        # finalize
        self.values["pressure"] = self.values["pressure_mod"]

    def calc_altitude(self):
        if np.isnan(self.values["pressure"]):
            return

        altitude_raw = (
            self.sealevel_temp
            / 0.0065
            * (1 - pow(self.values["pressure"] / self.sealevel_pa, 1.0 / 5.257))
        )

        if any(
            self.available_sensors["PRESSURE"].get(sensor)
            for sensor in ("BHI3_S", "BMP3XX", "BMP581")
        ):
            self.values["altitude"] = round(altitude_raw, 1)
        else:
            # average filter
            self.average_val["altitude"][0:-1] = self.average_val["altitude"][1:]
            self.average_val["altitude"][-1] = altitude_raw
            self.values["altitude"] = round(np.nanmean(self.average_val["altitude"]), 1)

        if self.config.G_STOPWATCH_STATUS == "START":
            # total ascent/descent
            v = self.values["altitude"]
            self.values["pre_altitude"], alt_diff = update_altitude_reference(
                v,
                self.values["pre_altitude"],
                self.total_ascent_threshold,
            )
            if alt_diff > 0:
                self.values["total_ascent"] += alt_diff
            elif alt_diff < 0:
                self.values["total_descent"] += -alt_diff
            self.values["accumulated_altitude"] += alt_diff

            # vertical speed (m/s)
            self.vspeed_array[0:-1] = self.vspeed_array[1:]
            # self.vspeed_array[-1] = self.values['altitude']
            self.vspeed_array[-1] = self.values["pre_altitude"]
            if (
                self.timestamp_array[0] is not None
                and self.timestamp_array[-1] is not None
            ):
                time_delta = (
                    self.timestamp_array[-1] - self.timestamp_array[0]
                ).total_seconds()
                if time_delta > 0:
                    altitude_delta = self.vspeed_array[-1] - self.vspeed_array[0]
                    self.values["vertical_speed"] = altitude_delta / time_delta
        else:
            # Keep the reference current so resume excludes paused altitude changes.
            self.values["pre_altitude"] = self.values["altitude"]

    async def update_sealevel_pa(self, alt, force=False):
        if (
            (not force and self.sealevel_altitude_calibrated)
            or np.isnan(self.values["pressure"])
            or np.isnan(self.values["temperature"])
            or np.isnan(alt)
        ):
            return
        if self.config.logger is None:
            return

        # get temperature
        temperature = None

        ant_temperature = np.nan
        sensor = self.config.logger.sensor
        ant_values = sensor.values["ANT+"]
        sensor_ant = sensor.sensor_ant
        ant_temp_available = sensor_ant.is_sensor_available("TEMP")
        ant_temp_id = self.config.get_ant_id_type("TEMP")

        if ant_temp_id in ant_values:
            ant_temperature = ant_values[ant_temp_id]["temperature"]

        # from ANT+ sensor (tempe), not use I2C sensor because of inaccuracy
        if (
            ant_temp_available
            and ant_temp_id != 0
            and not np.isnan(ant_temperature)
        ):
            temperature = ant_temperature
            self.sealevel_temp = 273.15 + ant_temperature + 0.0065 * alt

        # from Open-Meteo API with current point
        else:
            v = sensor.values["GPS"]
            try:
                api_data = await self.config.api.get_openmeteo_temperature_data(
                    v["lon"], v["lat"]
                )
                if api_data is not None and "current" in api_data:
                    temperature = api_data["current"]["temperature_2m"]
                    self.sealevel_temp = temperature + 273.15 + 0.0065 * alt
            except:
                pass

        self.sealevel_pa = self.values["pressure"] * pow(
            (self.sealevel_temp - 0.0065 * alt) / self.sealevel_temp, -5.257
        )
        self.config.state.set_value("sealevel_pa", self.sealevel_pa)
        self.config.state.set_value(
            "sealevel_temp", self.sealevel_temp, force_apply=True
        )

        # reset historical altitude
        self.average_val["altitude"] = np.full(self.ave_window_size, np.nan)
        self.values["pre_altitude"] = np.nan

        app_logger.info("update sealevel pressure")
        app_logger.info(f"altitude: {alt} m")
        app_logger.info(f"pressure: {round(self.values['pressure'], 3)} hPa")
        if temperature is not None:
            app_logger.info(f"temp: {round(temperature, 1)} C")
        app_logger.info(
            f"sealevel temperature: {round(self.sealevel_temp - 273.15, 1)} C"
        )
        app_logger.info(f"sealevel pressure: {round(self.sealevel_pa, 3)} hPa")

        self.sealevel_altitude_calibrated = True


    def median_filter(self, key):
        if key not in self.median_keys:
            return
        self.pre_values_array[key][0:-1] = self.pre_values_array[key][1:]
        self.pre_values_array[key][-1] = self.values[key]
        self.median_val[key] = np.nanmedian(self.pre_values_array[key])

    def hampel_filter(self, key, sigma=3, diff_min=0):
        if key not in self.median_keys:
            return
        hampel_std = 1.4826 * np.nanmedian(
            np.abs(self.pre_values_array[key] - self.median_val[key])
        )
        if np.isnan(hampel_std):
            return
        hampel_value = np.abs(self.values[key] - self.median_val[key])
        if (hampel_value > diff_min) and (hampel_value > sigma * hampel_std):
            app_logger.info(
                f"pressure spike:{datetime.now().strftime('%Y%m%d %H:%M:%S')}, {self.values[key]:.3f}hPa, diff:{hampel_value:.3f}, threshold:{sigma * hampel_std:.3f}"
            )
            self.values[key] = self.median_val[key]

    async def led_blink(self, sec):
        if not self.available_sensors["BUTTON"].get("BUTTON_SHIM"):
            return
        t = sec
        while t > 0:
            self.sensor_button_shim.set_pixel(0x00, 0xFF, 0x00)
            await asyncio.sleep(0.5)
            self.sensor_button_shim.set_pixel(0x00, 0x00, 0x00)
            await asyncio.sleep(0.5)
            t -= 1

    def detect_bhi3_s_c(self):
        if not _i2c_addr_present(BHI3_I2C_ADDR):
            return False
        try:
            bhi3_target = _prepare_bhi3_build_target()
            # Prefer a prebuilt Cython extension if available.
            try:
                from .i2c.cython.bhi3_shuttle_board_3.bhi3_s_helper import BHI3_S
            except Exception:
                import pyximport
                pyximport.install(inplace=True, language_level=3)
                from .i2c.cython.bhi3_shuttle_board_3.bhi3_s_helper import BHI3_S

            self.sensor_bhi3_s = BHI3_S(1)
            if not self.sensor_bhi3_s.status:
                self.sensor_bhi3_s.close()
                del self.sensor_bhi3_s
                return False

            # Wait briefly so bootstrap can report failure before use.
            for _ in range(20):  # ~1s
                if self.sensor_bhi3_s.last_error != 0:
                    break
                if self.sensor_bhi3_s.ready:
                    break
                time.sleep(0.05)

            if self.sensor_bhi3_s.last_error != 0:
                self.sensor_bhi3_s.close()
                del self.sensor_bhi3_s
                return False

            sensor_is_bhi385 = self.sensor_bhi3_s.is_bhi385

            if bhi3_target:
                is_target_bhi385 = bhi3_target == "bhi385"
                if sensor_is_bhi385 != is_target_bhi385:
                    self.sensor_bhi3_s.close()
                    del self.sensor_bhi3_s
                    _remove_bhi3_helper_extensions()
                    return False
                _write_bhi3_target_marker(bhi3_target)

            self.bhi3_s_target = bhi3_target or (
                "bhi385" if sensor_is_bhi385 else "bhi360"
            )

            return True
        except:
            return False

    def detect_pressure_bmp280(self):
        try:
            import board
            import busio
            import adafruit_bmp280

            i2c = busio.I2C(board.SCL, board.SDA)
            self.sensor_bmp280 = adafruit_bmp280.Adafruit_BMP280_I2C(i2c)
            self.sensor_bmp280.mode = adafruit_bmp280.MODE_NORMAL
            # STANDBY_TC_0_5, STANDBY_TC_10, STANDBY_TC_20, STANDBY_TC_62_5,
            # STANDBY_TC_125, STANDBY_TC_250, STANDBY_TC_500, STANDBY_TC_1000,
            self.sensor_bmp280.standby_period = adafruit_bmp280.STANDBY_TC_250
            # IIR_FILTER_DISABLE, IIR_FILTER_X2, IIR_FILTER_X4, IIR_FILTER_X8, IIR_FILTER_X16,
            self.sensor_bmp280.iir_filter = adafruit_bmp280.IIR_FILTER_X2
            # OVERSCAN_DISABLE, OVERSCAN_X1, OVERSCAN_X2, OVERSCAN_X4, OVERSCAN_X8, OVERSCAN_X16
            self.sensor_bmp280.overscan_pressure = adafruit_bmp280.OVERSCAN_X8
            self.sensor_bmp280.overscan_temperature = adafruit_bmp280.OVERSCAN_X1
            return True
        except:
            return False

    def detect_pressure_bmp280_orig(self):
        try:
            from .i2c.BMP280 import BMP280

            # device test
            if not BMP280.test():
                return False
            self.sensor_bmp280 = BMP280()
            return True
        except:
            return False

    def detect_pressure_lps3xhw(self):
        try:
            import board
            import adafruit_lps35hw

            self.sensor_lps35hw = adafruit_lps35hw.LPS35HW(board.I2C())
            self.sensor_lps35hw.low_pass_enabled = True
            # self.sensor_lps35hw.data_rate = adafruit_lps35hw.DataRate.RATE_1_HZ
            return True
        except:
            return False

    def detect_pressure_lps3xhw_orig(self):
        try:
            from .i2c.LPS33HW import LPS33HW

            if not LPS33HW.test():
                return False
            self.sensor_lps33hw = LPS33HW()
            return True
        except:
            return False

    def detect_pressure_bmp3xx(self):
        try:
            from .i2c.BMP3XX import BMP3XX

            # device test
            if not BMP3XX.test():
                return False
            self.sensor_bmp3xx = BMP3XX()
            return True
        except:
            return False

    def detect_pressure_ms5637(self):
        try:
            from .i2c.MS5637 import MS5637

            # device test
            if not MS5637.test():
                return False
            self.sensor_ms5637 = MS5637()
            return True
        except:
            return False

    def detect_pressure_bme280(self):
        try:
            import board
            from adafruit_bme280 import advanced as adafruit_bme280

            # for Waveshare Environment Sensor HAT
            self.sensor_bme280 = adafruit_bme280.Adafruit_BME280_I2C(
                board.I2C(), address=0x76
            )
            self.sensor_bme280.mode = adafruit_bme280.MODE_NORMAL
            # STANDBY_TC_0_5, STANDBY_TC_10, STANDBY_TC_20, STANDBY_TC_62_5,
            # STANDBY_TC_125, STANDBY_TC_250, STANDBY_TC_500, STANDBY_TC_1000,
            self.sensor_bme280.standby_period = adafruit_bme280.STANDBY_TC_250
            # IIR_FILTER_DISABLE, IIR_FILTER_X2, IIR_FILTER_X4, IIR_FILTER_X8, IIR_FILTER_X16,
            self.sensor_bme280.iir_filter = adafruit_bme280.IIR_FILTER_X2
            # OVERSCAN_DISABLE, OVERSCAN_X1, OVERSCAN_X2, OVERSCAN_X4, OVERSCAN_X8, OVERSCAN_X16
            self.sensor_bme280.overscan_pressure = adafruit_bme280.OVERSCAN_X8
            self.sensor_bme280.overscan_temperature = adafruit_bme280.OVERSCAN_X1
            return True
        except:
            return False

    def detect_pressure_bmp581(self):
        if self.detect_pressure_bmp581_c():
            return True

        try:
            from .i2c.BMP581 import BMP581

            # device test
            if not BMP581.test():
                return False
            self.sensor_bmp581 = BMP581()
            return True
        except:
            return False

    def detect_pressure_bmp581_c(self):
        return self._detect_i2c_helper("sensor_bmp581", "BMP5_C", BMP5_I2C_ADDRS)

    def _detect_i2c_helper(self, sensor_attr, helper_name, addresses):
        if not any(_i2c_addr_present(addr) for addr in addresses):
            return False
        try:
            # Prefer a prebuilt Cython extension if available.
            try:
                constructor = getattr(
                    import_module(".i2c.cython.i2c_helper", __package__), helper_name
                )
            except Exception:
                import pyximport
                pyximport.install(inplace=True, language_level=3)
                constructor = getattr(
                    import_module(".i2c.cython.i2c_helper", __package__), helper_name
                )

            sensor = constructor(1)
            setattr(self, sensor_attr, sensor)
            if sensor.status:
                return True
            delattr(self, sensor_attr)
            return False
        except:
            return False

    def detect_motion_lsm6ds3trc(self):
        try:
            from .i2c.LSM6DS3TRC import LSM6DS3TRC

            self.sensor_lsm6ds3trc = LSM6DS3TRC(bus=1, address=0x6A)
            return True
        except (ImportError, OSError, ValueError) as error:
            app_logger.info("LSM6DS3TR-C unavailable: %s", error)
            return False

    def detect_motion_lsm6ds(self):
        try:
            import board
            import busio
            import adafruit_lsm6ds.lsm6ds33

            try:
                self.sensor_lsm6ds = adafruit_lsm6ds.lsm6ds33.LSM6DS33(
                    busio.I2C(board.SCL, board.SDA)
                )
            except:
                # For BerryGPS-IMU v4
                adafruit_lsm6ds.lsm6ds33.LSM6DS33.CHIP_ID = 0x6A
                self.sensor_lsm6ds = adafruit_lsm6ds.lsm6ds33.LSM6DS33(
                    busio.I2C(board.SCL, board.SDA)
                )
            self.sensor_lsm6ds.accelerometer_range = adafruit_lsm6ds.AccelRange.RANGE_2G
            self.sensor_lsm6ds.gyro_range = adafruit_lsm6ds.GyroRange.RANGE_125_DPS
            self.sensor_lsm6ds.accelerometer_data_rate = (
                adafruit_lsm6ds.Rate.RATE_12_5_HZ
            )
            self.sensor_lsm6ds.gyro_data_rate = adafruit_lsm6ds.Rate.RATE_12_5_HZ
            return True
        except:
            return False

    def detect_motion_ism330dhcx(self):
        try:
            import board
            import busio
            import adafruit_lsm6ds.ism330dhcx

            try:
                self.sensor_ism330dhcx = adafruit_lsm6ds.ism330dhcx.ISM330DHCX(
                    busio.I2C(board.SCL, board.SDA)
                )
            except:
                # For Sparkfun
                self.sensor_ism330dhcx = adafruit_lsm6ds.ism330dhcx.ISM330DHCX(
                    busio.I2C(board.SCL, board.SDA), address=0x6B
                )
            self.sensor_ism330dhcx.accelerometer_range = (
                adafruit_lsm6ds.AccelRange.RANGE_2G
            )
            self.sensor_ism330dhcx.gyro_range = adafruit_lsm6ds.GyroRange.RANGE_125_DPS
            self.sensor_ism330dhcx.accelerometer_data_rate = (
                adafruit_lsm6ds.Rate.RATE_12_5_HZ
            )
            self.sensor_ism330dhcx.gyro_data_rate = adafruit_lsm6ds.Rate.RATE_12_5_HZ
            return True
        except:
            return False

    def detect_motion_lis3mdl(self):
        try:
            import board
            import busio
            import adafruit_lis3mdl

            self.sensor_lis3mdl = adafruit_lis3mdl.LIS3MDL(
                busio.I2C(board.SCL, board.SDA)
            )
            return True
        except:
            return False

    def detect_motion_mmc5983ma(self):
        try:
            from .i2c.MMC5983MA import MMC5983MA

            # device test
            if not MMC5983MA.test():
                return False
            self.sensor_mmc5983ma = MMC5983MA()
            return True
        except:
            return False

    def detect_motion_lsm303_orig(self):
        try:
            from .i2c.LSM303D import LSM303D

            # device test
            if not LSM303D.test():
                return False
            self.sensor_lsm303 = LSM303D()
            return True
        except:
            return False

    def detect_motion_lsm9ds1(self):
        try:
            import board
            import busio
            import adafruit_lsm9ds1

            # self.sensor_lsm9ds1 = adafruit_lsm9ds1.LSM9DS1_I2C(busio.I2C(board.SCL, board.SDA),mag_address=0x1C, xg_address=0x6A)
            self.sensor_lsm9ds1 = adafruit_lsm9ds1.LSM9DS1_I2C(
                busio.I2C(board.SCL, board.SDA)
            )
            return True
        except:
            return False

    def detect_motion_bmx160(self):
        try:
            import board
            import busio
            import BMX160

            self.sensor_bmx160 = BMX160.BMX160_I2C(busio.I2C(board.SCL, board.SDA))
            self.sensor_bmx160.accel_range = BMX160.BMX160_ACCEL_RANGE_2G
            self.sensor_bmx160.accel_odr = 50
            self.sensor_bmx160.gyro_range = BMX160.BMX160_GYRO_RANGE_250_DPS
            return True
        except:
            return False

    def detect_motion_bno055(self):
        try:
            import board
            import busio
            import adafruit_bno055

            self.sensor_bno055 = adafruit_bno055.BNO055_I2C(
                busio.I2C(board.SCL, board.SDA)
            )
            return True
        except:
            return False

    def detect_motion_bmi270(self):
        if self.detect_motion_bmi270_c():
            return True

        try:
            from .i2c.BMI270 import BMI270

            # device test
            if not BMI270.test():
                return False
            self.sensor_bmi270 = BMI270()
            return True
        except:
            return False

    def detect_motion_bmi270_c(self):
        return self._detect_i2c_helper("sensor_bmi270", "BMI270_C", BMI270_I2C_ADDRS)

    def detect_motion_icm20948(self):
        try:
            import board
            import busio
            import adafruit_icm20x

            # for Waveshare Environment Sensor HAT
            self.sensor_icm20948 = adafruit_icm20x.ICM20948(
                busio.I2C(board.SCL, board.SDA), address=0x68
            )
            return True
        except:
            return False

    def detect_motion_bmm150(self):
        if self.detect_motion_bmm150_c():
            return True

        try:
            from .i2c.BMM150 import BMM150

            # device test
            if BMM150.test():
                self.sensor_bmm150 = BMM150()
            else:
                return False
            return True
        except:
            return False

    def detect_motion_bmm150_c(self):
        return self._detect_i2c_helper("sensor_bmm150", "BMM150_C", BMM150_I2C_ADDRS)

    def detect_motion_bmm350(self):
        return self._detect_i2c_helper("sensor_bmm350", "BMM350_C", (BMM350_I2C_ADDR,))

    def detect_light_tcs3472(self):
        try:
            from envirophat import light

            light.light()
            self.sensor_tcs3472 = light
            return True
        except:
            return False

    def detect_light_vncl4040(self):
        try:
            from .i2c.VCNL4040 import VCNL4040

            if not VCNL4040.test():
                return False
            self.sensor_vcnl4040 = VCNL4040()
            self.sensor_vcnl4040.proximity_shutdown = True
            return True
        except:
            return False

    def detect_light_ltr308als(self):
        try:
            from .i2c.LTR308ALS import LTR308ALS

            if not LTR308ALS.test():
                return False
            self.sensor_ltr308als = LTR308ALS()
            return True
        except:
            return False

    def detect_light_tsl2591(self):
        try:
            import board
            import busio
            import adafruit_tsl2591

            self.sensor_tsl2591 = adafruit_tsl2591.TSL2591(
                busio.I2C(board.SCL, board.SDA)
            )
            self.sensor_tsl2591.gain = adafruit_tsl2591.GAIN_LOW
            # GAIN_LOW(1x gain), GAIN_MED(25x gain, default), GAIN_HIGH(428x gain), GAIN_MAX(9876x gain)
            # self.sensor_tsl2591.integration_time = adafruit_tsl2591.INTEGRATIONTIME_100MS
            # INTEGRATIONTIME_100MS(default), INTEGRATIONTIME_200MS, INTEGRATIONTIME_300MS,
            # INTEGRATIONTIME_400MS, INTEGRATIONTIME_500MS, INTEGRATIONTIME_600MS
            return True
        except:
            return False

    def detect_light_ltr390(self):
        try:
            import board
            import busio
            import adafruit_ltr390

            self.sensor_ltr390 = adafruit_ltr390.LTR390(busio.I2C(board.SCL, board.SDA))
            # self.sensor_ltr390.resolution = adafruit_ltr390.Resolution.RESOLUTION_16BIT
            # RESOLUTION_13BIT, RESOLUTION_16BIT(default), RESOLUTION_17BIT, RESOLUTION_18BIT, RESOLUTION_19BIT, RESOLUTION_20BIT
            # self.sensor_ltr390.gain = adafruit_ltr390.Gain.GAIN_1X
            # GAIN_1X, GAIN_3X, GAIN_6X, GAIN_9X, GAIN_18X
            # self.sensor_ltr390.measurement_delay = adafruit_ltr390.MeasurementDelay.DELAY_25MS
            # DELAY_25MS, DELAY_50MS, DELAY_100MS, DELAY_200MS, DELAY_500MS, DELAY_1000MS, DELAY_2000MS
            return True
        except:
            return False

    def detect_gas_sgp40(self):
        try:
            import board
            import busio
            import adafruit_sgp40

            self.sensor_sgp40 = adafruit_sgp40.SGP40(busio.I2C(board.SCL, board.SDA))
            return True
        except:
            return False

    def detect_button_button_shim(self):
        try:
            from .i2c.button_shim import ButtonShim

            self.sensor_button_shim = ButtonShim(self.config.button_config)
            return True
        except:
            return False

    def detect_button_mcp230xx(self):
        try:
            from .i2c.MCP230XX import MCP23008

            self.sensor_mcp23008 = MCP23008(self.config.button_config)
            #self.sensor_mcp23008 = MCP23008(self.config.button_config, int_pin=23)
            return True
        except:
            return False

    def detect_battery_pijuice(self):
        try:
            from pijuice import PiJuice

            # device test
            self.sensor_pijuice = PiJuice(1, 0x14)
            res = self.sensor_pijuice.status.GetStatus()
            if res["error"] == "COMMUNICATION_ERROR":
                return False
            return True
        except:
            return False

    def detect_battery_pisugar3(self):
        try:
            from .i2c.PiSugar3 import PiSugar3

            # device test
            if not PiSugar3.test():
                return False
            self.sensor_pisugar3 = PiSugar3()
            return True
        except:
            return False
