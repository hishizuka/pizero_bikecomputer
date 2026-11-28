import configparser
import copy
import json
import math
import sqlite3
import struct
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from modules.config import Config
from modules.helper.setting import Setting
from modules.helper.state import AppState, WHEEL_CIRCUMFERENCE_AUTO_STATUS
from modules.logger.imu_db import ImuDB
from modules.logger_core import LoggerCore
from modules.sensor.ant.ant_device_speed_cadence import ANT_Device_Speed
from modules.sensor.sensor_ble import SensorBLE
from modules.sensor_core import SensorCore
from modules.utils.gps_position_quality import GPSPositionQualityState
from modules.utils.wheel_circumference import WheelCircumferenceEstimator

ACCEPTED = GPSPositionQualityState.ACCEPTED
ANT_ROUTE = "ANT+:123:0x7b"
BLE_ROUTE = "BLE:speed-id"
APP_LOGGER = "pizero_bikecomputer"


def collect(estimator, **changes):
    row = dict(
        route=ANT_ROUTE,
        wheel_speed=10.0,
        wheel_age=0.5,
        gps_speed=9.94,
        gps_mode=3,
        gps_quality=ACCEPTED,
        gps_heading=0.0,
        gps_speed_acc=0.2,
        current_mm=2105,
    )
    row.update(changes)
    return estimator.collect(**row)


def fill(estimator, count, ratio=0.994, route=ANT_ROUTE, current_mm=2105):
    estimator.pause()
    for _ in range(count + 1):
        result = collect(
            estimator, route=route, gps_speed=10.0 * ratio, current_mm=current_mm
        )
    return result


