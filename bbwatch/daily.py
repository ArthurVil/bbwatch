"""Wall-clock scheduling helpers for once-a-day jobs (pure, no I/O)."""

import datetime as dt


def next_daily_time(after: dt.datetime, hhmm: str) -> dt.datetime:
    """First local datetime strictly after `after` whose clock time is `hhmm`.

    `after` is naive local time. Computing from the calendar (not "+24 h")
    keeps the job at the same wall-clock time across DST changes.
    """
    hour, minute = (int(x) for x in hhmm.split(":"))
    candidate = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= after:
        candidate = (candidate + dt.timedelta(days=1)).replace(hour=hour, minute=minute)
    return candidate
