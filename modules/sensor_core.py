import asyncio
import math
import os
import time
from datetime import datetime

import numpy as np
import psutil

from modules.app_logger import app_logger
from modules.board_config import BridgeType
from modules.utils.geo import get_heading_str
from modules.utils.performance_metrics import (
    NP_WINDOW_SIZE_DEFAULT,
    calc_form_metrics as perf_calc_form_metrics,
    calc_w_prime_balance as perf_calc_w_prime_balance,
    reset_performance_metrics_state,
    update_normalized_power as perf_update_normalized_power,
)

app_logger.info("detected sensor modules:")

from modules.utils.timer import Timer, log_timers
from modules.utils.wind import (
    get_speed_impact,
    get_wind_cost,
    get_wind_elevation,
    get_wind_impact,
)
from .sensor.gps import get_sensor_gps_class
from .sensor.autopause import GPSAutoPause
from .sensor.ride_inputs import RideSensorInputs, timestamp_age
from .utils.sensor_samples import SpeedSample
from .utils.gps_position_quality import (
    DistanceSource,
    GPSPositionQuality,
    GPSPositionQualityReason,
    GPSPositionQualityState,
)
from .utils.heading_fusion import HeadingFusion, HeadingFusionResult
from .utils.heading_resync import HeadingResyncShadow
from .utils.heading_diagnostics import HeadingEventLogger
from .utils.magnetic_heading_correction import (
    MagneticHeadingCorrection,
    MagneticHeadingCorrectionResult,
)
from .utils.synchronized_yaw import SynchronizedYaw
from .utils.wheel_circumference import WheelCircumferenceEstimator
from .sensor.sensor_ant import SensorANT
from .sensor.sensor_ble import SensorBLE
from .sensor.sensor_gpio import SensorGPIO
from .sensor.sensor_i2c import SensorI2C