class WheelCircumferenceEstimatorTest(unittest.TestCase):
    def test_first_row_only_sets_baseline(self):
        estimator = WheelCircumferenceEstimator()
        collect(estimator)
        self.assertFalse(estimator._ratios)
        collect(estimator)
        self.assertAlmostEqual(estimator._ratios[ANT_ROUTE][0], 0.994)

    def test_rejects_invalid_rows(self):
        cases = (
            dict(wheel_speed=math.nan),
            dict(wheel_age=None),
            dict(wheel_age=-0.01),
            dict(wheel_age=1.51),
            dict(gps_mode=2),
            dict(gps_quality=GPSPositionQualityState.REJECTED),
            dict(gps_quality=GPSPositionQualityState.UNVERIFIED),
            dict(wheel_speed=4.99),
            dict(gps_speed=4.99),
            dict(gps_speed=math.nan),
            dict(wheel_speed=10.3),
            dict(wheel_speed=9.7),
            dict(gps_heading=2),
            dict(gps_heading=358),
            dict(gps_heading=math.nan),
            dict(gps_speed_acc=0.301),
            dict(gps_speed_acc=math.inf),
        )
        for changes in cases:
            with self.subTest(changes=changes):
                estimator = WheelCircumferenceEstimator()
                collect(
                    estimator,
                    wheel_speed=5.0 if changes.get("wheel_speed") == 4.99 else 10.0,
                )
                collect(estimator, **changes)
                self.assertFalse(estimator._ratios)

    def test_accepts_speed_age_accuracy_boundaries_and_heading_wrap(self):
        for accuracy in (None, math.nan, 0.3):
            with self.subTest(accuracy=accuracy):
                estimator = WheelCircumferenceEstimator()
                collect(estimator, wheel_speed=5.29, gps_heading=359)
                collect(
                    estimator,
                    wheel_speed=5.0,
                    gps_speed=5.0,
                    gps_heading=0,
                    wheel_age=1.5,
                    gps_speed_acc=accuracy,
                )
                self.assertEqual(len(estimator._ratios[ANT_ROUTE]), 1)

    def test_uses_previous_row_even_after_speed_change(self):
        estimator = WheelCircumferenceEstimator()
        collect(estimator)
        collect(estimator, wheel_speed=11)
        collect(estimator, wheel_speed=11, gps_speed=11)
        self.assertEqual(len(estimator._ratios[ANT_ROUTE]), 1)

    def test_most_sampled_route_wins_and_device_ids_stay_separate(self):
        estimator = WheelCircumferenceEstimator()
        self.assertIsNone(fill(estimator, 599, route=BLE_ROUTE))
        self.assertIsNone(fill(estimator, 550, 1.04))
        self.assertIsNone(fill(estimator, 599, 1.03, route="ANT+:456:0x7b"))
        result = fill(estimator, 1, route=BLE_ROUTE)
        self.assertEqual((result["route"], result["count"]), (BLE_ROUTE, 600))
        self.assertEqual(result["new_mm"], 2092)

    def test_route_switch_needs_new_baseline(self):
        estimator = WheelCircumferenceEstimator()
        collect(estimator)
        collect(estimator, route=BLE_ROUTE)
        collect(estimator)
        self.assertFalse(estimator._ratios)

    def test_manual_change_discards_ratios_from_previous_circumference(self):
        estimator = WheelCircumferenceEstimator()
        self.assertIsNone(fill(estimator, 599, current_mm=2105))
        self.assertIsNone(collect(estimator, current_mm=2100))
        self.assertIsNone(fill(estimator, 599, current_mm=2100))
        result = collect(estimator, current_mm=2100)
        self.assertEqual((result["count"], result["current_mm"]), (600, 2100))

    def test_count_median_and_change_thresholds(self):
        for count, ratio, reason, new_mm in (
            (600, 0.994, "updated", 2092),
            (600, 0.9499, "median_out_of_range", None),
            (600, 0.95, "updated", 1900),
            (600, 1.05, "updated", 2100),
            (600, 1.0501, "median_out_of_range", None),
            (600, 0.9993, "change_too_small", 1999),
            (600, 1.00075, "updated", 2002),
            (600, 1.001, "updated", 2002),
        ):
            with self.subTest(count=count, ratio=ratio):
                estimator = WheelCircumferenceEstimator()
                current = 2105 if ratio == 0.994 else 2000
                self.assertIsNone(fill(estimator, count - 1, ratio, current_mm=current))
                result = collect(estimator, gps_speed=10.0 * ratio, current_mm=current)
                self.assertEqual((result["reason"], result["new_mm"]), (reason, new_mm))
                if reason == "change_too_small":
                    self.assertFalse(result["retry"])
                    self.assertIsNone(fill(estimator, 600))

    def test_median_and_iqr_use_the_distribution(self):
        for upper, reason in ((1.005, "updated"), (1.006, "iqr_too_wide")):
            with self.subTest(upper=upper):
                estimator = WheelCircumferenceEstimator()
                fill(estimator, 300, 0.985)
                result = fill(estimator, 300, upper)
                self.assertAlmostEqual(result["median"], (0.985 + upper) / 2)
                self.assertAlmostEqual(result["iqr"], upper - 0.985)
                self.assertEqual(result["reason"], reason)

    def test_rejection_clears_all_routes_and_can_retry_only_once(self):
        for second_ratio, reason in ((0.994, "updated"), (1.06, "median_out_of_range")):
            with self.subTest(second_ratio=second_ratio):
                estimator = WheelCircumferenceEstimator()
                self.assertIsNone(fill(estimator, 599, route=BLE_ROUTE))
                self.assertIsNone(fill(estimator, 300, 0.985))
                first = fill(estimator, 300, 1.02)
                self.assertEqual(first["reason"], "iqr_too_wide")
                self.assertTrue(first["retry"])
                self.assertFalse(estimator._ratios)

                for _ in range(599):
                    self.assertIsNone(collect(estimator, gps_speed=10.0 * second_ratio))
                second = collect(estimator, gps_speed=10.0 * second_ratio)
                self.assertEqual((second["count"], second["reason"]), (600, reason))
                self.assertFalse(second["retry"])
                self.assertIsNone(fill(estimator, 600, route=BLE_ROUTE))
                self.assertFalse(estimator._ratios)


