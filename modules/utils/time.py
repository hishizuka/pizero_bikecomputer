from datetime import datetime, timedelta, timezone
import asyncio
import math
import sys
import threading
import time

from modules.utils.cmd import exec_cmd, exec_cmd_return_value
from modules.app_logger import app_logger


_LAST_KNOWN_DATE_CACHE = None
_LAST_KNOWN_DATE_INITIALIZED = False
_LAST_KNOWN_DATE_LOCK = threading.Lock()
_UTC_OFFSET_MINUTES = None
TIME_SYNC_LOCK = threading.Lock()
_TIME_SYNC_CMD_TIMEOUT_S = 5.0
_GIT_LOG_TIMEOUT_S = 2.0
_LINUX_CLOCK_SET_SCRIPT = (
    "import sys, time; "
    "base_ns = int(sys.argv[1]); "
    "recv_mono = float(sys.argv[2]); "
    "max_age = float(sys.argv[3]); "
    "elapsed = time.monotonic() - recv_mono; "
    "sys.exit(2) if (elapsed < 0 or (max_age >= 0 and elapsed > max_age)) else None; "
    "time.clock_settime_ns(time.CLOCK_REALTIME, base_ns + round(elapsed * 1_000_000_000))"
)


def is_recording_active(config):
    if config is None:
        return False
    return (
        getattr(config, "G_MANUAL_STATUS", None) == "START"
        or getattr(config, "G_STOPWATCH_STATUS", None) == "START"
    )


def _get_last_known_date():
    global _LAST_KNOWN_DATE_CACHE, _LAST_KNOWN_DATE_INITIALIZED
    if _LAST_KNOWN_DATE_INITIALIZED:
        return _LAST_KNOWN_DATE_CACHE
    with _LAST_KNOWN_DATE_LOCK:
        if _LAST_KNOWN_DATE_INITIALIZED:
            return _LAST_KNOWN_DATE_CACHE
        last_known_date, _ = exec_cmd_return_value(
            [
                "git",
                "log",
                "-1",
                "--format=%cI",
                "--date=iso-strict",
            ],
            cmd_print=False,
            timeout=_GIT_LOG_TIMEOUT_S,
        )
        try:
            _LAST_KNOWN_DATE_CACHE = datetime.fromisoformat(last_known_date)
        except Exception:
            _LAST_KNOWN_DATE_CACHE = None
        _LAST_KNOWN_DATE_INITIALIZED = True
        return _LAST_KNOWN_DATE_CACHE


