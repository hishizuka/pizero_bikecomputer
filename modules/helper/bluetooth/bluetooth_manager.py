import asyncio
import os
import socket
import shutil
import time
from enum import Enum

import psutil

from modules.app_logger import app_logger
from modules.utils.cmd import (
    exec_cmd,
    exec_cmd_return_value,
    exec_cmd_return_value_async,
)
from modules.utils.network import detect_network_async
from .rpi_ble_tunnel_service import RpiBleTunnelService

BT_TETHERING_TIMEOUT_SEC = 15


class BtOpenResult(Enum):
    SUCCESS = "success"
    FAILED = "failed"
    LOCKED = "locked"
    BNEP_FAILED = "bnep_not_created"
    BLOCKED = "network_unreachable"

    def is_success(self):
        return self is BtOpenResult.SUCCESS


def check_network_interface(iface=None):
    addresses = psutil.net_if_addrs().get(iface, [])
    if not addresses:
        return False
    return any(addr.family == socket.AF_INET for addr in addresses)


def check_bnep0():
    return "bnep0" in psutil.net_if_addrs()


def check_wlan0():
    return check_network_interface(iface="wlan0")


class BluetoothManager:
    bt_error_limit = 15

    def __init__(self, config, bt_open_block_duration_sec):
        self.config = config
        self.bt_open_block_duration_sec = bt_open_block_duration_sec
        self.bt_tethering_status = {}
        self._bt_tethering_lock = asyncio.Lock()
        self._bt_open_block_until = 0
        self._delayed_close_task = None

        self.bt_pairing_proc = None
        self.bt_pairing_obexd_proc = None
        self.bt_paired_devices = {}
        self.rpi_ble_tunnel = RpiBleTunnelService(config)

    @property
    def bt_pan(self):
        return self.config.bt_pan

    @property
    def uses_android_bluetooth(self):
        return self.bt_pan is not None and self.bt_pan.uses_android_network

    async def _has_pan_connection(self):
        if self.uses_android_bluetooth:
            return await self.bt_pan.is_connected()
        return check_bnep0()

    async def start_bt_pairing(self):
        if self.uses_android_bluetooth:
            await self.bt_pan.start_pairing()
            return
        if self.bt_pairing_proc is not None:
            return
        if shutil.which("bluetoothctl") is None:
            return

        self.get_paired_bt_devices()
        await self.open_bt_pairing_obexd_proc()
        await self.open_btctl_proc()
        await self.btctl_write("scan on")

    async def open_bt_pairing_obexd_proc(self):
        if self.bt_pairing_obexd_proc is not None:
            return True
        if not self.config.G_IS_RASPI or not os.path.isfile(self.config.G_OBEXD_CMD):
            return False

        try:
            self.bt_pairing_obexd_proc = await asyncio.create_subprocess_exec(
                self.config.G_OBEXD_CMD,
                "-n",
                "-r",
                os.path.abspath(self.config.G_COURSE_DIR),
                "-p",
                "filesystem,bluetooth,opp,ftp",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as error:
            app_logger.error(f"[BT] Failed to start obexd for pairing: {error}")
            self.bt_pairing_obexd_proc = None
            return False

        try:
            return_code = await asyncio.wait_for(
                self.bt_pairing_obexd_proc.wait(), timeout=0.2
            )
        except asyncio.TimeoutError:
            return True

        app_logger.error(
            f"[BT] obexd exited during pairing startup: return_code={return_code}"
        )
        self.bt_pairing_obexd_proc = None
        return False

    async def open_btctl_proc(self):
        if self.bt_pairing_proc is not None:
            return
        self.bt_pairing_proc = await asyncio.create_subprocess_exec(
            "bluetoothctl",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await self.btctl_write("agent DisplayOnly")
        await self.btctl_write("default-agent")
        await self.btctl_write("pairable on")
        await self.btctl_write("discoverable on")

    async def stop_bt_pairing(self):
        if self.uses_android_bluetooth:
            await self.bt_pan.stop_pairing()
            return
        await self.btctl_write("scan off")
        await self.btctl_write("discoverable off")
        await self.btctl_write("pairable off")
        await self.close_btctl_proc()
        await self.close_bt_pairing_obexd_proc()

    async def btctl_write(self, cmd):
        if self.bt_pairing_proc is None:
            return
        self.bt_pairing_proc.stdin.write(cmd.encode() + b"\n")
        await self.bt_pairing_proc.stdin.drain()

    async def close_btctl_proc(self):
        if self.bt_pairing_proc:
            self.bt_pairing_proc.terminate()
            await self.bt_pairing_proc.wait()
            self.bt_pairing_proc = None

    async def close_bt_pairing_obexd_proc(self):
        proc = self.bt_pairing_obexd_proc
        if proc is None:
            return

        try:
            if proc.returncode is None:
                proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3)
        except ProcessLookupError:
            pass
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        finally:
            self.bt_pairing_obexd_proc = None

    async def pair_bt_device(self, mac):
        if self.uses_android_bluetooth:
            return await self.bt_pan.pair_device(mac)
        if self.bt_pairing_proc is None:
            return False

        await self.btctl_write("scan off")
        await self.btctl_write(f"pair {mac}")

        input_yes = False
        result = False
        start_time = time.time()
        while True:
            line = await self.bt_pairing_proc.stdout.readline()
            text = line.decode().strip()
            if "yes/no" in text and not input_yes:
                await self.btctl_write("yes")
                input_yes = True
            if "Paired: yes" in text:
                await self.btctl_write(f"trust {mac}")
                result = True
                if self.bt_pan is not None:
                    await self.bt_pan.update_bt_pan_devices()
                break
            if "Failed to pair" in text:
                break
            if time.time() - start_time > 30:
                break
        return result

    def get_bt_pairing_list(self):
        if self.uses_android_bluetooth:
            return self.bt_pan.get_bt_pan_devices()
        if shutil.which("bluetoothctl") is None:
            return {}

        skip_suffixes = (": yes",)
        result = {}
        paired_macs = set(self.bt_paired_devices.values())

        stdout, _ = exec_cmd_return_value(["bluetoothctl", "devices"], cmd_print=False)
        for line in stdout.splitlines():
            if line.endswith(skip_suffixes):
                continue
            parts = line.strip().split(" ", 2)
            if parts[0] != "Device":
                continue
            if len(parts) == 3:
                _, mac, name = parts
                if mac not in paired_macs:
                    result[name] = mac
        return result

    def get_paired_bt_devices(self):
        if self.uses_android_bluetooth:
            self.bt_paired_devices = self.bt_pan.get_bt_pan_devices()
            return self.bt_paired_devices
        if shutil.which("bluetoothctl") is None:
            return {}

        skip_suffixes = (": yes",)
        self.bt_paired_devices = {}
        stdout, _ = exec_cmd_return_value(
            [
                "bluetoothctl",
                "devices",
                "Paired",
            ],
            cmd_print=False,
        )

        for line in stdout.splitlines():
            if line.endswith(skip_suffixes):
                continue
            parts = line.strip().split(" ", 2)
            if parts[0] != "Device":
                continue
            if len(parts) == 3:
                _, mac, name = parts
                self.bt_paired_devices[name] = mac
        return self.bt_paired_devices

    async def remove_bt_device(self, bt_address):
        if shutil.which("bluetoothctl") is not None:
            exec_cmd(["bluetoothctl", "remove", bt_address])
            if self.bt_pan is not None:
                await self.bt_pan.update_bt_pan_devices()

    def reset_bluetooth(self):
        if self.config.G_IS_RASPI:
            result = exec_cmd(["sudo", "systemctl", "restart", "bluetooth"], timeout=30)
            if result == 0:
                self.bt_tethering_status = {}
            return result

    def get_bt_limit(self):
        if self.uses_android_bluetooth:
            return self.bt_pan.connected and not check_wlan0()
        if not self.config.G_IS_RASPI:
            return False
        # rpi-ble-tunnel installs its preferred default route even with Wi-Fi connected.
        return self.rpi_ble_tunnel.is_network_active() or (
            check_bnep0() and not check_wlan0()
        )

    async def bluetooth_tethering(self, disconnect=False):
        if self.uses_android_bluetooth:
            address = self.bt_pan.get_bt_pan_device_mac_address(
                self.config.G_BT_PAN_DEVICE
            )
            if address is None:
                return "The paired Bluetooth device is unavailable"
            if disconnect:
                return await self.bt_pan.disconnect_tethering(address)
            return await self.bt_pan.connect_tethering(address)
        if (
            not self.config.G_IS_RASPI
            or not self.config.G_BT_PAN_DEVICE
            or not self.bt_pan
        ):
            return False

        bt_address = self.bt_pan.get_bt_pan_device_mac_address(
            self.config.G_BT_PAN_DEVICE
        )
        if shutil.which("nmcli") is not None:
            action = "connect"
            if disconnect:
                action = "disconnect"
            _, stderr = await exec_cmd_return_value_async(
                ["sudo", "nmcli", "d", action, bt_address],
                cmd_print=False,
                timeout=10,
            )
        else:
            if not disconnect:
                stderr = await self.bt_pan.connect_tethering(bt_address)
            else:
                stderr = await self.bt_pan.disconnect_tethering(bt_address)

        return stderr

    def _start_bt_open_block(self, duration=None):
        duration = duration or self.bt_open_block_duration_sec
        self._bt_open_block_until = max(
            self._bt_open_block_until, time.monotonic() + duration
        )
        return self._bt_open_block_until

    def start_bt_open_block(self, duration=None):
        if self._is_bt_open_block_active():
            return self._bt_open_block_until
        return self._start_bt_open_block(duration)

    def bt_open_block_remaining(self):
        return max(0.0, self._bt_open_block_until - time.monotonic())

    def _is_bt_open_block_active(self):
        return self.bt_open_block_remaining() > 0

    async def open_bt_tethering(self, caller_name, wait_lock=False) -> BtOpenResult:
        if (
            not self.config.G_IS_RASPI and not self.uses_android_bluetooth
        ) or not self.config.G_AUTO_BT_TETHERING:
            return BtOpenResult.SUCCESS
        if not self.config.G_BT_PAN_DEVICE or not self.bt_pan.get_bt_pan_devices():
            return BtOpenResult.FAILED

        # Locked
        if not wait_lock and self._bt_tethering_lock.locked():
            app_logger.debug(
                f"[BT] open_bt_tethering locked, {caller_name=} {self.bt_tethering_status}"
            )
            return BtOpenResult.LOCKED

        await self._bt_tethering_lock.acquire()
        try:
            return await self._open_bt_tethering_impl(caller_name)
        finally:
            self._bt_tethering_lock.release()

    async def _open_bt_tethering_impl(self, caller_name) -> BtOpenResult:
        # Blocked (DNS error, etc.)
        if self._is_bt_open_block_active():
            if await detect_network_async(cache=True):
                self.bt_tethering_status[caller_name] = True
                return BtOpenResult.SUCCESS
            remaining = int(self.bt_open_block_remaining())
            app_logger.debug(
                f"[BT] skip bt open(block active {remaining}s), {caller_name=} {self.bt_tethering_status}"
            )
            return BtOpenResult.BLOCKED

        if await detect_network_async(cache=False):
            # Todo: disable when using wifi
            app_logger.debug(
                "[BT] skip bt open(detected network), "
                f"{caller_name=} {self.bt_tethering_status}"
            )
            self.bt_tethering_status[caller_name] = True
            return BtOpenResult.SUCCESS

        if any(self.bt_tethering_status.values()) and await self._has_pan_connection():
            app_logger.debug(
                "[BT] block bt open(unreachable shared connection), "
                f"{caller_name=} {self.bt_tethering_status}"
            )
            self._start_bt_open_block(duration=15)
            return BtOpenResult.BLOCKED

        bt_pan_error = await self.bluetooth_tethering()
        if bt_pan_error:
            app_logger.error(f"[BT] connect error: {bt_pan_error}, {caller_name=}")

        # bt_pan_error:
        #   "timed out", "input/output"
        #   Error: Connection activation failed: The Bluetooth connection failed or timed out
        #   Error: Connection activation failed: The device could not be readied for configuration.
        #   Error: Connection activation failed: Carrier/link changed.
        #   TimeoutExpired(['sudo', 'nmcli', 'd', 'connect', ~

        wait_time = 2
        elapsed = 0
        while elapsed < BT_TETHERING_TIMEOUT_SEC:
            await asyncio.sleep(wait_time)
            if await self._has_pan_connection():
                break
            elapsed += wait_time
        if not await self._has_pan_connection():
            self._start_bt_open_block()
            msg = "[BT] can't create bnep0"
            self.config.gui.show_popup(msg, 10)
            # self.config.gui.show_dialog_ok_only(fn=None, title=msg)
            # self.gui.show_dialog_ok_only(fn=None, title=msg)
            app_logger.error(f"{msg}, {caller_name=}")

            # self.config.network.onoff_wifi_bt("Wifi")
            # self.config.gui.show_popup(f"reset bluetooth", 10)
            # self.reset_bluetooth()

            return BtOpenResult.BNEP_FAILED

        elapsed = 0
        while elapsed < BT_TETHERING_TIMEOUT_SEC:
            if await detect_network_async(cache=False):
                break
            await asyncio.sleep(wait_time)
            elapsed += wait_time

        if elapsed >= BT_TETHERING_TIMEOUT_SEC and not await detect_network_async(
            cache=False
        ):
            await self.bluetooth_tethering(disconnect=True)
            app_logger.error(
                f"[BT] created bnep0, but detect_network failed({elapsed}s), {caller_name=}"
            )
            self._start_bt_open_block()
            return BtOpenResult.BLOCKED

        self.bt_tethering_status[caller_name] = True
        app_logger.debug(f"[BT] connected, {caller_name=}")
        return BtOpenResult.SUCCESS

    async def close_bt_tethering(self, caller_name, delay=0):
        if (
            not self.config.G_IS_RASPI and not self.uses_android_bluetooth
        ) or not self.config.G_AUTO_BT_TETHERING:
            return True
        if not self.config.G_BT_PAN_DEVICE or not self.bt_pan.get_bt_pan_devices():
            return True

        async with self._bt_tethering_lock:
            return await self._close_bt_tethering_impl(caller_name, delay)

    async def _close_bt_tethering_impl(self, caller_name, delay):

        self.bt_tethering_status[caller_name] = False

        if any(self.bt_tethering_status.values()):
            app_logger.debug(
                f"[BT] skip bt close(other func), {caller_name=} {self.bt_tethering_status}"
            )
            return True

        if not await self._has_pan_connection():
            # Todo: disable when using wifi
            app_logger.debug(
                f"[BT] skip bt close(bnep0 don't exists), {caller_name=} {self.bt_tethering_status}"
            )
            return True

        task = self._delayed_close_task
        if task is not None and not task.done():
            task.cancel()
        if delay:
            self._delayed_close_task = asyncio.create_task(
                self._close_bt_after_grace(delay)
            )
            return True
        return await self._disconnect_idle_bt()

    async def _close_bt_after_grace(self, delay):
        try:
            await asyncio.sleep(delay)
            async with self._bt_tethering_lock:
                if (
                    any(self.bt_tethering_status.values())
                    or not await self._has_pan_connection()
                ):
                    return
                await self._disconnect_idle_bt()
        except Exception as exc:
            app_logger.error(f"[BT] delayed disconnect error: {exc}")
        finally:
            if self._delayed_close_task is asyncio.current_task():
                self._delayed_close_task = None

    async def _disconnect_idle_bt(self):
        bt_pan_error = await self.bluetooth_tethering(disconnect=True)
        if bt_pan_error:
            app_logger.error(f"[BT] disconnect error: {bt_pan_error}")

        await asyncio.sleep(3)
        status = await self._has_pan_connection()
        await detect_network_async(cache=False)
        app_logger.debug("[BT] disconnect after idle grace")
        return not status

    async def shutdown(self):
        task = self._delayed_close_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # Android Settings owns pairing; shutdown needs no paired-device refresh.
        if not self.uses_android_bluetooth:
            await self.stop_bt_pairing()
        if self.config.G_IS_RASPI and await self._has_pan_connection():
            await self.bluetooth_tethering(disconnect=True)
            await asyncio.sleep(5)


__all__ = [
    "BluetoothManager",
    "BtOpenResult",
    "check_bnep0",
    "check_wlan0",
]