class WheelCircumferenceSensorTest(unittest.TestCase):
    def setUp(self):
        self.sensor = SensorCore.__new__(SensorCore)
        self.sensor.config = SimpleNamespace(
            G_WHEEL_CIRCUMFERENCE=2.105,
            G_WHEEL_CIRCUMFERENCE_AUTO=True,
            G_DUMMY_OUTPUT=False,
            G_MANUAL_STATUS="START",
            G_STOPWATCH_STATUS="START",
            G_SENSORS={"SPD": dict(PROTOCOL="ANT+", ID=123, TYPE=0x7B)},
            SENSOR_PROTOCOL_ANT="ANT+",
        )
        self.sensor.values = {
            "GPS": dict(speed=9.94, mode=3, heading_gps_deg=0, speed_acc=0.1),
            "integrated": dict(gps_position_quality_state=ACCEPTED),
        }
        self.estimator = WheelCircumferenceEstimator()
        self.sensor.wheel_circumference_estimator = self.estimator
        self.now = datetime.now()
        self.wheel = dict(speed=10.0, timestamp=self.now)

    def test_pause_stop_demo_and_disabled_break_consecutive_samples(self):
        for flag, value in (
            ("G_STOPWATCH_STATUS", "STOP"),
            ("G_MANUAL_STATUS", "STOP"),
            ("G_DUMMY_OUTPUT", True),
            ("G_WHEEL_CIRCUMFERENCE_AUTO", False),
        ):
            with self.subTest(flag=flag):
                self.estimator.reset()
                self.sensor._collect_wheel_circumference(self.now, self.wheel)
                with patch.object(self.sensor.config, flag, value):
                    for _ in range(2):
                        self.sensor._collect_wheel_circumference(self.now, self.wheel)
                self.sensor._collect_wheel_circumference(self.now, self.wheel)
                self.assertFalse(self.estimator._ratios)
                self.sensor._collect_wheel_circumference(self.now, self.wheel)
                self.assertEqual(len(self.estimator._ratios[ANT_ROUTE]), 1)

    def test_gps_fallback_has_no_wheel_sample(self):
        self.sensor._collect_wheel_circumference(self.now, self.wheel)
        self.sensor._collect_wheel_circumference(self.now, None)
        self.sensor._collect_wheel_circumference(self.now, self.wheel)
        self.assertFalse(self.estimator._ratios)

    def test_ant_speed_cadence_uses_wheel_timestamp(self):
        self.sensor.config.G_SENSORS["SPD"]["TYPE"] = 0x79
        self.wheel["last_event_timestamp_spd"] = self.now - timedelta(seconds=2)
        for _ in range(2):
            self.sensor._collect_wheel_circumference(self.now, self.wheel)
        self.assertFalse(self.estimator._ratios)
        self.wheel["last_event_timestamp_spd"] = self.now
        for _ in range(2):
            self.sensor._collect_wheel_circumference(self.now, self.wheel)
        self.assertEqual(list(self.estimator._ratios), ["ANT+:123:0x79"])

    def test_ble_uses_measurement_time_and_device_identifier(self):
        self.sensor.config.G_SENSORS["SPD"] = dict(PROTOCOL="BLE", ID="speed-id")
        wheel = dict(speed=10.0, measured_at=8.0, received_at=10.0)
        with patch("modules.sensor_core.time.monotonic", return_value=10.0):
            for _ in range(2):
                self.sensor._collect_wheel_circumference(self.now, wheel)
            self.assertFalse(self.estimator._ratios)
            wheel["measured_at"] = 8.5
            for _ in range(2):
                self.sensor._collect_wheel_circumference(self.now, wheel)
        self.assertEqual(list(self.estimator._ratios), [BLE_ROUTE])


class WheelCircumferenceSaveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.setting_path = Path(temp) / "setting.conf"
        self.enterContext(patch.object(Setting, "config_file", str(self.setting_path)))
        self.enterContext(
            patch.object(AppState, "pickle_file", str(Path(temp) / "state.pickle"))
        )
        self.config = config = Config.__new__(Config)
        config.G_ANT = copy.deepcopy(Config.G_ANT)
        config.G_BLE = copy.deepcopy(Config.G_BLE)
        config.G_SENSORS = copy.deepcopy(Config.G_SENSORS)
        config.G_SENSORS["SPD"] = dict(PROTOCOL="ANT+", ID=123, TYPE=0x7B, NAME="")
        config.G_LOG_DIR = temp
        config.G_LOG_DB = str(Path(temp) / "log.db")
        config.G_MANUAL_STATUS = "START"
        config.G_STOPWATCH_STATUS = "START"
        config.G_LOG_WRITE_CSV = False
        config.G_LOG_WRITE_FIT = False
        config.api = None
        config.buzzer = None
        config.display = Mock()
        config.state = AppState()
        config.setting = Setting(config)
        self.logger = logger = config.logger = LoggerCore(config)
        self.now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        logger.values = dict(
            LoggerCore.values, count=600, start_time=int(self.now.timestamp()) - 900
        )
        logger.record_stats = copy.deepcopy(LoggerCore.record_stats)
        logger.average = copy.deepcopy(LoggerCore.average)
        logger.course = Mock()
        self.estimator = WheelCircumferenceEstimator()
        logger.sensor = sensor = SensorCore.__new__(SensorCore)
        sensor.config = config
        sensor.reset = self.estimator.reset
        sensor.wheel_circumference_estimator = self.estimator
        sensor.values = {
            "GPS": dict(speed=9.94, mode=3, heading_gps_deg=0, speed_acc=0.1),
            "integrated": dict(gps_position_quality_state=ACCEPTED),
        }
        self.wheel = dict(speed=10.0, timestamp=self.now)
        logger.logger_fit = Mock(mode="test")
        logger.logger_fit.get_db_start_end_dates.return_value = (self.now, self.now)
        self.imu_path = Path(temp) / "log.imu.db"
        self.ride_imu_path = Path(temp) / (
            self.now.astimezone().strftime("%Y-%m-%d_%H-%M-%S") + ".imu.db"
        )
        logger.con = sqlite3.connect(config.G_LOG_DB)
        logger.cur = logger.con.cursor()
        logger.init_db()
        self.addCleanup(lambda: logger.con.close())

    def feed(self, rows, ratio=0.994):
        self.logger.sensor.values["GPS"]["speed"] = 10.0 * ratio
        for _ in range(rows):
            self.logger.sensor._collect_wheel_circumference(self.now, self.wheel)

    def start_imu_db(self):
        self.logger.imu_db = db = ImuDB(self.imu_path, 300)
        self.addCleanup(db.close)
        db.start()
        return db

    def read_events(self, path):
        self.logger.imu_db.close()
        with closing(sqlite3.connect(path)) as db:
            return [
                (session, kind, json.loads(details))
                for session, kind, details in db.execute(
                    "SELECT session, kind, details FROM event ORDER BY rowid"
                )
            ]

    async def test_updates_and_logs_at_600_before_ride_end(self):
        db = self.start_imu_db()
        ant = ANT_Device_Speed(config=self.config, name="SPD")
        ant.reset_value()
        ble = SensorBLE(self.config, {})
        processor = ble._csc_speed_processor

        def wheel_turn(revs):
            ant.on_data(struct.pack("<4xHH", revs * 1024, revs))
            processor.handle_measurement(
                SimpleNamespace(
                    cumulative_wheel_revs=revs, last_wheel_event_time=revs * 1024
                ),
                received_at=revs,
            )

        wheel_turn(1)
        wheel_turn(2)
        self.assertEqual(ant.values["distance"], 2.105)
        self.assertEqual(processor.distance, 2.105)

        self.feed(600, 2006 / 2105)
        self.assertEqual(len(self.estimator._ratios[ANT_ROUTE]), 599)
        self.assertFalse(self.setting_path.exists())
        self.assertIsNone(self.logger._wheel_circumference_write)

        with self.assertLogs(APP_LOGGER) as logs:
            self.feed(1, 2006 / 2105)
            await self.logger._wheel_circumference_write
            self.feed(1201, 1.04)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("[WHEEL_CIRCUMFERENCE_AUTO]", logs.output[0])
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.006)
        self.assertFalse(self.estimator._ratios)
        self.assertEqual(self.estimator.status, "done")

        wheel_turn(3)
        self.assertEqual(ant.values["speed"], 2.006)
        self.assertEqual(processor.speed.value, 2.006)
        self.assertAlmostEqual(ant.values["distance"], 2.105 + 2.006)
        self.assertAlmostEqual(processor.distance, 2.105 + 2.006)

        parser = configparser.ConfigParser()
        parser.read(self.setting_path)
        self.assertEqual(parser["SENSOR_SPD"]["WHEEL_CIRCUMFERENCE"], "2006")
        self.assertTrue(parser["SENSOR_SPD"].getboolean("WHEEL_CIRCUMFERENCE_AUTO"))

        self.assertTrue(db.active)
        events = self.read_events(self.imu_path)
        self.assertEqual(
            [(session, kind) for session, kind, _ in events],
            [
                (1, "wheel_circumference_auto"),
                (1, "stop"),
            ],
        )
        details = events[0][2]
        self.assertEqual(
            details,
            dict(
                route=ANT_ROUTE,
                count=600,
                median=2006 / 2105,
                iqr=0.0,
                current_mm=2105,
                new_mm=2006,
                reason="updated",
                retry=False,
                elapsed_s=900,
                written=True,
            ),
        )

    async def test_auto_estimate_overwrites_manual_value(self):
        result = fill(self.estimator, 600)
        self.config.G_WHEEL_CIRCUMFERENCE = 2.1
        self.config.setting.write_config()

        self.logger.apply_wheel_circumference_estimate(self.now, result)
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.092)
        await self.logger._wheel_circumference_write

        self.assertTrue(result["written"])
        parser = configparser.ConfigParser()
        parser.read(self.setting_path)
        self.assertEqual(parser["SENSOR_SPD"].getint("WHEEL_CIRCUMFERENCE"), 2092)

    async def test_reset_starts_new_estimate_from_saved_circumference(self):
        db = self.start_imu_db()
        self.feed(601)
        await self.logger._wheel_circumference_write
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.092)
        self.assertEqual(
            self.config.state.values[WHEEL_CIRCUMFERENCE_AUTO_STATUS], "done"
        )

        self.assertFalse(self.logger.reset_count())
        self.assertEqual(self.estimator.status, "done")

        db.stop()
        self.config.G_MANUAL_STATUS = self.config.G_STOPWATCH_STATUS = "STOP"
        self.assertTrue(self.logger.reset_count())
        self.assertEqual(self.estimator.status, "collecting")
        self.assertNotIn(WHEEL_CIRCUMFERENCE_AUTO_STATUS, self.config.state.values)

        reloaded = Config.__new__(Config)
        reloaded.G_ANT = copy.deepcopy(Config.G_ANT)
        reloaded.G_BLE = copy.deepcopy(Config.G_BLE)
        reloaded.G_SENSORS = copy.deepcopy(Config.G_SENSORS)
        Setting(reloaded).read()
        self.assertEqual(reloaded.G_WHEEL_CIRCUMFERENCE, 2.092)

        self.config.G_MANUAL_STATUS = self.config.G_STOPWATCH_STATUS = "START"
        self.logger.values["start_time"] = int(self.now.timestamp()) - 600
        self.feed(600, 1.01)
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.092)
        self.feed(1, 1.01)
        await self.logger._wheel_circumference_write
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.113)
        self.assertEqual(
            [kind for _, kind, _ in self.read_events(self.ride_imu_path)],
            ["wheel_circumference_auto", "stop"],
        )

    def test_disabled_setting_round_trip_and_no_collection_or_write(self):
        self.assertTrue(self.config.G_WHEEL_CIRCUMFERENCE_AUTO)
        self.setting_path.write_text("[SENSOR_SPD]\nWHEEL_CIRCUMFERENCE_AUTO = false\n")
        self.config.setting.read()
        self.assertFalse(self.config.G_WHEEL_CIRCUMFERENCE_AUTO)
        self.config.setting.write_config()
        parser = configparser.ConfigParser()
        parser.read(self.setting_path)
        self.assertFalse(parser["SENSOR_SPD"].getboolean("WHEEL_CIRCUMFERENCE_AUTO"))
        db = self.start_imu_db()
        self.config.setting.write_config = Mock()
        with self.assertNoLogs(APP_LOGGER):
            self.feed(1201)
        self.config.setting.write_config.assert_not_called()
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.105)
        self.assertFalse(self.estimator._ratios)
        db.stop()
        self.assertEqual(
            [kind for _, kind, _ in self.read_events(self.imu_path)], ["stop"]
        )

    def test_reset_discards_partial_batch_without_deciding(self):
        db = self.start_imu_db()
        self.feed(600)
        self.assertEqual(len(self.estimator._ratios[ANT_ROUTE]), 599)
        db.stop()
        self.config.G_MANUAL_STATUS = self.config.G_STOPWATCH_STATUS = "STOP"
        self.assertTrue(self.logger.reset_count())
        self.assertFalse(self.setting_path.exists())
        self.assertFalse(self.estimator._ratios)
        self.assertEqual(
            [kind for _, kind, _ in self.read_events(self.ride_imu_path)], ["stop"]
        )

    def test_failed_ride_export_preserves_partial_batch(self):
        self.config.G_LOG_WRITE_FIT = True
        self.logger.logger_fit.write_log.return_value = False
        self.feed(600)
        self.config.G_MANUAL_STATUS = self.config.G_STOPWATCH_STATUS = "STOP"
        self.assertFalse(self.logger.reset_count())
        self.assertFalse(self.setting_path.exists())
        self.assertEqual(len(self.estimator._ratios[ANT_ROUTE]), 599)

    async def test_retry_results_are_logged_during_the_ride(self):
        self.start_imu_db()
        with self.assertLogs(APP_LOGGER) as logs:
            self.feed(601, 1.06)
            self.assertFalse(self.setting_path.exists())
            self.assertEqual(
                self.config.state.values[WHEEL_CIRCUMFERENCE_AUTO_STATUS], "retry"
            )
            self.feed(599)
            self.assertFalse(self.setting_path.exists())
            self.feed(1)
            await self.logger._wheel_circumference_write
        self.assertEqual(len(logs.output), 2)
        decisions = [
            details
            for _, kind, details in self.read_events(self.imu_path)
            if kind == "wheel_circumference_auto"
        ]
        self.assertEqual(
            [(d["count"], d["reason"], d["retry"], d["written"]) for d in decisions],
            [(600, "median_out_of_range", True, False), (600, "updated", False, True)],
        )

    async def test_decision_event_stays_in_ride_if_archived_during_save(self):
        db = self.start_imu_db()
        allow_write = Event()
        write_config = self.config.setting.write_config

        def delayed_write():
            if not allow_write.wait(5):
                raise TimeoutError("setting write was not released")
            write_config()

        with patch.object(
            self.config.setting, "write_config", side_effect=delayed_write
        ):
            try:
                self.feed(601)
                db.stop()
                self.config.G_MANUAL_STATUS = self.config.G_STOPWATCH_STATUS = "STOP"
                self.assertTrue(self.logger.reset_count())
                self.assertFalse(self.setting_path.exists())
            finally:
                allow_write.set()
                await self.logger._wheel_circumference_write

        events = self.read_events(self.ride_imu_path)
        self.assertEqual(
            [(session, kind) for session, kind, _ in events],
            [(1, "wheel_circumference_auto"), (1, "stop")],
        )
        self.assertTrue(events[0][2]["written"])
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.092)
        self.assertEqual(self.estimator.status, "collecting")

    async def test_write_failure_keeps_estimated_circumference(self):
        self.start_imu_db()
        self.config.setting.write_config = Mock(side_effect=OSError("unwritable"))
        with self.assertLogs(APP_LOGGER) as logs:
            self.feed(601)
            await self.logger._wheel_circumference_write
        self.assertIn("'reason': 'write_failed'", logs.output[0])
        self.assertEqual(self.config.G_WHEEL_CIRCUMFERENCE, 2.092)
        self.assertFalse(self.setting_path.exists())
        self.assertEqual(self.estimator.status, "done")
        self.assertFalse(self.read_events(self.imu_path)[0][2]["written"])


if __name__ == "__main__":
    unittest.main()
