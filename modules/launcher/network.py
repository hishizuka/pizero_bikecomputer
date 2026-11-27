"""Network paths on the launcher Maintenance screen: state and ON/OFF.

Reuses the app's helpers for the BT tethering device lookup (BTPanDbusFast) and
the rpi-ble-tunnel control (RpiBleTunnelService). They take a few seconds to
import, so only the launcher's network worker thread imports this module.
"""

import asyncio
import os
import subprocess
import time
from types import SimpleNamespace

from modules.helper.bluetooth.bt_pan import HAS_DBUS_FAST, BTPanDbusFast
from modules.helper.bluetooth.rpi_ble_tunnel_service import RpiBleTunnelService
from modules.launcher.status import (
    RPI_BLE_TUNNEL_CONTROL_CMD,
    interface_exists,
    ipv4,
    rfkill_blocked,
    wifi_ssid,
)
from modules.launcher.views import PathRow

# Same timeout as the app's nmcli connect.
COMMAND_TIMEOUT_SEC = 10
# Let BlueZ power the controller after an rfkill unblock.
BLUETOOTH_UNBLOCK_WAIT_SEC = 2
PAN_INTERFACE = "bnep0"


def _run(command):
    """Run a command; return None on success or a short error message."""
    if os.geteuid() == 0 and command[0] == "sudo":
        command = command[1:]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if result.returncode:
        return (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
    return None


class NetworkPaths:
    def __init__(self, settings):
        self.settings = settings
        self._pan_devices = None

    # State

    def read(self):
        bluetooth_blocked = bool(rfkill_blocked("bluetooth"))
        return (
            self._wifi_row(),
            self._bt_row(bluetooth_blocked),
            self._tunnel_row(bluetooth_blocked),
        )

    def _wifi_row(self):
        blocked = rfkill_blocked("wlan")
        if blocked is None:
            return PathRow("wifi", "—", "No Wi-Fi device", enabled=False)
        if blocked:
            return PathRow("wifi", "OFF", "Blocked")
        detail = f"{wifi_ssid()}  {ipv4('wlan0')}".strip()
        return PathRow("wifi", "ON", detail or "Not connected")

    def _pan_address(self, refresh=False):
        # Same lookup as the app: paired BlueZ devices with Network1 (NAP).
        if self._pan_devices is None or refresh:
            self._pan_devices = (
                asyncio.run(BTPanDbusFast().update_bt_pan_devices())
                if HAS_DBUS_FAST
                else {}
            )
        return self._pan_devices.get(self.settings.bt_pan_device)

    def _bt_row(self, bluetooth_blocked):
        name = self.settings.bt_pan_device
        if not name:
            return PathRow("bt", "—", "No bt_pan_device", enabled=False)
        if bluetooth_blocked:
            return PathRow("bt", "OFF", "Bluetooth OFF")
        if self._pan_address() is None:
            return PathRow("bt", "—", f"{name}: not paired", enabled=False)
        if interface_exists(PAN_INTERFACE):
            return PathRow("bt", "ON", f"{name}  {ipv4(PAN_INTERFACE)}".strip())
        return PathRow("bt", "OFF", name)

    def _tunnel_service(self, enabled=False):
        # The app's service with only the settings it reads.
        config = SimpleNamespace(
            G_IS_RASPI=True,
            G_RPI_BLE_TUNNEL={
                "ENABLED": enabled,
                "USE_SECONDARY": self.settings.tunnel_use_secondary,
            },
            G_RPI_BLE_TUNNEL_CONTROL_CMD=str(RPI_BLE_TUNNEL_CONTROL_CMD),
            setting=SimpleNamespace(rpi_ble_tunnel_error=None),
        )
        return RpiBleTunnelService(config)

    def _tunnel_row(self, bluetooth_blocked):
        service = self._tunnel_service()
        asyncio.run(service.refresh())
        if not service.installed:
            return PathRow("tunnel", "—", "Not installed", enabled=False)
        if bluetooth_blocked:
            return PathRow("tunnel", "OFF", "Bluetooth OFF")
        if service.state == "active":
            return PathRow("tunnel", "ON", f"Running  {service.adapter or ''}".strip())
        return PathRow("tunnel", "OFF", service.status_label)

    # ON/OFF

    def _prepare_bluetooth(self, turn_on):
        if not turn_on or not rfkill_blocked("bluetooth"):
            return None
        error = _run(["sudo", "rfkill", "unblock", "bluetooth"])
        if error is None:
            time.sleep(BLUETOOTH_UNBLOCK_WAIT_SEC)
        return error

    def toggle(self, name):
        """Switch one path to the other state; return an error message or None."""
        if name == "wifi":
            action = "unblock" if rfkill_blocked("wlan") else "block"
            return _run(["sudo", "rfkill", action, "wifi"])
        if name == "bt":
            connected = interface_exists(PAN_INTERFACE)
            if error := self._prepare_bluetooth(not connected):
                return error
            address = self._pan_address(refresh=True)
            if address is None:
                return f"{self.settings.bt_pan_device} is not a paired NAP device"
            action = "disconnect" if connected else "connect"
            return _run(["sudo", "nmcli", "d", action, address])
        if name == "tunnel":
            current = self._tunnel_service()
            asyncio.run(current.refresh())
            turn_on = current.state != "active"
            if error := self._prepare_bluetooth(turn_on):
                return error
            # The app's apply(): pick the adapter and apply, or disable.
            service = self._tunnel_service(enabled=turn_on)
            if asyncio.run(service.apply()):
                return None
            return service.error or "rpi-ble-tunnel operation failed"
        raise ValueError(f"unknown network path: {name}")
