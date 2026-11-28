"""Select the BHI3 extension for the detected chip or environment override."""

import os
from pathlib import Path

BHI3_I2C_ADDR = 0x28
BHI3_INT_GPIO = 22
_CHIP_ID_REG = 0x2B
_TARGETS = {0x7A: "bhi360", 0x7C: "bhi385"}
HELPER_SOURCE = Path(__file__).resolve().with_name("bhi3_s_helper.pyx")
_TARGET_MARKER = HELPER_SOURCE.parent / "__pycache__" / "bhi3_s_helper.target"


def _normalize_target(target):
    target = target.strip().lower().removeprefix("bhi")
    return f"bhi{target}" if target in ("360", "385") else ""


def remove_helper_extensions(*, older_than_ns=None):
    for path in HELPER_SOURCE.parent.glob(f"{HELPER_SOURCE.stem}*.so"):
        if older_than_ns is None or path.stat().st_mtime_ns < older_than_ns:
            path.unlink(missing_ok=True)


def remove_stale_helper_extensions():
    sources = (
        HELPER_SOURCE, HELPER_SOURCE.with_suffix(".pyxbld"),
        HELPER_SOURCE.with_name("bhi3_s.c"), HELPER_SOURCE.with_name("bhi3_s.h"),
        HELPER_SOURCE.with_name("common.c"), HELPER_SOURCE.with_name("common.h"),
        HELPER_SOURCE.parent.parent / "gyro_window.h",
    )
    remove_helper_extensions(older_than_ns=max(source.stat().st_mtime_ns for source in sources))


def prepare_target(logger=None):
    chip_id = None
    try:
        import smbus2

        with smbus2.SMBus(1) as bus:
            chip_id = bus.read_byte_data(BHI3_I2C_ADDR, _CHIP_ID_REG)
    except (ImportError, OSError):
        pass
    detected_target = _TARGETS.get(chip_id, "")
    env_target = _normalize_target(os.environ.get("BHI3_TARGET", ""))
    target = detected_target or env_target
    if not target:
        return ""
    if logger is not None and chip_id is not None:
        if env_target and detected_target and env_target != detected_target:
            logger.warning(
                f"BHI3_TARGET={env_target} does not match chip id 0x{chip_id:02X}; using {target}"
            )
        logger.info(f"BHI3 chip id 0x{chip_id:02X}; target {target}")
    os.environ["BHI3_TARGET"] = target
    try:
        marker_target = _normalize_target(_TARGET_MARKER.read_text())
    except OSError:
        marker_target = ""
    if marker_target != target:
        remove_helper_extensions()
    return target


def write_target_marker(target):
    _TARGET_MARKER.parent.mkdir(exist_ok=True)
    _TARGET_MARKER.write_text(f"{target}\n")
