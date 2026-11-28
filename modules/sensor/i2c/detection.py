"""Detect and configure optional I2C devices during startup."""

from importlib import import_module
from pathlib import Path
import time

from modules.app_logger import app_logger

from .cython.bhi3_shuttle_board_3 import _build_target as bhi3_build

CYTHON_DIR = Path(__file__).resolve().parent / "cython"
BOSCH_HELPER_SOURCE = CYTHON_DIR / "i2c_helper.pyx"


def i2c_addr_present(addr: int, bus: int = 1) -> bool:
    """Return True if the I2C address responds on the given bus.

    This is a best-effort check intended to prevent runtime Cython builds
    (pyximport) when the hardware is not present.
    """
    try:
        import smbus2
    except ImportError:
        return False

    try:
        with smbus2.SMBus(bus) as i2c:
            try:
                i2c.read_byte(addr)
            except OSError:
                # Fallback for devices that don't support "read byte" without a register.
                i2c.read_byte_data(addr, 0x00)
        return True
    except OSError:
        return False


def _load_cython_helper(module_name, source):
    # An older in-place extension bypasses pyximport's rebuild check.
    source_mtime = max(
        source.stat().st_mtime_ns,
        source.with_suffix(".pyxbld").stat().st_mtime_ns,
    )
    for extension in source.parent.glob(f"{source.stem}*.so"):
        if extension.stat().st_mtime_ns < source_mtime:
            extension.unlink(missing_ok=True)
    try:
        return import_module(module_name, __package__)
    except ImportError:
        import pyximport

        pyximport.install(inplace=True, language_level=3)
        return import_module(module_name, __package__)


def detect_bhi3(fifo_latency_ms):
    if not i2c_addr_present(bhi3_build.BHI3_I2C_ADDR):
        return None
    target = bhi3_build.prepare_target(app_logger)
    bhi3_build.remove_stale_helper_extensions()
    helper = _load_cython_helper(
        ".cython.bhi3_shuttle_board_3.bhi3_s_helper", bhi3_build.HELPER_SOURCE
    )
    sensor = helper.BHI3_S(1, fifo_latency_ms)
    if not sensor.status:
        sensor.close()
        return None
    # Wait briefly so bootstrap can report failure before use.
    for _ in range(20):
        if sensor.last_error or sensor.ready:
            break
        time.sleep(0.05)
    if sensor.last_error:
        sensor.close()
        return None
    actual_target = "bhi385" if sensor.is_bhi385 else "bhi360"
    if target and target != actual_target:
        sensor.close()
        bhi3_build.remove_helper_extensions()
        return None
    if target:
        try:
            bhi3_build.write_target_marker(target)
        except OSError:
            pass
    return sensor
