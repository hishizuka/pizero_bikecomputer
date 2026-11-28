"""Shared connections for devices used by sensors, displays and controls."""

import os
from typing import TYPE_CHECKING

from modules.board_config import BridgeType

from .bridge_core import Bridge

if TYPE_CHECKING:
    from modules.config import Config


def create_bridge(config: "Config") -> Bridge | None:
    preset = config.board_preset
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


__all__ = ["Bridge", "create_bridge"]
