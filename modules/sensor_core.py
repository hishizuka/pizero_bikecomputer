import asyncio
from collections import deque
from dataclasses import dataclass
import math
import os
import time
from datetime import datetime
from typing import TYPE_CHECKING, cast

import numpy as np
import psutil

from modules.app_logger import app_logger
from modules.board_config import BridgeType
from modules.utils import is_finite_number
from modules.utils.geo import get_dist_on_earth, get_heading_str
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
from .sensor.gps.base import AbstractSensorGPS
from .sensor.autopause import GPSAutoPause
from .sensor.ride_inputs import RideSensorInputs, timestamp_age
from .utils.grade_estimator import AlignedGradeEstimator
from .utils.sensor_clock import ShortWindowClockFreshness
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
from .utils.wheel_revolutions import WheelRevolutionTracker
from .sensor.sensor_ant import SensorANT
from .sensor.sensor_ble import SensorBLE
from .sensor.sensor_gpio import SensorGPIO
from .sensor.sensor_i2c import SensorI2C

if TYPE_CHECKING:
    from .sensor.bridge.bridge_uart import UARTBridge


@dataclass(frozen=True, slots=True)
class _GNSSQualityEndpoint:
    connection: tuple[str | None, int]
    gps_time_s: float | None
    received_at: float
    lon: float
    lat: float
    wheel: tuple[int, int] | None


