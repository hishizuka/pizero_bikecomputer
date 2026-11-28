"""Detect and configure optional I2C devices during startup."""

from functools import partial
from importlib import import_module
from pathlib import Path
import time

from modules.app_logger import app_logger
from modules.board_config import I2CDevice

from .cython.bhi3_shuttle_board_3 import _build_target as bhi3_build

CYTHON_DIR = Path(__file__).resolve().parent / "cython"
BOSCH_HELPER_SOURCE = CYTHON_DIR / "i2c_helper.pyx"


def i2c_addr_present(addr: int, bus: int = 1) -> bool:
    """Return True if the I2C address responds on the given bus.

    This is a best-effort check intended to prevent runtime Cython builds
    (pyximport) when the hardware is not present.
    """
    try:
        import smbus2
    except ImportError:
        return False

    try:
        with smbus2.SMBus(bus) as i2c:
            try:
                i2c.read_byte(addr)
            except OSError:
                # Fallback for devices that don't support "read byte" without a register.
                i2c.read_byte_data(addr, 0x00)
        return True
    except OSError:
        return False


def _load_cython_helper(module_name, source):
    # An older in-place extension bypasses pyximport's rebuild check.
    source_mtime = max(
        source.stat().st_mtime_ns,
        source.with_suffix(".pyxbld").stat().st_mtime_ns,
    )
    for extension in source.parent.glob(f"{source.stem}*.so"):
        if extension.stat().st_mtime_ns < source_mtime:
            extension.unlink(missing_ok=True)
    try:
        return import_module(module_name, __package__)
    except ImportError:
        import pyximport

        pyximport.install(inplace=True, language_level=3)
        return import_module(module_name, __package__)


def _detect_python_sensor(driver):
    constructor = getattr(import_module(f".{driver}", __package__), driver)
    return constructor() if constructor.test() else None


def _detect_bosch_sensor(helper_name, addresses, python_driver=None):
    if any(i2c_addr_present(addr) for addr in addresses):
        try:
            helper = _load_cython_helper(".cython.i2c_helper", BOSCH_HELPER_SOURCE)
            constructor = getattr(helper, helper_name, None)
            if constructor is not None:
                sensor = constructor(1)
                if sensor.status:
                    return sensor
        except (ImportError, OSError):
            pass
    if python_driver is not None:
        return _detect_python_sensor(python_driver)


def detect_bhi3(config):
    if not i2c_addr_present(bhi3_build.BHI3_I2C_ADDR):
        return None
    target = bhi3_build.prepare_target(app_logger)
    bhi3_build.remove_stale_helper_extensions()
    helper = _load_cython_helper(
        ".cython.bhi3_shuttle_board_3.bhi3_s_helper", bhi3_build.HELPER_SOURCE
    )
    interrupt = config.gpio.resolve(bhi3_build.BHI3_INT_GPIO)
    sensor = helper.BHI3_S(1, config.G_BHI3_FIFO_LATENCY_MS, interrupt)
    if not sensor.status:
        sensor.close()
        return None
    # Wait briefly so bootstrap can report failure before use.
    for _ in range(20):
        if sensor.last_error or sensor.ready:
            break
        time.sleep(0.05)
    if sensor.last_error:
        sensor.close()
        return None
    actual_target = "bhi385" if sensor.is_bhi385 else "bhi360"
    if target and target != actual_target:
        sensor.close()
        bhi3_build.remove_helper_extensions()
        return None
    if target:
        try:
            bhi3_build.write_target_marker(target)
        except OSError:
            pass
    return sensor


def _board_bus():
    import board
    import busio

    return busio.I2C(board.SCL, board.SDA)


def _configure_barometer(sensor, driver):
    sensor.mode = driver.MODE_NORMAL
    sensor.standby_period = driver.STANDBY_TC_250
    sensor.iir_filter = driver.IIR_FILTER_X2
    sensor.overscan_pressure = driver.OVERSCAN_X8
    sensor.overscan_temperature = driver.OVERSCAN_X1
    return sensor


