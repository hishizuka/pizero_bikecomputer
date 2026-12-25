import asyncio
from collections import deque
from datetime import datetime, timedelta
import math
import time

import numpy as np

from modules.app_logger import app_logger
from modules.board_config import BridgeType
from modules.utils.altitude import TOTAL_ASCENT_THRESHOLD, update_altitude_reference
from .sensor import Sensor
from modules.utils.sensor_clock import ShortWindowClockFreshness
from modules.utils.sensor_samples import AccelerationSample, TemperatureSample
from .sensor_imu import G as G
from .sensor_imu import GyroInterval, MotionUpdate, SensorIMU
from .i2c.detection import detect_sensors
from .i2c.polled_gyro import PolledGyro
from .rotation_vector import ROTATION_VECTOR_FRAMES, RotationVectorObservation

_BMI270_OFFSET_RAD_S = math.radians(0.061)

# I2C
_BAROMETER_SETTINGS = {
    "BMP581": {
        "odr_hz": 45,
        "pressure_oversampling": 32,
        "temperature_oversampling": 2,
        "pressure_iir": 63,
        "temperature_iir": 1,
    },
    "BMP3XX": {
        "odr_hz": 12.5,
        "pressure_oversampling": 32,
        "temperature_oversampling": 2,
        "pressure_iir": 15,
    },
}
_SENSOR_I2C = False
try:
    import smbus2  # noqa: F401
except ImportError:
    pass
else:
    _SENSOR_I2C = True
    app_logger.info("  I2C")


def _next_due(due, interval):
    return due + (math.floor((time.monotonic() - due) / interval) + 1) * interval


