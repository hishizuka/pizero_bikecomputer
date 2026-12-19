from datetime import datetime, timezone

from modules.app_logger import app_logger


# replacement of dateutil.parser.parse
def datetime_myparser(ts):
    if not isinstance(ts, str):
        app_logger.error(f"Could not parse date {ts}")
        return None

    # Supports ISO-8601 strings stored in log.db with or without microseconds
    # (e.g. "2026-12-06 07:10:00+00:00", "2024-06-24 00:58:54.801928+00:00",
    # "2019-09-30T12:44:55.000Z", "2019-03-22T23:24:14.280604").
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        app_logger.error(f"Could not parse date {ts} {len(ts)}")
        return None
    if dt.tzinfo is None:
        return dt.replace(microsecond=0, tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)
    
