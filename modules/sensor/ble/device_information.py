"""Read optional BLE sensor identity and battery services after measurement setup."""

import asyncio

from .transport import format_ble_error

DEVICE_INFORMATION_SERVICE_UUID = "0000180a-0000-1000-8000-00805f9b34fb"
BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
DEVICE_INFORMATION_CHARACTERISTICS = {
    "manufacturer_name": "00002a29-0000-1000-8000-00805f9b34fb",
    "model_number": "00002a24-0000-1000-8000-00805f9b34fb",
    "serial_number": "00002a25-0000-1000-8000-00805f9b34fb",
    "firmware_revision": "00002a26-0000-1000-8000-00805f9b34fb",
    "hardware_revision": "00002a27-0000-1000-8000-00805f9b34fb",
    "software_revision": "00002a28-0000-1000-8000-00805f9b34fb",
}


class BleDeviceInformation:
    READ_TIMEOUT = 5.0
    BATTERY_POLL_INTERVAL = 300.0

    def __init__(self, on_update=None, log=None):
        self.on_update = on_update or (lambda _values: None)
        self.log = log or (lambda _message: None)
        self.values = self.empty_values()

    @staticmethod
    def empty_values():
        return dict.fromkeys(
            (*DEVICE_INFORMATION_CHARACTERISTICS, "battery_percentage")
        )

    def reset(self):
        self.values = self.empty_values()
        self.on_update(self.values.copy())

    def disconnected(self):
        self.values["battery_percentage"] = None
        self.on_update(self.values.copy())

    async def _read(self, client, characteristic):
        try:
            async with asyncio.timeout(self.READ_TIMEOUT):
                return bytes(await client.read_gatt_char(characteristic))
        except NotImplementedError:
            raise
        except Exception as exc:
            self.log(
                f"optional GATT read {characteristic} failed: {format_ble_error(exc)}"
            )
            return None

    async def run(self, client):
        try:
            if client.services.get_service(DEVICE_INFORMATION_SERVICE_UUID) is not None:
                for name, characteristic in DEVICE_INFORMATION_CHARACTERISTICS.items():
                    payload = await self._read(client, characteristic)
                    if payload is None:
                        continue
                    try:
                        value = payload.decode("utf-8").rstrip("\x00").strip()
                    except UnicodeDecodeError:
                        self.log(f"invalid UTF-8 in {name}")
                        continue
                    self.values[name] = value or None
                self.on_update(self.values.copy())

            if client.services.get_service(BATTERY_SERVICE_UUID) is None:
                return
            while True:
                payload = await self._read(client, BATTERY_LEVEL_UUID)
                self.values["battery_percentage"] = (
                    payload[0]
                    if payload is not None and len(payload) == 1 and payload[0] <= 100
                    else None
                )
                self.on_update(self.values.copy())
                await asyncio.sleep(self.BATTERY_POLL_INTERVAL)
        except NotImplementedError as exc:
            self.log(
                f"optional sensor information is unavailable: {format_ble_error(exc)}"
            )