def detect_bmp280():
    import adafruit_bmp280

    return _configure_barometer(
        adafruit_bmp280.Adafruit_BMP280_I2C(_board_bus()), adafruit_bmp280
    )


def detect_bme280():
    import board
    from adafruit_bme280 import advanced as adafruit_bme280

    return _configure_barometer(
        adafruit_bme280.Adafruit_BME280_I2C(board.I2C(), address=0x76), adafruit_bme280
    )


def detect_lps35hw():
    import board
    from adafruit_lps35hw import LPS35HW

    sensor = LPS35HW(board.I2C())
    sensor.low_pass_enabled = True
    return sensor


def detect_lsm6ds3trc():
    from .LSM6DS3TRC import LSM6DS3TRC

    return LSM6DS3TRC(bus=1, address=0x6A)


def _configure_lsm6ds(sensor):
    from adafruit_lsm6ds import AccelRange, GyroRange, Rate

    sensor.accelerometer_range = AccelRange.RANGE_2G
    sensor.gyro_range = GyroRange.RANGE_125_DPS
    sensor.accelerometer_data_rate = Rate.RATE_12_5_HZ
    sensor.gyro_data_rate = Rate.RATE_52_HZ
    return sensor


def detect_lsm6ds():
    from adafruit_lsm6ds.lsm6ds33 import LSM6DS33

    try:
        sensor = LSM6DS33(_board_bus())
    except (OSError, RuntimeError, ValueError):
        # BerryGPS-IMU v4 uses the same register layout with a different chip ID.
        class BerryGPSLSM6DS33(LSM6DS33):
            CHIP_ID = 0x6A

        sensor = BerryGPSLSM6DS33(_board_bus())
    return _configure_lsm6ds(sensor)


def detect_ism330dhcx():
    from adafruit_lsm6ds.ism330dhcx import ISM330DHCX

    try:
        sensor = ISM330DHCX(_board_bus())
    except (OSError, RuntimeError, ValueError):
        sensor = ISM330DHCX(_board_bus(), address=0x6B)
    return _configure_lsm6ds(sensor)


def detect_lis3mdl():
    from adafruit_lis3mdl import LIS3MDL

    return LIS3MDL(_board_bus())


def detect_lsm9ds1():
    from adafruit_lsm9ds1 import LSM9DS1_I2C

    return LSM9DS1_I2C(_board_bus())


def detect_bmx160():
    import BMX160

    sensor = BMX160.BMX160_I2C(_board_bus())
    sensor.accel_range = BMX160.BMX160_ACCEL_RANGE_2G
    sensor.accel_odr = 50
    sensor.gyro_range = BMX160.BMX160_GYRO_RANGE_250_DPS
    sensor.gyro_odr = 50
    return sensor


def detect_bno055():
    from adafruit_bno055 import BNO055_I2C

    return BNO055_I2C(_board_bus())


def detect_icm20948():
    from adafruit_icm20x import ICM20948

    return ICM20948(_board_bus(), address=0x68)


def detect_tcs3472():
    from envirophat import light

    light.light()
    return light


def detect_vcnl4040():
    sensor = _detect_python_sensor("VCNL4040")
    if sensor is not None:
        sensor.proximity_shutdown = True
    return sensor


def detect_tsl2591():
    from adafruit_tsl2591 import GAIN_LOW, TSL2591

    sensor = TSL2591(_board_bus())
    sensor.gain = GAIN_LOW
    return sensor


def detect_ltr390():
    from adafruit_ltr390 import LTR390

    return LTR390(_board_bus())


def detect_sgp40():
    from adafruit_sgp40 import SGP40

    return SGP40(_board_bus())


def detect_button_shim(button_config):
    from .button_shim import ButtonShim

    return ButtonShim(button_config)


def detect_mcp23008(button_config):
    from .MCP230XX import MCP23008

    return MCP23008(button_config)


def detect_pijuice():
    from pijuice import PiJuice

    sensor = PiJuice(1, 0x14)
    if sensor.status.GetStatus()["error"] != "COMMUNICATION_ERROR":
        return sensor


