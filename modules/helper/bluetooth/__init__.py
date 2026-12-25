"""Bluetooth-related helper modules."""

from .bluetooth_manager import BluetoothManager, BtOpenResult
from .bt_pan import (
    BTPan,
    BTPanDbus,
    BTPanDbusFast,
    HAS_DBUS,
    HAS_DBUS_FAST,
)

# Protocol support is independent of the platform-specific GATT server.
try:
    from .ble_gatt_server import GadgetbridgeService
    HAS_GADGETBRIDGE = True
except ImportError:
    GadgetbridgeService = None
    HAS_GADGETBRIDGE = False


def create_gadgetbridge(config):
    if not HAS_GADGETBRIDGE:
        return None
    from modules.board_config import BridgeType

    factory = None
    adapter = None
    if config.board_preset.bridge == BridgeType.ANDROID:
        from functools import partial
        from .android_gatt_server import AndroidGadgetbridgeUartServer

        factory = partial(AndroidGadgetbridgeUartServer, config.bridge)
    else:
        from gadgetbridge_rpi_link.bluez import is_bluez_supported
        from modules.sensor.ble.adapter import (
            BleAdapterPolicy, BleAdapterResolver,
        )

        if not is_bluez_supported():
            return None
        adapter = BleAdapterResolver().resolve(BleAdapterPolicy.BUILTIN)
    return GadgetbridgeService(
        config.G_PRODUCT,
        config.logger.sensor.sensor_gps,
        config.gui,
        (config.G_GADGETBRIDGE["STATUS"], config.G_GADGETBRIDGE["USE_GPS"]),
        adapter_name=adapter,
        ble_sensor=(
            config.logger.sensor.sensor_ble
            if factory is not None or config.logger.sensor.sensor_ble._resolve_sensor_adapter() == adapter
            else None
        ),
        server_factory=factory,
    )

__all__ = [
    "BluetoothManager",
    "BtOpenResult",
    "BTPan",
    "BTPanDbus",
    "BTPanDbusFast",
    "HAS_DBUS",
    "HAS_DBUS_FAST",
    "GadgetbridgeService",
    "HAS_GADGETBRIDGE",
    "create_gadgetbridge",
]
