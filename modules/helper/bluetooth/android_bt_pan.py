"""Built-in Android Bluetooth pairing and PAN state through the common APK."""

import asyncio

from modules.app_logger import app_logger
from .bt_pan import BTPan


class AndroidBTPan(BTPan):
    uses_android_network = True
    supports_automatic_tethering = False

    def __init__(self, peer):
        self.peer = peer
        self.bt_pan_devices = {}
        self.connected = False
        self._refresh_task = None
        peer.listeners.add(self._event)

    def _event(self, feature, data):
        if feature == "connected":
            self._refresh_task = asyncio.create_task(self.update_bt_pan_devices())
            self._refresh_task.add_done_callback(self._refreshed)
        elif feature == "disconnected":
            self.bt_pan_devices.clear()
            self.connected = False
            if self._refresh_task is not None:
                self._refresh_task.cancel()

    def _refreshed(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            app_logger.warning(
                "Android paired-device refresh failed (%s)", type(error).__name__
            )

    async def update_bt_pan_devices(self):
        if self.peer.connected.is_set():
            self.bt_pan_devices = await self.peer.request("bt.devices")
        return self.bt_pan_devices

    async def is_connected(self):
        if not self.peer.connected.is_set():
            return False
        self.connected = (await self.peer.request("bt.pan.state"))["connected"]
        return self.connected

    async def start_pairing(self):
        await self.peer.request("bt.settings")
        await self.update_bt_pan_devices()

    async def stop_pairing(self):
        await self.update_bt_pan_devices()

    async def pair_device(self, address):
        await self.update_bt_pan_devices()
        return address in self.bt_pan_devices.values()

    async def connect_tethering(self, remote_addr):
        return "Android PAN automatic control requires privileged host support"

    async def disconnect_tethering(self, remote_addr):
        return "Android PAN automatic control requires privileged host support"

    async def close(self):
        self.peer.listeners.discard(self._event)
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
