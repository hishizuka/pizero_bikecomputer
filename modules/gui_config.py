import oyaml as yaml
import time

import numpy as np

from modules.utils.geo import get_heading_str


def _observation_value(observations, kind, field):
    observation = observations.get(kind)
    return np.nan if observation is None else getattr(observation, field)


def _rotation_value(kind, field):
    def read(widget):
        vectors = widget.sensor.values["I2C"].get("rotation_vectors", {})
        return _observation_value(vectors, kind, field)

    return read


class GUI_Config:
    G_GUI_INDEX = {
        "boot": 0,
        "Main": 1,
    }

    G_UNIT = {
        "HeartRate": (".0f", "bpm"),
        "Cadence": (".0f", "rpm"),
        "Speed": (".1f", "km/h"),
        "Distance": (".1f", "km"),
        "Power": (".0f", "W"),
        "Work": (".0f", "kJ"),
        "Position": (".5f", ""),
        "Altitude": (".0f", "m"),
        "Wind": (".1f", "m/s"),
        "Temp": ("3.0f", "C"),
        "GPS_error": (".0f", "m"),
        "GPS_DOP": (".1f", ""),
        "String": ("s", ""),
        "Heading": ("heading", ""),
        "Percent": (".0f", "%"),
        "Int": (".0f", ""),
        "Angle": (".1f", "°"),
        "Acceleration": (".2f", "g"),
        "AngularVelocity": (".3f", "rad/s"),
    }

    # Per-item font scale for value text in PyQt item widgets.
    G_ITEM_VALUE_FONT_SCALE = {
        "Asc. / Dsc.": 0.8,
        "Battery": 0.6,
        "Wind Pwr. (C/T)": 0.8,
        "Wind Grade (C/T)": 0.8,
        "Wind Work (C/T)": 0.8,
        "Wind Asc. (C/T)": 0.8,
        "CPU_MEM": 0.8,
        "GYRO_X": 0.7,
        "GYRO_Y": 0.7,
        "GYRO_Z": 0.7,
        "Heading (S)": 0.5,
    }

    G_ITEM_DEF = {
        # integrated
        "Power": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["power"],
        ),
        "NP": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["normalized_power"],
        ),
        "Speed": (
            G_UNIT["Speed"],
            lambda self: self.sensor.values["integrated"]["speed"],
        ),
        "Dist.": (
            G_UNIT["Distance"],
            lambda self: self.sensor.values["integrated"]["distance"],
        ),
        "Distance": (
            G_UNIT["Distance"],
            lambda self: self.sensor.values["integrated"]["distance"],
        ),
        "Cad.": (
            G_UNIT["Cadence"],
            lambda self: self.sensor.values["integrated"]["cadence"],
        ),
        "HR": (
            G_UNIT["HeartRate"],
            lambda self: self.sensor.values["integrated"]["heart_rate"],
        ),
        "Work": (
            G_UNIT["Work"],
            lambda self: self.sensor.values["integrated"]["accumulated_power"],
        ),
        "W'bal": (
            G_UNIT["Work"],
            lambda self: self.sensor.values["integrated"]["w_prime_balance"],
        ),
        "W'bal(Norm)": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["integrated"]["w_prime_balance_normalized"],
        ),
        "TSS": ((".0f", ""), lambda self: self.sensor.values["integrated"]["tss"]),
        "Grade": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["integrated"]["grade"],
        ),
        "Grade(spd)": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["integrated"]["grade_spd"],
        ),
        "GlideRatio": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["integrated"]["glide_ratio"],
        ),
        "Temp": (
            G_UNIT["Temp"],
            lambda self: self.sensor.values["integrated"]["temperature"],
        ),
        # average_values
        "Power(3s)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["ave_power_3s"],
        ),
        "Power (3S / NP)": (
            ((G_UNIT["Power"], G_UNIT["Power"]), ""),
            lambda self: (
                self.sensor.values["integrated"]["ave_power_3s"],
                self.sensor.values["integrated"]["normalized_power"],
            ),
        ),
        "Power(30s)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["ave_power_30s"],
        ),
        "Power(60s)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["ave_power_60s"],
        ),
        "Wind": (
            (((".0f", "°"), G_UNIT["Wind"]), ""),
            lambda self: (
                self.sensor.values["integrated"]["wind_direction"],
                self.sensor.values["integrated"]["wind_speed"],
            ),
        ),
        "HeadWind": (
            G_UNIT["Wind"],
            lambda self: self.sensor.values["integrated"]["headwind"],
        ),
        "Wind Pwr. (C/T)": (
            ((("+.0f", ""), ("+.0f", "")), "W"),
            lambda self: (
                self.sensor.values["integrated"]["wind_cost_power"],
                self.sensor.values["integrated"]["wind_power_delta"],
            ),
        ),
        "Wind Grade (C/T)": (
            ((("+.1f", ""), ("+.1f", "")), "%"),
            lambda self: (
                self.sensor.values["integrated"]["wind_cost_grade"],
                self.sensor.values["integrated"]["wind_grade"],
            ),
        ),
        "Wind Work (C/T)": (
            ((("+.0f", ""), ("+.0f", "")), "kJ"),
            lambda self: (
                (
                    self.sensor.values["integrated"]["wind_cost_work"]
                    if self.sensor.values["integrated"]["wind_cost_available"]
                    else float("nan")
                ),
                self.sensor.values["integrated"]["wind_work"],
            ),
        ),
        "Wind Asc. (C/T)": (
            ((("+.0f", ""), ("+.0f", "")), "m"),
            lambda self: (
                (
                    self.sensor.values["integrated"]["wind_cost_elevation"]
                    if self.sensor.values["integrated"]["wind_cost_available"]
                    else float("nan")
                ),
                self.sensor.values["integrated"]["wind_elevation"],
            ),
        ),
        "Wind Diff": (
            ("+.1f", "km/h"),
            lambda self: self.sensor.values["integrated"]["speed_impact"],
        ),
        "Wind Time": (
            ("signed_timer", ""),
            lambda self: self.sensor.values["integrated"]["wind_time"],
        ),
        # GPS raw
        "Latitude": (G_UNIT["Position"], lambda self: self.sensor.values["GPS"]["lat"]),
        "Longitude": (
            G_UNIT["Position"],
            lambda self: self.sensor.values["GPS"]["lon"],
        ),
        "Alt.(GPS)": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["GPS"]["alt"],
        ),
        "Speed(GPS)": (
            G_UNIT["Speed"],
            lambda self: self.sensor.values["GPS"]["speed"],
        ),
        "Dist.(GPS)": (
            G_UNIT["Distance"],
            lambda self: self.sensor.values["GPS"]["distance"],
        ),
        "Heading_RAW(GPS)": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["GPS"]["heading_gps_deg"],
        ),
        "Heading(GPS)": (
            G_UNIT["Heading"],
            lambda self: self.sensor.values["GPS"]["heading_gps_deg"],
        ),
        "Satellites": (
            G_UNIT["String"],
            lambda self: self.sensor.values["GPS"]["used_sats_str"],
        ),
        "Error(x)": (
            G_UNIT["GPS_error"],
            lambda self: self.sensor.values["GPS"]["epx"],
        ),
        "Error(y)": (
            G_UNIT["GPS_error"],
            lambda self: self.sensor.values["GPS"]["epy"],
        ),
        "Error(alt)": (
            G_UNIT["GPS_error"],
            lambda self: self.sensor.values["GPS"]["epv"],
        ),
        "PDOP": (G_UNIT["GPS_DOP"], lambda self: self.sensor.values["GPS"]["pdop"]),
        "HDOP": (G_UNIT["GPS_DOP"], lambda self: self.sensor.values["GPS"]["hdop"]),
        "VDOP": (G_UNIT["GPS_DOP"], lambda self: self.sensor.values["GPS"]["vdop"]),
        "GPSTime": (
            G_UNIT["String"],
            lambda self: self.sensor.values["GPS"]["utctime"],
        ),
        "GPS Fix": (("d", ""), lambda self: self.sensor.values["GPS"]["mode"]),
        "Course Dist.": (
            G_UNIT["Distance"],
            lambda self: self.course.index.distance,
        ),
        # ANT+ raw
        "HR(ANT+)": (
            G_UNIT["HeartRate"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("HR")][
                "heart_rate"
            ],
        ),
        "Speed(ANT+)": (
            G_UNIT["Speed"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("SPD")][
                "speed"
            ],
        ),
        "Dist.(ANT+)": (
            G_UNIT["Distance"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("SPD")][
                "distance"
            ],
        ),
        "Cad.(ANT+)": (
            G_UNIT["Cadence"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("CDC")][
                "cadence"
            ],
        ),
        # get from sensor as powermeter pairing
        # (cannot get from other pairing not including power sensor pairing)
        "Power16(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["power"],
        ),
        "Power16s(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["power_16_simple"],
        ),
        "Cad.16(ANT+)": (
            G_UNIT["Cadence"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["cadence"],
        ),
        "Work16(ANT+)": (
            G_UNIT["Work"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["accumulated_power"],
        ),
        "NP16(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["normalized_power"],
        ),
        "Power R(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["power_r"],
        ),
        "Power L(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["power_l"],
        ),
        "Balance(ANT+)": (
            G_UNIT["String"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x10
            ]["lr_balance"],
        ),
        "Power17(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x11
            ]["power"],
        ),
        "Speed17(ANT+)": (
            G_UNIT["Speed"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x11
            ]["speed"],
        ),
        "Dist.17(ANT+)": (
            G_UNIT["Distance"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x11
            ]["distance"],
        ),
        "Work17(ANT+)": (
            G_UNIT["Work"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x11
            ]["accumulated_power"],
        ),
        "NP17(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["normalized_power"],
        ),
        "Power18(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x12
            ]["power"],
        ),
        "Cad.18(ANT+)": (
            G_UNIT["Cadence"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x12
            ]["cadence"],
        ),
        "Work18(ANT+)": (
            G_UNIT["Work"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x12
            ]["accumulated_power"],
        ),
        "NP18(ANT+)": (
            G_UNIT["Power"],
            lambda self: self.sensor.values["integrated"]["normalized_power"],
        ),
        "Torque Ef.(ANT+)": (
            G_UNIT["String"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x13
            ]["torque_eff"],
        ),
        "Pedal Sm.(ANT+)": (
            G_UNIT["String"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("PWR")][
                0x13
            ]["pedal_sm"],
        ),
        "Light(ANT+)": (
            G_UNIT["String"],
            lambda self: self.sensor.values["ANT+"][self.config.get_ant_id_type("LGT")][
                "light_mode"
            ],
        ),
        # ANT+ multi
        "PWR1": (G_UNIT["Power"], lambda self: None),
        "PWR2": (G_UNIT["Power"], lambda self: None),
        "PWR3": (G_UNIT["Power"], lambda self: None),
        "HR1": (G_UNIT["HeartRate"], lambda self: None),
        "HR2": (G_UNIT["HeartRate"], lambda self: None),
        "HR3": (G_UNIT["HeartRate"], lambda self: None),
        # Sensor raw
        "Temp_RAW(I2C)": (
            G_UNIT["Temp"],
            lambda self: self.sensor.values["I2C"]["temperature"],
        ),
        "Pressure": (
            ("4.0f", "hPa"),
            lambda self: self.sensor.values["I2C"]["pressure"],
        ),
        "Altitude": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["I2C"]["altitude"],
        ),
        "Humidity": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["I2C"]["humidity"],
        ),
        "D_INDEX": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["I2C"]["discomfort_index"],
        ),
        "Accum.Alt.": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["I2C"]["accumulated_altitude"],
        ),
        "Vert.Spd": (
            ("3.1f", "m/s"),
            lambda self: self.sensor.values["I2C"]["vertical_speed"],
        ),
        "Ascent": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["I2C"]["total_ascent"],
        ),
        "Descent": (
            G_UNIT["Altitude"],
            lambda self: self.sensor.values["I2C"]["total_descent"],
        ),
        "Asc. / Dsc.": (
            (((G_UNIT["Altitude"][0], ""), G_UNIT["Altitude"]), ""),
            lambda self: (
                self.sensor.values["I2C"]["total_ascent"],
                self.sensor.values["I2C"]["total_descent"],
            ),
        ),
        "Light": ((".0f", "lx"), lambda self: self.sensor.values["I2C"]["light"]),
        "Infrared": (G_UNIT["Int"], lambda self: self.sensor.values["I2C"]["infrared"]),
        "UVI": (G_UNIT["Int"], lambda self: self.sensor.values["I2C"]["uvi"]),
        "VOC_Index": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["I2C"]["voc_index"],
        ),
        "Raw_Gas": (G_UNIT["Int"], lambda self: self.sensor.values["I2C"]["raw_gas"]),
        "Battery": (
            (((".1f", "V"), ("z.0f", "mA")), ""),
            lambda self: (
                self.sensor.values["I2C"]["voltage_battery"],
                -1000 * self.sensor.values["I2C"]["current_battery"],
            ),
        ),
        "Motion": (("1.1f", ""), lambda self: self.sensor.values["I2C"]["motion"]),
        "M_Stat": (("1.1f", ""), lambda self: self.sensor.sensor_i2c.motion_for_display),
        "Any Motion": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["I2C"]["any_motion"],
        ),
        "No Motion": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["I2C"]["no_motion"],
        ),
        "ACC_X": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc"][0],
        ),
        "ACC_Y": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc"][1],
        ),
        "ACC_Z": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc"][2],
        ),
        "ACC_RAW_X": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc_raw"][0],
        ),
        "ACC_RAW_Y": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc_raw"][1],
        ),
        "ACC_RAW_Z": (
            G_UNIT["Acceleration"],
            lambda self: self.sensor.values["I2C"]["acc_raw"][2],
        ),
        "GYRO_X": (
            G_UNIT["AngularVelocity"],
            lambda self: self.sensor.values["I2C"]["gyro_raw"][0],
        ),
        "GYRO_Y": (
            G_UNIT["AngularVelocity"],
            lambda self: self.sensor.values["I2C"]["gyro_raw"][1],
        ),
        "GYRO_Z": (
            G_UNIT["AngularVelocity"],
            lambda self: self.sensor.values["I2C"]["gyro_raw"][2],
        ),
        "MAG_X": (("1.1f", ""), lambda self: self.sensor.values["I2C"]["mag"][0]),
        "MAG_Y": (("1.1f", ""), lambda self: self.sensor.values["I2C"]["mag"][1]),
        "MAG_Z": (("1.1f", ""), lambda self: self.sensor.values["I2C"]["mag"][2]),
        "Heading": (
            G_UNIT["Heading"],
            lambda self: self.sensor.values["integrated"]["heading_deg"],
        ),
        "Heading (S)": (
            G_UNIT["String"],
            lambda self: self.sensor.values["integrated"]["heading_source"],
        ),
        "Heading(RV)": (
            G_UNIT["Angle"],
            _rotation_value("rotation_vector", "azimuth_deg"),
        ),
        "Heading(RV True)": (
            G_UNIT["Angle"],
            lambda self: self.sensor.values["I2C"].get(
                "heading_rotation_vector_true_deg", np.nan
            ),
        ),
        "Yaw(GRV)": (
            G_UNIT["Angle"],
            _rotation_value("game_rotation_vector", "azimuth_deg"),
        ),
        "Pitch(RV)": (
            G_UNIT["Angle"],
            _rotation_value("rotation_vector", "pitch_deg"),
        ),
        "Roll(RV)": (
            G_UNIT["Angle"],
            _rotation_value("rotation_vector", "roll_deg"),
        ),
        "Pitch(GRV)": (
            G_UNIT["Angle"],
            _rotation_value("game_rotation_vector", "pitch_deg"),
        ),
        "Roll(GRV)": (
            G_UNIT["Angle"],
            _rotation_value("game_rotation_vector", "roll_deg"),
        ),
        "Heading_Raw(I2C)": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["integrated"]["heading_magnetic_raw_deg"],
        ),
        "Heading_Tilt": (
            G_UNIT["Int"],
            lambda self: self.sensor.values["integrated"]["heading_magnetic_deg"],
        ),
        "Heading (C)": (
            G_UNIT["Angle"],
            lambda self: self.sensor.values["integrated"][
                "heading_magnetic_deg"
            ],
        ),
        "Pitch": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["I2C"]["grade_pitch"],
        ),
        "Pitch_Fixed": (
            G_UNIT["Int"],
            lambda self: int(180 / 3.1415 * self.sensor.values["I2C"]["fixed_pitch"]),
        ),
        "Roll_Fixed": (
            G_UNIT["Int"],
            lambda self: int(180 / 3.1415 * self.sensor.values["I2C"]["fixed_roll"]),
        ),
        "Pitch_Raw": (
            G_UNIT["Angle"],
            lambda self: np.degrees(self.sensor.values["I2C"]["pitch"]),
        ),
        "Roll_Raw": (
            G_UNIT["Angle"],
            lambda self: np.degrees(self.sensor.values["I2C"]["roll"]),
        ),
        "Grade(pitch)": (
            G_UNIT["Percent"],
            lambda self: self.sensor.values["I2C"]["grade_pitch"],
        ),
        # General
        "Timer": (("timer", ""), lambda self: self.logger.values["count"]),
        "LapTime": (("timer", ""), lambda self: self.logger.values["count_lap"]),
        "Lap": (("d", ""), lambda self: self.logger.values["lap"]),
        "Time": (("time", ""), lambda self: 0),
        "ElapsedTime": (("timer", ""), lambda self: self.logger.values["elapsed_time"]),
        "GrossAveSPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.values["gross_ave_spd"],
        ),
        "GrossDiffTime": (
            G_UNIT["String"],
            lambda self: self.logger.values["gross_diff_time"],
        ),
        "CPU_MEM": (
            G_UNIT["String"],
            lambda self: self.sensor.values["integrated"]["CPU_MEM"],
        ),
        "Send Time": (
            G_UNIT["String"],
            lambda self: self.sensor.values["integrated"]["send_time"],
        ),
        # Statistics
        # Pre Lap Average or total
        "PLap HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["heart_rate"],
        ),
        "PLap CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["cadence"],
        ),
        "PLap DIST": (
            G_UNIT["Distance"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["distance"],
        ),
        "PLap SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["speed"],
        ),
        "PLap PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["power"],
        ),
        "PLap WRK": (
            G_UNIT["Work"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["accumulated_power"],
        ),
        "PLap ASC": (
            G_UNIT["Altitude"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["total_ascent"],
        ),
        "PLap DSC": (
            G_UNIT["Altitude"],
            lambda self: self.logger.record_stats["pre_lap_avg"]["total_descent"],
        ),
        # Lap Average or total
        "Lap HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["lap_avg"]["heart_rate"],
        ),
        "Lap CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["lap_avg"]["cadence"],
        ),
        "Lap DIST": (
            G_UNIT["Distance"],
            lambda self: self.logger.record_stats["lap_avg"]["distance"],
        ),
        "Lap SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["lap_avg"]["speed"],
        ),
        "Lap PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["lap_avg"]["power"],
        ),
        "Lap WRK": (
            G_UNIT["Work"],
            lambda self: self.logger.record_stats["lap_avg"]["accumulated_power"],
        ),
        "Lap ASC": (
            G_UNIT["Altitude"],
            lambda self: self.logger.record_stats["lap_avg"]["total_ascent"],
        ),
        "Lap DSC": (
            G_UNIT["Altitude"],
            lambda self: self.logger.record_stats["lap_avg"]["total_descent"],
        ),
        # Entire Average
        "Ave HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["entire_avg"]["heart_rate"],
        ),
        "Ave CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["entire_avg"]["cadence"],
        ),
        "Ave SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["entire_avg"]["speed"],
        ),
        "Ave PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["entire_avg"]["power"],
        ),
        # Max
        "Max HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["entire_max"]["heart_rate"],
        ),
        "Max CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["entire_max"]["cadence"],
        ),
        "Max SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["entire_max"]["speed"],
        ),
        "Max PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["entire_max"]["power"],
        ),
        "LMax HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["lap_max"]["heart_rate"],
        ),
        "LMax CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["lap_max"]["cadence"],
        ),
        "LMax SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["lap_max"]["speed"],
        ),
        "LMax PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["lap_max"]["power"],
        ),
        "PLMax HR": (
            G_UNIT["HeartRate"],
            lambda self: self.logger.record_stats["pre_lap_max"]["heart_rate"],
        ),
        "PLMax CAD": (
            G_UNIT["Cadence"],
            lambda self: self.logger.record_stats["pre_lap_max"]["cadence"],
        ),
        "PLMax SPD": (
            G_UNIT["Speed"],
            lambda self: self.logger.record_stats["pre_lap_max"]["speed"],
        ),
        "PLMax PWR": (
            G_UNIT["Power"],
            lambda self: self.logger.record_stats["pre_lap_max"]["power"],
        ),
    }

    def __init__(self, layout_file):
        self.layout = {}

        try:
            with open(layout_file) as file:
                text = file.read()
                self.layout = yaml.safe_load(text)
        except FileNotFoundError:
            pass

    def format_text(
        self,
        name,
        value,
        G_STOPWATCH_STATUS,
        itemformat,
        unit_template=" {}",
    ):
        if isinstance(itemformat, tuple):
            return " / ".join(
                self.format_text(name, item, G_STOPWATCH_STATUS, item_format)
                + (unit_template.format(unit) if unit else "")
                for item, (item_format, unit) in zip(value, itemformat)
            )

        text = "-"
        if value is None:
            pass
        elif isinstance(value, str):
            text = value
        elif np.isnan(value):
            pass
        elif name == "Wind Diff" or name.startswith("Speed") or "SPD" in name:
            text = f"{(value * 3.6):{itemformat}}"  # m/s to km/h
        elif "Dist" in name or "DIST" in name:
            text = f"{(value / 1000):{itemformat}}"  # m to km
        elif "Work" in name or "WRK" in name:
            text = f"{(value / 1000):{itemformat}}"  # j to kj
        elif ("Grade" in name or "Glide" in name) and G_STOPWATCH_STATUS != "START":
            text = "-"
        elif itemformat in ("timer", "signed_timer"):
            seconds = int(round(abs(value)))
            if seconds < 3600:
                text = f"{seconds // 60:02d}:{seconds % 60:02d}"
            else:
                text = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"
            if itemformat == "signed_timer":
                text = ("+" if value >= 0 else "-") + text
        elif itemformat == "time":
            text = time.strftime("%H:%M")
        elif itemformat == "heading":
            text = get_heading_str(value)
        else:
            text = f"{value:{itemformat}}"

        return text
