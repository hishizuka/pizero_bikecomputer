import configparser
import json
import os
import tempfile
import threading

import numpy as np

from modules.app_logger import app_logger
from modules.board_config import BoardType, IMUAxisPreset, get_board_preset


_IMU_AXIS_GROUPS = {
    "acc_gyro": ("", "G_IMU_AXIS_SWAP_XY", "G_IMU_AXIS_CONVERSION"),
    "mag": ("mag_", "G_IMU_MAG_AXIS_SWAP_XY", "G_IMU_MAG_AXIS_CONVERSION"),
}


class Setting:
    config = None
    config_parser = None

    # config file (store user specified values. readable and editable.)
    config_file = "setting.conf"
    G_ANT_NETWORK_KEY_FIELDS = ("NETWORK_KEY", "PUBLIC_NETWORK_KEY")

    def __init__(self, config):
        self.config = config
        self.config_parser = configparser.ConfigParser()
        self._write_lock = threading.Lock()
        self.rpi_ble_tunnel_error = None
        self._rpi_ble_tunnel_invalid = {}

        if os.path.exists(self.config_file):
            self.read()

    def read(self):
        self.config_parser.read(self.config_file)

        if "RPI_BLE_TUNNEL" in self.config_parser:
            section = self.config_parser["RPI_BLE_TUNNEL"]
            for key in self.config.G_RPI_BLE_TUNNEL:
                if key not in section:
                    continue
                raw = section[key]
                if raw.lower() not in ("true", "false"):
                    self._rpi_ble_tunnel_invalid[key] = raw
                    self.rpi_ble_tunnel_error = (
                        f"Invalid rpi-ble-tunnel setting: {key}={raw}"
                    )
                    app_logger.error(self.rpi_ble_tunnel_error)
                else:
                    self.config.G_RPI_BLE_TUNNEL[key] = raw.lower() == "true"

        if "GENERAL" in self.config_parser:
            c = self.config_parser["GENERAL"]
            if "BOARD" in c:
                try:
                    self.config.G_BOARD_TYPE = BoardType(c["BOARD"].strip().lower())
                except ValueError:
                    app_logger.warning(
                        f"Unknown board preset in setting.conf: {c['BOARD']!r}"
                    )
            if "DISPLAY" in c:
                # store temporary
                self.config.G_DISPLAY = c["DISPLAY"]
            if "LANG" in c:
                self.config.G_LANG = c["LANG"].upper()
            if "FONT_FILE" in c:
                self.config.G_FONT_FILE = c["FONT_FILE"]
            if "FONT_WEIGHT" in c:
                self.config.G_FONT_WEIGHT = c.getint("FONT_WEIGHT")
            if "AUTO_WIFI_OFF" in c:
                self.config.G_AUTO_WIFI_OFF = c.getboolean("AUTO_WIFI_OFF")

        if "BT" in self.config_parser:
            c = self.config_parser["BT"]
            if "BT_PAN_DEVICE" in c:
                self.config.G_BT_PAN_DEVICE = c["BT_PAN_DEVICE"]
            if "AUTO_BT_TETHERING" in c:
                self.config.G_AUTO_BT_TETHERING = c.getboolean("AUTO_BT_TETHERING")
            if "GADGETBRIDGE_STATUS" in c:
                self.config.G_GADGETBRIDGE["STATUS"] = c.getboolean(
                    "GADGETBRIDGE_STATUS"
                )
            if "GADGETBRIDGE_USE_GPS" in c:
                self.config.G_GADGETBRIDGE["USE_GPS"] = c.getboolean(
                    "GADGETBRIDGE_USE_GPS"
                )

        if "MAP_AND_DATA" in self.config_parser:
            c = self.config_parser["MAP_AND_DATA"]
            if "MAP" in c:
                self.config.G_MAP = c["MAP"]
            course_traffic_side = c.get(
                "COURSE_TRAFFIC_SIDE", self.config.G_COURSE_TRAFFIC_SIDE
            ).upper()
            if course_traffic_side in ("LEFT", "RIGHT", "NONE"):
                self.config.G_COURSE_TRAFFIC_SIDE = course_traffic_side
            else:
                app_logger.warning(
                    f"Unknown course traffic side in setting.conf: {course_traffic_side!r}"
                )
            if "USE_HEATMAP_OVERLAY_MAP" in c:
                self.config.G_USE_HEATMAP_OVERLAY_MAP = c.getboolean(
                    "USE_HEATMAP_OVERLAY_MAP"
                )
            if "HEATMAP_OVERLAY_MAP" in c:
                self.config.G_HEATMAP_OVERLAY_MAP = c["HEATMAP_OVERLAY_MAP"]
            if "USE_RAIN_OVERLAY_MAP" in c:
                self.config.G_USE_RAIN_OVERLAY_MAP = c.getboolean(
                    "USE_RAIN_OVERLAY_MAP"
                )
            if "RAIN_OVERLAY_MAP" in c:
                self.config.G_RAIN_OVERLAY_MAP = c["RAIN_OVERLAY_MAP"]
            if "RAIN_ALERT" in c:
                self.config.G_RAIN_ALERT = c.getboolean("RAIN_ALERT")
            if "USE_WIND_OVERLAY_MAP" in c:
                self.config.G_USE_WIND_OVERLAY_MAP = c.getboolean(
                    "USE_WIND_OVERLAY_MAP"
                )
            if "WIND_OVERLAY_MAP" in c:
                self.config.G_WIND_OVERLAY_MAP = c["WIND_OVERLAY_MAP"]
            if "USE_WIND_DATA_SOURCE" in c:
                self.config.G_USE_WIND_DATA_SOURCE = c.getboolean(
                    "USE_WIND_DATA_SOURCE"
                )
            if "WIND_DATA_SOURCE" in c:
                self.config.G_WIND_DATA_SOURCE = c["WIND_DATA_SOURCE"]
            if "USE_COURSE_WEATHER" in c:
                self.config.G_USE_COURSE_WEATHER = c.getboolean("USE_COURSE_WEATHER")
            if "COURSE_WEATHER_DATA_SOURCE" in c:
                self.config.G_COURSE_WEATHER_DATA_SOURCE = c[
                    "COURSE_WEATHER_DATA_SOURCE"
                ]
            if "USE_DEM_TILE" in c:
                self.config.G_USE_DEM_TILE = c.getboolean("USE_DEM_TILE")
            if "DEM_MAP" in c:
                self.config.G_DEM_MAP = c["DEM_MAP"]

        if "PROFILE" in self.config_parser:
            c = self.config_parser["PROFILE"]
            if "CP" in c:
                self.config.G_POWER_CP = int(c["CP"])
            if "W_PRIME" in c:
                self.config.G_POWER_W_PRIME = int(c["W_PRIME"])
            if "CDA" in c:
                self.config.G_POWER_CDA = float(c["CDA"])
            if "TOTAL_WEIGHT" in c:
                self.config.G_POWER_TOTAL_WEIGHT = float(c["TOTAL_WEIGHT"])
            if "CRR" in c:
                self.config.G_POWER_CRR = float(c["CRR"])

        if "SENSOR_ANT" in self.config_parser:
            c = self.config_parser["SENSOR_ANT"]
            if "STATUS" in c:
                self.config.G_ANT["STATUS"] = c.getboolean("STATUS")
            for name in self.G_ANT_NETWORK_KEY_FIELDS:
                raw_key = c.get(f"ANT_{name}", "", raw=True)
                try:
                    if "," in raw_key:
                        parts = [part.strip().lower() for part in raw_key.split(",")]
                        if any(
                            len(part) != 4 or not part.startswith("0x")
                            for part in parts
                        ):
                            raise ValueError
                        raw_key = " ".join(part[2:] for part in parts)
                    network_key = bytes.fromhex(raw_key)
                    if len(network_key) not in (0, 8):
                        raise ValueError
                except ValueError:
                    app_logger.warning(
                        "Invalid [SENSOR_ANT] ant_%s: expected 8 hexadecimal bytes",
                        name.lower(),
                    )
                    network_key = b""
                self.config.G_ANT[name] = network_key

        if "SENSOR_BLE" in self.config_parser:
            c = self.config_parser["SENSOR_BLE"]
            if "USE_INTERNAL" in c:
                self.config.G_BLE["USE_INTERNAL"] = c.getboolean("USE_INTERNAL")
            if "USE_EXTERNAL" in c:
                self.config.G_BLE["USE_EXTERNAL"] = c.getboolean("USE_EXTERNAL")

        for role in self.config.G_SENSOR_ROLE_ORDER:
            self.config.clear_sensor(role)
            section = f"SENSOR_{role}"
            if section not in self.config_parser:
                continue
            c = self.config_parser[section]

            if role == "SPD":
                if "AUTOSTOP_STATUS" in c:
                    self.config.G_AUTOSTOP_STATUS = c.getboolean("AUTOSTOP_STATUS")
                if "AUTOSTOP_CUTOFF" in c:
                    self.config.G_AUTOSTOP_CUTOFF = int(c["AUTOSTOP_CUTOFF"]) / 3.6
                    self.config.G_GPS_SPEED_CUTOFF = self.config.G_AUTOSTOP_CUTOFF
                if "WHEEL_CIRCUMFERENCE" in c:
                    self.config.G_WHEEL_CIRCUMFERENCE = (
                        int(c["WHEEL_CIRCUMFERENCE"]) / 1000
                    )
                if "WHEEL_CIRCUMFERENCE_AUTO" in c:
                    self.config.G_WHEEL_CIRCUMFERENCE_AUTO = c.getboolean(
                        "WHEEL_CIRCUMFERENCE_AUTO"
                    )
                if "GROSS_AVE_SPEED" in c:
                    self.config.G_GROSS_AVE_SPEED = int(c["GROSS_AVE_SPEED"])
            elif role == "LGT" and "AUTO_LIGHT" in c:
                self.config.G_AUTO_LIGHT = c.getboolean("AUTO_LIGHT")

            try:
                use_ant = c.getboolean("USE_ANT", fallback=False)
                use_ble = c.getboolean("USE_BLE", fallback=False)
            except ValueError as exc:
                app_logger.warning(f"Invalid {role} sensor selection: {exc}")
                continue
            if use_ant and use_ble:
                app_logger.warning(
                    f"Invalid {role} sensor selection: "
                    "USE_ANT and USE_BLE are both True"
                )
                continue
            if not use_ant and not use_ble:
                continue

            identifier = c.get("ID", "").strip()
            try:
                if use_ant:
                    sensor_type = int(c.get("TYPE", ""), 0)
                    self.config.set_sensor(
                        role,
                        self.config.SENSOR_PROTOCOL_ANT,
                        int(identifier, 0),
                        sensor_type,
                    )
                else:
                    self.config.set_sensor(
                        role,
                        self.config.SENSOR_PROTOCOL_BLE,
                        identifier,
                    )
            except (TypeError, ValueError) as exc:
                app_logger.warning(f"Invalid {role} sensor setting: {exc}")
                self.config.clear_sensor(role)

        if "SENSOR_IMU" in self.config_parser:
            c = self.config_parser["SENSOR_IMU"]
            self.read_imu_axes()
            if "MAG_DECLINATION" in c:
                self.config.G_IMU_MAG_DECLINATION = int(c["MAG_DECLINATION"])

        if "DISPLAY_PARAM" in self.config_parser:
            c = self.config_parser["DISPLAY_PARAM"]
            if "SPI_CLOCK" in c:
                self.config.G_DISPLAY_PARAM["SPI_CLOCK"] = int(c["SPI_CLOCK"])
            if "USE_QML_OPENGL_RENDERER" in c:
                self.config.G_USE_QML_OPENGL_RENDERER = c.getboolean(
                    "USE_QML_OPENGL_RENDERER"
                )
            if "USE_PYQT_GPU_MAP_PRESENTER" in c:
                self.config.G_USE_PYQT_GPU_MAP_PRESENTER = c.getboolean(
                    "USE_PYQT_GPU_MAP_PRESENTER"
                )
            if "USE_AUTO_BACKLIGHT" in c:
                self.config.G_USE_AUTO_BACKLIGHT = c.getboolean("USE_AUTO_BACKLIGHT")
            if "MANUAL_BACKLIGHT_BRIGHTNESS" in c:
                self.config.G_MANUAL_BACKLIGHT_BRIGHTNESS = int(
                    c["MANUAL_BACKLIGHT_BRIGHTNESS"]
                )
            for colors in (2, 8, 64):
                key = f"DITHERING_{colors}"
                if key in c:
                    self.config.G_DISPLAY_DITHERING[colors] = c[key]
            if BoardType(self.config.G_BOARD_TYPE) == BoardType.AUTO:
                if "USE_BACKLIGHT" in c:
                    self.config.G_DISPLAY_PARAM["USE_BACKLIGHT"] = c.getboolean(
                        "USE_BACKLIGHT"
                    )
                if "AUTO_BACKLIGHT_CUTOFF" in c:
                    self.config.G_AUTO_BACKLIGHT_CUTOFF = int(
                        c["AUTO_BACKLIGHT_CUTOFF"]
                    )

        if "GPSD_UBLOX_PARAM" in self.config_parser:
            c = self.config_parser["GPSD_UBLOX_PARAM"]
            assistnow = self.config.G_GPS_UBLOX["ASSISTNOW"]
            if "ASSISTNOW_STATUS" in c:
                assistnow["STATUS"] = c.getboolean("ASSISTNOW_STATUS")
            if "ASSISTNOW_ZTP_TOKEN" in c:
                assistnow["ZTP_TOKEN"] = c["ASSISTNOW_ZTP_TOKEN"]
            if "USE_POWER_SAVE" in c:
                self.config.G_GPS_UBLOX["POWER_SAVE"] = c.getboolean("USE_POWER_SAVE")

        if "GPS_QZSS_DCR" in self.config_parser:
            c = self.config_parser["GPS_QZSS_DCR"]
            if "STATUS" in c:
                self.config.G_GPS_QZSS_DCR["STATUS"] = c.getboolean("STATUS")
            if "POPUP_DISTANCE_KM" in c:
                self.config.G_GPS_QZSS_DCR["POPUP_DISTANCE_KM"] = c.getfloat(
                    "POPUP_DISTANCE_KM"
                )

        if "STRAVA_API" in self.config_parser:
            for k in self.config.G_STRAVA_API.keys():
                if k in self.config_parser["STRAVA_API"]:
                    self.config.G_STRAVA_API[k] = self.config_parser["STRAVA_API"][k]

        if "STRAVA_COOKIE" in self.config_parser:
            for k in self.config.G_STRAVA_COOKIE.keys():
                if k in self.config_parser["STRAVA_COOKIE"]:
                    self.config.G_STRAVA_COOKIE[k] = self.config_parser[
                        "STRAVA_COOKIE"
                    ][k]

        api_sections = (
            ("GOOGLE_ROUTES_API", self.config.G_GOOGLE_ROUTES_API),
            ("RIDEWITHGPS_API", self.config.G_RIDEWITHGPS_API),
            ("THINGSBOARD_API", self.config.G_THINGSBOARD_API),
        )
        for section_name, config in api_sections:
            if section_name not in self.config_parser:
                continue

            c = self.config_parser[section_name]
            for k in config.keys():
                if k not in c:
                    continue
                if k == "STATUS":
                    config[k] = c.getboolean(k)
                elif isinstance(config[k], str):
                    config[k] = c[k]
            if config["TOKEN"] != "":
                config["HAVE_API_TOKEN"] = True

        if "GARMINCONNECT_API" in self.config_parser:
            c = self.config_parser["GARMINCONNECT_API"]
            for k in self.config.G_GARMINCONNECT_API.keys():
                if k in self.config_parser["GARMINCONNECT_API"]:
                    if isinstance(self.config.G_GARMINCONNECT_API[k], bool):
                        self.config.G_GARMINCONNECT_API[k] = c.getboolean(k)
                    else:
                        self.config.G_GARMINCONNECT_API[k] = c[k]

        if "AUTO_UPLOAD" in self.config_parser:
            c = self.config_parser["AUTO_UPLOAD"]
            if "STATUS" in c:
                self.config.G_AUTO_UPLOAD = c.getboolean("STATUS")
            for service in self.config.G_AUTO_UPLOAD_SERVICE:
                if service in c:
                    self.config.G_AUTO_UPLOAD_SERVICE[service] = c.getboolean(service)

    def read_imu_axes(self):
        if "SENSOR_IMU" not in self.config_parser:
            return
        section = self.config_parser["SENSOR_IMU"]
        for prefix, swap_attr, conversion_attr in _IMU_AXIS_GROUPS.values():
            swap = getattr(self.config, swap_attr).copy()
            conversion = getattr(self.config, conversion_attr).copy()
            swap["STATUS"] = section.getboolean(
                prefix + "axis_swap_xy_status", fallback=swap["STATUS"]
            )
            conversion["STATUS"] = section.getboolean(
                prefix + "axis_conversion_status", fallback=conversion["STATUS"]
            )
            key = prefix + "axis_conversion_coef"
            if key in section:
                coef = np.array(json.loads(section[key]))
                if coef.shape == (3,) and np.all(np.isin(coef, (-1, 1))):
                    conversion["COEF"] = coef
            setattr(self.config, swap_attr, swap)
            setattr(self.config, conversion_attr, conversion)

    def write_imu_axes(self, changes):
        overrides = {}
        for group, matrix in changes.items():
            prefix, _, _ = _IMU_AXIS_GROUPS[group]
            signs = matrix.sum(axis=1).tolist()
            overrides.update({
                prefix + "axis_swap_xy_status": str(bool(matrix[0, 1])),
                prefix + "axis_conversion_status": str(signs != [1, 1, 1]),
                prefix + "axis_conversion_coef": str(signs),
            })
        with self._write_lock:
            previous = self.config_parser
            try:
                self._write_config(imu_axes=overrides)
            except OSError:
                self.config_parser = previous
                raise
            self.read_imu_axes()

    def write_config(self):
        with self._write_lock:
            self._write_config()

    def _write_config(self, *, imu_axes=None):
        # Rebuild from the supported schema so obsolete settings are dropped.
        explicit_imu_axes = (
            set(self.config_parser["SENSOR_IMU"])
            if "SENSOR_IMU" in self.config_parser else set()
        )
        self.config_parser = configparser.ConfigParser()

        self.config_parser["GENERAL"] = {}
        c = self.config_parser["GENERAL"]
        c["BOARD"] = BoardType(self.config.G_BOARD_TYPE).value
        c["DISPLAY"] = self.config.G_DISPLAY
        c["LANG"] = self.config.G_LANG
        c["FONT_FILE"] = self.config.G_FONT_FILE
        if self.config.G_FONT_WEIGHT is not None:
            c["FONT_WEIGHT"] = str(self.config.G_FONT_WEIGHT)
        c["AUTO_WIFI_OFF"] = str(self.config.G_AUTO_WIFI_OFF)

        self.config_parser["SENSOR_ANT"] = {
            f"ANT_{name}": ", ".join(
                f"0x{byte:02X}" for byte in self.config.G_ANT[name]
            )
            for name in self.G_ANT_NETWORK_KEY_FIELDS
        }
        if not self.config.G_DUMMY_OUTPUT:
            # Discovery may temporarily disable the transport before a dongle is present.
            ant = self.config.G_ANT
            self.config_parser["SENSOR_ANT"]["STATUS"] = str(
                ant.get("REQUESTED_STATUS", ant["STATUS"])
            )

            self.config_parser["SENSOR_BLE"] = {}
            c = self.config_parser["SENSOR_BLE"]
            c["USE_INTERNAL"] = str(self.config.G_BLE["USE_INTERNAL"])
            c["USE_EXTERNAL"] = str(self.config.G_BLE["USE_EXTERNAL"])

            for role in self.config.G_SENSOR_ROLE_ORDER:
                sensor = self.config.G_SENSORS[role]
                configured = self.config.is_sensor_configured(role)

                section = f"SENSOR_{role}"
                self.config_parser[section] = {}
                c = self.config_parser[section]
                use_ant = configured and self.config.sensor_uses(
                    role, self.config.SENSOR_PROTOCOL_ANT
                )
                use_ble = configured and self.config.sensor_uses(
                    role, self.config.SENSOR_PROTOCOL_BLE
                )
                c["USE_ANT"] = str(use_ant)
                c["USE_BLE"] = str(use_ble)
                if use_ant or use_ble:
                    c["ID"] = str(sensor["ID"])
                if use_ant:
                    c["TYPE"] = str(sensor["TYPE"])

                if role == "SPD":
                    c["WHEEL_CIRCUMFERENCE"] = str(
                        round(self.config.G_WHEEL_CIRCUMFERENCE * 1000)
                    )
                    c["WHEEL_CIRCUMFERENCE_AUTO"] = str(
                        self.config.G_WHEEL_CIRCUMFERENCE_AUTO
                    )
                    c["GROSS_AVE_SPEED"] = str(int(self.config.G_GROSS_AVE_SPEED))
                    c["AUTOSTOP_STATUS"] = str(self.config.G_AUTOSTOP_STATUS)
                    c["AUTOSTOP_CUTOFF"] = str(int(self.config.G_AUTOSTOP_CUTOFF * 3.6))
                elif role == "LGT":
                    c["AUTO_LIGHT"] = str(self.config.G_AUTO_LIGHT)

        self.config_parser["SENSOR_IMU"] = {}
        c = self.config_parser["SENSOR_IMU"]
        board_preset = get_board_preset(self.config.G_BOARD_TYPE)
        defaults = board_preset.imu_axis or IMUAxisPreset()
        for prefix, swap_attr, conversion_attr in _IMU_AXIS_GROUPS.values():
            swap = getattr(self.config, swap_attr)
            conversion = getattr(self.config, conversion_attr)
            for suffix, value in (
                ("axis_swap_xy_status", swap["STATUS"]),
                ("axis_conversion_status", conversion["STATUS"]),
                ("axis_conversion_coef", tuple(conversion["COEF"].tolist())),
            ):
                key = prefix + suffix
                if key in explicit_imu_axes or value != getattr(defaults, key):
                    c[key] = str(list(value) if isinstance(value, tuple) else value)
        if imu_axes:
            c.update(imu_axes)
        c["MAG_DECLINATION"] = str(int(self.config.G_IMU_MAG_DECLINATION))

        self.config_parser["BT"] = {}
        c = self.config_parser["BT"]
        c["BT_PAN_DEVICE"] = str(self.config.G_BT_PAN_DEVICE)
        c["AUTO_BT_TETHERING"] = str(self.config.G_AUTO_BT_TETHERING)
        c["GADGETBRIDGE_STATUS"] = str(self.config.G_GADGETBRIDGE["STATUS"])
        c["GADGETBRIDGE_USE_GPS"] = str(self.config.G_GADGETBRIDGE["USE_GPS"])

        self.config_parser["RPI_BLE_TUNNEL"] = {
            key: self._rpi_ble_tunnel_invalid.get(key, str(value))
            for key, value in self.config.G_RPI_BLE_TUNNEL.items()
        }

        self.config_parser["MAP_AND_DATA"] = {}
        c = self.config_parser["MAP_AND_DATA"]
        c["MAP"] = self.config.G_MAP
        c["COURSE_TRAFFIC_SIDE"] = self.config.G_COURSE_TRAFFIC_SIDE
        c["USE_HEATMAP_OVERLAY_MAP"] = str(self.config.G_USE_HEATMAP_OVERLAY_MAP)
        c["HEATMAP_OVERLAY_MAP"] = self.config.G_HEATMAP_OVERLAY_MAP
        c["USE_RAIN_OVERLAY_MAP"] = str(self.config.G_USE_RAIN_OVERLAY_MAP)
        c["RAIN_OVERLAY_MAP"] = self.config.G_RAIN_OVERLAY_MAP
        c["RAIN_ALERT"] = str(self.config.G_RAIN_ALERT)
        c["USE_WIND_OVERLAY_MAP"] = str(self.config.G_USE_WIND_OVERLAY_MAP)
        c["WIND_OVERLAY_MAP"] = self.config.G_WIND_OVERLAY_MAP
        c["USE_WIND_DATA_SOURCE"] = str(self.config.G_USE_WIND_DATA_SOURCE)
        c["WIND_DATA_SOURCE"] = self.config.G_WIND_DATA_SOURCE
        c["USE_COURSE_WEATHER"] = str(self.config.G_USE_COURSE_WEATHER)
        c["COURSE_WEATHER_DATA_SOURCE"] = self.config.G_COURSE_WEATHER_DATA_SOURCE
        c["USE_DEM_TILE"] = str(self.config.G_USE_DEM_TILE)
        c["DEM_MAP"] = self.config.G_DEM_MAP

        self.config_parser["PROFILE"] = {}
        c = self.config_parser["PROFILE"]
        c["CP"] = str(int(self.config.G_POWER_CP))
        c["W_PRIME"] = str(int(self.config.G_POWER_W_PRIME))
        c["CDA"] = str(self.config.G_POWER_CDA)
        c["TOTAL_WEIGHT"] = str(self.config.G_POWER_TOTAL_WEIGHT)
        c["CRR"] = str(self.config.G_POWER_CRR)

        self.config_parser["DISPLAY_PARAM"] = {}
        c = self.config_parser["DISPLAY_PARAM"]
        display = board_preset.display
        c["SPI_CLOCK"] = str(int(self.config.G_DISPLAY_PARAM["SPI_CLOCK"]))
        c["USE_QML_OPENGL_RENDERER"] = str(self.config.G_USE_QML_OPENGL_RENDERER)
        c["USE_PYQT_GPU_MAP_PRESENTER"] = str(self.config.G_USE_PYQT_GPU_MAP_PRESENTER)
        c["USE_AUTO_BACKLIGHT"] = str(self.config.G_USE_AUTO_BACKLIGHT)
        manual_brightness = self.config.G_MANUAL_BACKLIGHT_BRIGHTNESS
        if manual_brightness is not None:
            c["MANUAL_BACKLIGHT_BRIGHTNESS"] = str(int(manual_brightness))
        for colors, mode in self.config.G_DISPLAY_DITHERING.items():
            if mode is not None:
                c[f"DITHERING_{colors}"] = mode
        if display is None:
            c["USE_BACKLIGHT"] = str(self.config.G_DISPLAY_PARAM["USE_BACKLIGHT"])
            c["AUTO_BACKLIGHT_CUTOFF"] = str(int(self.config.G_AUTO_BACKLIGHT_CUTOFF))
        else:
            c["USE_BACKLIGHT"] = str(display.use_backlight)
            c["AUTO_BACKLIGHT_CUTOFF"] = str(display.auto_backlight_cutoff)

        self.config_parser["GPSD_UBLOX_PARAM"] = {}
        c = self.config_parser["GPSD_UBLOX_PARAM"]
        c["assistnow_status"] = str(self.config.G_GPS_UBLOX["ASSISTNOW"]["STATUS"])
        c["assistnow_ztp_token"] = self.config.G_GPS_UBLOX["ASSISTNOW"]["ZTP_TOKEN"]
        c["use_power_save"] = str(self.config.G_GPS_UBLOX["POWER_SAVE"])
        self.config_parser["GPS_QZSS_DCR"] = {
            "status": str(self.config.G_GPS_QZSS_DCR["STATUS"]),
            "popup_distance_km": str(self.config.G_GPS_QZSS_DCR["POPUP_DISTANCE_KM"]),
        }

        self.config_parser["STRAVA_API"] = {}
        for k in self.config.G_STRAVA_API.keys():
            self.config_parser["STRAVA_API"][k] = self.config.G_STRAVA_API[k]

        self.config_parser["STRAVA_COOKIE"] = {}
        for k in self.config.G_STRAVA_COOKIE.keys():
            self.config_parser["STRAVA_COOKIE"][k] = self.config.G_STRAVA_COOKIE[k]

        api_sections = (
            ("GOOGLE_ROUTES_API", self.config.G_GOOGLE_ROUTES_API),
            ("RIDEWITHGPS_API", self.config.G_RIDEWITHGPS_API),
            ("THINGSBOARD_API", self.config.G_THINGSBOARD_API),
        )
        for section_name, config in api_sections:
            self.config_parser[section_name] = {}
            self.config_parser[section_name]["TOKEN"] = config["TOKEN"]
            if section_name == "RIDEWITHGPS_API":
                self.config_parser[section_name]["APIKEY"] = config["APIKEY"]
            if section_name == "THINGSBOARD_API":
                self.config_parser[section_name]["SERVER"] = config["SERVER"]
                self.config_parser[section_name]["STATUS"] = str(config["STATUS"])

        self.config_parser["GARMINCONNECT_API"] = {}
        for k in self.config.G_GARMINCONNECT_API.keys():
            self.config_parser["GARMINCONNECT_API"][k] = str(
                self.config.G_GARMINCONNECT_API[k]
            )

        self.config_parser["AUTO_UPLOAD"] = {}
        c = self.config_parser["AUTO_UPLOAD"]
        c["STATUS"] = str(self.config.G_AUTO_UPLOAD)
        for service, status in self.config.G_AUTO_UPLOAD_SERVICE.items():
            c[service] = str(status)

        path = os.path.abspath(self.config_file)
        existing = os.stat(path) if os.path.exists(path) else None
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=os.path.dirname(path), delete=False
            ) as file:
                temporary = file.name
                if existing is not None:
                    os.chmod(temporary, existing.st_mode & 0o777)
                    if hasattr(os, "fchown"):
                        os.fchown(file.fileno(), existing.st_uid, existing.st_gid)
                self.config_parser.write(file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            if os.name == "posix":
                try:
                    directory_fd = os.open(os.path.dirname(path), os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError as error:
                    app_logger.warning("Could not sync the settings directory: %s", error)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)