def init_utc_offset():
    """Initialize UTC offset from system timezone (call at startup)."""
    global _UTC_OFFSET_MINUTES
    offset = datetime.now().astimezone().utcoffset()
    _UTC_OFFSET_MINUTES = int(offset.total_seconds() // 60) if offset else 0


def update_utc_offset():
    """Update UTC offset (call after GPS timezone update)."""
    init_utc_offset()


def _get_utc_offset_minutes():
    if _UTC_OFFSET_MINUTES is None:
        init_utc_offset()
    return _UTC_OFFSET_MINUTES


def _shift_hhmm_to_local(utc_hhmm):
    """Convert HHMM format UTC time to local time by adding offset."""
    if not utc_hhmm or len(utc_hhmm) < 4:
        return ""
    try:
        total = (int(utc_hhmm[0:2]) * 60 + int(utc_hhmm[2:4]) + _get_utc_offset_minutes()) % 1440  # minutes per day
        return f"{total // 60:02d}{total % 60:02d}"
    except ValueError:
        return ""


def format_jma_validtime_local(validtime, time_format):
    """Convert JMA validtime (extract HHMM from last 6 chars) to local HHMM."""
    if not validtime or len(validtime) < 4:
        return ""
    hhmm = validtime[-6:-2] if len(validtime) >= 6 else validtime[:4]
    return _shift_hhmm_to_local(hhmm)


def format_scw_validtime_local(validtime):
    """Convert SCW validtime (first HHMMSS) to local HHMM."""
    if not validtime or len(validtime) < 4:
        return ""
    return _shift_hhmm_to_local(validtime[:4])


def format_unix_validtime_local(validtime):
    """Convert Unix timestamp to local HHMM."""
    if validtime is None:
        return ""
    try:
        utc_dt = datetime.fromtimestamp(int(validtime), tz=timezone.utc)
        return _shift_hhmm_to_local(f"{utc_dt.hour:02d}{utc_dt.minute:02d}")
    except (TypeError, ValueError):
        return ""


def _to_utc_datetime(value):
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fresh_time_sample(age_s, max_age_s):
    return math.isfinite(age_s) and age_s >= 0 and (
        max_age_s is None or age_s <= max_age_s
    )


def _apply_os_clock_single_write(
    base_dt, *, received_monotonic=None, max_age_s=None, target_time=None
):
    """Apply the target UTC time in a single OS clock write."""
    base_ns = int(base_dt.timestamp()) * 1_000_000_000 + base_dt.microsecond * 1_000
    clock_settime_ns = getattr(time, "clock_settime_ns", None)
    clock_realtime = getattr(time, "CLOCK_REALTIME", None)
    if clock_settime_ns is not None and clock_realtime is not None:
        if received_monotonic is not None:
            now_mono = time.monotonic()
            elapsed = now_mono - received_monotonic
            if not _fresh_time_sample(elapsed, max_age_s):
                return False
            target_ns = base_ns + round(elapsed * 1_000_000_000)
        else:
            target_ns = base_ns
        try:
            clock_settime_ns(clock_realtime, target_ns)
            return True
        except PermissionError:
            pass
        except OSError:
            pass

        if received_monotonic is not None:
            # Compute live monotonic elapsed right before clock_settime_ns inside
            # the privileged helper so sudo launch latency produces ~0s residual
            # in one single OS clock write.
            ret = exec_cmd(
                [
                    "sudo",
                    "-n",
                    sys.executable,
                    "-c",
                    _LINUX_CLOCK_SET_SCRIPT,
                    str(base_ns),
                    repr(float(received_monotonic)),
                    repr(float(max_age_s) if max_age_s is not None else -1.0),
                ],
                cmd_print=False,
                timeout=_TIME_SYNC_CMD_TIMEOUT_S,
            )
            if ret == 0:
                return True
            if ret == 2:
                app_logger.debug("skip stale time sync inside clock helper")
            return False

    if received_monotonic is not None:
        # Never fall back to `date --set` when receipt-time freshness is required:
        # `date` cannot re-check staleness or add launch latency at write time.
        return False

    if target_time is None:
        target_time = base_dt.isoformat(timespec="microseconds")
    return (
        exec_cmd(
            ["sudo", "-n", "date", "-u", "--set", target_time],
            cmd_print=False,
            timeout=_TIME_SYNC_CMD_TIMEOUT_S,
        )
        == 0
    )


def set_time(
    time_info,
    *,
    received_monotonic=None,
    max_age_s=None,
    allow_check=None,
    delta_check=None,
    on_synced=None,
    on_confirmed=None,
    on_write_failed=None,
):
    base_dt = _to_utc_datetime(time_info)

    with TIME_SYNC_LOCK:
        if allow_check is not None and not allow_check():
            return False

        last_known_date = _get_last_known_date()
        if last_known_date is not None and base_dt < _to_utc_datetime(
            last_known_date
        ):
            return False

        elapsed_s = 0.0
        dt = base_dt
        before_mono_s = time.monotonic()
        if received_monotonic is not None:
            elapsed_s = before_mono_s - received_monotonic
            if not _fresh_time_sample(elapsed_s, max_age_s):
                app_logger.debug("skip stale time sync: elapsed=%.3fs", elapsed_s)
                return False
            dt = base_dt + timedelta(seconds=elapsed_s)

        before_wall_s = time.time()
        delta_s = dt.timestamp() - before_wall_s
        if delta_check is not None and not delta_check(delta_s):
            if on_confirmed is not None:
                on_confirmed(delta_s)
            return False

        target_time = dt.isoformat(timespec="microseconds")
        app_logger.info(
            "modify time to %s (source=%s, elapsed=%.3fs)",
            target_time,
            time_info,
            elapsed_s,
        )
        ok = _apply_os_clock_single_write(
            base_dt,
            received_monotonic=received_monotonic,
            max_age_s=max_age_s,
            target_time=target_time,
        )
        if ok:
            after_wall_s = time.time()
            completed_mono_s = time.monotonic()
            actual_delta_s = (after_wall_s - completed_mono_s) - (
                before_wall_s - before_mono_s
            )
            if received_monotonic is not None:
                after_elapsed = completed_mono_s - received_monotonic
                residual_s = after_wall_s - (base_dt.timestamp() + after_elapsed)
                app_logger.info(
                    "time sync residual=%+.3fs (cmd_elapsed=%.3fs)",
                    residual_s,
                    after_elapsed - elapsed_s,
                )
            if on_synced is not None:
                on_synced(actual_delta_s)
        elif on_write_failed is not None and (
            received_monotonic is None
            or _fresh_time_sample(time.monotonic() - received_monotonic, max_age_s)
        ):
            # A fix may expire while waiting for the privileged clock helper.
            on_write_failed(delta_s)
        return ok


async def set_timezone(lat, lon):
    try:
        tz_str = await asyncio.to_thread(_resolve_timezone, lat, lon)
    except ImportError:
        return
    if tz_str is None:
        return
    ret_code = await asyncio.to_thread(
        exec_cmd,
        ["sudo", "timedatectl", "set-timezone", tz_str],
        False
    )
    if ret_code:  # 0 = success
        app_logger.warning(f"Timezone {tz_str} be could not set: {ret_code}")
    else:
        update_utc_offset()
        app_logger.info(f"success: {tz_str}")


def _resolve_timezone(lat, lon):
    from timezonefinder import TimezoneFinder  # heavy import off the UI thread
    app_logger.info("try to modify timezone by gps...")
    finder = TimezoneFinder()
    tz = finder.timezone_at(lng=lon, lat=lat)
    if tz is None:
        tz = finder.certain_timezone_at(lng=lon, lat=lat)
    return tz
