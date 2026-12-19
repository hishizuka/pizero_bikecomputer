from datetime import datetime
import time

import numpy as np

from modules.utils.sensor_samples import SpeedSample
from modules.utils.geo import calc_azimuth
from .base import AbstractSensorGPS


class Dummy_GPS(AbstractSensorGPS):
    LOG_SPEED = 5
    COURSE_DIVIDE_FACTOR = 2000 #500
    COURSE_RAND_FACTOR = 0.5  # np.random.randint(0,10)/10

    @property
    def is_real(self):
        return False

    @staticmethod
    def _to_float_or_nan(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return np.nan

    def set_position_from_log(self, current_position):
        self.values["lat"] = self._to_float_or_nan(current_position[0])
        self.values["lon"] = self._to_float_or_nan(current_position[1])
        self.values["raw_lat"] = self.values["lat"]
        self.values["raw_lon"] = self.values["lon"]
        self.values["position_basic_valid"] = not np.any(
            np.isnan([self.values["lat"], self.values["lon"]])
        )
        self.values["mode"] = 3 if self.values["position_basic_valid"] else 1

        distance = self._to_float_or_nan(current_position[2])
        if np.isnan(distance):
            distance = self.values["distance"]
        self.values["distance"] = distance

        heading_gps_deg = self._to_float_or_nan(current_position[3])
        if np.isnan(heading_gps_deg):
            heading_gps_deg = self._to_float_or_nan(
                self.values["pre_heading_gps_deg"]
            )
        else:
            self.values["heading_gps_timestamp"] = datetime.now()
        self.values["heading_gps_timestamp_s"] = time.monotonic()
        self.values["heading_gps_fix_id"] = self.values.get("gnss_fix_id")
        self.values["heading_gps_deg"] = heading_gps_deg

    def set_position_from_course(self, course, idx):
        lat = course.latitude
        lon = course.longitude
        dist = course.distance * 1000

        self.values["lat"] = lat[idx]
        self.values["lon"] = lon[idx]
        self.values["raw_lat"] = self.values["lat"]
        self.values["raw_lon"] = self.values["lon"]
        self.values["position_basic_valid"] = True
        self.values["mode"] = 3
        self.values["distance"] = dist[idx]

        if idx + 1 < len(lat):
            self.values["lat"] += (lat[idx + 1] - lat[idx]) * self.COURSE_RAND_FACTOR
            self.values["lon"] += (lon[idx + 1] - lon[idx]) * self.COURSE_RAND_FACTOR
            self.values["distance"] += (
                dist[idx + 1] - dist[idx]
            ) * self.COURSE_RAND_FACTOR
        self.values["heading_gps_deg"] = int(
            (
                calc_azimuth(
                    [self.values["pre_lat"], self.values["lat"]],
                    [self.values["pre_lon"], self.values["lon"]],
                )
            )[0]
        )
        self.values["heading_gps_timestamp"] = datetime.now()
        self.values["heading_gps_timestamp_s"] = time.monotonic()
        self.values["heading_gps_fix_id"] = self.values.get("gnss_fix_id")

    async def update(self):
        if not self.config.G_DUMMY_OUTPUT:
            return
        course_i = pre_course_i = 0

        while not self.quit_status:
            await self.sleep()

            if self.config.logger is None or (
                not self.config.logger.course.is_set
                and self.config.logger.position_log.shape[0] == 0
            ):
                continue

            # unit: m/s
            # self.values['speed'] = random.randint(1,6) * 3.6
            self.values["speed"] = np.random.randint(13, 83) / 10  # 5 - 30km/h

            self.values["pre_lat"] = self.values["lat"]
            self.values["pre_lon"] = self.values["lon"]
            self.values["pre_heading_gps_deg"] = self.values["heading_gps_deg"]

            # generate dummy position from log
            if self.config.logger.position_log.shape[0] > 0:
                log_len = len(self.config.logger.position_log)
                if log_len <= 0:
                    continue

                course_i = int(course_i) % log_len
                self.set_position_from_log(
                    self.config.logger.position_log[course_i]
                )

                # Keep the existing first-loop warm-up behavior, but make index
                # progression safe for any log length (including short logs).
                if log_len > 1 and course_i == pre_course_i:
                    course_i = (course_i + self.LOG_SPEED) % log_len
                    if course_i == pre_course_i:
                        course_i = (course_i + 1) % log_len
                    continue

                pre_course_i = course_i
                if log_len > 1:
                    course_i = (course_i + self.LOG_SPEED) % log_len

            # from course
            else:
                # TODO No need to do this for each loop, unless the course can be changed in between  ?
                course_n = len(self.config.logger.course.latitude)

                self.set_position_from_course(
                    self.config.logger.course, course_i
                )

                pre_course_i = course_i
                course_i += int(course_n / self.COURSE_DIVIDE_FACTOR) + 1
                if course_i >= course_n:
                    pre_course_i = 0
                    course_i = course_i % course_n

            self.config.logger.course.get_index(
                self.values["lat"],
                self.values["lon"],
                self.values["heading_gps_deg"],
                self.config.G_GPS_SEARCH_RANGE,
                self.config.G_GPS_ON_ROUTE_CUTOFF,
                self.azimuth_cutoff,
            )

            now_mono = time.monotonic()
            self.values["timestamp"] = datetime.now()
            self.values["timestamp_s"] = now_mono
            self.values["heading_speed_observation"] = (
                SpeedSample(self.values["speed"], now_mono)
                if self.values["mode"] >= 3 else None
            )
            self.get_sleep_time(self.config.G_GPS_INTERVAL)