def detect_sensors(config, available):
    """Return the devices found by the board preset or the ordered auto probes."""
    probes = {
        "LPS3XHW": ("PRESSURE", detect_lps35hw),
        "LPS3XHW_ORIG": ("PRESSURE", partial(_detect_python_sensor, "LPS33HW")),
        "BMP280": ("PRESSURE", detect_bmp280),
        "BMP280_ORIG": ("PRESSURE", partial(_detect_python_sensor, "BMP280")),
        "BMP3XX": (
            "PRESSURE",
            partial(_detect_bosch_sensor, "BMP3_C", (0x77, 0x76), "BMP3XX"),
        ),
        "MS5637": ("PRESSURE", partial(_detect_python_sensor, "MS5637")),
        "BME280": ("PRESSURE", detect_bme280),
        "BMP581": (
            "PRESSURE",
            partial(_detect_bosch_sensor, "BMP5_C", (0x46, 0x47), "BMP581"),
        ),
        "LSM303_ORIG": ("MOTION", partial(_detect_python_sensor, "LSM303D")),
        "LIS3MDL": ("MOTION", detect_lis3mdl),
        "LSM6DS": ("MOTION", detect_lsm6ds),
        "ISM330DHCX": ("MOTION", detect_ism330dhcx),
        "MMC5983MA": ("MOTION", partial(_detect_python_sensor, "MMC5983MA")),
        "LSM9DS1": ("MOTION", detect_lsm9ds1),
        "BMX160": ("MOTION", detect_bmx160),
        "BNO055": ("MOTION", detect_bno055),
        "ICM20948": ("MOTION", detect_icm20948),
        "BMI270": (
            "MOTION",
            partial(_detect_bosch_sensor, "BMI270_C", (0x68, 0x69), "BMI270"),
        ),
        "BMM150": (
            "MOTION",
            partial(
                _detect_bosch_sensor, "BMM150_C", (0x10, 0x11, 0x12, 0x13), "BMM150"
            ),
        ),
        "BMM350": ("MOTION", partial(_detect_bosch_sensor, "BMM350_C", (0x14, 0x15))),
        "TCS3472": ("LIGHT", detect_tcs3472),
        "VCNL4040": ("LIGHT", detect_vcnl4040),
        "LTR308ALS": ("LIGHT", partial(_detect_python_sensor, "LTR308ALS")),
        "TSL2591": ("LIGHT", detect_tsl2591),
        "LTR390": ("UV", detect_ltr390),
        "SGP40": ("GAS", detect_sgp40),
        "BUTTON_SHIM": ("BUTTON", lambda: detect_button_shim(config.button_config)),
        "MCP23008": ("BUTTON", lambda: detect_mcp23008(config.button_config)),
        "PIJUICE": ("BATTERY", detect_pijuice),
        "PISUGAR3": ("BATTERY", partial(_detect_python_sensor, "PiSugar3")),
        "BHI3_S": ("MOTION", partial(detect_bhi3, config)),
        "LSM6DS3TRC": ("MOTION", detect_lsm6ds3trc),
    }
    devices = {}

    def probe(name):
        group, factory = probes[name]
        try:
            sensor = factory()
        except Exception as error:
            # Optional third-party drivers use different errors for absent hardware.
            app_logger.debug("I2C probe %s failed: %s", name, error)
            sensor = None
        available[group][name] = sensor is not None
        if sensor is None:
            return False
        devices[name] = sensor
        return True

    choices = config.board_preset.i2c_sensors
    if choices is None:
        fallback_for = {"BMP280_ORIG": "BMP280", "LPS3XHW_ORIG": "LPS3XHW"}
        for name in probes:
            if name != "LSM6DS3TRC" and fallback_for.get(name) not in devices:
                probe(name)
    else:
        for choice in choices:
            for device in choice.candidates:
                name = "BHI3_S" if device == I2CDevice.BHI3 else device.value.upper()
                if probe(name):
                    break
            else:
                if choice.required:
                    names = ", ".join(device.value for device in choice.candidates)
                    app_logger.warning("Required I2C sensor not detected: %s", names)

    if "BHI3_S" in devices:
        available["PRESSURE"]["BHI3_S"] = True
    return devices