class SensorCore:
    G_F1_RESUME_MAX_GAP_S = 6 * 3600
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
    _pending_f1_restore = None
    status_quit = False
    _PERF_SENSOR_LOG_INTERVAL_SEC = 30.0
    _WALL_CLOCK_JUMP_THRESHOLD_S = 0.05
    _DEM_CACHE_MAX_DIST_M = 25.0
    _DEM_RETRY_INTERVAL_S = 1.0
    _SCW_CACHE_MAX_DIST_M = 5000.0
    _SCW_CACHE_MAX_AGE_S = 600.0
    _SCW_REFRESH_MOVE_M = 100.0
    _SCW_RETRY_INTERVAL_S = 2.0
    _GNSS_FIX_TRACE_MAX_PENDING = AbstractSensorGPS.G_HEADING_FIX_QUEUE_SIZE + 8
    _GNSS_FIX_TRACE_MAX_AGE_S = 5.0
    _GNSS_FIX_TRACE_EMITTED_HISTORY = 64
    _f1_reference_eligible_since_s: float | None = None
    _f1_previously_eligible: bool | None = None

    @property
    def has_buttons(self):
        return (
            self.sensor_gpio.has_buttons
            or (self.config.bridge is not None and self.config.bridge.has_buttons)
            or any(self.sensor_i2c.available_sensors["BUTTON"].values())
        )

    def __init__(self, config):
        self.status_quit = False
        self._integrate_task = None
        self._bridge_recovery_task = None
        self._openmeteo_wind_task = None
        self._openmeteo_wind_result = (np.nan, np.nan, None)
        self._dem_altitude_task = None
        self._dem_altitude_result = None
        self._dem_altitude_last_request = None
        self._scw_wind_task = None
        self._scw_wind_result = None
        self._scw_wind_last_request = None
        self._wall_mono_offset_s = None
        self._wall_clock_jumps_before_start = deque(maxlen=16)
        self._gnss_fix_traces = {}
        self._gnss_fix_traces_emitted = deque(maxlen=self._GNSS_FIX_TRACE_EMITTED_HISTORY)
        self._gnss_fix_traces_emitted_set = set()
        self.config = config
        self._gps_autopause = None
        self.gps_position_quality = GPSPositionQuality()
        self.wheel_revolutions = WheelRevolutionTracker(self._selected_wheel_source)
        self.grade_estimator = AlignedGradeEstimator(min_steps=self.grade_window_size)
        self._gnss_timing_freshness = ShortWindowClockFreshness(
            window_s=10.0, on_reset=self._on_gnss_timing_reset
        )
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
        android = config.board_preset.bridge == BridgeType.ANDROID
        if android and not config.G_DUMMY_OUTPUT:
            self.sensor_gps = config.bridge.create_gps_sensor(
                config, self.values["GPS"]
            )
        else:
            sensor_gps_class = get_sensor_gps_class(
                dummy=config.G_DUMMY_OUTPUT, bridge=bridge
            )
            self.sensor_gps = sensor_gps_class(config, self.values["GPS"])
        self.sensor_gps.on_gnss_fix_received = self._on_gnss_fix_received
        if self.sensor_gps.is_real:
            self.sensor_gps.on_gnss_fix_quality_eval = self._evaluate_gnss_fix_quality

        timers = [
            Timer(auto_start=False, text="  ANT+ : {0:.3f} sec"),
            Timer(auto_start=False, text="  BLE  : {0:.3f} sec"),
            Timer(auto_start=False, text="  I2C  : {0:.3f} sec"),
        ]

        with timers[0]:
            if config.bridge is not None:
                self.sensor_ant = config.bridge.create_ant_sensor(
                    config, self.values["ANT+"]
                )
            else:
                self.sensor_ant = SensorANT(config, self.values["ANT+"])

        with timers[1]:
            from .sensor.ble.transport import BleakTransport, create_transport

            transport = (
                create_transport(config)
                if config.ble_sensor_enabled()
                else BleakTransport()
            )
            self.sensor_ble = SensorBLE(config, self.values["BLE"], transport=transport)
        for sensor in (self.sensor_ant, self.sensor_ble):
            sensor.on_wheel_revolution = self.wheel_revolutions.record
            sensor.on_wheel_disconnected = self.wheel_revolutions.on_source_disconnected
        self.ride_inputs = RideSensorInputs(
            config, self.values, self.sensor_ant, self.sensor_ble
        )

        with timers[2]:
            if android:
                self.sensor_i2c = config.bridge.create_internal_sensor(
                    config, self.values["I2C"]
                )
            elif bridge:
                from .sensor.bridge.sensor_uart import SensorUARTBridge

                uart_bridge = cast("UARTBridge", config.bridge)
                uart_bridge.on_configured = self._schedule_bridge_recovery
                self.sensor_i2c = SensorUARTBridge(
                    config, self.values["I2C"], uart_bridge
                )
            else:
                self.sensor_i2c = SensorI2C(config, self.values["I2C"])

        self.sensor_i2c.on_motion_update = self._update_heading_from_imu

        self.ride_sensor = (
            config.bridge.create_ride_sensor(config, self.values)
            if android and not config.G_DUMMY_OUTPUT else None
        )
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
        self._integrate_task = asyncio.create_task(self.integrate())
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
            cast("UARTBridge", self.config.bridge).on_configured = None
        for attr in (
            "_integrate_task",
            "_openmeteo_wind_task",
            "_dem_altitude_task",
            "_scw_wind_task",
            "_bridge_recovery_task",
        ):
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                setattr(self, attr, None)
        self.sensor_i2c.quit()
        await self.sensor_i2c.close_bhi3()
        await self.sensor_i2c.wait_mag_calibration_log()
        self.sensor_i2c.flush_imu_log()
        await self.sensor_i2c.wait_gyro_bias_save()
        if self.ride_sensor is not None:
            await self.ride_sensor.quit()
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
        self.sensor_i2c._pending_stationary_bias = None
        self.sensor_i2c.reset()
        self.reset_internal()
        self.reset_magnetic_heading_correction("ride_reset")
        self.heading_resync.reset()

    def initialize_magnetic_heading_correction(
        self, *, resume, last_confirmed_ride_utc, trusted_now_utc
    ):
        model = self.magnetic_heading_correction
        saved = self.config.state.values.get(model.G_STATE_KEY)
        self._pending_f1_restore = None
        self._magnetic_saved_revision = -1
        can_resume = resume and saved is not None
        if can_resume and trusted_now_utc is not None:
            self._restore_f1(saved, last_confirmed_ride_utc, trusted_now_utc)
        elif can_resume and model.validate_snapshot(saved):
            self._pending_f1_restore = (
                saved, last_confirmed_ride_utc,
                self.sensor_i2c.magnetic_heading_calibration_epoch,
            )
        else:
            self.config.state.values.pop(model.G_STATE_KEY, None)

    def _restore_f1(self, saved, last_confirmed_ride_utc, now_utc):
        model = self.magnetic_heading_correction
        state = self.config.state
        if (
            last_confirmed_ride_utc is not None
            and 0 <= now_utc - last_confirmed_ride_utc <= self.G_F1_RESUME_MAX_GAP_S
            and model.restore(saved)
        ):
            state.values[model.G_STATE_KEY] = model.snapshot()
        elif state.values.pop(model.G_STATE_KEY, None) is not None:
            self.sensor_i2c._schedule_motion_state_write(state)

    def on_trusted_utc_confirmed(self, now_utc_ts, now_mono_s):
        if self._pending_f1_restore is not None:
            saved, last_confirmed_ride_utc, expected_epoch = self._pending_f1_restore
            self._pending_f1_restore = None
            model = self.magnetic_heading_correction
            if (
                self.sensor_i2c.magnetic_heading_calibration_epoch == expected_epoch
                and self.config.state.values.get(model.G_STATE_KEY) is saved
            ):
                self._restore_f1(saved, last_confirmed_ride_utc, now_utc_ts)
        self.sensor_i2c._try_apply_pending_stationary_bias(now_utc_ts)

    def reset_magnetic_heading_correction(self, reason, *, calibration=False):
        self._pending_f1_restore = None
        self.magnetic_heading_correction.reset(reason, calibration=calibration)
        self.heading_fusion.reset()
        self.heading_resync.reset_heading()
        self.config.state.values.pop(MagneticHeadingCorrection.G_STATE_KEY, None)
        self._magnetic_saved_revision = -1
        integrated = self.values["integrated"]
        integrated.update(self.heading_value_defaults)
        integrated["heading_selection_reason"] = "RESET"
        integrated["heading_gyro_state"] = "UNVERIFIED"

    def _check_wall_clock_jump(self, utc_s=None, mono_s=None):
        if utc_s is None:
            utc_s = time.time()
        if mono_s is None:
            mono_s = time.monotonic()
        offset = utc_s - mono_s
        previous = getattr(self, "_wall_mono_offset_s", None)
        self._wall_mono_offset_s = offset
        db = self.imu_db
        pending = getattr(self, "_wall_clock_jumps_before_start", None)
        if db is not None and db.active and pending:
            while pending:
                stamp, details = pending.popleft()
                db.put("event", stamp, "wall_clock_jump", details)
        if previous is None:
            return
        delta = offset - previous
        if abs(delta) < self._WALL_CLOCK_JUMP_THRESHOLD_S:
            return
        app_logger.warning(
            "[CLOCK] wall_clock_jump: delta=%+.3fs utc=%.3f mono=%.3f",
            delta,
            utc_s,
            mono_s,
        )
        details = {
            "delta_s": delta,
            "utc_s": utc_s,
            "monotonic_s": mono_s,
            "previous_offset_s": previous,
            "current_offset_s": offset,
        }
        if db is not None and db.active:
            db.event("wall_clock_jump", **details)
        elif pending is not None:
            pending.append((mono_s, details))

    def _gnss_trace_store(self):
        traces = getattr(self, "_gnss_fix_traces", None)
        if traces is None:
            traces = {}
            self._gnss_fix_traces = traces
        if not hasattr(self, "_gnss_fix_traces_emitted"):
            self._gnss_fix_traces_emitted = deque(
                maxlen=self._GNSS_FIX_TRACE_EMITTED_HISTORY
            )
            self._gnss_fix_traces_emitted_set = set()
        return traces

    def _mark_gnss_fix_emitted(self, fix_id):
        emitted = self._gnss_fix_traces_emitted
        emitted_set = self._gnss_fix_traces_emitted_set
        if fix_id in emitted_set:
            return
        if len(emitted) == emitted.maxlen:
            evicted = emitted.popleft()
            emitted_set.discard(evicted)
        emitted.append(fix_id)
        emitted_set.add(fix_id)

    def _emit_gnss_fix_trace(self, fix_id):
        traces = self._gnss_trace_store()
        trace = traces.pop(fix_id, None)
        if trace is None:
            return
        self._mark_gnss_fix_emitted(fix_id)
        db = self.imu_db
        if db is not None and db.active:
            db.event("gnss_fix_trace", **trace)

    def _prune_gnss_fix_traces(self, now_s=None):
        traces = self._gnss_trace_store()
        if not traces:
            return
        if now_s is not None:
            stale = [
                fix_id
                for fix_id, trace in traces.items()
                if trace["received_at_s"] is not None
                and now_s - trace["received_at_s"] >= self._GNSS_FIX_TRACE_MAX_AGE_S
            ]
            for fix_id in stale:
                self._emit_gnss_fix_trace(fix_id)
        while len(traces) > self._GNSS_FIX_TRACE_MAX_PENDING:
            oldest = next(iter(traces))
            self._emit_gnss_fix_trace(oldest)

    def _on_gnss_fix_received(self, fix_id, received_at_s, source, receiver_fix_id):
        trace = self._ensure_gnss_fix_trace(
            fix_id,
            received_at_s=received_at_s,
            source=source,
            receiver_fix_id=receiver_fix_id,
        )
        if trace is not None:
            self._prune_gnss_fix_traces()

    def _ensure_gnss_fix_trace(
        self, fix_id, *, received_at_s=None, source=None, receiver_fix_id=None
    ):
        if fix_id is None or self.imu_db is None or not self.imu_db.active:
            return None
        traces = self._gnss_trace_store()
        if fix_id in self._gnss_fix_traces_emitted_set:
            return None
        trace = traces.get(fix_id)
        if trace is None:
            trace = {
                "fix_id": fix_id,
                "source": source,
                "receiver_fix_id": receiver_fix_id,
                "received_at_s": received_at_s,
                "quality_at_s": None,
                "quality_state": None,
                "quality_reason": None,
                "imu_first_use_at_s": None,
                "recorded_at_s": None,
            }
            traces[fix_id] = trace
        else:
            if trace["received_at_s"] is None and received_at_s is not None:
                trace["received_at_s"] = received_at_s
            if trace["source"] is None and source is not None:
                trace["source"] = source
            if trace["receiver_fix_id"] is None and receiver_fix_id is not None:
                trace["receiver_fix_id"] = receiver_fix_id
        return trace

    def _maybe_complete_gnss_fix_trace(self, fix_id, trace):
        if (
            trace["quality_at_s"] is not None
            and trace["imu_first_use_at_s"] is not None
            and trace["recorded_at_s"] is not None
        ):
            self._emit_gnss_fix_trace(fix_id)

    def _record_gnss_fix_quality(self, gps, state, reason, now_s):
        fix_id = gps.get("gnss_fix_id")
        meta = (
            fix_id,
            gps.get("gnss_fix_received_at_s"),
            gps.get("gnss_fix_source"),
            gps.get("gnss_receiver_fix_id"),
        )
        self._last_quality_gps_meta = meta
        trace = self._ensure_gnss_fix_trace(
            fix_id,
            received_at_s=meta[1],
            source=meta[2],
            receiver_fix_id=meta[3],
        )
        if trace is None:
            return
        if trace["quality_at_s"] is None:
            trace["quality_at_s"] = now_s
        trace["quality_state"] = int(state)
        trace["quality_reason"] = int(reason)
        self._maybe_complete_gnss_fix_trace(fix_id, trace)

    def _record_gnss_fix_imu_use(self, inputs, now_s):
        fix_id = inputs.get("gnss_fix_id")
        trace = self._ensure_gnss_fix_trace(
            fix_id,
            received_at_s=inputs.get("gnss_fix_received_at_s"),
            source=inputs.get("gnss_fix_source"),
            receiver_fix_id=inputs.get("gnss_receiver_fix_id"),
        )
        if trace is None:
            return
        if trace["imu_first_use_at_s"] is None:
            trace["imu_first_use_at_s"] = now_s
        self._maybe_complete_gnss_fix_trace(fix_id, trace)

    def record_gnss_fix_logged(self, fix_id, now_s=None):
        if fix_id is None or self.imu_db is None or not self.imu_db.active:
            return
        if now_s is None:
            now_s = time.monotonic()
        meta = getattr(self, "_last_quality_gps_meta", None)
        if meta is not None and meta[0] == fix_id:
            received_at_s, source, receiver_fix_id = meta[1], meta[2], meta[3]
        else:
            gps = self.values["GPS"]
            if gps.get("gnss_fix_id") == fix_id:
                received_at_s = gps.get("gnss_fix_received_at_s")
                source = gps.get("gnss_fix_source")
                receiver_fix_id = gps.get("gnss_receiver_fix_id")
            else:
                received_at_s = source = receiver_fix_id = None
        trace = self._ensure_gnss_fix_trace(
            fix_id,
            received_at_s=received_at_s,
            source=source,
            receiver_fix_id=receiver_fix_id,
        )
        if trace is None:
            return
        if trace["recorded_at_s"] is None:
            trace["recorded_at_s"] = now_s
        self._maybe_complete_gnss_fix_trace(fix_id, trace)

    def flush_gnss_fix_traces(self):
        traces = self._gnss_trace_store()
        for fix_id in list(traces):
            self._emit_gnss_fix_trace(fix_id)

    def _update_heading(
        self,
        now,
        *,
        inputs,
        wheel: SpeedSample[datetime | float] | None = None,
        now_s=None,
        use_gps_fixes=False,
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
        mono_now_s = time.monotonic() if now_s is None else now_s
        motion = None
        if supports_gyro_intervals:
            # Motion uses the live GNSS speed and fix age.
            gps = self.values["GPS"]
            gps_observation = self.sensor_gps.speed_observation
            fix_at = self.sensor_gps.speed_fix_at
            gps_age = mono_now_s - fix_at if fix_at is not None else None
            gps_speed = (
                gps_observation.value if gps_observation is not None
                else np.nan if fix_at is not None else None
            )
            stationary_inputs = (gps_age, gps["mode"], gps_speed, wheel_available, wheel_speed)
            stop_end_evidence = SynchronizedYaw.speed_stop_end_evidence(
                mono_now_s, gps["mode"], gps_observation, wheel
            )
            heading_speed = wheel if wheel_available else inputs["gps_speed_observation"]
            speed_observation = None
            if heading_speed is not None:
                if isinstance(heading_speed.observed_at, (int, float)):
                    age = mono_now_s - heading_speed.observed_at
                else:
                    age = (now - heading_speed.observed_at).total_seconds()
                if 0 <= age <= self.HEADING_SPEED_MAX_AGE_S:
                    speed_observation = SpeedSample(heading_speed.value, mono_now_s - age)
            motion = self.sensor_i2c.update_heading_motion(
                stationary=stop_end_evidence is None,
                speed_observation=speed_observation,
                stationary_inputs=stationary_inputs,
                stop_end_evidence=stop_end_evidence,
            )
        magnetic_raw, magnetic_at, magnetic_at_s, magnetic_fresh_s = np.nan, None, None, None
        if (
            motion is not None
            and math.isfinite(motion.gyro_yaw_deg)
            and motion.magnetic_segment is not None
            and motion.gyro_segment == motion.magnetic_segment
            and motion.magnetic_observed_at is not None
            and math.isfinite(motion.magnetic_phase_deg)
            and math.isfinite(motion.tilt_correction_deg)
        ):
            mag_fresh_s = (
                motion.magnetic_freshness_ref_s
                if motion.magnetic_freshness_ref_s is not None
                else motion.magnetic_observed_at_s
            )
            mag_age = (
                mono_now_s - mag_fresh_s
                if mag_fresh_s is not None
                else (now - motion.magnetic_observed_at).total_seconds()
            )
            if 0 <= mag_age <= HeadingFusion.G_MAX_MAG_AGE_S:
                magnetic_raw = (motion.magnetic_phase_deg + declination) % 360
                magnetic_at = motion.magnetic_observed_at
                magnetic_at_s = motion.magnetic_observed_at_s
                magnetic_fresh_s = mag_fresh_s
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
        f1_enabled = self._pending_f1_restore is None
        eligible = riding and physical_ready and f1_enabled
        if not eligible:
            self._f1_reference_eligible_since_s = None
        elif self._f1_previously_eligible is not True:
            self._f1_reference_eligible_since_s = mono_now_s
        self._f1_previously_eligible = eligible
        i2c = self.values["I2C"]
        pitch = motion.pitch_rad if motion is not None else np.nan
        roll = motion.roll_rad if motion is not None else np.nan
        i2c.update(pitch=pitch, roll=roll, grade_pitch=100 * math.tan(pitch))

        def correct_phase(phase):
            if not f1_enabled:
                return (phase + declination) % 360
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
                    now, HeadingFusion.G_MAX_MAG_AGE_S, now_s=now_s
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
                model_ready=f1_enabled and model.uses_f1(fallback_phase),
                physical_ready=physical_ready,
                now_s=mono_now_s,
                magnetic_at_s=magnetic_fresh_s,
            )
        fixes = self.sensor_gps.take_heading_resync_fixes()
        resync_fixes = tuple(fix for fix in fixes if fix.for_resync)
        f1_fixes = tuple(fix for fix in fixes if fix.for_f1)
        use_gps_fixes = use_gps_fixes or bool(f1_fixes)
        if use_gps_fixes:
            for fix in f1_fixes:
                self._record_gnss_fix_imu_use(
                    dict(
                        gnss_fix_id=fix.fix_id, gnss_fix_received_at_s=fix.received_at,
                        gnss_fix_source=fix.source, gnss_receiver_fix_id=fix.receiver_fix_id,
                    ),
                    mono_now_s,
                )
        else:
            self._record_gnss_fix_imu_use(inputs, mono_now_s)
        if self.imu_db is not None and self.imu_db.active:
            # Expire missing traces after marking all fixes in this IMU batch.
            self._prune_gnss_fix_traces(mono_now_s)
        if motion is not None and active_ride:
            heading = self._apply_heading_resync(
                now,
                mono_now_s,
                resync_fixes,
                motion,
                heading,
                physical_ready,
            )
        learning_enabled = False
        integrated["heading_magnetic_raw_deg"] = magnetic_raw
        integrated["heading_magnetic_declination_deg"] = declination
        if supports_gyro_intervals and f1_enabled:
            def speed_allowed(gps_speed):
                return model.learning_allowed(
                    wheel_speed=wheel_speed,
                    wheel_available=wheel_available,
                    gps_speed=gps_speed,
                )

            reference_enabled = eligible and (use_gps_fixes or speed_allowed(inputs["gps_speed"]))
            learning_enabled = (
                reference_enabled and not self.heading_fusion.magnetic_rejected
            )
            turn_rate_fn = self.sensor_i2c.heading_turn_rate
            gyro_turn_rate = (
                (lambda start_s, end_s: turn_rate_fn(start_s, end_s, now_s=mono_now_s))
                if turn_rate_fn is not None
                else None
            )
            result = model.update(
                heading_gps_deg=inputs["heading_gps_deg"],
                heading_gps_timestamp=inputs["heading_gps_timestamp"],
                gps_speed=inputs["gps_speed"],
                gps_mode=self.values["GPS"]["mode"] if use_gps_fixes else inputs["gps_mode"],
                heading_magnetic_deg=magnetic_raw,
                heading_magnetic_timestamp=magnetic_at,
                heading_magnetic_declination_deg=declination,
                gps_position_quality_state=integrated["gps_position_quality_state"],
                now=now,
                learning_enabled=learning_enabled,
                reference_enabled=reference_enabled,
                wheel_available=wheel_available,
                gyro_turn_rate=gyro_turn_rate,
                now_s=mono_now_s,
                heading_gps_timestamp_s=inputs.get("heading_gps_timestamp_s"),
                heading_magnetic_timestamp_s=magnetic_at_s,
                heading_gps_fix_id=inputs.get("heading_gps_fix_id"),
                gps_fixes=f1_fixes,
                use_gps_fixes=use_gps_fixes,
                reference_eligible_since_s=self._f1_reference_eligible_since_s,
                gps_fix_speed_allowed=lambda fix: speed_allowed(fix.app_speed_mps),
            )
            if use_gps_fixes:
                learning_enabled = learning_enabled and result.reference_valid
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
                inputs=self._snapshot_heading_inputs(publish=False) if use_gps_fixes else inputs,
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
                magnetic_at_s=magnetic_at_s,
                now_s=mono_now_s,
                attitude=(
                    i2c["fixed_pitch"], i2c["fixed_roll"], i2c["pitch"], i2c["roll"],
                    i2c["m_stat"], i2c["any_motion"], i2c["no_motion"],
                ),
            )
        if (
            supports_gyro_intervals and active_ride and f1_enabled
            and model.revision != self._magnetic_saved_revision
        ):
            # Existing AppState writers persist this owned snapshot; no new loop I/O.
            self.config.state.values[model.G_STATE_KEY] = model.snapshot()
            self._magnetic_saved_revision = model.revision

    def _apply_heading_resync(
        self, now, now_s, fixes, motion, heading, physical_ready
    ):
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
                heading = self.heading_fusion.apply_gnss_resync(
                    now,
                    heading,
                    applied_shift_deg,
                    now_s=now_s,
                )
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
        self.wheel_revolutions.reset()
        self.grade_estimator.reset()
        integrated.update(grade=np.nan, grade_spd=np.nan, glide_ratio=np.nan)
        for key in self.diff_keys:
            integrated[key] = [np.nan] * self.grade_range
        self._gnss_timing_freshness.reset()
        self._gnss_timing_reset_for_fix = False
        self._gnss_quality_endpoint = None
        self._gnss_fix_quality_results = {}
        self._last_quality_gps_meta = None
        integrated.update(
            gps_position_quality_state=int(GPSPositionQualityState.UNVERIFIED),
            gps_position_quality_reason=int(GPSPositionQualityReason.WINDOW_WARMUP),
            gps_position_distance_ratio=math.nan,
            gps_position_distance_error=math.nan,
            distance_source=int(DistanceSource.NONE),
        )
        self.wheel_circumference_estimator.reset()
        self._f1_reference_eligible_since_s = None
        self._f1_previously_eligible = None
        self._heading_gps_inputs = dict(
            heading_gps_deg=np.nan,
            heading_gps_timestamp=None,
            heading_gps_timestamp_s=None,
            heading_gps_fix_id=None,
            heading_speed_observation=None,
            gnss_fix_id=None,
            gnss_fix_received_at_s=None,
            gnss_fix_source=None,
            gnss_receiver_fix_id=None,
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
        now_s = time.monotonic()
        inputs = self._snapshot_heading_inputs(gps=self._heading_gps_inputs)
        wheel = self._heading_wheel_observation(now, now_s=now_s)
        self._update_auto_pause(wheel)
        self._update_heading(
            now, inputs=inputs, wheel=wheel, now_s=now_s, use_gps_fixes=True,
        )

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

    def _heading_wheel_observation(self, now, *, now_s=None):
        if now_s is None:
            now_s = time.monotonic()
        wheel = self.ride_inputs.wheel(now, now_s=now_s)
        return wheel.motion_observation() if wheel is not None else None

    def _snapshot_heading_inputs(self, gps=None, *, publish=True):
        if gps is None:
            gps = self.values["GPS"]
        heading_gps_deg = gps["heading_gps_deg"]
        inputs = {
            "gps_speed_observation": gps["heading_speed_observation"],
            "heading_gps_deg": heading_gps_deg,
            "heading_gps_timestamp": gps["heading_gps_timestamp"],
            "heading_gps_timestamp_s": gps.get("heading_gps_timestamp_s"),
            "heading_gps_fix_id": gps.get("heading_gps_fix_id"),
            "gnss_fix_id": gps.get("gnss_fix_id"),
            "gnss_fix_received_at_s": gps.get("gnss_fix_received_at_s"),
            "gnss_fix_source": gps.get("gnss_fix_source"),
            "gnss_receiver_fix_id": gps.get("gnss_receiver_fix_id"),
            "gps_speed": gps["speed"],
            "gps_mode": gps["mode"],
            "gps_hdop": gps["hdop"],
            "gps_pdop": gps["pdop"],
        }
        if publish:
            self.values["integrated"]["heading_gps_deg"] = heading_gps_deg
        return inputs

    def _selected_wheel_source(self):
        config = self.config
        if not config.is_sensor_configured("SPD"):
            return None
        sensor = config.G_SENSORS["SPD"]
        if sensor["PROTOCOL"] == config.SENSOR_PROTOCOL_ANT:
            return DistanceSource.ANT, (sensor["ID"], sensor["TYPE"])
        return DistanceSource.BLE, sensor["ID"]

    def _gps_quality_distance_source(self, now_s):
        if self.wheel_revolutions.is_packet_recent(now_s):
            return self._selected_wheel_source()[0]
        return DistanceSource.GPS

    def _on_gnss_timing_reset(self, _reason, _epoch, _received_at):
        self._gnss_timing_reset_for_fix = True

    def _evaluate_gnss_fix_quality(
        self, *, fix_id, source, connection_epoch, received_at, gps_time_s, lat, lon,
        position_basic_valid, receiver_fix_id=None,
    ):
        connection = source, connection_epoch
        identity = (*connection, fix_id)
        results = self._gnss_fix_quality_results
        cached = results.get(identity)
        if cached is not None and not (cached[0] and position_basic_valid is False):
            return cached[1]

        distance_source = self._gps_quality_distance_source(received_at)
        dt_s = gps_step_m = wheel_step_m = math.nan
        wheel = None
        wheel_timing_uncertain = False
        if cached is None:
            self._gnss_timing_reset_for_fix = False
            if is_finite_number(gps_time_s):
                t_fix_est = self._gnss_timing_freshness.observe(
                    epoch=connection, source_s=gps_time_s, received_at=received_at,
                )
            else:
                gps_time_s = None
                t_fix_est = received_at
            if distance_source != DistanceSource.GPS:
                wheel = self.wheel_revolutions.revs_at(t_fix_est)
                wheel_timing_uncertain = (
                    received_at - t_fix_est > GPSPositionQuality.MAX_SAMPLE_DT_S
                    or self._gnss_timing_reset_for_fix or wheel is None
                )

        previous = self._gnss_quality_endpoint
        if position_basic_valid is not True or wheel_timing_uncertain:
            self._gnss_quality_endpoint = None
        else:
            if (
                wheel is not None and previous is not None
                and previous.connection == connection and previous.wheel is not None
                and wheel[1] == previous.wheel[1]
            ):
                gps_step_m = get_dist_on_earth(previous.lon, previous.lat, lon, lat)
                dt_s = (
                    gps_time_s - previous.gps_time_s
                    if gps_time_s is not None and previous.gps_time_s is not None
                    else received_at - previous.received_at
                )
                wheel_step_m = max(
                    0.0, (wheel[0] - previous.wheel[0]) * self.config.G_WHEEL_CIRCUMFERENCE
                )
            self._gnss_quality_endpoint = _GNSSQualityEndpoint(
                connection, gps_time_s, received_at, lon, lat, wheel
            )

        result = self.gps_position_quality.update(
            gps_basic_valid=position_basic_valid, gps_step_m=gps_step_m,
            wheel_step_m=wheel_step_m, distance_source=distance_source, dt_s=dt_s,
            wheel_timing_uncertain=wheel_timing_uncertain,
        )
        quality = self._publish_gps_position_quality(result)
        results[identity] = (position_basic_valid, quality)
        if len(results) > AbstractSensorGPS.G_HEADING_FIX_QUEUE_SIZE:
            results.pop(next(iter(results)))
        self._record_gnss_fix_quality(
            dict(
                gnss_fix_id=fix_id, gnss_fix_received_at_s=received_at,
                gnss_fix_source=source, gnss_receiver_fix_id=receiver_fix_id,
            ),
            result.state, result.reason, time.monotonic(),
        )
        self._heading_gps_inputs = self.values["GPS"].copy()
        return quality

    def _publish_gps_position_quality(self, result):
        integrated = self.values["integrated"]
        state, reason = int(result.state), int(result.reason)
        integrated["gps_position_quality_state"] = state
        integrated["gps_position_quality_reason"] = reason
        integrated["gps_position_distance_ratio"] = result.distance_ratio
        integrated["gps_position_distance_error"] = result.distance_error
        return state, reason, result.distance_ratio, result.distance_error

    def _watch_gnss_fix_quality(self, now_s, dt_s):
        last_rx = self.values["GPS"]["gnss_fix_received_at_s"]
        if last_rx is None or now_s - last_rx > max(
            2.0 * self.config.G_GPS_INTERVAL, GPSPositionQuality.MAX_SAMPLE_DT_S
        ):
            result = self.gps_position_quality.update(
                gps_basic_valid=False, gps_step_m=0.0, wheel_step_m=math.nan,
                distance_source=self._gps_quality_distance_source(now_s), dt_s=dt_s,
            )
            self._gnss_quality_endpoint = None
            self._publish_gps_position_quality(result)

    def _update_gps_position_quality(
        self,
        gps_step_m,
        wheel_step_m,
        distance_source,
        *,
        dt_s,
        now_s=None,
    ):
        gps = self.values["GPS"]
        result = self.gps_position_quality.update(
            gps_basic_valid=gps["position_basic_valid"],
            gps_step_m=gps_step_m,
            wheel_step_m=wheel_step_m,
            distance_source=distance_source,
            dt_s=dt_s,
        )
        self._publish_gps_position_quality(result)
        self._record_gnss_fix_quality(
            gps,
            result.state,
            result.reason,
            time.monotonic() if now_s is None else now_s,
        )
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
            if sensor["TYPE"] == 0x79:
                timestamp_key = "last_event_timestamp_spd"
                mono_key = "last_event_monotonic_spd"
            else:
                timestamp_key = "timestamp"
                mono_key = "timestamp_monotonic"
            age = timestamp_age(
                now, wheel_data, timestamp_key, now_s=now_s, mono_key=mono_key
            )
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

    def _collect_riding_roll(self, now, wheel_data):
        if self.status_quit:
            return None
        imu = self.sensor_i2c
        if not imu.collects_riding_roll:
            return None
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
            return None
        return imu.update_riding_roll(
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
                    speed,
                    direction,
                    get_heading_str(direction),
                )
            except asyncio.CancelledError:
                pass
            except Exception:
                app_logger.exception("Open-Meteo wind refresh failed")

        api = self.config.api
        if (
            not self.status_quit
            and self._openmeteo_wind_task is None
            and int(time.time()) - api.send_time["OPENMETEO_WIND"]
            >= self.config.G_OPENMETEO_API["INTERVAL_SEC"]
        ):
            self._openmeteo_wind_task = asyncio.create_task(
                api.get_openmeteo_current_wind_data(pos)
            )

        return self._openmeteo_wind_result

    async def _fetch_dem_altitude(self, map_name, lon, lat):
        altitude = await self.config.api.get_altitude([lon, lat])
        return map_name, lon, lat, altitude, time.monotonic()

    def _get_dem_altitude_without_waiting(self, pos):
        if np.any(np.isnan(pos)):
            return np.nan
        lon, lat = float(pos[0]), float(pos[1])
        map_name = self.config.G_DEM_MAP
        now_s = time.monotonic()

        task = self._dem_altitude_task
        if task is not None and task.done():
            self._dem_altitude_task = None
            try:
                self._dem_altitude_result = task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                app_logger.exception("DEM altitude refresh failed")

        result = self._dem_altitude_result
        matched_altitude = np.nan
        exact_hit = False
        if result is not None:
            res_map, res_lon, res_lat, res_alt, _completed_s = result
            if res_map == map_name:
                if res_lon == lon and res_lat == lat:
                    exact_hit = True
                    matched_altitude = res_alt
                elif (
                    get_dist_on_earth(res_lon, res_lat, lon, lat)
                    <= self._DEM_CACHE_MAX_DIST_M
                ):
                    matched_altitude = res_alt

        last_req = self._dem_altitude_last_request
        should_request = False
        if not self.status_quit and self._dem_altitude_task is None:
            if not exact_hit or np.isnan(matched_altitude):
                if last_req is None:
                    should_request = True
                else:
                    req_map, req_lon, req_lat, req_s = last_req
                    if (
                        req_map != map_name
                        or req_lon != lon
                        or req_lat != lat
                        or (now_s - req_s) >= self._DEM_RETRY_INTERVAL_S
                    ):
                        should_request = True
        if should_request:
            self._dem_altitude_last_request = (map_name, lon, lat, now_s)
            self._dem_altitude_task = asyncio.create_task(
                self._fetch_dem_altitude(map_name, lon, lat)
            )

        return matched_altitude

    def _current_scw_timeline_key(self, source):
        map_config = getattr(self.config, "G_WIND_OVERLAY_MAP_CONFIG", None)
        if not isinstance(map_config, dict):
            return None
        settings = map_config.get(source)
        if not isinstance(settings, dict):
            return None
        return (settings.get("basetime"), settings.get("validtime"))

    async def _fetch_scw_wind(self, source, lon, lat):
        timeline_before = self._current_scw_timeline_key(source)
        wind = await self.config.api.get_wind([lon, lat])
        maptile = getattr(self.config.api, "maptile_with_values", None)
        if maptile is not None and hasattr(maptile, "wind_tile_cache_key"):
            cache_key = maptile.wind_tile_cache_key
            if cache_key is None or cache_key[0] != source:
                return None
            timeline_key = (cache_key[1], cache_key[2])
        else:
            timeline_after = self._current_scw_timeline_key(source)
            if timeline_after != timeline_before:
                return None
            timeline_key = timeline_before
        return source, timeline_key, lon, lat, wind, time.monotonic()

    def _get_scw_wind_without_waiting(self, pos):
        if np.any(np.isnan(pos)):
            return np.nan, np.nan, None
        lon, lat = float(pos[0]), float(pos[1])
        source = self.config.G_WIND_DATA_SOURCE
        timeline_key = self._current_scw_timeline_key(source)
        now_s = time.monotonic()

        task = self._scw_wind_task
        if task is not None and task.done():
            self._scw_wind_task = None
            try:
                fetched = task.result()
                if fetched is not None:
                    self._scw_wind_result = fetched
            except asyncio.CancelledError:
                pass
            except Exception:
                app_logger.exception("SCW wind refresh failed")

        result = self._scw_wind_result
        matched_wind = (np.nan, np.nan, None)
        valid_match = False
        if result is not None:
            res_source, res_timeline, res_lon, res_lat, res_wind, completed_s = result
            if (
                res_source == source
                and res_timeline == timeline_key
                and (now_s - completed_s) <= self._SCW_CACHE_MAX_AGE_S
                and get_dist_on_earth(res_lon, res_lat, lon, lat)
                <= self._SCW_CACHE_MAX_DIST_M
            ):
                matched_wind = res_wind
                valid_match = not np.isnan(res_wind[0])

        last_req = self._scw_wind_last_request
        should_request = False
        if not self.status_quit and self._scw_wind_task is None:
            if last_req is None:
                should_request = True
            else:
                req_source, req_timeline, req_lon, req_lat, req_s = last_req
                moved = (
                    get_dist_on_earth(req_lon, req_lat, lon, lat)
                    >= self._SCW_REFRESH_MOVE_M
                )
                if (
                    req_source != source
                    or req_timeline != timeline_key
                    or moved
                    or (not valid_match and (now_s - req_s) >= self._SCW_RETRY_INTERVAL_S)
                ):
                    should_request = True
        if should_request:
            self._scw_wind_last_request = (source, timeline_key, lon, lat, now_s)
            self._scw_wind_task = asyncio.create_task(
                self._fetch_scw_wind(source, lon, lat)
            )

        return matched_wind

    @staticmethod
    def _advance_monotonic_deadline(due, tick_mono, end_mono, interval):
        """Advance an absolute monotonic deadline without creating sub-half-interval ticks."""
        next_due = due + interval
        min_next = max(end_mono, tick_mono + 0.5 * interval)
        if next_due < min_next:
            skipped = math.ceil((min_next - next_due) / interval)
            next_due += skipped * interval
        return next_due

    def _update_power_brake_hint(self, power):
        return self._update_zero_window_brake_hint(self.brakelight_power, power)

    async def integrate(self):
        gps = self.values["GPS"]
        wheel_sources = (DistanceSource.ANT, DistanceSource.BLE)
        pre_dst = dict.fromkeys(wheel_sources, 0)
        pre_dst[DistanceSource.GPS] = gps["distance"]
        pre_ttlwork = {"ANT+": 0, "BLE": 0}

        i2c = self.values["I2C"]
        inputs = self.ride_inputs
        integrated = self.values["integrated"]
        # loop control on an absolute monotonic deadline
        interval = self.config.G_SENSOR_INTERVAL
        self.wait_time = interval
        self.actual_loop_interval = interval
        next_due = time.monotonic() + interval
        prev_tick_mono = None
        prev_quality_fix_id = None
        prev_quality_gps_time_s = None

        while not self.status_quit:
            self.wait_time = max(0.0, next_due - time.monotonic())
            await asyncio.sleep(self.wait_time)
            tick_mono = time.monotonic()
            integration_dt_s = (
                interval
                if prev_tick_mono is None
                else max(0.0, tick_mono - prev_tick_mono)
            )
            prev_tick_mono = tick_mono
            self.actual_loop_interval = integration_dt_s

            # Keep the nominal quality interval for the dummy GPS and the watchdog.
            fix_id = gps.get("gnss_fix_id")
            fix_time_s = gps.get("gnss_fix_time_s")
            quality_dt_s = interval
            if fix_id is not None and fix_id != prev_quality_fix_id:
                if (
                    fix_time_s is not None
                    and prev_quality_gps_time_s is not None
                    and math.isfinite(fix_time_s)
                    and math.isfinite(prev_quality_gps_time_s)
                    and fix_time_s < prev_quality_gps_time_s
                ):
                    quality_dt_s = math.nan
                prev_quality_fix_id = fix_id
                prev_quality_gps_time_s = fix_time_s

            self._check_wall_clock_jump(time.time(), tick_mono)

            loop_start_perf = time.perf_counter()
            self.config.logger.course.schedule_course_weather_update_if_due()
            api_alt_elapsed_ms = 0.0
            api_wind_elapsed_ms = 0.0

            time_profile = [
                loop_start_perf,
            ]
            wind_force_delta = np.nan
            air_density = np.nan
            ttlwork_diff = 0
            dst_diff = dict.fromkeys(pre_dst, 0)
            time_profile.append(time.perf_counter())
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
            now_mono = time.monotonic()
            time_profile.append(calc_start_perf)

            hr = inputs.heart_rate(now_time, now_s=now_mono)
            cdc = inputs.cadence(now_time, now_s=now_mono)
            power_input = inputs.power(now_time, now_s=now_mono)
            pwr = power_input.value
            if power_input.work is not None:
                ttlwork_diff = self._counter_increment(
                    pre_ttlwork, power_input.protocol, power_input.work
                )

            wheel = inputs.wheel(now_time, now_s=now_mono)
            acceleration_motion = self.sensor_i2c.acceleration_motion(now_mono)
            spd, speed_age = inputs.speed(
                now_time, wheel, gps, acceleration_motion, now_s=now_mono
            )
            wheel_distance_source = (
                DistanceSource.NONE if wheel is None else wheel.distance_source
            )
            if wheel_distance_source:
                # A reopened channel can recover revolutions before we see its zero.
                if (
                    wheel_distance_source == DistanceSource.ANT
                    and wheel.data.pop("distance_reset", False)
                ):
                    pre_dst[DistanceSource.ANT] = 0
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
            integrated["distance_source"] = int(distance_source)
            if self.sensor_gps.is_real:
                self._watch_gnss_fix_quality(now_mono, quality_dt_s)
            else:
                wheel_step_m = distance_step if distance_source in wheel_sources else np.nan
                self._update_gps_position_quality(
                    dst_diff[DistanceSource.GPS],
                    wheel_step_m,
                    distance_source,
                    dt_s=quality_dt_s,
                    now_s=now_mono,
                )
            wheel_data = (
                wheel.data if wheel is not None and wheel.use_measured_speed else None
            )
            self._collect_wheel_circumference(now_time, wheel_data)
            self._collect_riding_roll(now_time, wheel_data)

            temperature, temperature_source, ant_temperature_age = inputs.temperature(
                now_time, i2c, now_s=now_mono
            )
            if self.ride_sensor is not None:
                self.ride_sensor.update_ride(
                    temperature, ant_temperature_age, i2c["pressure"], spd, speed_age
                )

            # dem_altitude
            if self.config.G_USE_DEM_TILE:
                api_alt_start = time.perf_counter()
                integrated["dem_altitude"] = self._get_dem_altitude_without_waiting(
                    [gps["lon"], gps["lat"]]
                )
                api_alt_elapsed_ms = (time.perf_counter() - api_alt_start) * 1000.0

            # wind
            if self.config.G_USE_WIND_DATA_SOURCE:
                api_wind_start = time.perf_counter()
                wind_pos = [gps["lon"], gps["lat"]]
                if self.config.G_WIND_DATA_SOURCE.startswith("jpn_scw"):
                    wind = self._get_scw_wind_without_waiting(wind_pos)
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

            running = self.config.G_STOPWATCH_STATUS == "START"
            stopped = not (spd > 0 or (math.isnan(spd) and distance_step > 0))
            # Keep the GNSS grade interval open between fixes after a wheel timeout.
            grade_source = distance_source
            if distance_step == 0 and (
                grade_source == DistanceSource.NONE
                or (grade_source == DistanceSource.ANT and not wheel.packet_recent)
            ):
                grade_source = DistanceSource.GPS
            is_wheel_source = grade_source in wheel_sources
            baro_latest = self.sensor_i2c.latest_baro_sample()
            baro_alt_at = (
                self.sensor_i2c.baro_altitude_at if baro_latest is not None else None
            )
            wheel_at = (
                self.wheel_revolutions.latest_revolution_at()
                if is_wheel_source and baro_latest is not None
                else None
            )
            if wheel_at is not None:
                grade_update = self.grade_estimator.update_wheel(
                    now_s=now_mono,
                    running=running,
                    stopped=stopped,
                    distance_source=grade_source,
                    wheel_revs_at=self.wheel_revolutions.revs_at,
                    latest_wheel_rev_at=wheel_at,
                    wheel_circumference=self.config.G_WHEEL_CIRCUMFERENCE,
                    baro_latest=baro_latest,
                    baro_alt_at=baro_alt_at,
                    conv_grade=self.conv_grade,
                )
            else:
                dist_time_s = (
                    now_mono
                    if is_wheel_source
                    else gps.get("gnss_fix_received_at_s") or now_mono
                )
                grade_update = self.grade_estimator.update_step_distance(
                    now_s=now_mono,
                    running=running,
                    stopped=stopped,
                    distance_source=grade_source,
                    distance_step=distance_step,
                    dist_time_s=dist_time_s,
                    baro_latest=baro_latest,
                    baro_alt_at=baro_alt_at,
                    fallback_alt=i2c["altitude"],
                    conv_grade=self.conv_grade,
                    is_wheel_source=is_wheel_source,
                )
            grade, glide = grade_update.grade, grade_update.glide
            if grade_update.updated:
                self._shift_window_and_append(integrated["alt_diff"], grade_update.alt_step)
                self._shift_window_and_append(integrated["dst_diff"], grade_update.dist_step)

            if not running or stopped or not is_wheel_source or math.isnan(grade):
                grade_spd = np.nan
                for key in ("alt_diff_spd", "dst_diff_spd"):
                    integrated[key][:] = [np.nan] * self.grade_range
            else:
                self._shift_window_and_append(
                    integrated["alt_diff_spd"], grade_update.alt_step
                )
                self._shift_window_and_append(
                    integrated["dst_diff_spd"], spd * integration_dt_s
                )
                y = np.mean(integrated["alt_diff_spd"][-self.grade_window_size :])
                dist = np.mean(integrated["dst_diff_spd"][-self.grade_window_size :])
                x_squared = dist**2 - y**2
                grade_spd = (
                    self.conv_grade(100 * y / math.sqrt(x_squared))
                    if x_squared > 0
                    else np.nan
                )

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

            time_profile.append(time.perf_counter())
            calc_elapsed_ms = (time.perf_counter() - calc_start_perf) * 1000.0
            post_start_perf = time.perf_counter()

            auto_pause_wheel = None
            if self.config.G_AUTOSTOP_STATUS:
                auto_pause_wheel = self._heading_wheel_observation(
                    now_time, now_s=time.monotonic()
                )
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
            time_profile.append(time.perf_counter())
            post_elapsed_ms = (time.perf_counter() - post_start_perf) * 1000.0
            adjust_start_perf = time.perf_counter()
            sec_diff = []
            time_progile_sec = 0.0
            for i in range(1, len(time_profile)):
                step_sec = time_profile[i] - time_profile[i - 1]
                sec_diff.append("{0:.6f}".format(step_sec))
                time_progile_sec += step_sec
            if time_progile_sec > 1.5 * interval:
                app_logger.warning(
                    f"too long loop time, sec_diff: {sec_diff}"
                    f"(def/sensor updates/make variables(too long)/post-processing)"
                )

            end_mono = time.monotonic()
            loop_time = end_mono - tick_mono
            if loop_time > interval * 10:  # [s]
                app_logger.warning(
                    f"too long loop_time({self.__class__.__name__}):{loop_time:.2f}, interval:{interval:.1f}"
                )
                next_due = end_mono + interval
            else:
                next_due = self._advance_monotonic_deadline(
                    next_due, tick_mono, end_mono, interval
                )
            self.wait_time = max(0.0, next_due - end_mono)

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