class SensorI2C(SensorIMU, Sensor):
    elements = (
        "temperature",
        "baro_temperature",
        "imu_temperature",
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
        self._baro_samples = deque(maxlen=256)
        self._baro_calibration_epoch = 0
        self._i2c_imu_name = None
        self._i2c_baro_name = None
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
        elif self.config.board_preset.bridge == BridgeType.ANDROID:
            self.sensor_label["MAG"] = "Android"
        elif not _SENSOR_I2C:
            return
        else:
            self._init_i2c_sensors()

        restored_sealevel_pa = self.config.state.get_value("sealevel_pa", None)
        if restored_sealevel_pa is not None:
            self.sealevel_pa = restored_sealevel_pa

        restored_sealevel_temp = self.config.state.get_value("sealevel_temp", None)
        if restored_sealevel_temp is not None:
            self.sealevel_temp = restored_sealevel_temp

        if restored_sealevel_pa is not None or restored_sealevel_temp is not None:
            self.sealevel_altitude_calibrated = True

        self.restore_motion()

    def _init_i2c_sensors(self):
        self.set_sensors(detect_sensors(self.config, self.available_sensors))
        self.print_sensors()

    def print_sensors(self):
        app_logger.info("detected I2C sensors:")
        for group, sensors in self.available_sensors.items():
            for name, present in sensors.items():
                if present:
                    if name == "BHI3_S":
                        name = (
                            "BHI385" if self.sensor["i2c_imu"].is_bhi385 else "BHI360"
                        )
                    app_logger.info(f"  {group}: {name}")

    def set_sensors(self, devices):
        previous_baro = self.sensor.get("i2c_baro_temp")
        barometers = (
            "BHI3_S",
            "BMP280",
            "BMP280_ORIG",
            "BME280",
            "LPS3XHW",
            "LPS3XHW_ORIG",
            "BMP3XX",
            "MS5637",
            "BMP581",
        )
        for role, candidates in (
            ("i2c_baro_temp", barometers),
            ("lux", ("VCNL4040", "LTR308ALS", "TCS3472", "TSL2591")),
            ("uv", ("LTR390",)),
            ("gas", ("SGP40",)),
            ("battery", ("PIJUICE", "PISUGAR3")),
            ("button_shim", ("BUTTON_SHIM",)),
            ("mcp23008", ("MCP23008",)),
        ):
            for name in candidates:
                if name in devices:
                    self.sensor[role] = devices[name]
                    break
            else:
                self.sensor.pop(role, None)

        self._i2c_baro_name = next(
            (name for name in barometers if name in devices),
            None,
        )
        if previous_baro is not None and previous_baro is not self.sensor.get(
            "i2c_baro_temp"
        ):
            self.advance_baro_calibration_epoch()
        imu_name = next(
            (
                name
                for name in (
                    "BHI3_S",
                    "BNO055",
                    "BMX160",
                    "LSM9DS1",
                    "ICM20948",
                    "ISM330DHCX",
                    "LSM303_ORIG",
                    "BMI270",
                    "LSM6DS3TRC",
                    "LSM6DS",
                )
                if name in devices
            ),
            None,
        )
        self._i2c_imu_name = imu_name
        imu = devices.get(imu_name)
        self.sensor.pop("i2c_imu", None)
        self.sensor.pop("gyro_sampler", None)
        if imu is not None:
            self.sensor["i2c_imu"] = imu

        if imu_name == "BMX160":
            self.sensor["gyro_sampler"] = PolledGyro(
                imu, acceleration_attr="accel", gyro_scale=math.pi / 180
            )
        elif imu_name in ("LSM6DS", "ISM330DHCX", "LSM9DS1", "ICM20948"):
            self.sensor["gyro_sampler"] = PolledGyro(imu)

        has_gyro_intervals = self.supports_gyro_intervals
        self.sensor_label["GYRO"] = imu_name if has_gyro_intervals else ""
        self.host_gyro_bias = (
            (0.0, 0.0, 0.0)
            if "gyro_sampler" in self.sensor or (
                imu_name in ("BHI3_S", "BMI270", "LSM6DS3TRC") and has_gyro_intervals
            )
            else None
        )

        self.sensor.pop("i2c_mag", None)
        self.sensor_label["MAG"] = ""
        if imu_name == "BHI3_S":
            self.sensor_label.update(GYRO="BHI3_S_RAW", MAG="BHI3_S_RAW")
        else:
            for name in ("BMM150", "BMM350", "MMC5983MA", "LIS3MDL"):
                if name in devices:
                    self.sensor["i2c_mag"] = devices[name]
                    self.sensor_label["MAG"] = name
                    break
            else:
                mag_labels = {
                    "BNO055": "BNO055",
                    "BMX160": "BMX160",
                    "LSM9DS1": "LSM9DS1_uT",
                    "ICM20948": "ICM20948",
                    "LSM303_ORIG": "LSM303D_uT",
                }
                if imu_name in mag_labels:
                    self.sensor["i2c_mag"] = imu
                    self.sensor_label["MAG"] = mag_labels[imu_name]

        self.motion_sensor.update(
            ACC=imu is not None,
            GYRO=has_gyro_intervals,
            MAG="i2c_mag" in self.sensor,
            QUATERNION=imu_name == "BNO055",
        )

    def _on_imu_freshness_reset(self, reason, epoch, received_at):
        if self.imu_db is not None and self.imu_db.active:
            self.imu_db.event(
                "clock_freshness_reset",
                source="i2c",
                clock_id=self._i2c_imu_name or "native_imu",
                reason=reason,
                epoch=epoch,
                received_at=received_at,
            )

    def reset(self):
        self.advance_baro_calibration_epoch()
        self.finish_mag_calibration("interrupted")
        self._imu_freshness_clock = ShortWindowClockFreshness(
            clock_id=self._i2c_imu_name or "native_imu",
            on_reset=self._on_imu_freshness_reset,
        )
        self._imu_temperature = self._baro_temperature = None
        self._bhi3_temperature = None
        self.values.update(temperature_source=None, imu_temperature_source=None)
        for key in self.elements:
            self.values[key] = np.nan
        self.values["battery_charge_state"] = "unknown"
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
        self.timestamp_mono_array = [None] * self.timestamp_size
        self.vspeed_array = [np.nan] * self.vspeed_window_size

    def start_coroutine(self):
        asyncio.create_task(self.start())

    @property
    def _gyro_interval_reader(self):
        imu = self.sensor.get("gyro_sampler", self.sensor.get("i2c_imu"))
        return getattr(imu, "read_gyro_interval", None)

    @property
    def supports_gyro_intervals(self):
        return self._gyro_interval_reader is not None

    @property
    def magnetometer_present(self) -> bool | None:
        """Report hardware presence, or None when the bridge has not reported it."""
        if self._i2c_imu_name == "BHI3_S":
            return self.sensor["i2c_imu"].motion_samples[1][1] != 0
        return "i2c_mag" in self.sensor

    @property
    def motion_interval(self):
        if not self.do_mag_calibration and self._gyro_interval_reader is not None:
            return self.config.G_SENSOR_REPORT_INTERVAL_MS / 1000
        return super().motion_interval

    @property
    def motion_observation_interval(self):
        interval = super().motion_observation_interval
        if self._i2c_imu_name == "BHI3_S":
            interval = max(interval, self.config.G_BHI3_FIFO_LATENCY_MS / 1000)
        return interval

    @property
    def can_calibrate_mag(self):
        if self._i2c_imu_name == "BHI3_S":
            return self.magnetometer_present
        return super().can_calibrate_mag

    def mag_calibration_metadata(self):
        metadata = super().mag_calibration_metadata()
        imu = self._i2c_imu_name
        mag = self.sensor_label["MAG"]
        baro = self._i2c_baro_name
        bhi3 = imu == "BHI3_S"
        fifo = imu in ("BMI270", "LSM6DS3TRC") and self.supports_gyro_intervals
        sensors = {}
        if imu is not None:
            frame = "bhi3_virtual" if bhi3 else f"{imu.lower()}_chip"
            for sensor in ("acc", "gyro"):
                if sensor == "gyro" and not (
                    bhi3
                    or self.supports_gyro_intervals
                    or self.motion_sensor["QUATERNION"]
                ):
                    continue
                sensors[sensor] = {"name": imu, "frame": frame}
                if fifo:
                    sensors[sensor]["odr_hz"] = 50 if imu == "BMI270" else 52
        sensors["mag"] = {
            "name": mag,
            "frame": (
                "bhi3_virtual" if bhi3 else f"{mag.removesuffix('_uT').lower()}_chip"
            ),
        }
        if mag == "MMC5983MA":
            sensors["mag"]["driver_z_inverted"] = True
        if baro is not None:
            sensors["baro"] = {"name": baro, **_BAROMETER_SETTINGS.get(baro, {})}
        if (sampler := self.sensor.get("gyro_sampler")) is not None:
            sensors["gyro"]["poll_interval_ms"] = sampler.SAMPLE_INTERVAL * 1000
        metadata.update(
            connection="bhi3" if bhi3 else "i2c",
            sensors=sensors,
            motion_poll_interval_ms=self.MAG_CALIBRATION_MOTION_INTERVAL_S * 1000,
            sensor_clocks={
                sensor: (
                    "bhi3_unix"
                    if bhi3
                    else (
                        f"{imu.lower()}_fifo_unwrapped"
                        if fifo and sensor in ("acc", "gyro")
                        else "host_monotonic"
                    )
                )
                for sensor in sensors
            },
        )
        return metadata

    def mag_calibration_started(self):
        if (sampler := self.sensor.get("gyro_sampler")) is not None:
            sampler.calibration_log = self.mag_calibration_log

    def mag_calibration_stopped(self):
        if (sampler := self.sensor.get("gyro_sampler")) is not None:
            sampler.calibration_log = None

    def _read_calibration_inputs(self, capture, read_interval):
        imu = self.sensor.get("i2c_imu")
        if read_interval is None:
            if self.motion_sensor["ACC"]:
                vector = self._read_acc_sample(imu)
                now_ns = time.monotonic_ns()
                capture.record("acc", "sample", now_ns, now_ns / 1e9, vector)
            if self.motion_sensor["GYRO"] or self.motion_sensor["QUATERNION"]:
                vector = imu.gyro
                now_ns = time.monotonic_ns()
                capture.record("gyro", "sample", now_ns, now_ns / 1e9, vector)
        elif self._i2c_imu_name in ("BMI270", "LSM6DS3TRC"):
            samples = []
            read_interval(samples)
            received_s = time.monotonic()
            for end_us, acceleration, rate in samples:
                capture.record("acc", "sample", end_us * 1000, received_s, acceleration)
                capture.record("gyro", "sample", end_us * 1000, received_s, rate)
        else:
            read_interval()

    def _read_mag_calibration(self, capture, read_interval):
        try:
            self._read_calibration_inputs(capture, read_interval)
        except (OSError, TypeError, ValueError) as error:
            app_logger.debug("Calibration motion read: %s", error)
        if self.mag_calibration_log is not capture:
            return None
        if self._i2c_baro_name not in (None, "BHI3_S"):
            self._read_calibration_barometer(capture)
        return self._read_mag_sample(capture)

    async def _update_mag_calibration(self, capture, read_interval):
        if self._i2c_imu_name == "BHI3_S":
            self.read_bhi3_s()
            if self.mag_calibration_log is not capture:
                return
        try:
            magnetic = await asyncio.to_thread(
                self._read_mag_calibration, capture, read_interval
            )
        except OSError as error:
            app_logger.warning("Calibration magnetometer disconnected: %s", error)
            if self.mag_calibration_log is capture:
                self.finish_mag_calibration("disconnected")
            return
        if self.mag_calibration_log is capture and magnetic is not None:
            self._process_mag(magnetic)

    async def update_motion(self):
        read_interval = self._gyro_interval_reader
        if (capture := self.mag_calibration_log) is not None:
            await self._update_mag_calibration(capture, read_interval)
        elif read_interval is None:
            await super().update_motion()
        elif (update := await self._read_motion_update(read_interval)) is not None:
            self._update_interval_motion((update,))
            await self._wait_calibration_save()

    async def _read_motion_update(self, read_interval):
        if self.available_sensors["MOTION"].get("BHI3_S"):
            acceleration, magnetic = self._read_bhi3_samples(
                now_s=time.monotonic(), now_wall=datetime.now()
            )
        else:
            acceleration = magnetic = None

        def read_interval_with_time():
            interval = read_interval()
            return interval, time.monotonic(), datetime.now()

        try:
            interval, received_at, read_at = await asyncio.to_thread(read_interval_with_time)
        except OSError as error:
            app_logger.debug("Native gyro: %s", error)
            self.values["gyro_raw"][:] = np.nan
            self.values["gyro_mod"][:] = np.nan
            self._reset_motion_history()
            self._gyro_intervals.clear()
            self._heading_yaw.reset(reason=str(error))
            self._native_gyro_seq = 0
            self._imu_freshness_clock.reset(reason="io_error")
            interval = None

        if self.quit_status or self.do_mag_calibration:
            return None
        if self.motion_sensor["MAG"]:
            magnetic = await asyncio.to_thread(self._read_mag_sample)
            if self.quit_status or self.do_mag_calibration:
                return None
        calibrating_gyro = self.calibrating_gyro
        if interval is None:
            if calibrating_gyro and self._i2c_imu_name != "BHI3_S":
                self._reset_motion_history()
            return MotionUpdate(acceleration, magnetic)

        raw_acc, rate, dt_us, end_us, continuous = interval
        self._motion_dt = dt_us / 1_000_000
        if self._i2c_imu_name == "BHI3_S":
            gyro_freshness_ref_s = self._imu_freshness_clock.observe(
                epoch=0,
                source_s=end_us / 1e6,
                received_at=received_at,
                stream="bhi3_gyro",
            )
            aligned = AccelerationSample.from_reading(
                raw_acc,
                read_at,
                observed_at_s=received_at,
                freshness_ref_s=gyro_freshness_ref_s,
            )
        else:
            observed_at = read_at
            observed_at_s = received_at
            if "gyro_sampler" not in self.sensor:
                # The native FIFO's final combined sample carries the gyro endpoint.
                gyro_freshness_ref_s = self._imu_freshness_clock.observe(
                    epoch=0,
                    source_s=end_us / 1e6,
                    received_at=received_at,
                    stream=self._i2c_imu_name or "native_fifo",
                )
                if gyro_freshness_ref_s is not None:
                    lag = max(0.0, received_at - gyro_freshness_ref_s)
                    observed_at -= timedelta(seconds=lag)
                    observed_at_s = gyro_freshness_ref_s
                acc_freshness_ref_s = gyro_freshness_ref_s
            else:
                # PolledGyro timestamps end_us directly in host monotonic time.
                gyro_freshness_ref_s = min(received_at, end_us / 1e6)
                acc_freshness_ref_s = received_at
            aligned = acceleration = self._acceleration_sample(
                raw_acc,
                observed_at,
                observed_at_s=observed_at_s,
                freshness_ref_s=acc_freshness_ref_s,
            )
        if not continuous or (calibrating_gyro and acceleration is None):
            self._reset_motion_history()
        gyro = GyroInterval(
            self.magnetic_heading_calibration_epoch, self._native_gyro_seq, end_us // 1000,
            dt_us, rate, continuous and self._native_gyro_seq > 0,
            aligned.value if aligned is not None else None, received_at,
            freshness_ref_s=gyro_freshness_ref_s,
        )
        self._native_gyro_seq = (self._native_gyro_seq + 1) % 2**32
        return MotionUpdate(acceleration, magnetic, gyro, gyro_read_at=read_at)

    async def start(self):
        gyro_sampler = self.sensor.get("gyro_sampler")
        if gyro_sampler is None:
            await self._run_updates()
            return

        # Keep sampling while the event loop waits for environmental sensor conversions.
        worker = asyncio.create_task(asyncio.to_thread(gyro_sampler.run))
        try:
            await self._run_updates()
        finally:
            gyro_sampler.stop()
            await worker

    async def _run_updates(self):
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
                motion_due = _next_due(motion_due, self.motion_interval)
            if now >= environment_due:
                await self.update_environment()
                self.update_motion_graph()
                environment_due = _next_due(environment_due, self.config.G_I2C_INTERVAL)

    def quit(self):
        self.quit_status = True
        self.finish_mag_calibration("shutdown")
        gyro_sampler = self.sensor.get("gyro_sampler")
        if gyro_sampler is not None:
            gyro_sampler.stop()
        if expander := self.sensor.get("mcp23008"):
            expander.quit()
        if self.available_sensors["MOTION"].get("LSM6DS3TRC"):
            try:
                self.sensor["i2c_imu"].close()
            except OSError as error:
                app_logger.warning("Failed to stop LSM6DS3TR-C: %s", error)

    async def update(self):
        await self.update_motion()
        await self.update_environment()
        self.update_motion_graph()

    async def update_environment(self):
        self.values["timestamp"] = datetime.now()
        self.values["baro_temperature"] = np.nan
        baro_read = self.read_baro_temp()
        observed_at_s = time.monotonic()
        if self._i2c_baro_name != "BHI3_S":
            self._record_barometer_temperature()
        await self._record_i2c_imu_diagnostics()
        if baro_read:
            self.timestamp_array[:-1] = self.timestamp_array[1:]
            self.timestamp_array[-1] = self.values["timestamp"]
            self.calc_altitude(observed_at_s=observed_at_s)

        self.read_light()
        self.read_gas()

        self.read_battery()


    def _record_barometer_temperature(self, sensor=None):
        sensor = sensor or self._i2c_baro_name
        if sensor is not None:
            self._publish_temperature(
                "baro", sensor,
                TemperatureSample.from_reading(self.values["baro_temperature"], time.monotonic()),
            )

    async def _record_i2c_imu_diagnostics(self):
        name = self._i2c_imu_name
        if name not in ("BMI270", "BHI3_S", "LSM303_ORIG", "LSM6DS3TRC"):
            return
        imu = self.sensor["i2c_imu"]
        try:
            if name == "BMI270":
                temperature, raw = await asyncio.to_thread(imu.read_gyro_diagnostics)
                now = time.monotonic()
                sample = TemperatureSample.from_reading(temperature, now)
                self._publish_temperature("imu", name, sample)
                self._record_gyro_offset(
                    "bmi270_chip", now, tuple(value * _BMI270_OFFSET_RAD_S for value in raw),
                    raw=raw, temperature=sample.value if sample is not None else None,
                    only_changed=True,
                )
            elif name == "BHI3_S":
                await self._record_bhi3_diagnostics(imu)
            else:
                temperature = await asyncio.to_thread(lambda: imu.temperature)
                self._publish_temperature(
                    "imu", "LSM303D" if name == "LSM303_ORIG" else name,
                    TemperatureSample.from_reading(temperature, time.monotonic()),
                )
        except OSError as error:
            self._publish_temperature("imu", name, None)
            app_logger.debug("IMU diagnostics read failed: %s", error)

    async def _record_bhi3_diagnostics(self, imu):
        name = "BHI385" if imu.is_bhi385 else "BHI360"
        diagnostics = await asyncio.to_thread(imu.take_diagnostics)
        game_rotation = await asyncio.to_thread(imu.take_game_rotation)
        recovery_events = await asyncio.to_thread(imu.take_recovery_events)
        db = self.imu_db
        if db is None or not db.active:
            return
        for observed_at, kind, details in recovery_events:
            db.put("event", observed_at, kind, details)
        wall_to_monotonic_ns = time.monotonic_ns() - time.time_ns()
        for stamp, kind, sensor_id, accuracy, offsets in diagnostics:
            observed_at = (stamp + wall_to_monotonic_ns) / 1e9
            if kind == "bhi3_bsx":
                self._record_gyro_offset(kind, observed_at, offsets, accuracy=accuracy)
            else:
                db.put("event", observed_at, kind, {"sensor_id": sensor_id, "accuracy": accuracy})
        if game_rotation is not None:
            # Game rotation provides no absolute heading accuracy.
            stamp, quaternion, _ = game_rotation
            kind = "game_rotation_vector"
            observation = RotationVectorObservation(
                state="available",
                reference_frame=ROTATION_VECTOR_FRAMES[kind],
                measured_at_ns=stamp + wall_to_monotonic_ns,
                source_id=name,
                clock_id="host_monotonic",
            ).with_quaternion(quaternion)
            db.put_rotation(kind, observation)

    def _stationary_gyro_temperature_source(self):
        if self._i2c_imu_name == "BHI3_S":
            return "BHI3_TEMP128"
        return super()._stationary_gyro_temperature_source()

    def _stationary_gyro_temperature(self):
        if self._i2c_imu_name == "BHI3_S":
            return self._bhi3_temperature
        return super()._stationary_gyro_temperature()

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
        for key in ("battery_percentage", "voltage_battery", "current_battery"):
            self.values[key] = np.nan
        self.values["battery_charge_state"] = "unknown"
        battery = self.sensor.get("battery")
        if battery is None:
            return
        try:
            if self.available_sensors["BATTERY"].get("PIJUICE"):
                status_api = battery.status
                # PiJuice uses positive discharge; shared current uses positive charge.
                readings = (
                    ("voltage_battery", status_api.GetBatteryVoltage(), 1000),
                    ("current_battery", status_api.GetBatteryCurrent(), -1000),
                    ("voltage_out", status_api.GetIoVoltage(), 1000),
                    ("current_out", status_api.GetIoCurrent(), 1000),
                    ("battery_percentage", status_api.GetChargeLevel(), 1),
                )
                for key, reading, divisor in readings:
                    if reading["error"] == "NO_ERROR":
                        self.values[key] = reading["data"] / divisor
                status = status_api.GetStatus()
                if status["error"] == "NO_ERROR":
                    data = status["data"]
                    if data["battery"] == "NOT_PRESENT":
                        self.values["battery_percentage"] = np.nan
                    elif data["battery"] in (
                        "CHARGING_FROM_IN",
                        "CHARGING_FROM_5V_IO",
                    ):
                        self.values["battery_charge_state"] = "charging"
                    elif data["battery"] == "NORMAL":
                        powered = any(
                            data[key] == "PRESENT"
                            for key in ("powerInput", "powerInput5vIo")
                        )
                        self.values["battery_charge_state"] = (
                            "full"
                            if powered and self.values["battery_percentage"] == 100
                            else "not_charging" if powered else "discharging"
                        )
            else:
                battery.read()
                self.values["battery_percentage"] = battery.battery_level
                self.values["voltage_battery"] = battery.battery_voltage
                self.values["battery_charge_state"] = battery.charge_state
        except (OSError, RuntimeError, KeyError, TypeError, ValueError) as error:
            app_logger.debug("Battery read failed: %s", error)

    def _read_barometer_values(self, capture):
        sp = self.available_sensors["PRESSURE"]
        baro = self.sensor["i2c_baro_temp"]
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
        if capture is not None:
            now_ns = time.monotonic_ns()
            capture.record(
                "baro", "sample", now_ns, now_ns / 1e9, (pressure, temperature, None)
            )
        return pressure, temperature

    def _record_pressure_sample(
        self,
        source,
        pressure_hpa,
        received_at,
        *,
        observed_at=None,
        measured_at_ns=None,
        clock_id=None,
        stream_epoch=None,
        seq=None,
    ):
        db = self.imu_db
        if (
            db is None
            or not db.active
            or pressure_hpa is None
            or not math.isfinite(pressure_hpa)
            or pressure_hpa <= 0
        ):
            return
        db.put(
            "pressure",
            received_at if observed_at is None else observed_at,
            received_at,
            source,
            pressure_hpa,
            self.sealevel_pa,
            self.sealevel_temp,
            measured_at_ns,
            clock_id,
            stream_epoch,
            seq,
        )

    def _read_calibration_barometer(self, capture):
        try:
            self._read_barometer_values(capture)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            app_logger.debug("Calibration barometer read: %s", error)

    def read_baro_temp(self):
        if not any(self.available_sensors["PRESSURE"].values()):
            return False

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
            temperature, stamp = baro.temperature_sample
            sample = TemperatureSample.from_reading(
                temperature if stamp else None, time.monotonic()
            )
            self._bhi3_temperature = sample
            self.values["temperature"] = round(sample.value, 1) if sample is not None else np.nan
            self.values["temperature_source"] = "BHI3_TEMP128" if sample is not None else None
            self._publish_temperature(
                "bhi3_temp128", "BHI385" if baro.is_bhi385 else "BHI360", sample
            )
            self.values["pressure"] = self.values["pressure_mod"] = baro.pressure
            self.values["pressure_raw"] = baro.pressure_raw
            self.values["humidity"] = baro.humidity
            get_discomfort_index()
            return True

        try:
            capture = (
                self.mag_calibration_log if self._i2c_baro_name is not None else None
            )
            pressure, temperature = self._read_barometer_values(capture)
            self.values["baro_temperature"] = temperature
            self.values["temperature"] = round(temperature, 1)
            self.values["temperature_source"] = "BARO"
            self.values["pressure_raw"] = pressure
            if sp.get("BME280"):
                self.values["humidity"] = baro.relative_humidity
                get_discomfort_index()
        except:
            return False

        self.values["pressure_mod"] = self.values["pressure_raw"]

        if not (sp.get("BMP3XX") or sp.get("BMP581")):
            # spike detection
            self.median_filter("pressure_mod")
            # outlier(spike) detection
            # sigma is not 3 but 10 for detecting pressure diff 0.3hPa around 1000hPa
            self.hampel_filter("pressure_mod", sigma=10, diff_min=0.02)

        # finalize
        self.values["pressure"] = self.values["pressure_mod"]
        return True

    def _pressure_to_altitude(self, pressure_hpa) -> float:
        return self.sealevel_temp / 0.0065 * (
            1 - pow(pressure_hpa / self.sealevel_pa, 1.0 / 5.257)
        )

    def advance_baro_calibration_epoch(self):
        self._baro_calibration_epoch += 1
        self._baro_samples.clear()

    def _record_baro_altitude_sample(self, observed_at_s, altitude_m):
        if not (math.isfinite(observed_at_s) and math.isfinite(altitude_m)):
            return
        if self._baro_samples:
            last_t = self._baro_samples[-1][0]
            if observed_at_s < last_t:
                self.advance_baro_calibration_epoch()
            elif observed_at_s == last_t:
                self._baro_samples.pop()
        self._baro_samples.append((observed_at_s, altitude_m, self._baro_calibration_epoch))

    def latest_baro_sample(self) -> tuple[float, float, int] | None:
        return self._baro_samples[-1] if self._baro_samples else None

    def baro_altitude_at(
        self, t_s, *, epoch=None, max_age_s=5.0
    ) -> tuple[float, int] | None:
        if not self._baro_samples or not math.isfinite(t_s):
            return None
        if epoch is None:
            epoch = self._baro_samples[-1][2]
        following = None
        for sample_t, alt, sample_epoch in reversed(self._baro_samples):
            if sample_epoch != epoch:
                continue
            if sample_t > t_s:
                following = sample_t, alt
                continue
            age = t_s - sample_t
            if age > max_age_s:
                break
            if following is not None:
                span = following[0] - sample_t
                if span <= max_age_s:
                    alt += (following[1] - alt) * age / span
            return alt, epoch
        return None

    def calc_altitude(self, *, observed_at_s=None, record_sample=True):
        pressure = self.values["pressure"]
        if not (math.isfinite(pressure) and pressure > 0):
            return
        if observed_at_s is None:
            observed_at_s = time.monotonic()
        altitude_raw = self._pressure_to_altitude(pressure)

        if any(
            self.available_sensors["PRESSURE"].get(sensor)
            for sensor in ("BHI3_S", "BMP3XX", "BMP581")
        ):
            alt_unrounded = altitude_raw
        else:
            # average filter
            self.average_val["altitude"][0:-1] = self.average_val["altitude"][1:]
            self.average_val["altitude"][-1] = altitude_raw
            alt_unrounded = float(np.nanmean(self.average_val["altitude"]))
        self.values["altitude"] = round(alt_unrounded, 1)
        if record_sample:
            self._record_baro_altitude_sample(observed_at_s, alt_unrounded)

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
            self.vspeed_array[-1] = self.values["pre_altitude"]
            self.timestamp_mono_array[:-1] = self.timestamp_mono_array[1:]
            self.timestamp_mono_array[-1] = observed_at_s
            if self.timestamp_mono_array[0] is not None:
                time_delta = self.timestamp_mono_array[-1] - self.timestamp_mono_array[0]
            elif (
                self.timestamp_array[0] is not None
                and self.timestamp_array[-1] is not None
            ):
                time_delta = (
                    self.timestamp_array[-1] - self.timestamp_array[0]
                ).total_seconds()
            else:
                time_delta = 0.0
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
        self.advance_baro_calibration_epoch()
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
            self.sensor["button_shim"].set_pixel(0x00, 0xFF, 0x00)
            await asyncio.sleep(0.5)
            self.sensor["button_shim"].set_pixel(0x00, 0x00, 0x00)
            await asyncio.sleep(0.5)
            t -= 1
