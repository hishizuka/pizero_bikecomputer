"""Connection to the standard Android APK and its standard sensors."""

import os

from .bridge_sample import ChannelEventBridge
from .ndjson import BridgeProtocolError as AndroidBridgeError


class AndroidBridge(ChannelEventBridge):
    G_PORT = 8765
    G_AUTH_FILE = "~/.config/pizero_bikecomputer/android_bridge.auth"
    UNCALIBRATED_GYROSCOPE = "gyroscope_uncalibrated"
    UNCALIBRATED_MAGNETIC_FIELD = "magnetic_field_uncalibrated"
    SAMPLE_KINDS = (
        "gnss",
        "acceleration",
        "gyroscope",
        UNCALIBRATED_GYROSCOPE,
        "rotation_vector",
        "game_rotation_vector",
        "magnetic_field",
        UNCALIBRATED_MAGNETIC_FIELD,
        "pressure",
        "ambient_temperature",
        "light",
        "battery",
    )

    def __init__(
        self,
        port=None,
        auth_file=None,
        *,
        subscriptions=(),
        period_ms=1000,
    ):
        super().__init__(
            port=(
                int(os.environ.get("PIZERO_ANDROID_PORT", self.G_PORT))
                if port is None
                else port
            ),
            auth_file=auth_file
            or os.environ.get("PIZERO_ANDROID_AUTH_FILE", self.G_AUTH_FILE),
            subscriptions=subscriptions,
            period_ms=period_ms,
        )

    def create_display(self, config):
        from modules.display.android_display import AndroidDisplay

        return AndroidDisplay(config)

    def create_internal_sensor(self, config, values):
        from .sensor_android import SensorAndroid

        return SensorAndroid(config, values)

    def create_ride_sensor(self, config, values):
        return None

    @property
    def external_ble_peer(self):
        return None

    def create_gps_sensor(self, config, values):
        from ..gps.android import AndroidGPS

        return AndroidGPS(config, values)

    def create_bt_pan(self):
        from modules.helper.bluetooth.android_bt_pan import AndroidBTPan

        return AndroidBTPan(self)

    async def _quit(self):
        if self.connected.is_set() and "ble" in self.capabilities:
            try:
                await self.request("ble.release", timeout=10)
            except (ConnectionError, AndroidBridgeError, TimeoutError):
                pass
        await super()._quit()
