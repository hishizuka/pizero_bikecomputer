"""System facts shown by the launcher: settings, last app result, network paths."""

import configparser
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

from modules.board_config import get_board_preset
from modules.launcher.boot import REPO_ROOT
from modules.launcher.intent import APP_SERVICE

SETTING_FILE = REPO_ROOT / "setting.conf"
DEFAULT_BACKLIGHT_PERCENT = 10
RFKILL_SYSFS = Path("/sys/class/rfkill")
NET_SYSFS = Path("/sys/class/net")
# Same path as Config.G_RPI_BLE_TUNNEL_CONTROL_CMD.
RPI_BLE_TUNNEL_CONTROL_CMD = Path("/usr/local/libexec/rpi-ble-tunnel-service-control")
COMMAND_TIMEOUT_SEC = 5


@dataclass(frozen=True)
class MaintenanceInfo:
    host: str
    ssh: str
    storage: str


def _run(*args):
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


class LauncherSettings:
    """The few setting.conf values the launcher needs (read only)."""

    def __init__(self, path=SETTING_FILE):
        parser = configparser.ConfigParser()
        parser.read(path)
        self.board = parser.get("GENERAL", "board", fallback="auto").strip().lower()
        try:
            self.board_preset = get_board_preset(self.board)
        except ValueError:
            self.board_preset = None
        try:
            percent = parser.getint(
                "DISPLAY_PARAM",
                "manual_backlight_brightness",
                fallback=DEFAULT_BACKLIGHT_PERCENT,
            )
        except ValueError:
            percent = DEFAULT_BACKLIGHT_PERCENT
        self.backlight_percent = (
            min(percent, 100) if percent > 0 else DEFAULT_BACKLIGHT_PERCENT
        )
        self.bt_pan_device = parser.get("BT", "bt_pan_device", fallback="").strip()
        try:
            self.tunnel_use_secondary = parser.getboolean(
                "RPI_BLE_TUNNEL", "use_secondary", fallback=False
            )
        except ValueError:
            self.tunnel_use_secondary = False


def app_properties(*names):
    output = _run(
        "systemctl", "show", APP_SERVICE, *(f"--property={name}" for name in names)
    )
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return {name: values.get(name, "") for name in names}


def app_active_state():
    return app_properties("ActiveState")["ActiveState"]


def system_stopping():
    return _run("systemctl", "is-system-running") == "stopping"


def last_failure():
    """Describe the app's last abnormal end, or None when it ended normally."""
    values = app_properties("Result", "ExecMainStatus", "InactiveEnterTimestamp")
    result = values["Result"]
    if result in ("", "success"):
        return None
    status = values["ExecMainStatus"]
    if result == "exit-code":
        reason = f"exit {status}"
    elif result in ("signal", "core-dump"):
        reason = f"signal {status}"
    else:
        reason = result
    # "Thu 2026-11-27 08:47:54 JST" -> "08:47"
    parts = values["InactiveEnterTimestamp"].split()
    when = parts[2][:5] if len(parts) >= 3 else ""
    return f"{reason} at {when}" if when else reason


def rfkill_blocked(kind):
    """True/False for the radio type ("wlan", "bluetooth"), None if absent."""
    blocked = None
    for device in RFKILL_SYSFS.glob("rfkill*"):
        try:
            if (device / "type").read_text().strip() != kind:
                continue
            soft = (device / "soft").read_text().strip()
            hard = (device / "hard").read_text().strip()
        except OSError:
            continue
        if soft == "1" or hard == "1":
            return True
        blocked = False
    return blocked


def interface_exists(interface):
    return (NET_SYSFS / interface).exists()


def ipv4(interface):
    if not interface_exists(interface):
        return ""
    fields = _run("ip", "-4", "-o", "addr", "show", "dev", interface).split()
    if "inet" not in fields:
        return ""
    return fields[fields.index("inet") + 1].split("/")[0]


def wifi_ssid():
    for line in _run(
        "nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list", "--rescan", "no"
    ).splitlines():
        if line.startswith("yes:"):
            return line[4:]
    return ""


def _mdns_name():
    host = socket.gethostname()
    return host if host.endswith(".local") else f"{host}.local"


def maintenance_info():
    free_gb = shutil.disk_usage(REPO_ROOT).free / 1e9
    return MaintenanceInfo(
        host=_mdns_name(),
        ssh=_run("systemctl", "is-active", "ssh") or "unknown",
        storage=f"{free_gb:.1f} GB free",
    )
