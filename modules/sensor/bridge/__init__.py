"""Shared connections for devices used by sensors, displays and controls."""

import os
from importlib import import_module
from typing import TYPE_CHECKING

from modules import local_extensions
from modules.board_config import AndroidBoardPreset, BridgeType

from .bridge_core import Bridge

if TYPE_CHECKING:
    from modules.config import Config


def android_openant_backend():
    backend = os.environ.get("OPENANT_BACKEND", "auto").strip().lower()
    if backend in ("auto", "usb_android"):
        return backend
    if local_extensions is not None and backend in local_extensions.G_ANDROID_ANT_BACKENDS:
        return backend
    return None


def create_bridge(config: "Config") -> Bridge | None:
    preset = config.board_preset
    if isinstance(preset, AndroidBoardPreset):
        from .bridge_android import AndroidBridge

        if preset.adapter:
            adapter = import_module(f"{__package__}.{preset.adapter}")
            return adapter.create_bridge(config)
        if not android_openant_backend() or config.G_DUMMY_OUTPUT:
            config.G_ANT["STATUS"] = False
        return AndroidBridge(
            subscriptions=AndroidBridge.SAMPLE_KINDS,
            period_ms=int(config.G_I2C_INTERVAL * 1000),
        )
    if preset.bridge == BridgeType.UART:
        from .bridge_uart import UARTBridge

        reset_line = (
            config.gpio.resolve(preset.nrf_reset_gpio)
            if preset.nrf_reset_gpio is not None
            else None
        )
        reset_chip, reset_gpio = reset_line or (None, preset.nrf_reset_gpio)
        return UARTBridge(
            period_ms=config.G_SENSOR_REPORT_INTERVAL_MS,
            expected_profile=preset.control_profile,
            rtscts=preset.control_uart_rtscts,
            nrf_reset_gpiochip=reset_chip,
            nrf_reset_gpio=reset_gpio,
            reset_allowed=lambda: os.path.exists("/dev/ttyANT")
            and os.path.exists("/dev/ttyGPS"),
        )
    # Keep display-only CardputerZero configurations working.
    if preset.bridge == BridgeType.CARDPUTERZERO or config.G_DISPLAY == "CardputerZero":
        from .bridge_cardputerzero import CardputerZeroBridge

        return CardputerZeroBridge(config)
    return None


__all__ = ["Bridge", "create_bridge", "android_openant_backend"]