class SensorCore:
    NP_WINDOW_SIZE = NP_WINDOW_SIZE_DEFAULT
    WIND_ACCUMULATED_STATE_KEY = "wind_accumulated_values"
    HEADING_SPEED_MAX_AGE_S = SynchronizedYaw.G_SPEED_MAX_AGE_S

    config = None
    sensor_gps = None
    sensor_ant = None
    sensor_ble = None
    sensor_i2c = None
    sensor_gpio = None
    values = {}
    heading_value_defaults = {
        "heading_deg": np.nan,
        "heading_source": "INVALID",
        "heading_selection_reason": "INITIALIZING",
        "heading_magnetic_state": "UNVERIFIED",
        "heading_gyro_state": "UNAVAILABLE",
        "heading_magnetic_deg": np.nan,
        "heading_magnetic_raw_deg": np.nan,
        "heading_magnetic_model_used": "NONE",
        "heading_magnetic_model_samples": 0,
        "heading_magnetic_current_bin_samples": 0,
        "heading_magnetic_declination_deg": np.nan,
    }
    integrated_value_keys = [
        "heart_rate",
        "speed",
        "cadence",
        "power",
        "normalized_power",
        "distance",
        "accumulated_power",
        "w_prime_balance",
        "w_prime_balance_normalized",
        "w_prime_power_sum",
        "w_prime_power_count",
        "w_prime_t",
        "w_prime_sum",
        "tss",
        "grade",
        "grade_spd",
        "glide_ratio",
        "dem_altitude",
        "wind_speed",
        "wind_direction",
        "wind_direction_str",
        "headwind",
        "wind_power_delta",
        "wind_grade",
        "wind_cost_power",
        "wind_cost_grade",
        "wind_work",
        "wind_elevation",
        "wind_cost_work",
        "wind_cost_elevation",
        "wind_cost_available",
        "speed_impact",
        "wind_time",
        "temperature",
        "temperature_source",
        "baro_temperature",
        "imu_temperature",
        "imu_temperature_source",
        "gps_position_quality_state",
        "gps_position_quality_reason",
        "gps_position_distance_ratio",
        "gps_position_distance_error",
        "distance_source",
        "heading_gps_deg",
        *heading_value_defaults,
        "cpu_percent",
        "system_cpu_percent",
        "send_time",
    ]
    average_secs = [3, 30, 60]
    average_values = {"heart_rate": {}, "power": {}}
    process = None
    grade_range = 9
    grade_window_size = 5
    brakelight_spd = []
    brakelight_spd_range = 4
    brakelight_spd_cutoff = 4  # 4*3.6 = 14.4 [km/h]
    brakelight_cad = []
    brakelight_cad_range = 2  # 2 samples at 1Hz loop
    brakelight_power = []
    brakelight_power_range = 2  # 2 samples at 1Hz loop
    auto_backlight_brightness = []
    auto_backlight_brightness_range = 3
    graph_keys = [
        "hr_graph",
        "power_graph",
        "w_bal_graph",
        "altitude_gps_graph",
        "altitude_graph",
    ]
    diff_keys = [
        "alt_diff",
        "dst_diff",
        "alt_diff_spd",
        "dst_diff_spd",
    ]
    lp = 4

    cpu_status_bar_color_low = "#000000"
    cpu_status_bar_color_mid = "#ffd166"
    cpu_status_bar_color_high = "#ff4d4d"

    imu_db = None
    status_quit = False
    _PERF_SENSOR_LOG_INTERVAL_SEC = 30.0

    @property
    def has_buttons(self):
        return (
            self.sensor_gpio.has_buttons
            or (self.config.bridge is not None and self.config.bridge.has_buttons)
            or any(self.sensor_i2c.available_sensors["BUTTON"].values())
        )

    def __init__(self, config):
        self.status_quit = False
        self._bridge_recovery_task = None
        self._openmeteo_wind_task = None
        self._openmeteo_wind_result = (np.nan, np.nan, None)
        self.config = config
        self._gps_autopause = None
        self.gps_position_quality = GPSPositionQuality()
        self.wheel_circumference_estimator = WheelCircumferenceEstimator()
        self.heading_fusion = HeadingFusion()
        self.heading_resync = HeadingResyncShadow()
        self.magnetic_heading_correction = MagneticHeadingCorrection()
        self.heading_diagnostics = HeadingEventLogger()
        self._magnetic_saved_revision = -1
        self._magnetic_calibration_epoch = 0
        self.values["GPS"] = {}
        self.values["ANT+"] = {}
        self.values["BLE"] = {}
        self.values["I2C"] = {}
        self.values["integrated"] = {}
        integrated = self.values["integrated"]

        # reset
        for key in self.integrated_value_keys:
            integrated[key] = np.nan
        integrated["gps_position_quality_state"] = int(
            GPSPositionQualityState.UNVERIFIED
        )
        integrated["gps_position_quality_reason"] = int(
            GPSPositionQualityReason.WINDOW_WARMUP
        )
        integrated["distance_source"] = int(DistanceSource.NONE)
        integrated.update(self.heading_value_defaults)
        self.reset_internal()
        wind_accumulated_values = self.config.state.get_value(
            self.WIND_ACCUMULATED_STATE_KEY, (0.0, 0.0, 0.0)
        )
        wind_work, wind_time, wind_cost_work = wind_accumulated_values
        integrated["wind_work"] = wind_work
        integrated["wind_elevation"] = get_wind_elevation(
            wind_work, self.config.G_POWER_TOTAL_WEIGHT
        )
        integrated["wind_cost_work"] = wind_cost_work
        integrated["wind_cost_elevation"] = get_wind_elevation(
            wind_cost_work, self.config.G_POWER_TOTAL_WEIGHT
        )
        integrated["wind_time"] = wind_time

        for g in self.graph_keys:
            integrated[g] = [np.nan] * self.config.G_GUI_PERFORMANCE_GRAPH_DISPLAY_RANGE
        for d in self.diff_keys:
            integrated[d] = [np.nan] * self.grade_range
        self.brakelight_spd = [0] * self.brakelight_spd_range
        self.brakelight_cad = [np.nan] * self.brakelight_cad_range
        self.brakelight_power = [np.nan] * self.brakelight_power_range
        self.auto_backlight_brightness = [
            self.config.G_AUTO_BACKLIGHT_CUTOFF + 1
        ] * self.auto_backlight_brightness_range
        integrated["CPU_MEM"] = ""

        for s in self.average_secs:
            for v in self.average_values:
                self.average_values[v][s] = []
                integrated[f"ave_{v}_{s}s"] = np.nan
        self.process = psutil.Process()

        bridge = config.board_preset.bridge == BridgeType.UART
        sensor_gps_class = get_sensor_gps_class(
            dummy=config.G_DUMMY_OUTPUT, bridge=bridge
        )
        self.sensor_gps = sensor_gps_class(config, self.values["GPS"])

        timers = [
            Timer(auto_start=False, text="  ANT+ : {0:.3f} sec"),
            Timer(auto_start=False, text="  BLE  : {0:.3f} sec"),
            Timer(auto_start=False, text="  I2C  : {0:.3f} sec"),
        ]

        with timers[0]:
            self.sensor_ant = SensorANT(config, self.values["ANT+"])

        with timers[1]:
            self.sensor_ble = SensorBLE(config, self.values["BLE"])
        self.ride_inputs = RideSensorInputs(
            config, self.values, self.sensor_ant, self.sensor_ble
        )

        with timers[2]:
            if bridge:
                from .sensor.bridge.sensor_uart import SensorUARTBridge

                config.bridge.on_configured = self._schedule_bridge_recovery
                self.sensor_i2c = SensorUARTBridge(
                    config, self.values["I2C"], config.bridge
                )
            else:
                self.sensor_i2c = SensorI2C(config, self.values["I2C"])

        self.sensor_i2c.on_motion_update = self._update_heading_from_imu

        self.sensor_gpio = SensorGPIO(config, None)
        self.sensor_gpio.update()

        app_logger.info("[sensor] Initialize:")
        log_timers(timers)

        # Emit debug metrics at a fixed cadence to reduce log volume.
        self._perf_sensor_window = max(
            1,
            int(
                round(
                    self._PERF_SENSOR_LOG_INTERVAL_SEC
                    / max(self.config.G_SENSOR_INTERVAL, 0.001)
                )
            ),
        )
        self._init_perf_sensor_metrics()

    @staticmethod
    def _safe_stat(values, func, *args):
        if not values:
            return float("nan")
        return float(func(values, *args))

    @staticmethod
    def _counter_increment(totals, source, value):
        previous = totals[source]
        totals[source] = value
        return value - previous if previous < value else 0

    def _init_perf_sensor_metrics(self):
        self._perf_sensor_calls = 0
        self._perf_sensor_loop_ms = []
        self._perf_sensor_preprocess_ms_sum = 0.0
        self._perf_sensor_ant_update_ms_sum = 0.0
        self._perf_sensor_ble_update_ms_sum = 0.0
        self._perf_sensor_calc_ms_sum = 0.0
        self._perf_sensor_post_ms_sum = 0.0
        self._perf_sensor_adjust_ms_sum = 0.0
        self._perf_sensor_api_alt_ms_sum = 0.0
        self._perf_sensor_api_alt_calls = 0
        self._perf_sensor_api_wind_ms_sum = 0.0
        self._perf_sensor_api_wind_calls = 0

    def _maybe_log_perf_sensor_window(self):
        if self._perf_sensor_calls < self._perf_sensor_window:
            return

        loop_avg_ms = self._safe_stat(self._perf_sensor_loop_ms, np.mean)
        loop_p95_ms = self._safe_stat(self._perf_sensor_loop_ms, np.percentile, 95)
        loop_max_ms = self._safe_stat(self._perf_sensor_loop_ms, np.max)

        preprocess_avg_ms = (
            self._perf_sensor_preprocess_ms_sum / self._perf_sensor_calls
        )
        ant_update_avg_ms = (
            self._perf_sensor_ant_update_ms_sum / self._perf_sensor_calls
        )
        ble_update_avg_ms = (
            self._perf_sensor_ble_update_ms_sum / self._perf_sensor_calls
        )
        calc_avg_ms = self._perf_sensor_calc_ms_sum / self._perf_sensor_calls
        post_avg_ms = self._perf_sensor_post_ms_sum / self._perf_sensor_calls
        adjust_avg_ms = self._perf_sensor_adjust_ms_sum / self._perf_sensor_calls

        if self._perf_sensor_api_alt_calls > 0:
            api_alt_avg_ms = (
                self._perf_sensor_api_alt_ms_sum / self._perf_sensor_api_alt_calls
            )
        else:
            api_alt_avg_ms = float("nan")

        if self._perf_sensor_api_wind_calls > 0:
            api_wind_avg_ms = (
                self._perf_sensor_api_wind_ms_sum / self._perf_sensor_api_wind_calls
            )
        else:
            api_wind_avg_ms = float("nan")

        cpu_percent = self.values["integrated"]["cpu_percent"]
        system_cpu_percent = self.values["integrated"]["system_cpu_percent"]
        app_logger.debug(
            "[PERF_SENSOR] "
            f"win={self._perf_sensor_window} "
            f"calls={self._perf_sensor_calls} "
            f"loop_avg_ms={loop_avg_ms:.3f} "
            f"loop_p95_ms={loop_p95_ms:.3f} "
            f"loop_max_ms={loop_max_ms:.3f} "
            f"preprocess_avg_ms={preprocess_avg_ms:.3f} "
            f"ant_update_avg_ms={ant_update_avg_ms:.3f} "
            f"ble_update_avg_ms={ble_update_avg_ms:.3f} "
            f"calc_avg_ms={calc_avg_ms:.3f} "
            f"post_avg_ms={post_avg_ms:.3f} "
            f"adjust_avg_ms={adjust_avg_ms:.3f} "
            f"wait_s={self.wait_time:.3f} "
            f"interval_s={self.actual_loop_interval:.3f} "
            f"cpu_proc={cpu_percent} "
            f"cpu_sys={system_cpu_percent}"
        )
        app_logger.debug(
            "[PERF_SENSOR_DETAIL] "
            f"win={self._perf_sensor_window} "
            f"api_alt_calls={self._perf_sensor_api_alt_calls} "
            f"api_alt_avg_ms={api_alt_avg_ms:.3f} "
            f"api_wind_calls={self._perf_sensor_api_wind_calls} "
            f"api_wind_avg_ms={api_wind_avg_ms:.3f} "
            f"stopwatch={self.config.G_STOPWATCH_STATUS} "
            f"manual={self.config.G_MANUAL_STATUS}"
        )

        self._init_perf_sensor_metrics()

    def start_coroutine(self):
        asyncio.create_task(self.integrate())
        self.sensor_ant.start_coroutine()
        self.sensor_ble.start_coroutine()
        self.sensor_gps.start_coroutine()
        self.sensor_i2c.start_coroutine()

    def _schedule_bridge_recovery(self, reconfigured):
        if self._bridge_recovery_task is not None:
            self._bridge_recovery_task.cancel()
        self._bridge_recovery_task = asyncio.create_task(
            self._recover_bridge_usb(reconfigured)
        )

    async def _recover_bridge_usb(self, reconfigured):
        app_logger.info("bridge USB recovery started (reconfigured=%s)", reconfigured)
        if reconfigured:
            self.sensor_ant.invalidate_sensor_values()
            self.sensor_ant.transport_disconnected = True
            self.sensor_ble.disconnect_cycling_sensors()
            self.sensor_ble.disconnect_light()
            self.sensor_ble.disconnect_zwift_click_v2()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30.0
        while not self.status_quit and loop.time() < deadline:
            if os.path.exists("/dev/ttyANT"):
                await asyncio.sleep(3.0)
                if os.path.exists("/dev/ttyANT"):
                    self.sensor_ant.reconnect_if_requested()
                    self.sensor_ble.connect_cycling_sensors()
                    self.sensor_ble.connect_light()
                    self.sensor_ble.connect_zwift_click_v2()
                    app_logger.info(
                        "bridge USB recovery attempted (ant_available=%s)",
                        self.sensor_ant.is_transport_available(),
                    )
                    return
            await asyncio.sleep(1.0)
        if not self.status_quit:
            app_logger.warning("ANT+ USB interface unavailable after controller setup")

    async def quit(self):
        self.status_quit = True
        if self.config.board_preset.bridge == BridgeType.UART:
            self.config.bridge.on_configured = None
        if self._openmeteo_wind_task is not None:
            self._openmeteo_wind_task.cancel()
            await asyncio.gather(self._openmeteo_wind_task, return_exceptions=True)
        if self._bridge_recovery_task is not None:
            self._bridge_recovery_task.cancel()
            await asyncio.gather(self._bridge_recovery_task, return_exceptions=True)
        self.sensor_i2c.quit()
        await self.sensor_i2c.close_bhi3()
        await self.sensor_i2c.wait_mag_calibration_log()
        await self.sensor_ant.close()
        await self.sensor_ble.close()
        await self.sensor_gps.quit()
        await self.sensor_gpio.quit()

    def pause_recording(self):
        self.sensor_ant.pause_recording()
        self.sensor_ble.pause_recording()

    def is_light_available(self):
        if self.config.sensor_uses("LGT", self.config.SENSOR_PROTOCOL_BLE):
            return self.sensor_ble.is_sensor_available("LGT")
        return self.sensor_ant.is_sensor_available("LGT")

    def set_light_mode(self, mode, auto=False):
        if self.config.sensor_uses("LGT", self.config.SENSOR_PROTOCOL_BLE):
            self.sensor_ble.set_light_mode(mode, auto)
        else:
            self.sensor_ant.set_light_mode(mode, auto)

    def set_auto_light_enabled(self, enabled):
        if self.config.sensor_uses("LGT", self.config.SENSOR_PROTOCOL_BLE):
            self.sensor_ble.set_auto_light_enabled(enabled)
        else:
            self.sensor_ant.set_auto_light_enabled(enabled)

    # reset accumulated values
    def reset(self):
        self._gps_autopause = None
        self.sensor_gps.reset()
        self.sensor_ant.reset()
        self.sensor_ble.reset()
        self.sensor_i2c.reset()
        self.reset_internal()
        self.reset_magnetic_heading_correction("ride_reset")
        self.heading_resync.reset()

    def initialize_magnetic_heading_correction(self, *, resume, ride_start_time):
        model = self.magnetic_heading_correction
        saved = self.config.state.values.pop(model.G_STATE_KEY, None)
        if (
            resume
            and ride_start_time is not None
            and datetime.fromtimestamp(ride_start_time).date() == datetime.now().date()
            and saved is not None
            and model.restore(saved)
        ):
            self.config.state.values[model.G_STATE_KEY] = model.snapshot()
        self._magnetic_saved_revision = -1

    def reset_magnetic_heading_correction(self, reason, *, calibration=False):
        self.magnetic_heading_correction.reset(reason, calibration=calibration)
        self.heading_fusion.reset()
        self.heading_resync.reset_heading()
        self.config.state.values.pop(MagneticHeadingCorrection.G_STATE_KEY, None)
        self._magnetic_saved_revision = -1
        integrated = self.values["integrated"]
        integrated.update(self.heading_value_defaults)
        integrated["heading_selection_reason"] = "RESET"
        integrated["heading_gyro_state"] = "UNVERIFIED"

    def _update_heading(
        self,
        now,
        *,
        inputs,
        wheel: SpeedSample[datetime] | None = None,
    ):
        wheel_speed = wheel.value if wheel is not None else np.nan
        wheel_available = wheel is not None
        model = self.magnetic_heading_correction
        epoch = self.sensor_i2c.magnetic_heading_calibration_epoch
        if epoch != self._magnetic_calibration_epoch:
            self.reset_magnetic_heading_correction("calibration", calibration=True)
            self._magnetic_calibration_epoch = epoch
        declination = self.config.G_IMU_MAG_DECLINATION
        supports_gyro_intervals = self.sensor_i2c.supports_gyro_intervals
        motion = None
        if supports_gyro_intervals:
            now_s = time.monotonic()
            # The position-quality snapshot can lag the latest GNSS fix by a full loop.
            gps = self.values["GPS"]
            gps_observation = self.sensor_gps.speed_observation
            fix_at = self.sensor_gps.speed_fix_at
            gps_age = now_s - fix_at if fix_at is not None else None
            gps_speed = (
                gps_observation.value if gps_observation is not None
                else np.nan if fix_at is not None else None
            )
            stationary_inputs = (gps_age, gps["mode"], gps_speed, wheel_available, wheel_speed)
            stop_end_evidence = SynchronizedYaw.speed_stop_end_evidence(
                now_s, gps["mode"], gps_observation, wheel
            )
            heading_speed = wheel if wheel_available else inputs["gps_speed_observation"]
            speed_observation = None
            if heading_speed is not None:
                age = (now - heading_speed.observed_at).total_seconds()
                if 0 <= age <= self.HEADING_SPEED_MAX_AGE_S:
                    speed_observation = SpeedSample(heading_speed.value, now_s - age)
            motion = self.sensor_i2c.update_heading_motion(
                stationary=stop_end_evidence is None,
                speed_observation=speed_observation,
                stationary_inputs=stationary_inputs,
                stop_end_evidence=stop_end_evidence,
            )
        magnetic_raw, magnetic_at = np.nan, None
        if (
            motion is not None
            and math.isfinite(motion.gyro_yaw_deg)
            and motion.magnetic_segment is not None
            and motion.gyro_segment == motion.magnetic_segment
            and motion.magnetic_observed_at is not None
            and math.isfinite(motion.magnetic_phase_deg)
            and math.isfinite(motion.tilt_correction_deg)
            and 0 <= (now - motion.magnetic_observed_at).total_seconds()
            <= HeadingFusion.G_MAX_MAG_AGE_S
        ):
            magnetic_raw = (motion.magnetic_phase_deg + declination) % 360
            magnetic_at = motion.magnetic_observed_at
        integrated = self.values["integrated"]
        integrated["heading_gyro_state"] = (
            motion.state if motion is not None else "UNAVAILABLE"
        )
        active_ride = self.config.logger.values["start_time"] is not None
        riding = active_ride and self.config.G_STOPWATCH_STATUS == "START"
        physical_ready = (
            not self.sensor_i2c.do_mag_calibration
            and not self.sensor_i2c.do_stationary_calibration
        )
        i2c = self.values["I2C"]
        pitch = motion.pitch_rad if motion is not None else np.nan
        roll = motion.roll_rad if motion is not None else np.nan
        i2c.update(pitch=pitch, roll=roll, grade_pitch=100 * math.tan(pitch))

        def correct_phase(phase):
            return model.correct_heading_for_motion(phase, declination)

        # Publish against the current model before learning from this update.
        if self.sensor_i2c.magnetometer_present is False:
            gps_heading = inputs["heading_gps_deg"]
            if math.isfinite(gps_heading):
                heading = HeadingFusionResult(
                    gps_heading, "GPS", "NO_MAGNETOMETER", "UNAVAILABLE"
                )
            else:
                heading = HeadingFusionResult(
                    np.nan, "INVALID", "GPS_UNAVAILABLE", "UNAVAILABLE"
                )
        elif not supports_gyro_intervals:
            if physical_ready:
                magnetic_raw, magnetic_at = self.sensor_i2c.magnetic_heading_without_gyro(
                    now, HeadingFusion.G_MAX_MAG_AGE_S
                )
            heading = (
                HeadingFusionResult(
                    magnetic_raw, "MAGNETIC", "MAGNETIC_RAW_FALLBACK", "UNVERIFIED"
                )
                if math.isfinite(magnetic_raw)
                else HeadingFusionResult(np.nan, "INVALID", "NO_GYRO", "UNVERIFIED")
            )
        else:
            phase = motion.magnetic_phase_deg if magnetic_at is not None else np.nan
            fallback_phase = (
                motion.magnetic_gravity_phase_deg
                if math.isfinite(motion.gyro_yaw_deg) and not motion.magnetic_riding
                else phase
            )
            heading = self.heading_fusion.update(
                now=now,
                motion=motion,
                correct_phase=correct_phase,
                magnetic_heading=correct_phase(phase),
                magnetic_at=magnetic_at,
                magnetic_field=motion.magnetic_field_ut,
                model_ready=model.uses_f1(fallback_phase),
                physical_ready=physical_ready,
            )
        fixes = self.sensor_gps.take_heading_resync_fixes()
        if motion is not None and active_ride:
            heading = self._apply_heading_resync(
                now, now_s, fixes, motion, heading, physical_ready,
            )
        learning_enabled = False
        integrated["heading_magnetic_raw_deg"] = magnetic_raw
        integrated["heading_magnetic_declination_deg"] = declination
        if supports_gyro_intervals:
            reference_enabled = (
                riding
                and physical_ready
                and model.learning_allowed(
                    wheel_speed=wheel_speed,
                    wheel_available=wheel_available,
                    gps_speed=inputs["gps_speed"],
                )
            )
            learning_enabled = (
                reference_enabled and not self.heading_fusion.magnetic_rejected
            )
            result = model.update(
                heading_gps_deg=inputs["heading_gps_deg"],
                heading_gps_timestamp=inputs["heading_gps_timestamp"],
                gps_speed=inputs["gps_speed"],
                gps_mode=inputs["gps_mode"],
                heading_magnetic_deg=magnetic_raw,
                heading_magnetic_timestamp=magnetic_at,
                heading_magnetic_declination_deg=declination,
                gps_position_quality_state=integrated["gps_position_quality_state"],
                now=now,
                learning_enabled=learning_enabled,
                reference_enabled=reference_enabled,
                wheel_available=wheel_available,
                gyro_turn_rate=self.sensor_i2c.heading_turn_rate,
            )
        else:
            result = MagneticHeadingCorrectionResult(magnetic_raw, "NONE", 0, 0)
        integrated["heading_magnetic_deg"] = result.heading_magnetic_deg
        integrated["heading_magnetic_model_used"] = result.heading_magnetic_model_used
        integrated["heading_magnetic_model_samples"] = result.heading_magnetic_model_samples
        integrated["heading_magnetic_current_bin_samples"] = (
            result.heading_magnetic_current_bin_samples
        )
        integrated["heading_deg"] = heading.heading_deg
        integrated["heading_source"] = heading.heading_source
        integrated["heading_selection_reason"] = heading.heading_selection_reason
        integrated["heading_magnetic_state"] = heading.heading_magnetic_state
        if self.imu_db is not None:
            self.heading_diagnostics.record(
                now=now,
                inputs=inputs,
                integrated=integrated,
                motion=motion,
                wheel_speed=wheel_speed,
                wheel_available=wheel_available,
                learning=learning_enabled,
                recording=active_ride,
                generation=model.generation,
                supports_gyro_intervals=supports_gyro_intervals,
                physical_ready=physical_ready,
                transform_heading=correct_phase if supports_gyro_intervals else None,
                yaw_diagnostics=(
                    self.heading_fusion.yaw_diagnostics if supports_gyro_intervals
                    else ("NO_GYRO", None)
                ),
                magnetic_rejected=(
                    supports_gyro_intervals and self.heading_fusion.magnetic_rejected
                ),
                magnetic_residual=(
                    self.heading_fusion.magnetic_residual if supports_gyro_intervals else None
                ),
                magnetic_at=magnetic_at,
                attitude=(
                    i2c["fixed_pitch"], i2c["fixed_roll"], i2c["pitch"], i2c["roll"],
                    i2c["m_stat"], i2c["any_motion"], i2c["no_motion"],
                ),
            )
        if (
            supports_gyro_intervals and active_ride
            and model.revision != self._magnetic_saved_revision
        ):
            # Existing AppState writers persist this owned snapshot; no new loop I/O.
            self.config.state.values[model.G_STATE_KEY] = model.snapshot()
            self._magnetic_saved_revision = model.revision

    def _apply_heading_resync(self, now, now_s, fixes, motion, heading, physical_ready):
        if not physical_ready:
            self.heading_resync.reset_heading()
        decision, summary = self.heading_resync.update(
            now_s,
            fixes,
            gyro_yaw_deg=motion.gyro_yaw_deg if physical_ready else math.nan,
            gyro_segment=motion.gyro_segment,
            heading_deg=(
                heading.heading_deg
                if heading.heading_source == "FUSED"
                and self.heading_fusion.has_confirmed_reference
                else math.nan
            ),
        )
        before = heading
        applied_shift_deg = 0.0
        if decision is not None:
            if decision["decision"] == "would_resync":
                applied_shift_deg = decision["shift_deg"]
                heading = self.heading_fusion.apply_gnss_resync(now, heading, applied_shift_deg)
            if self.imu_db is not None:
                self.imu_db.event(
                    "heading_resync_shadow",
                    **decision,
                    evaluated_at_s=now_s,
                    fused_heading_deg=before.heading_deg,
                    heading_source=before.heading_source,
                    magnetic_state=self.heading_fusion.magnetic_state,
                    magnetic_rejected=self.heading_fusion.magnetic_rejected,
                    gyro_segment=motion.gyro_segment,
                    applied_shift_deg=applied_shift_deg,
                    heading_after_deg=heading.heading_deg,
                )
        if summary is not None and self.imu_db is not None:
            self.imu_db.event("heading_resync_shadow_summary", **summary)
        return heading

    def reset_internal(self):
        integrated = self.values["integrated"]
        self.gps_position_quality.reset()
        self.wheel_circumference_estimator.reset()
        self._heading_gps_inputs = dict(
            heading_gps_deg=np.nan,
            heading_gps_timestamp=None,
            heading_speed_observation=None,
            speed=np.nan,
            mode=0,
            hdop=np.nan,
            pdop=np.nan,
        )
        for key in (
            "distance",
            "accumulated_power",
            "wind_work",
            "wind_elevation",
            "wind_cost_work",
            "wind_cost_elevation",
            "wind_time",
        ):
            integrated[key] = 0
        for key in ("wind_cost_power", "wind_cost_grade", "speed_impact"):
            integrated[key] = np.nan
        integrated["wind_cost_available"] = False
        reset_performance_metrics_state(self)
        self.brakelight_spd = [0] * self.brakelight_spd_range
        self.brakelight_cad = [np.nan] * self.brakelight_cad_range
        self.brakelight_power = [np.nan] * self.brakelight_power_range

    def update_normalized_power(self, pwr):
        perf_update_normalized_power(self, pwr)

    def _update_power_metrics(self, power):
        """Update source-independent power metrics from ANT+ or BLE power."""
        self.update_normalized_power(power)
        self.calc_w_prime_balance(power)
        self.calc_form_metrics(power)
        if not np.isnan(power):
            self.get_ave_values("power", power)

    def _update_heading_from_imu(self):
        if self.status_quit:
            return
        # The IMU scheduler is the sole heading/interval consumer, even when idle.
        now = datetime.now()
        inputs = self._snapshot_heading_inputs(gps=self._heading_gps_inputs)
        wheel = self._heading_wheel_observation(now)
        self._update_auto_pause(wheel)
        self._update_heading(now, inputs=inputs, wheel=wheel)

    def _update_auto_pause(self, wheel: SpeedSample[datetime] | None, *, demo_speed=np.nan):
        config = self.config
        if (
            not config.G_AUTOSTOP_STATUS
            or config.G_MANUAL_STATUS != "START"
            or config.logger is None
        ):
            self._gps_autopause = None
            return

        cutoff = config.G_AUTOSTOP_CUTOFF
        running = config.G_STOPWATCH_STATUS == "START"
        if wheel is not None or not self.sensor_gps.is_real:
            self._gps_autopause = None
            next_running = running
            if wheel is not None:
                next_running = wheel.value >= cutoff
            elif math.isfinite(demo_speed):
                next_running = demo_speed >= cutoff
        else:
            if self._gps_autopause is None:
                self._gps_autopause = GPSAutoPause()
            now = time.monotonic()
            next_running = self._gps_autopause.update(
                running=running,
                observation=self.sensor_gps.speed_observation,
                now=now,
                cutoff=cutoff,
                max_age=2 * config.G_GPS_INTERVAL,
                evidence=self.sensor_i2c.autopause_motion(now),
            )
        if next_running != running:
            config.logger.start_and_stop()

    def _heading_wheel_observation(self, now):
        wheel = self.ride_inputs.wheel(now)
        return wheel.motion_observation() if wheel is not None else None

    def _snapshot_heading_inputs(self, gps=None):
        if gps is None:
            gps = self.values["GPS"]
        heading_gps_deg = gps["heading_gps_deg"]
        inputs = {
            "gps_speed_observation": gps["heading_speed_observation"],
            "heading_gps_deg": heading_gps_deg,
            "heading_gps_timestamp": gps["heading_gps_timestamp"],
            "gps_speed": gps["speed"],
            "gps_mode": gps["mode"],
            "gps_hdop": gps["hdop"],
            "gps_pdop": gps["pdop"],
        }
        self.values["integrated"]["heading_gps_deg"] = heading_gps_deg
        return inputs

    def _update_gps_position_quality(
        self,
        gps_step_m,
        wheel_step_m,
        distance_source,
    ):
        gps = self.values["GPS"]
        result = self.gps_position_quality.update(
            gps_basic_valid=gps["position_basic_valid"],
            gps_step_m=gps_step_m,
            wheel_step_m=wheel_step_m,
            distance_source=distance_source,
            dt_s=self.actual_loop_interval,
        )
        integrated = self.values["integrated"]
        integrated["gps_position_quality_state"] = int(result.state)
        integrated["gps_position_quality_reason"] = int(result.reason)
        integrated["gps_position_distance_ratio"] = result.distance_ratio
        integrated["gps_position_distance_error"] = result.distance_error
        integrated["distance_source"] = int(distance_source)
        # Publish GPS together with the position decision for that observation.
        self._heading_gps_inputs = gps.copy()

    def _collect_wheel_circumference(self, now, wheel_data):
        config = self.config
        estimator = self.wheel_circumference_estimator
        if estimator.status == "done":
            return
        if (
            not config.G_WHEEL_CIRCUMFERENCE_AUTO
            or config.G_DUMMY_OUTPUT
            or config.G_MANUAL_STATUS != "START"
            or config.G_STOPWATCH_STATUS != "START"
            or wheel_data is None
        ):
            estimator.pause()
            return

        sensor = config.G_SENSORS["SPD"]
        route = f"{sensor['PROTOCOL']}:{sensor['ID']}"
        now_s = time.monotonic()
        if sensor["PROTOCOL"] == config.SENSOR_PROTOCOL_ANT:
            route += f":0x{sensor['TYPE']:02x}"
            timestamp_key = (
                "last_event_timestamp_spd" if sensor["TYPE"] == 0x79 else "timestamp"
            )
            age = timestamp_age(now, wheel_data, timestamp_key)
        else:
            measured_at = wheel_data["measured_at"]
            age = None if measured_at is None else now_s - measured_at

        gps = self.values["GPS"]
        gps_observation = self.sensor_gps.speed_observation
        result = estimator.collect(
            route,
            wheel_data["speed"],
            age,
            gps["speed"],
            gps["mode"],
            self.values["integrated"]["gps_position_quality_state"],
            gps["heading_gps_deg"],
            gps["speed_acc"],
            current_mm=round(config.G_WHEEL_CIRCUMFERENCE * 1000),
            now_s=now_s,
            gps_age=(
                now_s - gps_observation.observed_at
                if gps_observation is not None else None
            ),
        )
        if result is not None:
            config.logger.apply_wheel_circumference_estimate(now, result)

    async def _collect_riding_roll(self, now, wheel_data):
        imu = self.sensor_i2c
        if not imu.collects_riding_roll:
            return
        config = self.config
        gps = self.values["GPS"]
        gps_observation = self.sensor_gps.speed_observation
        if (
            config.G_DUMMY_OUTPUT
            or config.G_MANUAL_STATUS != "START"
            or config.G_STOPWATCH_STATUS != "START"
            or gps["mode"] != 3
            or gps_observation is None
            or (wheel_data is None and config.is_sensor_configured("SPD"))
        ):
            imu.pause_riding_roll()
            return
        await imu.update_riding_roll(
            now,
            time.monotonic(),
            wheel_data["speed"] if wheel_data is not None else None,
            gps_observation.value,
            gps["heading_gps_deg"],
            gps_observation.observed_at,
        )

    @staticmethod
    def _shift_window_and_append(window, value):
        window[:-1] = window[1:]
        window[-1] = value

    def _update_zero_window_brake_hint(self, window, value):
        if np.isnan(value):
            return False

        self._shift_window_and_append(window, value)
        return all(v <= 0.0 for v in window)

    def _update_speed_brake_hint(self, speed):
        if np.isnan(speed):
            return False

        self._shift_window_and_append(self.brakelight_spd, speed)

        # 1: all past speeds are less than brakelight_spd_cutoff
        cond_1 = all((s < self.brakelight_spd_cutoff for s in self.brakelight_spd))
        # 2-1: current speed exceeds brakelight_spd_cutoff
        cond_2_1 = speed > self.brakelight_spd_cutoff
        # 2-2: current speed reduced by 5% from the speed [brakelight_spd_range] seconds ago
        #  30km/h: 1.2km/h(4%), 20km/h: 0.8km/h(4%)
        cond_2_2 = (
            self.brakelight_spd[0] - self.brakelight_spd[-1]
            > self.brakelight_spd[0] * 0.04
        )
        return cond_1 or (cond_2_1 and cond_2_2)

    def _update_cadence_brake_hint(self, cadence):
        return self._update_zero_window_brake_hint(self.brakelight_cad, cadence)

    def _get_openmeteo_wind_without_waiting(self, pos):
        if np.any(np.isnan(pos)):
            return np.nan, np.nan, None

        task = self._openmeteo_wind_task
        if task is not None and task.done():
            self._openmeteo_wind_task = None
            try:
                speed, direction = task.result()
                self._openmeteo_wind_result = (
                    speed, direction, get_heading_str(direction)
                )
            except asyncio.CancelledError:
                pass
            except Exception:
                app_logger.exception("Open-Meteo wind refresh failed")

        api = self.config.api
        if (
            self._openmeteo_wind_task is None
            and int(time.time()) - api.send_time["OPENMETEO_WIND"]
            >= self.config.G_OPENMETEO_API["INTERVAL_SEC"]
        ):
            self._openmeteo_wind_task = asyncio.create_task(
                api.get_openmeteo_current_wind_data(pos)
            )

        return self._openmeteo_wind_result

    def _update_power_brake_hint(self, power):
        return self._update_zero_window_brake_hint(self.brakelight_power, power)

    async def integrate(self):
        wheel_sources = (DistanceSource.ANT, DistanceSource.BLE)
        pre_dst = dict.fromkeys((*wheel_sources, DistanceSource.GPS), 0)
        pre_ttlwork = {"ANT+": 0, "BLE": 0}
        pre_alt = np.nan
        pre_alt_spd = dict.fromkeys(wheel_sources, np.nan)
        pre_grade = pre_grade_spd = pre_glide = self.config.G_SENSOR_NULLVALUE
        diff_sum = {"alt_diff": 0, "dst_diff": 0, "alt_diff_spd": 0, "dst_diff_spd": 0}

        gps = self.values["GPS"]
        i2c = self.values["I2C"]
        inputs = self.ride_inputs
        integrated = self.values["integrated"]
        # loop control
        self.wait_time = self.config.G_SENSOR_INTERVAL
        self.actual_loop_interval = self.config.G_SENSOR_INTERVAL

        while not self.status_quit:
            await asyncio.sleep(self.wait_time)
            loop_start_perf = time.perf_counter()
            self.config.logger.course.schedule_course_weather_update_if_due()
            api_alt_elapsed_ms = 0.0
            api_wind_elapsed_ms = 0.0
            start_time = datetime.now()
            # print(start_time, self.wait_time)

            time_profile = [
                start_time,
            ]
            grade = grade_spd = glide = self.config.G_SENSOR_NULLVALUE
            wind_force_delta = np.nan
            air_density = np.nan
            ttlwork_diff = 0
            dst_diff = dict.fromkeys(pre_dst, 0)
            alt_step = alt_step_spd = 0
            time_profile.append(datetime.now())
            # self.sensor_i2c.update()
            # self.sensor_gps.update()
            ant_update_start = time.perf_counter()
            preprocess_elapsed_ms = (ant_update_start - loop_start_perf) * 1000.0
            self.sensor_ant.update()  # for dummy
            ant_update_elapsed_ms = (time.perf_counter() - ant_update_start) * 1000.0
            ble_update_start = time.perf_counter()
            self.sensor_ble.update()
            ble_update_elapsed_ms = (time.perf_counter() - ble_update_start) * 1000.0
            calc_start_perf = time.perf_counter()
            now_time = datetime.now()
            time_profile.append(now_time)

            hr = inputs.heart_rate(now_time)
            cdc = inputs.cadence(now_time)
            power_input = inputs.power(now_time)
            pwr = power_input.value
            if power_input.work is not None:
                ttlwork_diff = self._counter_increment(
                    pre_ttlwork, power_input.protocol, power_input.work
                )

            wheel = inputs.wheel(now_time)
            acceleration_motion = self.sensor_i2c.acceleration_motion(time.monotonic())
            spd, _ = inputs.speed(now_time, wheel, gps, acceleration_motion)
            wheel_distance_source = (
                DistanceSource.NONE if wheel is None else wheel.distance_source
            )
            if wheel_distance_source:
                dst_diff[wheel_distance_source] = self._counter_increment(
                    pre_dst, wheel_distance_source, wheel.data["distance"]
                )
            if "timestamp" in gps:
                dst_diff[DistanceSource.GPS] = self._counter_increment(
                    pre_dst, DistanceSource.GPS, gps["distance"]
                )

            distance_source = wheel_distance_source
            if dst_diff[DistanceSource.GPS] > 0 and (
                not wheel_distance_source
                or (
                    wheel_distance_source == DistanceSource.ANT
                    and not wheel.packet_recent
                    and dst_diff[DistanceSource.ANT] == 0
                )
            ):
                distance_source = DistanceSource.GPS
            distance_step = dst_diff[distance_source] if distance_source else 0
            wheel_step_m = distance_step if distance_source in wheel_sources else np.nan
            self._update_gps_position_quality(
                dst_diff[DistanceSource.GPS], wheel_step_m, distance_source
            )
            wheel_data = (
                wheel.data if wheel is not None and wheel.use_measured_speed else None
            )
            self._collect_wheel_circumference(now_time, wheel_data)
            await self._collect_riding_roll(now_time, wheel_data)

            temperature, temperature_source, _ = inputs.temperature(now_time, i2c)

            if not np.isnan(i2c["pre_altitude"]):
                alt = i2c["altitude"]
                # Use the wheel altitude step for grade while a wheel source is present.
                altitude_source = wheel_distance_source or DistanceSource.GPS
                if dst_diff[altitude_source] > 0:
                    alt_step = alt - pre_alt
                pre_alt = alt
                if wheel_distance_source:
                    if dst_diff[wheel_distance_source] > 0:
                        alt_step_spd = alt - pre_alt_spd[wheel_distance_source]
                    pre_alt_spd[wheel_distance_source] = alt

            # dem_altitude
            if self.config.G_USE_DEM_TILE:
                api_alt_start = time.perf_counter()
                integrated["dem_altitude"] = await self.config.api.get_altitude(
                    [gps["lon"], gps["lat"]]
                )
                api_alt_elapsed_ms = (time.perf_counter() - api_alt_start) * 1000.0

            # wind
            if self.config.G_USE_WIND_DATA_SOURCE:
                api_wind_start = time.perf_counter()
                wind_pos = [gps["lon"], gps["lat"]]
                if self.config.G_WIND_DATA_SOURCE.startswith("jpn_scw"):
                    wind = await self.config.api.get_wind(wind_pos)
                else:
                    wind = self._get_openmeteo_wind_without_waiting(wind_pos)
                (
                    integrated["wind_speed"],
                    integrated["wind_direction"],
                    integrated["wind_direction_str"],
                ) = wind
                (
                    integrated["headwind"],
                    wind_force_delta,
                    integrated["wind_power_delta"],
                    integrated["wind_grade"],
                    air_density,
                ) = get_wind_impact(
                    spd,
                    integrated["wind_speed"],
                    integrated["wind_direction"],
                    gps["heading_gps_deg"],
                    temperature,
                    i2c["pressure"],
                    self.config.G_POWER_CDA,
                    self.config.G_POWER_TOTAL_WEIGHT,
                )
                api_wind_elapsed_ms = (time.perf_counter() - api_wind_start) * 1000.0

            # grade (distance base)
            if distance_step > 0:
                for key, step in (("alt_diff", alt_step), ("dst_diff", distance_step)):
                    self._shift_window_and_append(integrated[key], step)
                    diff_sum[key] = np.nansum(integrated[key][-self.grade_window_size :])
                # set grade
                gl = self.config.G_SENSOR_NULLVALUE
                gr = self.config.G_SENSOR_NULLVALUE
                x = diff_sum["dst_diff"]
                y = diff_sum["alt_diff"]
                if distance_source in wheel_sources:
                    x = math.sqrt(abs(x**2 - y**2))
                if x > 0:
                    # gr = int(round(100 * y / x))
                    gr = self.conv_grade(100 * y / x)
                if y != 0.0:
                    gl = int(round(-1 * x / y))
                grade = pre_grade = gr
                glide = pre_glide = gl
            # for sometimes ANT+ distance is 0 although status is running
            elif distance_step == 0 and self.config.G_STOPWATCH_STATUS == "START":
                grade = pre_grade
                glide = pre_glide

            # grade (speed base)
            if wheel_distance_source:
                for key, step in (
                    ("alt_diff_spd", alt_step_spd),
                    ("dst_diff_spd", spd * self.actual_loop_interval),
                ):
                    self._shift_window_and_append(integrated[key], step)
                    diff_sum[key] = np.mean(integrated[key][-self.grade_window_size :])
                # set grade
                x = diff_sum["dst_diff_spd"] ** 2 - diff_sum["alt_diff_spd"] ** 2
                y = diff_sum["alt_diff_spd"]
                gr = self.config.G_SENSOR_NULLVALUE
                if x > 0:
                    x = math.sqrt(x)
                    gr = self.conv_grade(100 * y / x)
                grade_spd = pre_grade_spd = gr
            # for sometimes speed sensor value is missing in running
            elif self.config.G_STOPWATCH_STATUS == "START":
                grade_spd = pre_grade_spd

            model_grade = grade_spd if not np.isnan(grade_spd) else grade
            if np.isnan(model_grade):
                model_grade = 0.0
            speed_impact = get_speed_impact(
                spd,
                wind_force_delta,
                air_density,
                self.config.G_POWER_CDA,
                self.config.G_POWER_TOTAL_WEIGHT,
                self.config.G_POWER_CRR,
                model_grade,
            )
            integrated["speed_impact"] = speed_impact.delta
            wind_cost = get_wind_cost(
                pwr if power_input.live else np.nan,
                spd,
                speed_impact.still_air_speed,
                self.config.G_POWER_TOTAL_WEIGHT,
            )
            integrated["wind_cost_power"] = wind_cost.power
            integrated["wind_cost_grade"] = wind_cost.grade
            integrated["wind_cost_available"] = power_input.protocol is not None

            if (
                self.config.G_STOPWATCH_STATUS == "START"
                and distance_step > 0
                and not np.isnan(wind_force_delta)
            ):
                distance = distance_step
                integrated["wind_work"] += wind_force_delta * distance
                integrated["wind_elevation"] = get_wind_elevation(
                    integrated["wind_work"], self.config.G_POWER_TOTAL_WEIGHT
                )
                if speed_impact.still_air_speed > 0:
                    integrated["wind_time"] += distance * (
                        1 / spd - 1 / speed_impact.still_air_speed
                    )
                if not np.isnan(wind_cost.power):
                    integrated["wind_cost_work"] += wind_cost.power * distance / spd
                    integrated["wind_cost_elevation"] = get_wind_elevation(
                        integrated["wind_cost_work"],
                        self.config.G_POWER_TOTAL_WEIGHT,
                    )
                self.config.state.set_value(
                    self.WIND_ACCUMULATED_STATE_KEY,
                    (
                        integrated["wind_work"],
                        integrated["wind_time"],
                        integrated["wind_cost_work"],
                    ),
                )

            integrated["heart_rate"] = hr
            integrated["speed"] = spd
            integrated["cadence"] = cdc
            integrated["power"] = pwr
            integrated["distance"] += distance_step
            integrated["accumulated_power"] += ttlwork_diff
            integrated["grade"] = grade
            integrated["grade_spd"] = grade_spd
            integrated["glide_ratio"] = glide
            integrated["temperature"] = temperature
            integrated["temperature_source"] = temperature_source
            for name in ("baro_temperature", "imu_temperature", "imu_temperature_source"):
                integrated[name] = i2c[name]

            # Update normalized power, W' balance, TSS and power averages.
            if power_input.protocol is not None:
                self._update_power_metrics(pwr)

            graph_values = {
                "hr_graph": hr,
                "power_graph": pwr,
                "w_bal_graph": integrated["w_prime_balance_normalized"],
                "altitude_gps_graph": gps["alt"],
                "altitude_graph": i2c["altitude"],
            }
            for key, value in graph_values.items():
                self._shift_window_and_append(integrated[key], value)

            # average power, heart_rate
            if not np.isnan(hr):
                self.get_ave_values("heart_rate", hr)

            time_profile.append(datetime.now())
            calc_elapsed_ms = (time.perf_counter() - calc_start_perf) * 1000.0
            post_start_perf = time.perf_counter()

            auto_pause_wheel = None
            if self.config.G_AUTOSTOP_STATUS:
                auto_pause_wheel = self._heading_wheel_observation(now_time)
            self._update_auto_pause(auto_pause_wheel, demo_speed=spd)

            # Ambient light is shared by independent display and ANT+ light controls.
            is_dark = False
            if not np.isnan(i2c["light"]):
                self._shift_window_and_append(
                    self.auto_backlight_brightness, i2c["light"]
                )
                brightness = int(np.mean(self.auto_backlight_brightness))
                is_dark = brightness <= self.config.G_AUTO_BACKLIGHT_CUTOFF

                if self.config.display.use_auto_backlight:
                    if is_dark:
                        self.config.display.set_minimum_brightness()
                    else:
                        self.config.display.set_brightness(0)

            # brake light with speed/cadence/power conditions
            speed = self.values["integrated"]["speed"]
            cadence = self.values["integrated"]["cadence"]
            power = self.values["integrated"]["power"]

            speed_brake_hint = self._update_speed_brake_hint(speed)
            cadence_brake_hint = self._update_cadence_brake_hint(cadence)
            power_brake_hint = self._update_power_brake_hint(power)

            if (
                self.config.G_AUTO_LIGHT
                and self.is_light_available()
                and self.config.G_MANUAL_STATUS == "START"
            ):
                auto_light = is_dark
                if speed_brake_hint or cadence_brake_hint or power_brake_hint:
                    auto_light = True
                if auto_light:
                    self.set_light_mode("FLASH_LOW", auto=True)
                else:
                    self.set_light_mode("OFF", auto=True)

            # cpu and memory
            self.values["integrated"]["system_cpu_percent"] = int(
                sum(psutil.cpu_percent(interval=None, percpu=True))
            )
            with self.process.oneshot():
                self.values["integrated"]["cpu_percent"] = int(
                    self.process.cpu_percent(interval=None)
                )
                if self.config.G_DEBUG:
                    self._update_status_bar_color_by_cpu_usage()
                self.values["integrated"]["CPU_MEM"] = (
                    "{0:.0f}%/{1:.0f}%, {2:.0f}MB".format(
                        self.values["integrated"]["cpu_percent"],
                        self.values["integrated"]["system_cpu_percent"],
                        self.process.memory_info().rss / 1024**2,
                    )
                )

            # adjust loop time
            time_profile.append(datetime.now())
            post_elapsed_ms = (time.perf_counter() - post_start_perf) * 1000.0
            adjust_start_perf = time.perf_counter()
            sec_diff = []
            time_progile_sec = 0
            for i in range(len(time_profile)):
                if i == 0:
                    continue
                sec_diff.append(
                    "{0:.6f}".format(
                        (time_profile[i] - time_profile[i - 1]).total_seconds()
                    )
                )
                time_progile_sec += (
                    time_profile[i] - time_profile[i - 1]
                ).total_seconds()
            if time_progile_sec > 1.5 * self.config.G_SENSOR_INTERVAL:
                app_logger.warning(
                    f"too long loop time, sec_diff: {sec_diff}"
                    f"(def/sensor updates/make variables(too long)/post-processing)"
                )

            loop_time = (datetime.now() - start_time).total_seconds()
            d1, d2 = divmod(loop_time, self.config.G_SENSOR_INTERVAL)
            if d1 > self.config.G_SENSOR_INTERVAL * 10:  # [s]
                app_logger.warning(
                    f"too long loop_time({self.__class__.__name__}):{loop_time:.2f}, interval:{self.config.G_SENSOR_INTERVAL:.1f}"
                )
                d1 = d2 = 0
            self.wait_time = self.config.G_SENSOR_INTERVAL - d2
            self.actual_loop_interval = (d1 + 1) * self.config.G_SENSOR_INTERVAL

            adjust_elapsed_ms = (time.perf_counter() - adjust_start_perf) * 1000.0
            loop_elapsed_ms = (time.perf_counter() - loop_start_perf) * 1000.0

            self._perf_sensor_calls += 1
            self._perf_sensor_loop_ms.append(loop_elapsed_ms)
            self._perf_sensor_preprocess_ms_sum += preprocess_elapsed_ms
            self._perf_sensor_ant_update_ms_sum += ant_update_elapsed_ms
            self._perf_sensor_ble_update_ms_sum += ble_update_elapsed_ms
            self._perf_sensor_calc_ms_sum += calc_elapsed_ms
            self._perf_sensor_post_ms_sum += post_elapsed_ms
            self._perf_sensor_adjust_ms_sum += adjust_elapsed_ms

            if self.config.G_USE_DEM_TILE:
                self._perf_sensor_api_alt_calls += 1
                self._perf_sensor_api_alt_ms_sum += api_alt_elapsed_ms
            if self.config.G_USE_WIND_DATA_SOURCE:
                self._perf_sensor_api_wind_calls += 1
                self._perf_sensor_api_wind_ms_sum += api_wind_elapsed_ms

            self._maybe_log_perf_sensor_window()

    @staticmethod
    def conv_grade(gr):
        g = gr
        if -1.5 < g < 1.5:
            g = 0
        return int(g)

    def _get_status_bar_color_by_cpu_usage(self, cpu_percent):
        if cpu_percent < 20:
            return self.cpu_status_bar_color_low
        if cpu_percent < 50:
            return self.cpu_status_bar_color_mid
        return self.cpu_status_bar_color_high

    def _update_status_bar_color_by_cpu_usage(self):
        gui = self.config.gui
        if gui is None:
            return

        status_bar = getattr(gui, "status_bar", None)
        if status_bar is None:
            return

        status_bar.set_background_color(
            self._get_status_bar_color_by_cpu_usage(
                self.values["integrated"]["cpu_percent"]
            )
        )

    def get_lp_filtered_value(self, value, pre):
        # value must be initialized with None
        if np.isnan(pre):
            o = value
        else:
            o = pre * (self.lp - 1) / self.lp + value / self.lp
        p = value
        return o, p

    def get_ave_values(self, k, v):
        for sec in self.average_secs:
            if len(self.average_values[k][sec]) < sec:
                self.average_values[k][sec].append(v)
            else:
                self._shift_window_and_append(self.average_values[k][sec], v)
            self.values["integrated"]["ave_{}_{}s".format(k, sec)] = int(
                np.mean(self.average_values[k][sec])
            )

    def calc_w_prime_balance(self, pwr):
        perf_calc_w_prime_balance(self, pwr)

    def calc_form_metrics(self, pwr):
        perf_calc_form_metrics(self, pwr)
