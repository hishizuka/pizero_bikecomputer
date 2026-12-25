import argparse
import asyncio
import copy
import inspect
import logging
import os
import shutil
import struct
from datetime import datetime
from glob import glob

import numpy as np
import oyaml as yaml

from modules.app_logger import app_logger
from modules.board_config import BoardType, BridgeType, get_board_preset
from modules.helper.gpio import detect_gpio
from modules.sensor.bridge import Bridge, create_bridge
from modules.map_config import add_map_config
from modules.helper.setting import Setting
from modules.button_config import Button_Config
from modules.helper.state import AppState
from modules.launcher.intent import (
    LAUNCHER,
    POWEROFF,
    STOP,
    launcher_installed,
    write_exit_intent,
)
from modules.utils.buzzer import BuzzerController
from modules.utils.cmd import (
    exec_cmd,
    is_running_as_service,
)
from modules.utils.time import init_utc_offset
from modules.utils.map import (
    get_maptile_ext_from_url,
    normalize_maptile_ext,
)
from modules.utils.timer import Timer


class Config:
    #######################
    # configurable values #
    #######################

    # loop interval
    G_SENSOR_INTERVAL = 1.0  # [s] for sensor_core
    G_ANT_INTERVAL = 0.25  # 1.0  # [s] for ANT+. 0.25, 0.5, 1.0 only.
    G_I2C_INTERVAL = 1.0  # [s] pressure, environment and legacy IMU
    G_IMU_INTERVAL = 0.25  # [s] interval-capable IMU processing
    G_SENSOR_REPORT_INTERVAL_MS = 250  # [ms] UART sensor report period
    G_BHI3_FIFO_LATENCY_MS = 500  # [ms] sensor-hub FIFO latency
    G_GPS_INTERVAL = 1.0  # [s] for GPS
    G_DRAW_INTERVAL = 1000  # [ms] for GUI (QtCore.QTimer)
    G_LOGGING_INTERVAL = 1.0  # [s] for logger_core (log interval)
    G_REALTIME_GRAPH_INTERVAL = 1000  # 200 #[ms] for pyqt_graph
    G_COURSE_WEATHER_INTERVAL = 60 * 60  # [s]
    G_RAIN_ALERT = False
    G_RAIN_ALERT_INTERVAL_FACTOR = {"jpn_jma_bousai": 2, "rainviewer": 1}
    G_RAIN_ALERT_RECHECK = 180  # [s], reevaluate movement using cached tiles

    # log format switch
    G_LOG_WRITE_CSV = True
    G_LOG_WRITE_FIT = True

    # average including ZERO when logging
    G_AVERAGE_INCLUDING_ZERO = {"cadence": False, "power": True}

    # calculate index on course
    G_COURSE_INDEXING = True

    # gross average speed
    G_GROSS_AVE_SPEED = 15  # [km/h]

    # W'bal
    G_POWER_CP = 150
    G_POWER_W_PRIME = 15000
    G_POWER_W_PRIME_ALGORITHM = "WATERWORTH"  # WATERWORTH, DIFFERENTIAL
    G_POWER_CDA = 0.40  # [m^2]
    G_POWER_TOTAL_WEIGHT = 80.0  # [kg]
    G_POWER_CRR = 0.004

    G_BOARD_TYPE = BoardType.AUTO
    G_USE_BUZZER = False

    ###########################
    # fixed or pointer values #
    ###########################

    # product name, version
    G_PRODUCT = "Pizero Bikecomputer"
    G_VERSION_MAJOR = 0  # need to be initialized
    G_VERSION_MINOR = 1  # need to be initialized
    G_UNIT_ID = "0000000000000000"  # initialized in get_serial
    G_UNIT_ID_HEX = 0x00000000  # initialized in get_serial
    G_UNIT_MODEL = ""
    G_UNIT_HARDWARE = ""

    # layout def
    G_LAYOUT_FILE = "layout.yaml"

    # Language defined by G_LANG in gui_config.py
    G_LANG = "EN"
    G_FONT_FILE = ""
    G_FONT_WEIGHT = None

    # courses
    G_COURSE_DIR = "courses"
    G_COURSE_FILE_PATH = os.path.join(G_COURSE_DIR, ".current")
    G_CUESHEET_DISPLAY_NUM = 3  # max: 5
    G_CUESHEET_SCROLL = False
    G_OBEXD_CMD = "/usr/libexec/bluetooth/obexd"
    G_RECEIVE_COURSE_FILE = "bluetooth_content_share.html"

    # log setting
    G_LOG_DIR = "log"
    G_LOG_DB = os.path.join(G_LOG_DIR, "log.db")
    G_LOG_DEBUG_FILE = os.path.join(G_LOG_DIR, "debug.log")

    # map setting
    # default map (can overwrite in settings.conf)
    G_MAP = "openstreetmap"
    G_MAP_CONFIG = {}
    # external input of G_MAP_CONFIG
    G_MAP_LIST = "map.yaml"
    G_COURSE_TRAFFIC_SIDE = "NONE"

    # overlay map
    G_USE_HEATMAP_OVERLAY_MAP = False
    G_HEATMAP_OVERLAY_MAP = "rwg_heatmap"
    G_HEATMAP_OVERLAY_MAP_CONFIG = {}
    G_USE_RAIN_OVERLAY_MAP = False
    G_RAIN_OVERLAY_MAP = "rainviewer"
    G_RAIN_OVERLAY_MAP_CONFIG = {}
    G_USE_WIND_OVERLAY_MAP = False
    G_WIND_OVERLAY_MAP = "openportguide"
    G_WIND_OVERLAY_MAP_CONFIG = {}

    # DEM tile (Digital Elevation Model)
    G_USE_DEM_TILE = False
    G_DEM_MAP = "mapterhorn"  # mapterhorn, mapbox_terrain_rgb, jpn_kokudo_chiri_in
    G_DEM_MAP_CONFIG = {}

    # wind speed, direction and headwind
    G_USE_WIND_DATA_SOURCE = True
    G_WIND_DATA_SOURCE = "openmeteo"  # openmeteo(worldwide), jpn_scw(japan)

    # course weather forecast
    G_USE_COURSE_WEATHER = True
    G_COURSE_WEATHER_DATA_SOURCE = "openmeteo"

    # screenshot dir
    G_SCREENSHOT_DIR = "screenshots"

    # dummy sampling value output (change with --demo option)
    G_DUMMY_OUTPUT = False

    # debug mode (change with --debug option)
    G_DEBUG = False

    # enable headless mode (keyboard operation)
    G_HEADLESS = False

    # for first run
    G_INIT_ONLY = False

    # dual display mode (map left / values right)
    G_DUAL_DISPLAY_MODE = False

    # Raspberry Pi detection (detect in __init__())
    G_IS_RASPI = False

    # stopwatch state
    G_MANUAL_STATUS = "INIT"
    G_STOPWATCH_STATUS = "INIT"  # with Auto Pause

    # auto pause status and cutoff [m/s] (overwritten with setting.conf)
    G_AUTOSTOP_STATUS = True
    # G_AUTOSTOP_CUTOFF = 0
    G_AUTOSTOP_CUTOFF = 4.0 * 1000 / 3600

    # Allow acceleration-based motion as fallback evidence for GPS auto pause.
    G_AUTOSTOP_USE_M_STAT = True

    # wheel circumference [m] (overwritten from menu)
    # 700x23c: 2.096, 700x25c: 2.105, 700x28c: 2.136
    G_WHEEL_CIRCUMFERENCE = 2.105
    G_WHEEL_CIRCUMFERENCE_AUTO = True

    G_SENSOR_NULLVALUE = np.nan
    SENSOR_PROTOCOL_ANT = "ANT+"
    SENSOR_PROTOCOL_BLE = "BLE"

    # Logical sensor bindings (overwritten with setting.conf)
    G_SENSOR_ROLE_ORDER = ("HR", "SPD", "CDC", "PWR", "LGT", "RDR", "CTRL", "TEMP")
    G_SENSOR_ROLE_NAMES = {
        "HR": "HeartRate",
        "SPD": "Speed",
        "CDC": "Cadence",
        "PWR": "Power",
        "LGT": "Light",
        "RDR": "Radar",
        "CTRL": "Control",
        "TEMP": "Temperature",
    }
    G_ANT_SENSOR_TYPES = {
        "HR": (0x78,),
        "SPD": (0x79, 0x7B),
        "CDC": (0x79, 0x7A, 0x0B),
        "PWR": (0x0B,),
        "LGT": (0x23,),
        "RDR": (0x28,),
        "CTRL": (0x10,),
        "TEMP": (0x19,),
    }
    G_ANT_TYPE_NAMES = {
        0x78: "HeartRate",
        0x79: "Speed and Cadence",
        0x7A: "Cadence",
        0x7B: "Speed",
        0x0B: "Power",
        0x23: "Light",
        0x28: "Radar",
        0x10: "Control",
        0x19: "Temperature",
    }
    G_BLE_SENSOR_TYPES = {
        "HR": ("HRS",),
        "SPD": ("CSCS",),
        "CDC": ("CSCS", "CPS"),
        "PWR": ("CPS",),
        "LGT": ("BONTRAGER_FLARE_RT",),
        "RDR": (),
        "CTRL": ("ZWIFT_CLICK_V2",),
        "TEMP": (),
    }
    G_SENSORS = {
        role: {
            "PROTOCOL": "",
            "ID": None,
            "TYPE": None,
            "NAME": "",
        }
        for role in G_SENSOR_ROLE_ORDER
    }
    G_AUTO_LIGHT = False

    # ANT+ transport setting
    G_ANT = {
        # ANT+ interval internal variable: 0:4Hz(0.25s), 1:2Hz(0.5s), 2:1Hz(1.0s)
        # initialized by G_ANT_INTERVAL in __init()__
        "INTERVAL": 2,
        "STATUS": True,
        "NETWORK_KEY": b"",
        "PUBLIC_NETWORK_KEY": b"",
    }

    # BLE cycling sensor setting (overwritten with setting.conf)
    # Device identifiers are opaque strings because CoreBluetooth does not expose
    # Bluetooth MAC addresses on macOS.
    G_BLE = {
        "USE_INTERNAL": True,
        "USE_EXTERNAL": False,
    }

    # GPS speed cutoff (the distance in 1 seconds at 0.36km/h is 10cm)
    G_GPS_SPEED_CUTOFF = G_AUTOSTOP_CUTOFF  # m/s
    G_GPS_QZSS_DCR = {"STATUS": False, "POPUP_DISTANCE_KM": 100.0}
    G_GPS_UBLOX = {
        "ASSISTNOW": {
            "STATUS": False,
            "ZTP_TOKEN": "",
            "ZTP_ENDPOINT": "https://api.thingstream.io/ztp/assistnow/credentials",
            "SERVICE_URL": "https://assistnow.services.u-blox.com/GetAssistNowData.ashx",
            "GNSS": "gps,gal,bds,qzss",
            "DATA": "uporb_1,ualm",
            "TIMEOUT": 30,
        },
        "POWER_SAVE": False,
        "TX_READY": {
            "STATUS": True,
            "GPIO": 22,
            "INTERFACE": 0,
            "PIN": 1,
            "POLARITY": 0,
            "THRESHOLD": 1,
        },
    }

    # fullscreen switch (overwritten with setting.conf)
    G_FULLSCREEN = False

    # display type (overwritten with setting.conf)
    # PiTFT, MIP, MIP_640, MIP_Mraa, MIP_Mraa_640, MIP_Sharp, MIP_Sharp_320,
    # Papirus, DFRobot_RPi_Display, Pirate_Audio, Pirate_Audio_old(Y button is GPIO 20), Display_HAT_Mini
    G_DISPLAY = "None"

    G_DISPLAY_PARAM = {
        "SPI_CLOCK": 2000000,
        "USE_BACKLIGHT": False,
        "USE_DRM": False,
        "USE_DRM_FORCED": False,
    }
    # None preserves the driver's setting until a mode is selected in the menu.
    G_DISPLAY_DITHERING = {2: None, 8: None, 64: None}

    # auto backlight
    G_USE_AUTO_BACKLIGHT = True
    G_AUTO_BACKLIGHT_CUTOFF = 10
    G_MANUAL_BACKLIGHT_BRIGHTNESS = None

    # GUI mode
    G_GUI_MODE = "PyQt"
    # G_GUI_MODE = "QML"
    # G_GUI_MODE = "Kivy"
    G_USE_QML_OPENGL_RENDERER = True
    G_USE_PYQT_GPU_MAP_PRESENTER = True

    # PerformanceGraph:
    # 1st: POWER
    # 2nd: HR or W_BAL_PLIME
    # G_GUI_PERFORMANCE_GRAPH_DISPLAY_ITEM = ('POWER', 'HR')
    G_GUI_PERFORMANCE_GRAPH_DISPLAY_ITEM = ("POWER", "W_BAL")
    G_GUI_PERFORMANCE_GRAPH_DISPLAY_RANGE = int(5 * 60 / G_SENSOR_INTERVAL)  # [s]
    G_GUI_MIN_HR = 40
    G_GUI_MAX_HR = 200
    G_GUI_MIN_POWER = 30
    G_GUI_MAX_POWER = 300
    G_GUI_MIN_W_BAL = 0
    G_GUI_MAX_W_BAL = 100
    # acceleration graph (AccelerationGraphWidget)
    G_GUI_ACC_TIME_RANGE = int(1 * 60 / (G_REALTIME_GRAPH_INTERVAL / 1000))  # [s]

    # Graph color by slope
    G_CLIMB_DISTANCE_CUTOFF = 0.3  # [km]
    G_CLIMB_GRADE_CUTOFF = 2  # [%]
    G_SLOPE_CUTOFF = (1, 3, 6, 9, 12, float("inf"))  # by grade
    G_SLOPE_COLOR = (
        (128, 128, 128),  # gray(base)
        (0, 255, 0),  # green
        (255, 255, 0),  # yellow
        (255, 128, 0),  # orange
        (255, 0, 0),  # red
        (128, 0, 0),  # dark red
    )
    G_CLIMB_CATEGORY = [
        {"volume": 8000, "name": "Cat4"},
        {"volume": 16000, "name": "Cat3"},
        {"volume": 32000, "name": "Cat2"},
        {"volume": 64000, "name": "Cat1"},
        {"volume": 80000, "name": "HC"},
    ]

    # map widgets
    # for map dummy center: Tokyo station in Japan
    G_DUMMY_POS_X = 139.764710814819
    G_DUMMY_POS_Y = 35.68188106919333
    # for search point on course
    G_GPS_ON_ROUTE_CUTOFF = 50  # [m] #generate from course
    G_GPS_SEARCH_RANGE = 6  # [km] #100km/h -> 27.7m/s
    G_GPS_AZIMUTH_CUTOFF = 60  # degree(30/45/90): 0~G_GPS_AZIMUTH_CUTOFF, (360-G_GPS_AZIMUTH_CUTOFF)~G_GPS_AZIMUTH_CUTOFF
    # for route downsampling cutoff
    G_ROUTE_DISTANCE_CUTOFF = 1.0  # 1.0
    G_ROUTE_AZIMUTH_CUTOFF = 3.0  # 3.0
    G_ROUTE_ALTITUDE_CUTOFF = 1.0
    G_ROUTE_SLOPE_CUTOFF = 2.0
    # for keeping on course seconds
    G_GPS_KEEP_ON_COURSE_CUTOFF = int(60 / G_GPS_INTERVAL)  # [s]

    G_UPLOAD_FILE = ""
    G_AUTO_UPLOAD = False
    G_AUTO_UPLOAD_SERVICE = {
        "STRAVA": False,
        "RWGPS": True,
        "GARMIN": False,
    }
    # STRAVA token (need to write setting.conf manually)
    G_STRAVA_API_URL = {
        "OAUTH": "https://www.strava.com/oauth/token",
        "UPLOAD": "https://www.strava.com/api/v3/uploads",
    }
    G_STRAVA_API = {
        "CLIENT_ID": "",
        "CLIENT_SECRET": "",
        "CODE": "",
        "ACCESS_TOKEN": "",
        "REFRESH_TOKEN": "",
    }
    G_STRAVA_COOKIE = {
        "KEY_PAIR_ID": "",
        "POLICY": "",
        "SIGNATURE": "",
        "IDCF": "",
    }
    G_RIDEWITHGPS_API = {
        "APIKEY": "pizero_bikecomputer",
        "TOKEN": "",
        "HAVE_API_TOKEN": False,
        "USER_ID": "",
        "URL_USER_DETAIL": "https://ridewithgps.com/users/current.json",
        "URL_USER_ROUTES": "https://ridewithgps.com/users/{user}/routes.json?offset={offset}&limit={limit}",
        "USER_ROUTES_NUM": None,
        "USER_ROUTES_START": 0,
        "USER_ROUTES_OFFSET": 10,
        "URL_ROUTE_BASE_URL": "https://ridewithgps.com/routes/{route_id}",
        "URL_ROUTE_DOWNLOAD_DIR": "./courses/ridewithgps/",
        "URL_UPLOAD": "https://ridewithgps.com/trips.json",
        "PARAMS": {
            "apikey": None,
            "version": "2",
            "auth_token": None,
        },
    }
    G_GARMINCONNECT_API = {
        "EMAIL": "",
        "PASSWORD": "",
        "TOKENSTORE": "~/.garminconnect",
        "LIVETRACK_STATUS": False,
        "LIVETRACK_MESSAGES": False,
    }

    G_GOOGLE_ROUTES_API = {
        "TOKEN": "",
        "HAVE_API_TOKEN": False,
        "URL": "https://routes.googleapis.com/directions/v2:computeRoutes",
        "FIELD_MASK": ",".join(
            (
                "routes.distanceMeters",
                "routes.polyline.encodedPolyline",
                "routes.legs.steps.distanceMeters",
                "routes.legs.steps.polyline.encodedPolyline",
                "routes.legs.steps.startLocation",
                "routes.legs.steps.navigationInstruction",
            )
        ),
        "TIMEOUT": 30,
        "API_MODE": {
            "bicycling": {"travelMode": "BICYCLE"},
            "walking": {"travelMode": "WALK"},
            "driving": {
                "travelMode": "DRIVE",
                "routeModifiers": {
                    "avoidHighways": True,
                    "avoidTolls": True,
                },
            },
        },
        "API_MODE_SETTING": "bicycling",
    }
    G_MAPSTOGPX = {
        "URL": "https://mapstogpx.com/load.php?d=default&elev=off&tmode=off&pttype=fixed&o=json&cmt=off&desc=off&descasname=off&w=on",
        "HEADER": {"Referer": "https://mapstogpx.com/index.php"},
        "ROUTE_URL": "",
        "TIMEOUT": 30,
    }

    G_OPENMETEO_API = {
        "URL": "https://api.open-meteo.com/v1/forecast",
        "INTERVAL_SEC": 300,
    }

    G_THINGSBOARD_API = {
        "STATUS": False,
        "HAVE_API_TOKEN": False,
        # Require an explicit server so existing device tokens stay on their host.
        "SERVER": "",
        "TOKEN": "",
        "INTERVAL_SEC": 180,
    }
    G_GADGETBRIDGE = {
        "STATUS": False,
        "USE_GPS": False,
    }

    # Convert raw vectors to right-handed FLU: X forward, Y left, Z up.
    # Apply the X/Y swap before signs; the combined transform must be a rotation.
    G_IMU_AXIS_SWAP_XY = {
        "STATUS": False,  # Y->X, X->Y
    }
    G_IMU_AXIS_CONVERSION = {"STATUS": False, "COEF": np.ones(3)}  # X, Y, Z
    # A magnetometer may have a different native frame.
    G_IMU_MAG_AXIS_SWAP_XY = {
        "STATUS": False,  # Y->X, X->Y
    }
    G_IMU_MAG_AXIS_CONVERSION = {"STATUS": False, "COEF": np.ones(3)}  # X, Y, Z
    G_IMU_MAG_DECLINATION = 0.0

    # HTTP user agent
    G_USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
    )

    # Bluetooth tethering
    G_BT_PAN_DEVICE = ""
    G_AUTO_BT_TETHERING = False
    G_RPI_BLE_TUNNEL = {"ENABLED": False, "USE_SECONDARY": False}
    G_RPI_BLE_TUNNEL_CONTROL_CMD = "/usr/local/libexec/rpi-ble-tunnel-service-control"
    G_RPI_BLE_TUNNEL_NETWORK_STATUS_FILE = "/run/rpi-ble-tunnel-network/status.json"
    # Wi-Fi auto power saving
    G_AUTO_WIFI_OFF = False

    #######################
    # class objects       #
    #######################
    logger = None
    display = None
    network = None
    api = None
    rain_alert = None
    bt_pan = None
    ble_uart = None
    setting = None
    state = None
    gui = None
    gui_config = None
    buzzer = None
    bridge: Bridge | None = None
    runtime_session = None
    boot_time = 0
    qt_platform = None

    def __init__(self):
        self.bridge = None
        self.runtime_session = None
        self._quit_task = None
        self._quit_waiters = set()
        self._main_task = None
        self.G_SENSORS = copy.deepcopy(type(self).G_SENSORS)
        self.G_ANT = copy.deepcopy(type(self).G_ANT)
        self.G_BLE = copy.deepcopy(type(self).G_BLE)
        self.G_RPI_BLE_TUNNEL = type(self).G_RPI_BLE_TUNNEL.copy()
        self.G_AUTO_LIGHT = type(self).G_AUTO_LIGHT
        self.G_DISPLAY_DITHERING = type(self).G_DISPLAY_DITHERING.copy()

        # Raspbian OS detection
        proc_model = "/proc/device-tree/model"
        if os.path.exists(proc_model) and os.path.exists(proc_model):
            with open(proc_model) as f:
                p = f.read()
                if p.find("Raspberry Pi") == 0:
                    self.G_IS_RASPI = True
                elif p.lower().startswith("radxa zero"):
                    self.G_IS_RASPI = True
                    self.G_DISPLAY_PARAM["SPI_CLOCK"] = 10000000

        # get options
        parser = argparse.ArgumentParser()
        parser.add_argument("-f", "--fullscreen", action="store_true", default=False)
        parser.add_argument("-d", "--debug", action="store_true", default=False)
        parser.add_argument("--demo", action="store_true", default=False)
        parser.add_argument("--version", action="version", version="%(prog)s 0.1")
        parser.add_argument("--layout")
        parser.add_argument("--gui")
        parser.add_argument("--headless", action="store_true", default=False)
        parser.add_argument("--init", action="store_true", default=False)

        args = parser.parse_args()

        if args.debug:
            self.G_DEBUG = True
            app_logger.setLevel(logging.DEBUG)
            app_logger.debug(args)
        if args.fullscreen:
            self.G_FULLSCREEN = True
        if args.demo:
            self.G_DUMMY_OUTPUT = True
        if args.layout and os.path.exists(args.layout):
            self.G_LAYOUT_FILE = args.layout
        if args.gui and args.gui in ["PyQt", "QML", "Kivy", "None"]:
            self.G_GUI_MODE = args.gui
        if args.headless:
            self.G_HEADLESS = True
        if args.init:
            self.G_INIT_ONLY = True

        # read setting.conf and state.pickle
        self.setting = Setting(self)
        self.state = AppState()

        init_utc_offset()

        # add map settings
        add_map_config(self)

        # add test settings (pre)
        try:
            from modules.test_code.test_code import (
                pre_add_test_config,
                post_add_test_config,
            )

            pre_add_test_config(self)
        except:
            pass

        self.apply_board_preset()

        # buzzer
        self.buzzer = BuzzerController(self)

        # make sure all folders exist
        os.makedirs(self.G_SCREENSHOT_DIR, exist_ok=True)
        os.makedirs(self.G_LOG_DIR, exist_ok=True)

        # layout file
        if not os.path.exists(self.G_LAYOUT_FILE):
            default_layout_file = os.path.join("layouts", "layout-cycling.yaml")
            shutil.copy(default_layout_file, self.G_LAYOUT_FILE)

        # map list
        if os.path.exists(self.G_MAP_LIST):
            self.read_map_list()

        # set default values
        for map_config in [
            self.G_MAP_CONFIG,
            self.G_HEATMAP_OVERLAY_MAP_CONFIG,
            self.G_RAIN_OVERLAY_MAP_CONFIG,
            self.G_WIND_OVERLAY_MAP_CONFIG,
            self.G_DEM_MAP_CONFIG,
        ]:
            for key in map_config:
                if "tile_size" not in map_config[key]:
                    map_config[key]["tile_size"] = 256
                if "use_mbtiles" not in map_config[key]:
                    map_config[key]["use_mbtiles"] = False
                if "ext" in map_config[key]:
                    map_config[key]["ext"] = normalize_maptile_ext(
                        map_config[key]["ext"]
                    )
                else:
                    map_config[key]["ext"] = get_maptile_ext_from_url(
                        map_config[key].get("url")
                    )

        if self.G_MAP not in self.G_MAP_CONFIG:
            app_logger.error(f"{self.G_MAP} does not exist in {self.G_MAP_LIST}")
            self.G_MAP = "openstreetmap"
        if self.G_MAP_CONFIG[self.G_MAP]["use_mbtiles"] and not os.path.exists(
            os.path.join("maptile", f"{self.G_MAP}.mbtiles")
        ):
            self.G_MAP_CONFIG[self.G_MAP]["use_mbtiles"] = False

        self.check_map_dir()

        self.G_RIDEWITHGPS_API["PARAMS"]["apikey"] = self.G_RIDEWITHGPS_API["APIKEY"]
        self.G_RIDEWITHGPS_API["PARAMS"]["auth_token"] = self.G_RIDEWITHGPS_API["TOKEN"]

        # get serial number
        self.get_serial()

        # set ant interval. 0:4Hz(0.25s), 1:2Hz(0.5s), 2:1Hz(1.0s)
        if self.G_ANT_INTERVAL == 0.25:
            self.G_ANT["INTERVAL"] = 0
        elif self.G_ANT_INTERVAL == 0.5:
            self.G_ANT["INTERVAL"] = 1
        else:
            self.G_ANT["INTERVAL"] = 2

        self.log_time = datetime.now()

        self.button_config = Button_Config(self)

        # add test settings (post)
        try:
            post_add_test_config(self)
        except:
            pass

        from modules.map.application import MapApplication

        self.map = MapApplication(self)
        self.bridge = create_bridge(self)

    def sensor_uses(self, role, protocol):
        return self.G_SENSORS[role]["PROTOCOL"] == protocol

    def is_sensor_configured(self, role, protocol=None):
        sensor = self.G_SENSORS[role]
        if protocol is not None and sensor["PROTOCOL"] != protocol:
            return False
        if sensor["PROTOCOL"] == self.SENSOR_PROTOCOL_ANT:
            return bool(sensor["ID"] and sensor["TYPE"])
        if sensor["PROTOCOL"] == self.SENSOR_PROTOCOL_BLE:
            return bool(str(sensor["ID"] or "").strip())
        return False

    def set_sensor(self, role, protocol, identifier, sensor_type=None, name=""):
        if role not in self.G_SENSORS:
            raise ValueError(f"Unknown sensor role: {role}")
        if protocol == self.SENSOR_PROTOCOL_ANT:
            identifier = int(identifier)
            sensor_type = int(sensor_type)
            if not 0 <= identifier <= 0xFFFF:
                raise ValueError(f"Invalid ANT+ device ID: {identifier}")
            if sensor_type not in self.G_ANT_SENSOR_TYPES[role]:
                raise ValueError(
                    f"Invalid ANT+ device type for {role}: 0x{sensor_type:02X}"
                )
        elif protocol == self.SENSOR_PROTOCOL_BLE:
            identifier = str(identifier).strip()
            if not identifier:
                raise ValueError("BLE identifier must not be empty")
            if not self.G_BLE_SENSOR_TYPES[role]:
                raise ValueError(f"BLE sensor is not supported for {role}")
            if sensor_type is not None:
                sensor_type = str(sensor_type).strip().upper() or None
            if (
                sensor_type is not None
                and sensor_type not in self.G_BLE_SENSOR_TYPES[role]
            ):
                raise ValueError(f"Invalid BLE sensor type for {role}: {sensor_type}")
        else:
            raise ValueError(f"Unknown sensor protocol: {protocol}")

        self.G_SENSORS[role].update(
            {
                "PROTOCOL": protocol,
                "ID": identifier,
                "TYPE": sensor_type,
                "NAME": str(name).strip(),
            }
        )

    def ble_sensor_enabled(self):
        if self.board_preset.bridge == BridgeType.ANDROID:
            return bool(
                self.G_BLE["USE_INTERNAL"]
                or (
                    self.G_BLE["USE_EXTERNAL"]
                    and self.bridge is not None
                    and self.bridge.external_ble_peer is not None
                )
            )
        return bool(
            self.G_BLE["USE_INTERNAL"] or self.G_BLE["USE_EXTERNAL"]
        )

    def get_ble_sensor_adapter_policies(self):
        if self.board_preset.bridge == BridgeType.ANDROID:
            return ()
        policies = []
        if self.G_BLE["USE_EXTERNAL"]:
            policies.append("NRF52840_BRIDGE")
        if self.G_BLE["USE_INTERNAL"]:
            policies.append("BUILTIN")
        return tuple(policies)

    def clear_sensor(self, role):
        self.G_SENSORS[role].update(
            {
                "PROTOCOL": "",
                "ID": None,
                "TYPE": None,
                "NAME": "",
            }
        )

    def get_ant_id_type(self, role):
        if not self.sensor_uses(role, self.SENSOR_PROTOCOL_ANT):
            return 0
        sensor = self.G_SENSORS[role]
        if sensor["ID"] is None or sensor["TYPE"] is None:
            return 0
        return struct.pack("<HB", int(sensor["ID"]), int(sensor["TYPE"]))

    @property
    def board_preset(self):
        return get_board_preset(self.G_BOARD_TYPE)

    @property
    def gpio(self):
        return detect_gpio()

    def apply_board_preset(self):
        preset = self.board_preset
        buttons = preset.gpio_buttons

        self.use_custom_gpio_buttons = buttons is not None
        self.custom_gpio_button_template = (
            buttons.template if buttons is not None else None
        )
        self.custom_gpio_buttons = dict(buttons.pins) if buttons is not None else {}
        self.custom_gpio_button_overrides = (
            buttons.overrides if buttons is not None and buttons.overrides else {}
        )
        self.G_USE_BUZZER = preset.use_buzzer
        self.G_DUAL_DISPLAY_MODE = preset.dual_display_mode
        if preset.bridge == BridgeType.ANDROID:
            self.G_ANT = self.G_ANT.copy()

        if preset.imu_axis is not None:
            imu_axis = preset.imu_axis
            self.G_IMU_AXIS_SWAP_XY = {"STATUS": imu_axis.axis_swap_xy_status}
            self.G_IMU_AXIS_CONVERSION = {
                "STATUS": imu_axis.axis_conversion_status,
                "COEF": np.array(imu_axis.axis_conversion_coef),
            }
            self.G_IMU_MAG_AXIS_SWAP_XY = {"STATUS": imu_axis.mag_axis_swap_xy_status}
            self.G_IMU_MAG_AXIS_CONVERSION = {
                "STATUS": imu_axis.mag_axis_conversion_status,
                "COEF": np.array(imu_axis.mag_axis_conversion_coef),
            }

        if self.setting is not None:
            self.setting.read_imu_axes()

        if preset.display is not None:
            if preset.display.name is not None:
                self.G_DISPLAY = preset.display.name
            self.G_DISPLAY_PARAM = self.G_DISPLAY_PARAM.copy()
            self.G_DISPLAY_PARAM["USE_BACKLIGHT"] = preset.display.use_backlight
            self.G_AUTO_BACKLIGHT_CUTOFF = preset.display.auto_backlight_cutoff

        app_logger.info(f"board preset: {BoardType(self.G_BOARD_TYPE).value}")

    @property
    def loop(self):
        # return asyncio.get_running_loop()
        if self._loop is None:
            raise RuntimeError("Event loop has not been initialized yet.")
        return self._loop

    @property
    def has_mouse(self):
        return self.qt_platform in (
            "cocoa",
            "windows",
            "xcb",
            "wayland",
            "wayland-egl",
        )

    @property
    def has_buttons(self):
        return (
            self.logger is not None
            and self.logger.sensor is not None
            and self.logger.sensor.has_buttons
        )

    @property
    def uses_pointer_navigation(self):
        return self.display is not None and (
            self.display.has_touch or (self.has_mouse and not self.display.send)
        )

    @property
    def show_button_box(self):
        return self.uses_pointer_navigation and not self.has_buttons

    @property
    def uses_keyboard_navigation(self):
        if self.G_HEADLESS:
            return True
        if self.display is None:
            return False
        return not self.uses_pointer_navigation or self.has_buttons

    async def start_coroutine(self):
        self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        self.app_close_event = asyncio.Event()
        session_path = os.environ.get("PIZERO_RUNTIME_SOCKET")
        if session_path:
            from modules.helper.app_session import AppSession

            session = self.board_preset.power_session or AppSession
            self.runtime_session = await session.connect(self, session_path)
        self.logger.start_coroutine()
        if self.board_preset.bridge != BridgeType.ANDROID:
            self.display.start_coroutine()

        # delay init start
        init_task = asyncio.create_task(self.delay_init())
        if self.runtime_session is not None:
            try:
                await init_task
            except asyncio.CancelledError:
                if self._quit_task is None:
                    raise
                await asyncio.shield(self._quit_task)
                return
            except Exception:
                await self.runtime_session.close(False)
                raise
            try:
                await self.runtime_session.ready()
            except Exception:
                await self.quit()
                raise
        await self.app_close_event.wait()
        await asyncio.shield(self._quit_task)

    async def delay_init(self):
        await asyncio.sleep(0.01)
        t = Timer(auto_start=True, auto_log=True, text="delay init: {0:.3f} sec")

        # network
        await self.gui.set_boot_status("initialize network modules...")
        from modules.helper.api import api
        from modules.helper.network import Network
        from modules.helper.network.wifi_manager import get_wifi_bt_status

        # bluetooth
        _, bt_available = get_wifi_bt_status()
        if self.board_preset.bridge == BridgeType.ANDROID:
            self.bt_pan = self.bridge.create_bt_pan()
            await self.bt_pan.update_bt_pan_devices()
        elif self.G_IS_RASPI and bt_available:
            await self.gui.set_boot_status("initialize bluetooth modules...")

            from modules.helper.bluetooth.bt_pan import (
                BTPanDbus,
                BTPanDbusFast,
                HAS_DBUS_FAST,
                HAS_DBUS,
            )

            if HAS_DBUS_FAST:
                self.bt_pan = BTPanDbusFast()
            elif HAS_DBUS:
                self.bt_pan = BTPanDbus()
            if HAS_DBUS_FAST or HAS_DBUS:
                await self.bt_pan.update_bt_pan_devices()

        if self.G_AUTO_BT_TETHERING and (
            self.bt_pan is None or not self.bt_pan.supports_automatic_tethering
        ):
            if self.board_preset.bridge == BridgeType.ANDROID:
                reason = "Android automatic PAN control is unavailable"
            elif not self.G_IS_RASPI:
                reason = "non-Raspberry Pi environment"
            elif not bt_available:
                reason = "Bluetooth hardware unavailable"
            else:
                reason = "BT PAN backend unavailable (dbus modules are missing)"
            app_logger.warning(
                f"[BT] auto_bt_tethering is enabled but {reason}; disable auto BT tethering"
            )
            self.G_AUTO_BT_TETHERING = False

        self.api = api(self)
        self.network = Network(self)
        asyncio.create_task(self.network.bluetooth.rpi_ble_tunnel.apply())

        # logger, sensor
        await self.gui.set_boot_status("initialize sensor...")
        self.logger.delay_init()
        if self.bridge is not None:
            self.bridge.start_coroutine()
        # Persist discarded/validated correction state before recording can resume.
        await asyncio.to_thread(self.state.write)

        from modules.helper.rain_alert import RainAlert

        self.rain_alert = RainAlert(
            self, self.gui.show_rain_alert if self.G_GUI_MODE == "PyQt" else None
        )

        # GadgetBridge (has to be before gui but after sensors for proper init state of buttons)
        if self.board_preset.bridge == BridgeType.ANDROID or (self.G_IS_RASPI and bt_available):
            from modules.helper.bluetooth import create_gadgetbridge
            from modules.sensor.ble.adapter import BleAdapterResolutionError

            try:
                self.ble_uart = create_gadgetbridge(self)
            except BleAdapterResolutionError as error:
                app_logger.warning("Gadgetbridge built-in adapter unavailable: %s", error)
            if self.ble_uart is None:
                app_logger.info(
                    "Gadgetbridge UART is unavailable on built-in Bluetooth"
                )

        # gui
        await self.gui.set_boot_status("initialize screens...")
        if self.board_preset.bridge == BridgeType.ANDROID:
            try:
                await asyncio.wait_for(
                    self.bridge.connected.wait(), self.bridge.CONNECT_TIMEOUT
                )
            except TimeoutError:
                app_logger.warning("Android sensor capabilities unavailable at startup")
            self.logger.sensor.sensor_i2c.update_capabilities()
        screens = self.gui.delay_init()
        if inspect.isawaitable(screens):
            await screens
        self.rain_alert.start()

        if self.G_HEADLESS:
            asyncio.create_task(self.keyboard_check())

        delta = t.stop()
        self.boot_time += delta

        await self.logger.resume_start_stop()
        await self.gui.set_boot_status("")

        if self.board_preset.bridge == BridgeType.ANDROID:
            # Start host commands after Qt screen construction.
            self.display.start_coroutine()

        if self.G_INIT_ONLY:
            await self.gui.set_boot_status("initializing...")
            await asyncio.sleep(30)
            await self.quit()

    async def keyboard_check(self):
        try:
            while True:
                app_logger.info(
                    "s:start/stop, l: lap, r:reset, p: previous screen, "
                    "n: next screen, q: quit, z: QZSS urgent test, "
                    "x: QZSS warning test"
                )
                key = await self.loop.run_in_executor(None, input, "> ")

                if key == "s":
                    self.logger.start_and_stop_manual()
                elif key == "l":
                    self.logger.count_laps()
                elif key == "r":
                    reset = getattr(self.gui, "reset_count", self.logger.reset_count)
                    reset()
                elif key == "n" and self.gui:
                    self.gui.scroll_next()
                elif key == "p" and self.gui:
                    self.gui.scroll_prev()
                elif key == "q" and self.gui:
                    await self.gui.quit()
                    break
                if key == "S":
                    self.gui.get_screenshot()
                elif key == "m" and self.gui:
                    self.gui.enter_menu()
                elif key == "v" and self.gui:
                    self.gui.press_space()
                elif key == "," and self.gui:
                    self.gui.press_tab()
                elif key == "." and self.gui:
                    self.gui.press_shift_tab()
                elif key == "b" and self.gui:
                    self.gui.back_menu()
                ##### temporary #####
                elif key == "i" and self.gui:
                    self.gui.change_map_overlays()
                elif key == "@" and self.gui:
                    self.gui.show_dialog_ok_only(fn=None, title="test")
                    # self.gui.show_popup(f"test", 3)
                elif key in {"z", "x"} and self.gui:
                    sensor_gps = self.logger.sensor.sensor_gps
                    if not getattr(sensor_gps, "supports_qzss_dcr", False):
                        app_logger.warning(
                            "[QZSS DCR][TEST] Receiver does not support QZSS DCR"
                        )
                        continue
                    alert_level = "urgent" if key == "z" else "warning"
                    sensor_gps.inject_qzss_dcr_test_event(alert_level)
                elif key == "L" and self.gui:
                    self.gui.turn_on_off_light()
                elif key == "t" and self.gui:

                    def fn():
                        app_logger.info("OK")

                    self.gui.show_dialog(
                        fn=self.display.screen_flash_long, title="test"
                    )
        except (asyncio.CancelledError, EOFError):
            pass

    def set_logger(self, logger):
        self.logger = logger

    def set_display(self, display):
        self.display = display

    def check_map_dir(self):
        if not self.G_MAP_CONFIG[self.G_MAP]["use_mbtiles"]:
            os.makedirs(os.path.join("maptile", self.G_MAP), exist_ok=True)
        os.makedirs(os.path.join("maptile", self.G_HEATMAP_OVERLAY_MAP), exist_ok=True)
        os.makedirs(os.path.join("maptile", self.G_RAIN_OVERLAY_MAP), exist_ok=True)
        os.makedirs(os.path.join("maptile", self.G_WIND_OVERLAY_MAP), exist_ok=True)

        if self.G_USE_DEM_TILE:
            os.makedirs(os.path.join("maptile", self.G_DEM_MAP), exist_ok=True)

    def delete_weather_overlay_tiles(self):
        weather_maps = set(self.G_RAIN_OVERLAY_MAP_CONFIG) | set(
            self.G_WIND_OVERLAY_MAP_CONFIG
        )
        for path in glob(os.path.join("maptile", "*")):
            if not os.path.isdir(path):
                continue
            map_name = os.path.basename(path)
            if map_name in weather_maps or any(
                map_name.startswith(f"{name}_") for name in weather_maps
            ):
                shutil.rmtree(path)

    def get_serial(self):
        if not self.G_IS_RASPI:
            return

        # Extract serial from cpuinfo file
        with open("/proc/cpuinfo", "r") as f:
            for line in f:
                if line[0:6] == "Serial":
                    # include char, not number only
                    self.G_UNIT_ID = (line.split(":")[1]).replace(" ", "").strip()[-8:]
                    self.G_UNIT_ID_HEX = int(self.G_UNIT_ID, 16)
                if line[0:5] == "Model":
                    self.G_UNIT_MODEL = (line.split(":")[1]).strip()
                if line[0:8] == "Hardware":
                    self.G_UNIT_HARDWARE = (line.split(":")[1]).replace(" ", "").strip()

        model_path = "/proc/device-tree/model"
        if self.G_UNIT_MODEL == "" and os.path.exists(model_path):
            with open(model_path, "r") as f:
                self.G_UNIT_MODEL = f.read().replace("\x00", "").strip()

        app_logger.info(
            f"{self.G_UNIT_MODEL}({self.G_UNIT_HARDWARE}), serial:{self.G_UNIT_ID_HEX:X}"
        )

    async def kill_tasks(self):
        tasks = asyncio.all_tasks()
        current_task = asyncio.current_task()
        for task in tasks:
            if task in self._quit_waiters or task in (
                current_task,
                self._main_task,
                self._quit_task,
            ):
                continue
            if (
                self.G_GUI_MODE in ["PyQt", "QML"]
                and task.get_coro().__name__ == "update_display"
            ):
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                app_logger.info(f"cancel task {task.get_coro().__qualname__}")
            else:
                pass

    async def quit(self):
        if self._quit_task is None:
            self._quit_task = asyncio.create_task(self._quit())
        waiter = asyncio.current_task()
        self._quit_waiters.add(waiter)
        try:
            await asyncio.shield(self._quit_task)
        finally:
            self._quit_waiters.discard(waiter)

    def _under_systemd(self):
        # systemd sets INVOCATION_ID for service processes, not for manual runs.
        return self.G_IS_RASPI and "INVOCATION_ID" in os.environ

    def _write_exit_intent(self, value, only_if_absent=False):
        # Tell the boot launcher why the service ends (it starts via OnSuccess=/OnFailure=).
        if not self._under_systemd():
            return
        try:
            write_exit_intent(value, only_if_absent)
        except OSError as error:
            # Never block quit or power off; the launcher then treats it as a crash.
            app_logger.warning(f"Could not write the launcher exit intent: {error}")

    def can_quit_to_launcher(self):
        return (
            self.board_preset.bridge != BridgeType.ANDROID
            and self._under_systemd()
            and launcher_installed()
        )

    def request_launcher_on_exit(self):
        self._write_exit_intent(LAUNCHER)

    async def _quit(self):
        # SIGTERM (stop, restart, shutdown) keeps an intent set by the menu.
        self._write_exit_intent(STOP, only_if_absent=True)
        app_logger.info("########## QUIT START ##########")
        success = False
        try:
            if self.G_GUI_MODE in ["PyQt", "QML"]:
                await self.gui.quit_internal()
            if self.rain_alert is not None:
                await self.rain_alert.stop()
            if self.ble_uart is not None:
                await self.ble_uart.quit()
            await self.network.quit()
            if self.bt_pan is not None and self.bt_pan.uses_android_network:
                await self.bt_pan.close()
            self.delete_weather_overlay_tiles()
            app_logger.info(" 1: network")

            if self.G_MANUAL_STATUS == "START":
                self.logger.start_and_stop_manual()
            self.logger.remove_handler()
            await self.logger.quit()
            if self.buzzer is not None:
                await self.buzzer.stop()
            self.setting.write_config()
            self.state.delete()
            app_logger.info(" 2: logger & state")

            self.display.quit()
            if self.bridge is not None:
                await self.bridge.quit()
            app_logger.info(" 3: display")
            await self.kill_tasks()
            app_logger.info("########## QUIT END   ##########")
            success = True
        finally:
            try:
                if self.runtime_session is not None:
                    await self.runtime_session.close(success)
            finally:
                self.app_close_event.set()

    @property
    def android_power_actions(self) -> frozenset[str]:
        if self.board_preset.power_session and self.runtime_session is not None:
            return self.runtime_session.power_actions
        return frozenset()

    async def power_off(self):
        if self.board_preset.power_session:
            await self.board_preset.power_session.request_power(self, "poweroff")
            return
        if self.board_preset.bridge == BridgeType.ANDROID:
            raise RuntimeError("Use Quit to close the Android application")
        service_state = is_running_as_service() if self.G_IS_RASPI else False

        if not self.G_IS_RASPI:
            await self.quit()
            return

        if service_state:
            self._write_exit_intent(POWEROFF)
            # Run shutdown in a transient unit so it survives this service stopping.
            shutdown_cmd = (
                "systemctl stop pizero_bikecomputer; "
                "while systemctl is-active --quiet pizero_bikecomputer; do sleep 0.2; done; "
                "systemctl poweroff"
            )
            rc = exec_cmd(
                [
                    "sudo",
                    "systemd-run",
                    "--unit",
                    "pizero_bikecomputer-poweroff",
                    "/bin/sh",
                    "-c",
                    shutdown_cmd,
                ],
                cmd_print=False,
            )
            if rc is None or rc != 0:
                exec_cmd(["sudo", "systemctl", "poweroff"])
            return
        else:
            await self.quit()

    async def reboot(self):
        if self.board_preset.power_session:
            await self.board_preset.power_session.request_power(self, "reboot")
            return
        if self.G_IS_RASPI:
            exec_cmd(["sudo", "reboot"])

    def update_application(self):
        if self.G_IS_RASPI:
            exec_cmd(["git", "pull", "origin", "master"])
            self.restart_application()

    def restart_application(self):
        if self.G_IS_RASPI:
            exec_cmd(["sudo", "systemctl", "restart", "pizero_bikecomputer"])

    def check_time(self, log_str):
        t = datetime.now()
        app_logger.info(f"### {log_str}, {(t - self.log_time).total_seconds()}")
        self.log_time = t

    def read_map_list(self):
        with open(self.G_MAP_LIST) as file:
            text = file.read()
            map_list = yaml.safe_load(text)
            if map_list is None:
                return
            for key in map_list:
                if map_list[key]["attribution"] is None:
                    map_list[key]["attribution"] = ""
            self.G_MAP_CONFIG.update(map_list)

    def get_courses(self):
        from modules.course.loaders.fit import FitLoader

        extensions = (".tcx", ".fit") if FitLoader.available else (".tcx",)
        course_files = [
            file
            for file in glob(os.path.join(self.G_COURSE_DIR, "*"))
            if os.path.splitext(file)[1].lower() in extensions
        ]

        dirs = sorted(
            course_files,
            key=lambda f: os.stat(f).st_mtime,
            reverse=True,
        )

        # heavy: delayed updates required
        # def get_course_info(c):
        #   pattern = {
        #       "name": re.compile(r"<Name>(?P<text>[\s\S]*?)</Name>"),
        #       "distance_meters": re.compile(
        #           r"<DistanceMeters>(?P<text>[\s\S]*?)</DistanceMeters>"
        #       ),
        #       # "track": re.compile(r'<Track>(?P<text>[\s\S]*?)</Track>'),
        #       # "altitude": re.compile(r'<AltitudeMeters>(?P<text>[^<]*)</AltitudeMeters>'),
        #   }
        #   info = {}
        #   with open(c, "r", encoding="utf-8_sig") as f:
        #       tcx = f.read()
        #       match_name = pattern["name"].search(tcx)
        #       if match_name:
        #           info["name"] = match_name.group("text").strip()
        #
        #       match_distance_meter = pattern["distance_meters"].search(tcx)
        #       if match_distance_meter:
        #           info["distance"] = float(match_distance_meter.group("text").strip())
        #   return info

        return [
            {
                "path": f,
                "name": os.path.basename(f),
                # **get_course_info(f)
            }
            for f in dirs
            if os.path.isfile(f) and f != self.G_COURSE_FILE_PATH
        ]
